# Static Fetch Validation Tool

## Cordell Bonnieux, Paul Atwal, Aidan de Vaal

# Description

This project gives client-side developers a way to statically verify `fetch()` calls by analyzing CORS (Cross-Origin Resource Sharing) responses. CORS errors in client-side JS/TS applications are often ambiguous: they can affect the DOM in unexpected ways or produce vague, hard-to-diagnose console errors. To resolve this, the tool takes a source directory or file, statically identifies every `fetch()` call, and produces a report of CORS failures (valid calls are omitted). Each invalid response is classified into one of seven categories, described in CORS_outcomes.pdf.

## Setup

From the project directory, create a virtual environment and install the Python dependencies:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install networkx httpx python-dotenv tree-sitter \
  tree-sitter-javascript tree-sitter-typescript
```

Activate the environment with:

```bash
source .venv/bin/activate
```

After activation, use `python` instead of `.venv/bin/python` in the commands below.

## Interactive usage

Run `sfvt.py` with the directory containing the JavaScript or TypeScript project:

```bash
.venv/bin/python sfvt.py PATH_TO_PROJECT
```

The tool first asks for the application's page URL. It then scans the project and, for each `fetch()` call:

1. Prints the source file, line number, and enclosing function.
2. Asks for values for unresolved variables or endpoint parameters.
3. Asks for request options when the call contains an options argument.
4. Sends the request and prints a JSON validation report.

To skip a call, enter an empty response when prompted.

The page URL can also be supplied on the command line:

```bash
.venv/bin/python sfvt.py testbed/app \
  --page-url http://localhost:8000
```

For unresolved endpoint parameters, enter a value at the prompt. For example, `${id}` can be resolved by entering `42`.

For fetch options, enter a JSON object. For example:

```json
{ "method": "POST", "headers": { "X-Token": "abc" }, "credentials": "include" }
```

### CORS outcome report

Every checked fetch prints a `CORS outcome` and includes the same classification in the JSON report under `cors_outcome`. The possible classifications are:

- **Pass**: the CORS policy allowed the cross-origin request.
- **1 - Improper Client Configuration**: a `no-cors` request received an opaque response.
- **2 - Origin Not Allowed by Server**: the server omitted or mismatched `Access-Control-Allow-Origin`.
- **3 - Preflight Failure**: an OPTIONS preflight did not permit the method or headers.
- **4 - Restricted Response Headers**: the response worked, but a non-exposed custom header was not readable.
- **5 - Credential Mismatch**: credentials were requested, but the origin or credentials policy was incompatible.
- **6 - Multi-Origin Redirection Failure**: the redirect chain could not be checked or was not permitted across origins.
- **7 - Local file:// (null) Origin**: the application page used a `file://`/null origin.

## Targeted usage

To inspect and execute one fetch call, provide both its source file and line number:

```bash
.venv/bin/python sfvt.py testbed/app \
  --file app.js \
  --line 4 \
  --page-url http://localhost:8000
```

Use `--url` if the static analyzer cannot resolve the endpoint:

```bash
.venv/bin/python sfvt.py testbed/app \
  --file app.js \
  --line 4 \
  --page-url http://localhost:8000 \
  --url http://localhost:9000/ok
```

For a call with fetch options, save the options in a JSON file and pass it with `--options-file`:

```bash
.venv/bin/python sfvt.py testbed/app \
  --file app.js \
  --line 10 \
  --page-url http://localhost:8000 \
  --options-file options.json
```

The options file must contain a JSON object, for example `options.json`:

```json
{ "headers": { "X-Token": "abc" } }
```

## Save the report

Add `--out` to either mode to also save the JSON report to a file:

```bash
.venv/bin/python sfvt.py testbed/app \
  --page-url http://localhost:8000 \
  --out report.json
```

## Try the test application

Start the bundled test servers in one terminal:

```bash
.venv/bin/python testbed/serve.py
```

Then run the tool in another terminal:

```bash
.venv/bin/python sfvt.py testbed/app \
  --page-url http://localhost:8000
```

The test application is available at `http://localhost:8000`, with APIs on ports `9000` and `9001`. Keep the server running while making requests.

## Run tests

```bash
.venv/bin/python -m unittest discover -s tests -v
```

## Reproduce the paper's results

### Testbed

`testbed/expected.json` has Chrome's results for the 13 calls in `testbed/app/app.js`. To compare it with SFVT, run the following:

```bash
.venv/bin/python -m unittest discover -s tests -p test_testbed.py -v
```

To reproduce Chrome's initial set of results in `testbed/expected.json`, install Playwright and run the following:

```bash
.venv/bin/python -m pip install playwright
.venv/bin/python testbed/record_chrome.py
```

### Open-source evaluation

`tests/Test Repos.json` lists the 10 open-source repositories and the exact commit used. `tests/GitHub_Repo_Puller.py` is what searched GitHub and chose the set (seed 20261122). However, GitHub search results can change over time. So it is not guaranteed that a new run would produce the exact same set of repositories.

The `fetch()` calls found by the extractor are listed in `results/reports/static`. To make one of these files, run the following:

```bash
.venv/bin/python -m scripts.fetch_extractor PATH_TO_PROJECT --out report.json
```

The four calls made to real servers are documented in the files under `results/reports/live`.
