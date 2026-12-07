#!/usr/bin/env python3
"""Statically find every fetch() call in a JS/TS project.

Pipeline: parse (tree-sitter) -> index defs/imports/exports/consts
          -> call graph (networkx) -> optional reachability filter
          -> resolve each fetch() endpoint expression to a string.

    pip install tree-sitter tree-sitter-javascript tree-sitter-typescript networkx python-dotenv
    python -m scripts.fetch_extractor ./my-app                          # every fetch() in the project
    python -m scripts.fetch_extractor ./my-app --entry src/index.ts     # only fetch()es reachable from it
    python -m scripts.fetch_extractor ./my-app --alias "@/=src/"        # tsconfig-style path alias
"""
from __future__ import annotations

import argparse
import json
import os
import posixpath
import re
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

import networkx as nx
import tree_sitter_javascript as ts_js
import tree_sitter_typescript as ts_ts
from dotenv import dotenv_values
from tree_sitter import Language, Node, Parser

from .fetch_log import FetchLog

# --------------------------------------------------------------------------- config
JS = Language(ts_js.language())
PARSERS = {
    ".js": Parser(JS), ".jsx": Parser(JS), ".mjs": Parser(JS), ".cjs": Parser(JS),
    ".ts": Parser(Language(ts_ts.language_typescript())),
    ".tsx": Parser(Language(ts_ts.language_tsx())),
}
EXTS = tuple(PARSERS)
SKIP_DIRS = {"node_modules", ".git", ".venv", "dist", "build", "out", "coverage", ".next", ".turbo"}
FETCH_CALLEES = {"fetch", "window.fetch", "globalThis.fetch", "self.fetch"}
ENV_ROOTS = {"process.env", "import.meta.env"}
FUNC_TYPES = {"function_declaration", "generator_function_declaration", "function_expression",
              "function", "generator_function", "arrow_function", "method_definition"}
CLASS_TYPES = {"class_declaration", "abstract_class_declaration", "class"}
MEMBERISH = {"field_definition", "public_field_definition", "pair", "method_definition"}
WRAPPERS = {"parenthesized_expression", "as_expression", "satisfies_expression",
            "non_null_expression", "await_expression"}


# --------------------------------------------------------------------------- helpers
def txt(n: Node | None) -> str:
    return n.text.decode("utf8", "replace") if n is not None else ""


def collapse(s: str) -> str:
    return re.sub(r"\s*\n\s*", " ", s)


def unwrap(n: Node) -> Node:
    while n.type in WRAPPERS and n.named_children:
        n = n.named_children[0]
    return n


def arg_nodes(call: Node) -> list[Node]:
    a = call.child_by_field_name("arguments")
    return [c for c in a.named_children if c.type != "comment"] if a is not None else []


def str_lit(n: Node | None) -> str | None:
    return txt(n)[1:-1] if n is not None and n.type == "string" else None


def key_text(n: Node) -> str:
    k = n.child_by_field_name("key")
    return str_lit(k) if k is not None and k.type == "string" else txt(k)


def scoped_get(table: dict, scope: tuple, name: str):
    """Look `name` up from the innermost scope outwards. -> (value, defining_scope) | None"""
    for k in range(len(scope), -1, -1):
        hit = table.get((scope[:k], name))
        if hit is not None:
            return hit, scope[:k]
    return None


# --------------------------------------------------------------------------- data model
@dataclass
class Binding:                        # one imported name
    target: str | None                # project file it points at (None = npm package)
    name: str                         # exported name | "default" | "*" (namespace / whole require())


@dataclass
class FuncDef:
    id: str
    file: str
    qual: str                         # e.g. "UserService.getUser"
    line: int
    is_method: bool

    @property
    def simple(self) -> str:
        return self.qual.rsplit(".", 1)[-1]


@dataclass
class Site:                           # a call / new / reference occurrence
    node: Node
    scope: tuple
    owner: str                        # graph node that contains it
    cls: str                          # enclosing class qualname ("" if none)
    anon: bool                        # inside an anonymous function?


@dataclass
class FileInfo:
    path: str
    tree: object = None
    defs: list[FuncDef] = field(default_factory=list)
    calls: list[Site] = field(default_factory=list)
    refs: list[Site] = field(default_factory=list)       # functions passed as values
    fetches: list[Site] = field(default_factory=list)
    consts: dict = field(default_factory=dict)           # (scope, name) -> Node | str
    instances: dict = field(default_factory=dict)        # (scope, name) -> class name
    imports: dict[str, Binding] = field(default_factory=dict)
    exports: dict[str, str] = field(default_factory=dict)        # exported -> local name
    reexports: dict[str, tuple] = field(default_factory=dict)    # exported -> (file, name)
    star_exports: list = field(default_factory=list)
    deps: set[str] = field(default_factory=set)

    @property
    def module_id(self) -> str:
        return f"{self.path}::<module>"


# --------------------------------------------------------------------------- indexer
@dataclass(frozen=True)
class Ctx:
    scope: tuple = ()
    owner: str = ""
    cls: str = ""
    anon: bool = False


class Indexer:
    """One iterative AST walk per file; records defs, calls, imports, exports, consts."""

    def __init__(self, project: "Project", fi: FileInfo):
        self.p, self.fi = project, fi
        self.ids = {fi.module_id}

    def run(self) -> None:
        stack = [(self.fi.tree.root_node, Ctx(owner=self.fi.module_id))]
        while stack:
            node, ctx = stack.pop()
            ctx = self.visit(node, ctx)
            stack.extend((c, ctx) for c in reversed(node.named_children))

    def visit(self, n: Node, ctx: Ctx) -> Ctx:
        t = n.type
        if t in CLASS_TYPES:
            name = txt(n.child_by_field_name("name"))
            if name:
                scope = ctx.scope + (name,)
                return replace(ctx, scope=scope, cls=".".join(scope))
        elif t in FUNC_TYPES:
            name = self.fn_name(n)
            if name is None:                         # anonymous: attribute to enclosing named fn
                return replace(ctx, anon=True)
            scope = ctx.scope + (name,)
            qual, line = ".".join(scope), n.start_point[0] + 1
            fid = f"{self.fi.path}::{qual}"
            if fid in self.ids:
                fid += f"@L{line}"
            self.ids.add(fid)
            is_method = t == "method_definition" or (n.parent is not None and n.parent.type in MEMBERISH)
            self.fi.defs.append(FuncDef(fid, self.fi.path, qual, line, is_method))
            return replace(ctx, scope=scope, owner=fid, anon=False)
        elif t in ("call_expression", "new_expression"):
            self.on_call(n, ctx)
        elif t == "variable_declarator":
            self.on_declarator(n, ctx)
        elif t == "import_statement":
            self.on_import(n)
        elif t == "export_statement":
            self.on_export(n)
        elif t == "assignment_expression":
            self.on_assign(n)
        elif t == "jsx_expression":                  # onClick={handler}
            kids = n.named_children
            if len(kids) == 1 and kids[0].type == "identifier":
                self.fi.refs.append(Site(kids[0], ctx.scope, ctx.owner, ctx.cls, ctx.anon))
        return ctx

    # ---- naming ------------------------------------------------------------------------
    def fn_name(self, n: Node) -> str | None:
        own = n.child_by_field_name("name")
        if own is not None:
            return str_lit(own) or txt(own)
        p = n.parent
        while p is not None and p.type in WRAPPERS:
            p = p.parent
        if p is not None and p.type == "arguments":  # useCallback(() => ...), withAuth(async () => ...)
            call = p.parent
            fn = call.child_by_field_name("function") if call is not None else None
            if call is None or call.type != "call_expression" or fn is None or fn.type != "identifier":
                return None
            p = call.parent
            while p is not None and p.type in WRAPPERS:
                p = p.parent
        return self.assigned_name(p) if p is not None else None

    @staticmethod
    def assigned_name(p: Node) -> str | None:
        t = p.type
        if t == "variable_declarator":
            nm = p.child_by_field_name("name")
            return txt(nm) if nm is not None and nm.type == "identifier" else None
        if t == "assignment_expression":
            left = txt(p.child_by_field_name("left"))
            if left == "module.exports":
                return "default"
            return re.sub(r"^(module\.)?exports\.|^this\.", "", left)
        if t == "pair":
            return key_text(p)
        if t in ("field_definition", "public_field_definition"):
            nm = p.child_by_field_name("name")
            return txt(nm if nm is not None else p.child_by_field_name("property"))
        if t == "export_statement":
            return "default"
        return None

    # ---- handlers ----------------------------------------------------------------------
    def dep(self, spec: str) -> str | None:
        target = self.p.resolve_module(spec, self.fi.path)
        if target:
            self.fi.deps.add(target)
        return target

    def on_call(self, n: Node, ctx: Ctx) -> None:
        callee = n.child_by_field_name("constructor" if n.type == "new_expression" else "function")
        if callee is None:
            return
        args = arg_nodes(n)
        if n.type == "call_expression":
            if txt(callee) in FETCH_CALLEES:
                self.fi.fetches.append(Site(n, ctx.scope, ctx.owner, ctx.cls, ctx.anon))
            if (txt(callee) == "require" or callee.type == "import") and args and str_lit(args[0]):
                self.dep(str_lit(args[0]))
        self.fi.calls.append(Site(n, ctx.scope, ctx.owner, ctx.cls, ctx.anon))
        for a in args:
            if a.type == "identifier":
                self.fi.refs.append(Site(a, ctx.scope, ctx.owner, ctx.cls, ctx.anon))

    def on_declarator(self, n: Node, ctx: Ctx) -> None:
        name, val, fi = n.child_by_field_name("name"), n.child_by_field_name("value"), self.fi
        if name is None or val is None:
            return
        v = unwrap(val)
        if v.type == "call_expression" and txt(v.child_by_field_name("function")) == "require":
            args = arg_nodes(v)
            spec = str_lit(args[0]) if args else None
            if spec is None:
                return
            target = self.p.resolve_module(spec, fi.path)
            if name.type == "identifier":
                fi.imports[txt(name)] = Binding(target, "*")
            elif name.type == "object_pattern":
                for c in name.named_children:
                    if c.type == "shorthand_property_identifier_pattern":
                        fi.imports[txt(c)] = Binding(target, txt(c))
                    elif c.type == "pair_pattern" and c.child_by_field_name("value").type == "identifier":
                        fi.imports[txt(c.child_by_field_name("value"))] = Binding(target, key_text(c))
            return
        if v.type == "new_expression" and name.type == "identifier":
            fi.instances[(ctx.scope, txt(name))] = txt(v.child_by_field_name("constructor"))
        if txt(n.parent.children[0]) != "const":     # only const is safe to constant-fold
            return
        if name.type == "identifier":
            fi.consts[(ctx.scope, txt(name))] = val
        elif name.type == "object_pattern" and txt(v) in ENV_ROOTS:     # const { A, B: b } = process.env
            for c in name.named_children:
                if c.type == "shorthand_property_identifier_pattern":
                    key = local = txt(c)
                elif c.type == "pair_pattern" and c.child_by_field_name("value").type == "identifier":
                    key, local = key_text(c), txt(c.child_by_field_name("value"))
                else:
                    continue
                env = self.p.env.get(key)
                fi.consts[(ctx.scope, local)] = env if env is not None else "${" + txt(v) + "." + key + "}"

    def on_import(self, n: Node) -> None:
        src = str_lit(n.child_by_field_name("source"))
        if src is None:
            return
        target = self.dep(src)
        for clause in n.named_children:
            if clause.type != "import_clause":
                continue
            for c in clause.named_children:
                if c.type == "identifier":
                    self.fi.imports[txt(c)] = Binding(target, "default")
                elif c.type == "namespace_import":
                    self.fi.imports[txt(c.named_children[0])] = Binding(target, "*")
                elif c.type == "named_imports":
                    for s in c.named_children:
                        if s.type == "import_specifier":
                            orig = txt(s.child_by_field_name("name"))
                            alias = s.child_by_field_name("alias")
                            self.fi.imports[txt(alias) if alias is not None else orig] = Binding(target, orig)

    def on_export(self, n: Node) -> None:
        fi = self.fi
        is_default = any(c.type == "default" for c in n.children)
        src = str_lit(n.child_by_field_name("source"))
        decl, value = n.child_by_field_name("declaration"), n.child_by_field_name("value")
        clause = next((c for c in n.named_children if c.type == "export_clause"), None)
        if src is not None:                                          # export ... from "./x"
            target = self.dep(src)
            if clause is None:
                fi.star_exports.append(target)
            else:
                for s in clause.named_children:
                    orig = txt(s.child_by_field_name("name"))
                    alias = s.child_by_field_name("alias")
                    fi.reexports[txt(alias) if alias is not None else orig] = (target, orig)
        elif clause is not None:                                     # export { a, b as c }
            for s in clause.named_children:
                orig = txt(s.child_by_field_name("name"))
                alias = s.child_by_field_name("alias")
                fi.exports[txt(alias) if alias is not None else orig] = orig
        elif decl is not None:                                       # export function/class/const
            if decl.type in FUNC_TYPES | CLASS_TYPES:
                name = txt(decl.child_by_field_name("name")) or "default"
                fi.exports[name] = name
                if is_default:
                    fi.exports["default"] = name
            else:
                for d in decl.named_children:
                    nm = d.child_by_field_name("name") if d.type == "variable_declarator" else None
                    if nm is not None and nm.type == "identifier":
                        fi.exports[txt(nm)] = txt(nm)
        elif value is not None:                                      # export default <expr>
            v = unwrap(value)
            if v.type == "identifier":
                fi.exports["default"] = txt(v)
            else:
                fi.exports["default"] = "default"
                if v.type == "object":
                    fi.consts[((), "default")] = v

    def on_assign(self, n: Node) -> None:                            # CommonJS exports
        left, right = txt(n.child_by_field_name("left")), n.child_by_field_name("right")
        if right is None:
            return
        r, ex = unwrap(right), self.fi.exports
        if left == "module.exports":
            if r.type == "object":
                self.fi.consts[((), "default")] = r
                ex["default"] = "default"
                for c in r.named_children:
                    if c.type == "shorthand_property_identifier":
                        ex[txt(c)] = txt(c)
                    elif c.type == "pair":
                        v = c.child_by_field_name("value")
                        ex[key_text(c)] = txt(v) if v.type == "identifier" else key_text(c)
            else:
                ex["default"] = txt(r) if r.type == "identifier" else "default"
        elif left.startswith(("module.exports.", "exports.")):
            key = left.rsplit(".", 1)[-1]
            ex[key] = txt(r) if r.type == "identifier" else key


# --------------------------------------------------------------------------- project
class Project:
    """All parsed files + module / export resolution + .env values."""

    def __init__(self, root, aliases: dict | None = None, env_files: list | None = None):
        self.root = Path(root).resolve()
        self.aliases = aliases or {}
        self.env: dict[str, str] = {}
        for f in env_files or [self.root / ".env", self.root / ".env.local"]:
            if Path(f).is_file():
                self.env.update({k: v for k, v in dotenv_values(f).items() if v is not None})
        sources = dict(self._walk())
        self.paths = set(sources)
        self.files: dict[str, FileInfo] = {}
        for rel, abspath in sources.items():
            fi = FileInfo(rel, tree=PARSERS[abspath.suffix].parse(abspath.read_bytes()))
            Indexer(self, fi).run()
            self.files[rel] = fi

    def _walk(self):
        for dp, dns, fns in os.walk(self.root):
            dns[:] = [d for d in dns if d not in SKIP_DIRS]
            for fn in fns:
                if Path(fn).suffix in PARSERS and not fn.endswith(".d.ts"):
                    ap = Path(dp, fn)
                    yield ap.relative_to(self.root).as_posix(), ap

    def resolve_module(self, spec: str, from_file: str) -> str | None:
        if spec.startswith("."):
            base = posixpath.normpath(posixpath.join(posixpath.dirname(from_file), spec))
        else:
            for prefix, repl in self.aliases.items():
                if spec.startswith(prefix):
                    base = posixpath.normpath(repl + spec[len(prefix):])
                    break
            else:
                return None                                   # npm package
        stem, ext = posixpath.splitext(base)
        cands = [base]
        if ext in (".js", ".jsx", ".mjs", ".cjs"):            # TS ESM: import "./x.js" -> x.ts
            cands += [stem + e for e in (".ts", ".tsx")]
        cands += [base + e for e in EXTS] + [f"{base}/index{e}" for e in EXTS]
        return next((c for c in cands if c in self.paths), None)

    def follow_export(self, file, name, seen=None) -> list[tuple[str, str]]:
        """(file, exported name) -> [(defining file, local name)], through re-exports."""
        seen = set() if seen is None else seen
        if file is None or (file, name) in seen:
            return []
        seen.add((file, name))
        fi = self.files[file]
        if name in fi.exports:
            return [(file, fi.exports[name])]
        if name in fi.reexports:
            return self.follow_export(*fi.reexports[name], seen)
        return [hit for t in fi.star_exports for hit in self.follow_export(t, name, seen)]

    def local_defs(self, fi: FileInfo, name: str) -> list[str]:
        return [d.id for d in fi.defs
                if d.qual in (name, f"{name}.constructor") or (d.simple == name and not d.is_method)]

    def find_const(self, fi: FileInfo, scope: tuple, name: str):
        """-> (value, FileInfo, scope) for a const visible from `scope`, following imports."""
        hit = scoped_get(fi.consts, scope, name)
        if hit:
            return hit[0], fi, hit[1]
        b = fi.imports.get(name)
        if b and b.target and b.name != "*":
            for f2, local in self.follow_export(b.target, b.name):
                v = self.files[f2].consts.get(((), local))
                if v is not None:
                    return v, self.files[f2], ()
        return None


# --------------------------------------------------------------------------- endpoint evaluator
class Evaluator:
    """Best-effort constant folding of an expression to a string; unknowns become ${...}."""

    def __init__(self, project: Project):
        self.p = project

    def value(
        self,
        n: Node,
        fi: FileInfo,
        scope: tuple,
        depth: int = 0,
        unresolved: list[str] | None = None,
    ) -> str:
        t = n.type
        if depth > 10:
            self.record_unresolved(unresolved, txt(n))
            return self.hole(n)
        if t == "string":
            return txt(n)[1:-1]
        if t == "number":
            return txt(n)
        if t == "template_string":
            body, pos, out = n.text, 1, []
            for sub in (c for c in n.named_children if c.type == "template_substitution"):
                s, e = sub.start_byte - n.start_byte, sub.end_byte - n.start_byte
                out.append(body[pos:s].decode("utf8", "replace"))
                inner = sub.named_children
                out.append(self.value(inner[0], fi, scope, depth + 1, unresolved) if inner else "")
                pos = e
            out.append(body[pos:-1].decode("utf8", "replace"))
            return "".join(out)
        if t in WRAPPERS and n.named_children:
            return self.value(n.named_children[0], fi, scope, depth, unresolved)
        if t == "binary_expression":
            op, l, r = txt(n.child_by_field_name("operator")), n.child_by_field_name("left"), n.child_by_field_name("right")
            if op == "+":
                return (
                    self.value(l, fi, scope, depth + 1, unresolved)
                    + self.value(r, fi, scope, depth + 1, unresolved)
                )
            if op in ("||", "??"):                       # env value if known, else the default
                left_unresolved: list[str] = []
                lv = self.value(l, fi, scope, depth + 1, left_unresolved)
                if "${" not in lv:
                    self.record_unresolved(unresolved, *left_unresolved)
                    return lv
                right_unresolved: list[str] = []
                rv = self.value(r, fi, scope, depth + 1, right_unresolved)
                if "${" in rv:
                    self.record_unresolved(unresolved, *left_unresolved)
                    return lv
                self.record_unresolved(unresolved, *right_unresolved)
                return rv
        elif t == "new_expression":
            ctor, args = txt(n.child_by_field_name("constructor")), arg_nodes(n)
            if ctor in ("URL", "Request") and args:
                first = self.value(args[0], fi, scope, depth + 1, unresolved)
                if ctor == "URL" and len(args) > 1 and not re.match(r"^[a-zA-Z][\w+.-]*:", first):
                    base = self.value(args[1], fi, scope, depth + 1, unresolved)
                    origin = re.match(r"^[a-zA-Z][\w+.-]*://[^/]+", base)
                    if first.startswith("/") and origin:
                        return origin.group(0) + first
                    return base.rstrip("/") + "/" + first.lstrip("/")
                return first
        elif t in ("member_expression", "subscript_expression"):
            r = self.member(n, fi, scope, depth, unresolved)
            if r is not None:
                return r
        elif t == "identifier":
            found = self.p.find_const(fi, scope, txt(n))
            if found:
                v, f2, s2 = found
                if isinstance(v, str):
                    return v
                nested_unresolved: list[str] = []
                result = self.value(v, f2, s2, depth + 1, nested_unresolved)
                if nested_unresolved:
                    self.record_unresolved(unresolved, txt(n))
                    return self.hole(n)
                return result
        self.record_unresolved(unresolved, txt(n))
        return self.hole(n)

    def member(
        self,
        n: Node,
        fi: FileInfo,
        scope: tuple,
        depth: int,
        unresolved: list[str] | None = None,
    ) -> str | None:
        obj = n.child_by_field_name("object")
        if n.type == "member_expression":
            prop = txt(n.child_by_field_name("property"))
        else:
            prop = str_lit(n.child_by_field_name("index"))
            if prop is None:
                return None
        if txt(obj) in ENV_ROOTS:
            env = self.p.env.get(prop)
            if env is None:
                self.record_unresolved(unresolved, prop)
            return env if env is not None else "${" + txt(obj) + "." + prop + "}"
        if obj.type != "identifier":
            return None
        b = fi.imports.get(txt(obj))
        if b and b.target and b.name == "*":                          # ns.CONST
            for f2, local in self.p.follow_export(b.target, prop):
                v = self.p.files[f2].consts.get(((), local))
                if v is not None:
                    return v if isinstance(v, str) else self.value(
                        v, self.p.files[f2], (), depth + 1, unresolved
                    )
            return None
        found = self.p.find_const(fi, scope, txt(obj))                # config.baseUrl
        if found and not isinstance(found[0], str):
            v, f2, s2 = found
            v = unwrap(v)
            if v.type == "object":
                for pair in v.named_children:
                    if pair.type == "pair" and key_text(pair) == prop:
                        return self.value(
                            pair.child_by_field_name("value"), f2, s2, depth + 1, unresolved
                        )
        return None

    @staticmethod
    def record_unresolved(unresolved: list[str] | None, *names: str) -> None:
        if unresolved is not None:
            for name in names:
                if name and name not in unresolved:
                    unresolved.append(name)

    @staticmethod
    def hole(n: Node) -> str:
        return "${" + collapse(txt(n)) + "}"


# --------------------------------------------------------------------------- extractor (facade)
class FetchExtractor:
    def __init__(self, root, aliases=None, env_files=None, loose_methods=False):
        self.p = Project(root, aliases, env_files)
        self.ev = Evaluator(self.p)
        self.loose = loose_methods
        self.qual_of = {d.id: d.qual for fi in self.p.files.values() for d in fi.defs}
        self.graph = self._build_graph()

    # ---- call graph --------------------------------------------------------------------
    def _build_graph(self) -> nx.DiGraph:
        g = nx.DiGraph()
        for fi in self.p.files.values():
            g.add_node(fi.module_id, kind="module", file=fi.path)
            for d in fi.defs:
                g.add_node(d.id, kind="function", file=d.file, qual=d.qual, line=d.line)
        for fi in self.p.files.values():
            for dep in fi.deps:                                       # importing runs the module
                g.add_edge(fi.module_id, self.p.files[dep].module_id, kind="import")
            for site in fi.calls:
                is_new = site.node.type == "new_expression"
                callee = site.node.child_by_field_name("constructor" if is_new else "function")
                for tgt in self.targets(fi, callee, site):
                    g.add_edge(site.owner, tgt, kind="call")
            for site in fi.refs:                                      # passed-as-value = may be called
                for tgt in self.targets(fi, site.node, site):
                    g.add_edge(site.owner, tgt, kind="ref")
        return g

    def _exported(self, file, name) -> list[str]:
        return [i for f, local in self.p.follow_export(file, name)
                for i in self.p.local_defs(self.p.files[f], local)]

    def _class_methods(self, fi: FileInfo, cname: str, prop: str) -> list[str]:
        b = fi.imports.get(cname)
        if b:
            return [d.id for f, local in self.p.follow_export(b.target, b.name)
                    for d in self.p.files[f].defs if d.qual == f"{local}.{prop}"]
        return [d.id for d in fi.defs if d.qual == f"{cname}.{prop}"]

    def targets(self, fi: FileInfo, callee: Node, site: Site) -> list[str]:
        if callee.type == "identifier":
            name = txt(callee)
            b = fi.imports.get(name)
            if b:
                return self._exported(b.target, "default" if b.name == "*" else b.name)
            return self.p.local_defs(fi, name)
        if callee.type != "member_expression":
            return []
        obj, prop = callee.child_by_field_name("object"), txt(callee.child_by_field_name("property"))
        external, out = False, []
        if obj.type in ("this", "super") and site.cls:
            out = [d.id for d in fi.defs if d.qual == f"{site.cls}.{prop}"]
        elif obj.type == "identifier":
            name = txt(obj)
            b = fi.imports.get(name)
            if b and b.name == "*":                                   # ns.fn()
                out, external = self._exported(b.target, prop), b.target is None
            elif b:                                                   # Imported.static() / obj.method()
                out = self._class_methods(fi, name, prop)
                if not out and b.target:
                    out = [d.id for d in self.p.files[b.target].defs if d.simple == prop]
                external = b.target is None
            else:
                inst = scoped_get(fi.instances, site.scope, name)     # const s = new Svc(); s.m()
                cname = inst[0] if inst else name
                out = self._class_methods(fi, cname, prop)
                ib = fi.imports.get(cname)
                external = ib is not None and ib.target is None
        elif obj.type == "new_expression":                            # new Svc().m()
            out = self._class_methods(fi, txt(obj.child_by_field_name("constructor")), prop)
        if not out and not external:                                  # unknown receiver: same-file methods
            out = [d.id for d in fi.defs if d.is_method and d.simple == prop]
        if not out and not external and self.loose:
            out = [d.id for f in self.p.files.values() for d in f.defs if d.is_method and d.simple == prop]
        return out

    # ---- queries -----------------------------------------------------------------------
    def reachable(self, entries: list[str]) -> set[str]:
        seeds: set[str] = set()
        for e in entries:
            file, _, fn = e.partition("::")
            if file not in self.p.files:
                raise SystemExit(f"entry file not found: {file}")
            fi = self.p.files[file]
            if not fn:
                seeds.add(fi.module_id)
            elif fn == "*":
                seeds |= {fi.module_id, *(d.id for d in fi.defs)}
            else:
                hit = {d.id for d in fi.defs if d.qual == fn}
                if not hit:
                    raise SystemExit(f"function not found: {e}")
                seeds |= hit
        reach = set(seeds)
        for s in seeds:
            reach |= nx.descendants(self.graph, s)
        return reach

    def extract(self, entries: list[str] | None = None) -> list[FetchLog]:
        reach = self.reachable(entries) if entries else None
        out = []
        for fi in self.p.files.values():
            for s in fi.fetches:
                if reach is not None and s.owner not in reach:
                    continue
                args = arg_nodes(s.node)
                name = self.qual_of.get(s.owner, "<module>")
                if name == "<module>" and s.anon:
                    name = "<anonymous>"
                call_arguments = [collapse(txt(a)) for a in args]
                unresolved_parameters: list[str] = []
                if args:
                    call_arguments[0] = self.ev.value(
                        args[0], fi, s.scope, unresolved=unresolved_parameters
                    )
                out.append(FetchLog(
                    file_name=Path(fi.path).name,
                    file_path=fi.path,
                    line_number=s.node.start_point[0] + 1,
                    parent_function_name=name,
                    endpoint=call_arguments[0] if call_arguments else "",
                    call_arguments=call_arguments,
                    unresolved_parameters=unresolved_parameters,
                ))
        return sorted(out, key=lambda r: (r.file_path, r.line_number))

    def fetch_subgraph(self) -> nx.DiGraph:
        """The call graph trimmed to functions that contain fetch() plus everything that can reach them."""
        owners = {s.owner for fi in self.p.files.values() for s in fi.fetches}
        keep = set(owners)
        for o in owners:
            keep |= nx.ancestors(self.graph, o)
        return self.graph.subgraph(keep).copy()


# --------------------------------------------------------------------------- CLI
def main() -> None:
    ap = argparse.ArgumentParser(description="Extract fetch() calls from a JS/TS project.")
    ap.add_argument("root")
    ap.add_argument("--entry", action="append", metavar="FILE[::FN|*]",
                    help="only report fetches reachable from this entry (repeatable)")
    ap.add_argument("--env", action="append", metavar="FILE",
                    help=".env file(s), later wins (default: .env, .env.local)")
    ap.add_argument("--alias", action="append", metavar="PREFIX=DIR", help='e.g. "@/=src/"')
    ap.add_argument("--loose-methods", action="store_true",
                    help="match obj.method() to any same-named method in the project (over-approximate)")
    ap.add_argument("--out", help="write JSON here instead of stdout")
    a = ap.parse_args()

    aliases = dict(x.split("=", 1) for x in a.alias or [])
    ex = FetchExtractor(a.root, aliases, a.env, a.loose_methods)
    data = json.dumps([asdict(r) for r in ex.extract(a.entry)], indent=2)
    Path(a.out).write_text(data) if a.out else print(data)


if __name__ == "__main__":
    main()
