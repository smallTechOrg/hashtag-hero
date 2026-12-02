"""Build hero's LLM client: router0, the OpenAI-compatible gateway (``HERO_LLM_BASE_URL``, ``HERO_LLM_MODEL``,
``HERO_LLM_API_KEY``). It is the only provider."""

from __future__ import annotations

from hero.config import Settings
from hero.llm.budget import BudgetGuard
from hero.llm.openai_compat_client import OpenAICompatClient
from hero.llm.pricing import PriceTable


def make_llm_client(settings: Settings, guard: BudgetGuard, prices: PriceTable) -> OpenAICompatClient:
    return OpenAICompatClient(settings, guard, prices)
