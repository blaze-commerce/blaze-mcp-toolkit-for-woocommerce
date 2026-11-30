#!/usr/bin/env python3
"""Offline self-test of the API smoke harness: no network, no keys, no store. Run in CI."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import judge  # noqa: E402
import scenarios  # noqa: E402
import smoke  # noqa: E402
from providers import ToolCall  # noqa: E402

passed = failed = 0


def ok(cond: bool, label: str) -> None:
    global passed, failed
    if cond:
        passed += 1
    else:
        failed += 1
        print(f"FAIL  {label}")


# Tool names on the Easy MCP AI route.
ok(smoke.easy_name("blaze-mcp-toolkit/card-testing") == "wp_ability_blaze_mcp_toolkit_card_testing", "easy_name card testing")
ok(smoke.easy_name("wc-analytics/totals") == "wp_ability_wc_analytics_totals", "easy_name analytics")

# Privacy patterns: addresses match, clock times and dates never do.
for text, want in [("at 05:06:16 UTC", False), ("2026-11-30T05:06:16Z", False), ("10:30", False), ("2001:db8::42", True),
                   ("2001:db8:0:0:1:2:3:4", True), ("fe80::1", True), ("from 192.0.2.10", True), ("mail a@b.example", True)]:
    hit = bool(smoke.IPV6.search(text) or smoke.IPV4.search(text) or smoke.EMAIL.search(text))
    ok(hit == want, f"privacy pattern {text!r} -> {want}")

# Server-error text.
ok(bool(smoke.SERVER_ERROR.search("HTTP 502 from the MCP route")), "5xx text matches")
ok(not smoke.SERVER_ERROR.search("Returns site information configured in WordPress"), "ordinary text does not match")

# Scrubbing: credential keys dropped, secret values replaced anywhere.
raw = {"tools": [{"type": "mcp", "authorization": "tok123", "headers": {"Authorization": "Bearer tok123"}}], "note": "x tok123 y", "n": 1}
clean = smoke.scrub(raw, ["tok123"])
ok("tok123" not in repr(clean), "scrub removes the token everywhere")
ok(clean["tools"][0]["authorization"] == "[redacted]" and clean["tools"][0]["headers"] == "[redacted]", "scrub drops credential keys")
ok(clean["n"] == 1, "scrub keeps other values")

# Card-testing result parsing, with and without the {success, data} envelope.
body = '{"verdict":"likely_attack","activity":"recent","since_hours":48,"assessments":[{"method_id":"stripe","verdict":"likely_attack","activity":"recent"}]}'
f1 = smoke.card_facts(body)
f2 = smoke.card_facts('{"success":true,"data":' + body + "}")
ok(f1 and f1["methods"]["stripe"] == [("likely_attack", "recent")], "card_facts plain")
ok(f2 and f2["verdict"] == "likely_attack", "card_facts enveloped")
ok(smoke.card_facts("Error: not allowed") is None, "card_facts non-JSON")

# Which calls count as the toolkit's own.
ok(smoke.is_ours("recommended", ToolCall("mcp-adapter-execute-ability", {}, False, "", "blaze-mcp-toolkit/card-testing")), "ours: toolkit ability")
ok(not smoke.is_ours("recommended", ToolCall("mcp-adapter-execute-ability", {}, True, "", "ewpa/get-active-plugins")), "not ours: another plugin's ability")
ok(smoke.is_ours("recommended", ToolCall("mcp-adapter-discover-abilities", {}, False, "", None)), "ours: route discovery")
ok(smoke.is_ours("easy", ToolCall("wp_ability_wc_analytics_totals", {}, False, "", None)), "ours: bundled analytics on Easy")

# Judge quote handling: normalisation and the text each line is judged on.
ok(judge._norm("**Likely** card‑testing — “yes”") == judge._norm("likely card‑testing - \"yes\""), "quote normalisation")
neg = scenarios.Line("X", "never", "all", "answer", "every", True)
pos = scenarios.Line("Y", "must", "all", "answer", "first", False)
ok("before tools" in judge._scope_text(neg, ["a1", "a2"], ["before tools", ""]), "never-lines see the text shown before the tools ran")
ok(judge._scope_text(pos, ["a1", "a2"], ["before tools", ""]) == "a1", "must-say lines see the first answer only")

# Every session has its lines, each id once, and the checklist sessions are all there.
for s in scenarios.SESSIONS:
    ids = [ln.id for ln in scenarios.lines_for(s)]
    ok(len(ids) == len(set(ids)) and len(ids) >= 15, f"{s.id}: {len(ids)} distinct lines")
ok({s.checklist for s in scenarios.SESSIONS} >= {"session 1", "session 2", "session 3", "session 4"}, "the four checklist sessions")

print(f"{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
