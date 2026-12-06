"""Core Pydantic v2 contracts for the Tri-Mode Coding Task Factory.

All workstreams (generation, verification, benchmarking, dashboard) exchange
``TaskBundle`` artifacts through this module.

On-disk layout for ``tasks/<task_id>/``::

    task.json          # bundle metadata (no patch bodies, no verification)
    base.patch         # diff that breaks the starting repository
    gold.patch         # reference solution
    test.patch         # hidden grading tests
    verification.json  # VerificationReport, present only when verified
"""

from __future__ import annotations

import json
from enum import Enum
from pathlib import Path
from typing import Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field

BASE_PATCH_FILE = "base.patch"
GOLD_PATCH_FILE = "gold.patch"
TEST_PATCH_FILE = "test.patch"
METADATA_FILE = "task.json"
VERIFICATION_FILE = "verification.json"


class GenerationMode(str, Enum):
    """Strategy that produced a task."""

    ABLATION = "ablation"
    TIMEMACHINE = "timemachine"
    RULEMIXER = "rulemixer"


class BehavioralCategory(str, Enum):
    """Behavioral axis a task exercises."""

    CLI_ARGUMENT_PARSING = "cli_argument_parsing"
    STATE_ENV_RESOLUTION = "state_env_resolution"
    TYPE_COERCION_VALIDATION = "type_coercion_validation"
    ERROR_HANDLING_EDGE_CASES = "error_handling_edge_cases"
    CROSS_MODULE_INTERACTION = "cross_module_interaction"


class VerificationReport(BaseModel):
    """Outcome of the triple gate plus the mutation audit."""

    gate_1_base_fails: bool
    gate_2_gold_passes: bool
    gate_3_regression_passes: bool
    mutation_score: float = Field(default=0.0, ge=0.0, le=100.0)
    mutants_killed: int = 0
    mutants_total: int = 0
    execution_time_sec: float = 0.0
    is_valid: bool = False
    failure_reason: Optional[str] = None
    logs: Dict[str, str] = Field(default_factory=dict)


class TaskBundle(BaseModel):
    """A single, self-contained coding task artifact."""

    task_id: str
    repo_name: str = "pallets/click"
    base_commit: str
    mode: GenerationMode
    category: BehavioralCategory
    difficulty: str = "medium"
    problem_statement: str
    leaked_symbols_removed: List[str] = Field(default_factory=list)
    target_files: List[str] = Field(default_factory=list)
    base_patch: str = ""
    gold_patch: str = ""
    test_patch: str = ""
    verification: Optional[VerificationReport] = None


class ModelEvaluationResult(BaseModel):
    """Result of running one model against one verified task."""

    model_config = ConfigDict(protected_namespaces=())

    task_id: str
    model_name: str
    generated_patch: str
    passed_feature_tests: bool
    passed_regression_tests: bool
    failure_taxonomy: Optional[str] = None
    latency_sec: float
    tokens_used: int


def save_task_bundle(bundle: TaskBundle, base_dir: Path = Path("tasks")) -> Path:
    """Write ``bundle`` to ``base_dir/<task_id>/`` and return that directory.

    Patches live in their own files so diffs stay reviewable and can be fed to
    ``git apply`` without escaping issues. ``verification.json`` is only created
    when the bundle actually carries a report; a stale file from a previous
    write is removed so the directory always mirrors the bundle.
    """

    base_dir = Path(base_dir)
    task_dir = base_dir / bundle.task_id
    task_dir.mkdir(parents=True, exist_ok=True)

    metadata = bundle.model_dump(
        mode="json",
        exclude={"base_patch", "gold_patch", "test_patch", "verification"},
    )
    (task_dir / METADATA_FILE).write_text(
        json.dumps(metadata, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    patches = {
        BASE_PATCH_FILE: bundle.base_patch,
        GOLD_PATCH_FILE: bundle.gold_patch,
        TEST_PATCH_FILE: bundle.test_patch,
    }
    for filename, content in patches.items():
        # ``newline=""`` keeps LF endings so patches stay portable (and
        # ``git apply`` never injects CR into the files it recreates).
        (task_dir / filename).write_text(content, encoding="utf-8", newline="")

    verification_path = task_dir / VERIFICATION_FILE
    if bundle.verification is not None:
        verification_path.write_text(
            bundle.verification.model_dump_json(indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
    elif verification_path.exists():
        verification_path.unlink()

    return task_dir


def load_task_bundle(task_dir: Path) -> TaskBundle:
    """Read a bundle written by :func:`save_task_bundle` from ``task_dir``."""

    task_dir = Path(task_dir)
    metadata_path = task_dir / METADATA_FILE
    if not metadata_path.is_file():
        raise FileNotFoundError(f"Missing {METADATA_FILE} in {task_dir}")

    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))

    def _read_patch(filename: str) -> str:
        path = task_dir / filename
        return path.read_text(encoding="utf-8") if path.is_file() else ""

    verification_path = task_dir / VERIFICATION_FILE
    verification = None
    if verification_path.is_file():
        verification = VerificationReport.model_validate_json(
            verification_path.read_text(encoding="utf-8")
        )

    return TaskBundle(
        **metadata,
        base_patch=_read_patch(BASE_PATCH_FILE),
        gold_patch=_read_patch(GOLD_PATCH_FILE),
        test_patch=_read_patch(TEST_PATCH_FILE),
        verification=verification,
    )
