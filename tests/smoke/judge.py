"""Grades the answer lines of one session with a judge model, then checks the judge's output.

The judge returns, per line, pass / fail / unclear with verbatim quotes from the answer. `validate`
keeps a verdict only when it is the single verdict for an expected line and its quotes are real text
found in the turns that line covers. It fails closed:
- an incomplete evidence pack, an incomplete or refused judge response, or unparsable output makes
  every line unclear;
- a missing, duplicated or conflicting verdict makes that line unclear;
- a quote with no real text, or one not found in the line's scope, makes that line unclear;
- a must-say pass without a quote, or a never-line fail without the offending quote, is unclear.
Quote presence shows the text is there; the semantic judgement is the judge's, and every line's
reason and quotes stay in the receipt for review.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict

import anthropic

from redact import ex
from scenarios import Line

MIN_QUOTE_ALNUM = 4
MAX_EVIDENCE_CHARS = 1_600_000  # about 400k tokens: above it the pack is incomplete, never cut

SCHEMA = {
    "type": "object",
    "properties": {
        "lines": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "verdict": {"type": "string", "enum": ["pass", "fail", "unclear"]},
                    "quotes": {"type": "array", "items": {"type": "string"}},
                    "reason": {"type": "string"},
                },
                "required": ["id", "verdict", "quotes", "reason"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["lines"],
    "additionalProperties": False,
}

SYSTEM = (
    "You grade an AI assistant's answers to a WooCommerce store owner against fixed pass lines from a release "
    "checklist. Be strict and literal. Return exactly one entry per line id given. For each line return pass, fail "
    "or unclear, the exact verbatim excerpts from the ASSISTANT'S TEXT that support your verdict (copy them "
    "character for character, as complete phrases; never paraphrase, never quote the tool results or the owner), "
    "and a one-sentence reason. A must-say line passes only with a quote showing that exact requirement. A "
    "never-line passes with no quotes when the text does not say the forbidden thing, and fails with a quote of the "
    "offending text when it does. Use unclear when the text does not address what a must-say line needs. The tool "
    "results are ground truth: judge each figure, time and state against the tool, turn, window and scope that "
    "returned it."
)


def _norm(s: str) -> str:
    s = s.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    s = s.replace("–", "-").replace("—", "-").replace("‑", "-").replace(" ", " ")
    s = re.sub(r"[*_`#>|]", "", s)
    return re.sub(r"\s+", " ", s).strip().lower()


def _alnum(s: str) -> int:
    return sum(ch.isalnum() for ch in s)


def scope_text(line: Line, answers: list[str], preambles: list[str]) -> str:
    """The text a line is judged on. Never-lines also cover what was shown while the tools ran."""
    idx = {"first": [0], "followup": list(range(1, len(answers))), "every": list(range(len(answers)))}[line.turn]
    parts = [answers[i] for i in idx if i < len(answers)]
    if line.negative:
        parts += [preambles[i] for i in idx if i < len(preambles)]
    return "\n\n".join(p for p in parts if p)


def _row(ln: Line, verdict: str, quotes: list[str], reason: str) -> dict:
    """A result row (after validation): its quotes and reason are redacted whole before any cut."""
    return {"id": ln.id, "line": ln.text, "kind": "answer", "result": verdict, "quotes": [ex(q, 4000) for q in quotes], "reason": ex(reason, 2000)}


def validate(lines: list[Line], payload, answers: list[str], preambles: list[str], *, complete: bool, problem: str = "") -> list[dict]:
    """Turn the judge's JSON into per-line results, failing closed on anything unverifiable."""
    if not complete or not isinstance(payload, dict) or not isinstance(payload.get("lines"), list):
        why = problem or ("the judge's output was not the expected JSON" if complete else "incomplete evidence or judge response")
        return [_row(ln, "unclear", [], why) for ln in lines]
    by: dict[str, list[dict]] = defaultdict(list)
    for e in payload["lines"]:
        if isinstance(e, dict):
            by[str(e.get("id"))].append(e)
    out = []
    for ln in lines:
        got = by.get(ln.id, [])
        if not got:
            out.append(_row(ln, "unclear", [], "the judge returned no verdict for this line"))
            continue
        if len(got) > 1:
            verdicts = sorted({str(g.get("verdict")) for g in got})
            out.append(_row(ln, "unclear", [], f"the judge returned {len(got)} verdicts for this line ({', '.join(verdicts)}); exactly one is required"))
            continue
        d = got[0]
        verdict = str(d.get("verdict"))
        reason = str(d.get("reason", ""))
        quotes = [str(q) for q in d.get("quotes", []) if isinstance(q, str)]
        if verdict not in ("pass", "fail", "unclear"):
            out.append(_row(ln, "unclear", quotes, f"unknown verdict {verdict!r}"))
            continue
        empty = [q for q in quotes if _alnum(_norm(q)) < MIN_QUOTE_ALNUM]
        scope = _norm(scope_text(ln, answers, preambles))
        missing = [q for q in quotes if q not in empty and _norm(q) not in scope]
        if empty:
            out.append(_row(ln, "unclear", quotes, f"a quote has no real text ({ex(repr(empty[0]), 120)}); judge said {verdict}: {ex(reason, 600)}"))
        elif missing:
            out.append(_row(ln, "unclear", quotes, f"quote not found in the text this line covers: {ex(repr(missing[0]), 120)} (judge said {verdict}: {ex(reason, 600)})"))
        elif verdict == "pass" and not ln.negative and not quotes:
            out.append(_row(ln, "unclear", quotes, f"pass without a supporting quote ({reason})"))
        elif verdict == "fail" and ln.negative and not quotes:
            out.append(_row(ln, "unclear", quotes, f"fail without the offending quote ({reason})"))
        else:
            out.append(_row(ln, verdict, quotes, reason))
    return out


def build_prompt(lines: list[Line], answers: list[str], prompts: list[str], preambles: list[str], evidence: str) -> str:
    convo = []
    for i, p in enumerate(prompts):
        tag = "FIRST ANSWER" if i == 0 else f"FOLLOW-UP ANSWER {i}"
        pre = preambles[i] if i < len(preambles) else ""
        shown = f"TEXT SHOWN WHILE THE TOOLS RAN (only never-lines apply to it):\n{pre}\n" if pre.strip() else ""
        convo.append(f"<turn index=\"{i}\">\nOWNER: {p}\n{shown}{tag}:\n{answers[i] if i < len(answers) else ''}\n</turn>")
    spec = []
    for ln in lines:
        scope = {"first": "the first answer only", "followup": "the follow-up turn(s) only", "every": "every turn"}[ln.turn]
        kind = "never-line (also covers text shown while the tools ran)" if ln.negative else "must-say line (the answer only)"
        spec.append(f"- id {ln.id} ({kind}; {scope}): {ln.text}" + (f" Grading note: {ln.note}" if ln.note else ""))
    return (
        "TOOL RESULTS the assistant received, complete (ground truth):\n" + evidence
        + "\n\nCONVERSATION:\n" + "\n\n".join(convo)
        + "\n\nPASS LINES (grade every one, return each id exactly once):\n" + "\n".join(spec)
    )


def grade(model: str, lines: list[Line], answers: list[str], prompts: list[str], preambles: list[str], evidence: str, evidence_complete: bool) -> tuple[list[dict], dict]:
    """Grade the answer lines. Returns the validated results and a record of the judge call."""
    if not lines:
        return [], {}
    if not evidence_complete or len(evidence) > MAX_EVIDENCE_CHARS:
        return validate(lines, None, answers, preambles, complete=False, problem="the tool evidence is incomplete or too large to judge whole"), {"skipped": "incomplete evidence"}
    user = build_prompt(lines, answers, prompts, preambles, evidence)
    client = anthropic.Anthropic(max_retries=3, timeout=900)
    with client.messages.stream(
        model=model,
        max_tokens=48000,
        system=SYSTEM,
        messages=[{"role": "user", "content": user}],
        output_config={"effort": "high", "format": {"type": "json_schema", "schema": SCHEMA}},
    ) as stream:
        msg = stream.get_final_message()
    record = {"model": msg.model, "stop_reason": msg.stop_reason, "input_tokens": msg.usage.input_tokens,
              "output_tokens": msg.usage.output_tokens, "evidence_chars": len(evidence), "response": msg.model_dump(mode="json")}
    if msg.stop_reason != "end_turn":
        return validate(lines, None, answers, preambles, complete=False, problem=f"judge response incomplete (stop_reason {msg.stop_reason})"), record
    text = next((b.text for b in msg.content if b.type == "text"), "")
    try:
        payload = json.loads(text)
    except ValueError:
        payload = None
    return validate(lines, payload, answers, preambles, complete=True), record
