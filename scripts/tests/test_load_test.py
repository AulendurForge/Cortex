"""Exercise response validation and overload reporting without inference."""
import io
import json
from types import SimpleNamespace
from unittest import TestCase, mock
from urllib.parse import urlsplit

from scripts import load_test


class LoadChecks(TestCase):
    def test_stream_requires_text_and_terminator(self):
        content = b'data: {"choices":[{"delta":{"content":"ok"}}]}\n'
        done = b'data: [DONE]\n'
        role = b'data: {"choices":[{"delta":{"role":"assistant","content":null}}]}'
        self.assertGreaterEqual(load_test.stream_reply([role, content, done], 0), 0)
        for events in ([done], [content], [b'data: {"error":"failed"}', done]):
            with self.assertRaises(ValueError):
                load_test.stream_reply(events, 0)

    def test_embedding_batch(self):
        body = {"data": [{"index": 0, "embedding": [1, 0]}, {"index": 1, "embedding": [0, 1]}]}
        load_test.validate(body, "embed")
        for vec in ([0], [1, 0], [1, float("nan")]):
            body["data"][1]["embedding"] = vec
            with self.assertRaises(ValueError):
                load_test.validate(body, "embed")

    def test_throttling_is_explicit_and_requires_real_success(self):
        args = SimpleNamespace(model="fixture", task="chat", requests=2, concurrency=1, timeout=2)
        for allow, codes, passed in [(True, (200, 429), True), (False, (200, 429), False),
                                     (True, (429, 429), False), (True, (200, 500), False)]:
            args.allow_throttling = allow
            replies = []
            for status in codes:
                reply = io.BytesIO(json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode())
                reply.status = status
                replies.append(reply)
            with mock.patch.object(load_test.http.client, "HTTPConnection") as conn:
                conn.return_value.getresponse.side_effect = replies
                result = load_test.run(args, urlsplit("http://127.0.0.1:8084"), "fixture")
            self.assertEqual(result["passed"], passed)
            self.assertEqual(sum(result["results"].values()), 2)

    def test_percentiles(self):
        self.assertEqual(load_test.distribution([.009, .002, .001]),
                         {"p50": 2.0, "p95": 9.0, "p99": 9.0, "p100": 9.0})
