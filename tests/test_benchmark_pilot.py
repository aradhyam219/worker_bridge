"""Known good and bad checks for the standalone paired pilot evaluator."""
import contextlib
import copy
import importlib.util
import io
import json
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


PRICING_MODEL = "synthetic-model-1"


def pricing_snapshot(**overrides):
    pricing = {
        "model": PRICING_MODEL,
        "price_date": "2026-01-01",
        "source_url": "https://openai.com/api/pricing/",
        "tier": "synthetic-tier",
        "uncached_input_usd_per_million_tokens": "2",
        "cached_input_usd_per_million_tokens": "0.5",
        "output_usd_per_million_tokens": "10",
    }
    pricing.update(overrides)
    return pricing


def priced_codex(input_tokens, cached_tokens, output_tokens, reasoning_tokens, model=PRICING_MODEL):
    return {
        "model": model,
        "input_tokens": input_tokens,
        "cached_input_tokens": cached_tokens,
        "cache_write_input_tokens": 0,
        "output_tokens": output_tokens,
        "reasoning_output_tokens": reasoning_tokens,
        "total_tokens": input_tokens + output_tokens,
        "missing_or_incomplete_fields": [],
    }


def priced_worker(cost):
    return {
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
        "missing_cost": 0,
        "reported_cost_usd": cost,
    }


def priced_pair(solo_model=PRICING_MODEL, bridge_model=PRICING_MODEL, settled=0.25):
    solo = record(
        "solo",
        120,
        priced_codex(1000000, 200000, 100000, 40000, solo_model),
        None,
        None,
        ["provider_cost_usd"],
    )
    bridge = record(
        "bridge",
        180,
        priced_codex(500000, 100000, 50000, 20000, bridge_model),
        settled,
        "openrouter",
        [],
        priced_worker(settled),
    )
    return solo, bridge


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


class PricingTests(unittest.TestCase):
    def test_valid_priced_pair_reports_equivalents_settled_and_net_savings(self):
        solo, bridge = priced_pair()
        summary = PILOT.summarize_pair(solo, bridge, pricing_snapshot())
        api = summary["api_equivalent"]
        self.assertTrue(api["valid"])
        self.assertTrue(api["savings_claim_valid"])
        self.assertEqual(api["status"], "valid")
        self.assertEqual(api["pricing"]["model"], PRICING_MODEL)
        self.assertEqual(api["solo_model"], PRICING_MODEL)
        self.assertEqual(api["bridge_supervisor_model"], PRICING_MODEL)
        self.assertEqual(api["solo_api_equivalent_usd"], "2.7")
        self.assertEqual(api["bridge_supervisor_api_equivalent_usd"], "1.35")
        self.assertEqual(api["gross_codex_savings_usd"], "1.35")
        self.assertEqual(api["bridge_settled_openrouter_usd"], "0.25")
        self.assertEqual(api["bridge_combined_usd"], "1.6")
        self.assertEqual(api["net_savings_usd"], "1.1")
        self.assertEqual(api["net_savings_percent_vs_solo"], "40.740741")

    def test_swapped_arm_order_fails_closed(self):
        solo, bridge = priced_pair()
        api = PILOT.summarize_pair(bridge, solo, pricing_snapshot())["api_equivalent"]
        self.assertFalse(api["savings_claim_valid"])
        self.assertIsNone(api["net_savings_usd"])
        self.assertTrue(any("solo then bridge" in issue for issue in api["issues"]))

    def test_wrong_pricing_source_url_fails_closed(self):
        solo, bridge = priced_pair()
        pricing = pricing_snapshot(source_url="https://example.com/pricing")
        api = PILOT.summarize_pair(solo, bridge, pricing)["api_equivalent"]
        self.assertFalse(api["savings_claim_valid"])
        self.assertIsNone(api["solo_api_equivalent_usd"])
        self.assertIsNone(api["net_savings_usd"])

    def test_unpriced_legacy_pair_has_no_saving_claim(self):
        solo, bridge = priced_pair()
        summary = PILOT.summarize_pair(solo, bridge)
        api = summary["api_equivalent"]
        self.assertEqual(api["status"], "not_supplied")
        self.assertFalse(api["savings_claim_valid"])
        self.assertIsNone(api["pricing"])
        self.assertIsNone(api["solo_api_equivalent_usd"])
        self.assertIsNone(api["gross_codex_savings_usd"])
        self.assertIsNone(api["net_savings_usd"])
        self.assertEqual(summary["bridge_provider_cost_usd"], 0.25)

    def test_model_mismatch_fails_closed(self):
        solo, bridge = priced_pair(bridge_model="synthetic-model-2")
        api = PILOT.summarize_pair(solo, bridge, pricing_snapshot())["api_equivalent"]
        self.assertFalse(api["savings_claim_valid"])
        self.assertIsNone(api["bridge_supervisor_api_equivalent_usd"])
        self.assertIsNone(api["bridge_combined_usd"])
        self.assertIsNone(api["net_savings_usd"])
        self.assertTrue(any("does not match" in issue for issue in api["issues"]))

    def test_malformed_negative_and_nonfinite_rates_fail_closed(self):
        bad_rates = ["-1", "NaN", "Infinity", "", "not-a-rate", True, None]
        for bad in bad_rates:
            with self.subTest(bad=bad):
                pricing = pricing_snapshot(output_usd_per_million_tokens=bad)
                normalized, issues = PILOT.validate_pricing(pricing)
                self.assertIsNone(normalized)
                self.assertTrue(issues)
        solo, bridge = priced_pair()
        api = PILOT.summarize_pair(solo, bridge, pricing_snapshot(cached_input_usd_per_million_tokens="-0.5"))["api_equivalent"]
        self.assertFalse(api["savings_claim_valid"])
        self.assertIsNone(api["solo_api_equivalent_usd"])
        self.assertIsNone(api["net_savings_usd"])

    def test_missing_model_or_incomplete_worker_cost_blocks_comparison(self):
        for missing in ("model", "worker_cost"):
            with self.subTest(missing=missing):
                solo, bridge = priced_pair()
                if missing == "model":
                    del solo["codex"]["model"]
                else:
                    bridge["missing_metrics"].append("provider_cost_usd")
                api = PILOT.summarize_pair(solo, bridge, pricing_snapshot())["api_equivalent"]
                self.assertFalse(api["valid"])
                self.assertIsNone(api["net_savings_usd"])

    def test_incomplete_pricing_fails_closed(self):
        for field in ("model", "price_date", "source_url", "tier", "uncached_input_usd_per_million_tokens"):
            with self.subTest(field=field):
                pricing = pricing_snapshot()
                del pricing[field]
                normalized, issues = PILOT.validate_pricing(pricing)
                self.assertIsNone(normalized)
                self.assertTrue(issues)

    def test_unresolved_or_missing_worker_spend_fails_closed(self):
        solo, bridge = priced_pair()
        unresolved = copy.deepcopy(bridge)
        unresolved["worker"]["unresolved_charges"] = 1
        api = PILOT.summarize_pair(solo, unresolved, pricing_snapshot())["api_equivalent"]
        self.assertFalse(api["savings_claim_valid"])
        self.assertIsNone(api["bridge_combined_usd"])
        self.assertIsNone(api["net_savings_usd"])
        missing_spend = copy.deepcopy(bridge)
        missing_spend["provider_cost_usd"] = None
        missing_spend["missing_metrics"] = ["provider_cost_usd"]
        api = PILOT.summarize_pair(solo, missing_spend, pricing_snapshot())["api_equivalent"]
        self.assertFalse(api["savings_claim_valid"])
        self.assertIsNone(api["bridge_settled_openrouter_usd"])
        self.assertIsNone(api["net_savings_usd"])
        unsettled = copy.deepcopy(bridge)
        unsettled["worker"]["missing_cost"] = 1
        api = PILOT.summarize_pair(solo, unsettled, pricing_snapshot())["api_equivalent"]
        self.assertFalse(api["savings_claim_valid"])
        self.assertIsNone(api["bridge_settled_openrouter_usd"])
        mismatched = copy.deepcopy(bridge)
        mismatched["worker"]["reported_cost_usd"] = 0.99
        api = PILOT.summarize_pair(solo, mismatched, pricing_snapshot())["api_equivalent"]
        self.assertFalse(api["savings_claim_valid"])
        self.assertIsNone(api["bridge_settled_openrouter_usd"])
        self.assertEqual(api["gross_codex_savings_usd"], "1.35")

    def test_impossible_and_incomplete_tokens_fail_closed(self):
        solo, bridge = priced_pair()
        impossible = copy.deepcopy(solo)
        impossible["codex"]["cached_input_tokens"] = 2000000
        api = PILOT.summarize_pair(impossible, bridge, pricing_snapshot())["api_equivalent"]
        self.assertFalse(api["savings_claim_valid"])
        self.assertIsNone(api["solo_api_equivalent_usd"])
        self.assertIsNone(api["net_savings_usd"])
        incomplete = copy.deepcopy(solo)
        incomplete["codex"]["output_tokens"] = None
        incomplete["missing_metrics"] = ["provider_cost_usd", "output_tokens"]
        api = PILOT.summarize_pair(incomplete, bridge, pricing_snapshot())["api_equivalent"]
        self.assertFalse(api["savings_claim_valid"])
        self.assertIsNone(api["net_savings_usd"])

    def test_failed_acceptance_blocks_saving_claim(self):
        solo, bridge = priced_pair()
        bridge["acceptance_passed"] = False
        api = PILOT.summarize_pair(solo, bridge, pricing_snapshot())["api_equivalent"]
        self.assertFalse(api["savings_claim_valid"])
        self.assertIsNone(api["net_savings_usd"])
        self.assertEqual(api["solo_api_equivalent_usd"], "2.7")

    def test_cli_summarize_with_pricing_snapshot(self):
        solo, bridge = priced_pair()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "solo.json").write_text(json.dumps(solo), encoding="utf-8")
            (root / "bridge.json").write_text(json.dumps(bridge), encoding="utf-8")
            (root / "pricing.json").write_text(json.dumps(pricing_snapshot()), encoding="utf-8")
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = PILOT.main(
                    ["summarize", str(root / "solo.json"), str(root / "bridge.json"), "--pricing", str(root / "pricing.json")]
                )
            self.assertEqual(code, 0)
            summary = json.loads(output.getvalue())
            self.assertEqual(summary["api_equivalent"]["net_savings_usd"], "1.1")
            self.assertTrue(summary["api_equivalent"]["savings_claim_valid"])


if __name__ == "__main__":
    unittest.main()
