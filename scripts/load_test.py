"""Bounded functional load test for a disposable Cortex gateway. Standard library only."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import math
import os
import time
from urllib.parse import urlsplit


def distribution(values):
    ordered = sorted(values)
    if not ordered:
        return {}
    return {f"p{p}": round(1000 * ordered[math.ceil(p * len(ordered) / 100) - 1], 2)
            for p in (50, 95, 99, 100)}


def stream_reply(lines, start):
    first = None
    for raw in lines:
        line = raw.strip()
        if not line.startswith(b"data:"):
            continue
        data = line[5:].strip()
        if data == b"[DONE]":
            if first is None:
                raise ValueError("no reply text")
            return first
        event = json.loads(data)
        if event.get("error"):
            raise ValueError("stream error")
        for choice in event.get("choices", []):
            text = choice.get("delta", {}).get("content")
            if first is None and isinstance(text, str) and text.strip():
                first = time.monotonic() - start
    raise ValueError("incomplete stream")


def validate(body, task):
    if task == "chat":
        if not body["choices"][0]["message"]["content"].strip():
            raise ValueError("no reply text")
    else:
        items = body["data"]
        if [x["index"] for x in items] != [0, 1]:
            raise ValueError("incorrect batch")
        a, b = (x["embedding"] for x in items)
        if not a or len(a) != len(b) or a == b or not all(map(math.isfinite, a + b)):
            raise ValueError("invalid vectors")


def run(args, url, key):
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    embed = args.task == "embed"
    endpoint = "/v1/embeddings" if embed else "/v1/chat/completions"

    def worker(offset):
        results = []
        conn = http.client.HTTPConnection(url.hostname, url.port or 80, timeout=args.timeout)
        try:
            for i in range(offset, args.requests, args.concurrency):
                payload = {"model": args.model}
                if embed:
                    payload["input"] = [f"green apples {i}", f"distant stars {i}"]
                else:
                    payload.update(stream=args.task == "stream", max_tokens=32, temperature=0,
                                   messages=[{"role": "user", "content": f"Test {i}. Say hello in one sentence."}])
                start = time.monotonic()
                first = None
                try:
                    conn.request("POST", endpoint, json.dumps(payload), headers)
                    with conn.getresponse() as reply:
                        status = str(reply.status)
                        if reply.status != 200:
                            reply.read()
                        elif args.task == "stream":
                            first = stream_reply(reply, start)
                            reply.read()
                        else:
                            validate(json.load(reply), args.task)
                except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, IndexError, AttributeError) as exc:
                    conn.close()
                    status = type(exc).__name__
                results.append((status, time.monotonic() - start, first))
        finally:
            conn.close()
        return results

    start = time.monotonic()
    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        rows = [row for batch in pool.map(worker, range(args.concurrency)) for row in batch]
    duration = time.monotonic() - start
    counts = Counter(row[0] for row in rows)
    allowed = {"200", "429"} if args.allow_throttling else {"200"}
    ok = counts["200"] > 0 and set(counts) <= allowed and len(rows) == args.requests
    return {"passed": ok, "model": args.model, "task": args.task, "requests": args.requests,
            "concurrency": args.concurrency, "results": counts, "elapsed_s": round(duration, 3),
            "successful_requests_per_s": round(counts["200"] / duration, 2),
            "latency_ms": distribution([t for status, t, _ in rows if status == "200"]),
            "first_text_ms": distribution([t for status, _, t in rows if status == "200" and t is not None])}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gateway", default=os.getenv("CORTEX_GATEWAY_URL", "http://127.0.0.1:8084"))
    parser.add_argument("--model", required=True)
    parser.add_argument("--task", choices=["chat", "stream", "embed"], required=True)
    parser.add_argument("--requests", type=int, default=20)
    parser.add_argument("--concurrency", type=int, default=2)
    parser.add_argument("--timeout", type=int, default=90)
    parser.add_argument("--allow-throttling", action="store_true", help="Accept HTTP 429 alongside successful responses")
    args = parser.parse_args()
    url = urlsplit(args.gateway)
    if (url.scheme != "http" or url.hostname not in {"127.0.0.1", "::1", "localhost"}
            or url.username is not None or url.path not in {"", "/"} or url.query or url.fragment):
        parser.error("use the loopback HTTP origin of the test gateway")
    if not 1 <= args.concurrency <= min(args.requests, 32) or args.requests > 10000 or not 1 <= args.timeout <= 600:
        parser.error("use 1–10000 requests, 1–32 workers up to request count and a 1–600 second timeout")
    key = os.getenv("CORTEX_API_KEY")
    if not key:
        parser.error("set CORTEX_API_KEY to a disposable test key")
    result = run(args, url, key)
    print(json.dumps(result, sort_keys=True))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
