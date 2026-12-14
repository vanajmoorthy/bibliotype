"""Tests for the LiteLLM multi-provider fallback layer (`core/services/_llm.py`)
and the two adapters that route through it. All LiteLLM calls are mocked — no
network per the CLAUDE.md testing rules.
"""

from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, TestCase, override_settings

from core.services import _llm
from core.services.llm_service import (
    VIBE_EXAMPLES,
    _vibe_facts,
    create_vibe_prompt,
    generate_vibe_with_llm,
    vibe_problems,
)
from core.services.publisher_service import research_publisher_identity


def _completion_response(content):
    """Minimal OpenAI-shaped object as LiteLLM's completion() returns."""
    message = MagicMock()
    message.content = content
    choice = MagicMock()
    choice.message = message
    response = MagicMock()
    response.choices = [choice]
    return response


@override_settings(
    LLM_MODELS="groq/llama-3.3-70b,cerebras/llama-3.3-70b,gemini/gemini-flash-lite-latest",
    GROQ_API_KEY="test-groq-key",
    CEREBRAS_API_KEY="",
    GEMINI_API_KEY="",
    LLM_NUM_RETRIES=1,
    LLM_TIMEOUT_SECONDS=20,
)
class GenerateJsonTests(TestCase):
    def test_no_key_short_circuits(self):
        with override_settings(GROQ_API_KEY="", CEREBRAS_API_KEY="", GEMINI_API_KEY=""):
            self.assertFalse(_llm.is_configured())
            with patch("core.services._llm.completion") as mock_completion:
                self.assertIsNone(_llm.generate_json("hi"))
                mock_completion.assert_not_called()

    def test_configured_when_any_chain_provider_has_key(self):
        self.assertTrue(_llm.is_configured())

    def test_happy_path_passes_chain_and_parses(self):
        resp = _completion_response('{"vibe_phrases": ["a wry sentence"]}')
        with patch("core.services._llm.completion", return_value=resp) as mock_completion:
            data = _llm.generate_json("prompt")
        self.assertEqual(data, {"vibe_phrases": ["a wry sentence"]})
        _, kwargs = mock_completion.call_args
        self.assertEqual(kwargs["model"], "groq/llama-3.3-70b")
        self.assertEqual(kwargs["fallbacks"], ["cerebras/llama-3.3-70b", "gemini/gemini-flash-lite-latest"])
        self.assertEqual(kwargs["num_retries"], 1)

    def test_fenced_json_is_recovered(self):
        resp = _completion_response('```json\n{"a": 1}\n```')
        with patch("core.services._llm.completion", return_value=resp):
            self.assertEqual(_llm.generate_json("p"), {"a": 1})

    def test_prose_wrapped_json_is_recovered(self):
        resp = _completion_response('Sure! Here you go: {"a": 1} — hope that helps')
        with patch("core.services._llm.completion", return_value=resp):
            self.assertEqual(_llm.generate_json("p"), {"a": 1})

    def test_unparseable_output_returns_none(self):
        resp = _completion_response("I cannot help with that.")
        with patch("core.services._llm.completion", return_value=resp):
            self.assertIsNone(_llm.generate_json("p"))

    def test_all_providers_failing_returns_none(self):
        # Simulates LiteLLM raising after every model in the chain 429s/errors.
        with patch("core.services._llm.completion", side_effect=Exception("all providers exhausted")):
            self.assertIsNone(_llm.generate_json("p"))

    def test_empty_model_chain_returns_none(self):
        with override_settings(LLM_MODELS=""):
            with patch("core.services._llm.completion") as mock_completion:
                self.assertIsNone(_llm.generate_json("p"))
                mock_completion.assert_not_called()


@override_settings(
    LLM_MODELS="groq/llama-3.3-70b,gemini/gemini-flash-lite-latest",
    GROQ_API_KEY="test-groq-key",
    CEREBRAS_API_KEY="",
    GEMINI_API_KEY="",
)
class CompleteJsonMetadataTests(TestCase):
    def test_reports_the_fallback_model_that_answered(self):
        resp = _completion_response('{"a": 1}')
        resp.model = "gemini-flash-lite-latest"
        resp._hidden_params = {"custom_llm_provider": "gemini"}
        with patch("core.services._llm.completion", return_value=resp):
            result = _llm.complete_json("p")
        self.assertEqual(result.data, {"a": 1})
        self.assertEqual(result.provider, "gemini")
        self.assertEqual(result.model, "gemini/gemini-flash-lite-latest")
        self.assertEqual(result.response_chars, len('{"a": 1}'))
        self.assertEqual(result.error_type, "")

    def test_falls_back_to_primary_when_response_lacks_metadata(self):
        with patch("core.services._llm.completion", return_value=_completion_response('{"a": 1}')):
            result = _llm.complete_json("p")
        self.assertEqual(result.provider, "groq")
        self.assertEqual(result.model, "groq/llama-3.3-70b")

    def test_error_types(self):
        with patch("core.services._llm.completion", side_effect=TimeoutError("slow")):
            self.assertEqual(_llm.complete_json("p").error_type, "TimeoutError")
        with patch("core.services._llm.completion", return_value=_completion_response("nope")):
            self.assertEqual(_llm.complete_json("p").error_type, "JSONDecodeError")
        with override_settings(GROQ_API_KEY=""):
            self.assertEqual(_llm.complete_json("p").error_type, "NotConfigured")


CLEAN = "knows every fictional royal family tree and not a single real one"


def _result(data=None, error_type="", **kwargs):
    defaults = {"model": "groq/llama-3.3-70b", "provider": "groq", "latency_ms": 120, "response_chars": 40}
    return _llm.LLMResult(data=data, error_type=error_type, **{**defaults, **kwargs})


@patch("core.services.llm_service.track_vibe_generation_failed")
@patch("core.services.llm_service.track_vibe_generation_completed")
class VibeAdapterTests(TestCase):
    def test_returns_first_phrase_and_tracks_the_answering_provider(self, mock_done, mock_failed):
        result = _result({"vibe_phrases": ["one", "two"]}, model="gemini/flash", provider="gemini")
        with patch("core.services._llm.complete_json", return_value=result):
            self.assertEqual(generate_vibe_with_llm({"reader_type": "x"}), ["one"])
        kwargs = mock_done.call_args.kwargs
        self.assertEqual((kwargs["provider"], kwargs["model"]), ("gemini", "gemini/flash"))
        self.assertEqual(kwargs["latency_ms"], 120)
        mock_failed.assert_not_called()

    def test_none_and_tracked_on_failure(self, mock_done, mock_failed):
        with patch("core.services._llm.complete_json", return_value=_result(error_type="RateLimitError")):
            self.assertIsNone(generate_vibe_with_llm({"reader_type": "x"}))
        self.assertEqual(mock_failed.call_args.kwargs["error_type"], "RateLimitError")
        mock_done.assert_not_called()

    def test_none_and_tracked_on_unexpected_shape(self, mock_done, mock_failed):
        for data in ({"vibe_phrases": "not a list"}, {"vibe_phrases": []}, ["a list"]):
            with patch("core.services._llm.complete_json", return_value=_result(data)):
                self.assertIsNone(generate_vibe_with_llm({"reader_type": "x"}))
        self.assertEqual(mock_failed.call_count, 3)
        self.assertEqual(mock_failed.call_args.kwargs["error_type"], "UnexpectedFormat")
        mock_done.assert_not_called()

    def test_rule_breaking_pick_is_swapped_for_a_clean_candidate(self, mock_done, mock_failed):
        data = {
            "candidates": ["you read far too many books about dragons and court politics", CLEAN, "x"],
            "vibe_phrases": ["you read far too many books about dragons and court politics"],
        }
        with patch("core.services._llm.complete_json", return_value=_result(data)) as mock_llm:
            self.assertEqual(generate_vibe_with_llm({"reader_type": "x"}), [CLEAN])
        mock_llm.assert_called_once()

    def test_pick_is_normalised(self, mock_done, mock_failed):
        data = {"vibe_phrases": [f'"{CLEAN.capitalize()}."']}
        with patch("core.services._llm.complete_json", return_value=_result(data)):
            self.assertEqual(generate_vibe_with_llm({"reader_type": "x"}), [CLEAN])

    def test_retries_once_when_every_line_breaks_a_rule(self, mock_done, mock_failed):
        bad = _result({"vibe_phrases": ["reading about dragons while the soup goes cold on the hob"]})
        good = _result({"vibe_phrases": [CLEAN]}, model="gemini/retry", provider="gemini")
        with patch("core.services._llm.complete_json", side_effect=[bad, good]) as mock_llm:
            self.assertEqual(generate_vibe_with_llm({"reader_type": "x"}), [CLEAN])
        self.assertIn("second clause", mock_llm.call_args_list[1].args[0])
        self.assertEqual(mock_done.call_args.kwargs["model"], "gemini/retry")

    def test_keeps_the_original_when_the_retry_also_breaks_rules(self, mock_done, mock_failed):
        bad = _result({"vibe_phrases": ["reading about dragons while the soup goes cold on the hob"]})
        with patch("core.services._llm.complete_json", side_effect=[bad, _result(error_type="RateLimitError")]):
            self.assertEqual(
                generate_vibe_with_llm({"reader_type": "x"}),
                ["reading about dragons while the soup goes cold on the hob"],
            )
        mock_done.assert_called_once()
        mock_failed.assert_not_called()

    def test_unconfigured_is_not_tracked_as_a_failure(self, mock_done, mock_failed):
        with patch("core.services._llm.complete_json", return_value=_result(error_type="NotConfigured")):
            self.assertIsNone(generate_vibe_with_llm({"reader_type": "x"}))
        mock_failed.assert_not_called()


class PublisherAdapterTests(TestCase):
    def _wiki_session(self):
        session = MagicMock()
        wiki_resp = MagicMock()
        wiki_resp.status_code = 200
        wiki_resp.json.return_value = {
            "extract": "Viking Press is an American imprint of Penguin.",
            "title": "Viking Press",
        }
        session.get.return_value = wiki_resp
        return session

    @override_settings(GROQ_API_KEY="test-groq-key", CEREBRAS_API_KEY="", GEMINI_API_KEY="")
    def test_maps_llm_findings(self):
        llm_out = {
            "is_mainstream": True,
            "parent_company_name": "Penguin Random House",
            "reasoning": "Viking is an imprint of Penguin Random House.",
        }
        with patch("core.services._llm.generate_json", return_value=llm_out):
            findings = research_publisher_identity("Graywolf Press", self._wiki_session())
        self.assertTrue(findings["is_mainstream"])
        self.assertEqual(findings["parent_company_name"], "Penguin Random House")
        self.assertIsNone(findings["error"])

    @override_settings(GROQ_API_KEY="test-groq-key", CEREBRAS_API_KEY="", GEMINI_API_KEY="")
    def test_error_when_llm_returns_none(self):
        with patch("core.services._llm.generate_json", return_value=None):
            findings = research_publisher_identity("Graywolf Press", self._wiki_session())
        self.assertFalse(findings["is_mainstream"])
        self.assertIsNotNone(findings["error"])

    @override_settings(GROQ_API_KEY="", CEREBRAS_API_KEY="", GEMINI_API_KEY="")
    def test_no_key_sets_error_before_network(self):
        session = MagicMock()
        findings = research_publisher_identity("Graywolf Press", session)
        self.assertIn("No LLM provider", findings["error"])
        session.get.assert_not_called()


class VibePromptTests(SimpleTestCase):
    """The prompt only passes on facts that set this reader apart."""

    COMMUNITY = {"avg_books_per_year": 14, "avg_book_length": 350, "avg_publish_year": 1990}

    def _dna(self, **overrides):
        dna = {
            "reader_type": "Fantasy Fanatic",
            "top_genres": [["fantasy", 30], ["science fiction", 12]],
            "top_authors": [["Some Author", 6]],
            "user_stats": {"avg_books_per_year": 14, "avg_book_length": 360, "avg_publish_year": 1995},
            "community_averages": self.COMMUNITY,
            "longest_book": {"title": "Big Book", "page_count": 700},
            "average_rating_overall": 3.9,
            "avg_rating_difference": 0.4,
            "controversial_books_count": 20,
            "top_controversial_books": [{"Title": "Hyped Book", "my_rating": 1.0, "average_rating": 4.2}],
            "mainstream_score_percent": 50,
            "most_niche_book": {"title": "Obscure Book"},
            "reader_type_csv_context": {"reread_count": 0},
        }
        dna.update(overrides)
        return dna

    def test_an_unremarkable_reader_gets_no_stat_facts(self):
        facts = _vibe_facts(self._dna())
        self.assertEqual([f.split(":")[0] for f in facts], ["Top genres", "Most-read authors"])

    def test_standout_habits_are_passed_on(self):
        facts = "\n".join(
            _vibe_facts(
                self._dna(
                    user_stats={"avg_books_per_year": 40, "avg_book_length": 250, "avg_publish_year": 1900},
                    longest_book={"title": "Enormous Book", "page_count": 1200},
                    average_rating_overall=2.9,
                    avg_rating_difference=1.1,
                    mainstream_score_percent=20,
                    reader_type_csv_context={"reread_count": 9},
                )
            )
        )
        for expected in (
            "Reads far more than most",
            "Prefers short books",
            "Reads older books than most",
            "Finished a 1200-page book: Enormous Book",
            "A harsh rater",
            "Biggest disagreement: Hyped Book (gave it 1, other readers 4.2)",
            "Most obscure read: Obscure Book",
            "Rereads a lot (9 rereads)",
        ):
            self.assertIn(expected, facts)

    def test_light_readers_are_not_called_slow(self):
        facts = _vibe_facts(self._dna(user_stats={"avg_books_per_year": 3}))
        self.assertFalse(any("books a year" in f for f in facts))

    def test_long_books_are_mentioned_once(self):
        facts = _vibe_facts(
            self._dna(
                user_stats={"avg_book_length": 600},
                longest_book={"title": "Enormous Book", "page_count": 1200},
            )
        )
        self.assertTrue(any(f.startswith("Prefers long books") for f in facts))
        self.assertFalse(any("Enormous Book" in f for f in facts))

    def test_sparse_dna_still_builds_a_prompt(self):
        prompt = create_vibe_prompt({"reader_type": "x", "average_rating_overall": "N/A"})
        self.assertIn("- (no further details)", prompt)
        self.assertIn('"vibe_phrases"', prompt)


class VibeRuleTests(SimpleTestCase):
    def test_clean_line_passes(self):
        self.assertEqual(vibe_problems(CLEAN, {}), [])

    def test_each_rule_is_caught(self):
        cases = {
            "addresses the reader": "your shelf is mostly dragons and court politics and nothing else",
            "assumes gender": "rereads the same war novel like a man on a solemn mission",
            "second clause": "collecting dragon sagas whilst ignoring every other shelf in the shop",
            "stock joke": "ranks every fictional dragon by wingspan in a colour-coded spreadsheet",
            "props unrelated to reading": "curls up with dragons and a cup of tea every single evening",
            "reading speed joke": "taking three whole months to get through one slim dragon novel",
            "8-18 words": "loves dragons",
        }
        for rule, line in cases.items():
            with self.subTest(rule=rule):
                self.assertIn(rule, vibe_problems(line, {}))

    def test_naming_a_top_genre_or_author_surname_is_caught(self):
        dna = {"top_genres": [["science fiction", 9]], "top_authors": [["Ursula K. Le Guin", 5], ["Iain Banks", 4]]}
        self.assertIn(
            "names a genre or author",
            vibe_problems("judges every science fiction starship by its cupholders alone", dna),
        )
        self.assertIn(
            "names a genre or author",
            vibe_problems("would follow banks into any war across the whole galaxy", dna),
        )

    def test_copying_an_example_is_caught(self):
        example = VIBE_EXAMPLES[0].split('"')[1]
        self.assertIn("copies an example", vibe_problems(example, {}))

    def test_prompt_shows_three_examples_from_the_pool(self):
        prompt = create_vibe_prompt({"reader_type": "x"})
        self.assertEqual(sum(e in prompt for e in VIBE_EXAMPLES), 3)
