import unittest
from unittest.mock import patch

from sfvt import prompt_for_endpoint, prompt_for_options
from scripts import FetchLog, FetchResult, FetchValidator


class CheckCorsPromptTests(unittest.TestCase):
    def test_resolves_unresolved_endpoint_parameters(self):
        log = FetchLog(
            endpoint="https://example.test/users/${id}",
            call_arguments=["https://example.test/users/${id}"],
            unresolved_parameters=["id"],
        )

        with patch("builtins.input", return_value="42"):
            should_run, endpoint = prompt_for_endpoint(log)

        self.assertTrue(should_run)
        self.assertEqual(endpoint, "https://example.test/users/42")

    def test_blank_parameter_skips_fetch(self):
        log = FetchLog(
            endpoint="https://example.test/users/${id}",
            unresolved_parameters=["id"],
        )

        with patch("builtins.input", return_value=""):
            should_run, _ = prompt_for_endpoint(log)

        self.assertFalse(should_run)

    def test_parses_json_request_options(self):
        log = FetchLog(call_arguments=["https://example.test/users", "{}"])

        with patch("builtins.input", return_value='{"method": "POST", "headers": {"X-Test": "1"}}'):
            should_run, options = prompt_for_options(log)

        self.assertTrue(should_run)
        self.assertEqual(options["method"], "POST")
        self.assertEqual(options["headers"]["X-Test"], "1")


class CorsOutcomeTests(unittest.TestCase):
    def setUp(self):
        self.validator = FetchValidator()

    def result(self, **kwargs):
        values = {
            "requested_url": "http://localhost:9000/test",
            "origin": "http://localhost:8000",
            "method": "GET",
            "mode": "cors",
            "credentials": "omit",
            "completed": True,
            "status": 200,
            "headers": {"access-control-allow-origin": "http://localhost:8000"},
            "body": "{}",
        }
        values.update(kwargs)
        return FetchResult(**values)

    def test_pass(self):
        code, _, _ = self.validator.classify_cors_outcome(self.result())
        self.assertEqual(code, "pass")

    def test_no_cors_is_outcome_one(self):
        code, _, _ = self.validator.classify_cors_outcome(
            self.result(mode="no-cors")
        )
        self.assertEqual(code, "1")

    def test_missing_origin_is_outcome_two(self):
        code, _, _ = self.validator.classify_cors_outcome(
            self.result(headers={})
        )
        self.assertEqual(code, "2")

    def test_preflight_failure_is_outcome_three(self):
        code, _, _ = self.validator.classify_cors_outcome(
            self.result(completed=False, error_name="CorsPreflightFailure")
        )
        self.assertEqual(code, "3")

    def test_hidden_header_is_outcome_four(self):
        code, _, _ = self.validator.classify_cors_outcome(
            self.result(headers={
                "access-control-allow-origin": "http://localhost:8000",
                "x-version": "1.2.3",
            })
        )
        self.assertEqual(code, "4")

    def test_credential_mismatch_is_outcome_five(self):
        code, _, _ = self.validator.classify_cors_outcome(
            self.result(credentials="include", headers={
                "access-control-allow-origin": "*",
                "access-control-allow-credentials": "true",
            })
        )
        self.assertEqual(code, "5")

    def test_redirect_is_outcome_six(self):
        code, _, _ = self.validator.classify_cors_outcome(
            self.result(status=302, headers={"location": "http://localhost:9001/test"})
        )
        self.assertEqual(code, "6")


if __name__ == "__main__":
    unittest.main()
