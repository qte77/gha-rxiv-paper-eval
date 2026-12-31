# Changelog

Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/); commits
follow [Conventional Commits](https://www.conventionalcommits.org/). Section
entries are PR-scoped.

## [Unreleased]

### Added

- `.github/workflows/ci.yaml`: CI runs `uv lock --check`, so a PR
  whose `uv.lock` no longer matches `pyproject.toml` fails (qte77/.github#37)

### Changed

- `.claude/settings.json` no longer sets `CLAUDE_AUTOCOMPACT_PCT_OVERRIDE`:
  with the user-level `CLAUDE_CODE_AUTO_COMPACT_WINDOW=200000` it made
  compaction fire at about 100K tokens
- `.github/dependabot.yml`: version updates once a month instead of once a week, one PR per ecosystem, major versions included

### Fixed

- `.claude/settings.json` names the plugin marketplace `qte77-claude-code-plugins`, the `name` in
  qte77/claude-code-plugins' `marketplace.json`. The old name `qte77-claude-code-utils` no longer
  resolves on a fresh machine, so its 5 plugins did not install
- `Makefile`: recipes run with `.SHELLFLAGS := -ec`. Under `.ONESHELL` make checked only a recipe's
  last command, so a failure earlier in a recipe went unnoticed; now the first failing command stops
  the recipe (qte77/qte77#262)

### Security

- `relevant.csv`: cells that start with `=`, `+`, `-`, `@` (or their full-width forms), a tab, a carriage
  return or a line feed get a leading `'`,
  so a title, author list or abstract from preprint metadata can't run as a spreadsheet formula when the
  artifact is opened (code scanning alert 1, CWE-1236). `feed.csv` is the producer's file and is unchanged.

## [0.8.1] - 2026-12-12

### Security

- Dev dependency `bump-my-version` installs only on Python 3.11+, so the lock takes wcmatch 13.0 (Dependabot alert 9, fixed in 11.2, which needs Python 3.11) and bracex 3.2.4. The package itself still supports Python 3.10. This also clears the failing Dependabot security update job.

## [0.8.0] - 2026-12-06

### Added

- `RXIV_EVAL_EXTRACTION_JSON_MODE=1` (default off): the extraction call sends `response_format: {"type": "json_object"}`; a 400/422 falls back to the plain call. The YES/NO relevance call never uses it (#111, leaves #111 open: not yet checked against Workers AI)
- `ArxivCsvRow` accepts the renamed arxiv producer headers (`Date`, `DOI`, `Category`) as well as the legacy ones (`Published`, `ID`, `Categories`), so the eval keeps working across the gha-rxiv-feed-action header rename (qte77/gha-rxiv-feed-action#107)
- Licensed under Apache-2.0: `LICENSE`, the `license` field in `pyproject.toml`, and a README badge and section.

### Changed

- The `eval-papers.yaml` checkout of qte77/.github (for `decide.py`) moves from v0.1.2 to the v0.1.3 tag commit; `decide.py` is the same in both tags, so this is for consistency only
- Re-pinned the qte77/.github reusable workflows (`bump-version.yml`, `publish-release.yml`, `tag-release.yml`) from v0.1.2 to the v0.1.3 tag commit: the bump fails when the base branch moved after its checkout (qte77/.github#82), and Release notes drop a trailing `---` separator (qte77/.github#84)
- `bump-my-version.yaml` is now a thin caller of the `qte77/.github` reusable `bump-version.yml`, pinned to `v0.1.2` in tag form (#79). The CHANGELOG `[Unreleased]` promotion moved from an inline `awk` step into `[tool.bumpversion]` in `pyproject.toml`; the bump PR keeps its `feat(release): vX.Y.Z` title, and its commit is now signed through the API.

### Fixed

- Week auto-discovery skips the in-progress ISO week. The feed seeds that week as a header-only CSV at week start, so the scheduled Tuesday run picked the stub and failed the 0-row guard (run 45361682209). Discovery now takes the newest published week before the current one, and falls back to the previous year only when `year` is empty. A stub for a completed week is still picked, so a feed outage still fails the run. An explicit `week` is unchanged.

## [0.7.1] - 2026-11-22

### Fixed

- Extraction: when the retry call itself fails, the first unparseable reply is kept, so the paper still counts in "Extraction parse failures" instead of becoming an empty extraction.

## [0.7.0] - 2026-11-22

### Added

- Extraction: one retry when a model reply is not valid JSON, asking for a single valid JSON object; `summary.md` gains "Extraction parse failures: N / M" so the yield is visible without the job log (#111). JSON mode (`response_format`) is left for an endpoint test first.

### Changed

- Claude Code `.claude/settings.json` sets `BASH_MAX_OUTPUT_LENGTH` to `15000` and
  `CLAUDE_AUTOCOMPACT_PCT_OVERRIDE` to `50` ([docs](https://code.claude.com/docs/en/env-vars))
- Release workflows (`publish-release`, `tag-release`) pinned to `qte77/.github` v0.1.1 in tag form
  (`@b4674e37…  # v0.1.1`) so Dependabot can follow qte77/.github releases (qte77/.github#44 pilot);
  the called workflow files are byte-identical to the previous pin.
- `eval-papers.yaml`: the qte77/.github checkout for the decision gate moved from `43ad1211` (main 2026-11-10)
  to the v0.1.2 release commit `aeef158f`; `actions/decide/decide.py` is byte-identical at both, and the stale
  "that repo has no tags" comment is replaced.

## [0.6.1] - 2026-11-15

### Fixed

- **Extraction replies in a ```json fence were dropped.** `extract_fields()` parsed strictly, so a
  reply wrapped in a code fence (or with a raw newline inside a string) failed, landed in `_raw`
  with empty fields, and was still logged `extract OK`. It now strips the fence and parses with
  `strict=False`; a reply that still fails is logged `extract PARSE-FAILED`. In ai-agents-research
  this affected 1,342 of 1,946 stored records since 2026 W26.

### Added

- CodeQL workflow (`.github/workflows/codeql.yaml`) scanning `python`, `actions` on every
  push, weekly and on demand; actions pinned to full commit SHAs.

### Added
- **`.github/dependabot.yml`.** Weekly `github-actions` and `uv` updates, each grouped into
  `*-security-updates` and `*-version-updates` (minor/patch only, so majors stay as separate PRs).

### Changed
- Release workflows re-pinned to `qte77/.github@a32769a` (main 2026-11-12, qte77/.github#64);
  compatibility checked, no breaking input/output changes.

## [0.6.0] - 2026-11-11

### Added
- **`Paper.id` / `Verdict.id` read-only aliases for `.doi` (#39).** arxiv ids
  are not DOIs, so code can use the neutral `.id`; `doi` stays the canonical
  field, so CSV columns, `extracts.jsonl` keys and cache payloads are unchanged.
- **Optional decide()-gated relevance.** New workflow inputs `decide_enabled`
  (default `false`), `decide_backend` (default `clef`), `decide_model`
  (default `clef`), `decide_hi` (default `"0.75"`, a string),
  `decide_instructions` (default `""`) and secret `llm-api-base` (a
  secret-channel alternative to the `api_base` input — reusable-workflow
  `with:` blocks cannot read the `secrets` context, only `secrets:` can).
  When enabled, the relevance predicate is asked via the shared `decide()`
  gate (`qte77/.github`'s `actions/decide/`, checked out at a pinned SHA)
  first; an "act" band is used directly, "review"/"escalate" falls back to
  the existing chat call. `is_relevant` now returns the full `Verdict`
  (value + `decided_by` + `probability`) instead of a bare bool; `Verdict`
  gains `decided_by`/`probability` fields (both optional, backward-
  compatible with existing `.cache/*.json` files); `summary.md` gets a
  `Decided via decide(): N / M` line when enabled. `decide_instructions`
  (a `{topic}` template, `DECIDE_INSTRUCTIONS` env var) is a *separate*
  criterion from `relevance_prompt_template` — the decide() path doesn't
  derive its question from a custom chat prompt, so setting the latter
  without the former now logs a `::warning::` annotation
  (`_warn_if_decide_ignores_custom_prompt`). New env vars
  `RXIV_EVAL_DECIDE_DIR` / `_BACKEND` / `_MODEL` / `_HI` /
  `_TIMEOUT_SECS`; new helpers `_load_decide`, `_decide_verdict`,
  `_chat_verdict`, `_classify_logged`,
  `_warn_if_decide_ignores_custom_prompt`; `DEFAULT_DECIDE_INSTRUCTIONS`
  constant. See `docs/usage.md`'s "Decision-gated relevance" section and
  `docs/design.md`'s calibration caveat.

### Changed
- **README follows the qte77 doc-structure canon (#70).** Hero, badges
  (Version, CodeFactor, CI), What, How, Why, Refs. Local runs, the caller and
  triage YAML, the dispatch CLI and provider auth moved to `docs/usage.md`
  (now bumped by `bump-my-version`). License section/badge pending a licence
  choice.
- **`relevance_prompt` input renamed to `relevance_prompt_template` (#64).** The
  value has always been a `{topic}` template, not the final prompt. The old
  name still works as a deprecated alias: it logs a workflow warning and is
  ignored when `relevance_prompt_template` is set.
- **`tag-release` and `publish-release` call the shared `qte77/.github`
  reusable workflows (#79).** Same behaviour (annotated `vX.Y.Z` tag on a
  version change; Release notes from the CHANGELOG block; never overwrite).
  `bump-my-version.yaml` stays local: the shared bump only rolls the changelog
  via scriv fragments, and this repo promotes `[Unreleased]` by hand.

### Fixed
- **`eval-papers.yaml` no longer passes `--max-llm-calls 0` unconditionally
  (#80).** The flag is only added when `max_llm_calls` is non-zero (0 is the
  script's own "no cap" default), so callers whose `eval_ref` predates the
  flag no longer exit 2 on `unrecognized arguments`.
- **A feed CSV with 0 rows now fails the job (exit 3) instead of succeeding
  silently as "0/0 relevant".** Previously indistinguishable in `summary.md`
  from a legitimate true-negative week where the category/keyword *filter*
  (not the feed itself) produced zero survivors — that case is unchanged
  and still exits 0.
- **`eval-papers-dispatch.yaml`'s self-test pointed at Cloudflare Workers
  AI.** It still defaulted to a GitHub Models model id with no `api_base`
  set, so every scheduled/manual run since GitHub Models' 2026-07-30
  retirement hit the dead endpoint. Now reads `CF_WORKERS_AI_TOKEN` /
  `LLM_BASE_URL` repo secrets, matching the pattern this repo recommends to
  consumers; `permissions: models: read` dropped (dead weight, same as the
  reusable workflow in v0.5.0).

## [0.5.1] - 2026-10-24

### Fixed
- **A run where every relevance call fails now fails the job.** The >50 %
  failure-rate check (#6) divided by the category-filtered paper count, not by
  the calls actually made after the `max_llm_calls` keyword cap, so a weekly
  arXiv run with 3,065 papers and all 100 capped calls failing on HTTP 401
  read as 3 % and exited 0 (no triage PR, green check). The exit check and the
  `summary.md` "LLM call failures" line now use the post-cap call count.

## [0.5.0] - 2026-10-04

### Added
- **OpenAI-compatible provider migration (`api_base` / `llm-api-key`).**
  GitHub Models was fully retired 2026-07-30; every live eval run hit the
  dead endpoint (HTTP 410, or a raw `JSONDecodeError` on an empty brownout
  body). New workflow input `api_base` (OpenAI-compatible base URL; the
  script appends `/chat/completions`) and secret `llm-api-key` (bearer
  token, falls back to `GITHUB_TOKEN`/`models-token`) let consumers point
  at Cloudflare Workers AI, OpenRouter, Cerebras, or any other OpenAI-
  compatible provider. `RXIV_EVAL_MODELS_URL` / `models-token` remain for
  backward compatibility; `api_base` takes priority when set. New
  `Settings` fields `api_base`/`llm_api_key`, helpers
  `_resolve_models_url`/`_resolve_bearer_token`. Closes #81.

### Fixed
- **Clear errors instead of a raw `JSONDecodeError`/`KeyError` crash.** An
  empty or non-JSON response body, or a response missing
  `choices[0].message.content`, now raises a `RuntimeError` naming the
  endpoint host and a body snippet (never the bearer token) via the new
  `_parse_chat_completion` helper — the pre-fix symptom on GitHub Models'
  retirement brownout. HTTP 410/401/403/404 get an explicit "not retrying,
  endpoint or credential invalid" message via the new `_http_error_message`
  helper (extracted from `_attempt` to keep it under the complexity gate);
  429/5xx retry behavior is unchanged. Closes #82.

### Docs
- `README.md`'s minimum-viable caller + `Auth` section now show a
  Cloudflare Workers AI example and drop the now-inert
  `permissions: models: read`. `docs/design.md`'s inputs table, environment
  knobs, secrets, and roadmap updated for the new provider contract.
  `docs/llm-providers.md` marked superseded by #81 (preserved as historical
  comparison research). `models-token`'s description corrected: it covers
  the `gh api` feed-CSV fetch only, not the LLM provider.
- Dropped `permissions: models: read` from `eval-papers.yaml` (dead weight
  per the owner's #81 decision).

## [0.4.0] - 2026-06-27

### Added
- **Keyword pre-filter to cap LLM calls (`max_llm_calls`).** New workflow input
  / `--max-llm-calls` CLI flag. After the category/`max_papers` filter, ranks
  surviving papers by topic-keyword overlap and sends only the top N to the
  LLM, so a consumer can stay under a provider's daily quota without picking
  the first N in CSV order. Stdlib-only, deterministic, free; `0` = no cap
  (unchanged behavior). Scoring reads `title + category + abstract` — the
  abstract is the highest-signal field and is CSV-supplied since v0.3.0 (#68).
  Surfaced through both `eval-papers.yaml` and the dispatch wrapper, plus an
  `- After keyword pre-filter: N` line in `summary.md` when the cap fires.
  Closes #7. New helpers `_topic_keywords`, `_keyword_score`, `_keyword_prefilter`.
- **CI release automation.** Three workflows modeled on the sibling `paperverse`
  repo: `bump-my-version` (dispatch a semver bump → opens a release PR),
  `tag-release` (auto-creates the annotated `vX.Y.Z` tag when the bump lands on
  main), and `publish-release` (cuts the GitHub Release from the CHANGELOG
  section). Backed by a `[tool.bumpversion]` config + `bump-my-version` dev dep.
  Closes the gap where v0.2.3–v0.3.0 were changelogged but never tagged/released.

### Fixed
- **Weekly 404 on empty `week`/`year` inputs.** When `week`/`year` are empty,
  the eval now **auto-discovers the newest week the feed has actually
  published** (lists `data/<server>/` via `gh api` and takes the max year/week)
  instead of computing a date-derived default. The feed's publish cadence lags
  the calendar by a variable amount — observed 2 ISO weeks for biorxiv on
  2026-06-27 (feed had W24 while the calendar was W26) — so both the old
  current-week default *and* a naive last-completed (N-1) default 404 before
  any LLM call. Auto-discovery is resilient to any lag and independent of the
  week-start (Mon/Sun) convention. Explicit `week`/`year` still override. New
  helpers `_gh_api_json`, `_max_numeric_entry`, `_discover_latest_week`.
  Closes #69, #61; unblocks the weekly self-test (#14).
- **Dev tools downloaded on every consumer run.** The eval step ran the script
  via `uv run python …`, which re-syncs and pulls the PEP 735 `dev` group
  (`ruff`, `complexipy`, `pytest` + transitives, ~14 MiB) despite `make setup`
  using `uv sync --no-dev`. Pinned the invocation to `uv run --no-dev …` so the
  runtime environment stays runtime-only. Closes #60.

### Docs
- Surfaced `max_llm_calls` / `MAX_LLM_CALLS` across the discoverability
  surfaces: `examples/consumer-eval.yaml`, `examples/consumer-eval-vars.yaml`,
  the `Makefile` `smoke` recipe, `README.md` inputs, and `docs/design.md`
  (pipeline cap step, inputs table, roadmap). #63 (short-acronym matching)
  recorded as the deferred follow-up. Resolves #65.
- Input descriptions (`eval-papers.yaml`, `eval-papers-dispatch.yaml`),
  `README.md`, `docs/design.md`, and both `examples/consumer-eval*.yaml`
  document the empty-`week`/`year` default as the newest published feed week.

## [0.3.0] - 2026-05-31

### Deprecated
- `RXIV_EVAL_ARXIV_REQUEST_DELAY_SECS` env var. Setting it in this release
  emits a `WARN:` line on stderr and is otherwise a no-op (there's no
  remote arxiv fetch left to delay). The check is removed in the next
  release; a one-release deprecation cycle so operators see a hint
  instead of silent ignore.

### Removed
- **Per-paper abstract fetch.** `scripts/eval_papers.py` no longer fetches
  abstracts at runtime — neither the arxiv Atom XML endpoint
  (`export.arxiv.org/api/query`) nor the bio/med JSON endpoint
  (`api.biorxiv.org/details/...`). Abstracts are read directly from the
  producer CSV's new `Abstract` column. Dropped functions:
  `fetch_abstract`, `_fetch_arxiv_abstract`, `_fetch_rxiv_abstract`.
  Removes the 3s × N polite-delay tax on arxiv runs.
- `defusedxml` runtime dependency. Atom XML parsing is gone, so the
  bandit-B314 mitigation has nothing to mitigate. Net dep count: -1.
- `Settings.arxiv_request_delay_secs` and the `RXIV_EVAL_ARXIV_REQUEST_DELAY_SECS`
  env var. Nothing reads either anymore.
- The `--categories` no-op guard for `--server=arxiv` in `main()`. The
  producer's 9-col arxiv schema now ships `Categories`, so the prefilter
  works for all three servers — no need to warn-and-reset.
- `_run_relevance_pass` lost its `server` parameter (only used to dispatch
  fetch_abstract, which is gone).

### Added
- `MIN_FEED_SCHEMA_VERSION = "0.2.2"` constant + `_assert_min_feed_schema`
  header check in `load_papers`. Producer CSVs that lack the `Abstract`
  column now raise `SystemExit` with a clear message pointing the
  operator at the minimum `gha-rxiv-feed-action` release — instead of
  silently shipping empty-abstract verdicts.
- `Paper.abstract` and `ArxivCsvRow.abstract` / `ArxivCsvRow.authors`
  fields (all default to `""` at the model layer; the load-time header
  check enforces presence on real producer CSVs).

### Changed
- `write_papers` canonical column order now includes `Abstract` as the
  trailing column on the bio/med relevant.csv output.
- `extracts.jsonl` records drop the redundant top-level `"abstract"` key
  (paper.model_dump() now contains it via `Paper.abstract`); existing
  consumers reading `record["abstract"]` see no schema change.

### Docs
- `docs/design.md`: pipeline diagram drops the `abstract fetch` stage;
  step 4 reframed as "abstract (CSV-sourced)"; Roadmap "Shipped" gains
  the abstract-in-CSV refactor; the dedicated `defusedxml` rationale
  section is gone; schema table notes both servers ship `Abstract` inline.

## [0.2.4] - 2026-05-31

### Added
- `.github/workflows/triage-to-issues.yaml` — second reusable workflow
  (`workflow_call`) that downloads an eval artifact and opens one GitHub
  issue per row of `extracts.jsonl`. Replaces the inline bash triage
  snippet that consumers were previously expected to copy from
  `README.md` / `examples/consumer-eval.yaml`. Caller grants
  `issues: write` on the triage job; `eval_ref` must match the
  `uses: @<ref>` pin (same constraint as `eval-papers.yaml`).
- `scripts/triage_to_issues.py` — stdlib-only Python driver invoked by
  the new workflow; runnable standalone for local smoke tests against any
  `extracts.jsonl`. Tolerates blank and malformed JSONL lines (warns,
  skips). Auth delegated to `gh` CLI on PATH (uses `GH_TOKEN`).
- `tests/test_triage_to_issues.py` — unit tests for the triage driver
  (title/body composition, malformed-row handling, CLI plumbing).

### Changed
- `examples/consumer-eval.yaml` and `README.md` triage section: replaced
  the inline `while … jq … gh issue create` bash loop with a call to the
  new `triage-to-issues.yaml` reusable workflow. Consumers no longer
  maintain their own triage shell.

### Docs
- `scripts/eval_papers.py:160-161`: `ArxivCsvRow` docstring no longer
  claims "no Authors column" — the 9-col producer schema includes it.

## [0.2.3] - 2026-05-31

### Changed
- `eval-papers.yaml` `secrets.models-token` description and `GH_TOKEN` env
  comment toned down: removed "single-digit-per-day org-wide" and "50-paper
  runs return HTTP 429" claims. PAT is now described as an optional override
  for when quota issues are actually observed. No behavior change.

### Docs
- `docs/design.md`: producer schema updated for both arxiv (9-col with
  `Categories,Authors,Abstract`) and bio/med (8-col with `Authors,Abstract`).
  Prose clarifies that `ArxivCsvRow` already tolerates the new columns and
  that the `--categories` no-op guard is now removable (Categories are
  present in the producer CSV) but not yet removed — tracked as follow-up.
- `docs/design.md`: FIXME status updated to "ready" and scope broadened —
  the Abstract column the FIXME was waiting for is now emitted by the
  producer on all three servers; both per-paper abstract fetches (Atom XML
  for arxiv, JSON for bio/med) remain active until the follow-up refactor
  lands.
- `docs/design.md`: MODELS_TOKEN / PAT framing toned down in "User stories"
  and "Secrets" sections to match README Auth section (PAT is optional
  override, not a requirement for non-trivial batches).
- `docs/design.md`: local smoke test command updated to
  `uv run python scripts/eval_papers.py` (matches README:66; avoids
  missing-dep crashes for new contributors).
- `eval-papers-dispatch.yaml`: fixed stale comment (lines 8-11) that claimed
  the reusable workflow auto-derives repo + ref from
  `github.workflow_ref`/`github.workflow_sha` — this was reverted in v0.2.1;
  the wrapper now explicitly passes `eval_repo`/`eval_ref`.

### Docs (carried from [Unreleased])
- Added `examples/consumer-eval-vars.yaml` showing how to wire `topic` /
  `categories` / `model` / `max_papers` from GitHub Actions repository or
  organization variables instead of hardcoding. Covers the `fromJSON(...)`
  workaround for `max_papers` (typed `number`, but `vars.*` is always
  string) and the per-repo vs org-vars trade-off. README links to it.

## [0.2.2] - 2026-05-24

### Fixed
- **Regression from v0.2.0**: restore optional `models-token` secret on
  `eval-papers.yaml` (`workflow_call.secrets`). v0.2.0 dropped the v0.1.x
  block and hardcoded `GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}` on the
  assumption that the auto-provided token has enough Models REST quota.
  It does not — the shared org-wide quota is single-digit-per-day and
  any non-trivial weekly batch returns HTTP 429 for every call (a 50-paper
  run on a consumer repo failed 50/50 calls and tripped the >50% abort).
  Workflow now uses `secrets.models-token || secrets.GITHUB_TOKEN`; pass
  a fine-grained PAT for cron use. Pure additive change — callers passing
  no secrets keep the v0.2.1 behavior.

### Changed
- Per-paper log lines now include `(i/N)` progress on both success and
  failure paths in the relevance and extraction passes. Operators tailing
  a long rate-limited run can see position without counting matching lines.

### Docs
- `README.md`: new "Who this is for" section.
- `docs/design.md`: new "User stories" section; "Open prototype questions"
  reorganized into a "Shipped / Open" Roadmap; corrected stale "Secrets:
  None" block and the "auto-derives via `github.workflow_ref`" claim that
  was reverted in v0.2.1.

## [0.2.1] - 2026-05-24

### Fixed
- **Critical**: cross-repo callers of `eval-papers.yaml` failed at the
  checkout step in v0.2.0. The auto-derivation of the eval-repo source via
  `github.workflow_ref` / `github.workflow_sha` resolved to the CALLER's
  workflow + commit (per GHA semantics for reusable workflows), so the
  caller's repo was cloned instead of the eval repo's. `actions/checkout`
  then ran `make setup` against the wrong Makefile (no such target),
  failing the run. Restored explicit `eval_repo` (default
  `qte77/gha-rxiv-paper-eval`) and `eval_ref` (required) inputs — caller
  MUST pass `eval_ref` matching its `uses: @<ref>` pin. Self-tests
  in-repo are unaffected; only cross-repo (including fork) callers were
  broken.

### Added
- `eval-papers-dispatch.yaml` becomes the eval-pipeline self-test (#14): runs
  weekly (Tuesday 09:00 UTC) and posts a tracking comment to #14 with the
  artifact name, YES count, run URL, and `summary.md` body. Manual
  dispatches (ad-hoc smokes) run the eval but do not post — keeps #14
  noise-free.

### Security
- Consolidate all `urllib.request.urlopen` calls through `_urlopen_bytes`;
  drops two stray `# noqa: S310` sites. Closes Codacy/Bandit B310 (PR #51).

## [0.2.0] - 2026-05-23

### Added
- Step summary mirroring: `summary.md` is appended to `$GITHUB_STEP_SUMMARY` so per-week verdicts render inline on the workflow run page (closes #37, PR #43).
- LLM call-failure rate surfaced in `summary.md` as `LLM call failures: X / Y (Z %)`, and non-zero exit (code 2) when the rate strictly exceeds 50% — a rate-limited run no longer passes as a true-negative week (closes #6, PR #46).
- Inter-call throttle: `Settings.llm_call_interval_secs` (env `RXIV_EVAL_LLM_CALL_INTERVAL_SECS`, default 1.5s) inserts a steady-state gap between LLM relevance calls (PR #46).
- LLM relevance reasoning surfaced in `summary.md` for both YES and NO verdicts (PR #35).
- Retry + polite inter-request delay for arxiv abstract fetches (PR #34).
- Generic extraction-prompt schema with per-server hint substitution (PR #38).
- Configurable model endpoint via `RXIV_EVAL_MODELS_URL`; defaults to GitHub Models, accepts any OpenAI-compatible chat-completions URL (PR #41).
- CLI dispatch invocation block in `README.md` (PR #49).
- `docs/CHANGELOG.md`, `docs/USERSTORY.md`, `docs/ROADMAP.md`, `docs/ARCHITECTURE.md` (PR #31).
- `examples/consumer-eval.yaml`: drop-in workflow for downstream repos plus a sample triage job.
- Makefile with `sync`/`setup`/`test`/`lint`/`complexity`/`validate`/`smoke`/`help` recipes (PR #27).
- `Install uv` step + `uv sync --no-dev` in the reusable eval workflow (PR #23).
- `DEFAULT_TOPIC` targeting the qte77 account themes; `--topic` becomes optional (PR #21).
- `--server arxiv` support: `ArxivCsvRow` pydantic adapter, Atom XML abstract
  fetcher, manual-dispatch wrapper (PR #16).

### Changed
- Default `DEFAULT_RELEVANCE_PROMPT` loosened: drops "strict" / "if and only if" / "when uncertain, answer NO"; adds methodology clause and tips borderline toward YES when methodology is transferable (closes #5, PR #47). Consumers overriding via `RELEVANCE_PROMPT` env / workflow input are unaffected.
- arxiv 2026 producer schema accepted (drop `Weekday(Monday==0)`, add `Categories`) (PR #32).
- Workflow YAML shrunk: step-summary write, `relevant_count`, and `artifact_name` outputs now flow from Python via `output/.workflow_outputs` (PR #43).
- CI and the reusable eval workflow drive quality gates + dep install via Make recipes (single source of truth for local + CI; PRs #30, #42).
- README leads with local usage and introduces the Makefile recipes (PR #33).
- Bumped `astral-sh/setup-uv` from v6 (Node 20, deprecated) to v8.1.0 (Node 24) (PR #25).
- GitHub Models calls use the auto-provided `GITHUB_TOKEN` + `permissions: models: read`; the explicit `MODELS_TOKEN` PAT requirement is gone (PR #24).
- Reusable workflow auto-derives its checkout repo + ref from `github.workflow_ref`/`github.workflow_sha`; `feed_repo` defaults to `${caller-owner}/gha-rxiv-feed-action`; `python_version` is a workflow input (PR #22).
- Ruff `select` widened to the full strict reference set: `E,F,I,N,W,UP,B,S,SIM,RUF,PT,ANN,TCH,PGH,C90,D` with pydocstyle Google convention (PRs #17, #20).

### Fixed
- arxiv URL resolver uses `https://arxiv.org/abs/{id}` instead of `doi.org` (PR #41).
- `_fetch_arxiv_abstract` catches `TimeoutError` (not a `urllib.error.URLError` subclass); default urlopen timeout 15s → 30s for arxiv API slow paths (PR #26).
- Runtime-dep install gap: workflow ran the script without `uv sync`, crashing on `import defusedxml` after PR #16 added the dep (PR #23).

### Security
- `defusedxml.ElementTree` replaces stdlib XML parser for the arxiv Atom response (mitigates billion-laughs / quadratic-blowup; Bandit B314). Single `_urlopen_bytes` chokepoint refuses non-https URLs (Bandit B310). Tracked under the FIXME in `scripts/eval_papers.py`.

### Notes
- PR #44 dropped `fromJSON(...)` on dispatch inputs based on actionlint advice; it broke runtime workflow-call forwarding and was reverted by PR #48. Net effect on 0.2.0: zero — both omitted intentionally.

## Released history

Pre-`Unreleased` PRs landed without a changelog. Capture summary:

- **#13** refactor: Pydantic + pydantic-settings + pytest + complexipy gate.
- **#9** chore: markdownlint cleanup, lychee config.
- **#8** feat: tier-0 robustness — retry/backoff, offline stub, DOI verdict cache.
- **#4** feat: abstract-aware relevance filter (TDD).
- **#3** docs: LLM provider choice + context-window research.
- **#2** feat: replace `gh models` CLI with GitHub Models REST.
- **#1** feat: initial reusable rxiv paper eval workflow.

Generated using `git log --oneline origin/main`.
