"""Round-trip tests for the TaskBundle artifact contract."""

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from src.schemas.task_bundle import (
    BehavioralCategory,
    GenerationMode,
    ModelEvaluationResult,
    TaskBundle,
    VerificationReport,
    load_task_bundle,
    save_task_bundle,
)


def make_bundle(**overrides) -> TaskBundle:
    payload = dict(
        task_id="click-ablation-0001",
        base_commit="a1b2c3d4",
        mode=GenerationMode.ABLATION,
        category=BehavioralCategory.CLI_ARGUMENT_PARSING,
        difficulty="hard",
        problem_statement="Click ignores the --json flag when --csv is also passed.",
        leaked_symbols_removed=["_resolve_output_format", "_OUTPUT_FMT"],
        target_files=["src/click/core.py"],
        base_patch="diff --git a/src/click/core.py b/src/click/core.py\n",
        gold_patch="diff --git a/src/click/core.py b/src/click/core.py\n@@ -1 +1 @@\n",
        test_patch="diff --git a/tests/test_core.py b/tests/test_core.py\n",
        verification=VerificationReport(
            gate_1_base_fails=True,
            gate_2_gold_passes=True,
            gate_3_regression_passes=True,
            mutation_score=91.5,
            mutants_killed=11,
            mutants_total=12,
            execution_time_sec=3.42,
            is_valid=True,
            logs={"gate_1": "3 failed"},
        ),
    )
    payload.update(overrides)
    return TaskBundle(**payload)


def test_task_bundle_round_trip(tmp_path: Path):
    bundle = make_bundle()

    task_dir = save_task_bundle(bundle, base_dir=tmp_path)
    assert task_dir == tmp_path / bundle.task_id
    for name in ("task.json", "base.patch", "gold.patch", "test.patch", "verification.json"):
        assert (task_dir / name).is_file(), name

    restored = load_task_bundle(task_dir)
    assert restored == bundle
    assert restored.verification is not None
    assert restored.verification.mutation_score == pytest.approx(91.5)


def test_task_json_holds_metadata_only(tmp_path: Path):
    task_dir = save_task_bundle(make_bundle(), base_dir=tmp_path)
    metadata = json.loads((task_dir / "task.json").read_text(encoding="utf-8"))

    assert metadata["mode"] == "ablation"
    assert metadata["category"] == "cli_argument_parsing"
    for key in ("base_patch", "gold_patch", "test_patch", "verification"):
        assert key not in metadata


def test_bundle_without_verification_round_trips(tmp_path: Path):
    task_dir = save_task_bundle(make_bundle(verification=None), base_dir=tmp_path)
    assert not (task_dir / "verification.json").exists()

    restored = load_task_bundle(task_dir)
    assert restored.verification is None
    assert restored.test_patch.startswith("diff --git")


def test_mutation_score_bounds():
    base = dict(
        gate_1_base_fails=True,
        gate_2_gold_passes=True,
        gate_3_regression_passes=True,
        mutants_killed=1,
        mutants_total=1,
        execution_time_sec=1.0,
    )
    with pytest.raises(ValidationError):
        VerificationReport(mutation_score=101.0, **base)
    with pytest.raises(ValidationError):
        VerificationReport(mutation_score=-0.1, **base)


def test_defaults_and_model_evaluation_result():
    assert make_bundle().repo_name == "pallets/click"

    minimal = TaskBundle(
        task_id="click-rulemixer-0002",
        base_commit="deadbeef",
        mode=GenerationMode.RULEMIXER,
        category=BehavioralCategory.ERROR_HANDLING_EDGE_CASES,
        problem_statement="Invalid option combinations must raise UsageError.",
    )
    assert minimal.difficulty == "medium"
    assert minimal.repo_name == "pallets/click"
    assert minimal.leaked_symbols_removed == []
    assert minimal.verification is None

    result = ModelEvaluationResult(
        task_id=minimal.task_id,
        model_name="gpt-4o",
        generated_patch="diff --git a/x b/x\n",
        passed_feature_tests=False,
        passed_regression_tests=True,
        failure_taxonomy="HAPPY_PATH_ONLY",
        latency_sec=2.5,
        tokens_used=1536,
    )
    assert ModelEvaluationResult.model_validate_json(result.model_dump_json()) == result
