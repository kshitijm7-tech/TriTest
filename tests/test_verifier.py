"""Tests for the verification spine: triple gate and mutation auditor.

Everything here builds throwaway git repositories under ``tmp_path``; no
network access and no Docker daemon are required. The gates run in local
subprocess mode (``use_docker=False``), which exercises the same workspace
preparation, patch application and pytest invocation as the container path.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Optional, Tuple

import pytest

from src.schemas.task_bundle import (
    BehavioralCategory,
    GenerationMode,
    TaskBundle,
    VerificationReport,
)
from src.verifier.mutation_auditor import MutationAuditor
from src.verifier.sandbox_runner import SandboxVerifier, extract_test_paths

CALC_BASE = '''"""Synthetic module used by the verifier tests."""


def add(a, b):
    return a + b


def multiply(a, b):
    return a * b
'''

CALC_STUB = '''"""Synthetic module used by the verifier tests."""


def add(a, b):
    raise NotImplementedError("add is not implemented yet")


def multiply(a, b):
    return a * b
'''

CALC_REGRESSED = '''"""Synthetic module used by the verifier tests."""


def add(a, b):
    return a + b


def multiply(a, b):
    return None
'''

TEST_CALC = '''from calc import add, multiply


def test_add_existing():
    assert add(1, 1) == 2


def test_multiply_existing():
    assert multiply(2, 3) == 6
'''

TEST_ADD = '''from calc import add


def test_add_three():
    assert add(2, 3) == 5
'''

#: Nested inline tables inside nested arrays trip mutmut 2.x's bundled ``toml``
#: parser (``IndexError`` in ``load_array``), which is what real pyproject files
#: with tox ``commands = [[...]]`` look like.
MODERN_PYPROJECT = """[tool.example]
matrix = [["a", {b = [], c = true}]]
"""


# --------------------------------------------------------------------- helpers


def git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", "-c", "safe.directory=*", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        errors="replace",
    )
    if completed.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed: {completed.stderr or completed.stdout}"
        )
    return completed.stdout


def _write(path: Path, content: str) -> None:
    """Write with explicit LF so Windows never produces CRLF fixtures."""

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")


def make_patch(
    repo: Path, relative: str, content: str, old: Optional[str] = None
) -> str:
    """Diff ``old`` (or the committed file) to ``content``, then restore."""

    path = repo / relative
    if old is not None:
        _write(path, old)
        git(repo, "add", "--", relative)
    else:
        _write(path, content)
        git(repo, "add", "-N", relative)
    _write(path, content)
    diff = git(repo, "diff", "--", relative)
    git(repo, "reset", "-q", "--", relative)
    if relative in git(repo, "ls-files").split():
        git(repo, "checkout", "-q", "--", relative)
    else:
        path.unlink(missing_ok=True)
    return diff


def build_repo(root: Path) -> Tuple[Path, str]:
    repo = root / "synthetic"
    repo.mkdir()
    _write(repo / "calc.py", CALC_BASE)
    _write(repo / "tests" / "test_calc.py", TEST_CALC)
    git(repo, "init", "-q")
    git(repo, "add", ".")
    git(
        repo,
        "-c",
        "user.name=verifier-test",
        "-c",
        "user.email=verifier@example.com",
        "commit",
        "-q",
        "-m",
        "base",
    )
    return repo, git(repo, "rev-parse", "HEAD").strip()


def build_bundle(base_commit: str, **overrides: object) -> TaskBundle:
    payload: dict = dict(
        task_id="synthetic-0001",
        repo_name="synthetic/calc",
        base_commit=base_commit,
        mode=GenerationMode.ABLATION,
        category=BehavioralCategory.TYPE_COERCION_VALIDATION,
        problem_statement="add(a, b) must return the sum of its arguments.",
        target_files=["calc.py"],
        base_patch="",
        gold_patch="",
        test_patch="",
    )
    payload.update(overrides)
    return TaskBundle(**payload)


def audit_workspace(tmp_path: Path) -> Path:
    """Minimal project the auditor can run against (mutmut is never executed)."""

    workspace = tmp_path / "audit-workspace"
    _write(workspace / "src" / "calc.py", CALC_BASE)
    _write(workspace / "tests" / "test_calc.py", TEST_CALC)
    return workspace


# ------------------------------------------------------------------- fixtures


@pytest.fixture()
def repo(tmp_path: Path) -> Tuple[Path, str]:
    return build_repo(tmp_path)


@pytest.fixture()
def patches(repo: Tuple[Path, str]) -> dict:
    repo_path, _ = repo
    return {
        "base": make_patch(repo_path, "calc.py", CALC_STUB),
        "gold": make_patch(repo_path, "calc.py", CALC_BASE, old=CALC_STUB),
        "regressed": make_patch(repo_path, "calc.py", CALC_REGRESSED, old=CALC_STUB),
        "test": make_patch(repo_path, "tests/test_add.py", TEST_ADD),
    }


@pytest.fixture()
def verifier(repo: Tuple[Path, str]) -> SandboxVerifier:
    repo_path, _ = repo
    return SandboxVerifier(base_repo_path=str(repo_path), use_docker=False)


def run_gates(
    verifier: SandboxVerifier, bundle: TaskBundle
) -> VerificationReport:
    verified = verifier.verify_bundle(bundle, run_mutation=False)
    assert verified.verification is not None
    return verified.verification


# --------------------------------------------------------------- triple gate


def test_happy_path_passes_all_three_gates(
    repo: Tuple[Path, str], patches: dict, verifier: SandboxVerifier
) -> None:
    _, base_commit = repo
    report = run_gates(
        verifier,
        build_bundle(
            base_commit,
            base_patch=patches["base"],
            gold_patch=patches["gold"],
            test_patch=patches["test"],
        ),
    )

    assert report.gate_1_base_fails is True
    assert report.gate_2_gold_passes is True
    assert report.gate_3_regression_passes is True
    assert report.is_valid is True
    assert report.failure_reason is None
    assert report.execution_time_sec > 0
    # Mutation was skipped, so its counters must stay neutral rather than bogus.
    assert report.mutation_score == 0.0
    assert report.mutants_killed == 0
    assert report.mutants_total == 0
    assert "1 passed" in report.logs["gate_2_pytest"]


def test_gate_1_rejects_base_that_already_passes(
    repo: Tuple[Path, str], patches: dict, verifier: SandboxVerifier
) -> None:
    _, base_commit = repo
    report = run_gates(
        verifier,
        build_bundle(base_commit, base_patch="", test_patch=patches["test"]),
    )

    assert report.gate_1_base_fails is False
    assert report.is_valid is False
    assert report.failure_reason == "Base repo unexpectedly passed new tests"
    assert "1 passed" in report.logs["gate_1_pytest"]


def test_gate_2_rejects_gold_that_leaves_the_feature_broken(
    repo: Tuple[Path, str], patches: dict, verifier: SandboxVerifier
) -> None:
    _, base_commit = repo
    report = run_gates(
        verifier,
        build_bundle(
            base_commit,
            base_patch=patches["base"],
            gold_patch="",
            test_patch=patches["test"],
        ),
    )

    assert report.gate_1_base_fails is True
    assert report.gate_2_gold_passes is False
    assert report.gate_3_regression_passes is False
    assert report.is_valid is False
    assert "feature tests" in (report.failure_reason or "")
    assert "NotImplementedError" in report.logs["gate_2_pytest"]


def test_gate_3_rejects_gold_that_breaks_existing_tests(
    repo: Tuple[Path, str], patches: dict, verifier: SandboxVerifier
) -> None:
    _, base_commit = repo
    report = run_gates(
        verifier,
        build_bundle(
            base_commit,
            base_patch=patches["base"],
            gold_patch=patches["regressed"],
            test_patch=patches["test"],
        ),
    )

    assert report.gate_1_base_fails is True
    assert report.gate_2_gold_passes is True
    assert report.gate_3_regression_passes is False
    assert report.is_valid is False
    assert "regression suite" in (report.failure_reason or "")
    assert "test_multiply_existing" in report.logs["gate_3_pytest"]
    assert report.logs["gate_3_targets"] == "tests"


def test_extract_test_paths_ignores_source_files(patches: dict) -> None:
    assert extract_test_paths(patches["test"]) == ["tests/test_add.py"]
    assert extract_test_paths(patches["gold"]) == []
    assert extract_test_paths("") == []


# ------------------------------------------------------------------- auditor


def test_auditor_fails_closed_on_fatal_mutmut_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = audit_workspace(tmp_path)
    auditor = MutationAuditor(use_docker=False)

    calls = []

    def fatal(argv, workspace_path, timeout, env):  # noqa: ANN001 - test stub
        calls.append(list(argv))
        return 1, "Fatal error: mutmut exploded"

    monkeypatch.setattr(auditor, "_run", fatal)
    result = auditor.audit(
        workspace, ["src/calc.py"], ["tests/test_calc.py"], timeout=10
    )

    assert result["mutation_score"] == 0.0, "a fatal audit must never look like a pass"
    assert result["mutants_killed"] == 0
    assert result["mutants_total"] == 0
    assert result["error"] is not None
    assert "exit 1" in str(result["error"])
    assert "Fatal error" in str(result["raw_results"])
    assert calls and calls[0][-1] == "--no-progress"


def _force_pyproject_shim(monkeypatch: pytest.MonkeyPatch) -> None:
    """Force the hide/restore path regardless of the installed toml version."""

    def detector(workspace: Path) -> Optional[Path]:
        candidate = Path(workspace) / "pyproject.toml"
        return candidate if candidate.is_file() else None

    monkeypatch.setattr(
        MutationAuditor, "_pyproject_breaks_mutmut", staticmethod(detector)
    )


def test_auditor_restores_pyproject_after_successful_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = audit_workspace(tmp_path)
    pyproject = workspace / "pyproject.toml"
    _write(pyproject, MODERN_PYPROJECT)
    _force_pyproject_shim(monkeypatch)

    hidden_during_calls = []

    def fake_run(argv, workspace_path, timeout, env):  # noqa: ANN001 - test stub
        hidden_during_calls.append(not (Path(workspace_path) / "pyproject.toml").exists())
        return 0, ""

    auditor = MutationAuditor(use_docker=False)
    monkeypatch.setattr(auditor, "_run", fake_run)
    auditor.audit(workspace, ["src/calc.py"], ["tests/test_calc.py"], timeout=10)

    assert hidden_during_calls and all(hidden_during_calls)
    assert pyproject.is_file()
    assert pyproject.read_text(encoding="utf-8") == MODERN_PYPROJECT
    assert not list(workspace.glob("*.mutmut-disabled"))


def test_auditor_restores_pyproject_when_audit_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = audit_workspace(tmp_path)
    pyproject = workspace / "pyproject.toml"
    _write(pyproject, MODERN_PYPROJECT)
    _force_pyproject_shim(monkeypatch)

    def exploding_run(argv, workspace_path, timeout, env):  # noqa: ANN001 - stub
        assert not (Path(workspace_path) / "pyproject.toml").exists()
        raise RuntimeError("mutmut exploded")

    auditor = MutationAuditor(use_docker=False)
    monkeypatch.setattr(auditor, "_run", exploding_run)

    with pytest.raises(RuntimeError, match="mutmut exploded"):
        auditor.audit(workspace, ["src/calc.py"], ["tests/test_calc.py"], timeout=10)

    assert pyproject.is_file(), "pyproject.toml must be restored after a crash"
    assert pyproject.read_text(encoding="utf-8") == MODERN_PYPROJECT
    assert not list(workspace.glob("*.mutmut-disabled"))


def test_pyproject_detector_flags_only_unparseable_configs(tmp_path: Path) -> None:
    toml = pytest.importorskip("toml")
    workspace = tmp_path / "detector"
    workspace.mkdir()
    config = workspace / "pyproject.toml"

    _write(config, '[project]\nname = "fine"\n')
    assert MutationAuditor._pyproject_breaks_mutmut(workspace) is None

    _write(config, MODERN_PYPROJECT)
    try:
        toml.loads(MODERN_PYPROJECT)
    except Exception:  # noqa: BLE001 - this is the condition under test
        pass
    else:
        pytest.skip("installed toml parses nested inline tables; shim not needed")
    assert MutationAuditor._pyproject_breaks_mutmut(workspace) == config


def test_auditor_gives_up_without_target_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = audit_workspace(tmp_path)
    auditor = MutationAuditor(use_docker=False)
    monkeypatch.setattr(
        auditor, "_run", lambda *a, **k: pytest.fail("mutmut must not run")
    )

    result = auditor.audit(workspace, [], ["tests/test_calc.py"], timeout=10)
    assert result["error"] == "no target files to mutate"
    assert result["mutation_score"] == 0.0
