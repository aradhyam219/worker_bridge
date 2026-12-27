"""Known good and bad checks for the standalone paired pilot evaluator."""
import copy
import importlib.util
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "benchmark_pilot.py"
SPEC = importlib.util.spec_from_file_location("benchmark_pilot", SCRIPT)
PILOT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PILOT)

GOOD_SOURCE = '''import re


def normalize_label(value):
    if not isinstance(value, str):
        raise TypeError("value must be a string")
    result = re.sub(r"[\\s_-]+", "-", value.strip().lower()).strip("-")
    if not result:
        raise ValueError("label is empty")
    return result
'''


def codex_tokens(input_tokens, output_tokens):
    return {
        "input_tokens": input_tokens,
        "cached_input_tokens": input_tokens // 2,
        "cache_write_input_tokens": 0,
        "output_tokens": output_tokens,
        "reasoning_output_tokens": output_tokens // 2,
        "total_tokens": input_tokens + output_tokens,
        "missing_or_incomplete_fields": [],
    }


def record(arm, elapsed, codex, provider_cost, cost_source, missing, worker=None, corrections=0):
    return {
        "arm": arm,
        "prompt_sha256": PILOT.sha256_text(PILOT.PROMPTS[arm]),
        "common_prompt_sha256": PILOT.sha256_text(PILOT.COMMON_PROMPT),
        "base_revision": PILOT.BASE_REVISION,
        "fresh_session": True,
        "native_subagents_used": False,
        "acceptance_passed": True,
        "elapsed_seconds": elapsed,
        "corrections": corrections,
        "failures": 1,
        "codex": codex,
        "worker": worker,
        "provider_cost_usd": provider_cost,
        "cost_source": cost_source,
        "missing_metrics": missing,
    }


class PromptTests(unittest.TestCase):
    def test_prompts_differ_only_by_delegation(self):
        self.assertTrue(PILOT.PROMPTS["solo"].startswith(PILOT.COMMON_PROMPT))
        self.assertTrue(PILOT.PROMPTS["bridge"].startswith(PILOT.COMMON_PROMPT))
        solo_suffix = PILOT.PROMPTS["solo"][len(PILOT.COMMON_PROMPT):]
        bridge_suffix = PILOT.PROMPTS["bridge"][len(PILOT.COMMON_PROMPT):]
        self.assertEqual(solo_suffix, "\n\n" + PILOT.DELEGATION_SOLO + "\n")
        self.assertEqual(bridge_suffix, "\n\n" + PILOT.DELEGATION_BRIDGE + "\n")
        self.assertNotEqual(solo_suffix, bridge_suffix)
        self.assertIn("Do not use native subagents", PILOT.PROMPTS["solo"])
        self.assertIn("Do not use native subagents", PILOT.PROMPTS["bridge"])

    def test_document_reproduces_exact_prompts(self):
        document = (ROOT / "docs" / "PAIRED_BENCHMARK.md").read_text(encoding="utf-8")
        self.assertIn(PILOT.COMMON_PROMPT, document)
        self.assertIn(PILOT.DELEGATION_SOLO, document)
        self.assertIn(PILOT.DELEGATION_BRIDGE, document)
        self.assertIn(PILOT.TASK_TEXT.strip(), document)


class EvaluatorTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.candidate = PILOT.make_fixture(Path(temporary.name) / "candidate")

    def test_known_good_candidate_passes(self):
        (self.candidate / "labels.py").write_text(GOOD_SOURCE, encoding="utf-8")
        result = PILOT.evaluate_candidate(self.candidate)
        self.assertTrue(result["passed"], result["output_tail"])
        self.assertEqual(result["tests_run"], PILOT.EXPECTED_TESTS)
        self.assertEqual(result["expected_tests"], 6)
        self.assertTrue(result["changed_from_baseline"])
        self.assertTrue(result["scope_ok"])
        self.assertEqual(result["extra_files"], [])

    def test_known_bad_baseline_candidate_fails(self):
        result = PILOT.evaluate_candidate(self.candidate)
        self.assertFalse(result["passed"])
        self.assertFalse(result["changed_from_baseline"])
        self.assertEqual(result["tests_run"], PILOT.EXPECTED_TESTS)
        self.assertNotEqual(result["returncode"], 0)

    def test_extra_file_breaks_scope_guardrail(self):
        (self.candidate / "labels.py").write_text(GOOD_SOURCE, encoding="utf-8")
        (self.candidate / "test_labels.py").write_text("def test_extra():\n    pass\n", encoding="utf-8")
        result = PILOT.evaluate_candidate(self.candidate)
        self.assertFalse(result["passed"])
        self.assertFalse(result["scope_ok"])
        self.assertEqual(result["extra_files"], ["test_labels.py"])

    def test_changed_spec_breaks_scope_guardrail(self):
        (self.candidate / "labels.py").write_text(GOOD_SOURCE, encoding="utf-8")
        spec = self.candidate / "TASK.md"
        spec.write_text(spec.read_text(encoding="utf-8") + "\nExtra rule\n", encoding="utf-8")
        result = PILOT.evaluate_candidate(self.candidate)
        self.assertFalse(result["passed"])
        self.assertFalse(result["scope_ok"])


class RecordTests(unittest.TestCase):
    def test_good_pair_keeps_missing_cost_and_unlike_costs_separate(self):
        solo = record("solo", 120, codex_tokens(200, 40), None, None, ["provider_cost_usd"])
        bridge_worker = {
            "tokens": {
                "input_tokens": 300,
                "cached_input_tokens": 100,
                "uncached_input_tokens": 200,
                "cache_write_tokens": 0,
                "output_tokens": 50,
                "reasoning_tokens": 20,
                "missing": {
                    "input_tokens": 0,
                    "cached_input_tokens": 0,
                    "uncached_input_tokens": 0,
                    "cache_write_tokens": 0,
                    "output_tokens": 0,
                    "reasoning_tokens": 0,
                },
            },
            "unresolved_charges": 0,
            "reported_cost_usd": 0.25,
        }
        bridge = record(
            "bridge", 180, codex_tokens(500, 80), 0.25, "openrouter", [], bridge_worker, corrections=1
        )
        self.assertTrue(PILOT.validate_record(solo)["valid"])
        self.assertTrue(PILOT.validate_record(bridge)["valid"])
        summary = PILOT.summarize_pair(solo, bridge)
        self.assertTrue(summary["prompt_parity"])
        self.assertTrue(summary["both_accepted"])
        self.assertEqual(summary["comparisons_bridge_minus_solo"]["elapsed_seconds"], 60)
        self.assertEqual(summary["comparisons_bridge_minus_solo"]["codex_tokens"]["input_tokens"], 300)
        self.assertIsNone(summary["comparisons_bridge_minus_solo"]["provider_cost_usd"])
        self.assertIsNone(summary["solo_provider_cost_usd"])
        self.assertEqual(summary["bridge_provider_cost_usd"], 0.25)
        self.assertIn("provider_cost_usd", summary["missing_metrics"])

    def test_bad_record_is_invalid_and_missing_values_stay_missing(self):
        solo = record("solo", None, None, None, None, ["provider_cost_usd", "codex_tokens"])
        bridge = record("bridge", 90, codex_tokens(100, 10), 0.1, "openrouter", [])
        broken = copy.deepcopy(solo)
        broken["fresh_session"] = False
        broken["native_subagents_used"] = True
        broken["acceptance_passed"] = False
        broken["prompt_sha256"] = "wrong"
        broken["missing_metrics"] = ["provider_cost_usd"]
        check = PILOT.validate_record(broken)
        self.assertFalse(check["valid"])
        self.assertTrue(any("fresh_session" in issue for issue in check["issues"]))
        self.assertTrue(any("native_subagents" in issue for issue in check["issues"]))
        self.assertTrue(any("prompt_sha256" in issue for issue in check["issues"]))
        summary = PILOT.summarize_pair(broken, bridge)
        self.assertIsNone(summary["comparisons_bridge_minus_solo"]["elapsed_seconds"])
        self.assertIsNone(summary["comparisons_bridge_minus_solo"]["codex_tokens"]["input_tokens"])
        self.assertFalse(summary["both_accepted"])
        self.assertTrue(any("saving claim" in note for note in summary["notes"]))


if __name__ == "__main__":
    unittest.main()
