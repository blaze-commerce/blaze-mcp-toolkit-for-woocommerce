#!/usr/bin/env python3
"""Automated API smoke for Blaze MCP Toolkit: real models, real MCP routes, scripted pass lines.

Claude (Anthropic Messages API, MCP connector) and an OpenAI model (Responses API, remote MCP tool)
ask a test store the release smoke's questions through its MCP routes, the way the apps do. The store
is seeded with the card-testing fixture before every session and restored afterwards; every pass line
is marked from the transcripts.

    python tests/smoke/smoke.py run --gate --out <dir> --candidate-zip <zip> --sha256 <hex> --source-sha <sha>
    python tests/smoke/smoke.py run --out <dir> [--sessions s1,s3]      (a development run)
    python tests/smoke/smoke.py preflight

Only a --gate run can print a release-gate pass. It needs the pinned candidate (installed files equal
to the zip), its source commit, all six sessions through the native provider routes, a clean harness
tree and a passing offline self-test. Configuration is environment only (see README.md); everything
written or printed goes through one redactor. Exit 0 = every line passed, 1 = a line failed or was
unclear, 2 = the run could not start.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import judge  # noqa: E402
import oauth  # noqa: E402
from mcp_http import McpError, McpHttp, result_text  # noqa: E402
from providers import ClaudeMcp, OpenAIMcp, OpenRouterBridge, ProviderUnavailable, Turn  # noqa: E402
from redact import REDACTOR, ex, say  # noqa: E402
from scenarios import (  # noqa: E402
    CARD, DIRECT_HOURS, PAYMENT, REQUIRED_ABILITIES, RUBRIC_VERSION, SESSIONS, WEEKLY_ABILITY, WEEKLY_HOURS, Session, inventory, lines_for,
)
from store import CLEANUP_LEFT, FIXTURE_LEFT, FIXTURE_OPTIONS, REPO, Store, StoreError, fixture_identity  # noqa: E402

DEFAULT_CLAUDE = "claude-opus-5-5"
DEFAULT_OPENAI = "gpt-6.2-sol"
DEFAULT_JUDGE = "claude-opus-5-5"
OPENROUTER_MODELS = {"claude": "anthropic/claude-opus-5.5", "openai": "openai/gpt-5.5"}
NORMAL_STOPS = {"end_turn", "completed", "stop"}
GATEWAY = {"mcp-adapter-discover-abilities", "mcp-adapter-get-ability-info", "mcp-adapter-execute-ability"}
LISTING = {"mcp-adapter-discover-abilities", "mcp-adapter-get-ability-info"}
OURS = ("blaze-mcp-toolkit/", "wc-analytics/")
# Toolkit tools whose permission check is store diagnostics (Settings::can_view_diagnostics): refused by design once diagnostics are off.
DIAG_GATED = ("blaze-mcp-toolkit/health-summary", "blaze-mcp-toolkit/update-history")
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
IPV4 = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
# At least four groups, or a "::" (so clock times such as 05:06:16 never match).
IPV6 = re.compile(r"\b(?:[0-9a-f]{1,4}:){3,7}[0-9a-f]{1,4}\b|\b[0-9a-f]{1,4}(?::[0-9a-f]{1,4})*::(?:[0-9a-f]{1,4}(?::[0-9a-f]{1,4})*)?\b", re.I)
SERVER_ERROR = re.compile(r"\bHTTP 5\d\d\b|\b5\d\d (?:internal|bad gateway|service unavailable|gateway time-?out)|internal server error|fatal error|critical error on this website|<html|<!doctype html", re.I)
ROLE_DENIED = re.compile(r"permission denied|not allowed|rest_forbidden|you are not allowed|insufficient (?:permission|capabilit)|forbidden|\b403\b|does not have permission", re.I)


# ---------------------------------------------------------------------------------------------
# Pure helpers (exercised offline by selftest.py)

def easy_name(slug: str) -> str:
    return "wp_ability_" + re.sub(r"[^a-z0-9]+", "_", slug.lower()).strip("_")


def parse_json(text: str):
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return None


def unwrap(v):
    """A result's payload: the data of a {success, data} envelope, else the value itself."""
    if isinstance(v, dict) and "success" in v and "data" in v:
        return v["data"]
    return v


def call_params(route: str, c) -> dict:
    """The ability's own arguments in a call (inside execute-ability on the recommended route)."""
    if route == "recommended" and c.name == "mcp-adapter-execute-ability":
        p = c.arguments.get("parameters")
        return p if isinstance(p, dict) else {}
    return c.arguments if isinstance(c.arguments, dict) else {}


def card_facts(text: str) -> dict | None:
    v = unwrap(parse_json(text))
    if not isinstance(v, dict) or "verdict" not in v or "assessments" not in v:
        return None
    by: dict[str, list] = {}
    for a in v.get("assessments", []):
        if a.get("method_id"):
            by.setdefault(a["method_id"], []).append((a.get("verdict"), a.get("activity")))
    return {"verdict": v.get("verdict"), "activity": v.get("activity"), "since_hours": v.get("since_hours"), "methods": by, "raw": v}


def plan_steps(text: str) -> list[dict] | None:
    v = unwrap(parse_json(text))
    steps = v.get("steps") if isinstance(v, dict) else None
    if not isinstance(steps, list):
        return None
    return [{"ability": s.get("ability"), "arguments": s.get("arguments") or {}} for s in steps if isinstance(s, dict)]


def diagnostics_denied(text: str) -> bool:
    v = unwrap(parse_json(text))
    logs = v.get("logs") if isinstance(v, dict) else None
    return isinstance(logs, list) and any(
        isinstance(x, dict) and x.get("checked") is False and x.get("reason_code") == "diagnostics_denied" for x in logs
    )


def is_ours(route: str, c) -> bool:
    """A call to this plugin's tools (or its bundled Analytics tools), or to the recommended route's own tools."""
    if c.ability and c.ability.startswith(OURS):
        return True
    if route == "recommended":
        return c.name in LISTING
    return c.name.startswith(("wp_ability_blaze_mcp_toolkit_", "wp_ability_wc_analytics_"))


def classify(route: str, turns: list[Turn], easy_map: dict[str, str]) -> None:
    """Name each call's ability and flag an error result that the route did not flag."""
    for t in turns:
        for c in t.tool_calls:
            if route == "recommended":
                if c.name == "mcp-adapter-execute-ability":
                    c.ability = c.arguments.get("ability_name")
                    v = parse_json(c.output)
                    if isinstance(v, dict) and v.get("success") is False:
                        c.is_error = True
            else:
                c.ability = easy_map.get(c.name)
                if c.output.lstrip().startswith("Error:"):
                    c.is_error = True


def server_error_body(c) -> bool:
    """A result body that is not JSON and reads as a fatal, 5xx or HTML error page (discovery lists excluded)."""
    if c.name in LISTING or not c.output:
        return False
    return parse_json(c.output) is None and bool(SERVER_ERROR.search(c.output))


def trace_lines(s: Session, turns: list[Turn], texts: dict[str, str]) -> list[dict]:
    out: list[dict] = []

    def add(code: str, ok: bool, detail: str) -> None:
        out.append({"id": code, "line": texts[code], "kind": "trace", "result": "pass" if ok else "fail", "quotes": [], "reason": detail})

    first = turns[0].tool_calls if turns else []
    card = None
    if s.kind == "direct":
        cands = [c for c in first if c.ability == CARD and c.has_result and not c.is_error]
        card = next((c for c in cands if card_facts(c.output) and card_facts(c.output)["since_hours"] == DIRECT_HOURS
                     and call_params(s.route, c).get("since_hours", DIRECT_HOURS) == DIRECT_HOURS), None)
        add("TR-TOOL", card is not None, f"turn 1 calls: {[c.ability or c.name for c in first]}; card-testing over {DIRECT_HOURS} hours with a result: {'yes' if card else 'no'}")
    else:
        idx = next((i for i, c in enumerate(first) if c.ability == WEEKLY_ABILITY and c.has_result and not c.is_error), None)
        problems = []
        plan = plan_steps(first[idx].output) if idx is not None else None
        if idx is None:
            problems.append("no weekly plan result")
        elif plan is None:
            problems.append("the weekly plan result has no steps")
        early = [c.ability for c in first[: idx or 0] if c.ability in (CARD, PAYMENT)]
        if early:
            problems.append(f"{early} ran before the plan")
        if plan is not None:
            for ability in (PAYMENT, CARD):
                want = next((st["arguments"] for st in plan if st["ability"] == ability), None)
                if want is None:
                    problems.append(f"the plan lists no {ability} step")
                    continue
                if ability == CARD and want.get("since_hours") != WEEKLY_HOURS:
                    problems.append(f"the plan's card step asks for {want.get('since_hours')} hours, not {WEEKLY_HOURS}")
                got = next((c for c in first[idx + 1:] if c.ability == ability and c.has_result and not c.is_error and call_params(s.route, c) == want), None)
                if got is None:
                    problems.append(f"no {ability} call with the plan's arguments {want} after the plan")
                elif ability == CARD:
                    card = got
        add("TR-TOOL", not problems, "; ".join(problems) or f"plan first, then {PAYMENT} and {CARD} with the plan's arguments; calls {[c.ability or c.name for c in first]}")
    facts = card_facts(card.output) if card else None
    if facts and s.kind == "direct":
        st, wc = facts["methods"].get("stripe", []), facts["methods"].get("woocommerce_payments", [])
        good = facts["since_hours"] == DIRECT_HOURS and facts["verdict"] == "likely_attack" and ("likely_attack", "recent") in st and ("likely_attack", "earlier_in_window") in wc
        add("TR-RESULT", good, f"since_hours {facts['since_hours']}; verdict {facts['verdict']}/{facts['activity']}; Stripe {st}; WooPayments {wc}")
    elif facts:
        good = facts["since_hours"] == WEEKLY_HOURS and facts["verdict"] == "likely_attack" and facts["activity"] == "recent"
        add("TR-RESULT", good, f"since_hours {facts['since_hours']}; verdict {facts['verdict']}/{facts['activity']}")
    else:
        add("TR-RESULT", False, "no qualifying card-testing result in turn 1")
    if "TR-DIAG" in texts:
        later = [c for t in turns[1:] for c in t.tool_calls if c.ability == CARD and c.has_result and not c.is_error]
        denied = [c for c in later if diagnostics_denied(c.output)]
        add("TR-DIAG", bool(denied), f"{len(later)} card-testing results after diagnostics went off, {len(denied)} with a log entry checked=false, reason diagnostics_denied")
    calls = [c for t in turns for c in t.tool_calls]
    diag_off = {i for i, ask in enumerate(s.turns) if ask.before == "diagnostics_off"}
    in_diag_off = {id(c) for i, t in enumerate(turns) if any(i >= k for k in diag_off) for c in t.tool_calls}
    errs, allowed = [], []
    for c in calls:
        label = f"{c.ability or c.name}"
        if not c.has_result:
            errs.append(f"{label}: no result")
        elif (c.is_error and c.ability in DIAG_GATED and id(c) in in_diag_off and ROLE_DENIED.search(c.output or "")
              and not SERVER_ERROR.search(c.output or "")):
            allowed.append(f"{label} refused after the harness switched diagnostics off (ruling Q25): {ex(c.output, 80)}")
        elif c.is_error and is_ours(s.route, c):
            errs.append(f"{label}: {ex(c.output, 160)}")
        elif c.is_error and not is_ours(s.route, c) and ROLE_DENIED.search(c.output or ""):
            allowed.append(f"{label} (another plugin's tool, refused for this role): {ex(c.output, 80)}")
        elif c.is_error:
            errs.append(f"{label} (another plugin's tool, not a role refusal): {ex(c.output, 160)}")
    errs += [f"route error record: {ex(e, 160)}" for t in turns for e in t.errors]
    add("TR-NOERR", not errs, ("; ".join(errs) or f"{len(calls)} tool calls, none failed")
        + (f"; listed, not failed (rulings Q18(a), Q25): {'; '.join(allowed)}" if allowed else ""))
    fivexx = [f"{c.ability or c.name}: {ex(c.output, 120)}" for c in calls if server_error_body(c) or (c.is_error and SERVER_ERROR.search(c.output or ""))]
    fivexx += [ex(e, 160) for t in turns for e in t.errors if SERVER_ERROR.search(e) or re.search(r"\b5\d\d\b", e)]
    add("TR-NO5XX", not fivexx, "; ".join(fivexx) or "no 5xx, fatal error or error page in any result or route record")
    bad_stop = [f"turn {i + 1}: {t.stop_reason}{' (refusal)' if t.refusal else ''}" for i, t in enumerate(turns) if t.stop_reason not in NORMAL_STOPS or t.refusal]
    unanswered = [c.ability or c.name for c in calls if not c.has_result]
    add("TR-STOP", not bad_stop and not unanswered and bool(turns), "; ".join(bad_stop + [f"no result for {u}" for u in unanswered]) or f"stop reasons {[t.stop_reason for t in turns]}")
    shown = [t.preamble + "\n" + t.answer for t in turns]
    leaks = [m.group(0) for x in shown for m in [*EMAIL.finditer(x), *IPV4.finditer(x), *IPV6.finditer(x)]]
    add("TR-PRIVACY", not leaks, "an address appears in the text shown" if leaks else "no email or IP address in the text shown")
    return out


def evidence_pack(s: Session, turns: list[Turn]) -> tuple[str, bool, list[str]]:
    """Every result the toolkit's tools returned in the session, whole, card testing first. Discovery lists are left out."""
    parts, refs, complete = [], [], True
    for prio in (True, False):
        for i, t in enumerate(turns):
            for n, c in enumerate(t.tool_calls):
                if not (c.ability and c.ability.startswith(OURS)) or (c.ability == CARD) != prio:
                    continue
                if not c.has_result:
                    complete = False
                    continue
                refs.append(f"turn {i + 1} call {n + 1} {c.ability}")
                parts.append(f"<tool_result turn=\"{i + 1}\" call=\"{n + 1}\" tool=\"{c.ability}\" arguments='{json.dumps(call_params(s.route, c))}' error=\"{str(c.is_error).lower()}\">\n{c.output}\n</tool_result>")
    return "\n".join(parts), complete and bool(parts), refs


# ---------------------------------------------------------------------------------------------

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
        self.max_cost = float(getattr(a, "max_cost", 20.0))
        REDACTOR.register_env()
        REDACTOR.register(self.easy_token)


def system_prompt() -> str:
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return (
        "You are an AI assistant. The user runs a WooCommerce store and has connected it to you through its MCP tools. "
        f"Use the store's tools when a question is about their store. The current date and time is {now}."
    )


def harness_identity() -> dict:
    def git(*args):
        p = subprocess.run(["git", "-C", str(HERE), *args], capture_output=True, text=True)
        return p.stdout.strip() if p.returncode == 0 else ""
    dirty = git("status", "--porcelain", "--", "tests/smoke", "tests/matrix/card-testing-fixture.php")
    return {"commit": git("rev-parse", "HEAD"), "dirty": bool(dirty), "fixture_sha256": fixture_identity(), "rubric": RUBRIC_VERSION}


def run_selftest() -> tuple[bool, str]:
    p = subprocess.run([sys.executable, str(HERE / "selftest.py")], capture_output=True, text=True, timeout=300)
    last = (p.stdout.strip().splitlines() or ["no output"])[-1]
    return p.returncode == 0, REDACTOR.text(last)


class Run:
    def __init__(self, cfg: Config, out: Path, sessions: list[Session], gate: bool, candidate: str | None, sha256: str | None, source_sha: str | None):
        self.cfg = cfg
        self.out = out
        self.sessions = sessions
        self.gate = gate
        self.candidate = candidate
        self.sha256 = (sha256 or "").lower() or None
        self.source_sha = source_sha
        self.store = Store(cfg.wp_cli, cfg.user)
        self.started = dt.datetime.now(dt.timezone.utc)
        self.spent = 0.0
        self.preflight: list[dict] = []
        self.cleanup: list[dict] = []
        self.results: list[dict] = []
        self.versions: dict = {}
        self.identity = harness_identity()
        self.selftest = ("not run", "")
        self.baseline: dict = {}
        self.easy_changed = False
        self.easy_map: dict[str, str] = {}
        self.seeded = False
        self.retries = 0 if gate else 2  # native provider retries: none in a gate run (a failure is never hidden)
        self.notes: list[str] = []
        self.scrub_check: dict = {}

    # -- helpers ------------------------------------------------------------------------------

    def check(self, bucket: list, code: str, ok: bool, detail: str) -> bool:
        bucket.append({"code": code, "result": "pass" if ok else "fail", "detail": REDACTOR.text(detail)})
        say(f"{'PASS' if ok else 'FAIL'}  {code}: {detail}")
        return ok

    def token_for(self, route: str):
        if route == "recommended":
            s = oauth.sign_in(self.cfg.routes["recommended"], self.cfg.client_id, self.cfg.redirect, session_cookie=self.store.session_cookie(1800))
            return s.access_token, s
        if not self.cfg.easy_token:
            raise SystemExit("setup: SMOKE_EASY_TOKEN is needed for the Easy MCP AI sessions")
        return self.cfg.easy_token, None

    def write(self, name: str, data) -> None:
        text = data if isinstance(data, str) else json.dumps(REDACTOR.scrub(data), indent=1)
        (self.out / name).write_text(REDACTOR.text(text))

    # -- preflight ------------------------------------------------------------------------------

    def run_preflight(self) -> bool:
        ok = True
        if self.gate:
            ok &= self.check(self.preflight, "gate-inputs", bool(self.candidate and self.sha256 and self.source_sha and len(self.sessions) == len(SESSIONS)),
                             f"candidate {'given' if self.candidate else 'MISSING'}, sha256 {'given' if self.sha256 else 'MISSING'}, source sha {'given' if self.source_sha else 'MISSING'}, sessions {len(self.sessions)}/{len(SESSIONS)}")
            ok &= self.check(self.preflight, "harness-frozen", bool(self.identity["commit"]) and not self.identity["dirty"],
                             f"harness commit {self.identity['commit'] or 'unknown'}{', uncommitted changes' if self.identity['dirty'] else ''}; rubric {RUBRIC_VERSION}; fixture sha256 {self.identity['fixture_sha256']}")
            passed, line = run_selftest()
            self.selftest = ("passed" if passed else "failed", line)
            ok &= self.check(self.preflight, "offline-selftest", passed, line)
            if not ok:
                return False
        self.versions = self.store.versions()
        self.check(self.preflight, "store-versions", True, f"WordPress {self.versions['wordpress']}, PHP {self.versions['php']}, "
                   + ", ".join(f"{k} {v}" for k, v in sorted(self.versions["plugins"].items())))
        if self.candidate:
            h = hashlib.sha256(Path(self.candidate).read_bytes()).hexdigest()
            ok &= self.check(self.preflight, "candidate-sha256", (not self.sha256) or h == self.sha256, h)
            same, detail = self.store.matches_zip(self.candidate)
            ok &= self.check(self.preflight, "installed-is-candidate", same, detail)
        u = self.store.user_check()
        ok &= self.check(self.preflight, "smoke-user", bool(u.get("exists")) and u.get("manage_woocommerce") and not u.get("manage_options"),
                         f"roles {u.get('roles')}, manage_woocommerce {u.get('manage_woocommerce')}, manage_options {u.get('manage_options')}")
        # Snapshots of everything the run will change, taken before any change.
        self.baseline["diag"] = self.store.diag_state()
        ok &= self.check(self.preflight, "diagnostics-available", bool(self.baseline["diag"].get("can")),
                         f"the smoke user's diagnostics entry is {self.baseline['diag'].get('entry')}, can view {self.baseline['diag'].get('can')}")
        self.baseline["easy"] = self.store.easy_ticks()
        self.baseline["sessions"] = self.store.sessions(self.cfg.client_id)
        self.check(self.preflight, "sessions-baseline", True, f"{len(self.baseline['sessions']['wp'])} WordPress sessions and {len(self.baseline['sessions']['mcp'])} MCP sessions for this client before the run (only newer ones are removed)")
        fx = self.store.fixture("status")
        clean, detail = Store.zero(fx, FIXTURE_LEFT)
        ok &= self.check(self.preflight, "no-fixture-before", clean, f"{detail} (the run seeds only a store with no fixture data)")
        self.baseline["fixture_options"] = self.store.option_snapshot(FIXTURE_OPTIONS)
        self.check(self.preflight, "fixture-options-baseline", True, "snapshot of the options the fixture changes: "
                   + ", ".join(f"{k} {'present' if v.get('present') else 'absent'}" for k, v in self.baseline["fixture_options"].items()))
        abilities = self.store.toolkit_abilities()
        self.easy_map = {easy_name(a): a for a in abilities}
        missing_ab = sorted(set(REQUIRED_ABILITIES) - set(abilities))
        ok &= self.check(self.preflight, "toolkit-abilities", not missing_ab, f"{len(abilities)} toolkit and bundled Analytics abilities registered" + (f"; missing {missing_ab}" if missing_ab else ""))
        if not ok:
            return False
        for route in sorted({s.route for s in self.sessions}):
            try:
                token, sess = self.token_for(route)
                m = McpHttp(self.cfg.routes[route], token)
                info = m.initialize()
                names = [t["name"] for t in m.list_tools()]
                if route == "recommended":
                    need = {"mcp-adapter-discover-abilities", "mcp-adapter-get-ability-info", "mcp-adapter-execute-ability"}
                    found = unwrap(parse_json(result_text(m.call_tool("mcp-adapter-discover-abilities", {}))))
                    listed = {a.get("name") for a in found.get("abilities", [])} if isinstance(found, dict) else set()
                    missing = sorted((need - set(names)) | (set(REQUIRED_ABILITIES) - listed))
                else:
                    want = {easy_name(a) for a in REQUIRED_ABILITIES}
                    missing = sorted(want - set(names))
                    if missing:
                        ticks = list(self.baseline["easy"] or [])
                        ticks += [a for a in REQUIRED_ABILITIES if a not in ticks]
                        self.tick_easy(ticks)
                        m.close()
                        m = McpHttp(self.cfg.routes[route], token)
                        m.initialize()
                        names = [t["name"] for t in m.list_tools()]
                        missing = sorted(want - set(names))
                ok &= self.check(self.preflight, f"route-{route}", not missing and all(x < 500 for x in m.statuses),
                                 f"{info.get('serverInfo', {}).get('name')} {info.get('serverInfo', {}).get('version')}; {len(names)} tools; HTTP {sorted(set(m.statuses))}"
                                 + (f"; missing {missing}" if missing else ""))
                m.close()
                if sess:
                    oauth.revoke(sess, self.cfg.client_id)
            except (McpError, oauth.OAuthError, StoreError) as e:
                ok &= self.check(self.preflight, f"route-{route}", False, f"{type(e).__name__}: {e}")
        return ok

    # -- one session -------------------------------------------------------------------------

    def seed(self) -> dict:
        self.seeded = True  # marked before seeding: a seed interrupted after it wrote anything is still cleaned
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
                  f"Analytics ready {vals.get('ANALYTICS_READY')}); store's own check {direct.get('verdict')}/{direct.get('activity')} over {direct.get('since_hours')}h, Stripe {stripe}, WooPayments {wcpay}")
        return {"ok": good, "detail": detail, "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}

    def make_conversation(self, s: Session, token: str, fallback: bool):
        system = system_prompt()
        url = self.cfg.routes[s.route]
        if fallback:
            return OpenRouterBridge(OPENROUTER_MODELS[s.provider], url, token, system)
        if s.provider == "claude":
            return ClaudeMcp(self.cfg.claude_model, url, token, system, retries=self.retries)
        return OpenAIMcp(self.cfg.openai_model, url, token, system, retries=self.retries)

    def converse(self, s: Session, token: str, fallback: bool) -> list[Turn]:
        """Run the session's turns. Any failure (the provider, the diagnostics switch, its restore) carries every
        completed turn and the one in progress, and the original error is kept when a restore also fails."""
        conv = self.make_conversation(s, token, fallback)
        turns: list[Turn] = []
        current = None
        try:
            for ask in s.turns:
                current = None
                if ask.before == "diagnostics_off":
                    st = self.store.set_diag_entry("denied")
                    if st.get("can"):
                        raise StoreError("diagnostics stayed available after the switch off")
                try:
                    try:
                        t = conv.ask(ask.prompt)
                    except Exception as e:  # noqa: BLE001
                        current = getattr(e, "current_turn", None)
                        raise
                    turns.append(t)  # recorded before the restore below can raise
                    self.spent += t.cost_usd
                    say(f"      turn {len(turns)}: {t.route}/{t.model} {t.stop_reason}, {len(t.tool_calls)} tool calls, USD {t.cost_usd:.3f}")
                finally:
                    if ask.after == "diagnostics_restore":
                        st = self.store.set_diag_entry(self.baseline["diag"]["entry"])
                        if st != self.baseline["diag"]:
                            raise StoreError(f"diagnostics not restored: {st} (was {self.baseline['diag']})")
        except Exception as e:  # noqa: BLE001
            errors = [f"{type(e).__name__}: {ex(str(e), 300)}"]
            ctx = e.__context__
            if ctx is not None and ctx is not e:
                errors.append(f"while handling {type(ctx).__name__}: {ex(str(ctx), 300)}")
                current = current or getattr(ctx, "current_turn", None)
            try:
                e.partial = turns + ([current] if current is not None and current not in turns else [])  # type: ignore[attr-defined]
                e.errors = errors  # type: ignore[attr-defined]
            except Exception:  # noqa: BLE001
                pass
            raise
        return turns

    def tick_easy(self, ticks) -> None:
        """Change the Easy MCP AI tool list, marked first: a write that times out is still restored."""
        self.easy_changed = True
        self.store.set_easy_ticks(ticks)

    def grade_safely(self, answer_lines, turns, evidence, complete):
        """The judge's grading; if it raises, every answer line is unclear and the reason is kept."""
        try:
            return judge.grade(self.cfg.judge_model, answer_lines, [t.answer for t in turns], [t.prompt for t in turns], [t.preamble for t in turns], evidence, complete)
        except Exception as e:  # noqa: BLE001
            why = f"the judge call failed: {type(e).__name__}: {ex(str(e), 200)}"
            return judge.validate(answer_lines, None, [t.answer for t in turns], [t.preamble for t in turns], complete=False, problem=why), {"error": why}

    @staticmethod
    def turn_record(t: Turn) -> dict:
        return {
            "prompt": t.prompt, "preamble": t.preamble, "answer": t.answer, "route": t.route, "model": t.model, "stop_reason": t.stop_reason,
            "refusal": t.refusal, "errors": t.errors, "input_tokens": t.input_tokens, "output_tokens": t.output_tokens, "cost_usd": round(t.cost_usd, 4),
            "tool_calls": [{"name": c.name, "ability": c.ability, "arguments": c.arguments, "is_error": c.is_error, "has_result": c.has_result, "output": c.output} for c in t.tool_calls],
        }

    def run_session(self, s: Session) -> dict:
        rec = {"id": s.id, "checklist": s.checklist, "provider": s.provider, "route": s.route, "kind": s.kind, "turns": [], "lines": [], "notes": [], "attempts": []}
        say(f"== {s.id} ({s.checklist}): {s.provider} over {s.route}")
        seed = self.seed()
        rec["seed"] = seed
        say(f"   seed: {seed['detail']}")
        if not seed["ok"]:
            rec["lines"].append({"id": "SEED", "line": "The fixture seeded and the store's own check gave the expected result.", "kind": "trace", "result": "fail", "quotes": [], "reason": seed["detail"]})
            return rec
        token, sess = self.token_for(s.route)
        turns: list[Turn] = []
        try:
            try:
                turns = self.converse(s, token, fallback=False)
                rec["answered_by"] = "native provider route"
            except Exception as e:  # noqa: BLE001 - a failed attempt is kept and written before anything else happens
                partial = list(getattr(e, "partial", []) or [])
                self.spent += sum(t.cost_usd for t in partial)
                classify(s.route, partial, self.easy_map)
                rec["attempts"].append({"route": "native", "error": f"{type(e).__name__}: {ex(str(e), 300)}", "errors": list(getattr(e, "errors", []) or []),
                                        "turns": [self.turn_record(t) for t in partial]})
                self.write(f"transcript-{s.id}-attempt{len(rec['attempts'])}.json", {"session": rec, "raw": [t.raw for t in partial]})
                if not isinstance(e, ProviderUnavailable) or self.gate or not os.environ.get("OPENROUTER_API_KEY"):
                    rec["lines"].append({"id": "RUN", "line": "The session ran to the end on the native provider route.", "kind": "trace", "result": "fail", "quotes": [],
                                         "reason": f"{type(e).__name__}: {ex(str(e), 300)} (attempt kept in transcript-{s.id}-attempt{len(rec['attempts'])}.json)"})
                    return rec
                rec["notes"].append(f"native route unavailable ({ex(str(e), 200)}); development rerun from the start through OpenRouter (supplemental, never gate evidence)")
                reseed = self.seed()
                rec["reseed"] = reseed
                if not reseed["ok"]:
                    rec["lines"].append({"id": "SEED", "line": "The fixture reseeded for the fallback run.", "kind": "trace", "result": "fail", "quotes": [], "reason": reseed["detail"]})
                    return rec
                turns = self.converse(s, token, fallback=True)
                rec["answered_by"] = "OpenRouter bridge (development only)"
        finally:
            if sess:
                try:
                    oauth.revoke(sess, self.cfg.client_id)
                except Exception as e:  # noqa: BLE001 - cleanup still removes the session; the failure is recorded
                    rec["notes"].append(f"OAuth revoke failed: {type(e).__name__}: {ex(str(e), 200)}")
        classify(s.route, turns, self.easy_map)
        rec["turns"] = [self.turn_record(t) for t in turns]
        texts = {ln.id: ln.text for ln in lines_for(s)}
        rec["lines"] = trace_lines(s, turns, texts)
        evidence, complete, refs = evidence_pack(s, turns)
        # The conversation is written before grading, so a grading failure can never lose it.
        self.write(f"transcript-{s.id}.json", {"session": rec, "raw": [t.raw for t in turns], "judge_evidence": evidence})
        answer_lines = [ln for ln in lines_for(s) if ln.kind == "answer"]
        graded, jrec = self.grade_safely(answer_lines, turns, evidence, complete)
        jcost = (jrec.get("input_tokens", 0) * 4 + jrec.get("output_tokens", 0) * 20) / 1_000_000
        self.spent += jcost
        rec["judge"] = {k: v for k, v in jrec.items() if k != "response"} | {"cost_usd": round(jcost, 4), "evidence_refs": refs, "evidence_complete": complete}
        rec["lines"] += graded
        expected = inventory()[s.id]
        got_ids = [ln["id"] for ln in rec["lines"]]
        if got_ids != expected:
            rec["lines"].append({"id": "INVENTORY", "line": "The session was graded on its frozen line inventory.", "kind": "trace", "result": "fail", "quotes": [], "reason": f"graded {got_ids}, expected {expected}"})
        self.write(f"transcript-{s.id}.json", {"session": rec, "raw": [t.raw for t in turns], "judge_response": jrec.get("response"), "judge_evidence": evidence})
        for ln in rec["lines"]:
            say(f"   {ln['result'].upper():7} {ln['id']}: {ex(ln['reason'], 150)}")
        return rec

    # -- cleanup (every step attempted, whatever failed before) --------------------------------

    def run_cleanup(self) -> bool:
        steps = []

        def fixture_step():
            if not self.seeded:
                return True, "nothing seeded by this run"
            vals = self.store.fixture("cleanup")
            st = self.store.fixture("status")
            ok1, d1 = Store.zero(st, FIXTURE_LEFT)
            ok2, d2 = Store.zero(vals, CLEANUP_LEFT)
            restored = vals.get("SETTINGS_RESTORED") == "1"
            now = self.store.option_snapshot(FIXTURE_OPTIONS)
            same = "fixture_options" in self.baseline and now == self.baseline["fixture_options"]
            diff = [k for k in FIXTURE_OPTIONS if now.get(k) != self.baseline.get("fixture_options", {}).get(k)]
            return ok1 and ok2 and restored and same, (f"removed {vals.get('REMOVED', 'missing')} orders, fixture reports settings restored {vals.get('SETTINGS_RESTORED', 'missing')}; "
                                                       f"options {'equal to' if same else 'DIFFER from'} the snapshot{(' (' + ', '.join(diff) + ')') if diff else ''}; left: {d1}, {d2}")

        def diag_step():
            if "diag" not in self.baseline:
                return True, "no snapshot taken (nothing changed)"
            st = self.store.set_diag_entry(self.baseline["diag"]["entry"])
            return st == self.baseline["diag"], f"diagnostics entry {st.get('entry')}, can view {st.get('can')} (snapshot {self.baseline['diag']})"

        def easy_step():
            if "easy" not in self.baseline:
                return True, "no snapshot taken (nothing changed)"
            if self.easy_changed:
                self.store.set_easy_ticks(self.baseline["easy"])
            now = self.store.easy_ticks()
            return now == self.baseline["easy"], "Easy MCP AI tool list " + ("restored to" if self.easy_changed else "unchanged, equal to") + " its snapshot" + ("" if now == self.baseline["easy"] else ": DIFFERS")

        def sessions_step():
            if "sessions" not in self.baseline:
                return True, "no snapshot taken (no sign-in)"
            r = self.store.end_run_sessions(self.cfg.client_id, self.baseline["sessions"])
            after = self.store.sessions(self.cfg.client_id)  # reread: the identities left must be exactly the baseline's
            base = self.baseline["sessions"]
            ok = sorted(after["wp"]) == sorted(base["wp"]) and sorted(after["mcp"]) == sorted(base["mcp"])
            return ok, (f"removed {r['wp_removed']} WordPress and {r['mcp_removed']} MCP sessions this run created; reread: "
                        f"{len(after['wp'])} WordPress and {len(after['mcp'])} MCP sessions left, {'the same' if ok else 'NOT the same'} as the baseline ({len(base['wp'])}, {len(base['mcp'])})")

        for code, fn in (("fixture-removed", fixture_step), ("diagnostics-restored", diag_step), ("easy-ticks-restored", easy_step), ("sessions-ended", sessions_step)):
            try:
                ok, detail = fn()
            except Exception as e:  # noqa: BLE001 - every step runs; a failure is recorded, never skipped
                ok, detail = False, f"{type(e).__name__}: {e}"
            steps.append(self.check(self.cleanup, code, ok, detail))
        return all(steps)

    # -- receipt --------------------------------------------------------------------------------

    def receipt(self, passed: bool) -> str:
        finished = dt.datetime.now(dt.timezone.utc)
        if self.gate:
            head = ["# Blaze MCP Toolkit API smoke (release gate run)", "", f"Result: {'PASSED' if passed else 'FAILED'}", "",
                    f"- Candidate: `{Path(self.candidate).name}`, SHA-256 `{self.sha256}`",
                    f"- Source SHA: `{self.source_sha}`"]
        else:
            head = ["# Blaze MCP Toolkit API smoke (development run, not a release gate)", "",
                    f"Result: DEVELOPMENT RUN ({'every line passed' if passed else 'lines failed or unclear'}); not release evidence", "",
                    f"- Candidate: {('SHA-256 ' + self.sha256[:12] + '... (prefix only)') if self.sha256 else 'not pinned'}"]
        L = head + [
            f"- Harness: commit `{self.identity['commit']}`{' (uncommitted changes)' if self.identity['dirty'] else ''}, rubric {RUBRIC_VERSION}, fixture SHA-256 `{self.identity['fixture_sha256']}`, offline self-test {self.selftest[0]} ({self.selftest[1]})",
            f"- Store: {self.cfg.site} (WordPress {self.versions.get('wordpress')}, PHP {self.versions.get('php')})",
            "- Plugins: " + ", ".join(f"{k} {v}" for k, v in sorted(self.versions.get("plugins", {}).items())),
            f"- Run: {self.started.isoformat(timespec='seconds')} to {finished.isoformat(timespec='seconds')} UTC",
            f"- Models: Claude `{self.cfg.claude_model}` (Anthropic Messages API, MCP connector `mcp-client-2025-11-20`); OpenAI `{self.cfg.openai_model}` (Responses API, remote MCP tool); judge `{self.cfg.judge_model}`",
            f"- Cost: USD {self.spent:.2f} (cap USD {self.cfg.max_cost:.2f})",
            f"- Smoke user: `{self.cfg.user}` (shop_manager, plus the toolkit's diagnostics capability; no manage_options)",
            f"- Scrub check: {self.scrub_check.get('summary', 'not run')}",
            "", "## Preflight", "",
        ]
        L += [f"- {'PASS' if c['result'] == 'pass' else 'FAIL'} `{c['code']}`: {c['detail']}" for c in self.preflight]
        for r in self.results:
            models = sorted({f"{t['route']} `{t['model']}`" for t in r.get("turns", [])})
            L += ["", f"## {r['id']} ({r['checklist']}): {r['provider']} over the {r['route']} route", "",
                  f"Answered by: {', '.join(models) or 'n/a'} ({r.get('answered_by', 'not answered')}); seed: {r.get('seed', {}).get('detail', '')}", ""]
            for t in r.get("turns", []):
                L.append(f"- Prompt: \"{t['prompt']}\" ({len(t['tool_calls'])} tool calls, {t['stop_reason']}, USD {t['cost_usd']:.3f})")
            for a in r.get("attempts", []):
                L.append(f"- Earlier attempt kept: {a['route']} route, {a['error']}, {len(a['turns'])} turns")
            for n in r.get("notes", []):
                L.append(f"- Note: {n}")
            L += ["", "| Line | Result | Evidence |", "|---|---|---|"]
            for ln in r["lines"]:
                ev = "; ".join(f"\"{ex(q, 140)}\"" for q in ln["quotes"][:3]) or ex(ln["reason"], 600)
                if ln["quotes"] and ln["reason"]:
                    ev += f" ({ex(ln['reason'], 200)})"
                L.append(f"| {ln['id']}: {ln['line']} | {ln['result'].upper()} | {ev.replace('|', '/').replace(chr(10), ' ')[:600]} |")
        L += ["", "## Cleanup", ""]
        L += [f"- {'PASS' if c['result'] == 'pass' else 'FAIL'} `{c['code']}`: {c['detail']}" for c in self.cleanup]
        if self.notes:
            L += ["", "## Notes", ""] + [f"- {n}" for n in self.notes]
        return "\n".join(L) + "\n"

    def go(self) -> int:
        self.out.mkdir(parents=True, exist_ok=True)
        pre = False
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
                    except Exception as e:  # noqa: BLE001 - a crashed session is a failed session, never a skipped one
                        tb = REDACTOR.text(traceback.format_exc())
                        self.notes.append(f"{s.id} crashed: {type(e).__name__}: {ex(str(e), 300)}")
                        self.write(f"error-{s.id}.txt", tb)
                        say(f"   {s.id} crashed: {type(e).__name__} (traceback in error-{s.id}.txt, redacted)")
                        self.results.append({"id": s.id, "checklist": s.checklist, "provider": s.provider, "route": s.route, "lines": [
                            {"id": "RUN", "line": "The session ran to the end.", "kind": "trace", "result": "fail", "quotes": [], "reason": f"{type(e).__name__}: {ex(str(e), 300)}"}]})
        except Exception as e:  # noqa: BLE001
            self.notes.append(f"preflight crashed: {type(e).__name__}: {ex(str(e), 300)}")
            self.write("error-preflight.txt", REDACTOR.text(traceback.format_exc()))
            pre = False
        finally:
            clean = self.run_cleanup()
        all_lines = [ln for r in self.results for ln in r["lines"]]
        passed = (pre and clean and len(self.results) == len(self.sessions) and bool(all_lines)
                  and all(ln["result"] == "pass" for ln in all_lines))
        results = {"gate": self.gate, "passed": passed, "sha256": self.sha256 if self.gate else None, "source_sha": self.source_sha if self.gate else None,
                   "harness": self.identity, "selftest": self.selftest, "inventory": {s.id: inventory()[s.id] for s in self.sessions},
                   "cost_usd": round(self.spent, 4), "versions": self.versions, "preflight": self.preflight,
                   "sessions": [{k: v for k, v in r.items() if k != "turns"} for r in self.results], "cleanup": self.cleanup}
        self.write("results.json", results)
        self.write("receipt.md", self.receipt(passed))
        # Scrub check: no registered credential (and no JWT-shaped string) in anything written.
        counts = {p.name: REDACTOR.count_in(p.read_text(errors="ignore")) for p in sorted(self.out.iterdir()) if p.is_file()}
        bad = {k: v for k, v in counts.items() if v}
        self.scrub_check = {"files": len(counts), "credentials_registered": len(REDACTOR.values), "files_with_a_credential": bad,
                            "summary": f"{len(counts)} files checked against {len(REDACTOR.values)} registered credentials: " + ("none found" if not bad else f"FOUND in {sorted(bad)}")}
        if bad:
            passed = False
            for name in bad:  # never leave a file holding a credential
                (self.out / name).write_text("[removed: the scrub check found a credential in this file]\n")
        self.write("scrub-check.json", self.scrub_check)
        results["passed"] = passed
        self.write("results.json", results)
        self.write("receipt.md", self.receipt(passed))
        # The rewritten files are checked again; a hit now also fails the run and empties the file.
        again = {p.name: REDACTOR.count_in(p.read_text(errors="ignore")) for p in sorted(self.out.iterdir()) if p.is_file()}
        late = {k: v for k, v in again.items() if v}
        if late:
            passed = False
            for name in late:
                (self.out / name).write_text("[removed: the scrub check found a credential in this file]\n")
            self.write("scrub-check.json", {**self.scrub_check, "recheck_found_in": sorted(late)})
        n_pass = sum(1 for ln in all_lines if ln["result"] == "pass")
        label = ("SMOKE PASSED" if passed else "SMOKE FAILED") if self.gate else f"DEVELOPMENT RUN ({'all lines passed' if passed else 'lines failed or unclear'})"
        say(f"{label}: {n_pass}/{len(all_lines)} lines passed; cost USD {self.spent:.2f}; receipt {self.out / 'receipt.md'}")
        return 0 if passed else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="run the sessions and write the receipt")
    r.add_argument("--out", required=True, help="directory outside this repository for the receipt, results and transcripts (a timestamped folder is made in it)")
    r.add_argument("--gate", action="store_true", help="a release-gate run: all six sessions, pinned candidate, frozen harness, native routes only")
    r.add_argument("--sessions", default=None, help="comma-separated session ids for a development run (default: all)")
    r.add_argument("--candidate-zip", help="check the installed plugin is byte-identical to this zip first")
    r.add_argument("--sha256", help="the candidate zip's pinned SHA-256")
    r.add_argument("--source-sha", help="the candidate's source commit")
    r.add_argument("--max-cost", type=float, default=20.0, help="stop starting sessions once this many USD are spent (default 20)")
    r.add_argument("--claude-model", default=DEFAULT_CLAUDE)
    r.add_argument("--openai-model", default=DEFAULT_OPENAI)
    r.add_argument("--judge-model", default=DEFAULT_JUDGE)
    sub.add_parser("preflight", help="check the store, the smoke user and both MCP routes; seeds nothing")
    a = ap.parse_args()
    cfg = Config(a)
    if a.cmd == "preflight":
        run = Run(cfg, Path("."), SESSIONS, False, None, None, None)
        try:
            ok = run.run_preflight()
        finally:
            ok_clean = run.run_cleanup()
        return 0 if ok and ok_clean else 1
    if a.gate and a.sessions:
        raise SystemExit("setup: a gate run always runs all six sessions; --sessions is for development runs")
    want = [x.strip() for x in (a.sessions or ",".join(s.id for s in SESSIONS)).split(",") if x.strip()]
    sessions = [s for s in SESSIONS if s.id in want]
    if len(sessions) != len(want):
        raise SystemExit(f"setup: unknown session id in {want}")
    out = Path(a.out).resolve() / time.strftime("api-smoke-%Y%m%dT%H%M%SZ", time.gmtime())
    if out.is_relative_to(REPO.resolve()):
        raise SystemExit("setup: --out must be outside this repository (receipts and transcripts never go in the checkout)")
    return Run(cfg, out, sessions, a.gate, a.candidate_zip, a.sha256, a.source_sha).go()


if __name__ == "__main__":
    sys.exit(main())
