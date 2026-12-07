# Static Fetch Validation Tool

## Cordell Bonnieux, Paul Atwal, Aidan de Vaal

# Description

This project gives client-side developers a way to statically verify `fetch()` calls by analyzing CORS (Cross-Origin Resource Sharing) responses. CORS errors in client-side JS/TS applications can be hard to diagnose because of how limited the information received by the application code is. This tool seeks to address this issue. It parses a source directory or file for every `fetch()` call and outputs a report of CORS failures. Each failure is classified by one of seven categories.

## Setup

From the project directory, create a virtual environment and install Python dependencies:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install networkx httpx python-dotenv tree-sitter \
  tree-sitter-javascript tree-sitter-typescript
```

Activate environment:

```bash
source .venv/bin/activate
```

## Interactive mode

Run `sfvt.py` with the JavaScript or TypeScript project of choice:

```bash
python sfvt.py PATH_TO_PROJECT
```

The tool first asks for the application's page URL. Then it scans the project files, finds `fetch()` calls, and for each found call, it does the following:

1. Prints the source file name, line number, and calling function.
2. Asks user to input unresolved values.
3. Asks user to input request options for applicable calls.
4. Sends the request.
5. Prints the result in the JSON report.

Calls that ask for an input are skipped if no input is given.

The page URL can also be passed through the command line:

```bash
python sfvt.py testbed/app --page-url http://localhost:8000
```

Enter a JSON object for fetch options. Example:

```json
{ "method": "POST", "headers": { "X-Token": "abc" }, "credentials": "include" }
```

### CORS outcome report

Checked fetch calls print a `CORS outcome`. Below are the possible classifications:

- **Pass**: the CORS policy allowed the cross-origin request.
- **1 - Improper Client Configuration**: a `no-cors` request received an opaque response.
- **2 - Origin Not Allowed by Server**: the server omitted or mismatched `Access-Control-Allow-Origin`.
- **3 - Preflight Failure**: an OPTIONS preflight did not permit the method or headers.
- **4 - Restricted Response Headers**: the response worked, but a non-exposed custom header was not readable.
- **5 - Credential Mismatch**: credentials were requested, but the origin or credentials policy was incompatible.
- **6 - Multi-Origin Redirection Failure**: the redirect chain could not be checked or was not permitted across origins.
- **7 - Local file:// (null) Origin**: the application page used a `file://`/null origin.

## Targeted usage

To inspect and execute one fetch call, pass in both its source file its line number:

```bash
python sfvt.py testbed/app \
  --file app.js \
  --line 4 \
  --page-url http://localhost:8000
```

Use `--url` if the static analyzer cannot resolve the endpoint:

```bash
python sfvt.py testbed/app \
  --file app.js \
  --line 4 \
  --page-url http://localhost:8000 \
  --url http://localhost:9000/ok
```

For a call with fetch options, save the options in a JSON file and pass it with `--options-file`:

```bash
python sfvt.py testbed/app \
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
python sfvt.py testbed/app \
  --page-url http://localhost:8000 \
  --out report.json
```

## Try the test application

Start the bundled test servers in one terminal:

```bash
python testbed/serve.py
```

Then run the tool in another terminal:

```bash
python sfvt.py testbed/app \
  --page-url http://localhost:8000
```

The test application is available at `http://localhost:8000`, with APIs on ports `9000` and `9001`. Keep the server running while making requests.

## Run tests

```bash
python -m unittest discover -s tests -v
```

## Reproduce the paper's results

### Testbed

`testbed/expected.json` has Chrome's results for the 13 calls in `testbed/app/app.js`. To compare it with SFVT, run the following:

```bash
python -m unittest discover -s tests -p test_testbed.py -v
```

To reproduce Chrome's initial set of results in `testbed/expected.json`, install Playwright and run the following:

```bash
python -m pip install playwright
python testbed/record_chrome.py
```

### Open-source evaluation

`tests/Test Repos.json` lists the 10 open-source repositories and the exact commit used. `tests/GitHub_Repo_Puller.py` is what searched GitHub and chose the set (seed 20261122). However, GitHub search results can change over time. So it is not guaranteed that a new run would produce the exact same set of repositories.

The `fetch()` calls found by the extractor are listed in `results/reports/static`. To make one of these files, run the following:

```bash
.venv/bin/python -m scripts.fetch_extractor PATH_TO_PROJECT --out report.json
```

The four calls made to real servers are documented in the files under `results/reports/live`.
