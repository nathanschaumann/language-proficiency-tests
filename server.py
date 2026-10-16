#!/usr/bin/env python3
"""Language Proficiency Practice Tests: static site + a few fixed API routes.

Python 3 standard library only. Serves the site and:
  GET  /api/health          liveness (and whether payments/grading are configured, as booleans)
  POST /api/checkout        create a Stripe Checkout Session for one speaking test, return its url
  POST /api/redeem          {session_id} -> one test code per paid session (idempotent)
  GET  /api/code/<code>     status of a code: unused / in_progress / spent (+ saved answers and result)
  POST /api/grade           {code, form, answers} -> rate the sitting with Claude; spends the code on success

All secrets come from environment variables (see README.md). Nothing here forwards arbitrary requests:
the only outbound calls are server-built Stripe and Anthropic requests.
"""
import collections
import json
import mimetypes
import os
import posixpath
import re
import secrets
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.abspath(__file__))

# ---- What the static side may serve ------------------------------------------------------------
STATIC_FILES = {"index.html", "speaking.html", "results.html", "terms.html", "og.png", "favicon.svg"}
STATIC_DIRS = {"css", "js", "content", "audio", "sample"}
OLD_ADDRESS_BLOCK = re.compile(r"<!--old-address-->.*?<!--/old-address-->", re.S)

# ---- Limits -------------------------------------------------------------------------------------
MAX_ANSWERS = 15            # 14 test questions, plus room for one optional sample
MAX_ANSWER_CHARS = 3000     # about 90 seconds of fast speech is well under 2000 characters
MAX_GRADE_BODY = 100_000    # bytes
MAX_SMALL_BODY = 4_096      # bytes, for checkout/redeem
MAX_GRADE_ATTEMPTS = 8      # failed grader calls per code before we stop retrying automatically
# (limit, window seconds) per client IP. "api" applies to every /api request on top of the route's own.
LIMITS = {
    "api": (60, 60),
    "checkout": (10, 600),
    "redeem": (20, 600),
    "code": (30, 600),
    "grade": (10, 600),
}

# ---- Product / payment ---------------------------------------------------------------------------
PRODUCT_NAME = "Spanish speaking test"
PRODUCT_TAG = "lpt_speaking_test"
PRICE_LOOKUP_KEY = "lpt_speaking_test_usd_1000"
PRICE_CENTS = 1000
# Stripe Managed Payments (Stripe is merchant of record) needs an eligible tax code and a recent API
# version. "Training Services - Self-study Web-based"; price is tax-inclusive so buyers see a flat $10.
PRODUCT_TAX_CODE = "txcd_20060058"
STRIPE_API_VERSION = os.environ.get("STRIPE_API_VERSION", "").strip() or "2026-04-22.dahlia"
STRIPE_API = "https://api.stripe.com/v1"
SESSION_ID_RE = re.compile(r"^cs_(test|live)_[A-Za-z0-9]{8,200}$")

# ---- Codes ----------------------------------------------------------------------------------------
# No 0/O, 1/I/L, 2/Z, 5/S, 8/B: easy to read aloud and retype.
CODE_ALPHABET = "ACDEFGHJKMNPQRTUVWXY34679"
CODE_LEN = 8
CODE_RE = re.compile("^[" + CODE_ALPHABET + "]{%d}$" % CODE_LEN)

# ---- Grading: same prompts and model the browser used before this moved server-side ------------
ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"
RATE_MODEL = {"id": "claude-opus-5", "max_tokens": 16000, "effort": "medium"}
LEVEL_CODES = {"NL", "NM", "NH", "IL", "IM", "IH", "AL", "AM", "AH", "S"}

LEVEL_LINE = "Level codes: NL NM NH (Novice Low, Mid, High), IL IM IH (Intermediate), AL AM AH (Advanced), S (Superior)."

FORM_RANGES = {
    1: "NL-IL (Novice Low through Intermediate Low)",
    2: "NL-IH (Novice Low through Intermediate High)",
    3: "NL-AL (Novice Low through Advanced Low)",
    4: "IH-AH (Intermediate High through Advanced High; not ratable below IH)",
    5: "AL-Superior (Advanced Low through Superior; not ratable below AL)",
}

RATER_SYSTEM = "\n".join([
    "You are an experienced speaking-proficiency rater. You rate a spoken or typed sample in one language against a",
    "Novice-to-Superior scale with Low, Mid and High sublevels. This is a practice tool, so your rating is an informed",
    "estimate and never an official score. Follow these rules:",
    "",
    "1. RATE THE WHOLE SAMPLE HOLISTICALLY, not prompt by prompt. Weigh four things together: the Functions the speaker can",
    "   perform, the Accuracy of the language produced, the Context and content (topics, settings) handled, and the Text",
    "   type (words and phrases, sentences, paragraphs, extended discourse).",
    "",
    "2. FLOOR = the highest level the speaker sustains across all of those criteria, all of the time, shown across SEVERAL",
    "   prompts (the level-check prompts). One strong answer does not establish a floor.",
    "",
    "3. CEILING = shown by linguistic breakdown on the harder probe prompts one level up. Breakdown markers: losing control of",
    "   the time frame (narrating a past event in the present tense throughout), failing to sustain paragraph-length",
    "   discourse (falling back to strung-together simple sentences), vocabulary narrowing or borrowing from English, needing",
    "   a patient listener to be understood at all. If there is no breakdown anywhere in the sample, the rating tops out at",
    "   the test form's ceiling. Do not invent breakdown that is not there, and do not rate past the form's ceiling.",
    "",
    "4. SUBLEVEL. Low: holds the level only minimally. Mid: solid quantity and quality at the level, consistently, with some",
    "   features of the next level appearing. High: performs next-level functions much of the time but cannot sustain them.",
    "   Superior has no sublevels.",
    "",
    "5. FORM CAP. The form the candidate sat caps the printable range. Never print a rating above the form's ceiling:",
    "   Form 1 ceiling Intermediate Low. Form 2 ceiling Intermediate High. Form 3 ceiling Advanced Low.",
    "   Form 4 floor Intermediate High, ceiling Advanced High. Form 5 floor Advanced Low, ceiling Superior.",
    "",
    "6. REHEARSED OR MEMORIZED LANGUAGE IS DISCOUNTED. A memorized chunk is normal at Novice. An Intermediate or Advanced claim",
    "   built on a script or an obviously rehearsed monologue that does not hold up under a spontaneous probe is not credited.",
    "",
    "7. At Superior, a pattern of errors in basic structures caps the rating at Advanced. A personal anecdote answering an",
    "   abstract opinion prompt is Advanced evidence, not Superior evidence.",
    "",
    LEVEL_LINE,
    "",
    "For EVERY prompt, also write a short evidence note: which level it targeted, whether it was a level-check (routine,",
    "description, habit) or a probe (the harder comparison, complication, opinion or hypothetical prompt), and whether the",
    "response met the targeted level fully, minimally, or not.",
    "",
    "Respond with STRICT JSON ONLY, with no markdown fences and no prose before or after, in exactly this shape:",
    "{",
    '  "rating": "<level code>",',
    '  "floor": "<level code, the sustained floor>",',
    '  "ceiling": "<level code where breakdown appeared, or the form ceiling if none>",',
    '  "rationale": "<2-4 sentences: why this floor, why this ceiling, why this sublevel>",',
    '  "per_prompt": [',
    '    {"n": <int>, "level_targeted": "<level code>", "kind": "level_check" | "probe",',
    '     "meets": "fully" | "minimally" | "not", "note": "<one sentence of evidence>"}',
    "  ]",
    "}",
])

KIND_BY_TYPE = {
    "description": "level_check", "routine": "level_check", "roleplay_ask": "level_check",
    "experience": "probe", "comparison": "probe", "roleplay_solve": "probe", "roleplay_experience": "probe",
    "opinion": "probe", "hypothesize": "probe",
}


class UpstreamError(Exception):
    """A Stripe/Anthropic call failed. The message is safe to show; it never carries secrets."""


class ConfigError(Exception):
    pass


def log(msg):
    sys.stderr.write(time.strftime("%Y-%m-%dT%H:%M:%S ") + msg + "\n")
    sys.stderr.flush()


def http_request(method, url, headers, body=None, timeout=60):
    """The one outbound HTTP call. Returns (status, bytes). Tests replace this function."""
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return res.status, res.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise UpstreamError("network: " + type(e).__name__)


# ---- Stripe --------------------------------------------------------------------------------------
def stripe_call(method, path, params=None):
    key = os.environ.get("STRIPE_SECRET_KEY", "")
    if not key:
        raise ConfigError("payments are not configured")
    data = urllib.parse.urlencode(params or [], doseq=True)
    url = STRIPE_API + path
    body = None
    if method == "GET":
        if data:
            url += "?" + data
    else:
        body = data.encode()
    headers = {"Authorization": "Bearer " + key, "Content-Type": "application/x-www-form-urlencoded",
               "Stripe-Version": STRIPE_API_VERSION}
    status, raw = http_request(method, url, headers, body, timeout=30)
    try:
        obj = json.loads(raw.decode("utf-8") or "{}")
    except ValueError:
        obj = {}
    if status >= 400:
        err = (obj.get("error") or {}) if isinstance(obj, dict) else {}
        log("stripe %s %s -> %s (%s)" % (method, path.split("/")[1] if "/" in path else path, status, err.get("type", "?")))
        raise UpstreamError("payment provider error")
    return obj


_price_lock = threading.Lock()
_price_cache = {"id": None}


def price_id():
    pid = os.environ.get("STRIPE_PRICE_ID", "").strip()
    if pid:
        return pid
    with _price_lock:
        if _price_cache["id"]:
            return _price_cache["id"]
        found = stripe_call("GET", "/prices", [("lookup_keys[]", PRICE_LOOKUP_KEY), ("active", "true"), ("limit", "1")])
        items = found.get("data") or []
        if items:
            pid = items[0]["id"]
        else:
            made = stripe_call("POST", "/prices", [
                ("currency", "usd"), ("unit_amount", str(PRICE_CENTS)), ("lookup_key", PRICE_LOOKUP_KEY),
                ("tax_behavior", "inclusive"),
                ("product_data[name]", PRODUCT_NAME), ("product_data[tax_code]", PRODUCT_TAX_CODE)])
            pid = made["id"]
        _price_cache["id"] = pid
        return pid


# ---- Prompt bank -----------------------------------------------------------------------------------
_bank_lock = threading.Lock()
_bank = {}


def exam_bank():
    with _bank_lock:
        if not _bank:
            with open(os.path.join(ROOT, "content", "prompts.json"), encoding="utf-8") as f:
                data = json.load(f)
            for p in data.get("prompts", []):
                if p.get("usedBy") == "both" and isinstance(p.get("id"), str):
                    _bank[p["id"]] = p
        return _bank


# ---- Grading -------------------------------------------------------------------------------------
def build_rater_message(form, detail):
    lines = ["Form sat: Form %d, printable range %s." % (form, FORM_RANGES[form])]
    lines += ["", "Transcript, in administration order (prompt n, level targeted, prompt type, the Spanish"
              " prompt or English role-play instruction, the candidate's response):", ""]
    bank = exam_bank()
    for d in detail:
        p = bank.get(d["id"], {})
        lines.append("--- Prompt %d [%s / %s] ---" % (d["n"], d.get("level") or "?", d.get("type") or "?"))
        if p.get("promptEs"):
            lines.append("Prompt (Spanish): " + p["promptEs"])
        if p.get("promptEn"):
            lines.append("Prompt (English gloss/instruction): " + p["promptEn"])
        lines.append("Candidate response: " + (d.get("transcript") or "(no response given / silence)"))
        lines.append("")
    lines.append("Rate this sitting now. Output ONLY the strict JSON object described in your system instructions.")
    return "\n".join(lines)


def parse_model_json(text):
    text = (text or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.startswith("json"):
            text = text[4:]
        text = text.strip()
    return json.loads(text)


def rate_sitting(form, detail):
    key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not key:
        raise ConfigError("grading is not configured")
    headers = {"content-type": "application/json", "x-api-key": key, "anthropic-version": ANTHROPIC_VERSION}
    ws = os.environ.get("ANTHROPIC_WORKSPACE_ID", "").strip()
    if ws:
        headers["anthropic-workspace-id"] = ws
    body = json.dumps({
        "model": RATE_MODEL["id"],
        "max_tokens": RATE_MODEL["max_tokens"],
        "system": RATER_SYSTEM,
        "output_config": {"effort": RATE_MODEL["effort"]},
        "messages": [{"role": "user", "content": build_rater_message(form, detail)}],
    }).encode("utf-8")
    status, raw = http_request("POST", ANTHROPIC_URL, headers, body, timeout=300)
    if status != 200:
        log("anthropic -> %s" % status)
        raise UpstreamError("The grader is busy or unavailable. Your answers are saved; try again in a minute.")
    try:
        msg = json.loads(raw.decode("utf-8"))
    except ValueError:
        raise UpstreamError("The grader returned an unreadable reply. Try again.")
    if msg.get("stop_reason") == "refusal":
        log("anthropic -> refusal")
        raise UpstreamError("The grader declined this sitting. Try again, or email for help.")
    text = "".join(b.get("text", "") for b in (msg.get("content") or []) if b.get("type") == "text")
    try:
        rating = parse_model_json(text)
    except ValueError:
        raise UpstreamError("The grader did not return a valid rating. Try again.")
    if not isinstance(rating, dict) or rating.get("rating") not in LEVEL_CODES:
        raise UpstreamError("The rating had no level in it. Try again.")
    usage = msg.get("usage") or {}
    log("graded: in=%s out=%s" % (usage.get("input_tokens"), usage.get("output_tokens")))
    return rating


# ---- Code store ----------------------------------------------------------------------------------
def fmt_code(c):
    return c[:4] + "-" + c[4:]


def normalize_code(s):
    if not isinstance(s, str) or len(s) > 40:
        return None
    c = re.sub(r"[\s\-]", "", s).upper()
    return c if CODE_RE.match(c) else None


class Store:
    """Codes and their sittings in one JSON file. One lock around every read-modify-write;
    each save writes a temp file in the same folder, fsyncs it and renames it over the old one."""

    def __init__(self, data_dir):
        self.dir = data_dir
        os.makedirs(self.dir, exist_ok=True)
        self.path = os.path.join(self.dir, "codes.json")
        self.lock = threading.Lock()
        self.data = {"codes": {}, "sessions": {}}
        if os.path.exists(self.path):
            with open(self.path, encoding="utf-8") as f:
                self.data = json.load(f)
            self.data.setdefault("codes", {})
            self.data.setdefault("sessions", {})

    def _save(self):
        fd, tmp = tempfile.mkstemp(dir=self.dir, prefix=".codes-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def get(self, code):
        with self.lock:
            rec = self.data["codes"].get(code)
            return json.loads(json.dumps(rec)) if rec else None

    def code_for_session(self, session_id):
        with self.lock:
            return self.data["sessions"].get(session_id)

    def issue(self, session_id, meta):
        """Return the session's code, creating it once."""
        with self.lock:
            existing = self.data["sessions"].get(session_id)
            if existing:
                return existing
            while True:
                code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LEN))
                if code not in self.data["codes"]:
                    break
            self.data["codes"][code] = dict(meta, status="unused", created=int(time.time()), attempts=0)
            self.data["sessions"][session_id] = code
            self._save()
            return code

    def update(self, code, **fields):
        with self.lock:
            rec = self.data["codes"][code]
            rec.update(fields)
            self._save()
            return json.loads(json.dumps(rec))


class RateLimiter:
    def __init__(self):
        self.lock = threading.Lock()
        self.hits = {}

    def allow(self, key, limit, window):
        now = time.monotonic()
        with self.lock:
            q = self.hits.get(key)
            if q is None:
                if len(self.hits) > 20000:
                    self.hits = {k: v for k, v in self.hits.items() if v and v[-1] > now - 3600}
                q = self.hits[key] = collections.deque()
            while q and q[0] <= now - window:
                q.popleft()
            if len(q) >= limit:
                return False
            q.append(now)
            return True


# ---- HTTP handler ---------------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "lpt"
    sys_version = ""
    timeout = 60

    # -- logging: path only, query dropped, codes and session ids redacted
    def safe_path(self):
        p = urllib.parse.urlsplit(self.path).path
        p = re.sub(r"^/api/code/.*", "/api/code/[code]", p)
        return p[:200]

    def log_request(self, code="-", size="-"):
        log("%s %s %s" % (self.command, self.safe_path(), code))

    def log_error(self, fmt, *args):
        log("error %s %s" % (self.safe_path() if hasattr(self, "path") else "-", args[0] if args else ""))

    # -- helpers
    def client_ip(self):
        trust = os.environ.get("TRUST_PROXY") == "1" or bool(os.environ.get("RAILWAY_ENVIRONMENT"))
        xff = self.headers.get("X-Forwarded-For", "")
        if trust and xff:
            return xff.split(",")[-1].strip()[:64]
        return self.client_address[0]

    def common_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        self.send_header("X-Frame-Options", "DENY")

    def send_json(self, status, obj):
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.common_headers()
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(raw)

    def read_json(self, max_bytes):
        try:
            n = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            n = -1
        if n < 0:
            self.send_json(400, {"error": "bad-length"})
            return None
        if n > max_bytes:
            self.close_connection = True
            self.send_json(413, {"error": "too-large"})
            return None
        raw = self.rfile.read(n) if n else b"{}"
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self.send_json(400, {"error": "bad-json"})
            return None
        if not isinstance(obj, dict):
            self.send_json(400, {"error": "bad-json"})
            return None
        return obj

    def limited(self, bucket):
        ip = self.client_ip()
        lim = self.server.limiter
        a_lim, a_win = LIMITS["api"]
        b_lim, b_win = LIMITS[bucket]
        if not lim.allow(("api", ip), a_lim, a_win) or not lim.allow((bucket, ip), b_lim, b_win):
            self.send_json(429, {"error": "rate-limited", "detail": "Too many requests. Wait a few minutes and try again."})
            return True
        return False

    def base_url(self):
        env = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
        if env:
            return env
        host = self.headers.get("Host", "localhost")
        if not re.match(r"^[A-Za-z0-9.\-:\[\]]+$", host):
            host = "localhost"
        return "http://" + host

    # -- routes
    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        if path.startswith("/api/"):
            if path == "/api/health":
                return self.send_json(200, {"ok": True,
                                            "payments": bool(os.environ.get("STRIPE_SECRET_KEY")),
                                            "grading": bool(os.environ.get("ANTHROPIC_API_KEY"))})
            if path.startswith("/api/code/"):
                if self.limited("code"):
                    return
                return self.api_code(urllib.parse.unquote(path[len("/api/code/"):]))
            return self.send_json(404, {"error": "not-found"})
        self.serve_static(path)

    def do_HEAD(self):
        path = urllib.parse.urlsplit(self.path).path
        if path.startswith("/api/"):
            return self.send_json(405, {"error": "method-not-allowed"})
        self.serve_static(path)

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path
        routes = {"/api/checkout": ("checkout", self.api_checkout, MAX_SMALL_BODY),
                  "/api/redeem": ("redeem", self.api_redeem, MAX_SMALL_BODY),
                  "/api/grade": ("grade", self.api_grade, MAX_GRADE_BODY)}
        if path not in routes:
            return self.send_json(404 if path.startswith("/api/") else 405, {"error": "not-found"})
        bucket, fn, max_bytes = routes[path]
        if self.limited(bucket):
            return
        body = self.read_json(max_bytes)
        if body is None:
            return
        try:
            fn(body)
        except ConfigError as e:
            log("config: %s" % e)
            self.send_json(503, {"error": "not-configured", "detail": "This part of the site is not set up yet."})
        except UpstreamError as e:
            self.send_json(502, {"error": "upstream", "detail": str(e)})

    def do_PUT(self):
        self.send_json(405, {"error": "method-not-allowed"})

    do_DELETE = do_PATCH = do_OPTIONS = do_PUT

    # -- API
    def api_checkout(self, body):
        base = self.base_url()
        session = stripe_call("POST", "/checkout/sessions", [
            ("mode", "payment"),
            ("managed_payments[enabled]", "true"),
            ("line_items[0][price]", price_id()),
            ("line_items[0][quantity]", "1"),
            ("success_url", base + "/speaking.html?session_id={CHECKOUT_SESSION_ID}"),
            ("cancel_url", base + "/speaking.html?route=speaking/exam&canceled=1"),
            ("metadata[product]", PRODUCT_TAG),
            ("payment_intent_data[metadata][product]", PRODUCT_TAG),
        ])
        url = session.get("url")
        if not isinstance(url, str) or not url.startswith("https://checkout.stripe.com/"):
            raise UpstreamError("payment provider error")
        self.send_json(200, {"url": url})

    def api_redeem(self, body):
        sid = body.get("session_id")
        if not isinstance(sid, str) or not SESSION_ID_RE.match(sid):
            return self.send_json(400, {"error": "bad-session"})
        store = self.server.store
        code = store.code_for_session(sid)
        if not code:
            session = stripe_call("GET", "/checkout/sessions/" + sid)
            if session.get("payment_status") != "paid":
                return self.send_json(402, {"error": "unpaid", "detail": "This payment has not gone through yet."})
            if (session.get("metadata") or {}).get("product") != PRODUCT_TAG:
                return self.send_json(403, {"error": "wrong-product"})
            code = store.issue(sid, {"session_mode": sid.split("_")[1]})
        rec = store.get(code)
        self.send_json(200, {"code": fmt_code(code), "status": self.status_of(code, rec)})

    def status_of(self, code, rec):
        if rec["status"] == "spent":
            return "spent"
        if code in self.server.grading or rec.get("answers"):
            return "in_progress"
        return "unused"

    def api_code(self, raw):
        code = normalize_code(raw)
        rec = self.server.store.get(code) if code else None
        if not rec:
            return self.send_json(404, {"error": "unknown-code"})
        out = {"code": fmt_code(code), "status": self.status_of(code, rec), "form": rec.get("form")}
        if rec.get("answers"):
            out["detail"] = rec["answers"]
        if rec["status"] == "spent":
            out["rating"] = rec.get("result")
            out["gradedAt"] = rec.get("graded_at")
        self.send_json(200, out)

    def validate_answers(self, form, answers):
        """Return (detail, error). detail is built from the server's own prompt bank."""
        if not isinstance(form, int) or isinstance(form, bool) or form not in FORM_RANGES:
            return None, "bad-form"
        if not isinstance(answers, list) or not (1 <= len(answers) <= MAX_ANSWERS):
            return None, "bad-answers"
        bank = exam_bank()
        seen_n, seen_id, detail = set(), set(), []
        for a in answers:
            if not isinstance(a, dict):
                return None, "bad-answers"
            n, pid, resp = a.get("n"), a.get("id"), a.get("response", a.get("transcript", ""))
            if resp is None:
                resp = ""
            if (not isinstance(n, int) or isinstance(n, bool) or not 1 <= n <= MAX_ANSWERS or n in seen_n
                    or not isinstance(pid, str) or pid not in bank or pid in seen_id or not isinstance(resp, str)):
                return None, "bad-answers"
            if len(resp) > MAX_ANSWER_CHARS:
                return None, "answer-too-long"
            seen_n.add(n)
            seen_id.add(pid)
            p = bank[pid]
            detail.append({"n": n, "id": pid, "level": p.get("level"), "type": p.get("type"), "topic": p.get("topic"),
                           "kind": KIND_BY_TYPE.get(p.get("type"), "level_check"), "transcript": resp.strip()})
        detail.sort(key=lambda d: d["n"])
        return detail, None

    def api_grade(self, body):
        code = normalize_code(body.get("code"))
        store = self.server.store
        rec = store.get(code) if code else None
        if not rec:
            return self.send_json(403, {"error": "unknown-code", "detail": "That test code was not found."})
        if rec["status"] == "spent":
            return self.send_json(403, {"error": "spent", "detail": "This test code has already been used."})
        if body.get("answers") is None:
            if not rec.get("answers"):
                return self.send_json(400, {"error": "bad-answers"})
            form, detail = rec.get("form"), rec["answers"]
        else:
            form = body.get("form")
            detail, err = self.validate_answers(form, body.get("answers"))
            if err:
                return self.send_json(400, {"error": err})
        if rec.get("attempts", 0) >= MAX_GRADE_ATTEMPTS:
            return self.send_json(429, {"error": "too-many-attempts",
                                        "detail": "Grading failed several times. Email nathan@nathanslanguagelearningapp.com and we will sort it out."})
        with self.server.grading_lock:
            if code in self.server.grading:
                return self.send_json(409, {"error": "already-grading", "detail": "This sitting is being rated already."})
            self.server.grading.add(code)
        try:
            rec = store.get(code)  # re-read inside the slot: another request may have just spent it
            if rec["status"] == "spent":
                return self.send_json(403, {"error": "spent", "detail": "This test code has already been used."})
            store.update(code, form=form, answers=detail, attempts=rec.get("attempts", 0) + 1)
            try:
                rating = rate_sitting(form, detail)
            except UpstreamError as e:
                return self.send_json(502, {"error": "grading-failed", "detail": str(e)})
            store.update(code, status="spent", result=rating, graded_at=int(time.time()))
        finally:
            with self.server.grading_lock:
                self.server.grading.discard(code)
        self.send_json(200, {"ok": True, "code": fmt_code(code), "status": "spent", "form": form,
                             "rating": rating, "detail": detail})

    # -- static files
    def resolve_static(self, url_path):
        p = urllib.parse.unquote(url_path)
        if "\x00" in p or "\\" in p:
            return None
        if p in ("", "/"):
            p = "/index.html"
        rel = posixpath.normpath(p).lstrip("/")
        parts = rel.split("/")
        if any(seg in ("", ".", "..") or seg.startswith(".") for seg in parts):
            return None
        if len(parts) == 1:
            if parts[0] not in STATIC_FILES:
                return None
        elif parts[0] not in STATIC_DIRS:
            return None
        full = os.path.realpath(os.path.join(ROOT, *parts))
        if not full.startswith(ROOT + os.sep) or not os.path.isfile(full):
            return None
        return full

    def serve_static(self, url_path):
        full = self.resolve_static(url_path)
        if not full:
            raw = b"Not found"
            self.send_response(404)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.common_headers()
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(raw)
            return
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json", "image/svg+xml"):
            ctype += "; charset=utf-8"
        if full.endswith(".html"):
            with open(full, encoding="utf-8") as f:
                raw = OLD_ADDRESS_BLOCK.sub("", f.read()).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-cache")
            self.common_headers()
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(raw)
            return
        size = os.path.getsize(full)
        start, end, status = 0, size - 1, 200
        rng = self.headers.get("Range", "")
        m = re.match(r"^bytes=(\d*)-(\d*)$", rng.strip())
        if m and size and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            if start > end or start >= size:
                self.send_response(416)
                self.send_header("Content-Range", "bytes */%d" % size)
                self.send_header("Content-Length", "0")
                self.common_headers()
                self.end_headers()
                return
            status = 206
        length = end - start + 1 if size else 0
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.send_header("Cache-Control", "public, max-age=86400" if "/audio/" in full else "no-cache")
        self.common_headers()
        self.end_headers()
        if self.command == "HEAD" or not length:
            return
        with open(full, "rb") as f:
            f.seek(start)
            left = length
            while left > 0:
                chunk = f.read(min(65536, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, addr, data_dir):
        super().__init__(addr, Handler)
        self.store = Store(data_dir)
        self.limiter = RateLimiter()
        self.grading = set()
        self.grading_lock = threading.Lock()


def make_server(port, host="127.0.0.1", data_dir=None):
    data_dir = data_dir or os.environ.get("DATA_DIR") or os.path.join(ROOT, "data")
    return Server((host, port), data_dir)


def main():
    port = int(os.environ.get("PORT", "8000"))
    host = os.environ.get("HOST") or ("0.0.0.0" if os.environ.get("PORT") else "127.0.0.1")
    srv = make_server(port, host)
    log("listening on %s:%d (payments %s, grading %s)" % (
        host, port, "on" if os.environ.get("STRIPE_SECRET_KEY") else "off",
        "on" if os.environ.get("ANTHROPIC_API_KEY") else "off"))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
