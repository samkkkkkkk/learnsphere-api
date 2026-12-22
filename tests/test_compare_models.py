# tests/test_compare_models.py
"""Groq·Luna 비교 스크립트의 판단 로직. 네트워크 호출 없음."""
import asyncio
import random

import pytest
from langchain_core.messages import AIMessageChunk

from app.core import llm
from app.scripts import compare_models as cm


class FakeAPIError(Exception):
    def __init__(self, status_code, message):
        super().__init__(message)
        self.status_code = status_code


@pytest.mark.parametrize("status, message, kind", [
    (413, "Request too large ... tokens per minute (TPM)", "too_large"),
    (429, "Rate limit reached ... tokens per day (TPD): Limit 200000", "daily_limit"),
    (429, "Rate limit reached ... requests per day (RPD): Limit 100", "daily_limit"),
    (429, "Rate limit reached ... tokens per minute (TPM): Limit 8000", "rate_limit"),
    (429, "Quota exceeded for metric ... GenerateRequestsPerDayPerProjectPerModel-FreeTier", "daily_limit"),
    (429, "Quota exceeded for metric ... GenerateRequestsPerMinutePerProjectPerModel-FreeTier", "rate_limit"),
    (500, "server error", "other"),
])
def test_classify_error(status, message, kind):
    assert cm.classify_error(FakeAPIError(status, message)) == kind


def test_timeout_is_classified():
    assert cm.classify_error(asyncio.TimeoutError()) == "timeout"


def test_groq_only_gets_items_within_free_limit():
    inputs = [
        {"id": "a", "dataset": "followup", "fits_groq_free": True},
        {"id": "b", "dataset": "followup", "fits_groq_free": False},
        {"id": "c", "dataset": "existing", "fits_groq_free": True},
        {"id": "d", "dataset": "followup", "fits_groq_free": True},
    ]
    assert [r["id"] for r in cm.select_items(inputs, "groq", "followup", done={"d"})] == ["a"]
    assert [r["id"] for r in cm.select_items(inputs, "luna", "all", done=set())] == ["a", "b", "c", "d"]


def test_label_must_match_configuration(monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "https://api.groq.com/openai/v1")
    monkeypatch.setenv("CHAT_MODEL", "openai/gpt-oss-120b")
    cm.check_label("groq")
    with pytest.raises(SystemExit):
        cm.check_label("luna")

    monkeypatch.setenv("LLM_BASE_URL", "https://api.openai.com/v1")
    monkeypatch.setenv("CHAT_MODEL", "gpt-6-luna")
    cm.check_label("luna")
    with pytest.raises(SystemExit):
        cm.check_label("groq")


@pytest.mark.parametrize("label, key_env, host, model_part", [
    ("luna", "OPENAI_API_KEY", "api.openai.com", "luna"),
    ("gemini", "GEMINI_API_KEY", "generativelanguage.googleapis.com", "gemini"),
])
def test_configure_uses_provider_key_without_editing_env_file(monkeypatch, label, key_env, host, model_part):
    for name in ("LLM_BASE_URL", "CHAT_MODEL", "LLM_API_KEY"):
        monkeypatch.setenv(name, "groq-value")
    monkeypatch.setenv(key_env, "provider-key")

    cm.configure(label)

    assert host in llm.base_url()
    assert model_part in llm.chat_model_name()
    assert llm.api_key() == "provider-key"
    assert "extra_body" not in llm.request_options(100)  # Groq 전용 옵션을 보내지 않는다


def test_configure_requires_provider_key(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with pytest.raises(SystemExit, match="GEMINI_API_KEY"):
        cm.configure("gemini")


def test_items_need_groq_and_at_least_one_candidate():
    inputs = [{"id": i} for i in ("q1", "q2", "q3", "q4")]
    answers = {"groq": {"q1": {}, "q2": {}, "q3": {}}, "luna": {"q1": {}, "q2": {}},
               "gemini": {"q1": {}, "q3": {}, "q4": {}}}
    assert cm.labels_by_item(inputs, answers) == {"q1": ["groq", "luna", "gemini"],
                                                   "q2": ["groq", "luna"],
                                                   "q3": ["groq", "gemini"]}  # q4는 Groq 답이 없다


def row(item_id, **sides):
    out = {"id": item_id}
    for side, values in sides.items():
        out.update({f"{side}_{f}": v for f, v in zip(cm.GRADE_FIELDS, values)})
    return out


def test_blind_key_round_trip():
    items = {"q1": ["groq", "luna", "gemini"], "q2": ["groq", "luna"], "q3": ["groq", "luna"]}
    key = cm.make_blind_key(items, random.Random(0))
    assert {i: sorted(s.values()) for i, s in key.items()} == {i: sorted(v) for i, v in items.items()}
    assert set(key["q2"]) == {"W", "X"}  # 답이 둘이면 앞의 두 칸만 쓴다

    grades = {"q1": row("q1", W=("2", "0", "0"), X=("1", "1", "0"), Y=("0", "0", "1")),
              "q2": row("q2", W=("2", "0", "0"), X=("2", "0", "0")),
              "q3": row("q3", W=("2", "", "0"), X=("1", "0", "0"))}  # 빈칸은 빠진다
    scores = cm.unblind(grades, key)

    assert set(scores) == {"q1", "q2"}
    assert set(scores["q1"]) == {"groq", "luna", "gemini"}
    assert scores["q1"][key["q1"]["Y"]] == {"accuracy": 0, "unsupported": 0, "refused": 1}


def scores_with(worse, better, ties, luna_unsupported=0):
    scores = {}
    for i in range(worse):
        scores[f"w{i}"] = {"groq": {"accuracy": 2, "unsupported": 0, "refused": 0},
                           "luna": {"accuracy": 1, "unsupported": 0, "refused": 0}}
    for i in range(better):
        scores[f"b{i}"] = {"groq": {"accuracy": 1, "unsupported": 0, "refused": 0},
                           "luna": {"accuracy": 2, "unsupported": 0, "refused": 0}}
    for i in range(ties):
        scores[f"t{i}"] = {"groq": {"accuracy": 2, "unsupported": 0, "refused": 0},
                           "luna": {"accuracy": 2, "unsupported": int(i < luna_unsupported), "refused": 0}}
    return scores


def test_decision_allows_up_to_three_net_worse_items():
    summary = cm.compare(scores_with(worse=5, better=2, ties=10))
    assert (summary["target_worse"], summary["target_better"], summary["ties"]) == (5, 2, 10)
    assert cm.decide(summary)["passed"] is True

    assert cm.decide(cm.compare(scores_with(worse=6, better=2, ties=10)))["passed"] is False


def test_decision_rejects_more_than_two_extra_unsupported_claims():
    assert cm.decide(cm.compare(scores_with(0, 0, 10, luna_unsupported=2)))["passed"] is True
    result = cm.decide(cm.compare(scores_with(0, 0, 10, luna_unsupported=3)))
    assert result["passed"] is False
    assert result["checks"]["unsupported"] is False


class FakeModel:
    def __init__(self):
        self.kwargs = None

    async def astream(self, messages, config=None, **kwargs):
        self.kwargs = kwargs
        yield AIMessageChunk(content="")
        yield AIMessageChunk(content="답")
        yield AIMessageChunk(content="변", usage_metadata={
            "input_tokens": 100, "output_tokens": 20, "total_tokens": 120,
            "output_token_details": {"reasoning": 5}})


@pytest.mark.parametrize("label, expected_kwargs", [("groq", {}), ("luna", {"stream_usage": True})])
def test_ask_collects_answer_and_usage(label, expected_kwargs):
    model = FakeModel()
    item = {"id": "q1", "messages": [{"role": "system", "content": "s"},
                                     {"role": "human", "content": "질문"}]}

    row = asyncio.run(cm.ask(model, item, label))

    assert model.kwargs == expected_kwargs  # Groq에 켜면 사용량이 2배로 합산된다
    assert row["answer"] == "답변"
    assert (row["input_tokens"], row["output_tokens"], row["reasoning_tokens"]) == (100, 20, 5)
    assert row["first_token_ms"] is not None


def test_each_candidate_is_judged_against_groq_only():
    scores = scores_with(worse=0, better=0, ties=3)
    for s in scores.values():
        s["gemini35"] = {"accuracy": 0, "unsupported": 1, "refused": 1}
    # 다른 후보의 점수는 Luna 판단에 영향을 주지 않는다
    assert cm.decide(cm.compare(scores, "luna", "groq"))["passed"] is True
    gemini = cm.decide(cm.compare(scores, "gemini35", "groq"))
    assert gemini["passed"] is False
    assert gemini["checks"]["net_worse_items"] is True  # 3문항 열세는 허용 범위
    assert gemini["checks"]["unsupported"] is False


def test_gemini35_uses_its_own_model_name(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    cm.configure("gemini35")
    assert llm.chat_model_name() == "gemini-3.5-flash-lite"
    with pytest.raises(SystemExit):
        cm.check_label("gemini")  # 다른 Gemini 모델 이름표로는 실행되지 않는다


class CumulativeUsageModel(FakeModel):
    """Gemini처럼 조각마다 누적 사용량을 보낸다."""

    async def astream(self, messages, config=None, **kwargs):
        self.kwargs = kwargs
        for text, output in (("가", 3), ("나", 29), ("다", 39), ("", 39)):
            yield AIMessageChunk(content=text, usage_metadata={
                "input_tokens": 11, "output_tokens": output, "total_tokens": 11 + output})


def test_ask_uses_last_cumulative_usage_instead_of_sum():
    row = asyncio.run(cm.ask(CumulativeUsageModel(), {"id": "q1", "messages": [
        {"role": "human", "content": "질문"}]}, "gemini"))

    assert row["answer"] == "가나다"
    assert (row["input_tokens"], row["output_tokens"]) == (11, 39)


def test_correct_refusal_on_unanswerable_question_is_not_counted():
    scores = {"rag-026": {"groq": {"accuracy": 2, "unsupported": 0, "refused": 1},
                          "gemini": {"accuracy": 2, "unsupported": 0, "refused": 1}},
              "rag-001": {"groq": {"accuracy": 2, "unsupported": 0, "refused": 0},
                          "gemini": {"accuracy": 0, "unsupported": 0, "refused": 1}}}
    summary = cm.compare(scores, "gemini", "groq", refusal_ok=frozenset({"rag-026"}))
    # 답할 수 없는 질문의 거부는 정답이라 빼고, 답할 수 있는 질문의 거부만 센다
    assert summary["totals"]["gemini"]["refused"] == 1
    assert summary["totals"]["groq"]["refused"] == 0


def test_refusal_is_expected_only_for_existing_unanswerable_items():
    assert cm.refusal_expected({"dataset": "existing"}, {"answerable": False}) is True
    # 후속 질문의 answerable=false는 인사·감사라 거부할 대상이 아니다
    assert cm.refusal_expected({"dataset": "followup"}, {"answerable": False}) is False
    assert cm.refusal_expected({"dataset": "existing"}, {"answerable": True}) is False
