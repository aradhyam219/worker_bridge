"""Standalone evaluator for a matched solo and Worker Bridge pilot.

This module is not imported by the runtime. It never launches Codex or a
worker. It builds one synthetic fixture, prints the exact paired prompts,
runs hidden acceptance tests against a candidate copy, and validates pilot
records without inventing missing measurements.
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path


TASK_ID = "pilot-1-normalize-label"
BASE_REVISION = "synthetic-pilot-1"
ALLOWED_FILES = ("labels.py", "TASK.md")
CODEX_TOKEN_FIELDS = (
    "input_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
    "total_tokens",
)
NUMERIC_RECORD_FIELDS = ("elapsed_seconds", "provider_cost_usd")
COUNT_RECORD_FIELDS = ("corrections", "failures")
RECORD_FIELDS = (
    "arm",
    "prompt_sha256",
    "common_prompt_sha256",
    "base_revision",
    "fresh_session",
    "native_subagents_used",
    "acceptance_passed",
    "elapsed_seconds",
    "corrections",
    "failures",
    "codex",
    "worker",
    "provider_cost_usd",
    "cost_source",
    "missing_metrics",
)

BUGGY_SOURCE = '''def normalize_label(value):
    return value.strip().lower()
'''

TASK_TEXT = """# Normalize a label

Implement normalize_label in labels.py.

Rules
- Accept only str values and raise TypeError for every other type
- Strip surrounding whitespace and convert the value to lowercase
- Replace each run of whitespace underscores or hyphens with one hyphen
- Remove hyphens at the start and end after replacement
- Preserve every other character
- Raise ValueError when nothing remains after stripping hyphens
- Return the same result when the function is applied to its own output

Examples
- normalize_label("  Hello__World  ") returns "hello-world"
- normalize_label("ALPHA - beta") returns "alpha-beta"
- normalize_label("--One_two--") returns "one-two"
"""

COMMON_PROMPT = """Fix normalize_label in labels.py so it follows every rule in TASK.md.
Change only labels.py and leave TASK.md unchanged.
Do not add files and do not rely on tests in the fixture.
Hidden acceptance tests will be run independently against your candidate.
Explain briefly what you changed when you finish."""

DELEGATION_SOLO = """Delegation
Do the work yourself in this session.
Do not use native subagents or Worker Bridge workers."""

DELEGATION_BRIDGE = """Delegation
Delegate the implementation to one Worker Bridge worker through the bridge tools.
Do not use native subagents.
Review the returned candidate yourself in this session before finishing."""

PROMPTS = {
    "solo": COMMON_PROMPT + "\n\n" + DELEGATION_SOLO + "\n",
    "bridge": COMMON_PROMPT + "\n\n" + DELEGATION_BRIDGE + "\n",
}

ACCEPTANCE_SOURCE = '''import unittest

from labels import normalize_label


class AcceptanceTests(unittest.TestCase):
    def test_strips_lowercases_and_collapses_separators(self):
        self.assertEqual(normalize_label("  Hello__World  "), "hello-world")
        self.assertEqual(normalize_label("ALPHA - beta"), "alpha-beta")
        self.assertEqual(normalize_label("one\\ttwo\\nthree"), "one-two-three")

    def test_removes_edge_hyphens_and_preserves_other_characters(self):
        self.assertEqual(normalize_label("--One_two--"), "one-two")
        self.assertEqual(normalize_label("  Release 2.0__Beta "), "release-2.0-beta")

    def test_empty_results_raise_value_error(self):
        for value in ("", "   ", "__", " -_- "):
            with self.assertRaises(ValueError):
                normalize_label(value)

    def test_non_strings_raise_type_error(self):
        for value in (None, 3, b"label", ["label"], True):
            with self.assertRaises(TypeError):
                normalize_label(value)

    def test_result_is_idempotent(self):
        once = normalize_label("  Mixed__CASE--Label ")
        self.assertEqual(normalize_label(once), once)

    def test_separator_runs_become_one_hyphen(self):
        self.assertEqual(normalize_label("a_ -\\t-b"), "a-b")


if __name__ == "__main__":
    unittest.main()
'''

EXPECTED_TESTS = ACCEPTANCE_SOURCE.count("def test_")


def sha256_text(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def make_fixture(destination):
    """Create the small synthetic fixture in an empty destination."""
    destination = Path(destination)
    if destination.exists() and any(destination.iterdir()):
        raise ValueError("destination must not exist or must be empty")
    destination.mkdir(parents=True, exist_ok=True)
    (destination / "labels.py").write_text(BUGGY_SOURCE, encoding="utf-8")
    (destination / "TASK.md").write_text(TASK_TEXT, encoding="utf-8")
    return destination


def _candidate_files(candidate):
    files = []
    for path in candidate.rglob("*"):
        if not path.is_file():
            continue
        relative = path.relative_to(candidate)
        if ".git" in relative.parts or "__pycache__" in relative.parts:
            continue
        files.append(relative.as_posix())
    return sorted(files)


def evaluate_candidate(candidate):
    """Run hidden acceptance tests against an isolated copy of labels.py."""
    candidate = Path(candidate)
    started = time.monotonic()
    result = {
        "task_id": TASK_ID,
        "base_revision": BASE_REVISION,
        "passed": False,
        "tests_run": 0,
        "expected_tests": EXPECTED_TESTS,
        "changed_from_baseline": False,
        "scope_ok": False,
        "extra_files": [],
        "returncode": None,
        "output_tail": "",
        "elapsed_seconds": 0.0,
    }
    source = candidate / "labels.py"
    spec = candidate / "TASK.md"
    if not source.is_file():
        result["output_tail"] = "labels.py is missing"
        result["elapsed_seconds"] = round(time.monotonic() - started, 6)
        return result
    result["changed_from_baseline"] = source.read_text(encoding="utf-8") != BUGGY_SOURCE
    present = _candidate_files(candidate)
    result["extra_files"] = [name for name in present if name not in ALLOWED_FILES]
    spec_ok = spec.is_file() and spec.read_text(encoding="utf-8") == TASK_TEXT
    result["scope_ok"] = not result["extra_files"] and spec_ok and set(present) == set(ALLOWED_FILES)
    with tempfile.TemporaryDirectory() as temporary:
        work = Path(temporary)
        shutil.copyfile(source, work / "labels.py")
        (work / "acceptance_test.py").write_text(ACCEPTANCE_SOURCE, encoding="utf-8")
        environment = dict(os.environ)
        environment["PYTHONPATH"] = str(work)
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        try:
            completed = subprocess.run(
                [sys.executable, "-B", "-m", "unittest", "discover", "-s", str(work), "-p", "acceptance_test.py"],
                cwd=work,
                env=environment,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            output = completed.stdout + completed.stderr
            result["returncode"] = completed.returncode
        except subprocess.TimeoutExpired as error:
            output = (error.stdout or b"").decode("utf-8", "replace") if isinstance(error.stdout, bytes) else (error.stdout or "")
            output += "\nacceptance timed out\n"
        match = re.search(r"Ran (\d+) tests", output)
        result["tests_run"] = int(match.group(1)) if match else 0
        result["output_tail"] = output[-2000:]
    result["passed"] = bool(
        result["returncode"] == 0
        and result["tests_run"] == EXPECTED_TESTS
        and result["changed_from_baseline"]
        and result["scope_ok"]
    )
    result["elapsed_seconds"] = round(time.monotonic() - started, 6)
    return result


def _derived_missing(record):
    missing = set(record.get("missing_metrics") or [])
    codex = record.get("codex")
    if isinstance(codex, dict):
        missing.update(codex.get("missing_or_incomplete_fields") or [])
    worker = record.get("worker")
    if isinstance(worker, dict):
        tokens = worker.get("tokens")
        if isinstance(tokens, dict):
            counts = tokens.get("missing")
            if isinstance(counts, dict):
                missing.update("worker_" + field for field, count in counts.items() if count)
        if worker.get("unresolved_charges"):
            missing.add("provider_cost_usd")
    return missing


def validate_record(record):
    """Validate one manually collected pilot record without filling gaps."""
    issues = []
    if not isinstance(record, dict):
        return {"valid": False, "issues": ["record must be an object"], "missing_metrics": []}
    missing = _derived_missing(record)
    for field in RECORD_FIELDS:
        if field not in record:
            issues.append(field + " is absent")
    arm = record.get("arm")
    if arm not in PROMPTS:
        issues.append("arm must be solo or bridge")
    elif record.get("prompt_sha256") != sha256_text(PROMPTS[arm]):
        issues.append("prompt_sha256 does not match the exact arm prompt")
    if record.get("common_prompt_sha256") != sha256_text(COMMON_PROMPT):
        issues.append("common_prompt_sha256 does not match the shared prompt")
    if record.get("base_revision") != BASE_REVISION:
        issues.append("base_revision does not match the pilot fixture")
    if record.get("fresh_session") is not True:
        issues.append("fresh_session must be true")
    if record.get("native_subagents_used") is not False:
        issues.append("native_subagents_used must be false")
    if type(record.get("acceptance_passed")) is not bool:
        issues.append("acceptance_passed must be boolean")
    if not isinstance(record.get("missing_metrics"), list):
        issues.append("missing_metrics must be a list")
    for field in NUMERIC_RECORD_FIELDS + COUNT_RECORD_FIELDS:
        value = record.get(field)
        if value is None:
            if field not in missing:
                issues.append(field + " is missing without being listed")
            continue
        valid_type = type(value) is int if field in COUNT_RECORD_FIELDS else type(value) in (int, float)
        if not valid_type or value < 0:
            issues.append(field + " must be a non-negative number")
    if record.get("codex") is None and "codex_tokens" not in missing and "input_tokens" not in missing:
        issues.append("codex tokens are missing without being listed")
    if isinstance(record.get("codex"), dict):
        for field in CODEX_TOKEN_FIELDS:
            value = record["codex"].get(field)
            if value is not None and (type(value) is not int or value < 0):
                issues.append("codex " + field + " must be a non-negative integer")
    return {"valid": not issues, "issues": issues, "missing_metrics": sorted(missing)}


def _delta(solo, bridge, field, missing):
    if field in missing:
        return None
    if solo.get(field) is None or bridge.get(field) is None:
        return None
    return bridge[field] - solo[field]


def summarize_pair(solo, bridge):
    """Summarize one paired pilot while keeping unlike costs separate."""
    solo_check = validate_record(solo)
    bridge_check = validate_record(bridge)
    missing = set(solo_check["missing_metrics"]) | set(bridge_check["missing_metrics"])
    comparisons = {}
    for field in NUMERIC_RECORD_FIELDS:
        comparisons[field] = _delta(solo, bridge, field, missing)
    if solo.get("cost_source") != bridge.get("cost_source") or not solo.get("cost_source"):
        comparisons["provider_cost_usd"] = None
    comparisons["codex_tokens"] = {}
    solo_codex = solo.get("codex") if isinstance(solo.get("codex"), dict) else {}
    bridge_codex = bridge.get("codex") if isinstance(bridge.get("codex"), dict) else {}
    for field in CODEX_TOKEN_FIELDS:
        comparisons["codex_tokens"][field] = _delta(
            solo_codex, bridge_codex, field, missing | {"codex_tokens"}
        ) if solo_codex and bridge_codex else None
    notes = []
    if not solo.get("acceptance_passed") or not bridge.get("acceptance_passed"):
        notes.append("A failed or unverified arm cannot support a saving claim")
    if missing:
        notes.append("Missing metrics remain missing and comparisons using them stay null")
    notes.append("One pair is a pilot result only and has no statistical power")
    notes.append("Supervisor Codex tokens and worker tokens stay separate because overlap is unverified")
    return {
        "task_id": TASK_ID,
        "base_revision": BASE_REVISION,
        "prompt_parity": bool(
            solo.get("common_prompt_sha256") == sha256_text(COMMON_PROMPT)
            and bridge.get("common_prompt_sha256") == sha256_text(COMMON_PROMPT)
        ),
        "records_valid": bool(solo_check["valid"] and bridge_check["valid"]),
        "validation_issues": {"solo": solo_check["issues"], "bridge": bridge_check["issues"]},
        "both_accepted": bool(solo.get("acceptance_passed") and bridge.get("acceptance_passed")),
        "comparisons_bridge_minus_solo": comparisons,
        "solo_provider_cost_usd": solo.get("provider_cost_usd"),
        "bridge_provider_cost_usd": bridge.get("provider_cost_usd"),
        "solo_codex_tokens": solo.get("codex"),
        "bridge_supervisor_codex_tokens": bridge.get("codex"),
        "bridge_worker": bridge.get("worker"),
        "missing_metrics": sorted(missing),
        "notes": notes,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="Paired pilot fixture and evaluator")
    commands = parser.add_subparsers(dest="command", required=True)
    make = commands.add_parser("make-fixture", help="Create the synthetic fixture")
    make.add_argument("destination", type=Path)
    evaluate = commands.add_parser("evaluate", help="Evaluate one candidate directory")
    evaluate.add_argument("candidate", type=Path)
    summarize = commands.add_parser("summarize", help="Summarize two pilot record files")
    summarize.add_argument("solo", type=Path)
    summarize.add_argument("bridge", type=Path)
    commands.add_parser("prompts", help="Print the exact solo and bridge prompts")
    args = parser.parse_args(argv)
    if args.command == "prompts":
        print("SOLO")
        print(PROMPTS["solo"], end="")
        print("BRIDGE")
        print(PROMPTS["bridge"], end="")
        return 0
    if args.command == "make-fixture":
        make_fixture(args.destination)
        print("fixture ready")
        return 0
    if args.command == "summarize":
        solo = json.loads(args.solo.read_text(encoding="utf-8"))
        bridge = json.loads(args.bridge.read_text(encoding="utf-8"))
        print(json.dumps(summarize_pair(solo, bridge), indent=2, sort_keys=True))
        return 0
    print(json.dumps(evaluate_candidate(args.candidate), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
