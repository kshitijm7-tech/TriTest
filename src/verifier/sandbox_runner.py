"""Hermetic Docker verification engine for generated TaskBundles.

Runs the gates from the TRD:

* Gate 1: base patch + hidden tests -> the suite must FAIL.
* Gate 2: base patch + gold patch + hidden tests -> the new tests must PASS.
* Gate 3: base patch + gold patch + hidden tests -> the full suite must PASS.
* Gate 4: the hidden tests must kill enough mutants (anti-shortcut guardrail).

Every gate works on a throwaway copy of the repository, so a rejected task can
never leave the reference checkout dirty. Gate 4 is delegated to
:class:`~src.verifier.mutation_auditor.MutationAuditor`, which runs ``mutmut``
against the Gate 2/3 workspace.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from src.schemas.task_bundle import TaskBundle, VerificationReport
from src.verifier.mutation_auditor import MutationAuditor

PROJECT_ROOT = Path(__file__).resolve().parents[2]

#: Jobs that are not repository content and would only slow the copy down.
_COPY_IGNORE = shutil.ignore_patterns(
    "__pycache__",
    "*.pyc",
    "*.pyo",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    ".venv",
    "venv",
    "htmlcov",
    ".hypothesis",
    ".coverage",
    ".mutmut-cache",
)

_DIFF_TARGET_RE = re.compile(r"^\+\+\+ b/(.+?)\s*$", re.MULTILINE)

#: How much pytest output is kept per gate in ``VerificationReport.logs``.
_LOG_LIMIT = 4000
_LOG_HEAD = 1200

#: pytest's exit code when the external timeout fired (not a test failure).
_TIMEOUT_RC = 124

#: Shipped when Gate 4 never runs, so the report structure stays uniform.
_EMPTY_MUTATION: Dict[str, object] = {
    "mutation_score": 0.0,
    "mutants_killed": 0,
    "mutants_total": 0,
    "raw_results": "",
    "error": None,
}


def _truncate(text: str, limit: int = _LOG_LIMIT) -> str:
    """Keep the head and tail of a log so the command and the failure both survive."""

    if len(text) <= limit:
        return text
    head = text[: min(_LOG_HEAD, limit)]
    tail = text[-(limit - len(head)) :]
    omitted = len(text) - len(head) - len(tail)
    return f"{head}\n... [{omitted} chars truncated] ...\n{tail}"


def _python_paths(patch: str) -> List[str]:
    """Return the ``.py`` paths a unified diff touches, in first-seen order."""

    paths: List[str] = []
    for match in _DIFF_TARGET_RE.finditer(patch or ""):
        candidate = match.group(1).strip()
        if candidate == "/dev/null" or not candidate.endswith(".py"):
            continue
        if candidate not in paths:
            paths.append(candidate)
    return paths


def _is_test_path(path: str) -> bool:
    parts = path.split("/")
    if "tests" in parts[:-1] or "test" in parts[:-1]:
        return True
    name = parts[-1]
    return name.startswith("test_") or name.endswith("_test.py")


def extract_test_paths(patch: str) -> List[str]:
    """Return the test files a patch creates or modifies, in order.

    Only ``tests/...`` style paths are kept, and they stay relative to the
    repository root — which is what pytest and mutmut expect when the workspace
    is the working directory.
    """

    return [path for path in _python_paths(patch) if _is_test_path(path)]


class SandboxVerifier:
    """Runs the triple gate (plus mutation audit) for a :class:`TaskBundle`."""

    def __init__(
        self,
        base_repo_path: str = "repos/click",
        docker_image: str = "click-sandbox:latest",
        use_docker: bool = True,
    ) -> None:
        self.base_repo_path = Path(base_repo_path)
        self.docker_image = docker_image
        self.use_docker = use_docker
        self._docker_cli = shutil.which("docker")
        self.last_workspace: Optional[Path] = None

    # ------------------------------------------------------------------ helpers

    def _resolve_repo(self) -> Path:
        repo = self.base_repo_path
        if repo.is_absolute():
            return repo
        candidate = (PROJECT_ROOT / repo).resolve()
        return candidate if candidate.exists() else repo.resolve()

    def _git(self, workspace: Path, *args: str) -> subprocess.CompletedProcess:
        # ``-c safe.directory=*`` avoids dubious-ownership failures on mounted or
        # freshly copied checkouts without touching the host's global git config.
        return subprocess.run(
            ["git", "-c", "safe.directory=*", *args],
            cwd=workspace,
            capture_output=True,
            text=True,
            errors="replace",
        )

    def _prepare_workspace(
        self, tmp_dir: Path, base_commit: str, patches: Sequence[str]
    ) -> Tuple[bool, str]:
        """Copy the repo into ``tmp_dir``, check out ``base_commit``, apply patches.

        Patches are applied in order, each through ``git apply``. An empty patch
        string is skipped so bundles may omit, for example, a base patch.
        """

        tmp_dir = Path(tmp_dir)
        source = self._resolve_repo()
        if not (source / ".git").exists():
            return False, f"Base repository not found or not a git checkout: {source}"

        try:
            shutil.copytree(source, tmp_dir, dirs_exist_ok=True, ignore=_COPY_IGNORE)
        except OSError as exc:  # pragma: no cover - filesystem dependent
            return False, f"Failed to copy {source} into {tmp_dir}: {exc}"

        checkout = self._git(tmp_dir, "checkout", "-f", base_commit)
        if checkout.returncode != 0:
            return False, (
                f"git checkout -f {base_commit} failed "
                f"(exit {checkout.returncode}):\n{_truncate(checkout.stderr or '')}"
            )

        clean = self._git(tmp_dir, "clean", "-fd")
        if clean.returncode != 0:
            return False, (
                f"git clean -fd failed (exit {clean.returncode}):\n"
                f"{_truncate(clean.stderr or '')}"
            )

        for index, patch in enumerate(patches):
            if not patch or not patch.strip():
                continue
            with tempfile.NamedTemporaryFile(
                "w",
                suffix=f"-patch-{index}.diff",
                delete=False,
                encoding="utf-8",
                newline="",
            ) as handle:
                handle.write(patch if patch.endswith("\n") else patch + "\n")
                patch_path = Path(handle.name)
            try:
                applied = self._git(
                    tmp_dir, "apply", "--whitespace=nowarn", str(patch_path)
                )
            finally:
                patch_path.unlink(missing_ok=True)
            if applied.returncode != 0:
                return False, (
                    f"git apply failed for patch #{index} "
                    f"(exit {applied.returncode}):\n{_truncate(applied.stderr or '')}\n"
                    f"--- patch excerpt ---\n{patch[:600]}"
                )

        return True, f"Workspace ready at {tmp_dir} (base_commit={base_commit})"

    def _docker_mount_path(self, workspace: Path) -> str:
        path = str(workspace.resolve())
        if os.name == "nt":
            # Docker Desktop accepts drive-letter paths in forward-slash form.
            path = path.replace("\\", "/")
        return path

    def _execute_pytest(
        self, workspace: Path, pytest_args: List[str], timeout: int = 60
    ) -> Tuple[int, str]:
        """Run ``pytest -q`` inside Docker, or locally when ``use_docker`` is off.

        Returns ``(returncode, combined_output)``. A timeout is reported as
        exit code 124 so callers can tell it apart from a genuine test failure.
        """

        workspace = Path(workspace)
        args = list(pytest_args)

        if self.use_docker:
            if not self._docker_cli:
                raise RuntimeError(
                    "Docker CLI not found on PATH; construct SandboxVerifier with "
                    "use_docker=False to run the gates locally."
                )
            mount = f"{self._docker_mount_path(workspace)}:/workspace"
            command = [
                self._docker_cli,
                "run",
                "--rm",
                "--network",
                "none",
                "--memory",
                "1g",
                "--cpus",
                "1.0",
                "-e",
                "PYTHONPATH=/workspace/src",
                "-v",
                mount,
                "-w",
                "/workspace",
                self.docker_image,
                "pytest",
                "-q",
                *args,
            ]
            run_kwargs: dict = {"cwd": workspace}
        else:
            command = [sys.executable, "-m", "pytest", "-q", *args]
            pythonpath = [str(workspace.resolve())]
            src_dir = workspace / "src"
            if src_dir.is_dir():
                pythonpath.insert(0, str(src_dir.resolve()))
            existing = os.environ.get("PYTHONPATH")
            if existing:
                pythonpath.append(existing)
            env = {**os.environ, "PYTHONPATH": os.pathsep.join(pythonpath)}
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            run_kwargs = {"cwd": workspace, "env": env}

        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=timeout,
                **run_kwargs,
            )
        except subprocess.TimeoutExpired as exc:
            partial = ""
            for stream in (exc.stdout, exc.stderr):
                if isinstance(stream, bytes):
                    stream = stream.decode("utf-8", "replace")
                if stream:
                    partial += stream
            return _TIMEOUT_RC, _truncate(
                f"pytest timed out after {timeout}s\n{partial}".strip()
            )
        except OSError as exc:
            raise RuntimeError(f"Failed to launch pytest: {exc}") from exc

        header = f"$ {' '.join(command)}"
        output = _truncate(f"{header}\n{(completed.stdout or '') + (completed.stderr or '')}")
        return completed.returncode, output

    def _pytest_targets(self, workspace: Path, test_paths: Sequence[str]) -> List[str]:
        """Prefer the patched test files; fall back to the whole tests tree."""

        existing = [path for path in test_paths if (workspace / path).is_file()]
        if existing:
            return existing
        if (workspace / "tests").is_dir():
            return ["tests"]
        return []

    def _mutation_targets(self, bundle: TaskBundle, workspace: Path) -> List[str]:
        """Resolve the files mutmut should mutate.

        ``target_files`` wins; if it is empty, fall back to the source files the
        gold patch touches so old bundles still get audited.
        """

        candidates = [path for path in bundle.target_files if path]
        if not candidates:
            candidates = [
                path
                for path in _python_paths(bundle.gold_patch)
                if not _is_test_path(path)
            ]
        return [path for path in candidates if (workspace / path).is_file()]

    def _mutation_tests(self, workspace: Path, test_paths: Sequence[str]) -> List[str]:
        """Only the tests touched by ``test.patch``, so mutmut runs stay fast."""

        existing = [path for path in test_paths if (workspace / path).is_file()]
        if existing:
            return existing
        if (workspace / "tests").is_dir():
            return ["tests"]
        return []

    # ------------------------------------------------------------------- gates

    def _run_gates(
        self,
        bundle: TaskBundle,
        test_paths: Sequence[str],
        logs: Dict[str, str],
        run_mutation: bool,
        min_mutation_score: float,
    ) -> Tuple[bool, bool, bool, Dict[str, object], Optional[str]]:
        """Execute gates 1-4 in throwaway workspaces inside one temp root."""

        with tempfile.TemporaryDirectory(prefix="tri-mode-gate-") as tmp_root:
            root = Path(tmp_root)

            # ---- Gate 1: the base repo must FAIL the hidden tests.
            gate_1_ws = root / "gate-1"
            prepared, detail = self._prepare_workspace(
                gate_1_ws,
                bundle.base_commit,
                [bundle.base_patch, bundle.test_patch],
            )
            logs["gate_1_prepare"] = _truncate(detail)
            if not prepared:
                return False, False, False, dict(_EMPTY_MUTATION), (
                    f"Gate 1 workspace preparation failed: {detail.splitlines()[0]}"
                )

            targets = self._pytest_targets(gate_1_ws, test_paths)
            logs["gate_1_targets"] = " ".join(targets) or "<full suite>"
            rc1, out1 = self._execute_pytest(gate_1_ws, targets)
            logs["gate_1_pytest"] = out1
            if rc1 == _TIMEOUT_RC:
                return False, False, False, dict(_EMPTY_MUTATION), (
                    "Gate 1 timed out; could not confirm the base repo fails"
                )
            if rc1 == 0:
                return False, False, False, dict(_EMPTY_MUTATION), (
                    "Base repo unexpectedly passed new tests"
                )

            # ---- Gate 2: base + gold + tests must PASS the new tests.
            gate_2_ws = root / "gate-2"
            prepared, detail = self._prepare_workspace(
                gate_2_ws,
                bundle.base_commit,
                [bundle.base_patch, bundle.gold_patch, bundle.test_patch],
            )
            logs["gate_2_prepare"] = _truncate(detail)
            if not prepared:
                return True, False, False, dict(_EMPTY_MUTATION), (
                    f"Gate 2 workspace preparation failed: {detail.splitlines()[0]}"
                )

            feature_targets = self._pytest_targets(gate_2_ws, test_paths)
            logs["gate_2_targets"] = " ".join(feature_targets) or "<full suite>"
            rc2, out2 = self._execute_pytest(gate_2_ws, feature_targets)
            logs["gate_2_pytest"] = out2
            if rc2 != 0:
                return True, False, False, dict(_EMPTY_MUTATION), (
                    f"Gold patch failed the feature tests (exit {rc2})"
                )

            # ---- Gate 3: the same workspace must keep the whole suite green.
            regression_targets = ["tests"] if (gate_2_ws / "tests").is_dir() else []
            logs["gate_3_targets"] = " ".join(regression_targets) or "<full suite>"
            rc3, out3 = self._execute_pytest(gate_2_ws, regression_targets)
            logs["gate_3_pytest"] = out3
            if rc3 != 0:
                return True, True, False, dict(_EMPTY_MUTATION), (
                    f"Gold patch broke the existing regression suite (exit {rc3})"
                )

            # ---- Gate 4: the hidden tests must kill enough mutants.
            if not run_mutation:
                logs["mutation_results"] = "Mutation audit skipped (run_mutation=False)"
                return True, True, True, dict(_EMPTY_MUTATION), None

            mutation_targets = self._mutation_targets(bundle, gate_2_ws)
            mutation_tests = self._mutation_tests(gate_2_ws, test_paths)
            logs["mutation_targets"] = (
                f"files={mutation_targets} tests={mutation_tests}"
            )

            auditor = MutationAuditor(
                use_docker=self.use_docker, docker_image=self.docker_image
            )
            mutation = auditor.audit(
                gate_2_ws,
                mutation_targets,
                mutation_tests,
                timeout=90,
            )
            logs["mutation_results"] = _truncate(str(mutation.get("raw_results", "")))

            if mutation.get("error"):
                return True, True, True, mutation, (
                    f"Mutation audit failed: {mutation['error']}"
                )

            score = float(mutation.get("mutation_score", 0.0))
            if score < min_mutation_score:
                return True, True, True, mutation, (
                    f"Mutation score {score}% is below the required "
                    f"{min_mutation_score}% "
                    f"({mutation.get('mutants_killed')}/{mutation.get('mutants_total')} "
                    "mutants killed)"
                )

            return True, True, True, mutation, None

    # --------------------------------------------------------------- public API

    def verify_bundle(
        self,
        bundle: TaskBundle,
        run_mutation: bool = True,
        min_mutation_score: float = 80.0,
    ) -> TaskBundle:
        """Run gates 1-4 for ``bundle`` and attach a :class:`VerificationReport`.

        ``run_mutation=False`` skips Gate 4 (useful for fast iteration); it is
        on by default so a bundle only passes when its tests are strong enough
        to kill ``min_mutation_score`` percent of the injected mutants.
        """

        started = time.monotonic()
        logs: Dict[str, str] = {}
        test_paths = extract_test_paths(bundle.test_patch)
        logs["test_paths"] = ", ".join(test_paths) or "<none discovered>"

        gate_1 = gate_2 = gate_3 = False
        mutation = dict(_EMPTY_MUTATION)
        reason: Optional[str] = None

        if not bundle.base_commit:
            reason = "Bundle has no base_commit, cannot check out the repository"
        else:
            try:
                gate_1, gate_2, gate_3, mutation, reason = self._run_gates(
                    bundle,
                    test_paths,
                    logs,
                    run_mutation,
                    min_mutation_score,
                )
            except Exception as exc:  # noqa: BLE001 - surfaced in the report
                reason = f"Verification aborted: {type(exc).__name__}: {exc}"

        mutation_score = float(mutation.get("mutation_score", 0.0))
        is_valid = gate_1 and gate_2 and gate_3
        if run_mutation:
            is_valid = is_valid and mutation_score >= min_mutation_score

        logs["summary"] = (
            f"gate_1_base_fails={gate_1} gate_2_gold_passes={gate_2} "
            f"gate_3_regression_passes={gate_3} mutation_score={mutation_score} "
            f"(min {min_mutation_score}) is_valid={is_valid}"
        )

        bundle.verification = VerificationReport(
            gate_1_base_fails=gate_1,
            gate_2_gold_passes=gate_2,
            gate_3_regression_passes=gate_3,
            mutation_score=mutation_score,
            mutants_killed=int(mutation.get("mutants_killed", 0)),
            mutants_total=int(mutation.get("mutants_total", 0)),
            execution_time_sec=round(time.monotonic() - started, 3),
            is_valid=is_valid,
            failure_reason=None if is_valid else (reason or "Verification failed"),
            logs=logs,
        )
        return bundle
