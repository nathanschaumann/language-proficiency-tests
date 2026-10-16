/* Paid speaking test: talks to this site's own server only (/api/...). No keys in the browser.
   The test code is kept in this browser's localStorage so the visitor can come back to it. */
(function (global) {
  "use strict";

  var CODE_KEY = "lpp_test_code";
  var PRICE_LABEL = "$10";
  var REFUND_LINE = "Not useful? Email nathan@nathanslanguagelearningapp.com within 7 days for a full refund.";

  function getCode() { try { return global.localStorage.getItem(CODE_KEY) || ""; } catch (e) { return ""; } }
  function setCode(code) { try { global.localStorage.setItem(CODE_KEY, code); } catch (e) {} }
  function clearCode() { try { global.localStorage.removeItem(CODE_KEY); } catch (e) {} }

  /* Normalise what a person typed: letters/digits only, upper case, shown as XXXX-XXXX. */
  function tidyCode(s) {
    var c = String(s || "").toUpperCase().replace(/[^A-Z0-9]/g, "");
    return c.length === 8 ? c.slice(0, 4) + "-" + c.slice(4) : "";
  }

  /* Resolves to {ok, status, data} and never throws: network failures come back as status 0. */
  async function call(method, path, body) {
    var res;
    try {
      res = await fetch(path, {
        method: method,
        headers: body ? { "content-type": "application/json" } : {},
        body: body ? JSON.stringify(body) : undefined,
        cache: "no-store"
      });
    } catch (e) {
      return { ok: false, status: 0, data: { error: "network", detail: "Could not reach the server. Check your connection." } };
    }
    var data = null;
    try { data = await res.json(); } catch (e) { data = {}; }
    return { ok: res.ok, status: res.status, data: data || {} };
  }

  async function checkout() {
    var r = await call("POST", "api/checkout", {});
    if (r.ok && r.data.url) { global.location.href = r.data.url; return r; }
    if (!r.data.detail) r.data.detail = "Checkout is not available right now. Try again in a minute.";
    return r;
  }
  function redeem(sessionId) { return call("POST", "api/redeem", { session_id: sessionId }); }
  function status(code) { return call("GET", "api/code/" + encodeURIComponent(tidyCode(code) || "x")); }
  function grade(code, form, answers) { return call("POST", "api/grade", { code: code, form: form, answers: answers }); }

  global.Paid = {
    PRICE_LABEL: PRICE_LABEL, REFUND_LINE: REFUND_LINE,
    getCode: getCode, setCode: setCode, clearCode: clearCode, tidyCode: tidyCode,
    checkout: checkout, redeem: redeem, status: status, grade: grade
  };
})(window);
