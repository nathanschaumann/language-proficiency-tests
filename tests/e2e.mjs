// Headless browser check. Runs the real server (tests/fake_server.py) with Stripe and Anthropic faked,
// drives the site in Chrome with audio muted, and fails if any request leaves the local server.
// Usage: node tests/e2e.mjs [--shot]     (CHROME_PATH overrides the browser location)
// The server and the Chrome debugging port are picked fresh on every run (LPP_HTTP_PORT and
// LPP_CDP_PORT pin them), so two runs at once, or a leftover from a killed run, cannot collide.
import { spawn } from "node:child_process";
import fs from "node:fs";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const CHROME = process.env.CHROME_PATH || "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome";
const freePort = () => new Promise(res => { const s = net.createServer(); s.listen(0, "127.0.0.1", () => { const p = s.address().port; s.close(() => res(p)); }); });
const HTTP = Number(process.env.LPP_HTTP_PORT) || await freePort();
const CDP = Number(process.env.LPP_CDP_PORT) || await freePort();
const base = `http://127.0.0.1:${HTTP}/`;
const sleep = ms => new Promise(r => setTimeout(r, ms));
const failures = [];
const check = (ok, msg) => { console.log((ok ? "PASS " : "FAIL ") + msg); if (!ok) failures.push(msg); };

const profile = fs.mkdtempSync(path.join(os.tmpdir(), "lpp-chrome-"));
const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), "lpp-data-"));
const server = spawn("perl", ["-e", "alarm 300; exec @ARGV", "python3", "tests/fake_server.py", String(HTTP), dataDir],
  { cwd: root, detached: true, stdio: "ignore" });
const upstreamCalls = () => { try { return fs.readFileSync(path.join(dataDir, "upstream-calls.jsonl"), "utf8").trim().split("\n").filter(Boolean).map(l => JSON.parse(l)); } catch (e) { return []; } };
const chrome = spawn(CHROME, ["--headless=new", `--remote-debugging-port=${CDP}`, `--user-data-dir=${profile}`,
  "--mute-audio", "--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream",
  "--autoplay-policy=no-user-gesture-required", "--window-size=1440,900", "--no-first-run",
  "--no-default-browser-check", "--disable-gpu", "about:blank"], { stdio: "ignore" });
const chromePid = chrome.pid;
function cleanup() {
  try { process.kill(chromePid); } catch (e) {}
  try { process.kill(-server.pid); } catch (e) {}
  try { fs.rmSync(profile, { recursive: true, force: true }); } catch (e) {}
  try { fs.rmSync(dataDir, { recursive: true, force: true }); } catch (e) {}
}
process.on("exit", cleanup);
setTimeout(() => { console.error("global timeout"); cleanup(); process.exit(2); }, 280000).unref();

// ---- CDP client
let ws, msgId = 0; const pending = new Map(), listeners = [];
async function connect() {
  let target;
  for (let i = 0; i < 60 && !target; i++) {
    try { const list = await (await fetch(`http://127.0.0.1:${CDP}/json/list`)).json(); target = list.find(t => t.type === "page"); } catch (e) {}
    if (!target) await sleep(250);
  }
  if (!target) throw new Error("chrome did not start");
  ws = new WebSocket(target.webSocketDebuggerUrl);
  await new Promise((res, rej) => { ws.onopen = res; ws.onerror = rej; });
  ws.onmessage = ev => {
    const m = JSON.parse(ev.data);
    if (m.id && pending.has(m.id)) { pending.get(m.id)(m); pending.delete(m.id); }
    else if (m.method) listeners.forEach(f => f(m));
  };
}
const send = (method, params = {}) => new Promise(res => { const id = ++msgId; pending.set(id, res); ws.send(JSON.stringify({ id, method, params })); });
async function ev(expr) {
  const r = await send("Runtime.evaluate", { expression: expr, awaitPromise: true, returnByValue: true });
  if (r.result && r.result.exceptionDetails) throw new Error("eval: " + ((r.result.exceptionDetails.exception && r.result.exceptionDetails.exception.description) || "").slice(0, 400) + " @ " + expr.slice(0, 140));
  return r.result && r.result.result ? r.result.result.value : undefined;
}
async function waitFor(expr, ms = 20000, label = expr) {
  const t0 = Date.now();
  while (Date.now() - t0 < ms) { if (await ev(expr)) return true; await sleep(120); }
  throw new Error("timeout waiting for " + label);
}

const problems = { console: [], failed: [], external: [] };
let stripeVisits = 0;
// Refusals the test provokes on purpose (unknown code, re-grading a spent code); anything else is a failure.
const expected4xx = [];
const isExpected = (text) => expected4xx.some(x => text.includes(x));
// The shared tab icon (/favicon.svg) lives at the root of nschaumann.com, not in this repo, so the local
// server has no copy of it. A miss on that one file is expected here and is not a failure.
const isSiteRootIcon = (url) => /\/favicon\.svg$/.test(url || "");
listeners.push(m => {
  if (m.method === "Runtime.exceptionThrown") problems.console.push("exception: " + (m.params.exceptionDetails.exception?.description || m.params.exceptionDetails.text));
  if (m.method === "Runtime.consoleAPICalled" && m.params.type === "error") problems.console.push("console.error: " + m.params.args.map(a => a.value || a.description).join(" "));
  if (m.method === "Log.entryAdded" && m.params.entry.level === "error" && !isSiteRootIcon(m.params.entry.url) && !isExpected(m.params.entry.url || "")) problems.console.push("log: " + m.params.entry.text + " " + (m.params.entry.url || ""));
  if (m.method === "Network.loadingFailed" && !m.params.canceled) problems.failed.push(m.params.errorText + " " + m.params.requestId);
  if (m.method === "Network.responseReceived" && m.params.response.status >= 400 && !isSiteRootIcon(m.params.response.url) && !isExpected(m.params.response.status + " " + m.params.response.url)) problems.failed.push(m.params.response.status + " " + m.params.response.url);
  if (m.method === "Fetch.requestPaused") {
    // Play the Stripe Checkout page: send the browser straight to the success URL (the fake session is already paid).
    const sid = m.params.request.url.split("/").pop();
    send("Fetch.fulfillRequest", { requestId: m.params.requestId, responseCode: 302,
      responseHeaders: [{ name: "Location", value: base + "speaking.html?session_id=" + sid }], body: "" });
    stripeVisits++;
  }
  if (m.method === "Network.requestWillBeSent") {
    const u = m.params.request.url;
    if (u.startsWith("https://checkout.stripe.com/")) return;
    if (!u.startsWith("http://127.0.0.1:" + HTTP) && !u.startsWith("data:") && !u.startsWith("blob:") && !u.startsWith("about:")) problems.external.push(u);
  }
});

const INIT = `
(() => {
  try { localStorage.setItem("lpp_speaking_skip_mic_check", "1"); } catch (e) {}
  const play = HTMLMediaElement.prototype.play;
  HTMLMediaElement.prototype.play = function () { this.muted = true; this.volume = 0; return play.call(this); };
})();`;

// Look-and-click in ONE evaluation: the timed phases auto-advance (3 s in fast mode), so a separate
// look-then-click can find the button already gone and throw "Cannot read properties of null".
const clickIf = id => ev(`(() => { const b = document.getElementById('${id}'); if (!b) return false; b.click(); return true; })()`);

async function go(rel) { await send("Page.navigate", { url: base + rel }); await sleep(400); await waitFor("document.readyState==='complete'", 15000); }

async function runListening(route, label) {
  await go(`index.html?route=${route}&fast=1`);
  const t0 = Date.now();
  let answered = 0;
  while (Date.now() - t0 < 120000) {
    const st = await ev(`(() => { const a = document.querySelector('.screen.active'); return { s: a && a.id, adv: !!document.getElementById('advance-btn'), pv: !!document.getElementById('preview-next-btn'), rv: !!document.getElementById('review-next-btn') }; })()`);
    if (st.s === "screen-results") break;
    if (st.s === "screen-soundcheck") await clickIf("sc-go-btn");
    else if (st.s === "screen-item") {
      if (st.adv) {
        const did = await ev(`(() => { const btn = document.getElementById('advance-btn'), p = App.currentPassage; if (!btn || !p) return false; p.questions.forEach((q, i) => { const pick = Math.random() < 0.75 ? q.correct : (q.correct + 1) % 4; const inp = document.querySelector('input[name="q' + i + '"][value="' + pick + '"]'); if (inp) inp.click(); }); btn.click(); return true; })()`);
        if (did) answered++;
      } else if (st.pv) await clickIf("preview-next-btn");
      else if (st.rv) await clickIf("review-next-btn");
    }
    await sleep(150);
  }
  const res = await ev(`({ rating: document.getElementById('results-rating').textContent, pair: document.getElementById('results-pair').textContent, rows: document.querySelectorAll('#breakdown-body tr').length, saved: JSON.parse(localStorage.getItem('lpp_listening_history')||'[]').length })`);
  check(!!res && res.rows > 10 && /\w/.test(res.rating), `${label}: reached results after ${answered} passages, rating "${res.rating}", ${res.pair}`);
  return res;
}

const codeRe = /^[A-Z0-9]{4}-[A-Z0-9]{4}$/;

async function runSpeakingExam() {
  await go("speaking.html?route=speaking/exam");
  await waitFor(`document.getElementById('screen-access').classList.contains('active')`);
  check(await ev(`document.getElementById('access-buy-btn').textContent === 'Start speaking test — $10' && document.getElementById('access-code-card').hidden`),
    "speaking page offers 'Start speaking test — $10' and no code yet");
  // "I already have a code" with a code that does not exist
  expected4xx.push("/api/code/ABCD-3467");
  await ev(`document.getElementById('access-code-input').value = 'abcd-3467'; document.getElementById('access-code-form').requestSubmit()`);
  await waitFor(`/not found/.test(document.getElementById('access-code-msg').textContent)`, 8000, "unknown-code message");
  // Buy: the fake checkout sends the browser straight back with a paid session
  await ev(`document.getElementById('access-buy-btn').click()`);
  await sleep(600);
  await waitFor(`document.readyState==='complete' && !document.getElementById('access-code-card').hidden`, 15000, "code shown after payment");
  const code = await ev(`document.getElementById('access-code').textContent`);
  check(codeRe.test(code) && stripeVisits === 1, "went to (faked) Stripe Checkout once, test code shown after payment: " + code);
  check(await ev(`localStorage.getItem('lpp_test_code') === ${JSON.stringify(code)} && !/session_id/.test(location.search)`), "code kept in localStorage and the session id removed from the address");
  check(await ev(`/another device/.test(document.getElementById('access-code-note').textContent)`), "code card says to save it to resume on another device");
  await ev(`document.getElementById('access-continue-btn').click()`);
  await waitFor(`document.getElementById('screen-selfassessment').classList.contains('active')`);
  await ev(`document.querySelector('input[name="sa"][value="3"]').click(); document.getElementById('sa-continue-btn').click()`);
  await waitFor(`document.getElementById('screen-setup').classList.contains('active')`);
  await ev(`document.getElementById('setup-skip-btn').click()`);
  await waitFor(`document.getElementById('screen-test').classList.contains('active')`);
  for (let i = 1; i <= 14; i++) {
    await waitFor(`document.getElementById('test-progress').textContent.startsWith('Question ${i} ')`, 10000, "question " + i);
    await ev(`(() => { const t = document.getElementById('pf-transcript'); t.value = 'Respuesta de prueba numero ${i}. Me gusta hablar de mi rutina y de mis planes.'; document.getElementById('pf-finish-btn').click(); })()`);
    await sleep(120);
  }
  await waitFor(`document.getElementById('screen-results').classList.contains('active')`);
  await waitFor(`document.getElementById('results-ready') && document.getElementById('results-ready').style.display !== 'none'`, 15000, "rating shown");
  const calls = upstreamCalls().filter(c => c.kind === "anthropic");
  check(calls.length === 1, "speaking test made exactly one (faked) grading call on the server, got " + calls.length);
  check(calls[0] && calls[0].model === "claude-opus-5" && calls[0].max_tokens === 16000 && calls[0].prompts === 14 && /^Form sat: Form 3,/.test(calls[0].form_line),
    "server grading call: claude-opus-5, max_tokens 16000, Form 3, all 14 answers");
  const out = await ev(`({ rating: document.getElementById('results-rating').textContent, rows: document.querySelectorAll('#results-evidence-body tr').length, saved: JSON.parse(localStorage.getItem('lpp_speaking_history')||'[]').length })`);
  check(/Intermediate Mid/.test(out.rating) && out.rows === 14 && out.saved >= 1, `rating rendered: "${out.rating}", ${out.rows} evidence rows, saved to history`);
  const st = await ev(`fetch('api/code/${code}').then(r => r.json())`);
  check(st.status === "spent" && st.rating && st.rating.rating === "IM", "code is spent on the server after a successful rating");
  // Resume on "another device": clear this browser, enter the code by hand, see the stored result.
  await ev(`localStorage.removeItem('lpp_test_code')`);
  await go("speaking.html?route=speaking/exam");
  await waitFor(`document.getElementById('screen-access').classList.contains('active')`);
  await ev(`document.getElementById('access-code-input').value = ${JSON.stringify(code.toLowerCase().replace("-", ""))}; document.getElementById('access-code-form').requestSubmit()`);
  await waitFor(`!document.getElementById('access-code-card').hidden && /used/.test(document.getElementById('access-code-title').textContent)`, 8000, "used code recognised");
  await ev(`document.getElementById('access-continue-btn').click()`);
  await waitFor(`document.getElementById('screen-results').classList.contains('active') && /Intermediate Mid/.test(document.getElementById('results-rating').textContent)`, 8000, "stored result shown");
  check(await ev(`document.querySelectorAll('#results-evidence-body tr').length === 14`), "entering a used code on another device shows its stored result");
  expected4xx.push(base + "api/grade");
  const graded = await ev(`fetch('api/grade', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ code: ${JSON.stringify(code)} }) }).then(r => r.status)`);
  check(graded === 403 && upstreamCalls().filter(c => c.kind === "anthropic").length === 1, "a spent code is refused and costs nothing");
  await go("index.html");
  check(await ev(`document.getElementById('begin-speaking-exam-btn').textContent === 'Continue speaking test'`), "hub button says Continue when this browser holds a code");
  return code;
}

async function runSample() {
  await go("speaking.html?route=speaking/sample");
  await waitFor(`document.getElementById('screen-results').classList.contains('active')`);
  const out = await ev(`({ banner: !!document.getElementById('sample-banner'), rating: document.getElementById('results-rating').textContent, rows: document.querySelectorAll('#results-evidence-body tr').length, rationale: document.getElementById('results-rationale').textContent.length })`);
  check(!out.banner && /Intermediate High/.test(out.rating) && out.rows === 14 && out.rationale > 50,
    `sample result renders (${out.rating}, ${out.rows} rows)`);
}

async function runResultsPage() {
  await go("results.html?route=results");
  const out = await ev(`({ lr: document.querySelectorAll('#tbl-lr tbody tr').length, sp: document.querySelectorAll('#tbl-sp tbody tr').length })`);
  check(out.lr >= 1 && out.sp >= 1, `results page lists saved sittings (${out.lr} listening/reading, ${out.sp} speaking)`);
  await go("results.html?route=how");
  check(await ev(`!document.getElementById('view-how').hidden`), "how-it-works page renders");
}

async function shot(rel, file) {
  await go(rel); await sleep(500);
  const r = await send("Page.captureScreenshot", { format: "png" });
  fs.writeFileSync(path.join(root, file), Buffer.from(r.result.data, "base64"));
}

// The old-address forward at the top of every page, run against fake locations (no browser needed).
import vm from "node:vm";
function forwardCheck() {
  for (const page of ["index.html", "speaking.html", "results.html", "terms.html"]) {
    const html = fs.readFileSync(path.join(root, page), "utf8");
    const head = html.slice(html.indexOf("<head>"), html.indexOf("<head>") + 900);
    const m = head.match(/<!--old-address--><script>([\s\S]*?)<\/script>/);
    check(!!m && head.indexOf("<!--old-address-->") === 7, page + ": forward script is the first thing in <head>");
    if (!m) continue;
    const run = (href) => {
      const u = new URL(href); let went = null;
      vm.runInNewContext(m[1], { location: { hostname: u.hostname, pathname: u.pathname, search: u.search, hash: u.hash, replace: (x) => { went = x; } } });
      return went;
    };
    const t = "https://tests.nathanslanguagelearningapp.com";
    const cases = [
      ["https://nschaumann.com/language-proficiency-tests/speaking.html?route=speaking/exam#x", t + "/speaking.html?route=speaking/exam#x"],
      ["https://nschaumann.com/language-proficiency-tests/", t + "/"],
      ["https://nschaumann.com/language-proficiency-tests", t + "/"],
      ["https://nathanschaumann.github.io/language-proficiency-tests/results.html?route=how", t + "/results.html?route=how"],
      ["https://tests.nathanslanguagelearningapp.com/speaking.html", null],
      ["http://localhost:8000/index.html", null],
      ["http://127.0.0.1:9000/language-proficiency-tests/index.html", null]];
    const bad = cases.filter(([from, want]) => run(from) !== want);
    check(!bad.length, page + ": forwards the old addresses and leaves the new domain and localhost alone" + (bad.length ? " (" + bad.map(b => b[0] + " -> " + run(b[0])).join(", ") + ")" : ""));
    check(/<noscript><meta http-equiv="refresh" content="0; url=https:\/\/tests\.nathanslanguagelearningapp\.com\//.test(head), page + ": no-JavaScript fallback present");
  }
}

try {
  forwardCheck();
  for (let i = 0; i < 40; i++) { try { if ((await fetch(base)).ok) break; } catch (e) {} await sleep(250); }
  await connect();
  await send("Page.enable"); await send("Runtime.enable"); await send("Network.enable"); await send("Log.enable");
  await send("Fetch.enable", { patterns: [{ urlPattern: "https://checkout.stripe.com/*" }] });
  await send("Emulation.setDeviceMetricsOverride", { width: 1440, height: 900, deviceScaleFactor: 1, mobile: false });
  await send("Page.addScriptToEvaluateOnNewDocument", { source: INIT });
  await go("index.html");
  check(await ev(`document.title`) === "Language Proficiency Tests", "hub loads");
  check(await ev(`document.querySelector('.site-footer').textContent.startsWith('Inspired by the ACTFL Proficiency Guidelines. Not affiliated')`), "footer disclaimer present");
  check(await ev(`document.getElementById('hub-title').textContent === 'Find out your Spanish speaking level before test day' && !/\\bexams?\\b/i.test(document.body.innerText)`), "hub leads with the pitch, with no visible \"exam\" wording");
  check(await ev(`!document.getElementById('hub-price') && /within 7 days for a full refund/.test(document.getElementById('hub-note').textContent)`), "no price line; refund line on the hub");
  check(await ev(`!document.querySelector('.home-link') && !/all projects|standalone copy|private study app/i.test(document.body.innerText)`), "no portfolio link or origin line");
  check(await ev(`[...document.querySelectorAll('.navbar-links a')].map(a => a.textContent).join('|') === 'Tests|Results|How it works|Sample result'` ) && await ev(`document.querySelector('.navbar #exams-lang-row') !== null`), "nav pills: Tests, Results, How it works, Sample result; language toggle in the bar (no Practice, no key pill)");
  check(await ev(`!!document.querySelector('.site-footer a[href="terms.html"]')`), "footer links to Terms & privacy");
  check(await ev(`document.getElementById('begin-speaking-exam-btn').textContent === 'Start speaking test — $10'`), "hub speaking button reads 'Start speaking test — $10'");
  await runListening("listening-es", "Spanish listening");
  await runListening("reading", "Portuguese reading");
  await runSpeakingExam();
  await runSample();
  await go("terms.html");
  check(await ev(`/Stripe/.test(document.body.innerText) && /Anthropic/.test(document.body.innerText) && /within 7 days/.test(document.body.innerText)`), "terms page covers payment, grading and refunds");
  for (const old of ["speaking.html?route=speaking/drill", "index.html?route=practice"]) {
    await go(old);
    await sleep(300);
    check(await ev(`!/Practice/.test(document.querySelector('.navbar-links').textContent) && !document.getElementById('screen-practice2')`), "old practice address lands without drills: " + old);
  }
  await runResultsPage();
  if (process.argv.includes("--shot")) await shot("index.html?route=exams", "screenshot.png");
  check(problems.console.length === 0, "no console errors" + (problems.console.length ? ": " + problems.console.slice(0, 3).join(" | ") : ""));
  check(problems.failed.length === 0, "no failed requests" + (problems.failed.length ? ": " + problems.failed.slice(0, 3).join(" | ") : ""));
  check(problems.external.length === 0, "no requests left the local server" + (problems.external.length ? ": " + problems.external.slice(0, 3).join(" | ") : ""));
} catch (e) {
  try { console.log("state at failure:", JSON.stringify(await ev(`({ url: location.href, screen: (document.querySelector('.screen.active') || {}).id, wait: (document.getElementById('access-wait') || {}).textContent, buy: (document.getElementById('access-buy-msg') || {}).textContent })`))); } catch (e2) {}
  check(false, "harness error: " + e.message);
}
cleanup();
console.log(failures.length ? `\n${failures.length} FAILED` : "\nALL PASSED");
process.exit(failures.length ? 1 : 0);
