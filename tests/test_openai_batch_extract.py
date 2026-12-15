"""scripts/openai_batch_extract.py: the batch prompt is the pipeline's prompt,
and apply saves batch answers through extract_one_url without a model call."""
import importlib.util
import json
from pathlib import Path
from unittest.mock import patch

import pytest

_PATH = Path(__file__).resolve().parent.parent / "scripts" / "openai_batch_extract.py"
_spec = importlib.util.spec_from_file_location("openai_batch_extract", _PATH)
obx = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(obx)

PAGE_TEXT = ("Working Papers\nThe Price of Patience, with Jane Doe, 2025\n"
             "Publications\nTrade and Growth, American Economic Review, 2023")
ANSWER = json.dumps({"publications": [{
    "title": "The Price of Patience", "authors": [["Ann", "Smith"], ["Jane", "Doe"]],
    "year": "2025", "venue": None, "status": "working_paper", "draft_url": None, "abstract": None,
}]})


def _row(url_id=7):
    return {"id": url_id, "researcher_id": 10, "url": "https://example.com/research", "page_type": "RESEARCH"}


def _payload(**overrides):
    base = {"content": PAGE_TEXT, "raw_html": None, "content_hash": "h7", "timestamp": None,
            "extracted_at": None, "extraction_failures": 0, "extraction_failed_hash": None}
    base.update(overrides)
    return base


def test_request_body_uses_the_extraction_schema_and_no_reasoning():
    body = obx.request_body("PROMPT", model="gpt-6-luna", effort="none")
    assert body["model"] == "gpt-6-luna"
    assert body["messages"] == [{"role": "user", "content": "PROMPT"}]
    assert body["response_format"]["json_schema"]["name"] == "PublicationExtractionList"
    assert body["max_completion_tokens"] == 32000
    assert body["reasoning_effort"] == "none"
    assert "max_tokens" not in body and "temperature" not in body


@pytest.mark.parametrize("overrides, reason", [
    ({"extracted_at": "2026-12-01"}, "extracted before"),
    ({"extraction_failures": 1, "extraction_failed_hash": "h7"}, "failed before (read in half-size chunks)"),
    ({"content": ""}, "no text"),
    ({"content": "x" * 25000}, "needs chunks"),
])
def test_pages_left_to_the_worker(overrides, reason):
    with patch("backend.pipeline.publication.CONTENT_MAX_CHARS", 20000), \
         patch("backend.pipeline.html_fetcher.HTMLFetcher.get_raw_html", return_value=None):
        prompt, why = obx.page_prompt(_row(), _payload(**overrides))
    assert prompt is None and why == reason


def test_apply_saves_the_batch_answer_through_the_pipeline_without_a_model_call():
    """The prompt plan writes is the prompt extract_one_url builds, so the
    answer is found and saved as a seed extraction."""
    from backend.pipeline.extraction import extract_one_url

    with patch("backend.pipeline.publication.CONTENT_MAX_CHARS", 20000):
        prompt, why = obx.page_prompt(_row(), _payload())
    assert why == "ok"
    answers = {obx.prompt_key(prompt): {"content": ANSWER, "finish_reason": "stop",
                                        "usage": {"prompt_tokens": 900, "completion_tokens": 120}}}
    with patch("backend.pipeline.extraction.HTMLFetcher.get_extraction_payload", return_value=_payload()), \
         patch("backend.pipeline.extraction.HTMLFetcher.mark_extracted") as mark, \
         patch("backend.pipeline.extraction.page_owners", return_value=[]), \
         patch("backend.pipeline.extraction.persist_extraction") as persist, \
         patch("backend.pipeline.publication.log_llm_usage") as usage, \
         patch("backend.pipeline.publication.CONTENT_MAX_CHARS", 20000), \
         patch("backend.llm.client.get_client", side_effect=AssertionError("no live model call")), \
         obx.answers_from_batch(answers, "gpt-6-luna"):
        outcome = extract_one_url(_row())
    assert outcome.status == "extracted" and outcome.pubs_count == 1
    pubs = persist.call_args.args[2]
    assert pubs[0]["title"] == "The Price of Patience"
    assert persist.call_args.kwargs["is_seed"] is True
    mark.assert_called_once_with(7, "h7")
    assert usage.call_args.args[:2] == ("publication_extraction", "gpt-6-luna-batch")


def test_a_prompt_without_a_batch_answer_fails_without_a_model_call():
    """A page that changed since plan builds another prompt: no answer, no
    save, and no failure recorded against it (provider_error)."""
    from backend.pipeline.extraction import extract_one_url

    with patch("backend.pipeline.extraction.HTMLFetcher.get_extraction_payload",
               return_value=_payload(content=PAGE_TEXT + "\nA new line")), \
         patch("backend.pipeline.extraction.HTMLFetcher.mark_extracted") as mark, \
         patch("backend.pipeline.extraction.page_owners", return_value=[]), \
         patch("backend.pipeline.extraction.persist_extraction") as persist, \
         patch("backend.pipeline.publication.log_llm_usage"), \
         patch("backend.pipeline.publication.time.sleep"), \
         patch("backend.llm.client.get_client", side_effect=AssertionError("no live model call")), \
         obx.answers_from_batch({}, "gpt-6-luna"):
        outcome = extract_one_url(_row())
    assert outcome.status == "failed" and outcome.provider_error
    persist.assert_not_called()
    mark.assert_not_called()


def test_an_answer_that_does_not_fit_the_schema_is_refused():
    from backend.pipeline.publication import PublicationExtractionList
    hook = obx.make_answer_hook({obx.prompt_key("P"): {"content": "not json", "finish_reason": "length",
                                                       "usage": {"prompt_tokens": 5}}})
    result = hook("P", PublicationExtractionList)
    assert result.parsed is None and result.provider_error and result.truncated
    assert hook("other", PublicationExtractionList).provider_error


def test_load_answers_keeps_successful_responses(tmp_path):
    lines = [
        {"custom_id": "url-1", "response": {"status_code": 200, "body": {
            "choices": [{"message": {"content": ANSWER}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5}}}},
        {"custom_id": "url-2", "response": {"status_code": 500, "body": {}}},
        {"custom_id": "url-3", "error": {"code": "batch_expired"}},
    ]
    (tmp_path / "output-b1.jsonl").write_text("\n".join(json.dumps(x) for x in lines))
    answers = obx.load_answers(tmp_path)
    assert list(answers) == ["url-1"]
    assert answers["url-1"]["usage"]["completion_tokens"] == 5


def test_live_calls_are_translated_for_a_reasoning_model():
    out = obx._translate_kwargs({"model": "gemma", "max_tokens": 256, "temperature": 0.0,
                                 "messages": []}, "gpt-6-luna", "none")
    assert out == {"model": "gpt-6-luna", "max_completion_tokens": 256, "messages": [],
                   "reasoning_effort": "none"}


def test_batch_and_live_calls_are_priced():
    from backend.database.llm import _LLM_PRICING
    assert _LLM_PRICING["gpt-6-luna"] == (0.10, 0.50)
    assert _LLM_PRICING["gpt-6-luna-batch"] == (0.05, 0.25)


def test_apply_refuses_while_the_worker_is_enabled(monkeypatch):
    monkeypatch.setenv("EXTRACTION_WORKER_ENABLED", "true")
    assert "EXTRACTION_WORKER_ENABLED" in obx.worker_activity()


def test_apply_refuses_after_recent_worker_calls(monkeypatch):
    monkeypatch.setenv("EXTRACTION_WORKER_ENABLED", "false")
    with patch("backend.database.connection.fetch_one", return_value={"n": 3, "last": "2026-12-15 15:00"}):
        assert "3 extraction call(s)" in obx.worker_activity()
    with patch("backend.database.connection.fetch_one", side_effect=[{"n": 0, "last": None}, None]):
        assert obx.worker_activity() is None


def test_apply_refuses_after_a_recent_worker_quota_refusal(monkeypatch):
    """A quota-blocked worker logs no calls, only a refusal signal."""
    monkeypatch.setenv("EXTRACTION_WORKER_ENABLED", "false")
    with patch("backend.database.connection.fetch_one",
               side_effect=[{"n": 0, "last": None}, {"limited_at": "2026-12-15 15:05"}]):
        assert "refused by the provider" in obx.worker_activity()


def test_apply_stops_mid_run_when_the_worker_wakes_up(tmp_path, monkeypatch):
    manifest = [{"custom_id": f"url-{i}", "url_id": i, "content_hash": "h", "prompt_sha": f"s{i}"}
                for i in range(1, 451)]
    (tmp_path / "manifest.jsonl").write_text("\n".join(json.dumps(m) for m in manifest))
    answers = {m["custom_id"]: {"content": ANSWER, "finish_reason": "stop", "usage": {}} for m in manifest}
    args = obx.argparse.Namespace(dir=str(tmp_path), apply=True, allow_worker=False, limit=None,
                                  model="gpt-6-luna", effort="none")
    activity = iter([None, "worker woke up"])
    saved = []
    with patch.object(obx, "load_answers", return_value=answers), \
         patch.object(obx, "worker_activity", side_effect=lambda: next(activity)), \
         patch.object(obx, "route_live_calls_to_openai"), \
         patch.object(obx, "_current_state", side_effect=lambda i: {
             "id": i, "url": "u", "researcher_id": 1, "page_type": "HOME", "is_active": 1,
             "content_hash": "h", "extracted_hash": None}), \
         patch("backend.pipeline.extraction.extract_one_url",
               side_effect=lambda row: saved.append(row["id"]) or obx.SimpleNamespace(status="extracted")), \
         pytest.raises(SystemExit) as stop:
        obx.cmd_apply(args)
    assert stop.value.code == 2
    assert len(saved) == 200


def test_apply_stops_before_saving_when_the_worker_is_active(tmp_path, monkeypatch):
    (tmp_path / "manifest.jsonl").write_text("")
    monkeypatch.setenv("EXTRACTION_WORKER_ENABLED", "true")
    args = obx.argparse.Namespace(dir=str(tmp_path), apply=True, allow_worker=False, limit=None,
                                  model="gpt-6-luna", effort="none")
    with patch.object(obx, "route_live_calls_to_openai") as route, pytest.raises(SystemExit):
        obx.cmd_apply(args)
    route.assert_not_called()
