"""Unit tests voor de modelcuratie uit LiteLLM `GET /model/info`.

Labels en `hidden` staan in vps-stacks/litellm/config.yaml (model_info); Stroom
leest ze alleen. Payloads hieronder volgen de vorm van LiteLLM 1.83.
"""
import sys
from types import SimpleNamespace

import httpx
import pytest

sys.path.insert(0, "/app")

from pipeline.model_catalog import (  # noqa: E402
    is_embedding_alias,
    parse_model_info,
    stroom_name_for_alias,
)

pytestmark = pytest.mark.unit


def _dep(alias, **info):
    return {"model_name": alias, "litellm_params": {"model": f"openai/{alias}"},
            "model_info": {"id": f"id-{alias}", "max_tokens": None, **info}}


class TestParseModelInfo:
    def test_label_en_hidden_uit_model_info(self):
        live = parse_model_info({"data": [
            _dep("cloud-kimi", label="Kimi K2.6 (cloud)"),
            _dep("cloud-qwen-coder", label="Qwen (uitgefaseerd)", hidden=True),
        ]})
        assert [(m.alias, m.label, m.hidden) for m in live] == [
            ("cloud-kimi", "Kimi K2.6 (cloud)", False),
            ("cloud-qwen-coder", "Qwen (uitgefaseerd)", True),
        ]

    def test_zonder_curatie_geen_label_en_zichtbaar(self):
        # Nieuw model in config.yaml zonder model_info: verschijnt gewoon.
        (m,) = parse_model_info({"data": [
            {"model_name": "cloud-nieuw", "litellm_params": {}, "model_info": None},
        ]})
        assert m.label is None
        assert m.hidden is False

    def test_volgorde_van_de_config_blijft(self):
        live = parse_model_info({"data": [_dep("b"), _dep("a"), _dep("c")]})
        assert [m.alias for m in live] == ["b", "a", "c"]

    def test_meerdere_deployments_per_alias_tellen_een_keer(self):
        live = parse_model_info({"data": [
            _dep("cloud-gpt-120b", label="eerste"),
            _dep("cloud-gpt-120b", label="tweede"),
        ]})
        assert [(m.alias, m.label) for m in live] == [("cloud-gpt-120b", "eerste")]

    def test_lege_of_rare_payload(self):
        assert parse_model_info({}) == []
        assert parse_model_info({"data": [{"model_info": {"label": "x"}}]}) == []


class TestNaamvertaling:
    def test_stroom_namen_voor_eigen_aliassen(self):
        assert stroom_name_for_alias("stroom-bulk") == "qwen"
        assert stroom_name_for_alias("lokaal-muse") == "muse"

    def test_cloud_alias_is_zijn_eigen_naam(self):
        assert stroom_name_for_alias("cloud-nieuw") == "cloud-nieuw"

    def test_embeddings_herkend(self):
        assert is_embedding_alias("stroom-embed")
        assert is_embedding_alias("iets-embed-v2")
        assert not is_embedding_alias("cloud-kimi")


class TestUitgefaseerd:
    """Vervallen namen: weigeren in een verzoek, omzetten in een opgeslagen keuze."""

    def test_resolve_weigert_met_opvolger_in_de_melding(self):
        from pipeline.digest_model_map import RetiredModelError, resolve_model
        with pytest.raises(RetiredModelError, match="cloud-kimi"):
            resolve_model("cloud-qwen-coder")

    def test_resolve_laat_gewone_namen_door(self):
        from pipeline.digest_model_map import resolve_model
        assert resolve_model("qwen") == "stroom-bulk"
        assert resolve_model("muse") == "lokaal-muse"
        # Cloud-namen staan niet in de catalogus maar moeten gewoon werken.
        assert resolve_model("cloud-kimi") == "cloud-kimi"
        for name in ("cloud-glm", "cloud-mistral-4", "cloud-inkling"):
            assert resolve_model(name) == name
        assert resolve_model("cloud-nieuw") == "cloud-nieuw"

    def test_opgeslagen_keuze_gaat_naar_opvolger(self):
        from pipeline.digest_model_map import replace_retired
        assert replace_retired("cloud-minimax") == "cloud-kimi"
        assert replace_retired("opus") == "cloud-kimi"
        assert replace_retired("qwen") == "qwen"

    def test_opvolgers_bestaan_en_zijn_zelf_niet_uitgefaseerd(self):
        from pipeline.model_catalog import RETIRED
        assert set(RETIRED.values()) <= {"qwen", "muse", "cloud-kimi", "cloud-gemma", "cloud-mistral-4"}
        assert not set(RETIRED.values()) & set(RETIRED)

    def test_een_lokale_naam_blijft_lokaal(self):
        from pipeline.digest_model_map import resolve_model
        from pipeline.model_catalog import RETIRED, is_local_alias
        for old, new in RETIRED.items():
            if old.startswith("lokaal-"):
                assert is_local_alias(resolve_model(new)), old

    def test_geen_standaard_in_de_code_is_uitgefaseerd(self):
        """Een verwijderde alias geeft in LiteLLM een fout, soms zonder dat iemand
        het ziet (de tips-controle lag zo een maand stil)."""
        from pipeline.model_catalog import RETIRED
        from routers.settings import DEFAULTS
        from services import (decision_scorer, quality_service, research_moments,
                              research_service, tips_service)
        used = {*DEFAULTS.model_dump().values(), decision_scorer.PROFILE_MODEL,
                quality_service.QUALITY_LLM_MODEL, *research_moments.MOMENT_MODELS,
                *research_service.PLAN_MODELS, *research_service.SCREEN_MODELS,
                *research_service.EXTRACT_MODELS, *research_service.WRITE_MODELS,
                *research_service.CRITIQUE_MODELS, *research_service.ASK_MODELS,
                tips_service.tips_model(), tips_service.verify_model()}
        assert not used & set(RETIRED)


async def test_modellijst_lokaal_en_uitgefaseerd(monkeypatch):
    """GET /admin/models: muse is lokaal, en een uitgefaseerde naam die LiteLLM
    nog serveert is niet kiesbaar."""
    from routers import settings as settings_router

    monkeypatch.setattr(settings_router, "_health_cache", {"ts": 0.0, "status": {}})
    payload = {"data": [_dep("stroom-bulk"), _dep("lokaal-muse"),
                        _dep("lokaal-groot"), _dep("stroom-deep"), _dep("cloud-kimi")]}
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=payload))) as client:
        state = SimpleNamespace(http_client=client, llm_client=client)
        models = await settings_router.list_models(
            SimpleNamespace(app=SimpleNamespace(state=state)), user=None)
    assert [(m.name, m.category, m.hidden) for m in models] == [
        ("qwen", "local", False), ("muse", "local", False),
        ("lokaal-groot", "cloud", True), ("stroom-deep", "cloud", True),
        ("cloud-kimi", "cloud", False)]
