"""Tests for eval_papers.py.

Run locally:
    python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import os
import pathlib
import shutil
import sys
import tempfile
import unittest
import urllib.error
from unittest.mock import patch

import eval_papers


def _fake_response(payload: dict) -> io.BytesIO:
    return io.BytesIO(json.dumps(payload).encode())


class GhModelsRestTests(unittest.TestCase):
    def setUp(self) -> None:
        self._env = patch.dict(os.environ, {"GH_TOKEN": "fake-token"})
        self._env.start()
        self.addCleanup(self._env.stop)

    def test_returns_assistant_content_from_response(self) -> None:
        resp = _fake_response(
            {"choices": [{"message": {"role": "assistant", "content": "YES"}}]}
        )
        with patch("urllib.request.urlopen", return_value=resp):
            result = eval_papers.gh_models_rest(
                model="openai/gpt-4o-mini",
                system_prompt="reply YES or NO",
                user_prompt="Title: foo",
                max_tokens=4,
            )
        self.assertEqual(result, "YES")

    def test_posts_json_to_github_models_endpoint_with_bearer_auth(self) -> None:
        resp = _fake_response(
            {"choices": [{"message": {"role": "assistant", "content": "NO"}}]}
        )
        with patch("urllib.request.urlopen", return_value=resp) as mock_urlopen:
            eval_papers.gh_models_rest(
                model="openai/gpt-4o-mini",
                system_prompt="sys",
                user_prompt="user",
                max_tokens=4,
            )
        request = mock_urlopen.call_args.args[0]
        self.assertEqual(
            request.full_url, "https://models.github.ai/inference/chat/completions"
        )
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Authorization"), "Bearer fake-token")
        self.assertEqual(request.get_header("Content-type"), "application/json")
        body = json.loads(request.data)
        self.assertEqual(body["model"], "openai/gpt-4o-mini")
        self.assertEqual(body["temperature"], 0)
        self.assertEqual(body["max_tokens"], 4)
        self.assertEqual(
            body["messages"],
            [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "user"},
            ],
        )

    def test_models_url_override_via_env(self) -> None:
        resp = _fake_response(
            {"choices": [{"message": {"role": "assistant", "content": "YES"}}]}
        )
        custom = "https://api.openai.example/v1/chat/completions"
        with (
            patch.dict(os.environ, {"RXIV_EVAL_MODELS_URL": custom}),
            patch("urllib.request.urlopen", return_value=resp) as mock_urlopen,
        ):
            eval_papers.gh_models_rest(
                model="gpt-4o", system_prompt="s", user_prompt="u", max_tokens=4
            )
        self.assertEqual(mock_urlopen.call_args.args[0].full_url, custom)

    def test_models_url_refuses_non_https(self) -> None:
        with (
            patch.dict(os.environ, {"RXIV_EVAL_MODELS_URL": "http://insecure.example/v1"}),
            self.assertRaises(ValueError) as ctx,
        ):
            eval_papers.gh_models_rest(
                model="m", system_prompt="s", user_prompt="u", max_tokens=4
            )
        self.assertIn("non-https", str(ctx.exception))

    def test_http_error_raises_runtime_error(self) -> None:
        http_err = urllib.error.HTTPError(
            url=eval_papers.GITHUB_MODELS_URL,
            code=429,
            msg="Too Many Requests",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(b'{"message": "rate limited"}'),
        )
        with (
            patch("urllib.request.urlopen", side_effect=http_err),
            self.assertRaises(RuntimeError) as ctx,
        ):
            eval_papers.gh_models_rest(
                model="m", system_prompt="s", user_prompt="u", max_tokens=4
            )
        self.assertIn("429", str(ctx.exception))


class UrlopenBytesTests(unittest.TestCase):
    """Direct coverage of the urlopen chokepoint scheme guard. Transitively
    covered via `test_models_url_refuses_non_https`, but pinning the
    contract here keeps the guarantee explicit if callers move around.
    """

    def test_refuses_non_https_url(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            eval_papers._urlopen_bytes("http://insecure.example/foo")
        self.assertIn("non-https", str(ctx.exception))

    def test_refuses_file_scheme(self) -> None:
        # The whole point of B310 is rejecting file:// / custom schemes.
        with self.assertRaises(ValueError) as ctx:
            eval_papers._urlopen_bytes("file:///etc/passwd")
        self.assertIn("non-https", str(ctx.exception))


class IsRelevantTests(unittest.TestCase):
    def setUp(self) -> None:
        self._env = patch.dict(os.environ, {"GH_TOKEN": "fake-token"})
        self._env.start()
        self.addCleanup(self._env.stop)

    def _paper(self, **overrides) -> eval_papers.Paper:
        defaults = dict(
            date="2026-05-04",
            iso_week="19",
            doi="10.64898/2026.05.01.000001",
            version="1",
            category="biophysics",
            title="Kinetics of process X under varying conditions",
            authors="Doe, J.",
        )
        defaults.update(overrides)
        return eval_papers.Paper(**defaults)

    def test_user_prompt_includes_title_category_and_abstract(self) -> None:
        paper = self._paper()
        abstract = "We characterize the dynamics of process X across temperatures."
        resp = _fake_response(
            {"choices": [{"message": {"role": "assistant", "content": "YES"}}]}
        )
        with patch("urllib.request.urlopen", return_value=resp) as mock_urlopen:
            result = eval_papers.is_relevant(
                paper, abstract, model="openai/gpt-4o-mini", system_prompt="sys"
            )
        self.assertTrue(result.relevant)
        self.assertEqual(result.decided_by, "chat")
        body = json.loads(mock_urlopen.call_args.args[0].data)
        user_msg = next(m["content"] for m in body["messages"] if m["role"] == "user")
        self.assertIn(paper.title, user_msg)
        self.assertIn(paper.category, user_msg)
        self.assertIn(abstract, user_msg)


# ---------------------------------------------------------------------------
# DecideIntegrationTests
# ---------------------------------------------------------------------------


def _fake_decide(band: str, *, value=True, probability=0.9, source="clef", error=None):
    """Build a fake `decide()` callable returning one fixed answer.

    Mirrors the real `decide()` signature/return shape
    (`decide(state, questions, backend=..., model=..., hi=..., timeout=...)
    -> {name: {value, probability, band, source, error}}`) without any
    network call, per decide.py's own documented contract that it never
    raises for a backend/network failure.
    """
    calls: list[dict] = []

    def fake(state, questions, **kwargs):
        calls.append({"state": state, "questions": questions, **kwargs})
        name = questions[0]["name"]
        return {
            name: {
                "value": value,
                "probability": probability,
                "band": band,
                "source": source,
                "error": error,
            }
        }

    fake.calls = calls
    return fake


class DecideIntegrationTests(unittest.TestCase):
    """`is_relevant` routes the relevance predicate through decide() first
    when `decide_fn` is given. An "act" band (either tail) is used directly
    and skips the chat call entirely; "review"/"escalate" (or no `decide_fn`)
    falls back to the existing chat YES/NO call.
    """

    def setUp(self) -> None:
        self._env = patch.dict(os.environ, {"GH_TOKEN": "fake-token"})
        self._env.start()
        self.addCleanup(self._env.stop)

    def _paper(self) -> eval_papers.Paper:
        return eval_papers.Paper(
            date="2026-05-04",
            iso_week="19",
            doi="10.64898/2026.05.01.000002",
            version="1",
            category="biophysics",
            title="A paper about process Y",
            authors="Doe, J.",
        )

    def test_act_band_yes_uses_decide_value_without_chat_call(self) -> None:
        decide_fn = _fake_decide("act", value=True, probability=0.95, source="clef")
        with patch(
            "urllib.request.urlopen",
            side_effect=AssertionError("chat must not be called on an act band"),
        ):
            verdict = eval_papers.is_relevant(
                self._paper(),
                "abstract",
                model="m",
                system_prompt="sys",
                decide_fn=decide_fn,
                decide_instructions="Is this relevant to: topic?",
            )
        self.assertTrue(verdict.relevant)
        self.assertEqual(verdict.decided_by, "clef")
        self.assertEqual(verdict.probability, 0.95)

    def test_act_band_confident_no_is_used_without_chat_call(self) -> None:
        # Both tails of a predicate act (symmetric gate) — a confident NO is
        # as actionable as a confident YES and must also skip chat.
        decide_fn = _fake_decide("act", value=False, probability=0.04, source="clef")
        with patch(
            "urllib.request.urlopen",
            side_effect=AssertionError("chat must not be called on an act band"),
        ):
            verdict = eval_papers.is_relevant(
                self._paper(),
                "abstract",
                model="m",
                system_prompt="sys",
                decide_fn=decide_fn,
                decide_instructions="Is this relevant to: topic?",
            )
        self.assertFalse(verdict.relevant)
        self.assertEqual(verdict.decided_by, "clef")
        self.assertEqual(verdict.probability, 0.04)

    def test_review_band_falls_back_to_chat(self) -> None:
        decide_fn = _fake_decide("review", value=True, probability=0.6)
        with patch("urllib.request.urlopen", return_value=_yes_response()) as mock_open:
            verdict = eval_papers.is_relevant(
                self._paper(),
                "abstract",
                model="m",
                system_prompt="sys",
                decide_fn=decide_fn,
                decide_instructions="Is this relevant to: topic?",
            )
        self.assertEqual(mock_open.call_count, 1)
        self.assertEqual(verdict.decided_by, "chat")
        self.assertIsNone(verdict.probability)

    def test_escalate_band_falls_back_to_chat(self) -> None:
        decide_fn = _fake_decide(
            "escalate", value=None, probability=None, error="missing CF_WORKERS_AI_TOKEN"
        )
        with patch("urllib.request.urlopen", return_value=_no_response()) as mock_open:
            verdict = eval_papers.is_relevant(
                self._paper(),
                "abstract",
                model="m",
                system_prompt="sys",
                decide_fn=decide_fn,
                decide_instructions="Is this relevant to: topic?",
            )
        self.assertEqual(mock_open.call_count, 1)
        self.assertEqual(verdict.decided_by, "chat")

    def test_no_decide_fn_goes_straight_to_chat(self) -> None:
        # Default (decide_fn=None): behavior is byte-for-byte what it was
        # before decide() existed — the opt-in default.
        with patch("urllib.request.urlopen", return_value=_yes_response()) as mock_open:
            verdict = eval_papers.is_relevant(
                self._paper(), "abstract", model="m", system_prompt="sys"
            )
        self.assertEqual(mock_open.call_count, 1)
        self.assertEqual(verdict.decided_by, "chat")

    def test_decide_cache_hit_skips_both_decide_and_chat(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            out = pathlib.Path(tmpdir)
            paper = self._paper()
            decide_fn = _fake_decide("act", value=True, probability=0.95, source="clef")
            with patch("urllib.request.urlopen", side_effect=AssertionError("no chat")):
                eval_papers.is_relevant(
                    paper, "abstract", model="m", system_prompt="sys", output_dir=out,
                    decide_fn=decide_fn, decide_instructions="q?",
                )
            self.assertEqual(len(decide_fn.calls), 1)

            def exploding_decide(*a, **kw):
                raise AssertionError("decide must not be called on cache hit")

            with patch("urllib.request.urlopen", side_effect=AssertionError("no chat")):
                cached = eval_papers.is_relevant(
                    paper, "abstract", model="m", system_prompt="sys", output_dir=out,
                    decide_fn=exploding_decide, decide_instructions="q?",
                )
        self.assertEqual(cached.decided_by, "clef")

    def test_decide_verdict_sends_predicate_question_and_state(self) -> None:
        decide_fn = _fake_decide("act", value=True)
        eval_papers._decide_verdict(
            decide_fn,
            "Title: X\n\nAbstract: Y",
            instructions="Is this relevant to: Z?",
            backend="clef",
            model="clef",
            hi=0.75,
            timeout=30.0,
        )
        self.assertEqual(len(decide_fn.calls), 1)
        call = decide_fn.calls[0]
        self.assertEqual(call["state"], "Title: X\n\nAbstract: Y")
        self.assertEqual(
            call["questions"],
            [{"name": "relevant", "type": "predicate", "instructions": "Is this relevant to: Z?"}],
        )
        self.assertEqual(call["backend"], "clef")
        self.assertEqual(call["model"], "clef")
        self.assertEqual(call["hi"], 0.75)
        self.assertEqual(call["timeout"], 30.0)


class LoadDecideTests(unittest.TestCase):
    """`_load_decide` imports `decide()` from a checkout directory without
    installing a package or mutating `sys.path`.
    """

    def test_imports_decide_function_from_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            decide_dir = pathlib.Path(tmpdir)
            (decide_dir / "decide.py").write_text(
                "def decide(state, questions, **kwargs):\n"
                "    return {q['name']: {'value': True, 'probability': 1.0, "
                "'band': 'act', 'source': 'fake', 'error': None} for q in questions}\n"
            )
            decide_fn = eval_papers._load_decide(decide_dir)
            result = decide_fn("state", [{"name": "relevant", "type": "predicate"}])
        self.assertEqual(result["relevant"]["band"], "act")

    def test_missing_decide_py_raises_systemexit(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            self.assertRaises(SystemExit),
        ):
            eval_papers._load_decide(pathlib.Path(tmpdir) / "nonexistent")


class WarnIfDecideIgnoresCustomPromptTests(unittest.TestCase):
    """A custom `relevance_prompt_template` only changes the chat fallback's
    criterion — `DEFAULT_DECIDE_INSTRUCTIONS` doesn't derive from it. Without
    a matching `decide_instructions` override, the two paths would silently
    judge papers by different criteria. A real decide_fn is irrelevant here
    (any truthy/None sentinel exercises the same branch), so these tests use
    a plain object instead of a working callable.
    """

    def _capture_stderr(self, **kwargs) -> str:
        stderr_capture = io.StringIO()
        with patch("sys.stderr", stderr_capture):
            eval_papers._warn_if_decide_ignores_custom_prompt(**kwargs)
        return stderr_capture.getvalue()

    def test_warns_when_decide_enabled_with_custom_prompt_and_no_override(self) -> None:
        out = self._capture_stderr(
            decide_fn=object(),
            relevance_prompt_override="a custom strict prompt",
            decide_instructions_override=None,
        )
        self.assertIn("::warning::", out)
        self.assertIn("decide_instructions", out)

    def test_no_warning_when_decide_instructions_override_is_set(self) -> None:
        out = self._capture_stderr(
            decide_fn=object(),
            relevance_prompt_override="a custom strict prompt",
            decide_instructions_override="a matching custom decide predicate",
        )
        self.assertEqual(out, "")

    def test_no_warning_when_relevance_prompt_not_customized(self) -> None:
        out = self._capture_stderr(
            decide_fn=object(),
            relevance_prompt_override=None,
            decide_instructions_override=None,
        )
        self.assertEqual(out, "")

    def test_no_warning_when_decide_disabled(self) -> None:
        out = self._capture_stderr(
            decide_fn=None,
            relevance_prompt_override="a custom strict prompt",
            decide_instructions_override=None,
        )
        self.assertEqual(out, "")


def _http_error(code: int) -> urllib.error.HTTPError:
    """Helper: build an HTTPError with the given status code."""
    return urllib.error.HTTPError(
        url=eval_papers.GITHUB_MODELS_URL,
        code=code,
        msg=f"HTTP {code}",
        hdrs=None,  # type: ignore[arg-type]
        fp=io.BytesIO(f'{{"message": "error {code}"}}'.encode()),
    )


def _yes_response() -> io.BytesIO:
    return _fake_response(
        {"choices": [{"message": {"role": "assistant", "content": "YES"}}]}
    )


def _no_response() -> io.BytesIO:
    return _fake_response(
        {"choices": [{"message": {"role": "assistant", "content": "NO"}}]}
    )


# ---------------------------------------------------------------------------
# RetryBackoffTests
# ---------------------------------------------------------------------------

class RetryBackoffTests(unittest.TestCase):
    def setUp(self) -> None:
        self._env = patch.dict(
            os.environ,
            {
                "GH_TOKEN": "fake-token",
                "RXIV_EVAL_RETRY_BASE_SECS": "0.01",
            },
        )
        self._env.start()
        self.addCleanup(self._env.stop)

    def test_retries_on_429_then_succeeds(self) -> None:
        side_effects = [_http_error(429), _http_error(429), _yes_response()]
        sleep_calls: list[float] = []

        with (
            patch("urllib.request.urlopen", side_effect=side_effects) as mock_open,
            patch("time.sleep", side_effect=lambda s: sleep_calls.append(s)),
        ):
            result = eval_papers.gh_models_rest(
                model="openai/gpt-4o-mini",
                system_prompt="sys",
                user_prompt="user",
                max_tokens=4,
            )

        self.assertEqual(result, "YES")
        self.assertEqual(mock_open.call_count, 3)
        self.assertEqual(len(sleep_calls), 2)
        # Backoff must be positive for each sleep
        for s in sleep_calls:
            self.assertGreater(s, 0)
        # Monotonically non-decreasing (second sleep >= first sleep)
        self.assertGreaterEqual(sleep_calls[1], sleep_calls[0])

    def test_retries_on_5xx(self) -> None:
        side_effects = [_http_error(500), _http_error(502), _yes_response()]
        sleep_calls: list[float] = []

        with (
            patch("urllib.request.urlopen", side_effect=side_effects) as mock_open,
            patch("time.sleep", side_effect=lambda s: sleep_calls.append(s)),
        ):
            result = eval_papers.gh_models_rest(
                model="openai/gpt-4o-mini",
                system_prompt="sys",
                user_prompt="user",
                max_tokens=4,
            )

        self.assertEqual(result, "YES")
        self.assertEqual(mock_open.call_count, 3)
        self.assertEqual(len(sleep_calls), 2)

    def test_gives_up_after_max_attempts(self) -> None:
        max_attempts = 3
        with patch.dict(os.environ, {"RXIV_EVAL_RETRY_MAX_ATTEMPTS": str(max_attempts)}):
            side_effects = [_http_error(429)] * max_attempts

            with (
                patch("urllib.request.urlopen", side_effect=side_effects) as mock_open,
                patch("time.sleep"),
                self.assertRaises(RuntimeError) as ctx,
            ):
                eval_papers.gh_models_rest(
                    model="openai/gpt-4o-mini",
                    system_prompt="sys",
                    user_prompt="user",
                    max_tokens=4,
                )

        self.assertIn("429", str(ctx.exception))
        self.assertEqual(mock_open.call_count, max_attempts)

    def test_url_error_is_retried(self) -> None:
        side_effects = [
            urllib.error.URLError("transient"),
            urllib.error.URLError("transient"),
            _yes_response(),
        ]
        sleep_calls: list[float] = []

        with (
            patch("urllib.request.urlopen", side_effect=side_effects) as mock_open,
            patch("time.sleep", side_effect=lambda s: sleep_calls.append(s)),
        ):
            result = eval_papers.gh_models_rest(
                model="openai/gpt-4o-mini",
                system_prompt="sys",
                user_prompt="user",
                max_tokens=4,
            )

        self.assertEqual(result, "YES")
        self.assertEqual(mock_open.call_count, 3)
        self.assertEqual(len(sleep_calls), 2)


# ---------------------------------------------------------------------------
# OfflineStubTests
# ---------------------------------------------------------------------------

class OfflineStubTests(unittest.TestCase):
    def setUp(self) -> None:
        self._env = patch.dict(
            os.environ,
            {
                "GH_TOKEN": "fake-token",
                "RXIV_EVAL_OFFLINE": "1",
                "RXIV_EVAL_RETRY_BASE_SECS": "0.01",
            },
        )
        self._env.start()
        self.addCleanup(self._env.stop)

    def test_offline_hash_mode_is_deterministic(self) -> None:
        with patch.dict(os.environ, {"RXIV_EVAL_STUB_MODE": "hash"}):
            result1 = eval_papers.gh_models_rest(
                model="m", system_prompt="s", user_prompt="same-prompt", max_tokens=4
            )
            result2 = eval_papers.gh_models_rest(
                model="m", system_prompt="s", user_prompt="same-prompt", max_tokens=4
            )
        self.assertEqual(result1, result2)
        self.assertIn(result1, ("YES", "NO"))

    def test_offline_yes_mode_returns_yes(self) -> None:
        with patch.dict(os.environ, {"RXIV_EVAL_STUB_MODE": "yes"}), patch(
            "urllib.request.urlopen",
            side_effect=AssertionError("urlopen called in offline mode"),
        ):
            result = eval_papers.gh_models_rest(
                model="m", system_prompt="s", user_prompt="anything", max_tokens=4
            )
        self.assertEqual(result, "YES")

    def test_offline_no_mode_returns_no(self) -> None:
        with patch.dict(os.environ, {"RXIV_EVAL_STUB_MODE": "no"}), patch(
            "urllib.request.urlopen",
            side_effect=AssertionError("urlopen called in offline mode"),
        ):
            result = eval_papers.gh_models_rest(
                model="m", system_prompt="s", user_prompt="anything", max_tokens=4
            )
        self.assertEqual(result, "NO")

    def test_offline_flaky_mode_exercises_retry(self) -> None:
        sleep_calls: list[float] = []
        successes = 0

        with (
            patch.dict(os.environ, {"RXIV_EVAL_STUB_MODE": "flaky"}),
            patch("time.sleep", side_effect=lambda s: sleep_calls.append(s)),
        ):
            for i in range(30):
                try:
                    result = eval_papers.gh_models_rest(
                        model="m",
                        system_prompt="s",
                        user_prompt=f"prompt-{i}",
                        max_tokens=4,
                    )
                    self.assertIn(result, ("YES", "NO"))
                    successes += 1
                except RuntimeError:
                    pass  # exhausted retries on some prompts is acceptable

        # At least some calls should succeed, and retry (sleep) should have fired
        self.assertGreater(successes, 0)
        self.assertGreater(len(sleep_calls), 0)

    def test_offline_skips_urlopen_completely(self) -> None:
        with patch.dict(os.environ, {"RXIV_EVAL_STUB_MODE": "hash"}), patch(
            "urllib.request.urlopen",
            side_effect=AssertionError("urlopen must not be called in offline mode"),
        ):
            result = eval_papers.gh_models_rest(
                model="m", system_prompt="s", user_prompt="test-prompt", max_tokens=4
            )
        self.assertIn(result, ("YES", "NO"))


# ---------------------------------------------------------------------------
# ExtractFieldsErrorIsCaughtTests
# ---------------------------------------------------------------------------

_FIXTURE_FEED = """\
Date,ISOWeek,DOI,Version,Category,Title,Authors,Abstract
2026-04-06,15,10.1101/2024.09.07.000001,1,microbiology,Paper one about bacterial enzymes,Smith J.,Stub abstract one.
2026-04-06,15,10.1101/2024.09.07.000002,1,microbiology,Paper two about membrane transporters,Jones A.,Stub abstract two.
"""  # noqa: E501


class ExtractFieldsErrorIsCaughtTests(unittest.TestCase):
    def setUp(self) -> None:
        self._env = patch.dict(
            os.environ,
            {
                "GH_TOKEN": "fake-token",
                "RXIV_EVAL_OFFLINE": "1",
                "RXIV_EVAL_STUB_MODE": "yes",
                "RXIV_EVAL_LLM_CALL_INTERVAL_SECS": "0",
            },
        )
        self._env.start()
        self.addCleanup(self._env.stop)

    def test_main_loop_continues_when_extract_fields_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            out = pathlib.Path(tmpdir)
            feed_csv = out / "feed.csv"
            feed_csv.write_text(_FIXTURE_FEED)

            call_count = {"n": 0}

            def fake_extract_fields(abstract, *, model, system_prompt):
                call_count["n"] += 1
                if call_count["n"] == 1:
                    raise RuntimeError("simulated 429")
                return eval_papers.ExtractedFields(summary="ok")

            def fake_fetch_feed(feed_repo, server, year, week, dest):
                # feed.csv already written above; nothing to do
                pass

            saved_argv = sys.argv[:]
            try:
                sys.argv = [
                    "eval_papers.py",
                    "--feed-repo", "any/repo",
                    "--topic", "test topic",
                    "--categories", "microbiology",
                    "--max-papers", "5",
                    "--week", "15",  # explicit -> skip live feed discovery
                    "--enrich",
                    "--output-dir", str(out),
                ]
                fetch_feed_patch = patch.object(
                    eval_papers, "fetch_feed", side_effect=fake_fetch_feed
                )
                extract_fields_patch = patch.object(
                    eval_papers, "extract_fields", side_effect=fake_extract_fields
                )
                with fetch_feed_patch, extract_fields_patch:
                    import io as _io
                    stderr_capture = _io.StringIO()
                    with patch("sys.stderr", stderr_capture):
                        rc = eval_papers.main()
            finally:
                sys.argv = saved_argv

            self.assertEqual(rc, 0)
            self.assertTrue((out / "summary.md").exists())
            # The enrichment loop must not crash; extracts.jsonl should exist
            self.assertTrue((out / "extracts.jsonl").exists())
            # stderr must contain the WARN message for the failed extract
            stderr_output = stderr_capture.getvalue()
            self.assertIn("WARN: extract failed", stderr_output)


# ---------------------------------------------------------------------------
# DoiCacheTests
# ---------------------------------------------------------------------------

class DoiCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self._env = patch.dict(
            os.environ,
            {
                "GH_TOKEN": "fake-token",
                "RXIV_EVAL_RETRY_BASE_SECS": "0.01",
            },
        )
        self._env.start()
        self.addCleanup(self._env.stop)

    def _paper(self, doi: str = "10.1101/2024.09.07.000001") -> eval_papers.Paper:
        return eval_papers.Paper(
            date="2026-04-06",
            iso_week="15",
            doi=doi,
            version="1",
            category="microbiology",
            title="Test paper about inhibitors",
            authors="Smith, J.",
        )

    def test_cache_hit_skips_urlopen(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            out = pathlib.Path(tmpdir)
            paper = self._paper()

            # First call — urlopen returns YES
            with patch("urllib.request.urlopen", return_value=_yes_response()) as mock_open:
                result1 = eval_papers.is_relevant(
                    paper,
                    "abstract text",
                    model="openai/gpt-4o-mini",
                    system_prompt="sys",
                    output_dir=out,
                )
            self.assertTrue(result1.relevant)
            self.assertEqual(mock_open.call_count, 1)

            # Cache file must exist
            cache_file = eval_papers._cache_path(out, paper.doi)
            self.assertTrue(cache_file.exists(), f"expected cache at {cache_file}")

            # Second call — urlopen must NOT be called
            with patch(
                "urllib.request.urlopen",
                side_effect=AssertionError("urlopen called on cache hit"),
            ) as mock_open2:
                result2 = eval_papers.is_relevant(
                    paper,
                    "abstract text",
                    model="openai/gpt-4o-mini",
                    system_prompt="sys",
                    output_dir=out,
                )
            self.assertEqual(result1, result2)
            self.assertEqual(mock_open2.call_count, 0)

    def test_cache_disabled_by_env(self) -> None:
        with (
            patch.dict(os.environ, {"RXIV_EVAL_NO_CACHE": "1"}),
            tempfile.TemporaryDirectory() as tmpdir,
        ):
            out = pathlib.Path(tmpdir)
            paper = self._paper()

            with patch("urllib.request.urlopen", return_value=_yes_response()):
                eval_papers.is_relevant(
                    paper, "abstract", model="m", system_prompt="sys", output_dir=out
                )

            # With cache disabled, no cache file should be written
            cache_file = eval_papers._cache_path(out, paper.doi)
            self.assertFalse(
                cache_file.exists(),
                "cache file should not exist when RXIV_EVAL_NO_CACHE=1",
            )

            # Second call should hit urlopen again (different response)
            with patch("urllib.request.urlopen", return_value=_no_response()) as mock_open2:
                result2 = eval_papers.is_relevant(
                    paper, "abstract", model="m", system_prompt="sys", output_dir=out
                )
            self.assertFalse(result2.relevant)  # got the new NO response
            self.assertEqual(mock_open2.call_count, 1)

    def test_cache_per_doi(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            out = pathlib.Path(tmpdir)
            paper_a = self._paper(doi="10.1101/2024.09.07.000001")
            paper_b = self._paper(doi="10.1101/2024.09.07.000002")

            responses = [_yes_response(), _no_response()]
            with patch("urllib.request.urlopen", side_effect=responses):
                eval_papers.is_relevant(
                    paper_a, "abstract a", model="m", system_prompt="sys", output_dir=out
                )
                eval_papers.is_relevant(
                    paper_b, "abstract b", model="m", system_prompt="sys", output_dir=out
                )

            cache_a = eval_papers._cache_path(out, paper_a.doi)
            cache_b = eval_papers._cache_path(out, paper_b.doi)

            self.assertTrue(cache_a.exists(), "cache for DOI A must exist")
            self.assertTrue(cache_b.exists(), "cache for DOI B must exist")
            self.assertNotEqual(cache_a, cache_b)

            data_a = json.loads(cache_a.read_text())
            data_b = json.loads(cache_b.read_text())
            self.assertNotEqual(data_a, data_b)


# ---------------------------------------------------------------------------
# OfflineEndToEndTests
# ---------------------------------------------------------------------------

_FIXTURE_PATH = pathlib.Path(__file__).parent / "fixtures" / "feed-min.csv"


class OfflineEndToEndTests(unittest.TestCase):
    def setUp(self) -> None:
        self._env = patch.dict(
            os.environ,
            {
                "GH_TOKEN": "fake-token",
                "RXIV_EVAL_OFFLINE": "1",
                "RXIV_EVAL_STUB_MODE": "hash",
                "RXIV_EVAL_RETRY_BASE_SECS": "0.01",
                "RXIV_EVAL_LLM_CALL_INTERVAL_SECS": "0",
            },
        )
        self._env.start()
        self.addCleanup(self._env.stop)

    def test_offline_full_run_writes_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            out = pathlib.Path(tmpdir)

            def fake_fetch_feed(feed_repo, server, year, week, dest):
                shutil.copy(_FIXTURE_PATH, dest)

            saved_argv = sys.argv[:]
            try:
                sys.argv = [
                    "eval_papers.py",
                    "--feed-repo", "any/repo",
                    "--topic", "test topic for offline run",
                    "--week", "15",  # explicit -> skip live feed discovery
                    # microbiology appears 3 times in feed-min.csv (keepers)
                    # bioengineering appears 2 times (rejects for this filter)
                    "--categories", "microbiology",
                    "--max-papers", "5",
                    "--output-dir", str(out),
                ]
                with (
                    patch.object(eval_papers, "fetch_feed", side_effect=fake_fetch_feed),
                    patch(
                        "urllib.request.urlopen",
                        side_effect=AssertionError("urlopen must not fire in offline mode"),
                    ),
                ):
                    rc = eval_papers.main()
            finally:
                sys.argv = saved_argv

            self.assertEqual(rc, 0)

            relevant_csv = out / "relevant.csv"
            self.assertTrue(relevant_csv.exists(), "relevant.csv must be written")

            summary_md = out / "summary.md"
            self.assertTrue(summary_md.exists(), "summary.md must be written")

            # relevant.csv must have a header row (at minimum)
            lines = relevant_csv.read_text().splitlines()
            self.assertGreater(len(lines), 0)
            self.assertIn("DOI", lines[0])


# ---------------------------------------------------------------------------
# MainDecideIntegrationTests
# ---------------------------------------------------------------------------


class MainDecideIntegrationTests(unittest.TestCase):
    """End-to-end: `main()` wires `RXIV_EVAL_DECIDE_DIR` into a real
    `_load_decide` import (a tiny on-disk fake `decide.py`, no mocking of
    `is_relevant`/`_run_relevance_pass` internals) and the result shows up
    in `summary.md`.
    """

    def setUp(self) -> None:
        self._env = patch.dict(
            os.environ,
            {
                "GH_TOKEN": "fake-token",
                "RXIV_EVAL_OFFLINE": "1",
                "RXIV_EVAL_STUB_MODE": "yes",
                "RXIV_EVAL_RETRY_BASE_SECS": "0.01",
                "RXIV_EVAL_LLM_CALL_INTERVAL_SECS": "0",
            },
        )
        self._env.start()
        self.addCleanup(self._env.stop)

    def _run_main(
        self, decide_dir: pathlib.Path, out: pathlib.Path, extra_env: dict | None = None
    ) -> int:
        def fake_fetch_feed(feed_repo, server, year, week, dest):
            shutil.copy(_FIXTURE_PATH, dest)

        saved_argv = sys.argv[:]
        try:
            sys.argv = [
                "eval_papers.py",
                "--feed-repo", "any/repo",
                "--topic", "test topic",
                "--week", "15",
                "--categories", "microbiology",
                "--output-dir", str(out),
            ]
            env = {"RXIV_EVAL_DECIDE_DIR": str(decide_dir), **(extra_env or {})}
            with (
                patch.object(eval_papers, "fetch_feed", side_effect=fake_fetch_feed),
                patch.dict(os.environ, env),
            ):
                return eval_papers.main()
        finally:
            sys.argv = saved_argv

    def test_decide_dir_set_routes_relevance_through_decide_and_reports_it(self) -> None:
        with (
            tempfile.TemporaryDirectory() as decide_tmp,
            tempfile.TemporaryDirectory() as out_tmp,
        ):
            decide_dir = pathlib.Path(decide_tmp)
            (decide_dir / "decide.py").write_text(
                "def decide(state, questions, **kwargs):\n"
                "    return {q['name']: {'value': True, 'probability': 0.99, "
                "'band': 'act', 'source': 'clef', 'error': None} for q in questions}\n"
            )
            out = pathlib.Path(out_tmp)
            rc = self._run_main(decide_dir, out)

            self.assertEqual(rc, 0)
            summary = (out / "summary.md").read_text()
            self.assertIn("Decided via decide():", summary)
            # microbiology rows in feed-min.csv (3, per OfflineEndToEndTests) all
            # answered "act"/True -> every one of them is relevant AND decided.
            self.assertIn("Relevant (LLM YES): 3", summary)

    def test_decide_instructions_override_is_sent_formatted_with_topic(self) -> None:
        # A custom DECIDE_INSTRUCTIONS template (with its own {topic}
        # placeholder) must be what decide() actually receives — not
        # DEFAULT_DECIDE_INSTRUCTIONS.
        with (
            tempfile.TemporaryDirectory() as decide_tmp,
            tempfile.TemporaryDirectory() as out_tmp,
        ):
            decide_dir = pathlib.Path(decide_tmp)
            capture_path = decide_dir / "captured_instructions.txt"
            (decide_dir / "decide.py").write_text(
                "def decide(state, questions, **kwargs):\n"
                f"    open({str(capture_path)!r}, 'w').write(questions[0]['instructions'])\n"
                "    return {q['name']: {'value': True, 'probability': 0.9, "
                "'band': 'act', 'source': 'clef', 'error': None} for q in questions}\n"
            )
            out = pathlib.Path(out_tmp)
            rc = self._run_main(
                decide_dir, out,
                extra_env={"DECIDE_INSTRUCTIONS": "Custom predicate about {topic}?"},
            )

            self.assertEqual(rc, 0)
            self.assertEqual(capture_path.read_text(), "Custom predicate about test topic?")

    def test_warns_end_to_end_when_custom_relevance_prompt_has_no_decide_override(
        self,
    ) -> None:
        with (
            tempfile.TemporaryDirectory() as decide_tmp,
            tempfile.TemporaryDirectory() as out_tmp,
        ):
            decide_dir = pathlib.Path(decide_tmp)
            (decide_dir / "decide.py").write_text(
                "def decide(state, questions, **kwargs):\n"
                "    return {q['name']: {'value': True, 'probability': 0.9, "
                "'band': 'act', 'source': 'clef', 'error': None} for q in questions}\n"
            )
            out = pathlib.Path(out_tmp)
            stderr_capture = io.StringIO()
            with patch("sys.stderr", stderr_capture):
                rc = self._run_main(
                    decide_dir, out, extra_env={"RELEVANCE_PROMPT": "a custom strict {topic}"}
                )

        self.assertEqual(rc, 0)
        self.assertIn("::warning::", stderr_capture.getvalue())

    def test_no_warning_end_to_end_when_decide_instructions_also_overridden(self) -> None:
        with (
            tempfile.TemporaryDirectory() as decide_tmp,
            tempfile.TemporaryDirectory() as out_tmp,
        ):
            decide_dir = pathlib.Path(decide_tmp)
            (decide_dir / "decide.py").write_text(
                "def decide(state, questions, **kwargs):\n"
                "    return {q['name']: {'value': True, 'probability': 0.9, "
                "'band': 'act', 'source': 'clef', 'error': None} for q in questions}\n"
            )
            out = pathlib.Path(out_tmp)
            stderr_capture = io.StringIO()
            with patch("sys.stderr", stderr_capture):
                rc = self._run_main(
                    decide_dir,
                    out,
                    extra_env={
                        "RELEVANCE_PROMPT": "a custom strict {topic}",
                        "DECIDE_INSTRUCTIONS": "a matching custom predicate about {topic}",
                    },
                )

        self.assertEqual(rc, 0)
        self.assertNotIn("::warning::", stderr_capture.getvalue())

    def test_decide_dir_unset_never_imports_decide(self) -> None:
        # Default (no RXIV_EVAL_DECIDE_DIR): summary.md must not mention
        # decide() at all — the opt-in default leaves existing callers
        # byte-for-byte unaffected.
        with tempfile.TemporaryDirectory() as out_tmp:
            out = pathlib.Path(out_tmp)

            def fake_fetch_feed(feed_repo, server, year, week, dest):
                shutil.copy(_FIXTURE_PATH, dest)

            saved_argv = sys.argv[:]
            try:
                sys.argv = [
                    "eval_papers.py",
                    "--feed-repo", "any/repo",
                    "--topic", "test topic",
                    "--week", "15",
                    "--categories", "microbiology",
                    "--output-dir", str(out),
                ]
                with patch.object(eval_papers, "fetch_feed", side_effect=fake_fetch_feed):
                    rc = eval_papers.main()
            finally:
                sys.argv = saved_argv

            self.assertEqual(rc, 0)
            summary = (out / "summary.md").read_text()
            self.assertNotIn("decide()", summary)


# ---------------------------------------------------------------------------
# LoadPapersServerDispatchTests
# ---------------------------------------------------------------------------

_FIXTURE_ARXIV_PATH = pathlib.Path(__file__).parent / "fixtures" / "feed-arxiv-min.csv"
_FIXTURE_ARXIV_NEW_PATH = pathlib.Path(__file__).parent / "fixtures" / "feed-arxiv-new-min.csv"


class LoadPapersServerDispatchTests(unittest.TestCase):
    def test_biorxiv_path_unchanged(self) -> None:
        papers = eval_papers.load_papers(_FIXTURE_PATH, server="biorxiv")
        # feed-min.csv has 10 rows
        self.assertEqual(len(papers), 10)
        self.assertTrue(all(p.doi.startswith(("10.1101/", "10.64898/")) for p in papers))

    def test_arxiv_path_uses_arxiv_adapter(self) -> None:
        papers = eval_papers.load_papers(_FIXTURE_ARXIV_PATH, server="arxiv")
        self.assertEqual(len(papers), 3)
        # arxiv IDs survive as the doi field
        self.assertEqual(papers[0].doi, "2406.09418")
        self.assertEqual(papers[0].iso_week, "24")
        # title is unquoted
        self.assertFalse(papers[0].title.startswith("'"))

    def test_arxiv_new_header_names_load_like_old_ones(self) -> None:
        # New producer header: Date (first 10 chars), DOI (arxiv id), Category
        # replace Published, ID, Categories (gha-rxiv-feed-action#107).
        old = eval_papers.load_papers(_FIXTURE_ARXIV_PATH, server="arxiv")
        new = eval_papers.load_papers(_FIXTURE_ARXIV_NEW_PATH, server="arxiv")
        self.assertEqual(new, old)
        self.assertEqual(new[0].doi, "2406.09418")
        self.assertEqual(new[0].date, "2024-06-13")
        self.assertEqual(new[0].category, "cs.CV")


# ---------------------------------------------------------------------------
# MinFeedSchemaTests
# ---------------------------------------------------------------------------


class MinFeedSchemaTests(unittest.TestCase):
    """`load_papers` must reject producer CSVs that predate the
    abstract-in-CSV schema (gha-rxiv-feed-action < v0.2.2) with a clear
    error rather than silently returning empty abstracts.
    """

    def test_load_papers_rejects_csv_without_abstract_column(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            old = pathlib.Path(tmpdir) / "feed.csv"
            old.write_text(
                "Date,ISOWeek,DOI,Version,Category,Title,Authors\n"
                "2026-04-06,15,10.1101/x,1,microbiology,Old paper,Doe J.\n"
            )
            with self.assertRaises(SystemExit) as ctx:
                eval_papers.load_papers(old, server="biorxiv")
            msg = str(ctx.exception)
            self.assertIn("Abstract", msg)
            self.assertIn(eval_papers.MIN_FEED_SCHEMA_VERSION, msg)


# ---------------------------------------------------------------------------
# DefaultTopicTests
# ---------------------------------------------------------------------------


class DefaultTopicTests(unittest.TestCase):
    def test_default_topic_constant_is_non_empty(self) -> None:
        self.assertTrue(hasattr(eval_papers, "DEFAULT_TOPIC"))
        self.assertTrue(eval_papers.DEFAULT_TOPIC.strip())

    def test_parse_args_supplies_default_topic_when_omitted(self) -> None:
        saved_argv = sys.argv[:]
        try:
            sys.argv = ["eval_papers.py", "--feed-repo", "any/repo"]
            args = eval_papers.parse_args()
        finally:
            sys.argv = saved_argv
        self.assertEqual(args.topic, eval_papers.DEFAULT_TOPIC)


# ---------------------------------------------------------------------------
# PaperUrlTests
# ---------------------------------------------------------------------------


class PaperUrlTests(unittest.TestCase):
    def test_arxiv_uses_arxiv_abs_url(self) -> None:
        self.assertEqual(
            eval_papers._paper_url("arxiv", "2406.09418"),
            "https://arxiv.org/abs/2406.09418",
        )

    def test_biorxiv_uses_doi_resolver(self) -> None:
        self.assertEqual(
            eval_papers._paper_url("biorxiv", "10.1101/2024.09.07.000001"),
            "https://doi.org/10.1101/2024.09.07.000001",
        )

    def test_medrxiv_uses_doi_resolver(self) -> None:
        self.assertEqual(
            eval_papers._paper_url("medrxiv", "10.1101/2024.09.07.000002"),
            "https://doi.org/10.1101/2024.09.07.000002",
        )

    def test_unknown_server_falls_back_to_doi(self) -> None:
        # Defensive: any future server defaults to the doi.org resolver.
        self.assertEqual(
            eval_papers._paper_url("chemrxiv", "10.26434/x"),
            "https://doi.org/10.26434/x",
        )


# ---------------------------------------------------------------------------
# ArtifactNameTests
# ---------------------------------------------------------------------------


class ArtifactNameTests(unittest.TestCase):
    def test_biorxiv_two_digit_week(self) -> None:
        self.assertEqual(
            eval_papers._artifact_name("biorxiv", "2026", "21"),
            "rxiv-eval-biorxiv-2026-w21",
        )

    def test_arxiv_zero_padded_week(self) -> None:
        self.assertEqual(
            eval_papers._artifact_name("arxiv", "2026", "01"),
            "rxiv-eval-arxiv-2026-w01",
        )

    def test_medrxiv(self) -> None:
        self.assertEqual(
            eval_papers._artifact_name("medrxiv", "2025", "53"),
            "rxiv-eval-medrxiv-2025-w53",
        )


# ---------------------------------------------------------------------------
# AppendStepSummaryTests
# ---------------------------------------------------------------------------


class AppendStepSummaryTests(unittest.TestCase):
    """`append_step_summary` mirrors `output/summary.md` into $GITHUB_STEP_SUMMARY.

    The function is the python-side replacement for inline shell that cat'd the
    summary into the workflow's step-summary page. Behavior matrix:
      - env var set + summary.md exists  -> append both summary body + artifact footer
      - env var unset                    -> no-op (no exception)
      - env var set to empty string      -> no-op
    """

    def _write_summary(self, output_dir: pathlib.Path, body: str) -> None:
        (output_dir / "summary.md").write_text(body)

    def test_appends_summary_and_artifact_footer_when_env_set(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            out = pathlib.Path(tmpdir) / "output"
            out.mkdir()
            self._write_summary(out, "# rxiv eval — biorxiv 2026-W21\n\nbody\n")
            step_summary = pathlib.Path(tmpdir) / "step_summary.md"
            step_summary.write_text("")  # GHA pre-creates this file
            with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(step_summary)}):
                eval_papers.append_step_summary(out, server="biorxiv", year="2026", week="21")
            content = step_summary.read_text()
            self.assertIn("# rxiv eval — biorxiv 2026-W21", content)
            self.assertIn("body", content)
            self.assertIn("rxiv-eval-biorxiv-2026-w21", content)

    def test_noop_when_env_unset(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            out = pathlib.Path(tmpdir) / "output"
            out.mkdir()
            self._write_summary(out, "anything\n")
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("GITHUB_STEP_SUMMARY", None)
                # Must not raise; must not write anywhere observable.
                eval_papers.append_step_summary(out, server="biorxiv", year="2026", week="21")

    def test_noop_when_env_empty_string(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            out = pathlib.Path(tmpdir) / "output"
            out.mkdir()
            self._write_summary(out, "anything\n")
            with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": ""}):
                eval_papers.append_step_summary(out, server="biorxiv", year="2026", week="21")

    def test_appends_instead_of_overwriting(self) -> None:
        # GHA may have prior step summary content from earlier steps; we must
        # not clobber it.
        with tempfile.TemporaryDirectory() as tmpdir:
            out = pathlib.Path(tmpdir) / "output"
            out.mkdir()
            self._write_summary(out, "new content\n")
            step_summary = pathlib.Path(tmpdir) / "step_summary.md"
            step_summary.write_text("pre-existing\n")
            with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(step_summary)}):
                eval_papers.append_step_summary(out, server="biorxiv", year="2026", week="21")
            content = step_summary.read_text()
            self.assertIn("pre-existing", content)
            self.assertIn("new content", content)


# ---------------------------------------------------------------------------
# WriteWorkflowOutputsTests
# ---------------------------------------------------------------------------


class WriteWorkflowOutputsTests(unittest.TestCase):
    """`write_workflow_outputs` writes a key=value file the YAML caller appends
    to `$GITHUB_OUTPUT`. One line per output, format `key=value\\n`."""

    def test_writes_relevant_count_and_artifact_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            out = pathlib.Path(tmpdir)
            eval_papers.write_workflow_outputs(
                out,
                relevant_count=7,
                artifact_name="rxiv-eval-biorxiv-2026-w21",
            )
            content = (out / ".workflow_outputs").read_text()
            lines = content.splitlines()
            self.assertIn("relevant_count=7", lines)
            self.assertIn("artifact_name=rxiv-eval-biorxiv-2026-w21", lines)

    def test_file_ends_with_newline(self) -> None:
        # GHA's $GITHUB_OUTPUT is parsed line-by-line; a trailing newline keeps
        # the last entry from being merged with the next step's output.
        with tempfile.TemporaryDirectory() as tmpdir:
            out = pathlib.Path(tmpdir)
            eval_papers.write_workflow_outputs(
                out, relevant_count=0, artifact_name="rxiv-eval-arxiv-2026-w01"
            )
            content = (out / ".workflow_outputs").read_text()
            self.assertTrue(content.endswith("\n"))


# ---------------------------------------------------------------------------
# RunRelevancePassTests
# ---------------------------------------------------------------------------


class RunRelevancePassTests(unittest.TestCase):
    """`_run_relevance_pass` must count how many LLM calls failed so the
    pipeline can distinguish a true-negative week from a rate-limited week
    (issue #6). Pre-fix it silently dropped failed papers via WARN+continue.
    """

    def setUp(self) -> None:
        # Default 0 so non-throttle tests don't pay the 1.5s/paper inter-call
        # gap. Throttle-specific tests override via their own patch.dict.
        self._env = patch.dict(os.environ, {"RXIV_EVAL_LLM_CALL_INTERVAL_SECS": "0"})
        self._env.start()
        self.addCleanup(self._env.stop)

    def _papers(self, n: int) -> list:
        return [
            eval_papers.Paper(
                date="2026-04-06",
                iso_week="15",
                doi=f"10.1101/2024.09.07.{i:06d}",
                version="1",
                category="microbiology",
                title=f"Paper {i}",
                authors="Doe, J.",
            )
            for i in range(n)
        ]

    def test_returns_relevant_list_and_call_failure_count(self) -> None:
        # is_relevant raises on the 2nd and 4th call -> 2 failures, 3 successes.
        papers = self._papers(5)
        call_count = {"n": 0}

        def fake_is_relevant(paper, abstract, *, model, system_prompt, output_dir=None, **kw):
            call_count["n"] += 1
            if call_count["n"] in (2, 4):
                raise RuntimeError("simulated 429")
            return eval_papers.Verdict(doi=paper.doi, relevant=True, raw="YES")

        with tempfile.TemporaryDirectory() as tmpdir:
            out = pathlib.Path(tmpdir)
            with (
                patch.object(eval_papers, "is_relevant", side_effect=fake_is_relevant),
            ):
                relevant, call_failures, decide_count = eval_papers._run_relevance_pass(
                    papers,
                    model="openai/gpt-4o-mini",
                    relevance_prompt="sys",
                    output_dir=out,
                )

        self.assertEqual(len(relevant), 3)
        self.assertEqual(call_failures, 2)
        self.assertEqual(decide_count, 0)

    def test_zero_failures_when_all_calls_succeed(self) -> None:
        papers = self._papers(3)
        fake_verdict = eval_papers.Verdict(doi="x", relevant=True, raw="YES")
        with tempfile.TemporaryDirectory() as tmpdir:
            out = pathlib.Path(tmpdir)
            with (
                patch.object(eval_papers, "is_relevant", return_value=fake_verdict),
            ):
                relevant, call_failures, decide_count = eval_papers._run_relevance_pass(
                    papers,
                    model="openai/gpt-4o-mini",
                    relevance_prompt="sys",
                    output_dir=out,
                )
        self.assertEqual(len(relevant), 3)
        self.assertEqual(call_failures, 0)
        self.assertEqual(decide_count, 0)

    def test_counts_decide_answered_papers_separately_from_chat(self) -> None:
        # decide() answered 2 papers directly (decided_by != "chat"); the
        # 3rd fell back to chat. decide_count must only count the former —
        # driven purely by each returned Verdict.decided_by, not by whether
        # decide_fn was passed in (is_relevant is mocked here, so decide_fn
        # is never actually invoked).
        papers = self._papers(3)
        verdicts = [
            eval_papers.Verdict(doi="a", relevant=True, raw="decide:True", decided_by="clef"),
            eval_papers.Verdict(doi="b", relevant=False, raw="decide:False", decided_by="clef"),
            eval_papers.Verdict(doi="c", relevant=True, raw="YES", decided_by="chat"),
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            out = pathlib.Path(tmpdir)
            with patch.object(eval_papers, "is_relevant", side_effect=verdicts):
                relevant, call_failures, decide_count = eval_papers._run_relevance_pass(
                    papers,
                    model="openai/gpt-4o-mini",
                    relevance_prompt="sys",
                    output_dir=out,
                )
        self.assertEqual(len(relevant), 2)
        self.assertEqual(call_failures, 0)
        self.assertEqual(decide_count, 2)

    def test_sleeps_between_calls_at_configured_interval(self) -> None:
        # 5 papers -> 4 sleeps (between, not after the last). The interval is
        # tunable via RXIV_EVAL_LLM_CALL_INTERVAL_SECS to fight steady-state
        # rate limits without forking the script.
        papers = self._papers(5)
        sleep_calls: list[float] = []
        fake_verdict = eval_papers.Verdict(doi="x", relevant=True, raw="YES")
        with tempfile.TemporaryDirectory() as tmpdir:
            out = pathlib.Path(tmpdir)
            with (
                patch.dict(os.environ, {"RXIV_EVAL_LLM_CALL_INTERVAL_SECS": "0.5"}),
                patch.object(eval_papers, "is_relevant", return_value=fake_verdict),
                patch("time.sleep", side_effect=lambda s: sleep_calls.append(s)),
            ):
                eval_papers._run_relevance_pass(
                    papers,
                    model="openai/gpt-4o-mini",
                    relevance_prompt="sys",
                    output_dir=out,
                )
        self.assertEqual(sleep_calls, [0.5, 0.5, 0.5, 0.5])

    def test_no_sleep_with_single_paper(self) -> None:
        # 1 paper -> 0 throttle sleeps (no inter-call gap to bridge).
        papers = self._papers(1)
        sleep_calls: list[float] = []
        fake_verdict = eval_papers.Verdict(doi="x", relevant=True, raw="YES")
        with tempfile.TemporaryDirectory() as tmpdir:
            out = pathlib.Path(tmpdir)
            with (
                patch.dict(os.environ, {"RXIV_EVAL_LLM_CALL_INTERVAL_SECS": "9.9"}),
                patch.object(eval_papers, "is_relevant", return_value=fake_verdict),
                patch("time.sleep", side_effect=lambda s: sleep_calls.append(s)),
            ):
                eval_papers._run_relevance_pass(
                    papers,
                    model="openai/gpt-4o-mini",
                    relevance_prompt="sys",
                    output_dir=out,
                )
        self.assertEqual(sleep_calls, [])

    def test_throttle_fires_even_on_call_failures(self) -> None:
        # If is_relevant raises, the throttle still sleeps before the next
        # call — keeping steady-state pacing under partial-failure runs.
        papers = self._papers(3)
        sleep_calls: list[float] = []

        def fake_is_relevant(paper, abstract, **kw):
            raise RuntimeError("simulated 429")

        with tempfile.TemporaryDirectory() as tmpdir:
            out = pathlib.Path(tmpdir)
            with (
                patch.dict(os.environ, {"RXIV_EVAL_LLM_CALL_INTERVAL_SECS": "0.25"}),
                patch.object(eval_papers, "is_relevant", side_effect=fake_is_relevant),
                patch("time.sleep", side_effect=lambda s: sleep_calls.append(s)),
            ):
                eval_papers._run_relevance_pass(
                    papers,
                    model="openai/gpt-4o-mini",
                    relevance_prompt="sys",
                    output_dir=out,
                )
        self.assertEqual(sleep_calls, [0.25, 0.25])


# ---------------------------------------------------------------------------
# WriteSummaryFailureRateTests
# ---------------------------------------------------------------------------


class ExtractFieldsRetryTests(unittest.TestCase):
    """An unparseable extraction reply gets one retry (qte77/gha-rxiv-paper-eval#111)."""

    def _extract(self, replies: list[str]):
        with patch.object(eval_papers, "gh_models_rest", side_effect=replies) as mock_call:
            ef = eval_papers.extract_fields("an abstract", model="m", system_prompt="p")
        return ef, mock_call

    def test_retries_once_on_parse_failure(self) -> None:
        ef, mock_call = self._extract(['{"summary": not quoted}', '{"summary": "S"}'])
        self.assertEqual(ef.summary, "S")
        self.assertNotIn("_raw", ef.model_dump())
        self.assertEqual(mock_call.call_count, 2)
        retry_prompt = mock_call.call_args_list[1].args[2]
        self.assertIn("an abstract", retry_prompt)
        self.assertIn("valid JSON", retry_prompt)

    def test_keeps_raw_when_retry_also_fails(self) -> None:
        ef, mock_call = self._extract(['{"summary": not quoted}', "still not json"])
        self.assertIn("_raw", ef.model_dump())
        self.assertEqual(mock_call.call_count, 2)

    def test_retry_call_error_keeps_first_unparseable_reply(self) -> None:
        # Reason: a failed retry call must still count as a parse failure,
        # not as an empty extraction (#111 yield figure).
        ef, mock_call = self._extract(['{"summary": not quoted}', RuntimeError("HTTP 500")])
        self.assertIn("_raw", ef.model_dump())
        self.assertEqual(mock_call.call_count, 2)

    def test_no_retry_when_first_reply_parses(self) -> None:
        ef, mock_call = self._extract(['{"summary": "S"}'])
        self.assertEqual(ef.summary, "S")
        self.assertEqual(mock_call.call_count, 1)


def _payload_of(mock_urlopen, index: int = -1) -> dict:
    return json.loads(mock_urlopen.call_args_list[index].args[0].data)


def _chat_reply(content: str) -> io.BytesIO:
    return _fake_response({"choices": [{"message": {"role": "assistant", "content": content}}]})


def _http_error(code: int, body: bytes = b"{}") -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url=eval_papers.GITHUB_MODELS_URL,
        code=code,
        msg="err",
        hdrs=None,  # type: ignore[arg-type]
        fp=io.BytesIO(body),
    )


class JsonModeRequestTests(unittest.TestCase):
    """`gh_models_rest(json_mode=True)` asks the provider for a JSON object (#111)."""

    def setUp(self) -> None:
        env = patch.dict(os.environ, {"GH_TOKEN": "fake-token"})
        env.start()
        self.addCleanup(env.stop)

    def _post(self, **kwargs) -> dict:
        with patch("urllib.request.urlopen", return_value=_yes_response()) as mock_urlopen:
            eval_papers.gh_models_rest("m", "s", "u", max_tokens=4, **kwargs)
        return _payload_of(mock_urlopen)

    def test_json_mode_adds_response_format_json_object(self) -> None:
        self.assertEqual(self._post(json_mode=True)["response_format"], {"type": "json_object"})

    def test_default_payload_has_no_response_format(self) -> None:
        self.assertNotIn("response_format", self._post())


class ExtractFieldsJsonModeTests(unittest.TestCase):
    """The extraction call opts into JSON mode via RXIV_EVAL_EXTRACTION_JSON_MODE (#111).

    Opt-in because Cloudflare's docs do not say whether `response_format` works
    through `/v1/chat/completions`; a 400/422 falls back to today's plain call.
    """

    def setUp(self) -> None:
        env = patch.dict(os.environ, {"GH_TOKEN": "fake-token"})
        env.start()
        self.addCleanup(env.stop)

    def _extract(self, side_effect, *, json_mode: bool):
        extra = {"RXIV_EVAL_EXTRACTION_JSON_MODE": "1"} if json_mode else {}
        with (
            patch.dict(os.environ, extra),
            patch("urllib.request.urlopen", side_effect=side_effect) as mock_urlopen,
        ):
            ef = eval_papers.extract_fields("an abstract", model="m", system_prompt="p")
        return ef, mock_urlopen

    def test_opt_in_sends_json_mode(self) -> None:
        ef, mock_urlopen = self._extract([_chat_reply('{"summary": "S"}')], json_mode=True)
        self.assertEqual(ef.summary, "S")
        self.assertEqual(_payload_of(mock_urlopen)["response_format"], {"type": "json_object"})

    def test_off_by_default(self) -> None:
        ef, mock_urlopen = self._extract([_chat_reply('{"summary": "S"}')], json_mode=False)
        self.assertEqual(ef.summary, "S")
        self.assertNotIn("response_format", _payload_of(mock_urlopen))

    def test_rejected_response_format_falls_back_to_plain_call(self) -> None:
        ef, mock_urlopen = self._extract(
            [_http_error(400, b"response_format unsupported"), _chat_reply('{"summary": "S"}')],
            json_mode=True,
        )
        self.assertEqual(ef.summary, "S")
        self.assertEqual(mock_urlopen.call_count, 2)
        self.assertIn("response_format", _payload_of(mock_urlopen, 0))
        self.assertNotIn("response_format", _payload_of(mock_urlopen, 1))

    def test_credential_error_is_not_retried_without_json_mode(self) -> None:
        with self.assertRaises(RuntimeError):
            self._extract([_http_error(401)], json_mode=True)

    def test_relevance_call_never_uses_json_mode(self) -> None:
        with (
            patch.dict(os.environ, {"RXIV_EVAL_EXTRACTION_JSON_MODE": "1"}),
            patch("urllib.request.urlopen", return_value=_yes_response()) as mock_urlopen,
        ):
            eval_papers.gh_models_rest("m", "s", "u", max_tokens=4)
        self.assertNotIn("response_format", _payload_of(mock_urlopen))


class RunExtractionPassCountTests(unittest.TestCase):
    """The extraction pass reports how many replies stayed unparseable."""

    def test_returns_extraction_and_parse_failure_counts(self) -> None:
        papers = [
            (eval_papers.Paper(
                date="2026-11-10", iso_week="45", doi="10.1/a", version="1",
                category="c", title="A", authors="X",
            ), "abs a"),
            (eval_papers.Paper(
                date="2026-11-10", iso_week="45", doi="10.1/b", version="1",
                category="c", title="B", authors="X",
            ), "abs b"),
        ]
        results = [
            eval_papers.ExtractedFields.model_validate({"_raw": "x"}),
            eval_papers.ExtractedFields.model_validate({"summary": "S"}),
        ]
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            patch.object(eval_papers, "extract_fields", side_effect=results),
        ):
            counts = eval_papers._run_extraction_pass(
                papers, server="arxiv", model="m", output_dir=pathlib.Path(tmpdir)
            )
        self.assertEqual(counts, (2, 1))


class WriteSummaryParseFailureTests(unittest.TestCase):
    """`summary.md` shows the extraction parse-failure yield (#111)."""

    def _summary(self, **kwargs) -> str:
        with tempfile.TemporaryDirectory() as tmpdir:
            out = pathlib.Path(tmpdir)
            eval_papers.write_summary(
                out, server="arxiv", year="2026", week="45", topic="t",
                total=100, after_prefilter=67, relevant=[], **kwargs,
            )
            return (out / "summary.md").read_text()

    def test_emits_parse_failure_line(self) -> None:
        content = self._summary(extractions=67, parse_failures=21)
        self.assertIn("Extraction parse failures: 21 / 67 (31 %)", content)

    def test_omits_parse_failure_line_without_extractions(self) -> None:
        self.assertNotIn("Extraction parse failures", self._summary())


class WriteSummaryFailureRateTests(unittest.TestCase):
    """`write_summary` must surface the LLM call-failure rate so a 100%-rate-
    limited week is visibly distinguishable from a true-negative week (#6).
    """

    def test_emits_call_failure_line(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            out = pathlib.Path(tmpdir)
            eval_papers.write_summary(
                out,
                server="biorxiv",
                year="2026",
                week="15",
                topic="anything",
                total=531,
                after_prefilter=424,
                relevant=[],
                call_failures=424,
            )
            content = (out / "summary.md").read_text()
            self.assertIn("LLM call failures: 424 / 424 (100 %)", content)

    def test_omits_call_failure_line_when_zero_after_prefilter(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            out = pathlib.Path(tmpdir)
            eval_papers.write_summary(
                out,
                server="biorxiv",
                year="2026",
                week="15",
                topic="anything",
                total=0,
                after_prefilter=0,
                relevant=[],
                call_failures=0,
            )
            content = (out / "summary.md").read_text()
            self.assertNotIn("LLM call failures", content)

    def test_omits_decide_line_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            out = pathlib.Path(tmpdir)
            eval_papers.write_summary(
                out, server="biorxiv", year="2026", week="15", topic="anything",
                total=5, after_prefilter=5, relevant=[],
            )
            content = (out / "summary.md").read_text()
            self.assertNotIn("Decided via decide()", content)

    def test_emits_decide_line_when_enabled_even_at_zero_count(self) -> None:
        # decide_enabled must show the line even when decide_count is 0 (every
        # call landed in review/escalate) — visibility into "it ran but never
        # acted" matters as much as the count itself.
        with tempfile.TemporaryDirectory() as tmpdir:
            out = pathlib.Path(tmpdir)
            eval_papers.write_summary(
                out, server="biorxiv", year="2026", week="15", topic="anything",
                total=5, after_prefilter=5, relevant=[],
                decide_enabled=True, decide_count=0,
            )
            content = (out / "summary.md").read_text()
            self.assertIn("Decided via decide(): 0 / 5", content)

    def test_emits_decide_line_with_nonzero_count(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            out = pathlib.Path(tmpdir)
            eval_papers.write_summary(
                out, server="biorxiv", year="2026", week="15", topic="anything",
                total=10, after_prefilter=10, relevant=[],
                decide_enabled=True, decide_count=7,
            )
            content = (out / "summary.md").read_text()
            self.assertIn("Decided via decide(): 7 / 10", content)

    def test_partial_failure_rate_rounds_to_nearest_percent(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            out = pathlib.Path(tmpdir)
            eval_papers.write_summary(
                out,
                server="biorxiv",
                year="2026",
                week="15",
                topic="anything",
                total=10,
                after_prefilter=10,
                relevant=[],
                call_failures=3,
            )
            content = (out / "summary.md").read_text()
            self.assertIn("LLM call failures: 3 / 10 (30 %)", content)


# ---------------------------------------------------------------------------
# MainExitCodeFailureRateTests
# ---------------------------------------------------------------------------


def _feed_csv(n: int) -> str:
    """Build a `n`-row biorxiv-format CSV fixture inline."""
    header = "Date,ISOWeek,DOI,Version,Category,Title,Authors,Abstract\n"
    rows = "".join(
        f"2026-04-06,15,10.1101/2024.09.07.{i:06d},1,microbiology,"
        f"Paper {i},Author {i}.,Stub abstract {i}.\n"
        for i in range(n)
    )
    return header + rows


class MainExitCodeFailureRateTests(unittest.TestCase):
    """When >50% of LLM calls fail (after retries), `main()` must exit non-zero
    so a 100%-rate-limited weekly run cannot pass CI as a true-negative (#6).
    Boundary: exactly 50% still exits 0 (strict greater-than threshold).
    """

    def setUp(self) -> None:
        self._env = patch.dict(
            os.environ,
            {
                "GH_TOKEN": "fake-token",
                "RXIV_EVAL_OFFLINE": "1",
                "RXIV_EVAL_STUB_MODE": "yes",
                "RXIV_EVAL_LLM_CALL_INTERVAL_SECS": "0",
                "RXIV_EVAL_RETRY_BASE_SECS": "0.01",
            },
        )
        self._env.start()
        self.addCleanup(self._env.stop)

    def _run_main_with_fixture(
        self, num_papers: int, num_failures: int, max_llm_calls: int = 0,
        summary: dict | None = None, categories: str = "microbiology",
    ) -> int:
        """Run `main()` against an inline `num_papers`-row feed, with
        `is_relevant` raising on the first `num_failures` papers.
        `summary["text"]` receives `summary.md` when a dict is passed.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            out = pathlib.Path(tmpdir)
            (out / "feed.csv").write_text(_feed_csv(num_papers))

            call_count = {"n": 0}

            def fake_is_relevant(paper, abstract, **kw):
                call_count["n"] += 1
                if call_count["n"] <= num_failures:
                    raise RuntimeError("simulated 429")
                return eval_papers.Verdict(doi=paper.doi, relevant=True, raw="YES")

            def fake_fetch_feed(feed_repo, server, year, week, dest):
                pass  # feed.csv already written above

            saved_argv = sys.argv[:]
            try:
                sys.argv = [
                    "eval_papers.py",
                    "--feed-repo", "any/repo",
                    "--topic", "test topic",
                    "--categories", categories,
                    "--max-papers", "0",
                    "--week", "15",  # explicit -> skip live feed discovery
                    "--output-dir", str(out),
                    "--max-llm-calls", str(max_llm_calls),
                ]
                with (
                    patch.object(eval_papers, "fetch_feed", side_effect=fake_fetch_feed),
                    patch.object(eval_papers, "is_relevant", side_effect=fake_is_relevant),
                ):
                    rc = eval_papers.main()
                if summary is not None:
                    summary["text"] = (out / "summary.md").read_text()
                return rc
            finally:
                sys.argv = saved_argv

    def test_returns_nonzero_when_failure_rate_above_threshold(self) -> None:
        # 3/5 = 60% > 50% -> exit 2
        rc = self._run_main_with_fixture(num_papers=5, num_failures=3)
        self.assertEqual(rc, 2)

    def test_returns_zero_at_exactly_fifty_percent(self) -> None:
        # 2/4 = 50% -> NOT > 50% -> exit 0
        rc = self._run_main_with_fixture(num_papers=4, num_failures=2)
        self.assertEqual(rc, 0)

    def test_returns_nonzero_when_feed_has_zero_total_rows(self) -> None:
        # The feed CSV itself has 0 rows *before* any filtering — likely an
        # empty/not-yet-published producer week or a fetch gone wrong, not a
        # true negative. Must fail loudly (a distinct exit code) instead of
        # succeeding silently as "0/0 relevant" indistinguishable from a
        # legitimately quiet week.
        rc = self._run_main_with_fixture(num_papers=0, num_failures=0)
        self.assertEqual(rc, 3)

    def test_returns_zero_when_category_filter_legitimately_empties_nonzero_feed(
        self,
    ) -> None:
        # 5 rows loaded (total > 0), but none match the category filter ->
        # after_prefilter == 0. This IS a legitimate true negative (nothing
        # in this week's feed matched), so it must stay rc == 0 and must not
        # raise ZeroDivisionError — the no-ZeroDivisionError guarantee the
        # old (now-renamed) zero-papers test protected, now that "total == 0"
        # on its own is a separate failure (see the test above).
        rc = self._run_main_with_fixture(
            num_papers=5, num_failures=0, categories="nonexistent-category",
        )
        self.assertEqual(rc, 0)

    def test_all_calls_failed_under_keyword_cap_returns_nonzero(self) -> None:
        # W42 shape: 3065 papers, --max-llm-calls 100, all 100 calls 401 ->
        # 100/3065 ≈ 3 % against the category count, so the run went green.
        # The rate must be measured against the calls actually made: 4/4.
        summary: dict = {}
        rc = self._run_main_with_fixture(
            num_papers=10, num_failures=4, max_llm_calls=4, summary=summary
        )
        self.assertEqual(rc, 2)
        self.assertIn("LLM call failures: 4 / 4 (100 %)", summary["text"])

    def test_minority_failures_under_keyword_cap_returns_zero(self) -> None:
        # 1 of 4 capped calls failed = 25 % -> exit 0
        rc = self._run_main_with_fixture(num_papers=10, num_failures=1, max_llm_calls=4)
        self.assertEqual(rc, 0)


# ---------------------------------------------------------------------------
# DefaultRelevancePromptTests
# ---------------------------------------------------------------------------


class DefaultRelevancePromptTests(unittest.TestCase):
    """Default relevance prompt must not bias the LLM toward NO on borderline
    methodology papers (#5). The pre-fix wording — "strict", "if and only if",
    "when uncertain, answer NO" — produced false negatives across multiple
    consumer repos. The replacement permits transferable methodology and tips
    borderline toward YES.
    """

    def test_drops_strict_framing(self) -> None:
        self.assertNotIn("strict", eval_papers.DEFAULT_RELEVANCE_PROMPT)

    def test_drops_if_and_only_if(self) -> None:
        self.assertNotIn("if and only if", eval_papers.DEFAULT_RELEVANCE_PROMPT)

    def test_drops_when_uncertain_answer_no(self) -> None:
        prompt_lower = eval_papers.DEFAULT_RELEVANCE_PROMPT.lower()
        self.assertNotIn("when uncertain, answer no", prompt_lower)

    def test_mentions_methodology(self) -> None:
        self.assertIn("methodology", eval_papers.DEFAULT_RELEVANCE_PROMPT.lower())

    def test_tips_borderline_toward_yes(self) -> None:
        prompt_lower = eval_papers.DEFAULT_RELEVANCE_PROMPT.lower()
        # Either "borderline" or "transferable" plus a "yes" lean; the exact
        # phrasing can evolve, but a tiebreaker toward YES must be present.
        self.assertIn("borderline", prompt_lower)
        self.assertIn("yes", prompt_lower)

    def test_preserves_topic_placeholder(self) -> None:
        # `{topic}` is consumed by `.format(topic=args.topic)` at runtime —
        # losing it breaks the user-facing CLI contract.
        self.assertIn("{topic}", eval_papers.DEFAULT_RELEVANCE_PROMPT)

    def test_preserves_yes_or_no_response_contract(self) -> None:
        # `is_relevant` parses the response by looking at the first token; the
        # prompt must still ask for a YES/NO answer.
        self.assertIn("YES or NO", eval_papers.DEFAULT_RELEVANCE_PROMPT)


# ---------------------------------------------------------------------------
# KeywordPrefilterTests
# ---------------------------------------------------------------------------


class KeywordPrefilterTests(unittest.TestCase):
    """The `--max-llm-calls` keyword pre-filter caps how many papers reach the
    LLM by ranking survivors on topic-keyword overlap, so a consumer can stay
    under a provider's daily quota without picking the first N in CSV order
    (#7). Scoring includes the CSV-supplied abstract (#68).
    """

    def _paper(self, *, doi: str = "10.1101/x", title: str = "", category: str = "biophysics",
               abstract: str = "") -> eval_papers.Paper:
        return eval_papers.Paper(
            date="2026-04-06", iso_week="15", doi=doi, version="1",
            category=category, title=title, authors="Doe, J.", abstract=abstract,
        )

    def test_topic_keywords_drops_stopwords_and_short_tokens(self) -> None:
        # "and" is a stopword; "AMP" (3 chars) is dropped by the >3 length
        # rule — the known acronym gap tracked in #63, intentionally deferred.
        self.assertEqual(
            eval_papers._topic_keywords("antimicrobial peptides and AMP docking"),
            {"antimicrobial", "peptides", "docking"},
        )

    def test_keyword_score_counts_abstract_terms(self) -> None:
        # #68: score must read the CSV abstract, not just title+category.
        vocab = {"docking", "kinase"}
        paper = self._paper(
            title="A study of binding",
            category="biophysics",
            abstract="We performed docking against a kinase target.",
        )
        self.assertEqual(eval_papers._keyword_score(paper, vocab), 2)

    def test_prefilter_keeps_highest_scoring_n(self) -> None:
        topic = "antimicrobial peptide docking simulation"
        high = self._paper(doi="hi", title="antimicrobial peptide docking", abstract="simulation")
        mid = self._paper(doi="mid", title="antimicrobial study", abstract="")
        low = self._paper(doi="low", title="unrelated work", abstract="about cats")
        result = eval_papers._keyword_prefilter([low, mid, high], topic, max_llm_calls=2)
        self.assertEqual([p.doi for p in result], ["hi", "mid"])

    def test_prefilter_is_noop_when_cap_zero(self) -> None:
        # Backwards-compat acceptance from #7: max_llm_calls=0 -> unchanged.
        papers = [self._paper(doi="a"), self._paper(doi="b")]
        self.assertIs(eval_papers._keyword_prefilter(papers, "topic", max_llm_calls=0), papers)


# ---------------------------------------------------------------------------
# ResolveYearWeekTests
# ---------------------------------------------------------------------------


class ResolveYearWeekTests(unittest.TestCase):
    """Empty year/week must resolve to the newest week the feed has actually
    published — discovered by listing `data/<server>/`, not derived from the
    calendar. The feed's publish cadence lags by a variable amount (1-2+ ISO
    weeks for biorxiv), so any date-based guess routinely 404s (#61, #69).
    Explicit weeks are still honored verbatim.
    """

    def test_numeric_names_keeps_only_digit_names_and_strips_suffix(self) -> None:
        entries = [
            {"name": "9.csv"}, {"name": "13.csv"}, {"name": "24.csv"},
            {"name": "index.json"},  # ignored: doesn't match <digits>.csv
        ]
        self.assertEqual(eval_papers._numeric_names(entries, ".csv"), ["9", "13", "24"])

    def test_discovery_raises_when_no_week_is_listed(self) -> None:
        listings = [[{"name": "2026", "type": "dir"}], [{"name": "README.md"}]]
        with (
            patch.object(eval_papers, "_gh_api_json", side_effect=listings),
            self.assertRaises(SystemExit),
        ):
            eval_papers.resolve_year_week(
                "", "", feed_repo="x/y", server="biorxiv", today=dt.date(2026, 11, 24)
            )

    def test_explicit_week_is_honored_without_feed_lookup(self) -> None:
        # Week given -> no discovery (no _gh_api_json call), year passes through,
        # week zero-padded. Patch _gh_api_json to assert it is NOT consulted.
        with patch.object(eval_papers, "_gh_api_json", side_effect=AssertionError):
            yw = eval_papers.resolve_year_week("2026", "7", feed_repo="x/y", server="biorxiv")
        self.assertEqual(yw, ("2026", "07"))

    def test_empty_week_discovers_newest_published_year_and_week(self) -> None:
        listings = [
            [{"name": "2025", "type": "dir"}, {"name": "2026", "type": "dir"}],
            [{"name": "13.csv"}, {"name": "24.csv"}, {"name": "9.csv"}],
        ]
        with patch.object(eval_papers, "_gh_api_json", side_effect=listings):
            yw = eval_papers.resolve_year_week(
                "", "", feed_repo="x/y", server="biorxiv", today=dt.date(2026, 11, 24)
            )
        self.assertEqual(yw, ("2026", "24"))

    def test_empty_week_skips_the_in_progress_week_stub(self) -> None:
        # Run 45361682209 (Tue 2026-11-24, ISO W48): the feed seeds a
        # header-only 48.csv at week start, so the newest file is not a
        # completed week. Discovery must pick W47, which has the rows.
        listings = [
            [{"name": "2026", "type": "dir"}],
            [{"name": "46.csv"}, {"name": "47.csv"}, {"name": "48.csv"}],
        ]
        with patch.object(eval_papers, "_gh_api_json", side_effect=listings):
            yw = eval_papers.resolve_year_week(
                "", "", feed_repo="x/y", server="biorxiv", today=dt.date(2026, 11, 24)
            )
        self.assertEqual(yw, ("2026", "47"))

    def test_stub_of_a_completed_week_is_still_picked(self) -> None:
        # Outage replay, Tue 2026-11-17 (W47): the newest file is a W46 stub
        # whose rows never landed. Discovery must return it (not fall back to
        # W45) so the 0-row guard fails the run instead of going green.
        listings = [
            [{"name": "2026", "type": "dir"}],
            [{"name": "45.csv"}, {"name": "46.csv"}],
        ]
        with patch.object(eval_papers, "_gh_api_json", side_effect=listings):
            yw = eval_papers.resolve_year_week(
                "", "", feed_repo="x/y", server="biorxiv", today=dt.date(2026, 11, 17)
            )
        self.assertEqual(yw, ("2026", "46"))

    def test_year_rollover_falls_back_to_the_previous_year(self) -> None:
        # Tue 2027-01-05 is ISO 2027-W01: the new year holds only the W01
        # stub, so the newest completed week is 2026-W53.
        listings = [
            [{"name": "2026", "type": "dir"}, {"name": "2027", "type": "dir"}],
            [{"name": "1.csv"}],
            [{"name": "52.csv"}, {"name": "53.csv"}],
        ]
        with patch.object(eval_papers, "_gh_api_json", side_effect=listings):
            yw = eval_papers.resolve_year_week(
                "", "", feed_repo="x/y", server="biorxiv", today=dt.date(2027, 1, 5)
            )
        self.assertEqual(yw, ("2026", "53"))

    def test_explicit_year_does_not_fall_back(self) -> None:
        # A year the caller gave is kept: no completed week in it is an error.
        listings = [[{"name": "1.csv"}]]
        with (
            patch.object(eval_papers, "_gh_api_json", side_effect=listings),
            self.assertRaises(SystemExit),
        ):
            eval_papers.resolve_year_week(
                "2027", "", feed_repo="x/y", server="biorxiv", today=dt.date(2027, 1, 5)
            )


# ---------------------------------------------------------------------------
# ApiBaseOverrideTests
# ---------------------------------------------------------------------------


class ApiBaseOverrideTests(unittest.TestCase):
    """`RXIV_EVAL_API_BASE` (workflow input `api_base`) lets a caller point
    at any OpenAI-compatible provider (Cloudflare Workers AI, OpenRouter,
    Cerebras, ...) now that GitHub Models is retired (#81, #82). It takes
    priority over `RXIV_EVAL_MODELS_URL` and the script appends the fixed
    `/chat/completions` path.
    """

    def setUp(self) -> None:
        self._env = patch.dict(os.environ, {"GH_TOKEN": "fake-token"})
        self._env.start()
        self.addCleanup(self._env.stop)

    def test_api_base_overrides_models_url(self) -> None:
        with (
            patch.dict(
                os.environ,
                {"RXIV_EVAL_API_BASE": "https://api.cloudflare.com/client/v4/accounts/x/ai/v1"},
            ),
            patch("urllib.request.urlopen", return_value=_yes_response()) as mock_urlopen,
        ):
            eval_papers.gh_models_rest(
                model="@cf/meta/llama-3.3-70b-instruct-fp8-fast",
                system_prompt="s",
                user_prompt="u",
                max_tokens=4,
            )
        self.assertEqual(
            mock_urlopen.call_args.args[0].full_url,
            "https://api.cloudflare.com/client/v4/accounts/x/ai/v1/chat/completions",
        )

    def test_api_base_strips_trailing_slash(self) -> None:
        with (
            patch.dict(os.environ, {"RXIV_EVAL_API_BASE": "https://api.example/v1/"}),
            patch("urllib.request.urlopen", return_value=_yes_response()) as mock_urlopen,
        ):
            eval_papers.gh_models_rest(
                model="m", system_prompt="s", user_prompt="u", max_tokens=4
            )
        self.assertEqual(
            mock_urlopen.call_args.args[0].full_url, "https://api.example/v1/chat/completions"
        )

    def test_empty_api_base_keeps_models_url_default(self) -> None:
        with patch("urllib.request.urlopen", return_value=_yes_response()) as mock_urlopen:
            eval_papers.gh_models_rest(
                model="m", system_prompt="s", user_prompt="u", max_tokens=4
            )
        self.assertEqual(mock_urlopen.call_args.args[0].full_url, eval_papers.GITHUB_MODELS_URL)


# ---------------------------------------------------------------------------
# LlmApiKeyBearerTests
# ---------------------------------------------------------------------------


class LlmApiKeyBearerTests(unittest.TestCase):
    """`RXIV_EVAL_LLM_API_KEY` (workflow secret `llm-api-key`) lets a caller
    supply a provider-specific bearer token instead of reusing `GH_TOKEN`,
    which authenticates the unrelated `gh api` feed fetch.
    """

    def setUp(self) -> None:
        self._env = patch.dict(os.environ, {"GH_TOKEN": "fake-gh-token"})
        self._env.start()
        self.addCleanup(self._env.stop)

    def test_llm_api_key_used_as_bearer_when_set(self) -> None:
        with (
            patch.dict(os.environ, {"RXIV_EVAL_LLM_API_KEY": "cf-api-token"}),
            patch("urllib.request.urlopen", return_value=_yes_response()) as mock_urlopen,
        ):
            eval_papers.gh_models_rest(
                model="m", system_prompt="s", user_prompt="u", max_tokens=4
            )
        request = mock_urlopen.call_args.args[0]
        self.assertEqual(request.get_header("Authorization"), "Bearer cf-api-token")

    def test_falls_back_to_gh_token_when_llm_api_key_unset(self) -> None:
        with patch("urllib.request.urlopen", return_value=_yes_response()) as mock_urlopen:
            eval_papers.gh_models_rest(
                model="m", system_prompt="s", user_prompt="u", max_tokens=4
            )
        request = mock_urlopen.call_args.args[0]
        self.assertEqual(request.get_header("Authorization"), "Bearer fake-gh-token")


# ---------------------------------------------------------------------------
# ClearProviderErrorTests
# ---------------------------------------------------------------------------


class ClearProviderErrorTests(unittest.TestCase):
    """A retired/misconfigured OpenAI-compatible endpoint must fail with a
    clear, token-free `RuntimeError` naming the host — never a raw
    `JSONDecodeError`/`KeyError` escaping to crash the whole run (#81, #82).
    """

    def setUp(self) -> None:
        self._env = patch.dict(
            os.environ,
            {"GH_TOKEN": "super-secret-token", "RXIV_EVAL_RETRY_BASE_SECS": "0.01"},
        )
        self._env.start()
        self.addCleanup(self._env.stop)

    def test_empty_response_body_raises_clear_runtime_error(self) -> None:
        with (
            patch("urllib.request.urlopen", return_value=io.BytesIO(b"")),
            self.assertRaises(RuntimeError) as ctx,
        ):
            eval_papers.gh_models_rest(
                model="m", system_prompt="s", user_prompt="u", max_tokens=4
            )
        self.assertIn("models.github.ai", str(ctx.exception))

    def test_non_json_response_body_raises_clear_runtime_error(self) -> None:
        with (
            patch("urllib.request.urlopen", return_value=io.BytesIO(b"<html>Gone</html>")),
            self.assertRaises(RuntimeError) as ctx,
        ):
            eval_papers.gh_models_rest(
                model="m", system_prompt="s", user_prompt="u", max_tokens=4
            )
        self.assertIn("models.github.ai", str(ctx.exception))

    def test_response_missing_choices_raises_clear_runtime_error(self) -> None:
        with (
            patch("urllib.request.urlopen", return_value=_fake_response({"error": "nope"})),
            self.assertRaises(RuntimeError) as ctx,
        ):
            eval_papers.gh_models_rest(
                model="m", system_prompt="s", user_prompt="u", max_tokens=4
            )
        self.assertIn("models.github.ai", str(ctx.exception))

    def test_error_message_never_contains_bearer_token(self) -> None:
        with (
            patch("urllib.request.urlopen", return_value=io.BytesIO(b"not json")),
            self.assertRaises(RuntimeError) as ctx,
        ):
            eval_papers.gh_models_rest(
                model="m", system_prompt="s", user_prompt="u", max_tokens=4
            )
        self.assertNotIn("super-secret-token", str(ctx.exception))


# ---------------------------------------------------------------------------
# PermanentHttpErrorTests
# ---------------------------------------------------------------------------


class PermanentHttpErrorTests(unittest.TestCase):
    """410 (Gone), 401, and 403 are permanent provider/credential failures —
    GitHub Models' 2026-07-30 retirement surfaces as 410. They must not be
    retried and the message must say so, distinct from a transient 429/5xx.
    """

    def setUp(self) -> None:
        self._env = patch.dict(
            os.environ,
            {"GH_TOKEN": "super-secret-token", "RXIV_EVAL_RETRY_BASE_SECS": "0.01"},
        )
        self._env.start()
        self.addCleanup(self._env.stop)

    def test_410_is_not_retried_and_message_says_invalid(self) -> None:
        with (
            patch("urllib.request.urlopen", side_effect=_http_error(410)) as mock_open,
            self.assertRaises(RuntimeError) as ctx,
        ):
            eval_papers.gh_models_rest(
                model="m", system_prompt="s", user_prompt="u", max_tokens=4
            )
        self.assertEqual(mock_open.call_count, 1)
        msg = str(ctx.exception).lower()
        self.assertIn("410", msg)
        self.assertIn("invalid", msg)

    def test_401_is_not_retried(self) -> None:
        with (
            patch("urllib.request.urlopen", side_effect=_http_error(401)) as mock_open,
            self.assertRaises(RuntimeError),
        ):
            eval_papers.gh_models_rest(
                model="m", system_prompt="s", user_prompt="u", max_tokens=4
            )
        self.assertEqual(mock_open.call_count, 1)

    def test_403_is_not_retried(self) -> None:
        with (
            patch("urllib.request.urlopen", side_effect=_http_error(403)) as mock_open,
            self.assertRaises(RuntimeError),
        ):
            eval_papers.gh_models_rest(
                model="m", system_prompt="s", user_prompt="u", max_tokens=4
            )
        self.assertEqual(mock_open.call_count, 1)

    def test_error_message_names_host(self) -> None:
        with (
            patch("urllib.request.urlopen", side_effect=_http_error(410)),
            self.assertRaises(RuntimeError) as ctx,
        ):
            eval_papers.gh_models_rest(
                model="m", system_prompt="s", user_prompt="u", max_tokens=4
            )
        self.assertIn("models.github.ai", str(ctx.exception))


class ExtractFieldsFenceTests(unittest.TestCase):
    """Models often wrap JSON in a ```json fence; the parser must accept it."""

    def _extract(self, raw: str):
        with patch.object(eval_papers, "gh_models_rest", return_value=raw):
            return eval_papers.extract_fields("an abstract", model="m", system_prompt="p")

    def test_parses_fenced_json(self) -> None:
        ef = self._extract('```json\n{"summary": "S", "methods": ["m1"]}\n```')
        self.assertEqual(ef.summary, "S")
        self.assertEqual(ef.methods, ["m1"])
        self.assertNotIn("_raw", ef.model_dump())

    def test_parses_bare_fence(self) -> None:
        self.assertEqual(self._extract('```\n{"summary": "S"}\n```').summary, "S")

    def test_tolerates_raw_newline_in_string(self) -> None:
        self.assertEqual(self._extract('{"summary": "a\nb"}').summary, "a\nb")

    def test_unparseable_reply_kept_as_raw(self) -> None:
        ef = self._extract('```json\n{"summary": not quoted}\n```')
        self.assertEqual(ef.summary, "")
        self.assertIn("_raw", ef.model_dump())


class WritePapersFormulaGuardTests(unittest.TestCase):
    """`write_papers` must not emit cells a spreadsheet would run as a formula (CWE-1236).

    Title, Authors and Abstract come from public preprint metadata, and
    relevant.csv ships as a build artifact that people open in spreadsheets.
    """

    def _write_and_read(self, **overrides: str) -> dict:
        fields = {
            "Date": "2026-12-29", "ISOWeek": "52", "DOI": "10.1101/2026.12.01.000001",
            "Version": "1", "Category": "bioinformatics", "Title": "A plain title",
            "Authors": "Doe, J.", "Abstract": "Plain abstract.",
        }
        fields.update(overrides)
        with tempfile.TemporaryDirectory() as tmp:
            dest = pathlib.Path(tmp) / "relevant.csv"
            eval_papers.write_papers([eval_papers.Paper.model_validate(fields)], dest)
            with dest.open(newline="") as f:
                return next(csv.DictReader(f))

    def test_formula_leading_characters_are_prefixed_with_a_quote(self) -> None:
        for lead in ("=", "+", "-", "@", "\uff1d", "\uff0b", "\uff0d", "\uff20", "\t", "\r", "\n"):
            with self.subTest(lead=repr(lead)):
                row = self._write_and_read(Title=f"{lead}HYPERLINK(\"http://x\")")
                self.assertEqual(row["Title"], f"'{lead}HYPERLINK(\"http://x\")")

    def test_guard_applies_to_authors_and_abstract(self) -> None:
        row = self._write_and_read(Authors="=cmd|' /C calc'!A0", Abstract="@SUM(1+1)")
        self.assertEqual(row["Authors"], "'=cmd|' /C calc'!A0")
        self.assertEqual(row["Abstract"], "'@SUM(1+1)")

    def test_ordinary_cells_are_unchanged(self) -> None:
        row = self._write_and_read()
        self.assertEqual(row["Title"], "A plain title")
        self.assertEqual(row["DOI"], "10.1101/2026.12.01.000001")
        self.assertEqual(row["Date"], "2026-12-29")
        self.assertEqual(row["Abstract"], "Plain abstract.")

    def test_formula_character_inside_a_cell_is_unchanged(self) -> None:
        row = self._write_and_read(Title="Effects of x=y on cell growth")
        self.assertEqual(row["Title"], "Effects of x=y on cell growth")


if __name__ == "__main__":
    unittest.main()
