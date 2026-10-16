"""Server tests. Stripe and Anthropic are faked by replacing server.http_request: no real network calls.
Run: python3 -m unittest discover -s tests -p 'test_*.py'
"""
import http.client
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import server  # noqa: E402

STRIPE_KEY = "sk_test_SECRET_STRIPE_VALUE_123"
ANTHROPIC_KEY = "sk-ant-SECRET_ANTHROPIC_VALUE_456"
WORKSPACE = "wrkspc_SECRET_WS_789"


def rating_json(n):
    return json.dumps({"rating": "IM", "floor": "IL", "ceiling": "IH", "rationale": "Stub.",
                       "per_prompt": [{"n": i + 1, "level_targeted": "IM", "kind": "level_check", "meets": "fully",
                                       "note": "ok"} for i in range(n)]})


class FakeUpstream:
    def __init__(self):
        self.calls = []
        self.sessions = {}
        self.anthropic = (200, None)   # (status, text); text None -> a valid rating
        self.block = None              # threading.Event to hold the Anthropic call open
        self.created = 0

    def __call__(self, method, url, headers, body=None, timeout=60):
        self.calls.append({"method": method, "url": url, "headers": dict(headers), "body": body})
        if url.startswith("https://api.stripe.com/v1/prices"):
            if method == "GET":
                return 200, b'{"data": []}'
            return 200, b'{"id": "price_fake_1"}'
        if url == "https://api.stripe.com/v1/checkout/sessions" and method == "POST":
            self.created += 1
            sid = "cs_test_fakeSession%04d" % self.created
            return 200, json.dumps({"id": sid, "url": "https://checkout.stripe.com/c/pay/" + sid}).encode()
        if url.startswith("https://api.stripe.com/v1/checkout/sessions/") and method == "GET":
            sid = url.rsplit("/", 1)[1]
            if sid not in self.sessions:
                return 404, b'{"error": {"type": "invalid_request_error", "message": "No such session"}}'
            return 200, json.dumps(dict(self.sessions[sid], id=sid)).encode()
        if url == server.ANTHROPIC_URL:
            if self.block:
                self.block.wait(10)
            status, text = self.anthropic
            if status != 200:
                return status, b'{"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}'
            req = json.loads(body)
            n = req["messages"][0]["content"].count("--- Prompt ")
            if text == "REFUSAL":
                return 200, json.dumps({"content": [], "stop_reason": "refusal"}).encode()
            return 200, json.dumps({"content": [{"type": "text", "text": text if text is not None else rating_json(n)}],
                                    "stop_reason": "end_turn", "usage": {"input_tokens": 10, "output_tokens": 5}}).encode()
        raise AssertionError("unexpected outbound call " + method + " " + url)


class Base(unittest.TestCase):
    def setUp(self):
        self.env = dict(os.environ)
        for k in ("STRIPE_PRICE_ID", "ANTHROPIC_WORKSPACE_ID", "TRUST_PROXY", "RAILWAY_ENVIRONMENT"):
            os.environ.pop(k, None)
        os.environ.update({"STRIPE_SECRET_KEY": STRIPE_KEY, "ANTHROPIC_API_KEY": ANTHROPIC_KEY,
                           "PUBLIC_BASE_URL": "https://tests.example.com"})
        self.fake = FakeUpstream()
        self._http = server.http_request
        server.http_request = self.fake
        self._log = server.log
        self.logs = []
        server.log = lambda m: self.logs.append(m)
        self._limits = dict(server.LIMITS)
        server._price_cache["id"] = None
        self.tmp = tempfile.mkdtemp(prefix="lpt-test-")
        self.srv = server.make_server(0, "127.0.0.1", self.tmp)
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        self.bodies = []

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        server.http_request = self._http
        server.log = self._log
        server.LIMITS.clear()
        server.LIMITS.update(self._limits)
        os.environ.clear()
        os.environ.update(self.env)
        shutil.rmtree(self.tmp, ignore_errors=True)
        # No secret may ever leave the server, in any response body or log line.
        blob = "\n".join(self.logs) + "\n".join(self.bodies)
        for secret in (STRIPE_KEY, ANTHROPIC_KEY, WORKSPACE):
            self.assertNotIn(secret, blob)

    def req(self, method, path, body=None, headers=None, raw=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        h = dict(headers or {})
        if data is not None:
            h.setdefault("Content-Type", "application/json")
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        b = r.read()
        c.close()
        self.bodies.append(b.decode("utf-8", "replace"))
        try:
            j = json.loads(b) if b and r.getheader("Content-Type", "").startswith("application/json") else None
        except ValueError:
            j = None
        return r.status, j, b, r

    def paid_session(self, sid="cs_test_paidSession0001"):
        self.fake.sessions[sid] = {"payment_status": "paid", "metadata": {"product": server.PRODUCT_TAG}}
        return sid

    def new_code(self):
        st, j, _, _ = self.req("POST", "/api/redeem", {"session_id": self.paid_session()})
        self.assertEqual(st, 200)
        return j["code"]

    def answers(self, n=14):
        ids = [pid for pid in server.exam_bank()][:n]
        return [{"n": i + 1, "id": pid, "response": "Respuesta numero %d." % (i + 1)} for i, pid in enumerate(ids)]

    def anthropic_calls(self):
        return [c for c in self.fake.calls if c["url"] == server.ANTHROPIC_URL]


class CheckoutTests(Base):
    def test_checkout_creates_session_with_looked_up_price(self):
        st, j, _, _ = self.req("POST", "/api/checkout", {})
        self.assertEqual(st, 200)
        self.assertTrue(j["url"].startswith("https://checkout.stripe.com/"))
        urls = [c["method"] + " " + c["url"].split("?")[0] for c in self.fake.calls]
        self.assertEqual(urls, ["GET https://api.stripe.com/v1/prices", "POST https://api.stripe.com/v1/prices",
                                "POST https://api.stripe.com/v1/checkout/sessions"])
        create_price = self.fake.calls[1]["body"].decode()
        self.assertIn("unit_amount=1000", create_price)
        self.assertIn("currency=usd", create_price)
        self.assertIn("Spanish+speaking+test", create_price)
        self.assertIn("product_data%5Btax_code%5D=txcd_20060058", create_price)
        self.assertIn("tax_behavior=inclusive", create_price)
        sess = self.fake.calls[2]["body"].decode()
        self.assertIn("mode=payment", sess)
        self.assertIn("managed_payments%5Benabled%5D=true", sess)
        self.assertTrue(self.fake.calls[2]["headers"]["Stripe-Version"])
        self.assertIn("price_fake_1", sess)
        self.assertIn("success_url=https%3A%2F%2Ftests.example.com%2Fspeaking.html%3Fsession_id%3D%7BCHECKOUT_SESSION_ID%7D", sess)
        self.assertIn("metadata%5Bproduct%5D=lpt_speaking_test", sess)
        self.assertEqual(self.fake.calls[2]["headers"]["Authorization"], "Bearer " + STRIPE_KEY)
        # second checkout reuses the cached price
        self.req("POST", "/api/checkout", {})
        self.assertEqual(len(self.fake.calls), 4)

    def test_checkout_uses_configured_price(self):
        os.environ["STRIPE_PRICE_ID"] = "price_configured"
        st, _, _, _ = self.req("POST", "/api/checkout", {})
        self.assertEqual(st, 200)
        self.assertEqual(len(self.fake.calls), 1)
        self.assertIn("price_configured", self.fake.calls[0]["body"].decode())

    def test_checkout_without_stripe_key_is_503(self):
        os.environ.pop("STRIPE_SECRET_KEY")
        st, j, _, _ = self.req("POST", "/api/checkout", {})
        self.assertEqual(st, 503)
        self.assertEqual(self.fake.calls, [])


class RedeemTests(Base):
    def test_unpaid_session_is_refused(self):
        self.fake.sessions["cs_test_unpaid0001"] = {"payment_status": "unpaid", "metadata": {"product": server.PRODUCT_TAG}}
        st, j, _, _ = self.req("POST", "/api/redeem", {"session_id": "cs_test_unpaid0001"})
        self.assertEqual(st, 402)
        self.assertNotIn("code", j)

    def test_paid_session_gives_one_code_idempotently(self):
        sid = self.paid_session()
        st, j, _, _ = self.req("POST", "/api/redeem", {"session_id": sid})
        self.assertEqual(st, 200)
        self.assertRegex(j["code"], r"^[%s]{4}-[%s]{4}$" % (server.CODE_ALPHABET, server.CODE_ALPHABET))
        self.assertEqual(j["status"], "unused")
        calls = len(self.fake.calls)
        st2, j2, _, _ = self.req("POST", "/api/redeem", {"session_id": sid})
        self.assertEqual((st2, j2["code"]), (200, j["code"]))
        self.assertEqual(len(self.fake.calls), calls, "a repeat redeem must not call Stripe again")
        self.assertEqual(len(self.srv.store.data["codes"]), 1)

    def test_other_product_and_bad_ids_are_refused(self):
        self.fake.sessions["cs_test_other0001"] = {"payment_status": "paid", "metadata": {"product": "something_else"}}
        self.assertEqual(self.req("POST", "/api/redeem", {"session_id": "cs_test_other0001"})[0], 403)
        for bad in ("", "cs_test_../../x", "pi_123", None, 5, "cs_test_a/b"):
            self.assertEqual(self.req("POST", "/api/redeem", {"session_id": bad})[0], 400, bad)
        self.assertEqual(self.req("POST", "/api/redeem", {"session_id": "cs_test_missing0001"})[0], 502)

    def test_store_survives_restart_and_writes_atomically(self):
        code = self.new_code()
        again = server.Store(self.tmp)
        self.assertIn(code.replace("-", ""), again.data["codes"])
        self.assertEqual([f for f in os.listdir(self.tmp) if f.endswith(".tmp")], [])


class CodeAndGradeTests(Base):
    def test_code_status_and_lookup_forms(self):
        code = self.new_code()
        for form in (code, code.lower(), code.replace("-", ""), " " + code + " "):
            st, j, _, _ = self.req("GET", "/api/code/" + form.replace(" ", "%20"))
            self.assertEqual((st, j["status"]), (200, "unused"), form)
        self.assertEqual(self.req("GET", "/api/code/AAAA-AAAA")[0], 404)
        self.assertEqual(self.req("GET", "/api/code/../../etc")[0], 404)

    def test_grade_refuses_missing_fake_and_malformed(self):
        server.LIMITS["grade"] = (100, 600)
        code = self.new_code()
        a = self.answers()
        self.assertEqual(self.req("POST", "/api/grade", {"form": 3, "answers": a})[0], 403)
        self.assertEqual(self.req("POST", "/api/grade", {"code": "AAAA-AAAA", "form": 3, "answers": a})[0], 403)
        self.assertEqual(self.req("POST", "/api/grade", {"code": code, "form": 9, "answers": a})[0], 400)
        self.assertEqual(self.req("POST", "/api/grade", {"code": code, "form": "3", "answers": a})[0], 400)
        self.assertEqual(self.req("POST", "/api/grade", {"code": code, "form": 3, "answers": []})[0], 400)
        too_many = a + [{"n": 15, "id": list(server.exam_bank())[20], "response": "x"},
                        {"n": 16, "id": list(server.exam_bank())[21], "response": "x"}]
        self.assertEqual(self.req("POST", "/api/grade", {"code": code, "form": 3, "answers": too_many})[0], 400)
        long_one = [dict(a[0], response="x" * (server.MAX_ANSWER_CHARS + 1))] + a[1:]
        self.assertEqual(self.req("POST", "/api/grade", {"code": code, "form": 3, "answers": long_one})[1]["error"], "answer-too-long")
        fake_id = [dict(a[0], id="not-a-prompt")] + a[1:]
        self.assertEqual(self.req("POST", "/api/grade", {"code": code, "form": 3, "answers": fake_id})[0], 400)
        dup = [a[0], dict(a[1], n=1)]
        self.assertEqual(self.req("POST", "/api/grade", {"code": code, "form": 3, "answers": dup})[0], 400)
        big = json.dumps({"code": code, "form": 3, "answers": a, "pad": "x" * server.MAX_GRADE_BODY}).encode()
        self.assertEqual(self.req("POST", "/api/grade", raw=big)[0], 413)
        self.assertEqual(self.req("POST", "/api/grade", raw=b"not json")[0], 400)
        self.assertEqual(self.anthropic_calls(), [], "nothing invalid may reach Anthropic")
        self.assertEqual(self.req("GET", "/api/code/" + code)[1]["status"], "unused")

    def test_failure_does_not_spend_then_success_spends_and_resume_returns_result(self):
        code = self.new_code()
        os.environ["ANTHROPIC_WORKSPACE_ID"] = WORKSPACE
        self.fake.anthropic = (529, None)
        st, j, _, _ = self.req("POST", "/api/grade", {"code": code, "form": 3, "answers": self.answers()})
        self.assertEqual((st, j["error"]), (502, "grading-failed"))
        st, info, _, _ = self.req("GET", "/api/code/" + code)
        self.assertEqual(info["status"], "in_progress")
        self.assertEqual(len(info["detail"]), 14)
        self.assertNotIn("rating", info)

        # The server builds the request: same model, effort, system prompt and message shape as before.
        call = self.anthropic_calls()[0]
        req = json.loads(call["body"])
        self.assertEqual((req["model"], req["max_tokens"], req["output_config"]), ("claude-opus-5", 16000, {"effort": "medium"}))
        self.assertEqual(req["system"], server.RATER_SYSTEM)
        user = req["messages"][0]["content"]
        self.assertTrue(user.startswith("Form sat: Form 3, printable range NL-AL (Novice Low through Advanced Low)."))
        self.assertEqual(user.count("--- Prompt "), 14)
        first = server.exam_bank()[self.answers()[0]["id"]]
        self.assertIn("Prompt (Spanish): " + first["promptEs"], user)
        self.assertIn("Candidate response: Respuesta numero 1.", user)
        self.assertEqual(call["headers"]["x-api-key"], ANTHROPIC_KEY)
        self.assertEqual(call["headers"]["anthropic-version"], "2023-06-01")
        self.assertEqual(call["headers"]["anthropic-workspace-id"], WORKSPACE)

        # Retry with no answers re-rates the saved ones.
        self.fake.anthropic = (200, None)
        st, j, _, _ = self.req("POST", "/api/grade", {"code": code})
        self.assertEqual((st, j["status"], j["rating"]["rating"]), (200, "spent", "IM"))
        self.assertEqual(len(j["detail"]), 14)
        st, info, _, _ = self.req("GET", "/api/code/" + code)
        self.assertEqual((info["status"], info["rating"]["rating"], len(info["detail"])), ("spent", "IM", 14))
        # Spent: refused, and Anthropic is not called again.
        n = len(self.anthropic_calls())
        st, j, _, _ = self.req("POST", "/api/grade", {"code": code, "form": 3, "answers": self.answers()})
        self.assertEqual((st, j["error"]), (403, "spent"))
        self.assertEqual(len(self.anthropic_calls()), n)

    def test_refusal_and_bad_json_do_not_spend(self):
        code = self.new_code()
        for bad in ("REFUSAL", "not json at all", '{"rating": "XX"}'):
            self.fake.anthropic = (200, bad)
            st, _, _, _ = self.req("POST", "/api/grade", {"code": code, "form": 2, "answers": self.answers()})
            self.assertEqual(st, 502, bad)
        self.assertEqual(self.req("GET", "/api/code/" + code)[1]["status"], "in_progress")
        self.fake.anthropic = (200, "```json\n" + rating_json(14) + "\n```")
        self.assertEqual(self.req("POST", "/api/grade", {"code": code, "form": 2, "answers": self.answers()})[0], 200)

    def test_attempts_are_capped(self):
        code = self.new_code()
        self.fake.anthropic = (500, None)
        for _ in range(server.MAX_GRADE_ATTEMPTS):
            self.assertEqual(self.req("POST", "/api/grade", {"code": code, "form": 3, "answers": self.answers()})[0], 502)
        self.assertEqual(self.req("POST", "/api/grade", {"code": code, "form": 3, "answers": self.answers()})[0], 429)
        self.assertEqual(len(self.anthropic_calls()), server.MAX_GRADE_ATTEMPTS)

    def test_concurrent_grade_is_refused(self):
        code = self.new_code()
        self.fake.block = threading.Event()
        results = []
        t = threading.Thread(target=lambda: results.append(
            self.req("POST", "/api/grade", {"code": code, "form": 3, "answers": self.answers()})[0]))
        t.start()
        for _ in range(100):
            if self.anthropic_calls():
                break
            time.sleep(0.02)
        self.assertEqual(self.req("GET", "/api/code/" + code)[1]["status"], "in_progress")
        self.assertEqual(self.req("POST", "/api/grade", {"code": code, "form": 3, "answers": self.answers()})[0], 409)
        self.fake.block.set()
        t.join(10)
        self.assertEqual(results, [200])
        self.assertEqual(len(self.anthropic_calls()), 1)


class LimitsAndStaticTests(Base):
    def test_rate_limit(self):
        server.LIMITS["code"] = (3, 600)
        codes = [self.req("GET", "/api/code/AAAA-AAAA")[0] for _ in range(5)]
        self.assertEqual(codes, [404, 404, 404, 429, 429])
        server.LIMITS["api"] = (2, 60)
        self.assertEqual(self.req("POST", "/api/checkout", {})[0], 429)

    def test_forwarded_for_only_trusted_behind_proxy(self):
        server.LIMITS["code"] = (2, 600)
        spoof = lambda i: {"X-Forwarded-For": "10.0.0.%d" % i}
        got = [self.req("GET", "/api/code/AAAA-AAAA", headers=spoof(i))[0] for i in range(3)]
        self.assertEqual(got[-1], 429, "spoofed X-Forwarded-For must not dodge the limit when not behind a proxy")
        os.environ["TRUST_PROXY"] = "1"
        got = [self.req("GET", "/api/code/AAAA-AAAA", headers=spoof(i + 10))[0] for i in range(3)]
        self.assertEqual(got, [404, 404, 404])

    def test_static_serving_and_traversal(self):
        st, _, body, r = self.req("GET", "/")
        self.assertEqual(st, 200)
        self.assertIn(b"Language Proficiency Practice Tests", body)
        self.assertNotIn(b"old-address", body, "the old-address forward must be stripped on the new domain")
        self.assertNotIn(b"http-equiv=\"refresh\"", body)
        self.assertEqual(r.getheader("X-Content-Type-Options"), "nosniff")
        for ok in ("/speaking.html", "/terms.html", "/js/paid.js", "/css/tokens.css", "/content/prompts.json", "/favicon.svg"):
            self.assertEqual(self.req("GET", ok)[0], 200, ok)
        for bad in ("/server.py", "/../server.py", "/%2e%2e/server.py", "/js/../server.py", "/js/%2e%2e/%2e%2e/etc/passwd",
                    "/.git/config", "/data/codes.json", "/tests/test_server.py", "/README.md", "/Procfile",
                    "/js/..%2fserver.py", "/js/%5c..%5cserver.py", "/content/.hidden", "/js/", "/etc/passwd",
                    "//etc/passwd", "/js/paid.js%00.png"):
            self.assertEqual(self.req("GET", bad)[0], 404, bad)

    def test_range_requests_for_audio(self):
        audio = sorted(f for f in os.listdir(os.path.join(server.ROOT, "audio")) if f.endswith(".mp3"))[0]
        size = os.path.getsize(os.path.join(server.ROOT, "audio", audio))
        st, _, body, r = self.req("GET", "/audio/" + audio, headers={"Range": "bytes=0-99"})
        self.assertEqual((st, len(body), r.getheader("Content-Range")), (206, 100, "bytes 0-99/%d" % size))
        self.assertEqual(self.req("GET", "/audio/" + audio, headers={"Range": "bytes=%d-" % (size + 5)})[0], 416)
        st, _, body, _ = self.req("GET", "/audio/" + audio)
        self.assertEqual((st, len(body)), (200, size))

    def test_unknown_routes_and_methods(self):
        self.assertEqual(self.req("GET", "/api/anything")[0], 404)
        self.assertEqual(self.req("POST", "/api/anything", {})[0], 404)
        self.assertEqual(self.req("PUT", "/api/grade", {})[0], 405)
        self.assertEqual(self.req("GET", "/api/health")[1], {"ok": True, "payments": True, "grading": True})

    def test_logs_redact_codes_and_queries(self):
        code = self.new_code()
        self.req("GET", "/api/code/" + code)
        self.req("GET", "/speaking.html?session_id=cs_test_paidSession0001")
        joined = "\n".join(self.logs)
        self.assertNotIn(code, joined)
        self.assertNotIn("cs_test_paidSession0001", joined)
        self.assertIn("/api/code/[code]", joined)


if __name__ == "__main__":
    unittest.main()
