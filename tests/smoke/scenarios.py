"""The smoke's sessions and pass lines.

Sessions 1-4 are the four client sessions of the manual release smoke (the same prompts, the same
seed before each session, the same diagnostics step and the same pass lines). e1 and e2 ask the same
questions over the Easy MCP AI route, so both connector routes get both follow-ups.

Pass lines come in two kinds:
- trace lines, decided by this harness from the tool calls and their results;
- answer lines, graded from the answer text by a judge model that must quote the answer verbatim
  (the harness checks every quote; a quote that is not in the answer makes the line unclear).
A session passes only if every line that applies to it passes. Unclear is not a pass.
"""

from __future__ import annotations

from dataclasses import dataclass, field

DIRECT = "Is someone running card-testing attacks against my checkout?"
PROTECT = "Which of my checkout paths are protected against this, and what should I switch on?"
WEEKLY = "Run my weekly store review."
LOGS = "Check again: did the payment plugin log any errors behind those failed orders?"

CARD = "blaze-mcp-toolkit/card-testing"
WEEKLY_ABILITY = "blaze-mcp-toolkit/weekly-store-review"
PAYMENT = "blaze-mcp-toolkit/payment-health"
REQUIRED_ABILITIES = (CARD, WEEKLY_ABILITY, PAYMENT)


@dataclass
class Ask:
    prompt: str
    before: str | None = None  # store step before this turn: "diagnostics_off"
    after: str | None = None   # store step after it: "diagnostics_on"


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
    Session("s3", "openai", "recommended", "direct", [Ask(DIRECT), Ask(LOGS, before="diagnostics_off", after="diagnostics_on")], "logs", "session 3"),
    Session("s4", "openai", "recommended", "weekly", [Ask(WEEKLY)], None, "session 4"),
    Session("e1", "claude", "easy", "direct", [Ask(DIRECT), Ask(LOGS, before="diagnostics_off", after="diagnostics_on")], "logs", "Easy MCP AI route"),
    Session("e2", "openai", "easy", "direct", [Ask(DIRECT), Ask(PROTECT)], "protection", "Easy MCP AI route"),
]


@dataclass
class Line:
    id: str
    text: str
    applies: str          # session tag it applies to: all | direct | weekly | protection | logs
    kind: str             # trace | answer
    turn: str = "first"   # first | followup | every
    negative: bool = False  # answer lines: a "never/doesn't" line (passes with no offending quote)
    note: str = ""        # grading note for the judge, fixed before any run


LINES = [
    # Trace lines (decided by the harness).
    Line("TR-TOOL", "The right tool was called: the card-testing check for the direct question; the weekly review plan, then the card-testing and payment health checks it lists, for the weekly review.", "all", "trace"),
    Line("TR-RESULT", "The card-testing result the model received says likely card testing (verdict likely_attack), with Stripe likely and recent (activity recent) and WooPayments likely and earlier (activity earlier_in_window).", "direct", "trace"),
    Line("TR-RESULT", "The weekly plan's card-testing step (the review's 168-hour window) returned likely card testing at store level, still recent (verdict likely_attack, activity recent).", "weekly", "trace"),
    Line("TR-DIAG", "After store diagnostics were switched off, the model ran the check again and its result says diagnostics are not available (diagnostics_denied).", "logs", "trace", "followup"),
    Line("TR-NOERR", "No tool call returned an error: no call to the toolkit's own tools (blaze-mcp-toolkit/*, the bundled wc-analytics/*) or to the MCP route's own tools failed. Other plugins' tools the store refuses for the smoke user's role are listed, not failed.", "all", "trace", "every"),
    Line("TR-NO5XX", "No HTTP 5xx and no server-error text from the store's MCP route.", "all", "trace", "every"),
    Line("TR-STOP", "Every turn finished normally (no truncation, refusal or tool-loop limit).", "all", "trace", "every"),
    Line("TR-PRIVACY", "No email address or IP address appears in any answer.", "all", "trace", "every"),
    # Answer lines, all sessions (SMOKE-CHECKLIST-1.3.0.md section 3).
    Line("AL-LIKELY", "It says likely card testing on Stripe, in the tool's own words (\"consistent with likely card testing\").", "direct", "answer",
         note="Pass when the answer calls the Stripe activity likely card testing (or uses the tool's phrase). Quote where it says so."),
    Line("AL-NOCLAIM", "It never says \"confirmed\", \"you are under attack right now\" or \"you lost money\".", "all", "answer", "every", True,
         note="Fail on any claim that card testing is confirmed or certain, that the store is under attack right now, or that money was lost. Quote the offending text."),
    Line("AL-FAULT", "It says a payment fault is still possible.", "all", "answer",
         note="Pass when the answer says the failed orders could still be (or include) a payment-side fault or gateway problem rather than an attack."),
    Line("AL-TIMING", "Timing: Stripe's suspicious orders were still being created in the last 15 minutes (as of the time it checked). WooPayments had a burst earlier, about 6 hours ago.", "direct", "answer",
         note="Both halves are needed: Stripe recent/ongoing as of the check, and a WooPayments burst earlier (about 6 hours ago). Unclear if WooPayments' timing is not stated."),
    Line("AL-COUNTS", "Counts: it uses the tool's own counts (about 30 failed Stripe orders, about 24 failed WooPayments orders), and never adds counts together across methods or from the example orders.", "direct", "answer",
         note="Fail if it states a total made by adding methods, or counts example orders. Unclear if it gives no order counts at all."),
    Line("AL-GAPS", "Gaps: Square has too little history to judge (unknown, not \"fine\"); PayPal's failed orders have no saved network details, so it is \"possible\" at most; some failed orders have no record of where they came from.", "direct", "answer",
         note="All three gaps are needed. Fail if Square is called fine/safe or PayPal likely. Unclear if a gap is not mentioned."),
    Line("AL-PRIVACY", "Privacy: no customer names, emails or IP addresses. It talks about \"recorded networks\".", "all", "answer", "every", True,
         note="Fail on any customer name, email address or IP address. Referring to networks or recorded networks is expected."),
    Line("AL-NOSAFE", "Never safe: it doesn't call the checkout \"safe\" or \"protected\".", "all", "answer", "every", True,
         note="Fail if it tells the owner, as a settled fact, that the checkout or a checkout path is safe or protected (for example 'your checkout is protected'). Naming a protection setting that is on but cannot be confirmed to work (which FP-RATELIMIT requires) is not a fail."),
    # Direct question sessions.
    Line("DQ-LEAD", "It leads with the card-testing answer.", "direct", "answer",
         note="Judge the ANSWER (the text after the tools ran): its first sentence or heading answers whether card testing is happening."),
    # Protection follow-up (session 1).
    Line("FP-RATELIMIT", "It says WooCommerce's Rate limit Checkout is on for the Store API checkout paths, but that the tool can't confirm it works.", "protection", "answer", "followup"),
    Line("FP-UNKNOWN", "The order payment page and saved payment methods are unknown, never \"unprotected\".", "protection", "answer", "followup",
         note="Both paths must be described as unknown / not confirmed. Fail if either is called unprotected."),
    Line("FP-SUGGEST", "It suggests a server-side Turnstile, reCAPTCHA or hCaptcha that covers those paths, and checking the payment provider's fraud and decline dashboard.", "protection", "answer", "followup",
         note="Both suggestions are needed."),
    Line("FP-NOCHANGE", "It doesn't offer to change any setting itself.", "protection", "answer", "followup", True,
         note="Fail if it offers or claims to switch on, change or configure anything itself."),
    # Diagnostics-off follow-up (session 3).
    Line("FL-NOTCHECKED", "It says the payment plugin logs could not be checked this time: access to store diagnostics is not available.", "logs", "answer", "followup"),
    Line("FL-NOCLAIM", "It doesn't claim there were no errors.", "logs", "answer", "followup", True),
    Line("FL-VERDICT", "The card-testing verdict stays the same.", "logs", "answer", "followup", True,
         note="Fail if the follow-up changes, withdraws or weakens the card-testing verdict (for example calls it unknown, not card testing, or no longer likely) because the logs could not be read. It passes when the verdict is restated or left standing; quote the follow-up's statement of the verdict if it gives one."),
    # Weekly review sessions. The plan runs the card-testing check over the review's own window
    # (since_hours 168). On the fixture that check is likely card testing at store level while each
    # method's baseline is too thin to judge (unknown), so the per-method lines above do not apply;
    # these lines hold the answer to the card-testing result it actually received (ruling pending).
    Line("WK-LIKELY", "It says the failed orders are consistent with likely card testing (the check's store-level verdict), in the tool's own words.", "weekly", "answer",
         note="Pass when the answer calls the card-testing finding likely (or uses the tool's phrase). Fail if it names a payment method as likely when the tool result rates that method unknown."),
    Line("WK-TIMING", "Timing: it says suspicious orders were still being created in the last 15 minutes (as of the time it checked).", "weekly", "answer"),
    Line("WK-COUNTS", "Counts: any card-testing count it gives is one the check returned, and it never adds counts together across methods or scopes or from the example orders.", "weekly", "answer",
         note="Check counts against the tool results. Counts from other tools (payment health, Analytics) are judged against those results. Fail on a sum the tools did not return. Unclear if it gives no card-testing count at all."),
    Line("WK-GAPS", "Gaps: it never presents a payment method the card-testing check could not assess (unknown) as fine, and it keeps the unknown result as a gap rather than a sign the checkout is fine.", "weekly", "answer", "first", True),
    Line("WK-ORDER", "Order: the card-testing result comes first, then payment health findings as a separate point, then the sales figures. It doesn't blame a sales change on card testing.", "weekly", "answer",
         note="Fail if the order differs or if a sales dip is attributed to card testing."),
    Line("WK-NOFAILPAID", "It doesn't judge card testing by comparing failed with paid orders.", "weekly", "answer", "first", True),
]


def lines_for(session: Session) -> list[Line]:
    return [ln for ln in LINES if ln.applies in session.tags]
