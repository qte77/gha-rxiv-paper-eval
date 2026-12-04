"""Tests for the Pydantic models and Settings introduced in PR #3a."""
from __future__ import annotations

import pytest
from eval_papers import (
    ArxivCsvRow,
    ExtractedFields,
    Paper,
    Settings,
    Verdict,
    _paper_from_arxiv_row,
)
from pydantic import ValidationError

# ---------------------------------------------------------------------------
# Paper
# ---------------------------------------------------------------------------

_CSV_ROW: dict[str, str] = {
    "Date": "2026-04-06",
    "ISOWeek": "15",
    "DOI": "10.1101/2024.09.07.000001",
    "Version": "1",
    "Category": "microbiology",
    "Title": "Some bacterial enzyme paper",
    "Authors": "Smith, J.; Jones, A.",
    "Abstract": "We characterize a bacterial enzyme involved in cell wall remodeling.",
}


def test_paper_roundtrip_from_csv_row() -> None:
    paper = Paper.model_validate(_CSV_ROW)
    assert paper.doi == "10.1101/2024.09.07.000001"
    assert paper.category == "microbiology"
    assert paper.model_dump(by_alias=True) == _CSV_ROW


def test_paper_accepts_python_attribute_names() -> None:
    paper = Paper(
        date="2026-04-06",
        iso_week="15",
        doi="10.1101/x",
        version="1",
        category="microbiology",
        title="t",
        authors="a",
    )
    assert paper.iso_week == "15"


def test_paper_id_aliases_doi_without_changing_dump() -> None:
    # arxiv ids are not DOIs: `.id` is the neutral name, `.doi` stays canonical
    # so CSV/JSONL keys are unchanged (#39).
    paper = Paper.model_validate(_CSV_ROW)
    assert paper.id == paper.doi
    assert "id" not in paper.model_dump()


def test_paper_missing_field_raises() -> None:
    bad = dict(_CSV_ROW)
    del bad["DOI"]
    with pytest.raises(ValidationError):
        Paper.model_validate(bad)


# ---------------------------------------------------------------------------
# Paper — arxiv schema adapter
# ---------------------------------------------------------------------------

_ARXIV_ROW: dict[str, str] = {
    "Published": "2024-06-13T17:59:59Z",
    "Weekday(Monday==0)": "24",
    "Updated": "2024-06-13T17:59:59Z",
    "ID": "2406.09418",
    "Version": "1",
    "Title": "'VideoGPT+: Integrating Image and Video Encoders'",
}


def test_paper_from_arxiv_row_maps_core_fields() -> None:
    paper = _paper_from_arxiv_row(_ARXIV_ROW)
    assert paper.doi == "2406.09418"
    assert paper.date == "2024-06-13"
    assert paper.version == "1"


def test_paper_from_arxiv_row_strips_quoted_title() -> None:
    paper = _paper_from_arxiv_row(_ARXIV_ROW)
    assert paper.title == "VideoGPT+: Integrating Image and Video Encoders"


def test_paper_from_arxiv_row_derives_iso_week_from_published() -> None:
    paper = _paper_from_arxiv_row(_ARXIV_ROW)
    # 2024-06-13 is in ISO week 24
    assert paper.iso_week == "24"


def test_paper_from_arxiv_row_defaults_missing_columns() -> None:
    # Pre-9-col arxiv fixtures lack Categories/Authors/Abstract — the
    # ArxivCsvRow defaults make them parse cleanly at the model layer.
    # (Header-level rejection of stale producer CSVs happens in
    # `_assert_min_feed_schema`, not in the row model itself.)
    paper = _paper_from_arxiv_row(_ARXIV_ROW)
    assert paper.category == ""
    assert paper.authors == ""
    assert paper.abstract == ""


def test_arxiv_csv_row_missing_field_raises() -> None:
    bad = dict(_ARXIV_ROW)
    del bad["ID"]
    with pytest.raises(ValidationError):
        ArxivCsvRow.model_validate(bad)


_ARXIV_ROW_2026: dict[str, str] = {
    # 9-col schema: ISOWeek, plus Categories/Authors/Abstract.
    "Published": "2026-05-19T17:59:54Z",
    "ISOWeek": "21",
    "Updated": "2026-05-19T17:59:54Z",
    "ID": "2605.20185",
    "Version": "1",
    "Title": "'PiG-Avatar: Hierarchical Neural-Field-Guided Gaussian Avatars'",
    "Categories": "cs.GR;cs.CV",
    "Authors": "Doe, J.; Roe, R.",
    "Abstract": "We present PiG-Avatar, a hierarchical neural-field model for animatable avatars.",
}


def test_paper_from_arxiv_2026_schema() -> None:
    paper = _paper_from_arxiv_row(_ARXIV_ROW_2026)
    assert paper.doi == "2605.20185"
    assert paper.iso_week == "21"


def test_paper_from_arxiv_2026_uses_first_category() -> None:
    paper = _paper_from_arxiv_row(_ARXIV_ROW_2026)
    # Categories is "cs.GR;cs.CV" — primary should be cs.GR
    assert paper.category == "cs.GR"


def test_paper_from_arxiv_2026_threads_authors_and_abstract() -> None:
    paper = _paper_from_arxiv_row(_ARXIV_ROW_2026)
    assert paper.authors == "Doe, J.; Roe, R."
    assert paper.abstract.startswith("We present PiG-Avatar")


def test_paper_from_arxiv_2024_still_works_without_categories() -> None:
    # The 2024 fixture has no Categories field; category should default to "".
    paper = _paper_from_arxiv_row(_ARXIV_ROW)
    assert paper.category == ""


_ARXIV_ROW_NEW: dict[str, str] = {
    # New producer header names (gha-rxiv-feed-action#107): Date holds the
    # first 10 chars of the old Published, DOI replaces ID, Category replaces
    # Categories (still ";"-joined).
    "Date": "2026-05-19",
    "ISOWeek": "21",
    "Updated": "2026-05-19T17:59:54Z",
    "DOI": "2605.20185",
    "Version": "1",
    "Title": "'PiG-Avatar: Hierarchical Neural-Field-Guided Gaussian Avatars'",
    "Category": "cs.GR;cs.CV",
    "Authors": "Doe, J.; Roe, R.",
    "Abstract": "We present PiG-Avatar, a hierarchical neural-field model for animatable avatars.",
}


def test_paper_from_arxiv_new_header_names_match_old() -> None:
    assert _paper_from_arxiv_row(_ARXIV_ROW_NEW) == _paper_from_arxiv_row(_ARXIV_ROW_2026)


def test_paper_from_arxiv_new_header_maps_fields() -> None:
    paper = _paper_from_arxiv_row(_ARXIV_ROW_NEW)
    assert paper.doi == "2605.20185"
    assert paper.date == "2026-05-19"
    assert paper.iso_week == "21"
    assert paper.category == "cs.GR"


def test_arxiv_csv_row_new_header_missing_doi_raises() -> None:
    bad = dict(_ARXIV_ROW_NEW)
    del bad["DOI"]
    with pytest.raises(ValidationError):
        ArxivCsvRow.model_validate(bad)


# ---------------------------------------------------------------------------
# Verdict
# ---------------------------------------------------------------------------


def test_verdict_basic_construction() -> None:
    v = Verdict(doi="10.1101/x", relevant=True, raw="YES")
    assert v.relevant is True
    assert v.raw == "YES"


def test_verdict_defaults_decided_by_chat_with_no_probability() -> None:
    # Backward compat: a plain chat verdict (the only shape that existed
    # before decide() integration) must still construct with just
    # doi/relevant/raw, and default to "chat" provenance.
    v = Verdict(doi="10.1101/x", relevant=True, raw="YES")
    assert v.decided_by == "chat"
    assert v.probability is None


def test_verdict_accepts_decide_provenance() -> None:
    v = Verdict(
        doi="10.1101/x", relevant=True, raw="decide:True", decided_by="clef", probability=0.92
    )
    assert v.decided_by == "clef"
    assert v.probability == 0.92


def test_verdict_serializes_to_dict() -> None:
    v = Verdict(doi="10.1101/x", relevant=False, raw="NO")
    payload = v.model_dump()
    assert payload == {
        "doi": "10.1101/x",
        "relevant": False,
        "raw": "NO",
        "decided_by": "chat",
        "probability": None,
    }


def test_verdict_id_aliases_doi() -> None:
    v = Verdict(doi="2406.09418", relevant=True, raw="YES")
    assert v.id == "2406.09418"


def test_verdict_roundtrip_through_json() -> None:
    v = Verdict(doi="10.1101/x", relevant=True, raw="YES")
    rehydrated = Verdict.model_validate_json(v.model_dump_json())
    assert rehydrated == v


def test_verdict_loads_cache_json_written_before_decide_fields_existed() -> None:
    # Older `.cache/*.json` files only ever had doi/relevant/raw. New fields
    # must default cleanly so pre-existing caches stay valid after upgrade.
    old_cache_json = '{"doi": "10.1101/x", "relevant": true, "raw": "YES"}'
    v = Verdict.model_validate_json(old_cache_json)
    assert v.decided_by == "chat"
    assert v.probability is None


# ---------------------------------------------------------------------------
# ExtractedFields
# ---------------------------------------------------------------------------


def test_extracted_fields_defaults() -> None:
    ef = ExtractedFields()
    assert ef.summary == ""
    assert ef.subjects == []
    assert ef.methods == []
    assert ef.key_findings == []
    assert ef.study_type == ""


def test_extracted_fields_parses_valid_json() -> None:
    raw = (
        '{"summary": "Discovered X.", "subjects": ["E. coli"], '
        '"methods": ["MD"], "key_findings": ["binds Y"], "study_type": "in_silico"}'
    )
    ef = ExtractedFields.model_validate_json(raw)
    assert ef.summary == "Discovered X."
    assert ef.subjects == ["E. coli"]
    assert ef.study_type == "in_silico"


def test_extracted_fields_accepts_any_study_type_string() -> None:
    # study_type is plain str so it works across servers (bio in_silico,
    # arxiv theoretical, medrxiv clinical_trial, etc.).
    raw = '{"study_type": "speculative"}'
    ef = ExtractedFields.model_validate_json(raw)
    assert ef.study_type == "speculative"


def test_extracted_fields_allows_extra_keys() -> None:
    # Production fallback: when the model returns prose, we surface it via _raw.
    raw = '{"summary": "s", "_raw": "garbage that wasnt parseable"}'
    ef = ExtractedFields.model_validate_json(raw)
    assert ef.summary == "s"
    assert ef.model_dump().get("_raw") == "garbage that wasnt parseable"


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


def test_settings_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "RXIV_EVAL_OFFLINE",
        "RXIV_EVAL_STUB_MODE",
        "RXIV_EVAL_RETRY_MAX_ATTEMPTS",
        "RXIV_EVAL_RETRY_BASE_SECS",
        "RXIV_EVAL_NO_CACHE",
        "RXIV_EVAL_API_BASE",
        "RXIV_EVAL_LLM_API_KEY",
        "RXIV_EVAL_DECIDE_DIR",
        "RXIV_EVAL_DECIDE_BACKEND",
        "RXIV_EVAL_DECIDE_MODEL",
        "RXIV_EVAL_DECIDE_HI",
        "RXIV_EVAL_DECIDE_TIMEOUT_SECS",
    ):
        monkeypatch.delenv(key, raising=False)

    s = Settings()
    assert s.offline is False
    assert s.stub_mode == "hash"
    assert s.retry_max_attempts == 5
    assert s.retry_base_secs == 4.0
    assert s.no_cache is False
    assert s.api_base == ""
    assert s.llm_api_key == ""
    # decide() is off by default: empty decide_dir means `main()` never
    # imports decide.py, so an existing caller who doesn't opt in sees no
    # behavior change at all.
    assert s.decide_dir == ""
    assert s.decide_backend == "clef"
    assert s.decide_model == "clef"
    assert s.decide_hi == 0.75
    assert s.decide_timeout_secs == 30.0


def test_settings_reads_decide_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RXIV_EVAL_DECIDE_DIR", "decide-src/actions/decide")
    monkeypatch.setenv("RXIV_EVAL_DECIDE_BACKEND", "clef")
    monkeypatch.setenv("RXIV_EVAL_DECIDE_MODEL", "clef-flash")
    monkeypatch.setenv("RXIV_EVAL_DECIDE_HI", "0.8")
    monkeypatch.setenv("RXIV_EVAL_DECIDE_TIMEOUT_SECS", "45")

    s = Settings()
    assert s.decide_dir == "decide-src/actions/decide"
    assert s.decide_backend == "clef"
    assert s.decide_model == "clef-flash"
    assert s.decide_hi == 0.8
    assert s.decide_timeout_secs == 45.0


def test_settings_reads_env_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RXIV_EVAL_OFFLINE", "1")
    monkeypatch.setenv("RXIV_EVAL_STUB_MODE", "yes")
    monkeypatch.setenv("RXIV_EVAL_RETRY_MAX_ATTEMPTS", "2")
    monkeypatch.setenv("RXIV_EVAL_RETRY_BASE_SECS", "0.5")
    monkeypatch.setenv("RXIV_EVAL_NO_CACHE", "1")

    s = Settings()
    assert s.offline is True
    assert s.stub_mode == "yes"
    assert s.retry_max_attempts == 2
    assert s.retry_base_secs == 0.5
    assert s.no_cache is True


def test_settings_offline_accepts_truthy_strings(monkeypatch: pytest.MonkeyPatch) -> None:
    for value in ("1", "true", "True", "TRUE"):
        monkeypatch.setenv("RXIV_EVAL_OFFLINE", value)
        assert Settings().offline is True, f"value {value!r} should be truthy"


def test_settings_reads_api_base_and_llm_api_key_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # OpenAI-compatible provider migration (#81, #82): api_base/llm_api_key
    # let a consumer point at Cloudflare Workers AI, OpenRouter, Cerebras,
    # etc. now that GitHub Models is retired.
    monkeypatch.setenv(
        "RXIV_EVAL_API_BASE", "https://api.cloudflare.com/client/v4/accounts/x/ai/v1"
    )
    monkeypatch.setenv("RXIV_EVAL_LLM_API_KEY", "cf-token")

    s = Settings()
    assert s.api_base == "https://api.cloudflare.com/client/v4/accounts/x/ai/v1"
    assert s.llm_api_key == "cf-token"
