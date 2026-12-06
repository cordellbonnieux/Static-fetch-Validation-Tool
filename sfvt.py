"""Command-line interface for extracting and checking fetch() calls.

Directory-only mode walks through all discovered calls interactively.
File-and-line mode targets one call using command-line arguments.
"""

import argparse
import json
import re
from dataclasses import asdict
from pathlib import Path

from scripts import FetchExtractor, FetchCaller, FetchValidator


def save_report(report, path):
    if path:
        Path(path).write_text(json.dumps(report, indent=2) + "\n")
        print(f"Saved the report to {path}")


# Interactive mode replaces values that the static extractor could not determine,
# such as variables, environment values, or other dynamic endpoint expressions.
def prompt_for_endpoint(log: object) -> tuple[bool, str]:
    endpoint = log.endpoint
    unresolved = list(log.unresolved_parameters)

    if unresolved:
        print("---this fetch call has unresolved parameters.")
        placeholders = re.findall(r"\$\{[^{}]+\}", endpoint)

        for index, param in enumerate(unresolved):
            argument = input(f"----{param}= ")
            if argument == "":
                return False, endpoint

            exact_placeholder = "${" + param + "}"
            if exact_placeholder in endpoint:
                endpoint = endpoint.replace(exact_placeholder, argument)
            elif index < len(placeholders):
                endpoint = endpoint.replace(placeholders[index], argument, 1)

    if "${" in endpoint:
        endpoint_override = input("----endpoint URL (enter nothing to skip): ")
        if endpoint_override == "":
            return False, endpoint
        endpoint = endpoint_override

    if not endpoint:
        endpoint_override = input("----endpoint URL (enter nothing to skip): ")
        if endpoint_override == "":
            return False, endpoint
        endpoint = endpoint_override

    return True, endpoint


def prompt_for_options(log: object) -> tuple[bool, dict]:
    """Prompt for fetch options only when the extracted call includes them."""
    if len(log.call_arguments) <= 1:
        return True, {}

    print("----this fetch call has request options.")
    raw_options = input("----options as JSON (enter nothing to skip): ")
    if raw_options == "":
        return False, {}

    try:
        options = json.loads(raw_options)
    except json.JSONDecodeError as error:
        print(f"Could not parse options: {error}")
        return False, {}

    if not isinstance(options, dict):
        print("Request options must be a JSON object.")
        return False, {}

    for name in ("method", "mode", "credentials"):
        if name in options and not isinstance(options[name], str):
            print(f"Fetch option '{name}' must be a string.")
            return False, {}

    return True, options


def print_cors_outcome(validator: FetchValidator, result: object) -> dict:
    """Print the seven-outcome classification and attach it to the JSON report."""
    code, title, description = validator.classify_cors_outcome(result)
    print(f"CORS outcome: {title}")
    print(f"  {description}")
    return {
        "code": code,
        "title": title,
        "description": description,
    }


def print_null_origin_outcome() -> dict:
    code = "7"
    title, description = FetchValidator.OUTCOMES[code]
    print(f"CORS outcome: {title}")
    print(f"  {description}")
    return {
        "code": code,
        "title": title,
        "description": description,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Extract fetch() calls from a JS/TS project.")
    parser.add_argument("directory", help="Directory of the JS/TS project to parse")
    parser.add_argument("--file", help="Project-relative source file, as shown in extraction output")
    parser.add_argument("--line", type=int, help="Line numver of the fetch() call")
    parser.add_argument("--page-url", help="HTTP(S) page URL - application's origin")
    parser.add_argument("--url", help="Endpoint override for unresolved endpoint expressions")
    parser.add_argument("--options-file", help="JSON file containing the selected request's fetch options")
    parser.add_argument("--out", help="Also save the JSON report to this file")
    args = parser.parse_args()

    # Static analysis first discovers fetch calls and the values it can resolve.
    logs = FetchExtractor(args.directory).extract()

    # Interactive mode: let the user supply missing values and check each call
    # in sequence, skipping calls whose required information is incomplete.
    if args.file is None and args.line is None:
        page_url = args.page_url
        if not page_url:
            page_url = input("Application page URL (HTTP(S), enter nothing to skip all): ")
        if not page_url:
            return
        if page_url.startswith("file:"):
            cors_outcome = print_null_origin_outcome()
            print(json.dumps({"cors_outcome": cors_outcome}, indent=2))
            save_report({"cors_outcome": cors_outcome}, args.out)
            return

        validator = FetchValidator()
        try:
            caller = FetchCaller(page_url=page_url)
        except ValueError as error:
            parser.error(str(error))

        reports = []
        for log in logs:
            print("Parsing fetch call:")
            print("file: ", log.file_path)
            print("line number: ", log.line_number)
            print("parent function: ", log.parent_function_name)

            should_run, endpoint = prompt_for_endpoint(log)
            if not should_run:
                continue

            should_run, options = prompt_for_options(log)
            if not should_run:
                continue

            # FetchCaller sends the request from the supplied application origin.
            # FetchValidator then reports HTTP, CORS, credential, and property issues.
            try:
                result = caller.call(endpoint, options)
            except ValueError as error:
                print(f"Could not execute fetch: {error}")
                continue

            expected_props = log.expected_props if log.expected_props else None
            findings = validator.validate(result, expected_props=expected_props)
            cors_outcome = print_cors_outcome(validator, result)
            report = {
                "source": asdict(log),
                "execution": asdict(result),
                "findings": [asdict(finding) for finding in findings],
                "cors_outcome": cors_outcome,
                "property_validation": "checked" if expected_props is not None else "not_checked",
            }
            print(json.dumps(report, indent=2))
            reports.append(report)

        save_report(reports, args.out)
        return

    # Targeted mode: require a source location and application origin, then
    # execute only the fetch call that matches both values.
    if args.file is None or args.line is None:
        parser.error("Provide both --file and --line to select a fetch call.")

    if not args.page_url:
        parser.error("--page-url is required when executing a request.")
    if args.page_url.startswith("file:"):
        cors_outcome = print_null_origin_outcome()
        print(json.dumps({"cors_outcome": cors_outcome}, indent=2))
        save_report({"cors_outcome": cors_outcome}, args.out)
        return

    selected = [log for log in logs if log.file_path == args.file.replace("\\", "/") and log.line_number == args.line]

    if len(selected) != 1:
        parser.error(f"Expected exactly one matching fetch call; found {len(selected)}.")

    log = selected[0]
    url = args.url if args.url is not None else log.endpoint

    if not url or "${" in url:
        parser.error("Please supply an endpoint using --url.")

    options = {}
    if args.options_file:
        try:
            with open(args.options_file, encoding="utf-8") as source:
                options = json.load(source)
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            parser.error(f"Could not read options: {error}")

        if not isinstance(options, dict):
            parser.error("The options file must be a JSON object.")

        for name in ("method", "mode", "credentials"):
            if name in options and not isinstance(options[name], str):
                parser.error(f"Fetch option '{name}' must be a string.")
    elif len(log.call_arguments) > 1:
        parser.error("This fetch has request options. Please supply options with --options-file.")

    validator = FetchValidator()

    try:
        caller = FetchCaller(page_url=args.page_url)
        result = caller.call(url, options)
    except ValueError as error:
        parser.error(str(error))

    findings = validator.validate(result, expected_props=None)
    cors_outcome = print_cors_outcome(validator, result)
    report = {
        "source": asdict(log),
        "execution": asdict(result),
        "findings": [asdict(finding) for finding in findings],
        "cors_outcome": cors_outcome,
        "property_validation": "not_checked"
    }

    print(json.dumps(report, indent=2))
    save_report(report, args.out)

if __name__ == "__main__":
    main()
