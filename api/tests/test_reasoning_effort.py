"""Unit tests voor de denkstand (`reasoning_effort`) in LLM-verzoeken.

Alleen het lokale model krijgt er een mee: cloud-modellen kunnen een stand met
een 400 weigeren, en dan valt LiteLLM stil terug op een ander model.
"""
import json
import sys

import httpx
import pytest

sys.path.insert(0, "/app")

from pipeline.model_catalog import is_local_alias  # noqa: E402
from services.llm_service import LLMService  # noqa: E402
from services.quality_service import QualityService  # noqa: E402

pytestmark = pytest.mark.unit

LOKAAL = ["stroom-bulk", "lokaal-klein", "lokaal-midden", "lokaal-groot"]
MESSAGES = [{"role": "user", "content": "hoi"}]


class _Proxy:
    """Nep-LiteLLM: bewaart elke payload en antwoordt altijd '7'."""

    def __init__(self):
        self.payloads: list[dict] = []

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.payloads.append(json.loads(request.content))
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "7"}, "finish_reason": "stop"}]})

    def service(self) -> LLMService:
        return LLMService(httpx.AsyncClient(transport=httpx.MockTransport(self._handle)))


@pytest.mark.parametrize("model", LOKAAL)
async def test_denkstand_gaat_mee_bij_een_lokaal_model(model):
    proxy = _Proxy()
    await proxy.service().call_llm(model, MESSAGES, reasoning_effort="none")
    assert proxy.payloads[0]["reasoning_effort"] == "none"


@pytest.mark.parametrize("model", ["cloud-kimi", "stroom-deep", "cloud-nieuw-model"])
async def test_denkstand_gaat_niet_mee_bij_een_cloud_model(model):
    proxy = _Proxy()
    await proxy.service().call_llm(model, MESSAGES, reasoning_effort="none")
    assert "reasoning_effort" not in proxy.payloads[0]


async def test_zonder_keuze_gaat_er_niets_mee():
    proxy = _Proxy()
    await proxy.service().call_llm("stroom-bulk", MESSAGES)
    assert "reasoning_effort" not in proxy.payloads[0]


async def test_kwaliteitsscore_denkt_lokaal_niet_na():
    proxy = _Proxy()
    quality = QualityService()
    assert await quality.score_quality(proxy.service(), "tekst", "titel", model="qwen") == 7
    assert await quality.score_quality(proxy.service(), "tekst", "titel", model="cloud-kimi") == 7
    lokaal, cloud = proxy.payloads
    assert (lokaal["model"], lokaal["reasoning_effort"]) == ("stroom-bulk", "none")
    assert cloud["model"] == "cloud-kimi" and "reasoning_effort" not in cloud


def test_wat_lokaal_is_komt_uit_de_catalogus():
    assert all(is_local_alias(m) for m in LOKAAL)
    assert not is_local_alias("stroom-embed")
    assert not is_local_alias("cloud-kimi")
