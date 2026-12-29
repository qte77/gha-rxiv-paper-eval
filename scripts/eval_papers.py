#!/usr/bin/env python3
"""Evaluate a weekly preprint CSV via the GitHub Models REST API.

Pipeline:
    1. Fetch data/<server>/<year>/<week>.csv from the feed repo.
    2. Optional cheap pre-filter: category allowlist, max_papers cap, and the
       max_llm_calls top-N keyword cap (ranked by topic overlap).
    3. LLM relevance pass (YES/NO, temperature 0) per row -> relevant.csv.
    4. Optional enrichment: structured extraction on the CSV-supplied
       abstract -> extracts.jsonl.
    5. Write summary.md.

Designed to be invoked from .github/workflows/eval-papers.yaml.
External services: `gh` CLI for the feed-CSV fetch (uses GH_TOKEN), and a
direct HTTPS POST to an OpenAI-compatible chat-completions endpoint for
inference. GitHub Models (the historical default) was fully retired on
2026-07-30 (see docs/llm-providers.md); callers now point `api_base` /
`RXIV_EVAL_API_BASE` at any OpenAI-compatible provider (Cloudflare Workers
AI, OpenRouter, Cerebras, ...) with `llm-api-key` / `RXIV_EVAL_LLM_API_KEY`
as the bearer token (falls back to GH_TOKEN when unset).
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import importlib.util
import json
import os
import random
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict

if TYPE_CHECKING:
    from collections.abc import Callable

DEFAULT_RELEVANCE_PROMPT = (
    "You are a relevance classifier. Reply with a single token: YES or NO. "
    "A paper is relevant if it could plausibly inform research on: {topic}. "
    "Methodology papers (computational tools, simulation methods, ML / AI "
    "frameworks, structure-guided design pipelines, scaffold-engineering "
    "techniques) count even when their experimental system differs from the "
    "topic's primary targets, provided the methodology is transferable. "
    "When borderline, prefer YES if methodology is transferable."
)

# A `decide()` predicate asks a direct yes/no question about `state`; it is
# never shown the reply-format instructions a chat model needs ("Reply with a
# single token"). Phrased as a question, not a declarative "a paper is
# relevant if ...", so a decision-model backend (clef/jev) can answer it
# directly. Same substantive criterion as DEFAULT_RELEVANCE_PROMPT so the two
# paths judge consistently when a run falls back from one to the other.
# UNVERIFIED: the decide_hi default (see Settings.decide_hi) was calibrated
# against a general yes/no paper-relevance predicate on a different topic and
# exact wording than this one — treat it as a reasonable starting point, not
# a guarantee for this prompt's category/topic space. Tune `decide_hi` (the
# `decide_hi` workflow input / `RXIV_EVAL_DECIDE_HI` env var) if a run's
# act/review split looks off for your topic.
DEFAULT_DECIDE_INSTRUCTIONS = (
    "Is this paper relevant to: {topic}? Methodology papers (computational "
    "tools, simulation methods, ML / AI frameworks, structure-guided design "
    "pipelines, scaffold-engineering techniques) count even when their "
    "experimental system differs from the topic's primary targets, provided "
    "the methodology is transferable. When borderline, answer yes if "
    "methodology is transferable."
)

_EXTRACTION_PROMPT_TEMPLATE = (
    "Extract structured fields from the abstract. "
    "Return ONLY a JSON object with these keys: "
    "summary (one sentence), subjects (list[str]: {subjects_hint}), "
    "methods (list[str]), key_findings (list[str]), "
    "study_type (e.g. {study_type_hint}). "
    "If a field is unknown, use an empty string or empty list."
)

# Per-server hints for the generic extraction prompt. The schema is fixed
# (summary/subjects/methods/key_findings/study_type) but the example values
# differ per domain so the model picks domain-appropriate labels.
_EXTRACTION_PROMPT_HINTS: dict[str, dict[str, str]] = {
    "biorxiv": {
        "subjects_hint": "organisms, cell lines, or biological systems",
        "study_type_hint": "in_silico, in_vitro, in_vivo, review",
    },
    "medrxiv": {
        "subjects_hint": "patient cohorts, conditions, or interventions",
        "study_type_hint": "clinical_trial, observational, meta_analysis, review",
    },
    "arxiv": {
        "subjects_hint": "datasets, models, benchmarks, or systems under study",
        "study_type_hint": "theoretical, empirical, system, dataset, survey",
    },
}

DEFAULT_EXTRACTION_PROMPTS: dict[str, str] = {
    server: _EXTRACTION_PROMPT_TEMPLATE.format(**hints)
    for server, hints in _EXTRACTION_PROMPT_HINTS.items()
}

# Default topic targeting the qte77 GitHub account's themes (see qte77/qte77
# README: META/KERNEL/MECHANISM authority chain, agentic dev across 30+ repos,
# AI agents-eval blog series). Callers can override via --topic.
DEFAULT_TOPIC = (
    "agentic LLM frameworks, multi-repo orchestration via GitHub Actions, "
    "evaluation methodology for AI coding agents (including Claude Code), "
    "and tool-augmented LLM workflows"
)

# Retired 2026-07-30 (see docs/llm-providers.md); kept as the historical
# default for `Settings.models_url` so existing RXIV_EVAL_MODELS_URL
# overrides keep working. New callers should set `api_base` instead.
GITHUB_MODELS_URL = "https://models.github.ai/inference/chat/completions"
RETRYABLE_HTTP_CODES = {429, 500, 502, 503, 504}
# Permanent provider/credential failures — retrying cannot fix these.
# 410 is how GitHub Models' 2026-07-30 retirement surfaces; 401/403 are a
# bad/missing key; 404 is typically a mistyped `api_base`.
_PERMANENT_HTTP_CODES = {401, 403, 404, 410}

# First gha-rxiv-feed-action release that emits the `Abstract` column on all
# three servers (arxiv 9-col, bio/med 8-col). Older producer outputs lack
# the column and the eval pipeline rejects them at load time with a clear
# error — see `_assert_min_feed_schema`.
MIN_FEED_SCHEMA_VERSION = "0.2.2"

# arxiv ids are not DOIs; doi.org won't resolve them. Bio servers use real
# DOIs registered with CrossRef so doi.org is the canonical resolver.
_PAPER_URL_TEMPLATES: dict[str, str] = {
    "arxiv": "https://arxiv.org/abs/{id}",
    "biorxiv": "https://doi.org/{id}",
    "medrxiv": "https://doi.org/{id}",
}


def _paper_url(server: str, paper_id: str) -> str:
    """Return the canonical web URL for a paper given its server and id."""
    template = _PAPER_URL_TEMPLATES.get(server, "https://doi.org/{id}")
    return template.format(id=paper_id)


def _artifact_name(server: str, year: str, week: str) -> str:
    """Build the artifact-upload name for a given (server, year, week) run."""
    return f"rxiv-eval-{server}-{year}-w{week}"


class Settings(BaseSettings):
    """Process-wide knobs sourced from RXIV_EVAL_* env vars."""

    model_config = SettingsConfigDict(env_prefix="RXIV_EVAL_", case_sensitive=False)
    offline: bool = False
    stub_mode: str = "hash"
    retry_max_attempts: int = 5
    retry_base_secs: float = 4.0
    no_cache: bool = False
    # Inter-call gap between LLM relevance requests. GitHub Models free tier
    # is roughly 10-20 req/min; per-call retry can mask short bursts but the
    # honest fix is steady-state throttling. Set to 0 in tests.
    llm_call_interval_secs: float = 1.5
    # Whole chat-completions endpoint URL. Defaults to GitHub Models
    # (retired 2026-07-30 — see docs/llm-providers.md); kept for backward
    # compatibility with existing RXIV_EVAL_MODELS_URL overrides. Prefer
    # `api_base` for new setups — it takes priority when both are set.
    models_url: str = GITHUB_MODELS_URL
    # OpenAI-compatible base URL (no path), e.g. Cloudflare Workers AI's
    # `https://api.cloudflare.com/client/v4/accounts/<id>/ai/v1`, OpenRouter's
    # `https://openrouter.ai/api/v1`, or Cerebras's `https://api.cerebras.ai/v1`.
    # The script appends `/chat/completions`. Empty (default) = fall back to
    # `models_url`. Workflow input: `api_base`.
    api_base: str = ""
    # Bearer token for the LLM endpoint. Empty (default) = fall back to
    # GH_TOKEN (which also authenticates the unrelated `gh api` feed fetch).
    # Workflow secret: `llm-api-key`.
    llm_api_key: str = ""
    # Ask the extraction call for a JSON object (`response_format`). Opt-in:
    # whether Cloudflare Workers AI honours it on `/v1/chat/completions` is
    # unverified; a 400/422 falls back to the plain call (#111).
    extraction_json_mode: bool = False
    # Directory holding a checkout of qte77/.github's `actions/decide/`
    # (containing `decide.py`), imported directly — see `_load_decide`. Empty
    # (default) disables the decide() gate entirely: the relevance pass runs
    # the chat YES/NO call only, unchanged from before this was added.
    # Workflow input: `decide_enabled` (the workflow sets this env var itself
    # once it has checked out qte77/.github; it is not a tunable input).
    decide_dir: str = ""
    # decide() backend/model/confidence-threshold for the relevance predicate.
    # Workflow inputs: `decide_backend` / `decide_model` / `decide_hi`.
    decide_backend: str = "clef"
    decide_model: str = "clef"
    decide_hi: float = 0.75
    # Per-call timeout for the decide() gate. Env-only (no workflow input) —
    # the chat fallback's own retry/backoff already covers transient
    # failures, so this only bounds how long a single decide() attempt waits
    # before falling back to chat.
    decide_timeout_secs: float = 30.0


class Paper(BaseModel):
    """One row of the producer's weekly CSV. CSV column names are the aliases."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")
    date: str = Field(alias="Date")
    iso_week: str = Field(alias="ISOWeek")
    doi: str = Field(alias="DOI")
    version: str = Field(alias="Version")
    category: str = Field(alias="Category")
    title: str = Field(alias="Title")
    authors: str = Field(alias="Authors")
    abstract: str = Field(default="", alias="Abstract")

    @property
    def id(self) -> str:
        """Paper identifier (DOI for bio servers, arxiv id for arxiv).

        `doi` stays the canonical field so CSV/JSONL keys are unchanged.
        """
        return self.doi


class ArxivCsvRow(BaseModel):
    """Raw row of the arxiv producer CSV (`data/arxiv/<year>/<week>.csv`).

    Schema differs from the biorxiv/medrxiv `Paper`: title is single-quoted,
    and the legacy header names (Published, ID, Categories) are accepted
    alongside the new ones (Date, DOI, Category). Only the always-required fields are
    validated here; the rest are accepted via `extra="ignore"`.
    Categories/Authors/Abstract default to empty so older pre-9-col rows
    still validate at the model layer — the load-time header check in
    `load_papers` is what enforces `MIN_FEED_SCHEMA_VERSION`.
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")
    # Reason: gha-rxiv-feed-action#107 renames Published to Date (first 10
    # chars), ID to DOI and Categories to Category; accept both header sets so
    # the eval keeps working on old and new producer CSVs.
    published: str = Field(validation_alias=AliasChoices("Date", "Published"))
    arxiv_id: str = Field(validation_alias=AliasChoices("DOI", "ID"))
    version: str = Field(alias="Version")
    title: str = Field(alias="Title")
    categories: str = Field(default="", validation_alias=AliasChoices("Category", "Categories"))
    authors: str = Field(default="", alias="Authors")
    abstract: str = Field(default="", alias="Abstract")

    def to_paper(self) -> Paper:
        """Adapt this arxiv row to the normalized `Paper` shape."""
        date_str = self.published[:10]
        iso_week = dt.date.fromisoformat(date_str).isocalendar().week
        primary_cat = self.categories.split(";")[0].strip() if self.categories else ""
        return Paper(
            date=date_str,
            iso_week=f"{iso_week:02d}",
            doi=self.arxiv_id,
            version=self.version,
            category=primary_cat,
            title=self.title.strip().strip("'").strip(),
            authors=self.authors,
            abstract=self.abstract,
        )


class Verdict(BaseModel):
    """Per-paper relevance result; also the DOI-cache payload schema."""

    doi: str
    relevant: bool
    raw: str
    # Provenance: "decide" when a decide() "act" band answered this paper,
    # else "chat" (the YES/NO call — either decide() was disabled, or it
    # landed in the "review"/"escalate" band and chat decided instead).
    # Defaults keep older cached JSON (written before these fields existed)
    # valid on load.
    decided_by: str = "chat"
    # decide()'s confidence for the band it returned; None when `decided_by`
    # is "chat" (the chat call has no comparable probability signal).
    probability: float | None = None

    @property
    def id(self) -> str:
        """Paper identifier; alias of `doi` (see `Paper.id`)."""
        return self.doi


class ExtractedFields(BaseModel):
    """Structured extraction output.

    `extra='allow'` preserves model-returned unknown keys (e.g. a fallback
    `_raw` blob when parsing fails).
    """

    model_config = ConfigDict(extra="allow")
    summary: str = ""
    subjects: list[str] = Field(default_factory=list)
    methods: list[str] = Field(default_factory=list)
    key_findings: list[str] = Field(default_factory=list)
    study_type: str = ""


def parse_args() -> argparse.Namespace:
    """Parse CLI arguments for the eval driver."""
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--feed-repo", required=True)
    p.add_argument("--server", choices=["biorxiv", "medrxiv", "arxiv"], default="biorxiv")
    p.add_argument("--year", default="")
    p.add_argument("--week", default="")
    p.add_argument("--topic", default=DEFAULT_TOPIC)
    p.add_argument("--model", default="openai/gpt-4o-mini")
    p.add_argument("--categories", default="")
    p.add_argument("--max-papers", type=int, default=0)
    p.add_argument(
        "--max-llm-calls",
        type=int,
        default=0,
        help=(
            "After the category/max-papers filter, rank survivors by topic-"
            "keyword overlap on title+category+abstract and send only the top "
            "N to the LLM. 0 = no cap. Prefer over --max-papers to stay under "
            "provider daily quotas (#7) without picking the first N in CSV order."
        ),
    )
    p.add_argument("--enrich", action="store_true")
    p.add_argument("--output-dir", default="output")
    return p.parse_args()


def _gh_api_json(api_path: str) -> list[dict]:
    """GET a `gh api` contents listing and parse it as JSON.

    Used to discover which feed CSVs exist (list-form subprocess, no shell;
    `gh` is on the Actions runner PATH and authenticates via GH_TOKEN).
    """
    # S603/S607: list-form invocation (no shell); `gh` is provided by the
    # runner PATH and `api_path` is workflow-controlled.
    gh_cmd = ["gh", "api", api_path]
    proc = subprocess.run(  # noqa: S603
        gh_cmd, check=False, capture_output=True, text=True
    )
    if proc.returncode != 0:
        raise SystemExit(f"Failed to list {api_path}\nstderr: {proc.stderr.strip()}")
    return json.loads(proc.stdout)


def _numeric_names(entries: list[dict], suffix: str) -> list[str]:
    """Return the ``<digits>`` part of every ``<digits>{suffix}`` name in a gh listing.

    ``entries`` is a GitHub contents API listing; names look like ``24.csv``
    (suffix ``.csv``) or ``2026`` (suffix ``""``). Non-matching names are
    ignored. Callers order the result numerically (``24`` beats ``9``).
    """
    pattern = re.compile(rf"^(\d+){re.escape(suffix)}$")
    return [m.group(1) for e in entries if (m := pattern.match(e.get("name", "")))]


def _discover_latest_week(
    feed_repo: str, server: str, year: str, *, today: dt.date | None = None
) -> tuple[str, str]:
    """Return the newest completed (year, week) published under data/<server>/.

    The feed's publish cadence lags the calendar by a variable amount (1-2+ ISO
    weeks for biorxiv), so a date-derived 'current' or 'last completed' week
    routinely 404s. Listing the feed and taking the max year+week is resilient
    to any lag and independent of the week-start (Mon/Sun) convention.

    The in-progress ISO week is skipped: the feed seeds it as a header-only
    stub at week start, so it is never a complete week to evaluate. A stub of
    a completed week is still returned, so the 0-row guard fails an outage
    instead of quietly re-evaluating an older week. When ``year`` is empty and
    the newest year holds only the in-progress week, the previous year is used.
    """
    now = (today or dt.datetime.now(dt.timezone.utc).date()).isocalendar()
    current = (now.year, now.week)
    if year:
        years = [year]
    else:
        listing = _gh_api_json(f"repos/{feed_repo}/contents/data/{server}")
        years = sorted(_numeric_names(listing, ""), key=int, reverse=True)
    for y in years:
        weeks = _numeric_names(
            _gh_api_json(f"repos/{feed_repo}/contents/data/{server}/{y}"), ".csv"
        )
        completed = [w for w in weeks if (int(y), int(w)) < current]
        if completed:
            return y, max(completed, key=int).zfill(2)
    raise SystemExit(
        f"No completed week under data/{server}/ in {feed_repo} "
        f"(years checked: {', '.join(years) or 'none'})"
    )


def resolve_year_week(
    year: str,
    week: str,
    *,
    feed_repo: str,
    server: str,
    today: dt.date | None = None,
) -> tuple[str, str]:
    """Resolve the (year, week) CSV to fetch.

    An explicit ``week`` is honored verbatim (``year`` defaults to the current
    ISO year). When ``week`` is empty, auto-discover the newest completed week
    the feed has published (see `_discover_latest_week`) — a date-derived
    default 404s because the feed lags the calendar unpredictably (#61, #69).
    """
    if week:
        iso_year = dt.datetime.now(dt.timezone.utc).isocalendar().year
        return (year or str(iso_year)), week.zfill(2)
    return _discover_latest_week(feed_repo, server, year, today=today)


def fetch_feed(feed_repo: str, server: str, year: str, week: str, dest: Path) -> None:
    """Download the week's producer CSV via `gh api` and write it to `dest`."""
    path = f"data/{server}/{year}/{week}.csv"
    # S603/S607: list-form invocation (no shell); `gh` is provided by the
    # GitHub Actions runner's PATH. Inputs are workflow-controlled.
    gh_cmd = [
        "gh",
        "api",
        f"repos/{feed_repo}/contents/{path}",
        "-H",
        "Accept: application/vnd.github.raw",
    ]
    proc = subprocess.run(  # noqa: S603
        gh_cmd, check=False, capture_output=True, text=True
    )
    if proc.returncode != 0:
        raise SystemExit(
            f"Failed to fetch {feed_repo}:{path}\nstderr: {proc.stderr.strip()}"
        )
    dest.write_text(proc.stdout)


def _paper_from_arxiv_row(row: dict) -> Paper:
    """Validate an arxiv producer CSV row and adapt it to `Paper`."""
    return ArxivCsvRow.model_validate(row).to_paper()


def _assert_min_feed_schema(fieldnames: list[str], csv_path: Path) -> None:
    """Reject producer CSVs that predate the abstract-in-CSV schema."""
    if "Abstract" not in fieldnames:
        raise SystemExit(
            f"Producer CSV {csv_path} is missing the `Abstract` column. "
            f"Upgrade gha-rxiv-feed-action to >= v{MIN_FEED_SCHEMA_VERSION}, "
            "which emits abstracts inline (eval no longer fetches per-paper)."
        )


def load_papers(csv_path: Path, server: str = "biorxiv") -> list[Paper]:
    """Read the producer CSV and return rows as normalized `Paper` instances."""
    with csv_path.open(newline="") as f:
        reader = csv.DictReader(f)
        _assert_min_feed_schema(list(reader.fieldnames or []), csv_path)
        rows = list(reader)
    if server == "arxiv":
        return [_paper_from_arxiv_row(row) for row in rows]
    return [Paper.model_validate(row) for row in rows]


# = + - @ and their full-width forms, tab, CR, LF (fetch_feed's text mode turns CR into LF).
_FORMULA_LEADS = ("=", "+", "-", "@", "\uff1d", "\uff0b", "\uff0d", "\uff20", "\t", "\r", "\n")


def _csv_safe(value: object) -> object:
    """Prefix a string cell that a spreadsheet would run as a formula (CWE-1236)."""
    if isinstance(value, str) and value.startswith(_FORMULA_LEADS):
        return "'" + value
    return value


def write_papers(papers: list[Paper], dest: Path) -> None:
    """Serialize papers back to a CSV with the canonical column order.

    Title, Authors and Abstract are public preprint metadata and the file ships
    as a build artifact, so cells that start like a formula get a leading quote.
    """
    fieldnames = [
        "Date", "ISOWeek", "DOI", "Version", "Category", "Title", "Authors", "Abstract",
    ]
    with dest.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for paper in papers:
            row = paper.model_dump(by_alias=True)
            w.writerow({k: _csv_safe(v) for k, v in row.items()})


def _stub_response(user_prompt: str) -> str:
    """Offline stub for tests/local dev. Mode chosen by RXIV_EVAL_STUB_MODE."""
    mode = Settings().stub_mode
    if mode == "yes":
        return "YES"
    if mode == "no":
        return "NO"
    if mode == "flaky" and random.random() < 0.33:  # noqa: S311  fault-injection stub, not crypto
        raise urllib.error.HTTPError(
            url=GITHUB_MODELS_URL,
            code=429,
            msg="simulated rate limit",
            hdrs=None,  # type: ignore[arg-type]
            fp=None,
        )
    h = int(hashlib.sha256(user_prompt.encode("utf-8")).hexdigest(), 16)
    return "YES" if h % 4 == 0 else "NO"


def _sanitize_doi(doi: str) -> str:
    return doi.replace("/", "_").replace("\\", "_")


def _cache_path(output_dir: Path, doi: str) -> Path:
    return output_dir / ".cache" / f"{_sanitize_doi(doi)}.json"


def _cache_load(output_dir: Path, doi: str) -> Verdict | None:
    path = _cache_path(output_dir, doi)
    if not path.exists():
        return None
    try:
        return Verdict.model_validate_json(path.read_text())
    except (ValidationError, json.JSONDecodeError):
        return None


def _cache_save(output_dir: Path, verdict: Verdict) -> None:
    path = _cache_path(output_dir, verdict.doi)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(verdict.model_dump_json())


T = TypeVar("T")


def _url_host(url: str) -> str:
    """Return the host:port component of ``url`` (for token-free error text)."""
    return urllib.parse.urlsplit(url).netloc


def _http_error_message(exc: urllib.error.HTTPError) -> str:
    """Build a clear, token-free message for a non-retryable HTTPError.

    410/401/403/404 (`_PERMANENT_HTTP_CODES`) get an explicit "won't retry"
    framing — 410 is how GitHub Models' 2026-07-30 retirement surfaces, and
    401/403/404 usually mean a bad `llm-api-key` or mistyped `api_base`.
    """
    host = _url_host(exc.url) if exc.url else "?"
    detail = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
    detail = detail.strip()[:200]
    if exc.code in _PERMANENT_HTTP_CODES:
        return (
            f"HTTP {exc.code} from {host}: provider endpoint or credential "
            f"appears invalid (not retrying). {detail}"
        ).strip()
    return f"HTTP {exc.code} from {host}: {detail}"


def _attempt(call: Callable[[], T]) -> tuple[T | None, int | None, str | None]:
    """Run ``call`` once.

    Return ``(result, None, None)`` on success, or ``(None, code, msg)`` on
    retryable failure. Non-retryable HTTPErrors raise.
    """
    try:
        return call(), None, None
    except urllib.error.HTTPError as exc:
        if exc.code not in RETRYABLE_HTTP_CODES:
            raise RuntimeError(_http_error_message(exc)) from exc
        return None, exc.code, f"HTTP {exc.code}"
    except (urllib.error.URLError, TimeoutError) as exc:
        return None, None, f"network error: {exc}"


def _with_retry(call: Callable[[], T], settings: Settings) -> T:
    """Run ``call``, retrying on retryable HTTP/URL/timeout errors."""
    last_code: int | None = None
    last_err: str | None = None
    for attempt in range(settings.retry_max_attempts):
        result, last_code, last_err = _attempt(call)
        if result is not None:
            return result
        if attempt + 1 < settings.retry_max_attempts:
            time.sleep(settings.retry_base_secs * (2 ** attempt))

    code_str = str(last_code) if last_code is not None else "network"
    raise RuntimeError(
        f"HTTP {code_str}: gave up after "
        f"{settings.retry_max_attempts} attempts ({last_err})"
    )


def _resolve_models_url(settings: Settings) -> str:
    """Return the chat-completions endpoint to POST to.

    `api_base` (an OpenAI-compatible base URL, no path) takes priority when
    set — the endpoint is `{api_base}/chat/completions`. Falls back to
    `models_url` (a whole endpoint URL, default GitHub Models) so existing
    `RXIV_EVAL_MODELS_URL` overrides keep working.
    """
    if settings.api_base:
        return f"{settings.api_base.rstrip('/')}/chat/completions"
    return settings.models_url


def _resolve_bearer_token(settings: Settings) -> str:
    """Return the bearer token for the LLM endpoint.

    `llm_api_key` takes priority when set (a provider-specific token, e.g.
    Cloudflare Workers AI); falls back to `GH_TOKEN`, which the feed-CSV
    `gh api` fetch always uses regardless of the LLM provider.
    """
    return settings.llm_api_key or os.environ["GH_TOKEN"]


def _parse_chat_completion(raw: bytes, url: str) -> str:
    """Parse a chat-completions response body and return the assistant text.

    Raises a clear, token-free `RuntimeError` naming the endpoint host on
    any shape a misconfigured or outage-mode provider might return — an
    empty body, non-JSON, or JSON missing `choices[0].message.content` —
    instead of letting a raw `JSONDecodeError`/`KeyError` escape and crash
    the whole run (#81, #82: this is exactly how GitHub Models' retirement
    brownout surfaced before the endpoint returned a hard 410).
    """
    host = _url_host(url)
    text = raw.decode("utf-8", errors="replace")
    if not text.strip():
        raise RuntimeError(
            f"Empty response body from {host} (endpoint retired or misconfigured?)"
        )
    try:
        body = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Non-JSON response from {host}: {text[:200]!r}") from exc
    try:
        return body["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        snippet = json.dumps(body)[:200]
        raise RuntimeError(f"Unexpected response shape from {host}: {snippet}") from exc


def _github_models_call(
    model: str, system_prompt: str, user_prompt: str, max_tokens: int, json_mode: bool = False
) -> str:
    settings = Settings()
    url = _resolve_models_url(settings)
    body: dict[str, Any] = {
        "model": model,
        "temperature": 0,
        "max_tokens": max_tokens,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    payload = json.dumps(body).encode("utf-8")
    raw = _urlopen_bytes(
        url,
        data=payload,
        headers={
            "Authorization": f"Bearer {_resolve_bearer_token(settings)}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    return _parse_chat_completion(raw, url)


def gh_models_rest(
    model: str, system_prompt: str, user_prompt: str, max_tokens: int, json_mode: bool = False
) -> str:
    """POST to GitHub Models REST and return the assistant message content.

    `json_mode=True` adds `response_format: {"type": "json_object"}` (#111).

    Retries 429/5xx and transient network errors with exponential backoff.
    Honors RXIV_EVAL_OFFLINE=1 to skip the network entirely (returns a stub).
    """
    settings = Settings()
    if settings.offline:
        return _with_retry(lambda: _stub_response(user_prompt), settings)
    return _with_retry(
        lambda: _github_models_call(model, system_prompt, user_prompt, max_tokens, json_mode),
        settings,
    )


def _extraction_call(settings: Settings, model: str, system_prompt: str, user_prompt: str) -> str:
    """One extraction call, in JSON mode when opted in (#111).

    A 400/422 means the provider rejects `response_format`; fall back to the
    plain call. Credential and other errors propagate unchanged.
    """
    if not settings.extraction_json_mode:
        return gh_models_rest(model, system_prompt, user_prompt, max_tokens=512)
    try:
        return gh_models_rest(model, system_prompt, user_prompt, max_tokens=512, json_mode=True)
    except RuntimeError as exc:
        if not str(exc).startswith(("HTTP 400", "HTTP 422")):
            raise
        print(f"WARN: JSON mode rejected, retrying without it: {exc}", file=sys.stderr)
        return gh_models_rest(model, system_prompt, user_prompt, max_tokens=512)


def _load_decide(decide_dir: Path) -> Callable[..., dict[str, dict[str, Any]]]:
    """Import `decide()` from a checkout of qte77/.github's `actions/decide/`.

    There is no PyPI package for the shared decision gate, so the caller
    checks out `qte77/.github` at a pinned SHA and this loads `decide.py`
    straight from disk (no `sys.path` mutation, no vendored copy to drift).
    """
    path = decide_dir / "decide.py"
    # Reason: `spec_from_file_location` happily builds a spec for a path that
    # does not exist — the raw FileNotFoundError only surfaces later, inside
    # `exec_module`. Checking existence up front turns a misconfigured
    # RXIV_EVAL_DECIDE_DIR into one clear, actionable message instead.
    if not path.is_file():
        raise SystemExit(f"Cannot load decide() from {path} (RXIV_EVAL_DECIDE_DIR misconfigured?)")
    spec = importlib.util.spec_from_file_location("rxiv_eval_decide", path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"Cannot load decide() from {path} (RXIV_EVAL_DECIDE_DIR misconfigured?)")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.decide


def _decide_verdict(
    decide_fn: Callable[..., dict[str, dict[str, Any]]],
    state: str,
    *,
    instructions: str,
    backend: str,
    model: str,
    hi: float,
    timeout: float,
) -> dict[str, Any]:
    """Ask decide() the relevance predicate for `state`; return its answer dict.

    `decide()` never raises for a backend/network failure (see its own
    docstring) — a failure surfaces as `{"band": "escalate", ...}`, which the
    caller treats the same as a low-confidence "review" band: fall back to
    the chat call.
    """
    question = {"name": "relevant", "type": "predicate", "instructions": instructions}
    return decide_fn(state, [question], backend=backend, model=model, hi=hi, timeout=timeout)[
        "relevant"
    ]


def _chat_verdict(paper: Paper, user_prompt: str, *, model: str, system_prompt: str) -> Verdict:
    """Classify `paper` via the chat YES/NO call; always `decided_by="chat"`."""
    raw = gh_models_rest(model, system_prompt, user_prompt, max_tokens=4)
    return Verdict(doi=paper.doi, relevant=raw.strip().upper().startswith("YES"), raw=raw)


def is_relevant(
    paper: Paper,
    abstract: str,
    *,
    model: str,
    system_prompt: str,
    output_dir: Path | None = None,
    decide_fn: Callable[..., dict[str, dict[str, Any]]] | None = None,
    decide_instructions: str = "",
) -> Verdict:
    """Classify `paper`, returning the full `Verdict` (value + provenance).

    When `decide_fn` is given, the relevance predicate is asked via the
    shared decide() gate first. Its "act" band (either tail — a confident NO
    is as actionable as a confident YES) is used directly, `decided_by`
    "decide". A "review"/"escalate" band, or no `decide_fn` at all, falls
    back to the existing chat YES/NO call, `decided_by` "chat".
    """
    settings = Settings()
    use_cache = output_dir is not None and not settings.no_cache
    if use_cache:
        cached = _cache_load(output_dir, paper.doi)  # type: ignore[arg-type]
        if cached is not None:
            return cached

    user_prompt = (
        f"Title: {paper.title}\n"
        f"Category: {paper.category}\n\n"
        f"Abstract: {abstract or '(unavailable)'}"
    )

    verdict: Verdict | None = None
    if decide_fn is not None:
        answer = _decide_verdict(
            decide_fn,
            user_prompt,
            instructions=decide_instructions,
            backend=settings.decide_backend,
            model=settings.decide_model,
            hi=settings.decide_hi,
            timeout=settings.decide_timeout_secs,
        )
        if answer["band"] == "act":
            verdict = Verdict(
                doi=paper.doi,
                relevant=bool(answer["value"]),
                raw=f"decide:{answer['value']}",
                decided_by=answer["source"],
                probability=answer["probability"],
            )

    if verdict is None:
        verdict = _chat_verdict(paper, user_prompt, model=model, system_prompt=system_prompt)

    if use_cache:
        _cache_save(output_dir, verdict)  # type: ignore[arg-type]

    return verdict


def _urlopen_bytes(
    url: str,
    *,
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
    method: str = "GET",
    timeout: int = 30,
) -> bytes:
    """Read the body of an HTTPS request (GET or POST).

    Single chokepoint for outbound HTTP so Bandit B310 is suppressed exactly
    once and callers cannot pass non-https URLs. POST callers supply `data`,
    `headers`, and `method="POST"`; GET callers leave those at defaults.
    """
    if not url.startswith("https://"):
        raise ValueError(f"refusing non-https URL: {url!r}")
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)  # noqa: S310
    # Bandit B310 / ruff S310: scheme is enforced above; both linters get the
    # same justification but read different suppression syntaxes.
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310  # noqa: S310
        return resp.read()


_JSON_FENCE_RE = re.compile(r"^\s*```[a-zA-Z]*\s*\n?(?P<body>.*?)\n?\s*```\s*$", re.DOTALL)


def _parse_extraction(raw: str) -> ExtractedFields:
    """Parse a model reply into fields; keep it under ``_raw`` when unparseable.

    Reason: chat models often wrap JSON in a ```json fence and put raw newlines
    inside strings; a strict parse then dropped every field (2026 W26 onwards).
    """
    m = _JSON_FENCE_RE.match(raw)
    try:
        data = json.loads(m.group("body") if m else raw, strict=False)
        if not isinstance(data, dict):
            raise ValueError("extraction reply is not a JSON object")
        return ExtractedFields.model_validate(data)
    except (ValueError, ValidationError):
        return ExtractedFields.model_validate({"_raw": raw})


_EXTRACTION_RETRY_NOTE = (
    "Your previous reply was not valid JSON. Reply with one valid JSON object only: "
    "quote every string value, escape quotes and backslashes, no prose or code fence."
)


def extract_fields(abstract: str, *, model: str, system_prompt: str) -> ExtractedFields:
    """Run the structured-extraction prompt and return parsed fields."""
    if not abstract:
        return ExtractedFields()
    settings = Settings()
    raw = _extraction_call(settings, model, system_prompt, abstract)
    fields = _parse_extraction(raw)
    if "_raw" not in fields.model_dump():
        return fields
    # Reason: about a third of W45 replies were near-JSON (an unquoted value,
    # a missing comma); one provider-neutral retry recovers most of them (#111).
    retry_prompt = f"{abstract}\n\n{_EXTRACTION_RETRY_NOTE}"
    try:
        raw = _extraction_call(settings, model, system_prompt, retry_prompt)
    except RuntimeError as exc:
        # Reason: the first reply was unparseable; keep it so the paper still
        # counts as a parse failure instead of an empty extraction.
        print(f"WARN: extraction retry failed: {exc}", file=sys.stderr)
        return fields
    return _parse_extraction(raw)


def write_workflow_outputs(
    output_dir: Path, *, relevant_count: int, artifact_name: str
) -> None:
    """Write `key=value` lines for the YAML caller to append to `$GITHUB_OUTPUT`.

    Centralizing the format here removes the inline-shell csv-count and
    artifact-name construction from `eval-papers.yaml`.
    """
    lines = [
        f"relevant_count={relevant_count}",
        f"artifact_name={artifact_name}",
    ]
    (output_dir / ".workflow_outputs").write_text("\n".join(lines) + "\n")


def append_step_summary(
    output_dir: Path, *, server: str, year: str, week: str
) -> None:
    """Mirror `summary.md` into `$GITHUB_STEP_SUMMARY` for inline rendering.

    No-op when the env var is unset or empty (i.e. outside GitHub Actions).
    Appends an artifact-name footer so the zip is discoverable from the
    rendered summary.
    """
    target = os.environ.get("GITHUB_STEP_SUMMARY")
    if not target:
        return
    summary_path = output_dir / "summary.md"
    body = summary_path.read_text() if summary_path.exists() else ""
    footer = f"\n---\n*Artifact: {_artifact_name(server, year, week)}*\n"
    with open(target, "a", encoding="utf-8") as f:
        f.write(body)
        f.write(footer)


def write_summary(
    output_dir: Path,
    *,
    server: str,
    year: str,
    week: str,
    topic: str,
    total: int,
    after_prefilter: int,
    relevant: list[Paper],
    call_failures: int = 0,
    after_keyword_filter: int | None = None,
    decide_enabled: bool = False,
    decide_count: int = 0,
    extractions: int = 0,
    parse_failures: int = 0,
) -> None:
    """Render the run's `summary.md` artifact.

    `call_failures` is the count of LLM calls that raised after retries
    exhausted; surfacing it is critical because a 100%-rate-limited week
    otherwise looks identical to a true-negative week (issue #6).

    `after_keyword_filter` is the survivor count after the optional
    `--max-llm-calls` keyword pre-filter (#7); surfaced only when the cap
    actually fired (i.e. differs from `after_prefilter`) so the audit trail
    explains why fewer papers reached the LLM than the category filter passed.

    `decide_count` is how many papers the decide() gate answered directly
    (an "act" band); surfaced only when `decide_enabled`, so a run's
    decide-vs-chat split is visible even when the count is 0 (every call
    landed in "review"/"escalate" and fell back to chat).
    """
    lines = [
        f"# rxiv eval — {server} {year}-W{week}",
        "",
        f"- Topic: **{topic}**",
        f"- Source rows: {total}",
        f"- After category/cap pre-filter: {after_prefilter}",
    ]
    if after_keyword_filter is not None and after_keyword_filter != after_prefilter:
        lines.append(f"- After keyword pre-filter: {after_keyword_filter}")
    lines.append(f"- Relevant (LLM YES): {len(relevant)}")
    llm_calls = after_prefilter if after_keyword_filter is None else after_keyword_filter
    if llm_calls > 0:
        pct = round(100 * call_failures / llm_calls)
        lines.append(f"- LLM call failures: {call_failures} / {llm_calls} ({pct} %)")
    if decide_enabled:
        lines.append(
            f"- Decided via decide(): {decide_count} / {llm_calls} "
            "(the rest fell back to the chat call)"
        )
    if extractions > 0:
        pct = round(100 * parse_failures / extractions)
        lines.append(f"- Extraction parse failures: {parse_failures} / {extractions} ({pct} %)")
    lines.extend(["", "## Relevant papers", ""])
    for p in relevant:
        lines.append(f"- [{p.title}]({_paper_url(server, p.doi)}) — *{p.category}*")
    (output_dir / "summary.md").write_text("\n".join(lines) + "\n")


_STOPWORDS = frozenset({
    "a", "an", "and", "or", "the", "of", "in", "on", "for", "to", "is",
    "are", "was", "with", "by", "from", "that", "this", "as", "if",
    "but", "not", "do", "does", "can", "could", "may", "using", "use",
})


def _topic_keywords(topic: str) -> set[str]:
    """Tokenize ``topic`` into content words for the keyword pre-filter.

    Drops stopwords and tokens shorter than 4 chars (e.g. "AMP", "LLM"
    would be lost — that's the trade for stdlib-only zero-dep tokenization,
    tracked as a follow-up in #63).
    """
    words = re.findall(r"[A-Za-z][A-Za-z0-9-]+", topic.lower())
    return {w for w in words if len(w) > 3 and w not in _STOPWORDS}


def _keyword_score(paper: Paper, vocab: set[str]) -> int:
    """Count distinct ``vocab`` tokens appearing in title + category + abstract.

    The abstract (CSV-supplied since v0.3.0) is the highest-signal field for
    relevance, so it carries the keyword-overlap ranking (#68).
    """
    text = f"{paper.title} {paper.category} {paper.abstract}".lower()
    return sum(1 for w in vocab if w in text)


def _keyword_prefilter(papers: list[Paper], topic: str, max_llm_calls: int) -> list[Paper]:
    """Cap ``papers`` to the top ``max_llm_calls`` by topic-keyword overlap.

    Ranks survivors on title+category+abstract overlap with the topic
    vocabulary and keeps the highest-scoring N, so a consumer can stay under
    a provider's daily LLM quota without picking the first N in CSV order
    (#7). No-op when the cap is 0 or already satisfied — preserving the
    pre-feature behavior for callers that leave ``max_llm_calls`` unset.
    """
    if not max_llm_calls or len(papers) <= max_llm_calls:
        return papers
    vocab = _topic_keywords(topic)
    ranked = sorted(papers, key=lambda p: _keyword_score(p, vocab), reverse=True)
    capped = ranked[:max_llm_calls]
    print(f"After keyword pre-filter (top {max_llm_calls}): {len(capped)}", file=sys.stderr)
    return capped


def _prefilter(papers: list[Paper], categories: str, max_papers: int) -> list[Paper]:
    if categories:
        allow = {c.strip().lower() for c in categories.split(",") if c.strip()}
        papers = [p for p in papers if p.category.lower() in allow]
        print(f"After category filter ({sorted(allow)}): {len(papers)}", file=sys.stderr)
    if max_papers and len(papers) > max_papers:
        papers = papers[:max_papers]
        print(f"Capped to first {max_papers}", file=sys.stderr)
    return papers


def _classify_logged(
    paper: Paper,
    index: int,
    total: int,
    *,
    model: str,
    relevance_prompt: str,
    output_dir: Path,
    decide_fn: Callable[..., dict[str, dict[str, Any]]] | None,
    decide_instructions: str,
) -> tuple[bool, bool, bool]:
    """Classify one paper and log the outcome.

    Returns `(keep, failed, decided_by_decide)`. `failed` is True iff the
    call raised `RuntimeError` after exhausting retries (`keep` is then
    False and does not mean "classified NO").
    """
    try:
        verdict = is_relevant(
            paper,
            paper.abstract,
            model=model,
            system_prompt=relevance_prompt,
            output_dir=output_dir,
            decide_fn=decide_fn,
            decide_instructions=decide_instructions,
        )
    except RuntimeError as exc:
        print(
            f"WARN: relevance call failed ({index}/{total}) for {paper.doi}: {exc}",
            file=sys.stderr,
        )
        return False, True, False
    marker = "YES" if verdict.relevant else "no "
    print(
        f"[{index}/{total}] {marker} {paper.doi} {paper.title[:80]} ({verdict.decided_by})",
        file=sys.stderr,
    )
    return verdict.relevant, False, verdict.decided_by != "chat"


def _run_relevance_pass(
    papers: list[Paper],
    *,
    model: str,
    relevance_prompt: str,
    output_dir: Path,
    decide_fn: Callable[..., dict[str, dict[str, Any]]] | None = None,
    decide_instructions: str = "",
) -> tuple[list[tuple[Paper, str]], int, int]:
    """Classify papers; return (relevant, call_failures, decide_count).

    `call_failures` counts papers whose `is_relevant` call raised
    `RuntimeError` after exhausting retries — needed so the pipeline can
    distinguish a true-negative week from a rate-limited week (issue #6).
    `decide_count` counts papers the decide() gate answered directly (an
    "act" band); 0 when `decide_fn` is None.
    """
    relevant: list[tuple[Paper, str]] = []
    call_failures = 0
    decide_count = 0
    total = len(papers)
    interval = Settings().llm_call_interval_secs
    for i, paper in enumerate(papers, 1):
        keep, failed, decided = _classify_logged(
            paper,
            i,
            total,
            model=model,
            relevance_prompt=relevance_prompt,
            output_dir=output_dir,
            decide_fn=decide_fn,
            decide_instructions=decide_instructions,
        )
        call_failures += int(failed)
        decide_count += int(decided)
        if keep:
            relevant.append((paper, paper.abstract))
        if i < total and interval > 0:
            time.sleep(interval)
    return relevant, call_failures, decide_count


def _run_extraction_pass(
    relevant: list[tuple[Paper, str]],
    *,
    server: str,
    model: str,
    output_dir: Path,
) -> tuple[int, int]:
    """Extract fields for each relevant paper; return (extractions, parse failures)."""
    default_prompt = DEFAULT_EXTRACTION_PROMPTS.get(
        server, DEFAULT_EXTRACTION_PROMPTS["biorxiv"]
    )
    extraction_prompt = os.environ.get("EXTRACTION_PROMPT") or default_prompt
    total = len(relevant)
    parse_failures = 0
    with (output_dir / "extracts.jsonl").open("w") as f:
        for i, (paper, abstract) in enumerate(relevant, 1):
            try:
                fields = extract_fields(abstract, model=model, system_prompt=extraction_prompt)
            except RuntimeError as exc:
                print(
                    f"WARN: extract failed ({i}/{total}) for {paper.doi}: {exc}",
                    file=sys.stderr,
                )
                fields = ExtractedFields()
            else:
                failed = "_raw" in fields.model_dump()
                parse_failures += failed
                status = "PARSE-FAILED" if failed else "OK"
                print(f"[{i}/{total}] extract {status} {paper.doi}", file=sys.stderr)
            record = {
                **paper.model_dump(),
                "extracted": fields.model_dump(),
            }
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    return total, parse_failures


def _warn_deprecated_env_vars() -> None:
    """One-release deprecation cycle for env vars removed in 0.3.0."""
    if os.environ.get("RXIV_EVAL_ARXIV_REQUEST_DELAY_SECS"):
        print(
            "WARN: RXIV_EVAL_ARXIV_REQUEST_DELAY_SECS is deprecated since v0.3.0 "
            "(abstracts are read from the producer CSV; no remote fetch). "
            "Remove from your environment; the next release drops the check.",
            file=sys.stderr,
        )


def _warn_if_decide_ignores_custom_prompt(
    decide_fn: Callable[..., dict[str, dict[str, Any]]] | None,
    relevance_prompt_override: str | None,
    decide_instructions_override: str | None,
) -> None:
    """Warn when decide() would judge papers by a different criterion than chat.

    A custom `RELEVANCE_PROMPT` (the `relevance_prompt_template` input) only
    changes the chat fallback's criterion — `DEFAULT_DECIDE_INSTRUCTIONS`
    does not derive from it. Without a matching `DECIDE_INSTRUCTIONS`
    override (the `decide_instructions` input), the decide() path would
    silently keep judging papers against this workflow's own default
    criterion, so the two paths could answer different questions for the
    same paper. `::warning::` surfaces as a GitHub Actions log annotation on
    either stdout or stderr.
    """
    if decide_fn is not None and relevance_prompt_override and not decide_instructions_override:
        print(
            "::warning::decide_enabled is set with a custom relevance_prompt_template "
            "but no decide_instructions override — the decide() path judges papers "
            "against this workflow's default criterion, not your custom prompt. Set "
            "the decide_instructions input (same {topic} template) to keep both paths "
            "consistent.",
            file=sys.stderr,
        )


def main() -> int:
    """Drive the full pipeline: fetch, prefilter, classify, enrich, write artifacts."""
    _warn_deprecated_env_vars()
    args = parse_args()
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    year, week = resolve_year_week(
        args.year, args.week, feed_repo=args.feed_repo, server=args.server
    )
    (output_dir / ".resolved_yw").write_text(f"{year} {week}\n")

    feed_csv = output_dir / "feed.csv"
    print(f"Fetching {args.feed_repo} -> data/{args.server}/{year}/{week}.csv", file=sys.stderr)
    fetch_feed(args.feed_repo, args.server, year, week, feed_csv)

    papers = load_papers(feed_csv, server=args.server)
    total = len(papers)
    print(f"Loaded {total} papers", file=sys.stderr)
    if total == 0:
        print(
            "FAIL: feed CSV has 0 rows (empty feed, wrong week, or a producer "
            "outage) — treating this as a broken run rather than a quiet "
            "true-negative week.",
            file=sys.stderr,
        )
        return 3

    papers = _prefilter(papers, args.categories, args.max_papers)
    after_prefilter = len(papers)

    papers = _keyword_prefilter(papers, args.topic, args.max_llm_calls)
    after_keyword_filter = len(papers)

    relevance_prompt_override = os.environ.get("RELEVANCE_PROMPT")
    relevance_prompt = (relevance_prompt_override or DEFAULT_RELEVANCE_PROMPT).format(
        topic=args.topic
    )
    decide_settings = Settings()
    decide_fn = (
        _load_decide(Path(decide_settings.decide_dir)) if decide_settings.decide_dir else None
    )
    decide_instructions_override = os.environ.get("DECIDE_INSTRUCTIONS")
    decide_instructions = (decide_instructions_override or DEFAULT_DECIDE_INSTRUCTIONS).format(
        topic=args.topic
    )
    _warn_if_decide_ignores_custom_prompt(
        decide_fn, relevance_prompt_override, decide_instructions_override
    )
    relevant, call_failures, decide_count = _run_relevance_pass(
        papers,
        model=args.model,
        relevance_prompt=relevance_prompt,
        output_dir=output_dir,
        decide_fn=decide_fn,
        decide_instructions=decide_instructions,
    )

    write_papers([p for p, _ in relevant], output_dir / "relevant.csv")

    extractions, parse_failures = 0, 0
    if args.enrich and relevant:
        extractions, parse_failures = _run_extraction_pass(
            relevant, server=args.server, model=args.model, output_dir=output_dir
        )

    write_summary(
        output_dir,
        server=args.server,
        year=year,
        week=week,
        topic=args.topic,
        total=total,
        after_prefilter=after_prefilter,
        relevant=[p for p, _ in relevant],
        call_failures=call_failures,
        after_keyword_filter=after_keyword_filter,
        decide_enabled=decide_fn is not None,
        decide_count=decide_count,
        extractions=extractions,
        parse_failures=parse_failures,
    )

    append_step_summary(output_dir, server=args.server, year=year, week=week)
    write_workflow_outputs(
        output_dir,
        relevant_count=len(relevant),
        artifact_name=_artifact_name(args.server, year, week),
    )

    print(f"Done. Relevant: {len(relevant)}/{after_prefilter}", file=sys.stderr)
    # Reason: measure against the calls actually sent (post keyword cap), not the
    # category count — 100/100 failed calls over 3065 papers once read as 3 % (W42).
    if after_keyword_filter > 0 and call_failures / after_keyword_filter > 0.5:
        print(
            f"FAIL: {call_failures}/{after_keyword_filter} LLM calls failed (>50%); "
            "treating run as broken rather than a true-negative week.",
            file=sys.stderr,
        )
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
