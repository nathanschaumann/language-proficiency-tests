"""Run the real server with Stripe and Anthropic faked, for the browser check (tests/e2e.mjs).
Usage: python3 tests/fake_server.py PORT DATA_DIR
Checkout sessions are created already paid; the browser check plays the part of the Stripe page.
Every faked upstream call is appended to DATA_DIR/upstream-calls.jsonl (no headers, so no keys).
Nothing here is imported by server.py; production never sees these fakes."""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import server  # noqa: E402

PORT, DATA = int(sys.argv[1]), sys.argv[2]
os.environ.update({"STRIPE_SECRET_KEY": "sk_test_FAKE", "ANTHROPIC_API_KEY": "sk-ant-FAKE",
                   "PUBLIC_BASE_URL": "http://127.0.0.1:%d" % PORT, "STRIPE_PRICE_ID": "price_fake"})
paid = set()
count = [0]


def record(kind, extra):
    with open(os.path.join(DATA, "upstream-calls.jsonl"), "a") as f:
        f.write(json.dumps(dict(extra, kind=kind)) + "\n")


def fake(method, url, headers, body=None, timeout=60):
    if url == "https://api.stripe.com/v1/checkout/sessions" and method == "POST":
        count[0] += 1
        sid = "cs_test_e2eSession%04d" % count[0]
        paid.add(sid)
        record("stripe-create", {})
        # tests/e2e.mjs intercepts this Stripe address in Chrome and sends the browser to the success URL.
        return 200, json.dumps({"id": sid, "url": "https://checkout.stripe.com/c/pay/" + sid}).encode()
    if url.startswith("https://api.stripe.com/v1/checkout/sessions/"):
        sid = url.rsplit("/", 1)[1]
        record("stripe-get", {})
        return 200, json.dumps({"id": sid, "payment_status": "paid" if sid in paid else "unpaid",
                                "metadata": {"product": server.PRODUCT_TAG}}).encode()
    if url == server.ANTHROPIC_URL:
        req = json.loads(body)
        user = req["messages"][0]["content"]
        n = user.count("--- Prompt ")
        record("anthropic", {"model": req["model"], "max_tokens": req["max_tokens"], "prompts": n,
                             "form_line": user.split("\n", 1)[0]})
        text = json.dumps({"rating": "IM", "floor": "IL", "ceiling": "IH", "rationale": "Stubbed rationale for the test.",
                           "per_prompt": [{"n": i + 1, "level_targeted": "IM", "kind": "level_check", "meets": "fully",
                                           "note": "Stub note."} for i in range(n)]})
        return 200, json.dumps({"content": [{"type": "text", "text": text}], "stop_reason": "end_turn",
                                "usage": {"input_tokens": 1000, "output_tokens": 800}}).encode()
    raise RuntimeError("unexpected upstream call")


server.http_request = fake
srv = server.make_server(PORT, "127.0.0.1", DATA)
srv.serve_forever()
