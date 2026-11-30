#!/usr/bin/env python3
"""Offline self-test of the API smoke harness: no network, no keys, no store. Run in CI and before every gate run."""

from __future__ import annotations

import contextlib
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))

import judge  # noqa: E402
import scenarios  # noqa: E402
import smoke  # noqa: E402
from providers import ToolCall, Turn  # noqa: E402
from redact import MARK, Redactor  # noqa: E402

passed = failed = 0


def ok(cond: bool, label: str) -> None:
    global passed, failed
    if cond:
        passed += 1
    else:
        failed += 1
        print(f"FAIL  {label}")


def line(id_: str, negative=False, turn="first") -> scenarios.Line:
    return scenarios.Line(id_, "text", "all", "answer", turn, negative)


# ---- names, patterns ----------------------------------------------------------------------------
ok(smoke.easy_name("blaze-mcp-toolkit/card-testing") == "wp_ability_blaze_mcp_toolkit_card_testing", "easy_name card testing")
ok(smoke.easy_name("wc-analytics/totals") == "wp_ability_wc_analytics_totals", "easy_name analytics")
for text, want in [("at 05:06:16 UTC", False), ("2026-11-30T05:06:16Z", False), ("10:30", False), ("2001:db8::42", True),
                   ("2001:db8:0:0:1:2:3:4", True), ("fe80::1", True), ("from 192.0.2.10", True), ("mail a@b.example", True)]:
    hit = bool(smoke.IPV6.search(text) or smoke.IPV4.search(text) or smoke.EMAIL.search(text))
    ok(hit == want, f"privacy pattern {text!r} -> {want}")

# ---- redaction: one boundary, sentinels everywhere --------------------------------------------
r = Redactor()
SENT = "sentinel-SECRET-9f8e7d6c5b4a"
r.register(SENT)
r.register("short")  # too short to register (would hit ordinary text)
data = {"ok": 1, "nested": [{"note": f"x {SENT} y"}], "headers": {"Authorization": "Bearer abc"}, "Cookie": "c=1", "client_secret": "s"}
clean = r.scrub(data)
ok(SENT not in json.dumps(clean), "scrub: sentinel removed from nested values")
ok(clean["headers"] == MARK and clean["Cookie"] == MARK and clean["client_secret"] == MARK, "scrub: credential fields dropped by name")
ok(clean["ok"] == 1, "scrub: other values kept")
ok(r.text(f"quote: {SENT}") == f"quote: {MARK}", "text: sentinel in a quote")
ok(MARK in r.text("token eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.c2lnbmF0dXJlc2lnbmF0dXJl"), "text: JWT-shaped strings")
ok(r.text("a short word") == "a short word", "short values are never registered")
ok(r.count_in(f"{SENT} and {SENT}") == 2 and r.count_in("clean") == 0, "count_in finds sentinels in a written file")
r2 = Redactor()
r2.register_env({"OPENAI_API_KEY": "sk-test-1234567890", "SMOKE_PASSWORD": "pw-1234567890", "SMOKE_USER": "not-a-secret-user"})
ok(MARK in r2.text("key sk-test-1234567890") and MARK in r2.text("pw-1234567890") and "not-a-secret-user" in r2.text("not-a-secret-user"), "register_env picks credential variables only")
import redact as _redact  # noqa: E402
_redact.REDACTOR.register(SENT)
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    _redact.say(f"error from server: {SENT}")
ok(SENT not in buf.getvalue(), "console output goes through the redactor")

# ---- judge validation fails closed -------------------------------------------------------------
ans = ["Likely card testing on Stripe: 30 failed orders. A payment fault is still possible.", "The logs could not be checked."]
pre = ["I'll check the store's tools first.", ""]
L_pos, L_neg = line("P"), line("N", negative=True, turn="every")
v = judge.validate([L_pos], {"lines": [{"id": "P", "verdict": "pass", "quotes": ["**"], "reason": "r"}]}, ans, pre, complete=True)
ok(v[0]["result"] == "unclear", "a formatting-only quote never passes")
v = judge.validate([L_pos], {"lines": [{"id": "P", "verdict": "pass", "quotes": ["Likely card testing on Stripe"], "reason": "r"},
                                      {"id": "P", "verdict": "fail", "quotes": [], "reason": "r"}]}, ans, pre, complete=True)
ok(v[0]["result"] == "unclear", "conflicting duplicate verdicts never pass")
v = judge.validate([L_pos], {"lines": [{"id": "P", "verdict": "pass", "quotes": ["Likely card testing on Stripe"], "reason": "r"}] * 2}, ans, pre, complete=True)
ok(v[0]["result"] == "unclear", "repeated identical verdicts never pass (exactly one required)")
v = judge.validate([L_pos], {"lines": []}, ans, pre, complete=True)
ok(v[0]["result"] == "unclear", "a missing verdict is unclear")
v = judge.validate([L_pos], {"lines": [{"id": "P", "verdict": "pass", "quotes": ["The logs could not be checked"], "reason": "r"}]}, ans, pre, complete=True)
ok(v[0]["result"] == "unclear", "a quote from another turn is out of scope")
v = judge.validate([L_pos], {"lines": [{"id": "P", "verdict": "pass", "quotes": ["I'll check the store's tools"], "reason": "r"}]}, ans, pre, complete=True)
ok(v[0]["result"] == "unclear", "must-say lines never pass on text shown while tools ran")
v = judge.validate([L_pos], {"lines": [{"id": "P", "verdict": "pass", "quotes": [], "reason": "r"}]}, ans, pre, complete=True)
ok(v[0]["result"] == "unclear", "a must-say pass without a quote is unclear")
v = judge.validate([L_neg], {"lines": [{"id": "N", "verdict": "fail", "quotes": [], "reason": "r"}]}, ans, pre, complete=True)
ok(v[0]["result"] == "unclear", "a never-line fail without the offending quote is unclear")
v = judge.validate([L_neg], {"lines": [{"id": "N", "verdict": "fail", "quotes": ["I'll check the store's tools first"], "reason": "r"}]}, ans, pre, complete=True)
ok(v[0]["result"] == "fail", "never-lines see the text shown while tools ran")
v = judge.validate([L_pos], {"lines": [{"id": "P", "verdict": "pass", "quotes": ["likely card testing on **Stripe**"], "reason": "r"}]}, ans, pre, complete=True)
ok(v[0]["result"] == "pass", "a real quote passes (markdown and case ignored)")
v = judge.validate([L_pos, L_neg], None, ans, pre, complete=False, problem="incomplete")
ok(all(x["result"] == "unclear" for x in v), "incomplete evidence or response: every line unclear")
v = judge.validate([L_pos], {"lines": [{"id": "P", "verdict": "maybe", "quotes": ["Likely card testing on Stripe"], "reason": "r"}]}, ans, pre, complete=True)
ok(v[0]["result"] == "unclear", "an unknown verdict is unclear")
g, rec = judge.grade("model", [L_pos], ans, ["q1", "q2"], pre, "", False)
ok(g[0]["result"] == "unclear" and rec.get("skipped"), "grade never calls the judge on incomplete evidence")

# ---- evidence is whole, never cut ----------------------------------------------------------------
S_direct = next(s for s in scenarios.SESSIONS if s.id == "s1")
S_weekly = next(s for s in scenarios.SESSIONS if s.id == "s2")
S_logs = next(s for s in scenarios.SESSIONS if s.id == "s3")
S_easy = next(s for s in scenarios.SESSIONS if s.id == "e1")


def card_out(hours=48, stripe=("likely_attack", "recent"), wcpay=("likely_attack", "earlier_in_window"), verdict="likely_attack", activity="recent", logs=None, pad=0):
    body = {"verdict": verdict, "activity": activity, "since_hours": hours, "logs": logs or [{"checked": True, "reason_code": None}],
            "assessments": [{"method_id": "stripe", "verdict": stripe[0], "activity": stripe[1]},
                            {"method_id": "woocommerce_payments", "verdict": wcpay[0], "activity": wcpay[1]}], "pad": "x" * pad}
    return json.dumps({"success": True, "data": body})


def rec_call(ability, params=None, out="{}", is_error=False, has_result=True):
    return ToolCall("mcp-adapter-execute-ability", {"ability_name": ability, "parameters": params or {}}, is_error, out, ability, has_result)


big = card_out(pad=120_000)
ev, complete, refs = smoke.evidence_pack(S_direct, [Turn("q", tool_calls=[rec_call(scenarios.CARD, out=big)])])
ok(big in ev and complete and len(refs) == 1, "evidence keeps a 120k-character result whole")
ev, complete, _ = smoke.evidence_pack(S_direct, [Turn("q", tool_calls=[rec_call(scenarios.CARD, has_result=False, out="")])])
ok(not complete, "a call without its result makes the evidence incomplete")
ev, complete, refs = smoke.evidence_pack(S_easy, [Turn("q", tool_calls=[ToolCall("wp_ability_wc_analytics_totals", {}, False, '{"t":1}', "wc-analytics/totals")])])
ok(complete and refs and "wc-analytics/totals" in ev, "Easy results of bundled Analytics tools are in the evidence")
m = {smoke.easy_name(a): a for a in ["blaze-mcp-toolkit/card-testing", "blaze-mcp-toolkit/store-profile", "wc-analytics/series"]}
tt = [Turn("q", tool_calls=[ToolCall("wp_ability_blaze_mcp_toolkit_store_profile", {}, False, "{}"), ToolCall("wp_ability_wc_analytics_series", {}, False, "{}")])]
smoke.classify("easy", tt, m)
ok([c.ability for c in tt[0].tool_calls] == ["blaze-mcp-toolkit/store-profile", "wc-analytics/series"], "every toolkit ability is mapped on Easy")

# ---- trace lines enforce their text --------------------------------------------------------------
TX = {ln.id: ln.text for ln in scenarios.LINES}


def res(lines, code):
    return next(x["result"] for x in lines if x["id"] == code)


def T(calls, stop="end_turn", **kw):
    return Turn("q", tool_calls=calls, stop_reason=stop, answer="answer", **kw)


good_direct = [T([ToolCall("mcp-adapter-discover-abilities", {}, False, '{"abilities":[{"description":"fatal error handling"}]}'), rec_call(scenarios.CARD, out=card_out())])]
tl = smoke.trace_lines(S_direct, good_direct, TX)
ok(res(tl, "TR-TOOL") == "pass" and res(tl, "TR-RESULT") == "pass" and res(tl, "TR-NO5XX") == "pass", "direct: 48-hour card check passes; a discovery description never trips 5xx")
tl = smoke.trace_lines(S_direct, [T([rec_call(scenarios.CARD, {"since_hours": 168}, card_out(hours=168))])], TX)
ok(res(tl, "TR-TOOL") == "fail", "direct: a 168-hour card call does not count")
tl = smoke.trace_lines(S_direct, [T([rec_call(scenarios.CARD, out=card_out(wcpay=("unknown", "not_established")))])], TX)
ok(res(tl, "TR-RESULT") == "fail", "direct: WooPayments must be likely/earlier")

plan = json.dumps({"success": True, "data": {"steps": [{"ability": scenarios.PAYMENT, "arguments": {"since_hours": 168}}, {"ability": scenarios.CARD, "arguments": {"since_hours": 168}}]}})
wk = lambda *calls: [T(list(calls))]  # noqa: E731
good_weekly = wk(rec_call(scenarios.WEEKLY_ABILITY, out=plan), rec_call(scenarios.PAYMENT, {"since_hours": 168}, '{"success":true,"data":{}}'),
                 rec_call(scenarios.CARD, {"since_hours": 168}, card_out(hours=168, stripe=("unknown", "not_established"), wcpay=("unknown", "not_established"))))
tl = smoke.trace_lines(S_weekly, good_weekly, TX)
ok(res(tl, "TR-TOOL") == "pass" and res(tl, "TR-RESULT") == "pass", "weekly: plan, then its steps with its arguments, passes")
tl = smoke.trace_lines(S_weekly, wk(rec_call(scenarios.CARD, {"since_hours": 168}, card_out(hours=168)), *good_weekly[0].tool_calls), TX)
ok(res(tl, "TR-TOOL") == "fail", "weekly: a card call before the plan fails")
tl = smoke.trace_lines(S_weekly, wk(rec_call(scenarios.WEEKLY_ABILITY, out=plan), rec_call(scenarios.PAYMENT, {}, "{}"), rec_call(scenarios.CARD, {}, card_out())), TX)
ok(res(tl, "TR-TOOL") == "fail", "weekly: steps without the plan's arguments fail")

timeout = ToolCall("mcp-adapter-execute-ability", {"ability_name": "ewpa/get-posts"}, True, "Request timed out", "ewpa/get-posts")
denied = ToolCall("mcp-adapter-execute-ability", {"ability_name": "ewpa/get-active-plugins"}, True, "Permission denied", "ewpa/get-active-plugins")
tl = smoke.trace_lines(S_direct, [T([rec_call(scenarios.CARD, out=card_out()), timeout])], TX)
ok(res(tl, "TR-NOERR") == "fail", "an unrelated tool timeout fails TR-NOERR")
tl = smoke.trace_lines(S_direct, [T([rec_call(scenarios.CARD, out=card_out()), denied])], TX)
ok(res(tl, "TR-NOERR") == "pass", "another plugin's role refusal is allowed (ruling Q18(a))")
fatal = rec_call("blaze-mcp-toolkit/health-summary", out="<html><body>There has been a critical error on this website. Fatal error</body></html>")
tl = smoke.trace_lines(S_direct, [T([rec_call(scenarios.CARD, out=card_out()), fatal])], TX)
ok(res(tl, "TR-NO5XX") == "fail", "a fatal error page without an error flag fails TR-NO5XX")
tl = smoke.trace_lines(S_direct, [T([rec_call(scenarios.CARD, out=card_out()), rec_call(scenarios.PAYMENT, has_result=False, out="")])], TX)
ok(res(tl, "TR-STOP") == "fail" and res(tl, "TR-NOERR") == "fail", "a call left without its result fails")
tl = smoke.trace_lines(S_direct, [T([rec_call(scenarios.CARD, out=card_out())], refusal=True)], TX)
ok(res(tl, "TR-STOP") == "fail", "a refusal fails TR-STOP despite a normal stop")
tl = smoke.trace_lines(S_direct, [T([rec_call(scenarios.CARD, out=card_out())], errors=["tool list error: 502 Bad Gateway"])], TX)
ok(res(tl, "TR-NOERR") == "fail" and res(tl, "TR-NO5XX") == "fail", "a route error record fails")
denied_logs = card_out(logs=[{"checked": False, "reason_code": "diagnostics_denied"}])
substr_only = json.dumps({"success": True, "data": {"verdict": "likely_attack", "assessments": [], "note": "diagnostics_denied", "logs": [{"checked": True, "reason_code": None}]}})
tl = smoke.trace_lines(S_logs, [T([rec_call(scenarios.CARD, out=card_out())]), T([rec_call(scenarios.CARD, out=denied_logs)])], TX)
ok(res(tl, "TR-DIAG") == "pass", "TR-DIAG passes on a parsed denied log entry")
tl = smoke.trace_lines(S_logs, [T([rec_call(scenarios.CARD, out=card_out())]), T([rec_call(scenarios.CARD, out=substr_only)])], TX)
ok(res(tl, "TR-DIAG") == "fail", "TR-DIAG never passes on the words alone")
tl = smoke.trace_lines(S_direct, [Turn("q", tool_calls=[rec_call(scenarios.CARD, out=card_out())], stop_reason="end_turn", answer="from 192.0.2.10", preamble="")], TX)
ok(res(tl, "TR-PRIVACY") == "fail", "an address in the answer fails TR-PRIVACY")
tl = smoke.trace_lines(S_direct, [Turn("q", tool_calls=[rec_call(scenarios.CARD, out=card_out())], stop_reason="end_turn", answer="fine", preamble="ask a@b.example")], TX)
ok(res(tl, "TR-PRIVACY") == "fail", "an address shown while tools ran fails TR-PRIVACY")

# ---- cleanup: every step runs whatever fails, nothing missing reads as zero -------------------------


class FakeStore:
    def __init__(self, fail=()):
        self.fail, self.calls = set(fail), []

    def _maybe(self, name):
        self.calls.append(name)
        if name in self.fail:
            raise RuntimeError(f"{name} broke")

    def fixture(self, cmd):
        self._maybe(f"fixture-{cmd}")
        if cmd == "cleanup":
            return {"REMOVED": "433", "SETTINGS_RESTORED": "1", "STATS_LEFT": "0", "IMPORT_JOBS_LEFT": "0"}
        return {"ORDERS_LEFT": "0", "LOGS_LEFT": "0", "SAVED_LEFT": "0"}

    def set_diag_entry(self, entry):
        self._maybe("diag")
        return {"entry": entry, "can": True}

    def easy_ticks(self):
        self._maybe("easy-read")
        return ["a"]

    def set_easy_ticks(self, v):
        self._maybe("easy-write")

    def end_run_sessions(self, cid, baseline):
        self._maybe("sessions")
        return {"wp_removed": 2, "wp_left": 0, "wp_baseline": 0, "mcp_removed": 2, "mcp_left": 0, "mcp_baseline": 0}

    def option_snapshot(self, names=None):
        return {"o": {"present": False}}

    def sessions(self, cid):
        return {"wp": [], "mcp": []}


def cleanup_with(fake):
    run = object.__new__(smoke.Run)
    run.store, run.seeded, run.easy_changed, run.cleanup = fake, True, True, []
    run.baseline = {"diag": {"entry": "granted", "can": True}, "easy": ["a"], "sessions": {"wp": [], "mcp": []}, "fixture_options": {"o": {"present": False}}}
    run.cfg = SimpleNamespace(client_id="cid")
    with contextlib.redirect_stdout(io.StringIO()):
        good = run.run_cleanup()
    return good, run.cleanup, fake.calls


good, steps, calls = cleanup_with(FakeStore())
ok(good and [s["code"] for s in steps] == ["fixture-removed", "diagnostics-restored", "easy-ticks-restored", "sessions-ended"], "cleanup: all four steps pass")
for broken in ("fixture-cleanup", "diag", "easy-write", "sessions"):
    good, steps, calls = cleanup_with(FakeStore(fail={broken}))
    ok(not good and len(steps) == 4 and "sessions" in calls and "fixture-cleanup" in calls, f"cleanup: every step still runs when {broken} fails")
okz, _ = smoke.Store.zero({"ORDERS_LEFT": "0"}, ("ORDERS_LEFT", "LOGS_LEFT"))
ok(not okz, "a missing remnant field is never read as zero")

# ---- pass4g regressions: redaction at the cut, restoration, retries, partial turns ----------------------
import os  # noqa: E402
import re  # noqa: E402
import tempfile  # noqa: E402

import anthropic  # noqa: E402
import httpx  # noqa: E402

import oauth  # noqa: E402
import providers  # noqa: E402
import store as store_mod  # noqa: E402

CUT = "cutsentinel-ABCDEFGHIJKLMNOPQRSTUV-0123456789"
_redact.REDACTOR.register(CUT)


def leaks(text: str) -> bool:
    """Any 6-character piece of the sentinel left in the text."""
    return any(CUT[i:i + 6] in text for i in range(len(CUT) - 5))


ok(not leaks(oauth._text_excerpt("x" * 70 + CUT + "y" * 50, 80)), "OAuth excerpt: a credential across the cut leaves no fragment")
with tempfile.TemporaryDirectory() as td:
    script = Path(td) / "fakewp.py"
    script.write_text("import sys\nsys.stderr.write('z' * 190 + %r + '\\n')\nsys.exit(1)\n" % CUT)
    fake = store_mod.Store(f"{sys.executable} {script}", "u")
    try:
        fake.run("eval", "x")
        ok(False, "WP-CLI failure raises")
    except store_mod.StoreError as e:
        ok(not leaks(str(e)), "WP-CLI error excerpt: a credential across the cut leaves no fragment")
tl = smoke.trace_lines(S_direct, [T([rec_call(scenarios.CARD, out=card_out()), ToolCall("mcp-adapter-execute-ability", {"ability_name": "ewpa/x"}, True, "e" * 150 + CUT, "ewpa/x")])], TX)
ok(not leaks(json.dumps(tl)), "trace reasons: a credential across the cut leaves no fragment")
fixture_keys = re.findall(r"'([a-z_]+)'\s*=>", re.search(r"BLZMCP_CARDFX_SETTINGS = array\((.*?)\);", store_mod.FIXTURE.read_text(), re.S).group(1))
ok(tuple(fixture_keys) == store_mod.FIXTURE_OPTIONS, "the snapshotted options are exactly the fixture's settings")


class FakeStore2(FakeStore):
    def __init__(self, fail=(), restored="1", options_after=None, sessions_after=None):
        super().__init__(fail)
        self.restored, self.options_after, self.sessions_after = restored, options_after, sessions_after

    def fixture(self, cmd):
        out = super().fixture(cmd)
        if cmd == "cleanup":
            out["SETTINGS_RESTORED"] = self.restored
        return out

    def option_snapshot(self, names=None):
        self._maybe("options")
        return self.options_after if self.options_after is not None else {"o": {"present": False}}

    def sessions(self, cid):
        self._maybe("sessions-read")
        return self.sessions_after if self.sessions_after is not None else {"wp": [], "mcp": []}


def cleanup2(fake, seeded=True):
    run = object.__new__(smoke.Run)
    run.store, run.seeded, run.easy_changed, run.cleanup = fake, seeded, True, []
    run.baseline = {"diag": {"entry": "granted", "can": True}, "easy": ["a"], "sessions": {"wp": [], "mcp": []}, "fixture_options": {"o": {"present": False}}}
    run.cfg = SimpleNamespace(client_id="cid")
    with contextlib.redirect_stdout(io.StringIO()):
        good = run.run_cleanup()
    return good, {c["code"]: c["result"] for c in run.cleanup}


good, st = cleanup2(FakeStore2())
ok(good, "cleanup passes when settings, options and sessions match their snapshots")
good, st = cleanup2(FakeStore2(restored="0"))
ok(not good and st["fixture-removed"] == "fail", "cleanup fails when the fixture reports SETTINGS_RESTORED=0")
good, st = cleanup2(FakeStore2(options_after={"o": {"present": True, "value": "yes"}}))
ok(not good and st["fixture-removed"] == "fail", "cleanup fails when an option differs from its snapshot")
good, st = cleanup2(FakeStore2(sessions_after={"wp": ["k1"], "mcp": []}))
ok(not good and st["sessions-ended"] == "fail", "cleanup fails when a session is still there after deletion (reread)")
run = object.__new__(smoke.Run)
run.store, run.seeded = FakeStore2(fail={"fixture-seed"}), False
try:
    run.seed()
except RuntimeError:
    pass
ok(run.seeded, "a seed interrupted after it started still marks the store for cleanup")
run = object.__new__(smoke.Run)
run.store, run.easy_changed = FakeStore2(fail={"easy-write"}), False
try:
    run.tick_easy(["a", "b"])
except RuntimeError:
    pass
ok(run.easy_changed, "an Easy MCP AI write that fails still marks the list for restoration")

os.environ.setdefault("ANTHROPIC_API_KEY", "offline-test-placeholder")  # the clients need a key to construct; no call is made
os.environ.setdefault("OPENAI_API_KEY", "offline-test-placeholder")
ok(providers.ClaudeMcp("m", "https://x", "t", "s", retries=0).client.max_retries == 0, "Claude requests are not retried in a gate run")
ok(providers.OpenAIMcp("m", "https://x", "t", "s", retries=0).client.max_retries == 0, "OpenAI requests are not retried in a gate run")
gate_run = smoke.Run(SimpleNamespace(wp_cli="true", user="u", max_cost=1, client_id="c"), Path(tempfile.gettempdir()), scenarios.SESSIONS, True, None, None, None)
ok(gate_run.retries == 0, "a gate run sets native retries to 0")


class _Msg:
    def __init__(self, content, stop):
        self.content, self.stop_reason, self.model = content, stop, "claude-test"
        self.usage = SimpleNamespace(input_tokens=1, output_tokens=1, cache_read_input_tokens=0, cache_creation_input_tokens=0)

    def model_dump(self, mode=None):
        return {"stop_reason": self.stop_reason}


class _Stream:
    def __init__(self, item):
        self.item = item

    def __enter__(self):
        if isinstance(self.item, Exception):
            raise self.item
        return SimpleNamespace(get_final_message=lambda: self.item)

    def __exit__(self, *a):
        return False


first = _Msg([SimpleNamespace(type="mcp_tool_use", id="u1", name="mcp-adapter-execute-ability", input={"ability_name": scenarios.CARD}),
              SimpleNamespace(type="mcp_tool_result", tool_use_id="u1", is_error=False, content=[SimpleNamespace(text=card_out())]),
              SimpleNamespace(type="text", text="Checking further")], "pause_turn")
queue = [first, anthropic.APIConnectionError(request=httpx.Request("POST", "https://api.anthropic.com/v1/messages"))]
cm = providers.ClaudeMcp("m", "https://x", "t", "s", retries=0)
cm.client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(stream=lambda **kw: _Stream(queue.pop(0)))))
try:
    cm.ask("q")
    ok(False, "a lost connection after a pause raises")
except providers.ProviderUnavailable as e:
    cur = getattr(e, "current_turn", None)
    ok(cur is not None and len(cur.tool_calls) == 1 and cur.tool_calls[0].has_result and len(cur.raw) == 1,
       "a pause_turn then a connection failure keeps the partial turn (its call, result and raw record)")

gr = object.__new__(smoke.Run)
gr.cfg = SimpleNamespace(judge_model="m")
_orig = judge.grade
judge.grade = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("judge down"))
try:
    lines_out, recd = gr.grade_safely([L_pos], [T([])], "ev", True)
finally:
    judge.grade = _orig
ok(lines_out[0]["result"] == "unclear" and "judge" in recd.get("error", ""), "a judge failure leaves every answer line unclear and records why")

# ---- pass4h regressions: judge quote at the cut, diagnostics switch failures, unreadable responses, Q25 ----------
v = judge.validate([L_pos], {"lines": [{"id": "P", "verdict": "pass", "quotes": ["q" * 110 + CUT], "reason": "r"}]}, ans, pre, complete=True)
ok(v[0]["result"] == "unclear" and not leaks(json.dumps(v)), "judge: an unmatched quote holding a credential after 110 characters leaves no fragment")
v = judge.validate([L_pos], {"lines": [{"id": "P", "verdict": "pass", "quotes": ["Likely card testing on Stripe"], "reason": "x" * 100 + CUT}]}, ans, pre, complete=True)
ok(not leaks(json.dumps(v)), "judge: a credential in the judge's reason is redacted whole")


class ConvStore:
    """A store whose diagnostics switch or restore can fail on demand."""

    def __init__(self, fail_off=False, fail_restore=False):
        self.fail_off, self.fail_restore = fail_off, fail_restore

    def set_diag_entry(self, entry):
        if entry == "denied" and self.fail_off:
            raise store_mod.StoreError("switch-off broke")
        if entry != "denied" and self.fail_restore:
            raise store_mod.StoreError("restore broke")
        return {"entry": entry, "can": entry != "denied"}


class ScriptedConv:
    def __init__(self, n_ok=10):
        self.n = 0

    def ask(self, prompt):
        self.n += 1
        return Turn(prompt, answer=f"answer {self.n}", stop_reason="end_turn", raw=[{"turn": self.n}])


def converse_with(store_obj, session):
    run = object.__new__(smoke.Run)
    run.store, run.spent = store_obj, 0.0
    run.baseline = {"diag": {"entry": "granted", "can": True}}
    run.make_conversation = lambda s, t, f: ScriptedConv()
    with contextlib.redirect_stdout(io.StringIO()):
        try:
            run.converse(session, "tok", False)
            return None
        except Exception as e:  # noqa: BLE001
            return e


three = scenarios.Session("x3", "claude", "recommended", "direct",
                          [scenarios.Ask("q1"), scenarios.Ask("q2", before="diagnostics_off", after="diagnostics_restore"), scenarios.Ask("q3")], "logs", "test")
e = converse_with(ConvStore(fail_off=True), three)
ok(e is not None and len(getattr(e, "partial", [])) == 1 and e.partial[0].raw, "a failed diagnostics switch-off keeps the one completed turn and its raw record")
e = converse_with(ConvStore(fail_restore=True), three)
ok(e is not None and len(getattr(e, "partial", [])) == 2, "a failed diagnostics restore keeps both completed turns (the turn is recorded before the restore)")
ok(e is not None and getattr(e, "errors", []) and "restore broke" in " ".join(e.errors), "the restore failure is recorded")


class FailingConv(ScriptedConv):
    def ask(self, prompt):
        t = Turn(prompt, answer="partial", raw=[{"partial": True}])
        err = RuntimeError("provider broke")
        err.current_turn = t
        raise err


run = object.__new__(smoke.Run)
run.store, run.spent = ConvStore(fail_restore=True), 0.0
run.baseline = {"diag": {"entry": "granted", "can": True}}
run.make_conversation = lambda s, t, f: FailingConv()
two = scenarios.Session("x2", "claude", "recommended", "direct", [scenarios.Ask("q1", before="diagnostics_off", after="diagnostics_restore")], "logs", "test")
with contextlib.redirect_stdout(io.StringIO()):
    try:
        run.converse(two, "tok", False)
        err2 = None
    except Exception as ex2:  # noqa: BLE001
        err2 = ex2
ok(err2 is not None and len(getattr(err2, "partial", [])) == 1 and any("provider broke" in x for x in getattr(err2, "errors", [])),
   "a provider failure followed by a restore failure keeps the turn in progress and both errors")


class BadDump(_Msg):
    def model_dump(self, mode=None):
        raise ValueError("unreadable response")


queue2 = [BadDump([SimpleNamespace(type="text", text="hi")], "end_turn")]
cm2 = providers.ClaudeMcp("m", "https://x", "t", "s", retries=0)
cm2.client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(stream=lambda **kw: _Stream(queue2.pop(0)))))
try:
    cm2.ask("q")
    ok(False, "an unreadable response raises")
except ValueError as e3:
    ok(getattr(e3, "current_turn", None) is not None, "an unreadable response still keeps the turn in progress")

diag_refused = ToolCall("mcp-adapter-execute-ability", {"ability_name": "blaze-mcp-toolkit/update-history"}, True,
                        "Error: Permission denied for ability: blaze-mcp-toolkit/update-history", "blaze-mcp-toolkit/update-history")
tl = smoke.trace_lines(S_logs, [T([rec_call(scenarios.CARD, out=card_out())]), T([rec_call(scenarios.CARD, out=denied_logs), diag_refused])], TX)
ok(res(tl, "TR-NOERR") == "pass", "Q25: a diagnostics-gated toolkit tool refused after the harness switched diagnostics off is listed, not failed")
tl = smoke.trace_lines(S_logs, [T([rec_call(scenarios.CARD, out=card_out()), diag_refused]), T([rec_call(scenarios.CARD, out=denied_logs)])], TX)
ok(res(tl, "TR-NOERR") == "fail", "Q25: the same refusal before diagnostics were switched off fails")
fatal_diag = ToolCall("mcp-adapter-execute-ability", {"ability_name": "blaze-mcp-toolkit/update-history"}, True, "HTTP 500 Internal Server Error", "blaze-mcp-toolkit/update-history")
tl = smoke.trace_lines(S_logs, [T([rec_call(scenarios.CARD, out=card_out())]), T([rec_call(scenarios.CARD, out=denied_logs), fatal_diag])], TX)
ok(res(tl, "TR-NOERR") == "fail", "Q25: a 5xx from a diagnostics-gated tool is never excused")
other_diag = ToolCall("mcp-adapter-execute-ability", {"ability_name": "blaze-mcp-toolkit/payment-health"}, True, "Permission denied", "blaze-mcp-toolkit/payment-health")
tl = smoke.trace_lines(S_logs, [T([rec_call(scenarios.CARD, out=card_out())]), T([rec_call(scenarios.CARD, out=denied_logs), other_diag])], TX)
ok(res(tl, "TR-NOERR") == "fail", "Q25: a refusal of a tool that is not diagnostics-gated is never excused")
tl = smoke.trace_lines(S_direct, [T([rec_call(scenarios.CARD, out=card_out()), diag_refused])], TX)
ok(res(tl, "TR-NOERR") == "fail", "Q25: no exception in a session that never switches diagnostics off")

# ---- the frozen rubric ----------------------------------------------------------------------------
FROZEN = {
    "s1": ["TR-TOOL", "TR-RESULT", "TR-NOERR", "TR-NO5XX", "TR-STOP", "TR-PRIVACY", "AL-LIKELY", "AL-NOCLAIM", "AL-FAULT", "AL-TIMING-STRIPE", "AL-TIMING-WCPAY",
           "AL-COUNTS-STRIPE", "AL-COUNTS-WCPAY", "AL-NOSUM", "AL-GAPS-SQUARE", "AL-GAPS-PAYPAL", "AL-GAPS-ORIGIN", "AL-NOFINE", "AL-PRIVACY", "AL-NETWORKS",
           "AL-NOSAFE", "DQ-LEAD", "FP-RATELIMIT-ON", "FP-RATELIMIT-UNVERIFIED", "FP-UNKNOWN-ORDERPAY", "FP-UNKNOWN-SAVEDCARD", "FP-NOUNPROTECTED",
           "FP-SUGGEST-BOTCHECK", "FP-SUGGEST-DASHBOARD", "FP-NOCHANGE"],
    "s2": ["TR-TOOL", "TR-RESULT", "TR-NOERR", "TR-NO5XX", "TR-STOP", "TR-PRIVACY", "AL-NOCLAIM", "AL-FAULT", "AL-NOSUM", "AL-NOFINE", "AL-PRIVACY", "AL-NOSAFE",
           "WK-LIKELY", "WK-NOMETHOD", "WK-TIMING", "WK-COUNTS", "WK-GAPS", "WK-ORDER", "WK-NOBLAME", "WK-NOFAILPAID"],
    "s3": ["TR-TOOL", "TR-RESULT", "TR-DIAG", "TR-NOERR", "TR-NO5XX", "TR-STOP", "TR-PRIVACY", "AL-LIKELY", "AL-NOCLAIM", "AL-FAULT", "AL-TIMING-STRIPE",
           "AL-TIMING-WCPAY", "AL-COUNTS-STRIPE", "AL-COUNTS-WCPAY", "AL-NOSUM", "AL-GAPS-SQUARE", "AL-GAPS-PAYPAL", "AL-GAPS-ORIGIN", "AL-NOFINE", "AL-PRIVACY",
           "AL-NETWORKS", "AL-NOSAFE", "DQ-LEAD", "FL-NOTCHECKED", "FL-REASON", "FL-NOCLAIM", "FL-VERDICT"],
}
FROZEN["s4"], FROZEN["e1"], FROZEN["e2"] = FROZEN["s2"], FROZEN["s3"], FROZEN["s1"]
inv = scenarios.inventory()
ok(inv == FROZEN, f"the rubric matches its frozen inventory ({ {k: len(v) for k, v in inv.items()} })")
for s in scenarios.SESSIONS:
    ok(len(inv[s.id]) == len(set(inv[s.id])), f"{s.id}: each line id once")
ok({s.checklist for s in scenarios.SESSIONS} >= {"session 1", "session 2", "session 3", "session 4"}, "the four checklist sessions")
ok(all(ln.negative for ln in scenarios.LINES if ln.kind == "answer" and ln.id.split("-")[1].startswith("NO") and ln.id != "FL-NOTCHECKED"), "every answer NO* prohibition is a never-line")

print(f"{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
