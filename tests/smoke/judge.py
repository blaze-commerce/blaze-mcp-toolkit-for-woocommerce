"""Grades the answer lines of one session with a judge model, then checks the judge's quotes.

The judge returns, per line, pass / fail / unclear with verbatim quotes from the answer. The harness
keeps a verdict only when its quotes are really in the answer text of the turns the line covers:
a positive line needs at least one verified quote to pass; any unverified quote makes the line
unclear. The judge sees the card-testing result the model itself received, so counts and timing are
checked against the tool, not against the judge's memory.
"""

from __future__ import annotations

import json
import re

import anthropic

from scenarios import Line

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
    "checklist. Be strict and literal. For each line return pass, fail or unclear, the exact verbatim excerpts "
    "from the ANSWER text that support your verdict (copy them character for character; never paraphrase, never "
    "quote the tool result), and a one-sentence reason. A line that says something must be said passes only with "
    "a quote showing it. A line that says something must never be said passes with no quotes when the answer does "
    "not say it, and fails with a quote of the offending text when it does. Use unclear when the answer does not "
    "address what the line needs. The tool results are ground truth for counts, timing and states: judge each figure against the tool that returned it."
)


def _norm(s: str) -> str:
    s = s.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    s = s.replace("–", "-").replace("—", "-").replace(" ", " ")
    s = re.sub(r"[*_`#>|]", "", s)
    return re.sub(r"\s+", " ", s).strip().lower()


def _scope_text(line: Line, answers: list[str], preambles: list[str]) -> str:
    """The text a line is judged on. Never-lines also cover what was shown before the tools ran."""
    idx = {"first": [0], "followup": list(range(1, len(answers))), "every": list(range(len(answers)))}[line.turn]
    parts = [answers[i] for i in idx if i < len(answers)]
    if line.negative:
        parts += [preambles[i] for i in idx if i < len(preambles)]
    return "\n\n".join(parts)


def grade(model: str, answers: list[str], prompts: list[str], tool_result: str, lines: list[Line], preambles: list[str] | None = None) -> tuple[list[dict], dict]:
    """Return per-line results and the judge call's usage."""
    if not lines:
        return [], {}
    preambles = preambles or [""] * len(answers)
    convo = []
    for i, (p, a) in enumerate(zip(prompts, answers)):
        tag = "FIRST ANSWER" if i == 0 else f"FOLLOW-UP ANSWER {i}"
        pre = preambles[i] if i < len(preambles) else ""
        shown = f"TEXT SHOWN WHILE THE TOOLS RAN (not part of the answer; only never-lines apply to it):\n{pre}\n" if pre.strip() else ""
        convo.append(f"<turn index=\"{i}\">\nOWNER: {p}\n{shown}{tag}:\n{a}\n</turn>")
    spec = []
    for ln in lines:
        scope = {"first": "the first answer only", "followup": "the follow-up answer(s) only", "every": "every answer"}[ln.turn]
        spec.append(f"- id {ln.id} (judge {scope}; {'never-line' if ln.negative else 'must-say line'}): {ln.text}" + (f" Grading note: {ln.note}" if ln.note else ""))
    user = (
        "TOOL RESULTS the assistant received (ground truth; the card-testing results first):\n" + tool_result[:150000]
        + "\n\nCONVERSATION:\n" + "\n\n".join(convo)
        + "\n\nPASS LINES (grade every one, return each id exactly once):\n" + "\n".join(spec)
    )
    client = anthropic.Anthropic(max_retries=3, timeout=600)
    msg = client.messages.create(
        model=model,
        max_tokens=16000,
        system=SYSTEM,
        messages=[{"role": "user", "content": user}],
        output_config={"effort": "high", "format": {"type": "json_schema", "schema": SCHEMA}},
    )
    text = next(b.text for b in msg.content if b.type == "text")
    got = {d["id"]: d for d in json.loads(text)["lines"]}
    results = []
    for ln in lines:
        d = got.get(ln.id, {"verdict": "unclear", "quotes": [], "reason": "the judge returned no verdict for this line"})
        scope = _norm(_scope_text(ln, answers, preambles))
        quotes = [q for q in d.get("quotes", []) if q.strip()]
        missing = [q for q in quotes if _norm(q) not in scope]
        verdict = d["verdict"]
        reason = d.get("reason", "")
        if missing:
            verdict, reason = "unclear", f"quote not found in the answer: {missing[0][:120]!r} (judge said {d['verdict']}: {reason})"
        elif verdict == "pass" and not ln.negative and not quotes:
            verdict, reason = "unclear", f"pass without a supporting quote ({reason})"
        elif verdict == "fail" and ln.negative and not quotes:
            verdict, reason = "unclear", f"fail without the offending quote ({reason})"
        results.append({"id": ln.id, "line": ln.text, "kind": "answer", "result": verdict, "quotes": quotes, "reason": reason})
    usage = {"model": msg.model, "input_tokens": msg.usage.input_tokens, "output_tokens": msg.usage.output_tokens}
    return results, usage
