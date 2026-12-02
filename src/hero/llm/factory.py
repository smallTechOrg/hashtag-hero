"""Pick the LLM provider: the OpenAI-compatible gateway (router0) when ``HERO_LLM_BASE_URL``, ``HERO_LLM_MODEL`` and
``HERO_LLM_API_KEY`` are all set, else Anthropic directly."""

from __future__ import annotations

from hero.config import Settings
from hero.llm import anthropic_client, openai_compat_client
from hero.llm.budget import BudgetGuard
from hero.llm.pricing import PriceTable


def make_llm_client(settings: Settings, guard: BudgetGuard, prices: PriceTable) -> anthropic_client.AnthropicClient:
    if settings.llm_gateway_enabled:
        return openai_compat_client.OpenAICompatClient(settings, guard, prices)
    return anthropic_client.AnthropicClient(settings, guard, prices)
