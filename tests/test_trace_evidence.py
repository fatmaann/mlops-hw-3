import unittest

from tools.check_environment import trace_present


class TraceEvidenceTests(unittest.TestCase):
    def test_empty_successful_json_is_not_trace_evidence(self) -> None:
        for payload in ({}, {"data": []}, {"result": {}}, {"result": {"resourceSpans": []}}):
            self.assertFalse(trace_present(payload, "trace", "span"))

    def test_only_the_sent_trace_and_span_are_evidence(self) -> None:
        payload = {
            "result": {
                "resourceSpans": [
                    {"scopeSpans": [{"spans": [{"traceId": "trace", "spanId": "span"}]}]}
                ]
            }
        }
        self.assertTrue(trace_present(payload, "trace", "span"))
        self.assertFalse(trace_present(payload, "other-trace", "span"))
        self.assertFalse(trace_present(payload, "trace", "other-span"))


if __name__ == "__main__":
    unittest.main()
