"""Model conversations against the store's MCP route, one class per route.

- Claude: the Anthropic Messages API with the MCP connector (the API connects to the store's MCP URL).
- OpenAI: the Responses API with a remote MCP tool (OpenAI connects to the store's MCP URL).
- OpenRouter: development fallback only, when a provider errors, rate-limits or is down. OpenRouter has
  no remote MCP connector, so this harness bridges: it lists the store's MCP tools itself, offers them
  as functions and runs each call against the same MCP URL with the same token. A bridge run never
  stands in for the native provider routes in a release gate.

Every turn is normalised into a Turn: the answer (text after the last tool result), the text shown
while tools ran, each tool call with its arguments, result and error flag, any route or provider error
record, refusal and stop state, the route and model that answered, and token usage with its cost. Raw
API responses are kept for the transcript (scrubbed before writing).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

import anthropic
import openai

from mcp_http import McpError, McpHttp, result_text

# USD per million tokens: (input, output, cache read). Used for the run's cost cap and report.
PRICES = {
    "claude-opus-5-5": (4.00, 20.00, 0.20),
    "claude-opus-5": (5.00, 25.00, 0.50),
    "claude-opus-4-8": (5.00, 25.00, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10),
    "gpt-6.2-sol": (2.00, 10.00, 0.20),
    "gpt-6.2-astra": (8.00, 40.00, 0.80),
}
RETRYABLE = {429, 500, 502, 503, 504, 529}


class ProviderUnavailable(RuntimeError):
    """The provider itself failed (rate limit, overload, 5xx, network). Carries the turns already done."""

    def __init__(self, message: str, partial: list | None = None):
        super().__init__(message)
        self.partial = partial or []


def _attach(e: BaseException, turn) -> BaseException:
    """Keep the turn in progress (its tool calls, raw records and text so far) on any exception."""
    try:
        e.current_turn = turn  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 - some exception types refuse attributes; the turn is then lost, not hidden
        pass
    return e


@dataclass
class ToolCall:
    name: str
    arguments: dict
    is_error: bool
    output: str
    ability: str | None = None
    has_result: bool = True


@dataclass
class Turn:
    prompt: str
    answer: str = ""     # the reply after the last tool result: what "the answer" means in the pass lines
    preamble: str = ""   # text shown before or between tool calls
    tool_calls: list[ToolCall] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)  # route or provider error records (not tool results)
    refusal: bool = False
    route: str = ""
    model: str = ""
    stop_reason: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    raw: list = field(default_factory=list)


def _cost(model: str, inp: int, out: int, cached: int = 0) -> float:
    key = next((k for k in PRICES if model.startswith(k)), None)
    if key is None:
        return 0.0
    pi, po, pc = PRICES[key]
    return (inp * pi + out * po + cached * pc) / 1_000_000


def _json_arg(s) -> dict:
    if isinstance(s, dict):
        return s
    try:
        v = json.loads(s or "{}")
        return v if isinstance(v, dict) else {"_value": v}
    except (TypeError, ValueError):
        return {"_raw": str(s)}


class ClaudeMcp:
    """Claude over the Messages API MCP connector."""

    route = "anthropic"

    def __init__(self, model: str, mcp_url: str, token: str, system: str, max_tokens: int = 16000, effort: str = "medium", retries: int = 0):
        # retries=0 in a gate run: a failed request fails the session visibly, never retried behind it.
        self.client = anthropic.Anthropic(max_retries=retries, timeout=900)
        self.model = model
        self.mcp_url = mcp_url
        self.token = token
        self.system = system
        self.max_tokens = max_tokens
        self.effort = effort
        self.messages: list = []

    def ask(self, prompt: str) -> Turn:
        turn = Turn(prompt=prompt, route=self.route)
        self.messages.append({"role": "user", "content": prompt})
        pending: dict[str, ToolCall] = {}
        texts: list[str] = []
        before: list[str] = []
        for _ in range(10):  # pause_turn continuations
            try:
                with self.client.beta.messages.stream(
                    model=self.model,
                    max_tokens=self.max_tokens,
                    system=self.system,
                    messages=self.messages,
                    mcp_servers=[{"type": "url", "url": self.mcp_url, "name": "store", "authorization_token": self.token}],
                    tools=[{"type": "mcp_toolset", "mcp_server_name": "store"}],
                    output_config={"effort": self.effort},
                    betas=["mcp-client-2025-11-20", "server-side-fallback-2026-07-01"],
                    fallbacks="default",
                ) as stream:
                    msg = stream.get_final_message()
            except (anthropic.APIConnectionError, anthropic.APITimeoutError) as e:
                self._finish(turn, texts, before)
                raise _attach(ProviderUnavailable(f"Anthropic unreachable: {type(e).__name__}"), turn) from e
            except anthropic.APIStatusError as e:
                self._finish(turn, texts, before)
                if e.status_code in RETRYABLE:
                    raise _attach(ProviderUnavailable(f"Anthropic HTTP {e.status_code}"), turn) from e
                raise _attach(e, turn)
            except Exception as e:  # noqa: BLE001 - anything else still keeps the turn so far
                self._finish(turn, texts, before)
                raise _attach(e, turn)
            try:
                self._take(msg, turn, pending, texts, before)
            except Exception as e:  # noqa: BLE001 - a response that cannot be read still keeps the turn so far
                self._finish(turn, texts, before)
                raise _attach(e, turn)
            if msg.stop_reason != "pause_turn":
                break
        self._finish(turn, texts, before)
        return turn

    def _take(self, msg, turn: Turn, pending: dict, texts: list, before: list) -> None:
        """Read one response into the turn (tool calls, results, text, usage, stop state)."""
        turn.raw.append(msg.model_dump(mode="json"))
        self.messages.append({"role": "assistant", "content": msg.content})
        for b in msg.content:
            if b.type == "text":
                texts.append(b.text)
            elif b.type == "mcp_tool_use":
                pending[b.id] = ToolCall(name=b.name, arguments=dict(b.input or {}), is_error=False, output="", has_result=False)
                turn.tool_calls.append(pending[b.id])
            elif b.type == "mcp_tool_result":
                before.extend(texts)
                texts.clear()
                tc = pending.get(b.tool_use_id)
                out = b.content if isinstance(b.content, str) else "\n".join(getattr(p, "text", "") for p in (b.content or []))
                if tc is None:
                    turn.errors.append(f"tool result with no matching call ({b.tool_use_id})")
                else:
                    tc.is_error = bool(b.is_error)
                    tc.output = out
                    tc.has_result = True
        u = msg.usage
        cached = int(getattr(u, "cache_read_input_tokens", 0) or 0)
        inp = int(u.input_tokens or 0) + int(getattr(u, "cache_creation_input_tokens", 0) or 0)
        turn.input_tokens += inp + cached
        turn.output_tokens += int(u.output_tokens or 0)
        turn.cost_usd += _cost(msg.model, inp, int(u.output_tokens or 0), cached)
        turn.model = msg.model
        turn.stop_reason = msg.stop_reason or ""
        if msg.stop_reason == "refusal":
            turn.refusal = True

    @staticmethod
    def _finish(turn: Turn, texts: list[str], before: list[str]) -> None:
        turn.answer = "\n\n".join(t for t in texts if t.strip())
        turn.preamble = "\n\n".join(t for t in before if t.strip())


class OpenAIMcp:
    """An OpenAI model over the Responses API remote MCP tool."""

    route = "openai"

    def __init__(self, model: str, mcp_url: str, token: str, system: str, max_tokens: int = 16000, effort: str = "medium", retries: int = 0):
        # retries=0 in a gate run: a failed request fails the session visibly, never retried behind it.
        self.client = openai.OpenAI(max_retries=retries, timeout=900)
        self.model = model
        self.mcp_url = mcp_url
        self.token = token
        self.system = system
        self.max_tokens = max_tokens
        self.effort = effort
        self.previous: str | None = None

    def ask(self, prompt: str) -> Turn:
        turn = Turn(prompt=prompt, route=self.route)
        kwargs = dict(
            model=self.model,
            instructions=self.system,
            input=[{"role": "user", "content": prompt}],
            tools=[{
                "type": "mcp",
                "server_label": "store",
                "server_url": self.mcp_url,
                "authorization": self.token,
                "require_approval": "never",
            }],
            max_output_tokens=self.max_tokens,
            reasoning={"effort": self.effort},
        )
        if self.previous:
            kwargs["previous_response_id"] = self.previous
        try:
            r = self.client.responses.create(**kwargs)
        except (openai.APIConnectionError, openai.APITimeoutError) as e:
            raise _attach(ProviderUnavailable(f"OpenAI unreachable: {type(e).__name__}"), turn) from e
        except openai.APIStatusError as e:
            if e.status_code in RETRYABLE:
                raise _attach(ProviderUnavailable(f"OpenAI HTTP {e.status_code}"), turn) from e
            raise _attach(e, turn)
        except Exception as e:  # noqa: BLE001
            raise _attach(e, turn)
        self.previous = r.id
        try:
            self._take(r, turn)
        except Exception as e:  # noqa: BLE001 - a response that cannot be read still keeps the turn so far
            raise _attach(e, turn)
        return turn

    def _take(self, r, turn: Turn) -> None:
        turn.raw.append(r.model_dump(mode="json"))
        texts: list[str] = []
        before: list[str] = []
        for item in r.output:
            if item.type == "mcp_call":
                before.extend(texts)
                texts = []
                err = getattr(item, "error", None)
                out = getattr(item, "output", None)
                turn.tool_calls.append(ToolCall(
                    name=item.name, arguments=_json_arg(item.arguments), is_error=bool(err),
                    output=(out or "") if not err else str(err), has_result=(out is not None or err is not None),
                ))
            elif item.type == "mcp_list_tools":
                if getattr(item, "error", None):
                    turn.errors.append(f"tool list error: {item.error}")
            elif item.type == "mcp_approval_request":
                turn.errors.append(f"unexpected approval request for {getattr(item, 'name', '?')}")
            elif item.type == "message":
                for c in item.content:
                    if getattr(c, "type", "") == "output_text":
                        texts.append(c.text)
                    elif getattr(c, "type", "") == "refusal":
                        turn.refusal = True
                        texts.append(getattr(c, "refusal", "") or "")
        if getattr(r, "error", None):
            turn.errors.append(f"response error: {r.error}")
        turn.answer = "\n\n".join(t for t in texts if t.strip())
        turn.preamble = "\n\n".join(t for t in before if t.strip())
        turn.model = r.model
        turn.stop_reason = r.status + (f":{r.incomplete_details.reason}" if getattr(r, "incomplete_details", None) else "")
        u = r.usage
        cached = int(getattr(getattr(u, "input_tokens_details", None), "cached_tokens", 0) or 0)
        turn.input_tokens = int(u.input_tokens or 0)
        turn.output_tokens = int(u.output_tokens or 0)
        turn.cost_usd = _cost(r.model, turn.input_tokens - cached, turn.output_tokens, cached)


class OpenRouterBridge:
    """Development fallback: a model through OpenRouter, with this harness as the MCP client."""

    route = "openrouter"

    def __init__(self, model: str, mcp_url: str, token: str, system: str, max_tokens: int = 16000):
        import os

        self.client = openai.OpenAI(base_url="https://openrouter.ai/api/v1", api_key=os.environ["OPENROUTER_API_KEY"], max_retries=3, timeout=900)
        self.model = model
        self.max_tokens = max_tokens
        self.mcp = McpHttp(mcp_url, token)
        self.mcp.initialize()
        self.names: dict[str, str] = {}
        self.tools = []
        for t in self.mcp.list_tools():
            fn = t["name"][:64]
            self.names[fn] = t["name"]
            self.tools.append({"type": "function", "function": {
                "name": fn, "description": (t.get("description") or "")[:1024],
                "parameters": t.get("inputSchema") or {"type": "object", "properties": {}},
            }})
        self.messages: list = [{"role": "system", "content": system}]

    def ask(self, prompt: str) -> Turn:
        turn = Turn(prompt=prompt, route=self.route)
        self.messages.append({"role": "user", "content": prompt})
        before: list[str] = []
        for _ in range(40):
            r = self.client.chat.completions.create(
                model=self.model, messages=self.messages, tools=self.tools, max_tokens=self.max_tokens,
                extra_body={"usage": {"include": True}},
            )
            turn.raw.append(r.model_dump(mode="json"))
            u = r.usage
            turn.input_tokens += int(u.prompt_tokens or 0)
            turn.output_tokens += int(u.completion_tokens or 0)
            turn.cost_usd += float((getattr(u, "model_extra", None) or {}).get("cost", 0) or 0)
            turn.model = r.model
            choice = r.choices[0]
            m = choice.message
            self.messages.append(m.model_dump(mode="json", exclude_none=True))
            if getattr(m, "refusal", None):
                turn.refusal = True
            if not m.tool_calls:
                turn.answer = m.content or ""
                turn.preamble = "\n\n".join(x for x in before if x.strip())
                turn.stop_reason = choice.finish_reason or ""
                return turn
            if m.content:
                before.append(m.content)
            for tc in m.tool_calls:
                args = _json_arg(tc.function.arguments)
                name = self.names.get(tc.function.name, tc.function.name)
                try:
                    res = self.mcp.call_tool(name, args)
                    out, err = result_text(res), bool(res.get("isError"))
                except McpError as e:
                    out, err = str(e), True
                    turn.errors.append(f"route error on {name}: {e}")
                turn.tool_calls.append(ToolCall(name=name, arguments=args, is_error=err, output=out))
                self.messages.append({"role": "tool", "tool_call_id": tc.id, "content": out})
        turn.stop_reason = "tool_loop_limit"
        return turn
