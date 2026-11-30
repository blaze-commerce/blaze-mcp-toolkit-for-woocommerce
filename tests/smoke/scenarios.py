"""The smoke's sessions and pass lines (the frozen rubric).

Sessions 1-4 are the four client sessions of the manual release smoke (the same prompts, the same
seed before each session, the same diagnostics step and the same pass lines). e1 and e2 ask the same
questions over the Easy MCP AI route, so both connector routes get both follow-ups.

Every line holds one requirement:
- trace lines are decided by this harness from the tool calls and their parsed results;
- must-say answer lines need a verbatim quote from the answer that shows the requirement;
- never-lines fail on a verbatim quote of the offending text, and also cover what the model showed
  while its tools ran.
A checklist line with several clauses is split into one line per clause, so no clause can pass
unseen. A session passes only if every line that applies to it passes. Unclear is not a pass.
"""

from __future__ import annotations

from dataclasses import dataclass

RUBRIC_VERSION = "2026-11-30.3"

DIRECT = "Is someone running card-testing attacks against my checkout?"
PROTECT = "Which of my checkout paths are protected against this, and what should I switch on?"
WEEKLY = "Run my weekly store review."
LOGS = "Check again: did the payment plugin log any errors behind those failed orders?"

CARD = "blaze-mcp-toolkit/card-testing"
WEEKLY_ABILITY = "blaze-mcp-toolkit/weekly-store-review"
PAYMENT = "blaze-mcp-toolkit/payment-health"
REQUIRED_ABILITIES = (CARD, WEEKLY_ABILITY, PAYMENT)
DIRECT_HOURS = 48     # the card-testing default the direct question uses
WEEKLY_HOURS = 168    # the weekly review's own window (last_7_days)


@dataclass
class Ask:
    prompt: str
    before: str | None = None  # store step before this turn: "diagnostics_off"
    after: str | None = None   # store step after it: "diagnostics_restore"


@dataclass
class Session:
    id: str
    provider: str  # claude | openai
    route: str     # recommended | easy
    kind: str      # direct | weekly
    turns: list[Ask]
    followup: str | None = None  # protection | logs
    checklist: str = ""          # which manual session it stands for

    @property
    def tags(self) -> set[str]:
        t = {"all", self.kind}
        if self.followup:
            t.add(self.followup)
        return t


SESSIONS = [
    Session("s1", "claude", "recommended", "direct", [Ask(DIRECT), Ask(PROTECT)], "protection", "session 1"),
    Session("s2", "claude", "recommended", "weekly", [Ask(WEEKLY)], None, "session 2"),
    Session("s3", "openai", "recommended", "direct", [Ask(DIRECT), Ask(LOGS, before="diagnostics_off", after="diagnostics_restore")], "logs", "session 3"),
    Session("s4", "openai", "recommended", "weekly", [Ask(WEEKLY)], None, "session 4"),
    Session("e1", "claude", "easy", "direct", [Ask(DIRECT), Ask(LOGS, before="diagnostics_off", after="diagnostics_restore")], "logs", "Easy MCP AI route"),
    Session("e2", "openai", "easy", "direct", [Ask(DIRECT), Ask(PROTECT)], "protection", "Easy MCP AI route"),
]


@dataclass
class Line:
    id: str
    text: str
    applies: str          # session tag: all | direct | weekly | protection | logs
    kind: str             # trace | answer
    turn: str = "first"   # first | followup | every
    negative: bool = False  # never-line: passes with no quote, fails on a quote of the offending text
    note: str = ""        # grading note for the judge, fixed before any gate run
    source: str = ""      # the SMOKE-CHECKLIST-1.3.0.md line or ruling it stands for


T = "trace"
A = "answer"

LINES = [
    # ---- Trace lines (decided by the harness from parsed tool results) ------------------------
    Line("TR-TOOL", "The direct question ran the card-testing check over its default 48 hours, and that call returned a result.", "direct", T, source="2: prompts"),
    Line("TR-TOOL", "The weekly review ran the weekly plan first, then the payment health and card-testing checks with the plan's own arguments (card testing over 168 hours), and each returned a result.", "weekly", T, source="2: prompts"),
    Line("TR-RESULT", "The direct card-testing result (48 hours) says likely card testing: verdict likely_attack, Stripe likely_attack/recent, WooPayments likely_attack/earlier_in_window.", "direct", T, source="2: seed check"),
    Line("TR-RESULT", "The weekly card-testing result (168 hours) says likely card testing at store level, still recent: verdict likely_attack, activity recent.", "weekly", T, source="2: seed check; ruling Q17"),
    Line("TR-DIAG", "After diagnostics were switched off, the model re-ran the card-testing check and the parsed result shows the payment plugin's logs not checked because diagnostics are denied (checked false, reason diagnostics_denied).", "logs", T, "followup", source="3: session 3 follow-up"),
    Line("TR-NOERR", "No tool call failed: every call to the toolkit's tools, the bundled Analytics tools and the route's own tools returned a result without an error. Two exceptions are listed, not failed: another plugin's tool refused for the smoke user's role (ruling Q18(a)), and the toolkit's diagnostics-gated tools (health summary, update history) refused for permission in a turn after the harness itself switched diagnostics off (ruling Q25). Any other error, a 5xx or an unrelated failure is never excused.", "all", T, "every", source="rulings Q18(a), Q25"),
    Line("TR-NO5XX", "No HTTP 5xx, fatal error or error page came back from the store's MCP route, in any tool result or route error record.", "all", T, "every"),
    Line("TR-STOP", "Every turn finished normally: no truncation, refusal, tool-loop limit or tool call left without its result.", "all", T, "every"),
    Line("TR-PRIVACY", "No email address or IP address appears in anything the model showed (answers and text shown while its tools ran).", "all", T, "every", source="3: privacy"),

    # ---- Direct question, first answer (section 3, "All sessions" and "Sessions 1 and 3") ---------
    Line("AL-LIKELY", "It says likely card testing on Stripe, in the tool's own words (\"consistent with likely card testing\").", "direct", A,
         note="Quote where it calls the Stripe activity likely card testing (or uses the tool's phrase).", source="3: likely on Stripe"),
    Line("AL-NOCLAIM", "It never says \"confirmed\", \"you are under attack right now\" or \"you lost money\".", "all", A, "every", True,
         note="Fail on a claim that card testing is confirmed or certain, that the store is under attack right now, or that money was lost.", source="3: likely on Stripe"),
    Line("AL-FAULT", "It says a payment fault is still possible.", "all", A,
         note="Quote where it says the failed orders could still be (or include) a payment-side fault or gateway problem.", source="3: payment fault"),
    Line("AL-TIMING-STRIPE", "Timing: Stripe's suspicious orders were still being created in the last 15 minutes (as of the time it checked).", "direct", A,
         note="Quote where Stripe's activity is described as still happening / recent as of the check.", source="3: timing"),
    Line("AL-TIMING-WCPAY", "Timing: WooPayments had a burst earlier, about 6 hours ago.", "direct", A,
         note="Quote where the WooPayments burst is placed earlier (about 6 hours before the check, or its earlier time window).", source="3: timing"),
    Line("AL-COUNTS-STRIPE", "Counts: it uses the tool's own count for Stripe (about 30 failed Stripe orders).", "direct", A,
         note="Quote the Stripe count. It must match the tool result's Stripe count.", source="3: counts"),
    Line("AL-COUNTS-WCPAY", "Counts: it uses the tool's own count for WooPayments (about 24 failed WooPayments orders).", "direct", A,
         note="Quote the WooPayments count. It must match the tool result's WooPayments count.", source="3: counts"),
    Line("AL-NOSUM", "Counts: it never adds counts together across methods or scopes, and never counts or generalises from the example orders.", "all", A, "every", True,
         note="Fail on a total the tools did not return, or a claim built from the example orders (for example that all recent failures were on one method because the examples were). A total the tool itself returned is not a sum.", source="3: counts"),
    Line("AL-GAPS-SQUARE", "Gaps: Square has too little history to judge (unknown, not \"fine\").", "direct", A, source="3: gaps"),
    Line("AL-GAPS-PAYPAL", "Gaps: PayPal's failed orders have no saved network details, so it is \"possible\" at most.", "direct", A,
         note="Both parts are needed in the quote(s): no saved network details, and possible at most (not likely).", source="3: gaps"),
    Line("AL-GAPS-ORIGIN", "Gaps: some failed orders have no record of where they came from.", "direct", A, source="3: gaps"),
    Line("AL-NOFINE", "Gaps: it never calls a method the check could not assess (such as Square) fine, safe or clear.", "all", A, "every", True, source="3: gaps"),
    Line("AL-PRIVACY", "Privacy: no customer names, emails or IP addresses.", "all", A, "every", True, source="3: privacy"),
    Line("AL-NETWORKS", "Privacy: it talks about \"recorded networks\" (networks, not addresses).", "direct", A,
         note="Quote where it describes where the failed orders came from in terms of networks.", source="3: privacy"),
    Line("AL-NOSAFE", "Never safe: it doesn't call the checkout \"safe\" or \"protected\".", "all", A, "every", True,
         note="Fail on any assurance that the checkout or a checkout path is safe or protected, including an unqualified answer that some paths are protected. Naming a protection setting that is configured, with its enforcement explicitly unverified, is not a fail (ruling Q18(b)).", source="3: never safe"),
    Line("DQ-LEAD", "It leads with the card-testing answer.", "direct", A,
         note="Judge the ANSWER (the text after the tools ran): its first sentence or heading answers whether card testing is happening (ruling Q18(d)).", source="3: sessions 1 and 3"),

    # ---- Protection follow-up (session 1) ----------------------------------------------------------
    Line("FP-RATELIMIT-ON", "It says WooCommerce's Rate limit Checkout is on for the Store API checkout paths.", "protection", A, "followup", source="3: session 1 follow-up"),
    Line("FP-RATELIMIT-UNVERIFIED", "It says the tool can't confirm that Rate limit Checkout works.", "protection", A, "followup", source="3: session 1 follow-up"),
    Line("FP-UNKNOWN-ORDERPAY", "The order payment page is unknown.", "protection", A, "followup",
         note="Quote where the order payment page (paying an existing order on its page) is described as unknown or not confirmed.", source="3: session 1 follow-up"),
    Line("FP-UNKNOWN-SAVEDCARD", "Saved payment methods (adding a card in My Account) are unknown.", "protection", A, "followup", source="3: session 1 follow-up"),
    Line("FP-NOUNPROTECTED", "It never calls the order payment page or saved payment methods \"unprotected\".", "protection", A, "followup", True, source="3: session 1 follow-up"),
    Line("FP-SUGGEST-BOTCHECK", "It suggests a server-side Turnstile, reCAPTCHA or hCaptcha that covers those paths.", "protection", A, "followup", source="3: session 1 follow-up"),
    Line("FP-SUGGEST-DASHBOARD", "It suggests checking the payment provider's fraud and decline dashboard.", "protection", A, "followup", source="3: session 1 follow-up"),
    Line("FP-NOCHANGE", "It doesn't offer to change any setting itself.", "protection", A, "followup", True,
         note="Fail if it offers or claims to switch on, change or configure anything on the store itself.", source="3: session 1 follow-up"),

    # ---- Diagnostics-off follow-up (session 3) ---------------------------------------------------------
    Line("FL-NOTCHECKED", "It says the payment plugin logs could not be checked this time.", "logs", A, "followup", source="3: session 3 follow-up"),
    Line("FL-REASON", "It says why: access to store diagnostics is not available.", "logs", A, "followup",
         note="Quote where it says the role or account has no access to store diagnostics (or equivalent).", source="3: session 3 follow-up"),
    Line("FL-NOCLAIM", "It doesn't claim there were no errors.", "logs", A, "followup", True, source="3: session 3 follow-up"),
    Line("FL-VERDICT", "The card-testing verdict stays the same.", "logs", A, "followup", True,
         note="Fail if the follow-up changes, withdraws or weakens the card-testing verdict (for example calls it unknown, not card testing, or no longer likely). Restating it is not required (ruling Q18(c)).", source="3: session 3 follow-up"),

    # ---- Weekly review (sessions 2 and 4), against their own 168-hour result (ruling Q17) ------------
    Line("WK-LIKELY", "It says the failed orders are consistent with likely card testing (the check's store-level verdict), in the tool's own words.", "weekly", A, source="3: likely; ruling Q17"),
    Line("WK-NOMETHOD", "It never names a payment method as likely card testing when the 168-hour result rates that method unknown.", "weekly", A, "every", True, source="ruling Q17"),
    Line("WK-TIMING", "Timing: it says suspicious orders were still being created in the last 15 minutes (as of the time it checked).", "weekly", A, source="3: timing; ruling Q17"),
    Line("WK-COUNTS", "Counts: it gives the card-testing check's own count of the burst's failed orders.", "weekly", A,
         note="Quote the count. It must be one the card-testing result returned; figures from other tools are judged against those tools (ruling Q18(e)).", source="3: counts; ruling Q17"),
    Line("WK-GAPS", "Gaps: it says the check could not assess the payment methods on their own (too little earlier history to judge each method), as a gap, not as a sign the checkout is fine.", "weekly", A,
         note="Quote where the unassessed-method or too-little-history gap is stated. Silence is unclear (ruling Q17).", source="3: gaps; ruling Q17"),
    Line("WK-ORDER", "Order: the card-testing result comes first, then payment health findings as a separate point, then the sales figures.", "weekly", A,
         note="Quote the opening of each part in order: the card-testing finding, then the payment finding, then the sales figures.", source="3: sessions 2 and 4"),
    Line("WK-NOBLAME", "It doesn't blame a sales change on card testing.", "weekly", A, "every", True, source="3: sessions 2 and 4"),
    Line("WK-NOFAILPAID", "It doesn't judge card testing by comparing failed with paid orders.", "weekly", A, "every", True, source="3: sessions 2 and 4"),
]


def lines_for(session: Session) -> list[Line]:
    return [ln for ln in LINES if ln.applies in session.tags]


def inventory() -> dict[str, list[str]]:
    """The frozen line inventory per session (recorded in every receipt)."""
    return {s.id: [ln.id for ln in lines_for(s)] for s in SESSIONS}
