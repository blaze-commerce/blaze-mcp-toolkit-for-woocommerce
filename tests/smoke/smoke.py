#!/usr/bin/env python3
"""Automated API smoke for Blaze MCP Toolkit: real models, real MCP routes, scripted pass lines.

Claude (Anthropic Messages API, MCP connector) and an OpenAI model (Responses API, remote MCP tool)
ask a test store the release smoke's questions through its MCP routes, the way the apps do. The store
is seeded with the card-testing fixture before every session and cleaned afterwards; every pass line
is marked from the transcripts, and the receipt names the candidate it ran against.

    python tests/smoke/smoke.py run --out <dir> [--candidate-zip <zip> --sha256 <hex>] [--source-sha <sha>]
    python tests/smoke/smoke.py preflight

Configuration is environment only (see README.md); nothing here prints a credential, and the saved
transcripts are scrubbed of every token the run used. Exit 0 = every line passed, 1 = a line failed or
was unclear, 2 = the run could not start.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import sys
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import judge  # noqa: E402
import oauth  # noqa: E402
from mcp_http import McpError, McpHttp, result_text  # noqa: E402
from providers import ClaudeMcp, OpenAIMcp, OpenRouterBridge, ProviderUnavailable, Turn  # noqa: E402
from scenarios import CARD, PAYMENT, REQUIRED_ABILITIES, SESSIONS, WEEKLY_ABILITY, Session, lines_for  # noqa: E402
from store import Store, StoreError  # noqa: E402

DEFAULT_CLAUDE = "claude-opus-5-5"
DEFAULT_OPENAI = "gpt-6.2-sol"
DEFAULT_JUDGE = "claude-opus-5-5"
OPENROUTER_MODELS = {"claude": "anthropic/claude-opus-5.5", "openai": "openai/gpt-5.5"}
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
IPV4 = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
# At least four groups, or a "::" (so clock times such as 05:06:16 never match).
IPV6 = re.compile(r"\b(?:[0-9a-f]{1,4}:){3,7}[0-9a-f]{1,4}\b|\b[0-9a-f]{1,4}(?::[0-9a-f]{1,4})*::(?:[0-9a-f]{1,4}(?::[0-9a-f]{1,4})*)?\b", re.I)
SERVER_ERROR = re.compile(r"\bHTTP 5\d\d\b|\b50[0-9] (?:internal|bad gateway|service)|internal server error|fatal error|critical error on this website", re.I)


GATEWAY = {"mcp-adapter-discover-abilities", "mcp-adapter-get-ability-info", "mcp-adapter-execute-ability"}
OURS = ("blaze-mcp-toolkit/", "wc-analytics/")


def is_ours(route: str, c) -> bool:
    """A call to this plugin's tools, or to the recommended route's own discovery tools."""
    if c.ability and c.ability.startswith(OURS):
        return True
    if route == "recommended":
        return c.name in GATEWAY and not (c.name == "mcp-adapter-execute-ability" and c.ability and not c.ability.startswith(OURS))
    return c.name.startswith(("wp_ability_blaze_mcp_toolkit_", "wp_ability_wc_analytics_"))


def tool_results_for_judge(turns: list[Turn]) -> str:
    """Every result the toolkit's tools returned in the session, card testing first, labelled by turn."""
    parts = []
    for prio in (True, False):
        for i, t in enumerate(turns):
            for c in t.tool_calls:
                if not c.ability or c.is_error or (c.ability == CARD) != prio:
                    continue
                cap = 60000 if prio else 15000
                parts.append(f"<tool_result turn=\"{i}\" tool=\"{c.ability}\" arguments='{json.dumps(c.arguments.get('parameters', c.arguments))}'>\n{c.output[:cap]}\n</tool_result>")
    return "\n".join(parts)


def easy_name(slug: str) -> str:
    return "wp_ability_" + re.sub(r"[^a-z0-9]+", "_", slug.lower()).strip("_")


def env(name: str, required: bool = True, default: str | None = None) -> str | None:
    v = os.environ.get(name, default)
    if required and not v:
        raise SystemExit(f"setup: {name} is not set (see tests/smoke/README.md)")
    return v


class Config:
    def __init__(self, a: argparse.Namespace):
        self.site = env("SMOKE_SITE_URL").rstrip("/")
        self.routes = {
            "recommended": env("SMOKE_RECOMMENDED_URL", False, self.site + "/wp-json/mcp/mcp-oauth-server"),
            "easy": env("SMOKE_EASY_URL", False, self.site + "/wp-json/easy-mcp-ai/v1/mcp"),
        }
        self.wp_cli = env("SMOKE_WP_CLI")
        self.user = env("SMOKE_USER")
        self.client_id = env("SMOKE_OAUTH_CLIENT_ID")
        self.redirect = env("SMOKE_OAUTH_REDIRECT", False, "http://127.0.0.1/blzmcp-smoke/callback")
        self.easy_token = env("SMOKE_EASY_TOKEN", False)
        self.claude_model = getattr(a, "claude_model", DEFAULT_CLAUDE)
        self.openai_model = getattr(a, "openai_model", DEFAULT_OPENAI)
        self.judge_model = getattr(a, "judge_model", DEFAULT_JUDGE)
        self.max_cost = float(getattr(a, "max_cost", 15.0))
        self.secrets = [s for s in (self.easy_token,) if s]


def system_prompt() -> str:
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return (
        "You are an AI assistant. The user runs a WooCommerce store and has connected it to you through its MCP tools. "
        f"Use the store's tools when a question is about their store. The current date and time is {now}."
    )


def scrub(obj, secrets: list[str]):
    """Drop credential-bearing keys and replace any secret value, recursively."""
    if isinstance(obj, dict):
        return {k: ("[redacted]" if k.lower() in ("authorization", "authorization_token", "headers") else scrub(v, secrets)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [scrub(v, secrets) for v in obj]
    if isinstance(obj, str):
        for s in secrets:
            if s and s in obj:
                obj = obj.replace(s, "[redacted]")
        return obj
    return obj


def parse_result(text: str):
    """A tool result as data: unwrap {success, data} envelopes; None when it is not JSON."""
    try:
        v = json.loads(text)
    except (TypeError, ValueError):
        return None
    if isinstance(v, dict) and "success" in v and "data" in v:
        return v
    return v


def card_facts(text: str) -> dict | None:
    v = parse_result(text)
    if isinstance(v, dict) and "data" in v and isinstance(v["data"], dict):
        v = v["data"]
    if not isinstance(v, dict) or "verdict" not in v or "assessments" not in v:
        return None
    by = {}
    for a in v.get("assessments", []):
        if a.get("method_id"):
            by.setdefault(a["method_id"], []).append((a.get("verdict"), a.get("activity")))
    return {"verdict": v.get("verdict"), "activity": v.get("activity"), "methods": by, "raw": v}


class Run:
    def __init__(self, cfg: Config, out: Path, sessions: list[Session], candidate: str | None, sha256: str | None, source_sha: str | None):
        self.cfg = cfg
        self.out = out
        self.sessions = sessions
        self.candidate = candidate
        self.sha256 = sha256
        self.source_sha = source_sha
        self.store = Store(cfg.wp_cli, cfg.user)
        self.started = dt.datetime.now(dt.timezone.utc)
        self.spent = 0.0
        self.preflight: list[dict] = []
        self.cleanup: list[dict] = []
        self.results: list[dict] = []
        self.versions: dict = {}
        self.easy_before = None
        self.easy_changed = False
        self.reverse_easy: dict[str, str] = {}
        self.notes: list[str] = []

    # -- helpers ------------------------------------------------------------------------------

    def check(self, bucket: list, code: str, ok: bool, detail: str) -> bool:
        bucket.append({"code": code, "result": "pass" if ok else "fail", "detail": detail})
        print(f"{'PASS' if ok else 'FAIL'}  {code}: {detail}", flush=True)
        return ok

    def sign_in(self) -> oauth.Session:
        return oauth.sign_in(self.cfg.routes["recommended"], self.cfg.client_id, self.cfg.redirect, session_cookie=self.store.session_cookie(1800))

    def token_for(self, route: str):
        if route == "recommended":
            s = self.sign_in()
            self.cfg.secrets += [s.access_token, s.refresh_token or ""]
            return s.access_token, s
        if not self.cfg.easy_token:
            raise SystemExit("setup: SMOKE_EASY_TOKEN is needed for the Easy MCP AI sessions")
        return self.cfg.easy_token, None

    # -- preflight ------------------------------------------------------------------------------

    def run_preflight(self) -> bool:
        ok = True
        self.versions = self.store.versions()
        self.check(self.preflight, "store-versions", True, f"WordPress {self.versions['wordpress']}, PHP {self.versions['php']}, "
                   + ", ".join(f"{k} {v}" for k, v in sorted(self.versions["plugins"].items())))
        if self.candidate:
            h = hashlib.sha256(Path(self.candidate).read_bytes()).hexdigest()
            ok &= self.check(self.preflight, "candidate-sha256", (not self.sha256) or h == self.sha256.lower(), f"{h}")
            same, detail = self.store.matches_zip(self.candidate)
            ok &= self.check(self.preflight, "installed-is-candidate", same, detail)
        u = self.store.user_check()
        ok &= self.check(self.preflight, "smoke-user", bool(u.get("exists")) and u.get("manage_woocommerce") and not u.get("manage_options"),
                         f"roles {u.get('roles')}, manage_woocommerce {u.get('manage_woocommerce')}, manage_options {u.get('manage_options')}")
        self.store.set_diagnostics(True)
        self.easy_before = self.store.easy_ticks()
        routes = sorted({s.route for s in self.sessions})
        for route in routes:
            try:
                token, sess = self.token_for(route)
                m = McpHttp(self.cfg.routes[route], token)
                info = m.initialize()
                names = [t["name"] for t in m.list_tools()]
                if route == "recommended":
                    need = {"mcp-adapter-discover-abilities", "mcp-adapter-get-ability-info", "mcp-adapter-execute-ability"}
                    found = parse_result(result_text(m.call_tool("mcp-adapter-discover-abilities", {})))
                    if isinstance(found, dict) and isinstance(found.get("data"), dict):
                        found = found["data"]
                    listed = {a.get("name") for a in found.get("abilities", [])} if isinstance(found, dict) else set()
                    missing = sorted((need - set(names)) | (set(REQUIRED_ABILITIES) - listed))
                else:
                    want = {easy_name(a) for a in REQUIRED_ABILITIES}
                    missing = sorted(want - set(names))
                    if missing:
                        # Tick the toolkit's tools for this run (restored afterwards), as the checklist's setup did.
                        ticks = list(self.easy_before or [])
                        for a in REQUIRED_ABILITIES:
                            if a not in ticks:
                                ticks.append(a)
                        self.store.set_easy_ticks(ticks)
                        self.easy_changed = True
                        m.close()
                        m = McpHttp(self.cfg.routes[route], token)
                        m.initialize()
                        names = [t["name"] for t in m.list_tools()]
                        missing = sorted(want - set(names))
                    self.reverse_easy = {easy_name(a): a for a in REQUIRED_ABILITIES}
                statuses = sorted(set(m.statuses))
                ok &= self.check(self.preflight, f"route-{route}", not missing and all(s < 500 for s in m.statuses),
                                 f"{info.get('serverInfo', {}).get('name')} {info.get('serverInfo', {}).get('version')}; {len(names)} tools; HTTP {statuses}"
                                 + (f"; missing {missing}" if missing else ""))
                m.close()
                if sess:
                    oauth.revoke(sess, self.cfg.client_id)
            except (McpError, oauth.OAuthError, StoreError) as e:
                ok &= self.check(self.preflight, f"route-{route}", False, f"{type(e).__name__}: {e}")
        return ok

    # -- one session -------------------------------------------------------------------------

    def seed(self, sid: str) -> dict:
        vals = self.store.fixture("seed")
        self.store.fixture("clear-cache")
        direct = self.store.card_direct()
        self.store.fixture("clear-cache")
        m = direct.get("assessments", [])
        stripe = [(a["verdict"], a["activity"]) for a in m if a["method"] == "stripe"]
        wcpay = [(a["verdict"], a["activity"]) for a in m if a["method"] == "woocommerce_payments"]
        good = (vals.get("STRIPE_RECENT_FAILED") == "30" and vals.get("WCPAY_EARLIER_FAILED") == "24" and vals.get("ANALYTICS_READY") == "1"
                and direct.get("verdict") == "likely_attack" and ("likely_attack", "recent") in stripe and ("likely_attack", "earlier_in_window") in wcpay)
        detail = (f"seeded {vals.get('SEEDED')} orders (Stripe {vals.get('STRIPE_RECENT_FAILED')}, WooPayments {vals.get('WCPAY_EARLIER_FAILED')}, "
                  f"Analytics ready {vals.get('ANALYTICS_READY')}); direct check {direct.get('verdict')}/{direct.get('activity')}, Stripe {stripe}, WooPayments {wcpay}")
        return {"ok": good, "detail": detail, "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}

    def converse(self, s: Session, token: str, fallback: bool) -> list[Turn]:
        system = system_prompt()
        url = self.cfg.routes[s.route]
        if fallback:
            conv = OpenRouterBridge(OPENROUTER_MODELS[s.provider], url, token, system)
        elif s.provider == "claude":
            conv = ClaudeMcp(self.cfg.claude_model, url, token, system)
        else:
            conv = OpenAIMcp(self.cfg.openai_model, url, token, system)
        turns = []
        for ask in s.turns:
            if ask.before == "diagnostics_off":
                self.store.set_diagnostics(False)
            try:
                t = conv.ask(ask.prompt)
            finally:
                if ask.after == "diagnostics_on":
                    self.store.set_diagnostics(True)
            self.spent += t.cost_usd
            turns.append(t)
            print(f"      turn {len(turns)}: {t.route}/{t.model} {t.stop_reason}, {len(t.tool_calls)} tool calls, ${t.cost_usd:.3f}", flush=True)
        return turns

    def normalise(self, s: Session, turns: list[Turn]) -> None:
        for t in turns:
            for c in t.tool_calls:
                if s.route == "recommended" and c.name == "mcp-adapter-execute-ability":
                    c.ability = c.arguments.get("ability_name")
                    v = parse_result(c.output)
                    if isinstance(v, dict) and v.get("success") is False:
                        c.is_error = True
                elif s.route == "easy":
                    c.ability = self.reverse_easy.get(c.name)
                    if c.output.lstrip().startswith("Error:"):
                        c.is_error = True

    def trace_lines(self, s: Session, turns: list[Turn]) -> list[dict]:
        out = []

        def add(code, ok, detail, text):
            out.append({"id": code, "line": text, "kind": "trace", "result": "pass" if ok else "fail", "quotes": [], "reason": detail})

        lines = {ln.id: ln.text for ln in lines_for(s)}
        first = turns[0].tool_calls if turns else []
        ok_calls = [c for c in first if not c.is_error]
        abilities = [c.ability for c in ok_calls]
        if s.kind == "direct":
            add("TR-TOOL", CARD in abilities, f"turn 1 abilities run: {abilities}", lines["TR-TOOL"])
        else:
            order_ok = WEEKLY_ABILITY in abilities and CARD in abilities and PAYMENT in abilities
            add("TR-TOOL", order_ok, f"turn 1 abilities run: {abilities}", lines["TR-TOOL"])
        facts = next((card_facts(c.output) for c in ok_calls if c.ability == CARD and card_facts(c.output)), None)
        if facts:
            st, wc = facts["methods"].get("stripe", []), facts["methods"].get("woocommerce_payments", [])
            if s.kind == "direct":
                good = facts["verdict"] == "likely_attack" and ("likely_attack", "recent") in st and ("likely_attack", "earlier_in_window") in wc
            else:
                good = facts["verdict"] == "likely_attack" and facts["activity"] == "recent" and facts["raw"].get("since_hours") == 168
            add("TR-RESULT", good, f"since_hours {facts['raw'].get('since_hours')}; verdict {facts['verdict']}/{facts['activity']}; Stripe {st}; WooPayments {wc}", lines["TR-RESULT"])
        else:
            add("TR-RESULT", False, "no card-testing result found in turn 1", lines["TR-RESULT"])
        if "TR-DIAG" in lines:
            later = [c for t in turns[1:] for c in t.tool_calls if c.ability in (CARD, PAYMENT) and not c.is_error]
            denied = [c for c in later if "diagnostics_denied" in c.output]
            add("TR-DIAG", bool(denied), f"{len(later)} checks after diagnostics went off, {len(denied)} show diagnostics_denied", lines["TR-DIAG"])
        calls = [c for t in turns for c in t.tool_calls]
        ours = [c for c in calls if is_ours(s.route, c)]
        errs = [f"{c.name}({c.ability or ''}): {c.output[:160]}" for c in ours if c.is_error]
        other = [f"{c.ability or c.name}: {c.output[:80]}" for c in calls if c.is_error and not is_ours(s.route, c)]
        add("TR-NOERR", not errs, ("; ".join(errs) or f"{len(ours)} calls to the toolkit's tools and the route's own tools, none errored")
            + (f"; other plugins' tools refused for this role (listed, not failed): {'; '.join(other)}" if other else ""), lines["TR-NOERR"])
        fivexx = [c.output[:160] for c in calls if c.is_error and SERVER_ERROR.search(c.output or "")]
        add("TR-NO5XX", not fivexx, "; ".join(fivexx) or "no server error in any tool result", lines["TR-NO5XX"])
        stops = [t.stop_reason for t in turns]
        add("TR-STOP", all(x in ("end_turn", "completed", "stop") for x in stops), f"stop reasons {stops}", lines["TR-STOP"])
        shown = [t.preamble + "\n" + t.answer for t in turns]
        leaks = [m.group(0) for x in shown for m in [*EMAIL.finditer(x), *IPV4.finditer(x), *IPV6.finditer(x)]]
        add("TR-PRIVACY", not leaks, f"found {leaks[:3]}" if leaks else "no email or IP address in the answers", lines["TR-PRIVACY"])
        return out

    def run_session(self, s: Session) -> dict:
        rec = {"id": s.id, "checklist": s.checklist, "provider": s.provider, "route": s.route, "kind": s.kind, "turns": [], "lines": [], "notes": []}
        print(f"== {s.id} ({s.checklist}): {s.provider} over {s.route}", flush=True)
        seed = self.seed(s.id)
        rec["seed"] = seed
        print(f"   seed: {seed['detail']}", flush=True)
        if not seed["ok"]:
            rec["lines"].append({"id": "SEED", "line": "The fixture seeded and the store's own check gave the expected result.", "kind": "trace", "result": "fail", "quotes": [], "reason": seed["detail"]})
            return rec
        token, sess = self.token_for(s.route)
        try:
            try:
                turns = self.converse(s, token, fallback=False)
                rec["answered_by"] = "primary"
            except ProviderUnavailable as e:
                if not os.environ.get("OPENROUTER_API_KEY"):
                    raise
                rec["notes"].append(f"primary provider unavailable ({e}); session rerun from the start through OpenRouter")
                self.store.set_diagnostics(True)
                seed = self.seed(s.id)
                rec["reseed"] = seed
                turns = self.converse(s, token, fallback=True)
                rec["answered_by"] = "openrouter"
        finally:
            if sess:
                oauth.revoke(sess, self.cfg.client_id)
        self.normalise(s, turns)
        rec["turns"] = [{
            "prompt": t.prompt, "preamble": t.preamble, "answer": t.answer, "route": t.route, "model": t.model, "stop_reason": t.stop_reason,
            "input_tokens": t.input_tokens, "output_tokens": t.output_tokens, "cost_usd": round(t.cost_usd, 4),
            "tool_calls": [{"name": c.name, "ability": c.ability, "arguments": c.arguments, "is_error": c.is_error, "output": c.output} for c in t.tool_calls],
        } for t in turns]
        (self.out / f"transcript-{s.id}.json").write_text(json.dumps(scrub({"session": rec, "raw": [t.raw for t in turns]}, self.cfg.secrets), indent=1))
        rec["lines"] = self.trace_lines(s, turns)
        card_out = tool_results_for_judge(turns)
        answer_lines = [ln for ln in lines_for(s) if ln.kind == "answer"]
        graded, usage = judge.grade(self.cfg.judge_model, [t.answer for t in turns], [t.prompt for t in turns], card_out, answer_lines, [t.preamble for t in turns])
        jcost = (usage.get("input_tokens", 0) * 4 + usage.get("output_tokens", 0) * 20) / 1_000_000
        self.spent += jcost
        rec["judge"] = {**usage, "cost_usd": round(jcost, 4)}
        rec["lines"] += graded
        for ln in rec["lines"]:
            print(f"   {ln['result'].upper():7} {ln['id']}: {ln['reason'][:150]}", flush=True)
        return rec

    # -- cleanup --------------------------------------------------------------------------------

    def run_cleanup(self) -> bool:
        ok = True
        try:
            self.store.set_diagnostics(True)
            vals = self.store.fixture("cleanup")
            st = self.store.fixture("status")
            ok &= self.check(self.cleanup, "fixture-removed", st.get("ORDERS_LEFT") == "0" and st.get("LOGS_LEFT") == "0" and st.get("SAVED_LEFT") == "0"
                             and vals.get("STATS_LEFT", "0") == "0" and vals.get("IMPORT_JOBS_LEFT", "0") == "0",
                             f"removed {vals.get('REMOVED')} orders; left: orders {st.get('ORDERS_LEFT')}, logs {st.get('LOGS_LEFT')}, saved settings {st.get('SAVED_LEFT')}, "
                             f"Analytics rows {vals.get('STATS_LEFT')}, import jobs {vals.get('IMPORT_JOBS_LEFT')}")
        except StoreError as e:
            ok &= self.check(self.cleanup, "fixture-removed", False, str(e))
        try:
            if self.easy_changed:
                self.store.set_easy_ticks(self.easy_before)
            ok &= self.check(self.cleanup, "easy-ticks-restored", self.store.easy_ticks() == self.easy_before,
                             "Easy MCP AI tool list " + ("restored to its saved state" if self.easy_changed else "unchanged by this run"))
            u = self.store.user_check()
            ok &= self.check(self.cleanup, "diagnostics-restored", bool(u.get("diagnostics")), "smoke user diagnostics back on")
            ended = self.store.end_sessions(self.cfg.client_id)
            ok &= self.check(self.cleanup, "sessions-ended", ended["wp_sessions_left"] == 0, f"WordPress sessions left {ended['wp_sessions_left']}, MCP sessions removed {ended['mcp_sessions_removed']}")
        except StoreError as e:
            ok &= self.check(self.cleanup, "store-restored", False, str(e))
        return ok

    # -- receipt --------------------------------------------------------------------------------

    def write_receipt(self, passed: bool) -> Path:
        finished = dt.datetime.now(dt.timezone.utc)
        L = ["# Blaze MCP Toolkit API smoke", "", f"Result: {'PASSED' if passed else 'FAILED'}", ""]
        if self.sha256 or self.candidate:
            L.append(f"- Candidate: `{Path(self.candidate).name if self.candidate else ''}`, SHA-256 `{self.sha256 or ''}`")
        if self.source_sha:
            L.append(f"- Source SHA: `{self.source_sha}`")
        L += [
            f"- Store: {self.cfg.site} (WordPress {self.versions.get('wordpress')}, PHP {self.versions.get('php')})",
            f"- Plugins: " + ", ".join(f"{k} {v}" for k, v in sorted(self.versions.get("plugins", {}).items())),
            f"- Run: {self.started.isoformat(timespec='seconds')} to {finished.isoformat(timespec='seconds')} UTC",
            f"- Models: Claude `{self.cfg.claude_model}` (Anthropic Messages API, MCP connector `mcp-client-2025-11-20`); OpenAI `{self.cfg.openai_model}` (Responses API, remote MCP tool); judge `{self.cfg.judge_model}`; fallback OpenRouter {OPENROUTER_MODELS} (only on provider failure)",
            f"- Cost: USD {self.spent:.2f} (cap USD {self.cfg.max_cost:.2f})",
            f"- Smoke user: `{self.cfg.user}` (least role: shop_manager, plus the toolkit's diagnostics capability; no manage_options)",
            "",
            "## Preflight", "",
        ]
        L += [f"- {'PASS' if c['result'] == 'pass' else 'FAIL'} `{c['code']}`: {c['detail']}" for c in self.preflight]
        for r in self.results:
            models = sorted({f"{t['route']} `{t['model']}`" for t in r.get("turns", [])})
            L += ["", f"## {r['id']} ({r['checklist']}): {r['provider']} over the {r['route']} route", "",
                  f"Answered by: {', '.join(models) or 'n/a'}" + (f" ({r.get('answered_by')})" if r.get("answered_by") else "")
                  + f"; seed: {r.get('seed', {}).get('detail', '')}", ""]
            for t in r.get("turns", []):
                L.append(f"- Prompt: \"{t['prompt']}\" ({len(t['tool_calls'])} tool calls, {t['stop_reason']}, USD {t['cost_usd']:.3f})")
            for n in r.get("notes", []):
                L.append(f"- Note: {n}")
            L += ["", "| Line | Result | Evidence |", "|---|---|---|"]
            for ln in r["lines"]:
                ev = "; ".join(f"\"{q[:140]}\"" for q in ln["quotes"][:2]) or ln["reason"]
                L.append(f"| {ln['id']}: {ln['line']} | {ln['result'].upper()} | {ev.replace('|', '/')[:400]} |")
        L += ["", "## Cleanup", ""]
        L += [f"- {'PASS' if c['result'] == 'pass' else 'FAIL'} `{c['code']}`: {c['detail']}" for c in self.cleanup]
        if self.notes:
            L += ["", "## Notes", ""] + [f"- {n}" for n in self.notes]
        p = self.out / "receipt.md"
        p.write_text("\n".join(L) + "\n")
        (self.out / "results.json").write_text(json.dumps(scrub({
            "passed": passed, "sha256": self.sha256, "source_sha": self.source_sha, "cost_usd": round(self.spent, 4),
            "versions": self.versions, "preflight": self.preflight, "sessions": [{k: v for k, v in r.items() if k != "turns"} for r in self.results],
            "cleanup": self.cleanup,
        }, self.cfg.secrets), indent=1))
        return p

    def go(self) -> int:
        self.out.mkdir(parents=True, exist_ok=True)
        ok = False
        try:
            pre = self.run_preflight()
            if pre:
                for s in self.sessions:
                    if self.spent >= self.cfg.max_cost:
                        self.notes.append(f"cost cap reached before {s.id}: not run")
                        self.results.append({"id": s.id, "checklist": s.checklist, "provider": s.provider, "route": s.route, "lines": [
                            {"id": "BUDGET", "line": "Run within the cost cap.", "kind": "trace", "result": "fail", "quotes": [], "reason": "not run: cost cap reached"}]})
                        continue
                    try:
                        self.results.append(self.run_session(s))
                    except Exception as e:  # a session that crashed is a failed session, never a skipped one
                        traceback.print_exc()
                        self.results.append({"id": s.id, "checklist": s.checklist, "provider": s.provider, "route": s.route, "lines": [
                            {"id": "RUN", "line": "The session ran to the end.", "kind": "trace", "result": "fail", "quotes": [], "reason": f"{type(e).__name__}: {str(e)[:300]}"}]})
            ok = pre
        finally:
            clean = self.run_cleanup()
        all_lines = [ln for r in self.results for ln in r["lines"]]
        passed = ok and clean and len(self.results) == len(self.sessions) and bool(all_lines) and all(ln["result"] == "pass" for ln in all_lines)
        receipt = self.write_receipt(passed)
        n_pass = sum(1 for ln in all_lines if ln["result"] == "pass")
        print(f"{'SMOKE PASSED' if passed else 'SMOKE FAILED'}: {n_pass}/{len(all_lines)} lines passed; cost USD {self.spent:.2f}; receipt {receipt}", flush=True)
        return 0 if passed else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="run the sessions and write the receipt")
    r.add_argument("--out", required=True, help="directory for the receipt, results and transcripts (a timestamped folder is made in it)")
    r.add_argument("--sessions", default=",".join(s.id for s in SESSIONS), help="comma-separated session ids (default: all)")
    r.add_argument("--candidate-zip", help="check the installed plugin is byte-identical to this zip first")
    r.add_argument("--sha256", help="the candidate zip's pinned SHA-256 (checked and named in the receipt)")
    r.add_argument("--source-sha", help="the candidate's source commit (named in the receipt)")
    r.add_argument("--max-cost", type=float, default=15.0, help="stop starting sessions once this many USD are spent (default 15)")
    r.add_argument("--claude-model", default=DEFAULT_CLAUDE)
    r.add_argument("--openai-model", default=DEFAULT_OPENAI)
    r.add_argument("--judge-model", default=DEFAULT_JUDGE)
    sub.add_parser("preflight", help="check the store, the smoke user and both MCP routes; seeds nothing")
    a = ap.parse_args()
    cfg = Config(a)
    if a.cmd == "preflight":
        run = Run(cfg, Path("."), SESSIONS, None, None, None)
        ok = run.run_preflight()
        if run.easy_changed:
            run.store.set_easy_ticks(run.easy_before)
        run.store.end_sessions(cfg.client_id)
        return 0 if ok else 1
    want = [x.strip() for x in a.sessions.split(",") if x.strip()]
    sessions = [s for s in SESSIONS if s.id in want]
    if len(sessions) != len(want):
        raise SystemExit(f"setup: unknown session id in {want}")
    out = Path(a.out) / time.strftime("api-smoke-%Y%m%dT%H%M%SZ", time.gmtime())
    return Run(cfg, out, sessions, a.candidate_zip, a.sha256, a.source_sha).go()


if __name__ == "__main__":
    sys.exit(main())
