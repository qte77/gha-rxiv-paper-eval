# Design: reusable rxiv eval workflow

This repo ships two GitHub Actions reusable workflows that consumer repos
chain to turn the weekly preprint CSV produced by a sibling
[`gha-rxiv-feed-action`](https://github.com/qte77/gha-rxiv-feed-action)
producer into a topic-filtered, abstract-enriched feed, and (optionally) one
GitHub issue per relevant paper:

- `eval-papers.yaml` — runs the relevance/extraction pipeline and uploads
  `relevant.csv` + `extracts.jsonl` + `summary.md` as an artifact.
- `triage-to-issues.yaml` — downloads that artifact and opens one issue per
  row of `extracts.jsonl` via `scripts/triage_to_issues.py`. Caller grants
  `issues: write`; `eval_ref` must match the `uses: @<ref>` pin.

## User stories

- **As a research-group maintainer**, I want a weekly Issue per relevant
  preprint with title + DOI + extracted methods so I can triage the week's
  feed in five minutes without opening every PDF. Wiring this end-to-end
  is a two-line workflow_call to `triage-to-issues.yaml` (v0.2.4) — no
  bash/jq glue to maintain in the consumer repo.
- **As a multi-repo org owner**, I want a single tagged workflow my teams
  pin to, so a prompt or retry-policy change ships to every consumer by
  version bump (not by copying YAML). Both the eval and triage stages
  ship as reusable workflows pinned by the same `eval_ref`.
- **As an operator watching a long-running scheduled run**, I want to see
  `(i/N)` progress on every per-paper log line so a 50-minute rate-limited
  run is debuggable in real time (v0.2.2).
- **As a downstream pipeline**, I want a stable JSON-schema extraction
  (`summary` / `subjects` / `methods` / `key_findings` / `study_type`) per
  YES paper so a secondary LLM step or dashboard can consume it without
  parsing prose.
- **As a cron consumer**, I want the option to pass a PAT via
  `secrets.models-token` if I hit GitHub-Models quota limits, while the
  auto-provided `GITHUB_TOKEN` covers typical weekly batches without extra
  configuration (v0.2.2 restores the v0.1.x optional secret).
- **As a quota-limited consumer**, I want to cap the run to the top-N
  most-likely-relevant papers (`max_llm_calls`) so a busy week (100–500
  candidates) stays under my daily Models quota — picked by a free,
  deterministic keyword signal rather than the alphabetically-first N that
  `max_papers` would take.

## Pipeline

```text
producer CSV ─► fetch ─► category pre-filter ─► LLM YES/NO ─► LLM extract ─► artifact ─► triage (optional)
             gh api      (cheap, optional)      Models REST  Models REST    upload      gh issue create
```

1. **Fetch** the week's CSV from `data/<server>/<year>/<week>.csv` in the
   feed repo. Header check rejects producer CSVs older than
   `MIN_FEED_SCHEMA_VERSION` (the first feed-action release that ships
   inline abstracts) with a clear error — older outputs would silently
   ship empty-abstract verdicts.
2. **Category pre-filter (optional, free).** Drop rows whose `Category`
   isn't on the allowlist. Skips paying for LLM calls on obviously off-topic
   work.
3. **Cap (optional).** Two independent caps shrink the candidate set before the
   paid LLM step. `max_papers` truncates in CSV order (a cheap cost ceiling for
   prototyping). `max_llm_calls` instead ranks survivors by topic-keyword
   overlap on title+category+abstract and keeps only the top N — picking
   high-signal papers to stay under a provider's daily quota (#7) rather than
   the alphabetically-first N. Both are stdlib-only, deterministic, and free.
4. **Relevance filter.** `POST {api_base}/chat/completions` (an OpenAI-
   compatible endpoint; `api_base` defaults to GitHub Models' now-retired
   URL — see [`docs/llm-providers.md`](llm-providers.md)) with
   `temperature=0`, `max_tokens=4`, one paper at a time. The user message
   carries `Title`, `Category`, and `Abstract` (the abstract is sourced from
   the producer CSV's `Abstract` column — no per-paper remote fetch since
   v0.3.0). The system prompt is `DEFAULT_RELEVANCE_PROMPT` with `{topic}`
   substituted, or fully overridden via the `relevance_prompt_template` input.
   **Optional decide()-gated relevance** (`decide_enabled`): the same
   title/category/abstract state is first asked as a yes/no predicate
   through the shared `decide()` gate (`qte77/.github`'s
   `actions/decide/decide.py`, imported from a pinned-SHA checkout), using
   `DEFAULT_DECIDE_INSTRUCTIONS` (or the `decide_instructions` override) as
   the question — a *separate* criterion from `relevance_prompt_template`,
   which only changes the chat call's prompt. Setting one without the other
   means the two paths can judge the same paper by different criteria; the
   script logs a `::warning::` annotation when it detects that mismatch
   (custom `relevance_prompt_template`, no `decide_instructions`). An "act"
   band (either tail) is used directly and the chat call is skipped for
   that paper; "review"/"escalate" falls back to the chat call above.
   Each paper's cached `Verdict` records which path decided it
   (`decided_by`: `"chat"` or the decide() `source`) and, when decide()
   decided it, its `probability`; `summary.md` gets a
   `Decided via decide(): N / M` line. See `decide_backend` / `decide_model`
   / `decide_hi` in the inputs table.
5. **Enrichment (optional).** For each YES, run the extraction prompt against
   the same CSV-sourced abstract.
6. **Artifact upload.** `relevant.csv` + `extracts.jsonl` + `summary.md`.
7. **Triage (optional, separate reusable workflow).**
   `triage-to-issues.yaml` (v0.2.4) downloads the artifact and opens one
   GitHub issue per row of `extracts.jsonl` via
   `scripts/triage_to_issues.py` (`gh issue create`, list-form subprocess,
   no shell). Caller grants `issues: write` on the triage job and pins
   `eval_ref` to match the `uses: @<ref>` pin.

## Inputs / outputs

See [`.github/workflows/eval-papers.yaml`](../.github/workflows/eval-papers.yaml)
for the authoritative list. Highlights:

| Input | Default | Notes |
| --- | --- | --- |
| `topic` | required | Free-text. Substituted into the relevance system prompt. |
| `server` | `biorxiv` | `biorxiv`, `medrxiv`, or `arxiv`. |
| `year` / `week` | newest completed | UTC. Empty auto-discovers the newest week the feed has actually published for the server (resilient to its variable publish lag), skipping the in-progress ISO week, which the feed seeds as a header-only stub at week start. Override for backfills. |
| `categories` | "" | Comma-separated allowlist. See feed action's `docs/categories.md`. |
| `max_papers` | 0 | 0 = no cap. Truncates in CSV order. |
| `max_llm_calls` | 0 | 0 = no cap. Ranks survivors by topic-keyword overlap (title+category+abstract) and sends only the top N to the LLM — quota-friendly alternative to `max_papers` (#7). |
| `model` | `openai/gpt-4o-mini` | Model id in whatever form the `api_base` provider expects. GitHub Models (the default's origin) is retired — the default is a historical no-op unless `api_base` is also set. |
| `api_base` | "" | OpenAI-compatible base URL (no path); the script POSTs to `{api_base}/chat/completions`. Empty falls back to GitHub Models' retired endpoint. Pair with the `llm-api-key` secret. |
| `enrich` | `true` | Toggles the structured-extraction pass (operates on the CSV-supplied abstract). |
| `relevance_prompt_template` / `extraction_prompt` | "" | Override the defaults. `{topic}` is substituted into the relevance template. `relevance_prompt` is a deprecated alias (logs a warning; ignored when `relevance_prompt_template` is set). |
| `eval_repo` | `qte77/gha-rxiv-paper-eval` | Owner/repo hosting the reusable workflow's source. Fork users override. |
| `eval_ref` | **required** | Tag/branch/SHA matching the caller's `uses: @<ref>` pin. Reusable workflows cannot auto-derive this (see v0.2.1 changelog). |
| `decide_enabled` | `false` | Route the relevance predicate through the shared `decide()` gate before falling back to the chat call for its uncertain middle band and for escalations. Off by default — an existing caller sees no behavior change. |
| `decide_backend` | `clef` | `decide()` backend. Only `clef` (Cloudflare Workers AI decision models) is wired up today; this workflow sets `CF_WORKERS_AI_TOKEN`/`LLM_BASE_URL` for it from the same `llm-api-key`/`api_base` (or `llm-api-base`) values the chat fallback uses. |
| `decide_model` | `clef` | `decide()` model id for the clef backend: `clef-flash` (9B) or `clef` (27B). |
| `decide_hi` | `"0.75"` | Confidence threshold for the "act" band, as a string (avoids this repo's documented `number`-input coercion gotcha, #44). From a separate calibration run on 2026-11-10 (100 arXiv papers, agent-assigned labels, threshold picked in-sample with a ≤5% error rule on acted items) that used a stricter relevance criterion than this workflow's own default prompt — **not** calibrated against `decide_instructions`; tune it if a run's decide-vs-chat split looks off. |
| `decide_instructions` | `""` | Override decide()'s predicate instructions (`{topic}` template). Empty uses `DEFAULT_DECIDE_INSTRUCTIONS`, which does **not** track a custom `relevance_prompt_template` — set both together or the script logs a `::warning::` annotation. |

Outputs:

- `relevant_count` (string) — number of papers that passed the filter.
- `artifact_name` (string) — the artifact uploaded by the job, for downstream
  jobs to download.
- `summary.md` is also appended to `$GITHUB_STEP_SUMMARY` so per-week verdicts
  render inline on the run page without downloading the artifact.

Exit codes:

- `0` — normal completion (including zero relevant papers after the
  category/keyword filter — a legitimate true-negative week).
- `2` — more than 50% of LLM calls failed after retries exhausted. A rate-
  limited run that produces no real verdicts fails loudly rather than
  silently shipping a fabricated 0-hit result. See `summary.md`'s `LLM call
  failures: X / Y (Z %)` line for the rate.
- `3` — the producer CSV itself has 0 rows, *before* any category/keyword
  filtering. Likely an empty or not-yet-published feed week, or a fetch gone
  wrong — not a true negative, so it fails loudly instead of succeeding
  silently as an indistinguishable "0/0 relevant" week.

Environment knobs (`RXIV_EVAL_*`):

- `RETRY_MAX_ATTEMPTS` (default `5`), `RETRY_BASE_SECS` (default `4.0`) —
  exponential backoff for retryable HTTP codes (429, 500, 502, 503, 504).
- `LLM_CALL_INTERVAL_SECS` (default `1.5`) — steady-state gap between
  successive relevance calls. Per-call retry alone cannot rescue a burst that
  trips a per-minute rate ceiling; this throttle prevents the burst.
- `MODELS_URL` — override the whole chat-completions endpoint URL (default
  GitHub Models, retired 2026-07-30). Kept for backward compatibility;
  `API_BASE` (below) is preferred for new setups and takes priority when
  both are set.
- `API_BASE` *(since the GitHub Models migration, #81/#82)* — OpenAI-
  compatible base URL (no path); the script appends `/chat/completions`.
  Workflow input: `api_base`.
- `LLM_API_KEY` *(since the GitHub Models migration, #81/#82)* — bearer
  token for the LLM endpoint. Falls back to `GH_TOKEN` when unset (works
  only against GitHub Models' now-retired endpoint). Workflow secret:
  `llm-api-key`.
- `EXTRACTION_JSON_MODE` — `1` makes the extraction call send
  `response_format: json_object`; a 400/422 falls back to the plain call.
  Default off; not yet checked against Workers AI (#111).
- `OFFLINE` / `STUB_MODE` — stub the LLM in tests (`yes` / `no` / `hash` /
  `flaky`).
- `DECIDE_DIR` — directory holding a checkout of `qte77/.github`'s
  `actions/decide/` (the `decide.py` file is imported straight from disk;
  there's no PyPI package). Empty (default) disables the decide() gate
  entirely. Set by the workflow itself when `decide_enabled` is true —
  not something you set directly unless running the script standalone.
- `DECIDE_BACKEND` (default `clef`) / `DECIDE_MODEL` (default `clef`) /
  `DECIDE_HI` (default `0.75`) — passed through from the workflow inputs of
  the same name.
- `DECIDE_TIMEOUT_SECS` (default `30.0`) — per-call timeout for the
  decide() gate. Env-only; no workflow input (the chat fallback's own
  retry/backoff already covers transient failures).

Secrets:

- `llm-api-key` *(since the GitHub Models migration, #81/#82)* — bearer
  token for the OpenAI-compatible provider named by `api_base` (e.g. a
  Cloudflare Workers AI API token). Falls back to `models-token`/
  `GITHUB_TOKEN` when absent, which only works against GitHub Models' now-
  retired endpoint — set it for any live run against a real provider. Also
  feeds decide()'s `CF_WORKERS_AI_TOKEN` when `decide_enabled` is true and
  `decide_backend` is `clef`.
- `llm-api-base` — optional secret form of the `api_base` input, for callers
  who treat the OpenAI-compatible base URL itself as sensitive (it embeds a
  Cloudflare account id). Takes priority over the `api_base` input when
  both are set; also feeds decide()'s `LLM_BASE_URL`.
- `models-token` *(optional, since v0.2.2)* — fine-grained PAT covering the
  `gh api` feed-CSV fetch only (unrelated to the LLM provider since the
  migration). `GITHUB_TOKEN` with `permissions: contents: read` is
  sufficient for typical weekly batches against the public feed repo;
  supply a fine-grained PAT only if you observe quota-related HTTP 429s in
  practice.

## Determinism

- `temperature 0` on both passes for reproducibility week-over-week.
- Relevance prompt is constrained to a single token (`YES`/`NO`).
- Extraction prompt asks for a fixed JSON schema; non-JSON responses are
  preserved verbatim under `_raw` for triage rather than dropped.

## Servers and schema adapters

| Server | Producer CSV columns |
| --- | --- |
| `biorxiv`, `medrxiv` | `Date,ISOWeek,DOI,Version,Category,Title,Authors,Abstract` |
| `arxiv` | `Published,ISOWeek,Updated,ID,Version,Title,Categories,Authors,Abstract` (legacy) |
| `arxiv` | `Date,ISOWeek,Updated,DOI,Version,Title,Category,Authors,Abstract` (`Date` = first 10 chars of `Published`) |

Both shapes ship the `Abstract` inline as of `gha-rxiv-feed-action`
v0.2.2 (= `MIN_FEED_SCHEMA_VERSION`); the eval script reads it directly
from the row. Older producer outputs that lack the column are rejected at
`load_papers` with a `SystemExit` pointing the operator at the minimum
feed-action release.

The `ArxivCsvRow` pydantic adapter accepts both arxiv header sets above and maps
`Categories`/`Category` (semicolon-separated) to `Paper.category` via `to_paper()` and passes `Authors` + `Abstract`
through unchanged. Both Authors and Abstract default to `""` at the row
model layer so older pre-9-col fixtures still validate; the load-time
header check is what enforces the production minimum.

### Outbound HTTP chokepoint

The remaining outbound non-Models call is `gh api` for the feed-CSV
fetch. The chokepoint `_urlopen_bytes(url, timeout=30)` is still defined
for the Models REST POST and refuses non-`https://` schemes — single
Bandit B310 suppression site.

## Why a separate eval repo (vs. living in the feed repo)

- **Separation of concerns.** The feed action's job is to emit the CSV; eval
  policy (topic, categories, model) is per-consumer and changes more often
  than the producer.
- **Centralized prompt evolution.** Tweaks to the relevance/extraction prompt
  propagate to every consumer by tag.
- **Versioning.** Consumers pin the workflow's `uses:` ref to a tag, so the
  prompt contract is stable across runs until they explicitly bump.
  Callers MUST pass `eval_ref` matching the `uses: @<ref>` pin so the
  script version aligns with the workflow version (reusable workflows
  cannot auto-derive this — `github.workflow_ref` /
  `github.workflow_sha` resolve to the CALLER, see v0.2.1 changelog).

## Roadmap

### Shipped

- **GitHub Models quotas.** Inference is rate / token-limited per GitHub plan.
  0.2.0 adds steady-state throttling (`RXIV_EVAL_LLM_CALL_INTERVAL_SECS`) and
  exponential backoff on 429/5xx, plus a >50%-failure-rate hard exit so
  rate-limited runs are visible. 0.2.2 restores the optional `models-token`
  PAT pass-through so cron consumers can step around `GITHUB_TOKEN`'s tiny
  shared org quota.
- **In-run observability.** 0.2.2 surfaces `(i/N)` progress on every
  per-paper log line (success + failure, relevance + extraction passes), so
  long rate-limited runs are debuggable from the streaming log.
- **DOI cache.** A keyed per-DOI verdict cache lives under
  `<output-dir>/.cache/` (`Verdict` JSON per sanitized DOI). Disable via
  `RXIV_EVAL_NO_CACHE=1`. Same paper across two weeks pays once.
- **Triage as a reusable workflow.** 0.2.4 promotes the inline
  bash/jq/`gh issue create` triage loop (previously copy-pasted by
  consumers from the README example) into a second reusable workflow,
  `triage-to-issues.yaml`, backed by `scripts/triage_to_issues.py`.
  Consumers chain it after the eval job with a two-line `uses:`. Same
  `eval_ref` pinning constraint as `eval-papers.yaml`.
- **Abstract sourced from producer CSV.** 0.3.0 drops the per-paper
  arxiv Atom XML + biorxiv JSON abstract fetches (and the `defusedxml`
  runtime dep) in favour of reading the `Abstract` column emitted by
  `gha-rxiv-feed-action` v0.2.2+. Eliminates the 3s × N polite-delay
  tax on arxiv runs and removes two retry-prone HTTP code paths.
  `load_papers` enforces `MIN_FEED_SCHEMA_VERSION` so a stale producer
  pin fails loudly instead of shipping empty-abstract verdicts.
- **Keyword pre-filter to cap LLM calls** (#7). `max_llm_calls` ranks the
  post-category candidate set by topic-keyword overlap on
  title+category+abstract and sends only the top N to the LLM, so a consumer
  can stay under a provider's daily quota without picking the first N in CSV
  order. Stdlib-only, deterministic, free; `0` = no cap (unchanged behavior).
- **OpenAI-compatible provider migration** (#81, #82). GitHub Models was
  fully retired 2026-07-30; every live run hit the dead endpoint (HTTP 410,
  or a `JSONDecodeError` on an empty brownout body). New `api_base` input +
  `llm-api-key` secret point the eval at any OpenAI-compatible provider
  (Cloudflare Workers AI, OpenRouter, Cerebras — see the README's `Auth`
  section); `models_url`/`models-token` remain for backward compatibility.
  410/401/403/404 now fail fast with a clear, token-free message instead of
  retrying or crashing on a malformed body. `permissions: models: read`
  dropped from the reusable workflow (dead weight).
- **decide()-gated relevance (`decide_enabled`).** The relevance predicate
  can route through the shared `decide()` gate (`qte77/.github`'s
  `actions/decide/`) first, falling back to the existing chat call for its
  "review"/"escalate" band; off by default. `is_relevant` now returns the
  full `Verdict` (value + `decided_by` + `probability`) instead of a bare
  bool; `_run_relevance_pass` reports a decide-vs-chat split in
  `summary.md`. New workflow inputs `decide_backend` / `decide_model` /
  `decide_hi` / `decide_instructions` and secret `llm-api-base` (a secret-
  channel alternative to the `api_base` input, since reusable-workflow
  `with:` blocks cannot read the `secrets` context — only `secrets:` can).
  `decide_instructions` (empty by default, so the default criterion keeps
  applying) exists because a custom `relevance_prompt_template` only
  changes the chat path — without a matching override the decide() path
  would silently keep judging by this workflow's own default criterion;
  the script logs a `::warning::` annotation when it detects that
  combination.
- **Empty-feed detection.** A feed CSV with 0 rows (before any
  category/keyword filtering) now exits 3 instead of silently succeeding
  as an indistinguishable "0/0 relevant" week — previously conflated with a
  legitimate true-negative week where the *filter*, not the feed, produced
  zero survivors.
- **`eval-papers-dispatch.yaml`'s self-test pointed at Cloudflare Workers
  AI.** It still defaulted to a GitHub Models id with no `api_base` set, so
  every scheduled/manual run since the 2026-07-30 retirement hit the dead
  endpoint. Now matches the `api_base`/`llm-api-key` (+ `llm-api-base`)
  pattern the rest of this doc recommends, reading `CF_WORKERS_AI_TOKEN` /
  `LLM_BASE_URL` repo secrets. `permissions: models: read` dropped here too.

### Open

- **Short-acronym keyword matching** (#63). The `_topic_keywords` tokenizer
  drops tokens ≤ 3 chars, so domain acronyms (AMP, RNA, LLM) named in the
  topic don't count toward the overlap score. Deferred until a real weekly
  run misranks on a dropped acronym.
- **Custom extraction schemas per consumer.** Today the schema is hardcoded
  in `DEFAULT_EXTRACTION_PROMPT`. If schemas diverge a lot, externalize the
  prompt into a per-consumer file the workflow path-inputs.
- **Cross-consumer DOI cache.** The current cache is per-output-dir.
  Sharing a verdict cache across consumer repos (same DOI evaluated by
  multiple downstream orgs) would need a network-addressable store
  (artifact-as-cache, gist, or repo-pinned JSON).

## Local smoke test

```bash
GH_TOKEN=$(gh auth token) uv run python scripts/eval_papers.py \
  --feed-repo <owner>/gha-rxiv-feed-action \
  --server biorxiv \
  --topic "<your topic>" \
  --categories "<your categories>" \
  --max-papers 5 \
  --enrich \
  --output-dir /tmp/rxiv-eval
```

Outputs land in `/tmp/rxiv-eval/`. The script POSTs directly to an OpenAI-
compatible chat-completions endpoint (`api_base`, or the retired GitHub
Models URL by default); no `gh` extension is required.
