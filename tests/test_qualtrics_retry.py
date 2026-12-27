"""The Qualtrics retry logic, tested against a stand-in for `requests`: no network, no Qualtrics calls, no sleeping.

    python3 -m unittest discover tests
"""
import io
import json
import os
import sys
import types
import unittest
import zipfile
from contextlib import redirect_stdout

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class Resp:
    def __init__(self, status=200, payload=None, content=b"", headers=None):
        self.status_code, self.ok, self._payload, self.content, self.headers = status, status < 400, payload, content, headers or {}

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


def refusal(status=429, headers=None):
    return Resp(status, {"meta": {"error": {"errorMessage": "Too many requests"}}}, headers=headers)


class Timeout(Exception):
    pass


class ConnectionError_(Exception):
    pass


def zipped(rows):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("export.json", json.dumps({"responses": rows}))
    return buf.getvalue()


class RetryTest(unittest.TestCase):
    def setUp(self):
        self.calls, self.script, self.slept = [], [], []
        fake = types.ModuleType("requests")
        fake.exceptions = types.SimpleNamespace(Timeout=Timeout, ConnectionError=ConnectionError_)

        def request(method, url, **kw):
            self.calls.append((method, url))
            step = self.script.pop(0)
            if isinstance(step, Exception):
                raise step
            return step
        fake.request = request
        self._saved = sys.modules.get("requests")
        sys.modules["requests"] = fake
        import coverage_export
        self.ce = coverage_export
        self.ce._retry_waited = 0.0
        os.environ["QUALTRICS_TOKEN"], os.environ["QUALTRICS_DATACENTER"] = "not-a-token", "example"

    def tearDown(self):
        if self._saved is None:
            sys.modules.pop("requests", None)
        else:
            sys.modules["requests"] = self._saved

    def export(self):
        out = io.StringIO()
        with redirect_stdout(out):
            try:
                return self.ce.qualtrics_export("student", "SV_x", False, sleep=self.slept.append), out.getvalue(), None
            except SystemExit as e:
                return None, out.getvalue(), str(e.code)

    def good(self):
        return [Resp(payload={"result": {"progressId": "p"}}), Resp(payload={"result": {"status": "complete", "fileId": "f"}}),
                Resp(content=zipped([{"responseId": "R_1"}]))]

    def test_no_trouble_means_three_requests_and_no_waiting(self):
        self.script = self.good()
        rows, log, err = self.export()
        self.assertEqual(len(rows), 1)
        self.assertEqual((len(self.calls), self.slept, log, err), (3, [], "", None))

    def test_429_then_success_starts_one_export(self):
        self.script = [refusal(), refusal()] + self.good()
        rows, log, err = self.export()
        self.assertEqual(len(rows), 1)
        self.assertEqual(self.slept, [20, 45])
        self.assertEqual(sum(1 for m, u in self.calls if m == "POST"), 3)      # two refused, one accepted
        self.assertIn("429", log)

    def test_retry_after_header_is_respected_and_capped(self):
        self.script = [refusal(headers={"Retry-After": "70"}), refusal(headers={"Retry-After": "9999"})] + self.good()
        self.export()
        self.assertEqual(self.slept, [70, 300])

    def test_persistent_429_gives_up_after_five_tries(self):
        self.script = [refusal()] * 10
        rows, log, err = self.export()
        self.assertIsNone(rows)
        self.assertEqual(len(self.calls), 5)
        self.assertEqual(self.slept, [20, 45, 90, 120])
        self.assertIn("429", err)
        self.assertIn("nothing was published", err)

    def test_waiting_is_capped_across_the_whole_run(self):
        self.script = [refusal()] * 4 + self.good() + [refusal()] * 10         # first export recovers late, second never does
        self.export()
        rows, log, err = self.export()
        self.assertIsNone(rows)
        self.assertLessEqual(sum(self.slept), self.ce.RETRY_BUDGET)
        self.assertIn("no waiting time left", err)

    def test_server_error_and_timeout_are_retried(self):
        self.script = [refusal(500), Timeout(), ConnectionError_()] + self.good()
        rows, log, err = self.export()
        self.assertEqual((len(rows), err), (1, None))

    def test_other_errors_fail_at_once(self):
        self.script = [refusal(401)]
        rows, log, err = self.export()
        self.assertEqual((len(self.calls), self.slept), (1, []))
        self.assertIn("401", err)

    def test_nothing_from_the_response_body_is_logged(self):
        secret = Resp(429, {"meta": {"error": {"errorMessage": "Too many requests"}}, "result": {"email": "someone@example.org"}})
        self.script = [secret] * 10
        rows, log, err = self.export()
        self.assertNotIn("example.org", log + err)
        self.assertNotIn("not-a-token", log + err)


if __name__ == "__main__":
    unittest.main()
