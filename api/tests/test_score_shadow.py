"""Unit tests voor services/score_shadow.py: de vragen, het lezen van de
logprobs, de HTTP-afhandeling richting de gate (httpx.MockTransport) en de
rekenkant van het rapport. Geen netwerk, geen database."""
import math
import sys

import httpx
import numpy as np
import pytest

sys.path.insert(0, "/app")

from services import score_shadow as ss  # noqa: E402

pytestmark = pytest.mark.unit

ITEM = ss.Item(id="1", title="Titel", summary="Samenvatting " * 10, kind="podcast", source="FD Dagkoers")
QUALITY, PERSONAL = ss.VARIANTS


def _completion(tokens: dict, model="qwen4-35b"):
    """Antwoord met de gegeven kansen op het eerste token."""
    top = [{"token": t, "logprob": math.log(p)} for t, p in tokens.items()]
    return {"model": model, "usage": {"prompt_tokens": 321},
            "choices": [{"message": {"content": max(tokens, key=tokens.get)},
                         "logprobs": {"content": [{"token": "3", "top_logprobs": top}]}}]}


def _client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.fixture(autouse=True)
def _gate(monkeypatch):
    monkeypatch.setattr(ss, "SHADOW_URL", "http://gate/v1")
    monkeypatch.setattr(ss, "SHADOW_MODEL", "qwen")
    monkeypatch.setattr(ss, "RETRY_DELAY_SEC", 0)


def test_quality_question_is_the_one_nimble_gets():
    user = ss.quality_messages(ITEM)[1]["content"]
    assert "How high is the intellectual quality of this item" in user
    for i, criterion in enumerate(ss.decision_scorer.QUALITY_CRITERIA):
        assert f"{i} = {criterion}" in user
    assert "Reader profile" not in user


def test_personal_question_carries_profile_kind_and_source():
    user = ss.personal_messages(ITEM, "Leest over AI en energie.")[1]["content"]
    assert "Leest over AI en energie." in user
    assert "Kind of item: podcast" in user and "Source: FD Dagkoers" in user
    assert "other podcast episodes" in user
    assert "(0-9)" in user


def test_summary_is_cut_like_the_decision_scorer():
    long = ss.Item(id="1", title="T", summary="x" * 20000, kind="article", source="S")
    assert long.summary[:ss.SUMMARY_CHARS] in ss.quality_messages(long)[1]["content"]
    assert "x" * (ss.SUMMARY_CHARS + 1) not in ss.quality_messages(long)[1]["content"]


def test_variant_key_names_the_model():
    assert QUALITY.key == "qwen-kwaliteit" and PERSONAL.key == "qwen-persoonlijk"


def test_active_variants_follow_the_env(monkeypatch):
    monkeypatch.setenv("SHADOW_SCORER_VARIANTS", "persoonlijk")
    assert [v.name for v in ss.active_variants()] == ["persoonlijk"]
    monkeypatch.delenv("SHADOW_SCORER_VARIANTS")
    assert [v.name for v in ss.active_variants()] == ["kwaliteit", "persoonlijk"]


def test_logprobs_give_the_expected_level():
    fraction, probs, mass = ss.read_logprobs(_completion({"2": 0.5, "3": 0.5}), 5)
    assert fraction == pytest.approx(2.5 / 4)
    assert probs == {"2": 0.5, "3": 0.5} and mass == pytest.approx(1.0)


def test_logprobs_merge_spaced_tokens_and_ignore_the_rest():
    data = _completion({"3": 0.4, " 3": 0.2, "The": 0.3, "7": 0.1})
    fraction, probs, mass = ss.read_logprobs(data, 5)  # 7 valt buiten 0-4
    assert probs == {"3": 1.0} and fraction == pytest.approx(0.75)
    assert mass == pytest.approx(0.6)


def test_logprobs_use_all_ten_levels_for_the_personal_variant():
    fraction, _, _ = ss.read_logprobs(_completion({"9": 0.5, "0": 0.5}), 10)
    assert fraction == pytest.approx(0.5)


def test_logprobs_without_a_digit_are_refused():
    with pytest.raises(ValueError):
        ss.read_logprobs(_completion({"I": 0.7, "3": 0.2}), 5)


async def test_score_one_sends_thinking_off_and_returns_detail():
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["body"] = __import__("json").loads(request.content)
        return httpx.Response(200, json=_completion({"4": 0.75, "3": 0.25}))

    async with _client(handler) as client:
        out = await ss.score_one(client, QUALITY, ITEM, None)
    assert seen["url"] == "http://gate/v1/chat/completions"
    assert seen["body"]["chat_template_kwargs"] == {"enable_thinking": False}
    assert seen["body"]["logprobs"] is True and seen["body"]["max_tokens"] == 2
    assert out["fraction"] == pytest.approx(0.9375)
    assert out["detail"]["model"] == "qwen4-35b" and out["detail"]["digit_mass"] == 1.0
    assert out["detail"]["prompt_tokens"] == 321


async def test_score_one_retries_a_server_error_once():
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(503, text="model wisselt")
        return httpx.Response(200, json=_completion({"2": 1.0}))

    async with _client(handler) as client:
        out = await ss.score_one(client, QUALITY, ITEM, None)
    assert len(calls) == 2 and out["fraction"] == 0.5


@pytest.mark.parametrize("status", [500, 404, 401, 429])
async def test_score_one_treats_gate_trouble_as_an_outage(status):
    async with _client(lambda request: httpx.Response(status, text="nee")) as client:
        with pytest.raises(ss.ShadowUnavailable):
            await ss.score_one(client, QUALITY, ITEM, None)


async def test_score_one_connection_error_is_an_outage():
    def handler(request):
        raise httpx.ConnectError("dicht")

    async with _client(handler) as client:
        with pytest.raises(ss.ShadowUnavailable):
            await ss.score_one(client, QUALITY, ITEM, None)


async def test_score_one_bad_request_and_unreadable_answer_are_item_errors():
    async with _client(lambda request: httpx.Response(400, text="te lang")) as client:
        with pytest.raises(ss.ShadowItemError):
            await ss.score_one(client, QUALITY, ITEM, None)
    async with _client(lambda request: httpx.Response(200, json={"choices": [{"message": {}}]})) as client:
        with pytest.raises(ss.ShadowItemError):
            await ss.score_one(client, QUALITY, ITEM, None)


# --- Rapport --------------------------------------------------------------

def _arr(*values):
    return np.array(values, dtype=float)


def test_auc_counts_ties_as_half():
    labels = np.array([True, False, False])
    assert ss.auc(_arr(3, 1, 2), labels) == 1.0
    assert ss.auc(_arr(1, 2, 3), labels) == 0.0
    assert ss.auc(_arr(2, 2, 2), labels) == 0.5
    assert ss.auc(_arr(1, 2), np.array([True, True])) is None


def test_auc_within_kind_ignores_what_separates_the_kinds():
    # Podcasts scoren hoog en worden vaker gewaardeerd, maar binnen de podcasts
    # maakt de score geen onderscheid.
    scores = _arr(9, 9, 9, 1, 1, 1)
    labels = np.array([True, True, False, False, False, False])
    kinds = np.array(["podcast"] * 3 + ["article"] * 3)
    assert ss.auc(scores, labels) == pytest.approx(0.875)
    assert ss.auc(scores, labels, kinds) == 0.5


def test_spearman_follows_order_not_size():
    assert ss.spearman(_arr(1, 2, 3, 4), _arr(10, 20, 30, 4000)) == pytest.approx(1.0)
    assert ss.spearman(_arr(1, 2, 3, 4), _arr(4, 3, 2, 1)) == pytest.approx(-1.0)
    assert ss.spearman(_arr(1, 2, 3), _arr(5, 5, 5)) is None
    assert ss.spearman(_arr(1, 2), _arr(1, 2)) is None


def _row(i, *, kind="article", nimble=0.5, good=0.5, chars=1000, liked=False, kept=False,
         manual=None, shadow=True):
    return {"id": str(i), "kind": kind, "chars": chars, "nimble": nimble, "manual": manual,
            "liked": liked, "kept": kept, "shadow": {"qwen-goed": good} if shadow else {}}


def test_report_ranks_the_scorer_that_knows_the_answer():
    rows = []
    for i in range(60):
        valued = i % 5 == 0
        rows.append(_row(i, kind="podcast" if i % 2 else "article",
                         nimble=(i * 37 % 60) / 60,            # zegt niets
                         good=0.8 if valued else 0.2,           # weet het
                         chars=5000 if i % 2 else 800,          # volgt alleen de soort
                         liked=valued and i % 10 == 0, kept=valued and i % 10 != 0,
                         manual=9 if i == 5 else (2 if i == 6 else None)))
    report = ss.build_report(rows, ["qwen-goed"], bootstrap_n=40)
    valued = report["signals"]["gewaardeerd"]
    assert report["complete"] == 60 and valued["positives"] == 12
    assert valued["by_scorer"]["qwen-goed"]["auc_within_kind"] == 1.0
    assert valued["by_scorer"]["nimble"]["auc_within_kind"] < 0.8
    assert valued["by_scorer"]["lengte"]["auc_within_kind"] == 0.5
    ci = valued["by_scorer"]["qwen-goed"]["ci_within_kind"]
    assert ci["lo"] == 1.0 and ci["diff_lo"] > 0          # aantoonbaar beter dan nimble
    assert "diff_lo" not in valued["by_scorer"]["nimble"]["ci_within_kind"]
    assert report["signals"]["duim"]["positives"] == 6
    assert report["signals"]["bewaard"]["positives"] == 6
    assert report["manual"]["n"] == 2
    assert report["agreement"]["nimble~qwen-goed"] is not None
    assert set(report["kinds"]) == {"article", "podcast"}
    assert report["enough"] is False and report["min_positives"] == ss.MIN_POSITIVES


def test_report_counts_a_high_manual_score_as_valued():
    rows = [_row(1, manual=8, good=0.9), _row(2, manual=3, good=0.1), _row(3, good=0.2)]
    report = ss.build_report(rows, ["qwen-goed"], bootstrap_n=0)
    assert report["signals"]["gewaardeerd"]["positives"] == 1
    assert report["signals"]["gewaardeerd"]["by_scorer"]["qwen-goed"]["auc"] == 1.0


def test_report_only_compares_items_every_scorer_has_seen():
    rows = [_row(1, liked=True), _row(2, nimble=None), _row(3, shadow=False), _row(4)]
    report = ss.build_report(rows, ["qwen-goed"], bootstrap_n=0)
    assert report["items"] == 4 and report["complete"] == 2
    assert report["coverage"] == {"nimble": 3, "qwen-goed": 3}


def test_report_without_complete_items_is_empty_not_broken():
    report = ss.build_report([_row(1, shadow=False)], ["qwen-goed"], bootstrap_n=0)
    assert report["complete"] == 0 and report["signals"] == {} and report["enough"] is False
