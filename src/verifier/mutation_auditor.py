"""Anti-shortcut mutation auditor (Gate 4).

A generated task is only worth keeping if its hidden tests are strong enough to
kill the mutants a lazy reference solution would leave behind. This module runs
``mutmut`` against the patched workspace and turns its output into a numeric
kill rate that :class:`~src.verifier.sandbox_runner.SandboxVerifier` uses to
reject tasks whose tests accept shortcuts (hardcoded returns, happy-path-only
assertions, and so on).

Counting is deliberately redundant, because mutmut 2.x spreads its numbers
across commands::

* ``mutmut run --no-progress`` -- runs the mutants but prints no summary line.
* ``mutmut results``          -- lists only Survived / Timed out / Suspicious.
* ``mutmut result-ids <st>``  -- exact mutant ids for any status, including
  ``killed``, which is the only reliable source for the kill count.

Clients that must fail closed can inspect the ``error`` key: a crash or timeout
reports ``mutation_score == 0.0`` with the diagnostic text in ``raw_results``,
so the task is rejected rather than silently accepted.
"""

from __future__ import annotations

import importlib.util
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

#: How much mutmut output is kept in ``raw_results``.
_RAW_LIMIT = 6000

_STATUS_KEYS = ("killed", "survived", "timeout", "suspicious")

# mutmut 2.x prints sections such as ``Survived 🙁 (3)`` / ``Timed out ⏰ (1)``.
_SECTION_RE = re.compile(
    r"^(Killed|Survived|Timed out|Timeout|Suspicious|Untested/skipped)\b[^\n(]*\((\d+)\)",
    re.IGNORECASE | re.MULTILINE,
)
_SECTION_ALIASES = {
    "killed": "killed",
    "survived": "survived",
    "timed out": "timeout",
    "timeout": "timeout",
    "suspicious": "suspicious",
}

# mutmut 2.x progress summarises the run as e.g. ``92/92  🎉 5  ⏰ 0  🤔 0  🙁 3``.
_SUMMARY_EMOJI = {
    "killed": "🎉",
    "timeout": "⏰",
    "suspicious": "🤔",
    "survived": "🙁",
}


def _truncate(text: str, limit: int = _RAW_LIMIT) -> str:
    if len(text) <= limit:
        return text
    head = text[: limit // 4]
    tail = text[-(limit - limit // 4) :]
    return f"{head}\n... [{len(text) - limit} chars truncated] ...\n{tail}"


def _empty_counts() -> Dict[str, int]:
    return {key: 0 for key in _STATUS_KEYS}


class MutationAuditor:
    """Runs ``mutmut`` in a workspace and reports the mutant kill rate."""

    def __init__(
        self,
        use_docker: bool = False,
        docker_image: str = "click-sandbox:latest",
        mutmut_command: Optional[str] = None,
        pytest_command: Optional[str] = None,
    ) -> None:
        self.use_docker = use_docker
        self.docker_image = docker_image
        self.mutmut_command = mutmut_command
        self.pytest_command = pytest_command
        self._docker_cli = shutil.which("docker")
        self._mutmut_argv = self._resolve_mutmut()
        self._pytest_prefix = self._resolve_pytest_prefix()

    # ------------------------------------------------------------- resolution

    def _resolve_mutmut(self) -> List[str]:
        """Prefer ``python -m mutmut`` on the host, plain ``mutmut`` in Linux images.

        Console-script shims can be blocked by host execution policy, and the
        host interpreter's path is meaningless inside a Linux container.
        """

        if self.mutmut_command:
            return shlex.split(self.mutmut_command)
        if self.use_docker:
            return ["mutmut"]
        if importlib.util.find_spec("mutmut") is not None:
            return [sys.executable, "-m", "mutmut"]
        found = shutil.which("mutmut")
        return [found] if found else ["mutmut"]

    def _resolve_pytest_prefix(self) -> str:
        """Return the command prefix mutmut should use to run pytest.

        ``pytest`` is used whenever it actually runs (and always inside Docker).
        Hosts whose ``pytest.exe`` shim is blocked by execution policy fall back
        to ``<python> -m pytest``; mutmut invokes the runner through a shell, so
        the quoted interpreter path is safe even when it contains spaces.
        """

        if self.pytest_command:
            return self.pytest_command
        if self.use_docker:
            return "pytest"
        try:
            probe = subprocess.run(
                ["pytest", "--version"],
                capture_output=True,
                text=True,
                timeout=20,
            )
            if probe.returncode == 0:
                return "pytest"
        except (OSError, subprocess.SubprocessError):
            pass
        return f'"{sys.executable}" -m pytest'

    # ------------------------------------------------------------- parsing

    @staticmethod
    def parse_counts(results: str) -> Dict[str, int]:
        """Parse ``mutmut results`` section headers into per-status counts."""

        counts = _empty_counts()
        for match in _SECTION_RE.finditer(results or ""):
            key = _SECTION_ALIASES.get(match.group(1).lower())
            if key:
                counts[key] = int(match.group(2))
        return counts

    @staticmethod
    def parse_run_summary(run_output: str) -> Optional[Dict[str, int]]:
        """Fall back to the emoji progress summary mutmut prints at the end."""

        if not run_output:
            return None
        tail = run_output.strip().splitlines()
        counts = _empty_counts()
        found = False
        for line in reversed(tail[-10:]):
            if not re.search(r"\d+\s*/\s*\d+", line):
                continue
            for key, emoji in _SUMMARY_EMOJI.items():
                match = re.search(re.escape(emoji) + r"\s*(\d+)", line)
                if match:
                    counts[key] = int(match.group(1))
                    found = True
            if found:
                return counts
        return None

    @staticmethod
    def parse_result_ids(output: str) -> int:
        """Count the mutant ids ``mutmut result-ids <status>`` prints."""

        tokens = [token for token in re.split(r"\s+", (output or "").strip()) if token]
        return len(tokens)

    @classmethod
    def merge_counts(
        cls,
        *sources: Optional[Dict[str, int]],
    ) -> Dict[str, int]:
        """Merge count maps left-to-right, keeping the first source that has data."""

        merged = _empty_counts()
        for source in reversed([s for s in sources if s]):
            for key, value in source.items():
                if key in merged:
                    merged[key] = int(value)
        return merged

    @classmethod
    def counts_from_output(
        cls, run_output: str, results_output: str
    ) -> Dict[str, int]:
        """Combine the run summary and the results sections."""

        return cls.merge_counts(
            cls.parse_run_summary(run_output), cls.parse_counts(results_output)
        )

    @staticmethod
    def score_for(counts: Dict[str, int]) -> Tuple[float, int, int]:
        killed = int(counts.get("killed", 0))
        total = sum(int(counts.get(key, 0)) for key in _STATUS_KEYS)
        score = round((killed / total) * 100.0, 2) if total > 0 else 100.0
        return score, killed, total

    # ------------------------------------------------------------ execution

    def _audit_command(
        self, target_files: Sequence[str], test_paths: Sequence[str]
    ) -> List[str]:
        """Build the ``mutmut run`` argv as the task contract specifies."""

        paths = ",".join(target_files)
        runner = " ".join([self._pytest_prefix, "-x", "-q", *test_paths])
        return [
            *self._mutmut_argv,
            "run",
            f"--paths-to-mutate={paths}",
            f"--runner={runner}",
            "--no-progress",
        ]

    def _docker_wrap(self, argv: Sequence[str], workspace: Path) -> List[str]:
        if not self._docker_cli:
            raise RuntimeError(
                "Docker CLI not found on PATH; construct MutationAuditor with "
                "use_docker=False to run mutmut locally."
            )
        mount_path = str(workspace.resolve())
        if os.name == "nt":
            mount_path = mount_path.replace("\\", "/")
        inner = " && ".join(shlex.quote(part) for part in argv)
        return [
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
            f"{mount_path}:/workspace",
            "-w",
            "/workspace",
            self.docker_image,
            "sh",
            "-c",
            inner,
        ]

    def _run(
        self, argv: Sequence[str], workspace: Path, timeout: int, env: Dict[str, str]
    ) -> Tuple[int, str]:
        command = self._docker_wrap(argv, workspace) if self.use_docker else list(argv)
        try:
            completed = subprocess.run(
                command,
                cwd=workspace,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                env=env,
            )
        except FileNotFoundError as exc:
            return 127, f"mutmut binary not found: {exc}"
        except subprocess.TimeoutExpired as exc:
            partial = ""
            for stream in (exc.stdout, exc.stderr):
                if isinstance(stream, bytes):
                    stream = stream.decode("utf-8", "replace")
                if stream:
                    partial += stream
            return 124, f"mutmut timed out after {timeout}s\n{partial}".strip()
        except OSError as exc:  # pragma: no cover - platform dependent
            return 1, f"Failed to launch mutmut: {exc}"

        return completed.returncode, (completed.stdout or "") + (completed.stderr or "")

    @staticmethod
    def _pyproject_breaks_mutmut(workspace: Path) -> Optional[Path]:
        """Return the pyproject path when mutmut's TOML parser cannot read it.

        mutmut 2.x imports the unmaintained ``toml`` package at startup and
        parses ``pyproject.toml`` unconditionally, which raises ``IndexError``
        on modern files (multi-line arrays, TOML 1.0 constructs) before any
        option is even read. Those configs are only consulted for ``[tool.mutmut]``
        defaults, which this auditor overrides with explicit flags, so the file
        is hidden for the duration of the audit and restored afterwards.
        """

        path = workspace / "pyproject.toml"
        if not path.is_file():
            return None
        try:
            import toml  # the parser mutmut 2.x bundles
        except ImportError:
            return None
        try:
            toml.load(str(path))
        except Exception:  # noqa: BLE001 - any parse failure breaks mutmut startup
            return path
        return None

    def _workspace_env(self, workspace: Path) -> Dict[str, str]:
        env = dict(os.environ)
        pythonpath = [str(workspace.resolve())]
        src_dir = workspace / "src"
        if src_dir.is_dir():
            pythonpath.insert(0, str(src_dir.resolve()))
        if env.get("PYTHONPATH"):
            pythonpath.append(env["PYTHONPATH"])
        env["PYTHONPATH"] = os.pathsep.join(pythonpath)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        # mutmut renders its legend and counts with emoji; without UTF-8 stdout on
        # Windows the output is mangled (or mutmut crashes while printing it).
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        return env

    def _id_counts(
        self, workspace: Path, env: Dict[str, str], timeout: int
    ) -> Tuple[Dict[str, int], List[str]]:
        """Ask mutmut for the exact ids of each mutant status."""

        counts: Dict[str, int] = {}
        transcripts: List[str] = []
        for status in _STATUS_KEYS:
            rc, output = self._run(
                [*self._mutmut_argv, "result-ids", status],
                workspace,
                timeout,
                env,
            )
            transcripts.append(f"$ mutmut result-ids {status}\n{output}")
            if rc == 0:
                counts[status] = self.parse_result_ids(
                    # "mutmut cache is out of date" warnings are not ids.
                    "\n".join(
                        line
                        for line in output.splitlines()
                        if "cache is out of date" not in line
                    )
                )
        return counts, transcripts

    # ---------------------------------------------------------------- audit

    def audit(
        self,
        workspace: Path,
        target_files: List[str],
        test_paths: List[str],
        timeout: int = 90,
    ) -> Dict[str, object]:
        """Run mutmut and return the mutation score for ``workspace``.

        Returns ``{"mutation_score", "mutants_killed", "mutants_total",
        "raw_results", "error"}``. ``error`` is ``None`` on a clean audit and a
        human-readable message when mutmut timed out, crashed, or had nothing to
        mutate; in those cases the score is reported as ``0.0`` so callers fail
        closed instead of accepting an unverified task.
        """

        workspace = Path(workspace)
        targets = [path for path in target_files if path]
        tests = [path for path in test_paths if path]

        if not targets:
            return {
                "mutation_score": 0.0,
                "mutants_killed": 0,
                "mutants_total": 0,
                "raw_results": "No target files supplied; mutation audit skipped.",
                "error": "no target files to mutate",
            }

        run_argv = self._audit_command(targets, tests)
        results_argv = [*self._mutmut_argv, "results"]
        env = self._workspace_env(workspace)

        hidden_pyproject = self._pyproject_breaks_mutmut(workspace)
        backup: Optional[Path] = None
        if hidden_pyproject is not None:
            backup = hidden_pyproject.with_name(hidden_pyproject.name + ".mutmut-disabled")
            hidden_pyproject.replace(backup)

        try:
            run_rc, run_output = self._run(run_argv, workspace, timeout, env)
            results_rc, results_output = self._run(
                results_argv, workspace, max(15, timeout // 3), env
            )

            id_counts, id_transcripts = self._id_counts(
                workspace, env, max(15, timeout // 3)
            )
        finally:
            if backup is not None and backup.exists():
                backup.replace(hidden_pyproject)

        shim_note = (
            "[auditor] pyproject.toml was hidden during the audit: mutmut 2.x's "
            "TOML parser cannot read it.\n\n"
            if backup is not None
            else ""
        )
        combined = _truncate(
            shim_note
            + "$ " + " ".join(run_argv) + "\n"
            + run_output
            + "\n\n$ " + " ".join(results_argv) + "\n"
            + results_output
            + "\n\n"
            + "\n\n".join(id_transcripts)
        )

        error: Optional[str] = None
        if run_rc == 124 or results_rc == 124:
            error = "mutmut timed out"
        elif run_rc & 1:
            # mutmut bit-ORs its exit codes: 1 = fatal error, while 2 (survived),
            # 4 (timeout) and 8 (suspicious) are valid mutation outcomes.
            error = f"mutmut run failed (exit {run_rc})"

        counts = self.merge_counts(
            id_counts,
            self.parse_run_summary(run_output),
            self.parse_counts(results_output),
        )
        score, killed, total = self.score_for(counts)

        if error is None and total == 0 and run_rc != 0:
            lowered = run_output.lower()
            if "paths-to-mutate" in lowered and "no such option" in lowered:
                error = (
                    "mutmut 3.x removed --paths-to-mutate; install mutmut<3.0 "
                    f"(mutmut run exited {run_rc})"
                )
            else:
                error = f"mutmut produced no mutant results (exit {run_rc})"

        if error is not None:
            return {
                "mutation_score": 0.0,
                "mutants_killed": killed,
                "mutants_total": total,
                "raw_results": combined,
                "error": error,
            }

        return {
            "mutation_score": score,
            "mutants_killed": killed,
            "mutants_total": total,
            "raw_results": combined,
            "error": None,
        }
