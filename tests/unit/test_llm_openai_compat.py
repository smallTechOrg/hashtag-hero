"""OpenAI-compatible gateway provider (router0): wire format, structured modes, re-ask, retries, ledger, budget,
provider selection. No network: an ``httpx.MockTransport`` plays the gateway."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime

import httpx
import pytest
from pydantic import BaseModel, Field

from hero.config import ConfigError, Settings
from hero.db import repo
from hero.db.repo import SegmentCreate
from hero.llm import factory
from hero.llm.anthropic_client import AnthropicClient
from hero.llm.budget import BudgetGuard
from hero.llm.client import LLMImage
from hero.llm.errors import BudgetExceeded, SchemaValidationError, UpstreamError
from hero.llm.openai_compat_client import OpenAICompatClient
from hero.llm.pricing import load_price_table
from hero.scene.schema import FootpathSide, LatLon, RunStatus

KEY = "r0-sk-test-not-a-real-key"
BASE = "https://gateway.test/v1"
GOOD = {"colour": "blue", "count": 3}


class Report(BaseModel):
    colour: str
    count: int = Field(ge=0)


def _settings(**kw) -> Settings:
    base = dict(anthropic_api_key="sk-test", anthropic_workspace_id="wrkspc_test", google_maps_api_key="g",
                admin_password="p", claude_budget_usd=50.0, llm_base_url=BASE, llm_model="claude-sonnet-5-5",
                llm_api_key=KEY, vision_model="claude-sonnet-5-5", review_model="claude-sonnet-5-5")
    base.update(kw)
    return Settings(_env_file=None, **base)


def _tool_reply(payload, tokens=(1000, 100), arguments=None):
    args = arguments if arguments is not None else json.dumps(payload)
    return {"id": "chatcmpl-1", "object": "chat.completion", "model": "claude-sonnet-5-5",
            "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                "role": "assistant", "content": None,
                "tool_calls": [{"id": "call_1", "type": "function",
                                "function": {"name": "emit_result", "arguments": args}}]}}],
            "usage": {"prompt_tokens": tokens[0], "completion_tokens": tokens[1], "total_tokens": sum(tokens)}}


def _text_reply(text, tokens=(1000, 100), usage=True):
    out = {"id": "chatcmpl-2", "object": "chat.completion", "model": "claude-sonnet-5-5",
           "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": text}}]}
    if usage:
        out["usage"] = {"prompt_tokens": tokens[0], "completion_tokens": tokens[1], "total_tokens": sum(tokens)}
    return out


def _error(status, message):
    return {"error": {"message": message, "type": "invalid_request_error", "code": "x"}}, status


class Transport:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, tuple):
            return httpx.Response(reply[1], json=reply[0])
        return httpx.Response(200, json=reply)

    def body(self, i: int) -> dict:
        return json.loads(self.requests[i].content)


@pytest.fixture()
def run_id(test_db):
    seg = repo.create_segment(SegmentCreate(name="LLM gateway", city="Bengaluru",
                                            start=LatLon(lat=12.974, lon=77.6405), end=LatLon(lat=12.97467, lon=77.64058),
                                            footpath_side=FootpathSide.left))
    run = repo.create_run(seg.id, {"test": True})
    yield run.id
    repo.update_run(run.id, repo.RunUpdate(status=RunStatus.failed, finished_at=datetime.now(UTC),
                                           error={"code": "test", "message": "retired", "step": "test"}))


def _make(transport, settings=None, guard=None, sleeps=None):
    settings = settings or _settings()
    http = httpx.Client(transport=httpx.MockTransport(transport))
    return OpenAICompatClient(settings, guard or BudgetGuard(settings), load_price_table(settings), http_client=http,
                              sleep=(sleeps.append if sleeps is not None else lambda _s: None))


def _call(client, run_id, model="claude-sonnet-5-5", mode=None, images=(), system=None):
    return client.vision_json(run_id=run_id, step="t", images=list(images), prompt="describe", schema=Report,
                              model=model, prompt_name="t", structured_mode=mode, max_tokens=500, system=system)


def _img(caption="north side", media_type="image/png", data=b"\x89PNGfake"):
    return LLMImage(data=data, media_type=media_type, caption=caption, width_px=64, height_px=64)


# ---------------------------------------------------------------- wire format


def test_auto_sends_openai_tools_with_tool_choice_auto_and_image_url_parts(run_id):
    t = Transport(_tool_reply(GOOD))
    obj, usage = _call(_make(t), run_id, images=[_img(), _img("south", "image/jpeg", b"\xff\xd8j")], system="be brief")

    assert obj == Report(**GOOD) and usage.calls == 1
    req = t.requests[0]
    assert str(req.url) == BASE + "/chat/completions" and req.method == "POST"
    assert req.headers["authorization"] == f"Bearer {KEY}"
    assert "anthropic-workspace-id" not in req.headers
    body = t.body(0)
    assert body["model"] == "claude-sonnet-5-5" and body["max_tokens"] == 500
    assert body["tool_choice"] == "auto"
    fn = body["tools"][0]
    assert fn["type"] == "function" and fn["function"]["name"] == "emit_result"
    assert fn["function"]["parameters"]["required"] == ["colour", "count"]
    system, user = body["messages"]
    assert system["role"] == "system" and system["content"].startswith("be brief") and "emit_result" in system["content"]
    assert user["role"] == "user"
    parts = user["content"]
    assert [p["type"] for p in parts] == ["text", "image_url", "text", "image_url", "text"]
    assert parts[0]["text"] == "Image 1: north side" and parts[2]["text"] == "Image 2: south"
    assert parts[1]["image_url"]["url"] == "data:image/png;base64," + base64.b64encode(b"\x89PNGfake").decode()
    assert parts[3]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert parts[4]["text"] == "describe"


def test_explicit_forced_tool_names_the_function(run_id):
    t = Transport(_tool_reply(GOOD))
    _call(_make(t), run_id, mode="forced_tool")
    assert t.body(0)["tool_choice"] == {"type": "function", "function": {"name": "emit_result"}}


def test_json_text_sends_no_tools_and_parses_fenced_reply(run_id):
    t = Transport(_text_reply('Here:\n```json\n{"colour": "red", "count": 1}\n```'))
    obj, _ = _call(_make(t), run_id, mode="json_text")
    body = t.body(0)
    assert obj == Report(colour="red", count=1)
    assert "tools" not in body and "tool_choice" not in body
    assert '"colour"' in body["messages"][0]["content"]  # the schema is in the system message


def test_auto_without_a_tool_call_repairs_once_in_json_text(run_id):
    t = Transport(_text_reply("I think it is blue."), _text_reply('{"colour": "blue", "count": 3}'))
    obj, usage = _call(_make(t), run_id)
    assert obj == Report(**GOOD) and usage.calls == 2
    assert t.body(0)["tool_choice"] == "auto" and "tools" not in t.body(1)
    assert [c.ok for c in repo.list_llm_calls(run_id)] == [False, True]


def test_schema_failure_reasks_with_tool_call_and_tool_result_turns(run_id):
    t = Transport(_tool_reply({"colour": "blue", "count": -1}), _tool_reply(GOOD))
    obj, usage = _call(_make(t), run_id, mode="auto_tool")
    assert obj == Report(**GOOD) and usage.calls == 2
    msgs = t.body(1)["messages"]
    assistant, tool, user = msgs[-3:]
    assert assistant["role"] == "assistant" and assistant["tool_calls"][0]["id"] == "call_1"
    assert json.loads(assistant["tool_calls"][0]["function"]["arguments"]) == {"colour": "blue", "count": -1}
    assert tool == {"role": "tool", "tool_call_id": "call_1", "content": "rejected: schema invalid"}
    assert user["role"] == "user" and "did not validate" in user["content"]
    assert [c.ok for c in repo.list_llm_calls(run_id)] == [False, True]


def test_unparseable_arguments_count_as_a_schema_failure(run_id):
    t = Transport(_tool_reply(None, arguments="{not json"), _tool_reply(None, arguments="{still not"))
    with pytest.raises(SchemaValidationError):
        _call(_make(t), run_id, mode="auto_tool")
    assert len(t.requests) == 2


# ---------------------------------------------------------------- ledger, budget, model


def test_usage_is_priced_into_the_ledger(run_id):
    t = Transport(_tool_reply(GOOD, tokens=(2000, 300)))
    _obj, usage = _call(_make(t), run_id)
    expected = round(2000 * 2.0 / 1e6 + 300 * 10.0 / 1e6, 6)  # claude-sonnet-5-5 row of prices.json
    assert usage.input_tokens == 2000 and usage.output_tokens == 300 and usage.cost_usd == pytest.approx(expected)
    (row,) = repo.list_llm_calls(run_id)
    assert (row.model, row.input_tokens, row.output_tokens, row.ok) == ("claude-sonnet-5-5", 2000, 300, True)
    assert row.cost_usd == pytest.approx(expected)
    assert repo.run_spend_usd(run_id) == pytest.approx(expected)


def test_missing_usage_is_charged_a_conservative_estimate_not_zero(run_id):
    t = Transport(_text_reply('{"colour": "blue", "count": 3}', usage=False))
    _obj, usage = _call(_make(t), run_id, mode="json_text", images=[_img()])
    assert usage.output_tokens == 500 and usage.input_tokens >= 1600 and usage.cost_usd > 0


def test_global_budget_blocks_before_any_request(run_id):
    settings = _settings()
    t = Transport(_tool_reply(GOOD))
    guard = BudgetGuard(settings, total_spent_fn=lambda: settings.claude_budget_usd - 0.0001)
    with pytest.raises(BudgetExceeded):
        _call(_make(t, settings, guard), run_id)
    assert t.requests == [] and repo.list_llm_calls(run_id) == []


def test_default_model_maps_to_hero_llm_model_and_a_picked_model_passes_through(run_id):
    t = Transport(_tool_reply(GOOD), _tool_reply(GOOD))
    client = _make(t, _settings(llm_model="claude-opus-5-5"))
    _call(client, run_id, model="claude-sonnet-5-5")
    _call(client, run_id, model="claude-haiku-4-5")
    assert [t.body(0)["model"], t.body(1)["model"]] == ["claude-opus-5-5", "claude-haiku-4-5"]
    assert [c.model for c in repo.list_llm_calls(run_id)] == ["claude-opus-5-5", "claude-haiku-4-5"]


# ---------------------------------------------------------------- errors and retries


def test_transient_errors_are_retried_with_backoff(run_id):
    sleeps: list[float] = []
    t = Transport(_error(503, "overloaded"), httpx.ConnectTimeout("slow"), _tool_reply(GOOD))
    obj, _ = _call(_make(t, sleeps=sleeps), run_id)
    assert obj == Report(**GOOD) and len(t.requests) == 3 and len(sleeps) == 2


def test_retries_stop_after_three_and_the_failure_is_recorded(run_id):
    t = Transport(*[_error(502, "bad gateway")] * 4)
    with pytest.raises(UpstreamError) as exc:
        _call(_make(t), run_id)
    assert len(t.requests) == 4 and exc.value.status == 502 and exc.value.kind == "llm_gateway"
    assert [c.ok for c in repo.list_llm_calls(run_id)] == [False]


def test_auth_error_is_actionable_never_retried_and_never_echoes_the_key(run_id):
    t = Transport(_error(401, "invalid service token"))
    with pytest.raises(UpstreamError) as exc:
        _call(_make(t), run_id)
    assert len(t.requests) == 1 and "HERO_LLM_API_KEY" in exc.value.message and KEY not in exc.value.message
    (row,) = repo.list_llm_calls(run_id)
    assert not row.ok and row.cost_usd == 0.0 and KEY not in (row.error or "")


# ---------------------------------------------------------------- settings and provider choice


def test_gateway_is_on_only_when_url_model_and_key_are_all_set():
    assert _settings().llm_gateway_enabled and _settings().llm_provider == "openai_compatible"
    for blank in ("llm_base_url", "llm_model", "llm_api_key"):
        s = _settings(**{blank: "  "})
        assert not s.llm_gateway_enabled and s.llm_provider == "anthropic"


def test_factory_picks_the_gateway_or_anthropic():
    for settings, cls in ((_settings(), OpenAICompatClient), (_settings(llm_api_key=""), AnthropicClient)):
        guard = BudgetGuard(settings, total_spent_fn=lambda: 0.0, run_spent_fn=lambda _r: 0.0)
        client = factory.make_llm_client(settings, guard, load_price_table(settings))
        assert type(client) is cls


def test_anthropic_secrets_are_optional_only_while_the_gateway_is_on():
    s = _settings(anthropic_api_key="", anthropic_workspace_id="")
    assert s.llm_gateway_enabled
    with pytest.raises(ConfigError, match="HERO_ANTHROPIC_API_KEY"):
        _settings(anthropic_api_key="", anthropic_workspace_id="", llm_api_key="")


def test_the_gateway_key_is_taken_verbatim():
    assert _settings(llm_api_key="r0-sk-a #b").llm_api_key.get_secret_value() == "r0-sk-a #b"
    assert _settings(llm_model="claude-sonnet-5-5   # default").llm_model == "claude-sonnet-5-5"


def test_health_reports_which_provider_is_in_use(client):
    data = client.get("/api/health").json()["data"]
    assert data["llm"] in ("anthropic", "openai_compatible")
