"""hero's only LLM client: router0, our OpenAI-compatible gateway (``POST {HERO_LLM_BASE_URL}/chat/completions``).

Around every call: three structured-output modes, one schema re-ask, the budget check BEFORE every request, and a priced
``llm_calls`` row + ``llm.call`` log AFTER it.

Structured modes (spec/architecture.md -> Stack -> LLM): ``forced_tool`` (``tool_choice`` names the function),
``auto_tool`` (``tool_choice: "auto"`` + a system instruction), ``json_text`` (no tools; one JSON object in the reply,
fenced blocks tolerated). ``auto`` starts in ``auto_tool`` (hero's default model rejects a forced tool choice) and
falls to ``json_text`` once if the reply carries no tool call. Schema failure handling (spec/agent.md #18): one re-ask
quoting the validation error; a second failure raises ``SchemaValidationError``. Auth / model errors are never retried
and surface as ``UpstreamError`` with an actionable message.

Wire format:

* images go as OpenAI content parts ``{"type": "image_url", "image_url": {"url": "data:<mime>;base64,..."}}``, each
  preceded by its ``Image N: caption`` text part, the prompt last;
* tools are ``[{"type": "function", ...}]``; the system prompt is the first message;
* ``usage.prompt_tokens`` / ``usage.completion_tokens`` are priced from ``prices.json``.

``HERO_LLM_MODEL`` replaces hero's configured default model (``HERO_VISION_MODEL`` / ``HERO_REVIEW_MODEL``); a model
picked per run in the admin dropdown is sent as is. Either way the model sent must have a ``prices.json`` row.
Retries: 3, exponential backoff, on 408/409/429/5xx and network errors; 120 s timeout. The key is sent only in the
``Authorization`` header and never logged.
"""

from __future__ import annotations

import base64
import json
import random
import re
import time
from typing import Any, Callable, Sequence, TypeVar

import httpx
from pydantic import BaseModel

from hero.config import STRUCTURED_MODES, Settings
from hero.db.repo import LlmCallCreate
from hero.llm.budget import BudgetGuard
from hero.llm.client import LLMImage, LLMUsage
from hero.llm.errors import SchemaValidationError, UpstreamError
from hero.llm.pricing import PriceTable, estimate_image_tokens, estimate_text_tokens

GATEWAY_TIMEOUT_S = 120.0
GATEWAY_MAX_RETRIES = 3
RETRY_STATUSES = frozenset({408, 409, 429, 500, 502, 503, 504, 529})
MAX_RETRY_AFTER_S = 30.0
IMAGE_TOKENS_WHEN_USAGE_MISSING = 1600  # about one 1.2 MP image; only used if the gateway omits ``usage``

T = TypeVar("T", bound=BaseModel)

TOOL_NAME = "emit_result"
CONCRETE_MODES = ("forced_tool", "auto_tool", "json_text")
REASK_TEMPLATE = (
    "Your previous answer did not validate against the required schema. Validation errors:\n{errors}\n"
    "Answer again with a corrected, complete answer that satisfies the schema exactly."
)
AUTO_TOOL_INSTRUCTION = f"Answer by calling the `{TOOL_NAME}` tool exactly once. Do not reply with prose."
JSON_TEXT_INSTRUCTION = (
    "Reply with exactly one JSON object matching this JSON schema and nothing else (no prose; a single "
    "```json fenced block is tolerated):\n{schema}"
)

# Slugs that answered HTTP 400 about ``tool_choice`` in this process (filled at runtime and seeded by
# ``hero.tools.check_structured``). ``auto`` skips ``forced_tool`` for these.
_FORCED_TOOL_REJECTED: set[str] = set()


def mark_forced_tool_rejected(model: str) -> None:
    _FORCED_TOOL_REJECTED.add(model)


def forced_tool_rejected(model: str) -> bool:
    return model in _FORCED_TOOL_REJECTED


def reset_forced_tool_rejections() -> None:
    _FORCED_TOOL_REJECTED.clear()


_FENCE = re.compile(r"```(?:json|JSON)?\s*(.*?)```", re.DOTALL)


def parse_json_text(text: str) -> Any:
    """Parse the first JSON object in ``text`` (fenced blocks tolerated). Raises ValueError."""
    candidates = [m.group(1) for m in _FENCE.finditer(text)] + [text]
    last = "no JSON object found in the reply"
    for candidate in candidates:
        start = candidate.find("{")
        if start < 0:
            continue
        try:
            obj, _ = json.JSONDecoder().raw_decode(candidate[start:])
        except ValueError as exc:
            last = f"invalid JSON: {exc}"
            continue
        return obj
    raise ValueError(last)


def _summarise_response(obj: Any) -> str:
    if isinstance(obj, dict):
        parts = []
        for key, value in obj.items():
            if isinstance(value, list):
                parts.append(f"{key}={len(value)}")
            elif isinstance(value, (bool, int, float)):
                parts.append(f"{key}={value}")
        return ", ".join(parts) or "object"
    return type(obj).__name__


def _tool_schema(schema: type[BaseModel]) -> dict[str, Any]:
    json_schema = schema.model_json_schema()
    json_schema.pop("title", None)
    return json_schema


class _Reply:
    __slots__ = ("raw", "text", "tool_use_id", "has_tool_use", "tokens_in", "tokens_out", "latency_ms")

    def __init__(self, raw, text, tool_use_id, has_tool_use, tokens_in, tokens_out, latency_ms):
        self.raw, self.text, self.tool_use_id, self.has_tool_use = raw, text, tool_use_id, has_tool_use
        self.tokens_in, self.tokens_out, self.latency_ms = tokens_in, tokens_out, latency_ms


class OpenAICompatClient:
    def __init__(self, settings: Settings, guard: BudgetGuard, prices: PriceTable, *,
                 http_client: httpx.Client | None = None, sleep: Callable[[float], None] = time.sleep):
        self._guard = guard
        self._prices = prices
        self._default_mode = settings.structured_mode
        self._url = settings.llm_base_url.strip().rstrip("/") + "/chat/completions"
        self._gateway_model = settings.llm_model.strip()
        self._default_models = {settings.vision_model, settings.review_model}
        self._headers = {"Authorization": f"Bearer {settings.llm_api_key.get_secret_value().strip()}",
                         "Content-Type": "application/json"}
        self._http = http_client or httpx.Client(timeout=GATEWAY_TIMEOUT_S)
        self._sleep = sleep

    # ------------------------------------------------------------ public

    def gateway_model(self, model: str) -> str:
        """The model sent to the gateway for hero's ``model``."""
        return self._gateway_model if model in self._default_models else model

    def supported_modes(self, model: str) -> list[str]:
        """Concrete modes worth trying for ``model`` (``forced_tool`` dropped once the slug rejected it)."""
        return [m for m in CONCRETE_MODES if not (m == "forced_tool" and forced_tool_rejected(model))]

    def vision_json(self, *, run_id: str, step: str, images: Sequence[LLMImage], prompt: str,
                    schema: type[T], model: str, prompt_name: str, system: str | None = None,
                    max_tokens: int = 4096, structured_mode: str | None = None) -> tuple[T, LLMUsage]:
        model = self.gateway_model(model)
        self._prices.require(model)
        requested = (structured_mode or self._default_mode or "auto").strip().lower()
        if requested not in STRUCTURED_MODES:
            raise ValueError(f"structured_mode must be one of {', '.join(STRUCTURED_MODES)} (got {requested!r})")
        auto = requested == "auto"
        mode = self._auto_start_mode(model) if auto else requested

        json_schema = _tool_schema(schema)
        tool = {"name": TOOL_NAME, "description": f"Return the {schema.__name__} for this task.",
                "input_schema": json_schema}
        schema_text = json.dumps(json_schema, separators=(",", ":"))
        base_messages: list[dict[str, Any]] = [{"role": "user", "content": self._content(images, prompt)}]
        messages = base_messages
        image_bytes = sum(len(i.data) for i in images)
        request_summary = f"{prompt_name}: images={len(images)} image_bytes={image_bytes} prompt_chars={len(prompt)}"
        estimate = self._estimate_usd(model, images, prompt + (system or "") + schema_text, max_tokens)

        totals = {"input": 0, "output": 0, "cost": 0.0, "latency": 0, "calls": 0}
        last_error: str | None = None
        attempt = 1
        fallbacks = 0
        while attempt <= 2:
            summary = f"{request_summary} mode={mode}" + (" (re-ask)" if attempt == 2 else "")
            self._guard.check_before_call(run_id, estimate)
            try:
                reply = self._request(model=model, system=self._system_for(mode, system, schema_text),
                                      messages=messages, tool=tool, mode=mode, max_tokens=max_tokens,
                                      run_id=run_id, step=step, request_summary=summary)
            except UpstreamError as exc:
                if auto and mode == "forced_tool" and exc.detail.get("tool_choice_rejected") and fallbacks < 2:
                    mark_forced_tool_rejected(model)
                    mode, fallbacks = "auto_tool", fallbacks + 1
                    continue
                raise
            cost = self._prices.cost_usd(model, reply.tokens_in, reply.tokens_out)
            totals["input"] += reply.tokens_in
            totals["output"] += reply.tokens_out
            totals["cost"] += cost
            totals["latency"] += reply.latency_ms
            totals["calls"] += 1

            def _record(ok: bool, error: str | None, raw: Any) -> None:
                self._guard.record(LlmCallCreate(
                    run_id=run_id, step=step, model=model, input_tokens=reply.tokens_in,
                    output_tokens=reply.tokens_out, cost_usd=cost, latency_ms=reply.latency_ms, ok=ok,
                    error=error, request_summary=summary, response_summary=_summarise_response(raw),
                    structured_mode=mode,
                ))

            if mode == "auto_tool" and auto and not reply.has_tool_use and fallbacks < 2:
                _record(False, "no tool_use block in auto_tool reply; repairing in json_text", None)
                mode, messages, fallbacks = "json_text", base_messages, fallbacks + 1
                continue

            try:
                raw = parse_json_text(reply.text) if mode == "json_text" else reply.raw
                parsed = schema.model_validate(raw)
            except ValueError as exc:  # pydantic ValidationError is a ValueError
                last_error = str(exc)[:1500]
                _record(False, f"schema: {last_error[:400]}", reply.raw)
                messages = base_messages + self._reask_turns(mode, reply, last_error)
                attempt += 1
                continue
            _record(True, None, raw)
            return parsed, LLMUsage(model=model, input_tokens=totals["input"], output_tokens=totals["output"],
                                    cost_usd=round(totals["cost"], 6), latency_ms=totals["latency"],
                                    calls=totals["calls"])
        raise SchemaValidationError(
            f"{step}: the model's output did not match {schema.__name__} after one re-ask: {last_error}",
            raw=None,
        )

    # ------------------------------------------------------------ internals

    @staticmethod
    def _auto_start_mode(model: str) -> str:
        """First concrete mode tried in ``auto``."""
        return "auto_tool"

    @staticmethod
    def _system_for(mode: str, system: str | None, schema_text: str) -> str | None:
        if mode == "auto_tool":
            extra = AUTO_TOOL_INSTRUCTION
        elif mode == "json_text":
            extra = JSON_TEXT_INSTRUCTION.format(schema=schema_text)
        else:
            return system
        return f"{system}\n\n{extra}" if system else extra

    def _estimate_usd(self, model: str, images: Sequence[LLMImage], text: str, max_tokens: int) -> float:
        tokens_in = sum(estimate_image_tokens(i.width_px, i.height_px) for i in images) + estimate_text_tokens(text)
        return self._prices.cost_usd(model, tokens_in + 200, max_tokens)

    def _fail(self, *, run_id: str, step: str, model: str, started: float, message: str,
              request_summary: str, mode: str) -> None:
        self._guard.record(LlmCallCreate(
            run_id=run_id, step=step, model=model, input_tokens=0, output_tokens=0, cost_usd=0.0,
            latency_ms=int((time.perf_counter() - started) * 1000), ok=False, error=message[:400],
            request_summary=request_summary, response_summary="", structured_mode=mode,
        ))

    # ------------------------------------------------------------ wire format

    @staticmethod
    def _content(images: Sequence[LLMImage], prompt: str) -> list[dict[str, Any]]:
        content: list[dict[str, Any]] = []
        for index, image in enumerate(images, start=1):
            content.append({"type": "text", "text": f"Image {index}: {image.caption}"})
            data = base64.b64encode(image.data).decode("ascii")
            content.append({"type": "image_url", "image_url": {"url": f"data:{image.media_type};base64,{data}"}})
        content.append({"type": "text", "text": prompt})
        return content

    @staticmethod
    def _reask_turns(mode: str, reply: _Reply, errors: str) -> list[dict[str, Any]]:
        reask = {"role": "user", "content": REASK_TEMPLATE.format(errors=errors)}
        if mode == "json_text":
            return [{"role": "assistant", "content": reply.text.strip() or "{}"}, reask]
        if not reply.has_tool_use:
            return [{"role": "assistant", "content": reply.text.strip() or "(no answer)"}, reask]
        tool_id = reply.tool_use_id or "call_prev"
        arguments = reply.raw if isinstance(reply.raw, str) else json.dumps(reply.raw)
        return [
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": tool_id, "type": "function", "function": {"name": TOOL_NAME, "arguments": arguments}}]},
            {"role": "tool", "tool_call_id": tool_id, "content": "rejected: schema invalid"},
            reask,
        ]

    def _request(self, *, model: str, system: str | None, messages: list[dict[str, Any]], tool: dict[str, Any],
                 mode: str, max_tokens: int, run_id: str, step: str, request_summary: str) -> _Reply:
        started = time.perf_counter()
        body: dict[str, Any] = {"model": model, "max_tokens": max_tokens,
                                "messages": ([{"role": "system", "content": system}] if system else []) + messages}
        function = {"type": "function", "function": {"name": tool["name"], "description": tool["description"],
                                                     "parameters": tool["input_schema"]}}
        if mode == "forced_tool":
            body.update(tools=[function], tool_choice={"type": "function", "function": {"name": TOOL_NAME}})
        elif mode == "auto_tool":
            body.update(tools=[function], tool_choice="auto")

        def fail(message: str, status: int | None = None, rejected_tool_choice: bool = False) -> UpstreamError:
            self._fail(run_id=run_id, step=step, model=model, started=started, message=message,
                       request_summary=request_summary, mode=mode)
            err = UpstreamError(message, kind="llm_gateway", status=status)
            if rejected_tool_choice:
                err.detail["tool_choice_rejected"] = True
            return err

        response: httpx.Response | None = None
        for attempt in range(GATEWAY_MAX_RETRIES + 1):
            try:
                response = self._http.post(self._url, json=body, headers=self._headers, timeout=GATEWAY_TIMEOUT_S)
            except httpx.TransportError as exc:
                if attempt < GATEWAY_MAX_RETRIES:
                    self._sleep(self._backoff(attempt, None))
                    continue
                raise fail(f"LLM gateway request failed after retries ({type(exc).__name__}): check network / "
                           "HERO_LLM_BASE_URL.") from exc
            if response.status_code in RETRY_STATUSES and attempt < GATEWAY_MAX_RETRIES:
                self._sleep(self._backoff(attempt, response.headers.get("retry-after")))
                continue
            break
        assert response is not None
        if response.status_code >= 400:
            detail = self._error_text(response)
            raise fail(self._describe_gateway_error(response.status_code, detail, model), response.status_code,
                       response.status_code == 400 and "tool_choice" in detail.lower())
        try:
            data = response.json()
            message = data["choices"][0]["message"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise fail(f"LLM gateway returned an unreadable reply (HTTP {response.status_code}).") from exc

        latency_ms = int((time.perf_counter() - started) * 1000)
        raw: Any = None
        tool_id: str | None = None
        has_tool = False
        for call in message.get("tool_calls") or []:
            function_call = call.get("function") or {}
            if function_call.get("name") not in (TOOL_NAME, None):
                continue
            arguments = function_call.get("arguments")
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments) if arguments.strip() else {}
                except ValueError:
                    pass  # left as the string: schema validation fails and the re-ask quotes the error
            raw, tool_id, has_tool = arguments, call.get("id"), True
            break
        text = self._message_text(message.get("content"))
        if not has_tool:
            raw = {"_error": f"no tool call (finish_reason={data['choices'][0].get('finish_reason')})"}
        tokens_in, tokens_out = self._usage(data.get("usage"), body, max_tokens)
        return _Reply(raw, text, tool_id, has_tool, tokens_in, tokens_out, latency_ms)

    # ------------------------------------------------------------ helpers

    @staticmethod
    def _message_text(content: Any) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "\n".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")
        return ""

    @staticmethod
    def _usage(usage: Any, body: dict[str, Any], max_tokens: int) -> tuple[int, int]:
        """(input, output) tokens. If the gateway sent no usage, charge a conservative estimate, never $0."""
        if isinstance(usage, dict) and ("prompt_tokens" in usage or "completion_tokens" in usage):
            return int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0)
        text_chars, images = 0, 0
        for msg in body["messages"]:
            content = msg.get("content")
            if isinstance(content, str):
                text_chars += len(content)
            elif isinstance(content, list):
                for part in content:
                    if part.get("type") == "image_url":
                        images += 1
                    else:
                        text_chars += len(part.get("text", ""))
        return estimate_text_tokens("x" * text_chars) + images * IMAGE_TOKENS_WHEN_USAGE_MISSING, max_tokens

    @staticmethod
    def _backoff(attempt: int, retry_after: str | None) -> float:
        if retry_after:
            try:
                return min(MAX_RETRY_AFTER_S, max(0.0, float(retry_after)))
            except ValueError:
                pass
        return min(MAX_RETRY_AFTER_S, 0.5 * (2 ** attempt)) + random.uniform(0, 0.25)

    @staticmethod
    def _error_text(response: httpx.Response) -> str:
        try:
            body = response.json()
        except ValueError:
            return response.text[:300]
        error = body.get("error") if isinstance(body, dict) else None
        if isinstance(error, dict):
            return str(error.get("message") or error.get("code") or error)[:300]
        return str(error or body)[:300]

    @staticmethod
    def _describe_gateway_error(status: int, detail: str, model: str) -> str:
        if status in (401, 403):
            return f"The LLM gateway rejected the key or model: check HERO_LLM_API_KEY (HTTP {status}): {detail}"
        if status == 402:
            return f"The LLM gateway refused the call for budget or credits (HTTP 402): {detail}"
        if status == 404:
            return f"The LLM gateway does not know model {model!r}: check HERO_LLM_MODEL (HTTP 404): {detail}"
        if status == 400:
            return f"The LLM gateway rejected the request (HTTP 400): {detail}"
        if status == 429:
            return f"LLM gateway rate limit persisted after {GATEWAY_MAX_RETRIES} retries (HTTP 429); wait and generate again."
        return f"The LLM gateway returned HTTP {status} after retries: {detail}"
