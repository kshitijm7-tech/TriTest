"""Unified CLI for the Tri-Mode Coding Task Factory.

Commands
--------
``verify``      run the gates for one TaskBundle and write ``verification.json``.
``verify-all``  do that for every bundle under ``tasks/`` and print a leaderboard.
``seed-demo``   clone pallets/click and generate a real verified-ready seed task.

Run with ``python -m src.cli --help``.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional

import typer
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

from src.generators import generate_candidates
from src.schemas.task_bundle import (
    BehavioralCategory,
    GenerationMode,
    TaskBundle,
    VerificationReport,
    load_task_bundle,
    save_task_bundle,
)
from src.verifier.sandbox_runner import SandboxVerifier

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CLICK_REPO_URL = "https://github.com/pallets/click.git"
DEFAULT_TASKS_DIR = "tasks"
DEFAULT_REPOS_DIR = "repos"

SEED_TASK_ID = "seed_click_001"
SEED_MODULE = "src/click/width.py"
SEED_TEST = "tests/test_seed_width.py"

#: Starting point committed by ``base.patch``: the public API exists but the
#: implementation is missing, so the hidden tests fail until gold is applied.
SEED_STUB = '''"""Helpers for fitting text into a terminal width."""

from __future__ import annotations

_ELLIPSIS = "..."


def truncate_visible(text: str, width: int, ellipsis: str = _ELLIPSIS) -> str:
    """Return ``text`` shortened to at most ``width`` characters."""
    raise NotImplementedError("truncate_visible")
'''

SEED_GOLD = '''"""Helpers for fitting text into a terminal width."""

from __future__ import annotations

_ELLIPSIS = "..."


def truncate_visible(text: str, width: int, ellipsis: str = _ELLIPSIS) -> str:
    """Return ``text`` shortened to at most ``width`` characters.

    Text that already fits is returned unchanged. Otherwise it is cut so the
    result plus ``ellipsis`` occupies exactly ``width`` characters. When the
    ellipsis is wider than ``width`` the text is simply clipped.
    """
    if width < len(ellipsis):
        return text[:width]
    if len(text) <= width:
        return text
    return text[: width - len(ellipsis)] + ellipsis
'''

SEED_TESTS = '''import pytest

from click.width import truncate_visible


@pytest.mark.parametrize(
    ("text", "width", "expected"),
    [
        ("hello", 10, "hello"),  # already fits
        ("hello", 5, "hello"),  # exactly fits
        ("hello", 3, "..."),  # width equals the ellipsis width
        ("hello", 2, "he"),  # width shorter than the ellipsis
        ("hello", 0, ""),  # degenerate width
        ("hello world", 8, "hello..."),
        ("hello world", 6, "hel..."),
        ("", 4, ""),
    ],
)
def test_truncate_visible(text, width, expected):
    assert truncate_visible(text, width) == expected


def test_custom_ellipsis():
    assert truncate_visible("hello world", 7, "..") == "hello.."
    assert truncate_visible("hello", 1, "..") == "h"


def test_default_ellipsis_is_three_dots():
    assert truncate_visible("hello world", 8) == "hello..."
'''

SEED_PROBLEM_STATEMENT = """### Narrow terminals mangle long help text

click renders option and command help verbatim, so descriptions that are longer
than the terminal wrap mid-sentence and the alignment of the `--help` output
falls apart on an 80 column terminal.

Add a small helper in `src/click/width.py`:

```python
truncate_visible(text: str, width: int, ellipsis: str = "...") -> str
```

It should return `text` unchanged when it already fits in `width` characters.
Otherwise it should shorten the text so that the result, including the appended
ellipsis, is exactly `width` characters wide. If the ellipsis itself is wider
than `width`, return just the first `width` characters of the text.

Please cover the behavior with tests, including the boundary cases where the
text is exactly `width` characters and where the ellipsis does not fit.
"""


app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Tri-Mode Coding Task Factory: generate, verify and benchmark tasks.",
)
console = Console(highlight=False)


# --------------------------------------------------------------------- helpers


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    """Run git in ``repo`` with safe-directory and line-ending settings pinned."""

    completed = subprocess.run(
        ["git", "-c", "safe.directory=*", "-c", "core.autocrlf=false", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        errors="replace",
    )
    if check and completed.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed (exit {completed.returncode}): "
            f"{(completed.stderr or completed.stdout).strip()}"
        )
    return completed


def _git_status(repo: Path) -> str:
    """Plain ``git status`` — line-ending overrides would fake modifications."""

    completed = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=repo,
        capture_output=True,
        text=True,
        errors="replace",
    )
    return completed.stdout.strip()


def _write_verification(task_dir: Path, report: Optional[VerificationReport]) -> Path:
    """Persist ``report`` beside the task's patches."""

    target = Path(task_dir) / "verification.json"
    if report is None:
        target.unlink(missing_ok=True)
        return target
    target.write_text(
        report.model_dump_json(indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    return target


def _mark(ok: bool) -> str:
    return "[green]PASS[/green]" if ok else "[red]FAIL[/red]"


def _verification_table(
    bundle: TaskBundle,
    min_mutation: float,
    run_mutation: bool,
) -> Table:
    report = bundle.verification
    assert report is not None

    table = Table(
        title=f"Verification - {bundle.task_id}",
        title_style="bold",
        show_lines=False,
        header_style="bold",
    )
    table.add_column("Gate", no_wrap=True)
    table.add_column("Check")
    table.add_column("Result", justify="right")

    table.add_row("Gate 1", "Base repo fails the new tests", _mark(report.gate_1_base_fails))
    table.add_row("Gate 2", "Gold patch passes the new tests", _mark(report.gate_2_gold_passes))
    table.add_row("Gate 3", "Gold keeps the full suite green", _mark(report.gate_3_regression_passes))

    if run_mutation:
        mutation_ok = report.mutation_score >= min_mutation
        table.add_row(
            "Gate 4",
            f"Mutation score >= {min_mutation:.1f}%",
            f"{'[green]' if mutation_ok else '[red]'}"
            f"{report.mutation_score:.2f}%[/]"
            f" ({report.mutants_killed}/{report.mutants_total})",
        )
    else:
        table.add_row("Gate 4", "Mutation score", "[yellow]skipped[/yellow]")

    table.add_row(
        "Overall",
        f"mode={bundle.mode.value} category={bundle.category.value}",
        "[bold green]VALID[/bold green]" if report.is_valid else "[bold red]INVALID[/bold red]",
    )
    return table


def _run_verification(
    bundle: TaskBundle,
    no_docker: bool,
    no_mutation: bool,
    min_mutation: float,
) -> TaskBundle:
    verifier = SandboxVerifier(use_docker=not no_docker)
    return verifier.verify_bundle(
        bundle,
        run_mutation=not no_mutation,
        min_mutation_score=min_mutation,
    )


def _load(task_dir: Path) -> TaskBundle:
    if not (Path(task_dir) / "task.json").is_file():
        console.print(f"[red]No task.json found in {task_dir}[/red]")
        raise typer.Exit(code=2)
    return load_task_bundle(Path(task_dir))


def _ensure_repo(repos_dir: Path) -> Path:
    """Return the click checkout, cloning it into ``repos_dir`` when missing."""

    repo_path = Path(repos_dir) / "click"
    if (repo_path / ".git").exists():
        console.print(f"Using existing checkout at [dim]{repo_path}[/dim]")
        return repo_path

    Path(repos_dir).mkdir(parents=True, exist_ok=True)
    console.print(f"Cloning [cyan]{CLICK_REPO_URL}[/cyan] into [dim]{repo_path}[/dim]")
    try:
        subprocess.run(
            ["git", "clone", "--depth", "1", CLICK_REPO_URL, str(repo_path)],
            cwd=PROJECT_ROOT,
            check=True,
            capture_output=True,
            text=True,
        )
    except subprocess.CalledProcessError as exc:
        console.print(f"[red]git clone failed:[/red] {(exc.stderr or '').strip()}")
        raise typer.Exit(code=1) from exc
    return repo_path


def _new_file_patch(repo: Path, relative: str, content: str) -> str:
    """Diff that creates ``relative`` (as seen from a clean checkout)."""

    path = repo / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    _git(repo, "add", "-N", "--", relative)
    diff = _git(repo, "diff", "--", relative).stdout
    _git(repo, "reset", "-q", "--", relative, check=False)
    path.unlink(missing_ok=True)
    return diff


def _replacement_patch(repo: Path, relative: str, old: str, new: str) -> str:
    """Diff from ``old`` to ``new`` for a file that does not exist in HEAD."""

    path = repo / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(old, encoding="utf-8", newline="\n")
    _git(repo, "add", "--", relative)
    path.write_text(new, encoding="utf-8", newline="\n")
    diff = _git(repo, "diff", "--", relative).stdout
    _git(repo, "reset", "-q", "--", relative, check=False)
    path.unlink(missing_ok=True)
    return diff


# -------------------------------------------------------------------- commands


@app.command()
def verify(
    task_dir: Path = typer.Argument(..., help="Task directory containing task.json"),
    no_docker: bool = typer.Option(False, "--no-docker", help="Run pytest/mutmut on the host"),
    no_mutation: bool = typer.Option(False, "--no-mutation", help="Skip the mutation audit"),
    min_mutation: float = typer.Option(
        80.0, "--min-mutation", min=0.0, max=100.0, help="Minimum mutation score to accept"
    ),
) -> None:
    """Run the gates for one task and write verification.json back to it."""

    bundle = _load(task_dir)
    console.print(
        f"Verifying [bold]{bundle.task_id}[/bold] "
        f"([cyan]{bundle.mode.value}[/cyan], base {bundle.base_commit[:8]})"
    )

    with console.status("Running gates...", spinner="dots"):
        bundle = _run_verification(bundle, no_docker, no_mutation, min_mutation)

    written = _write_verification(task_dir, bundle.verification)
    console.print(_verification_table(bundle, min_mutation, not no_mutation))

    report = bundle.verification
    assert report is not None
    if not report.is_valid and report.failure_reason:
        console.print(
            Panel(escape(report.failure_reason), title="Failure reason", border_style="red")
        )
    console.print(f"Verification written to [dim]{written}[/dim]")

    raise typer.Exit(code=0 if report.is_valid else 1)


@app.command("verify-all")
def verify_all(
    tasks_dir: Path = typer.Option(Path(DEFAULT_TASKS_DIR), "--tasks-dir", help="Directory of task bundles"),
    no_docker: bool = typer.Option(False, "--no-docker"),
    no_mutation: bool = typer.Option(False, "--no-mutation"),
    min_mutation: float = typer.Option(80.0, "--min-mutation", min=0.0, max=100.0),
) -> None:
    """Verify every task bundle under tasks/ and print a leaderboard."""

    if not tasks_dir.is_dir():
        console.print(f"[red]Tasks directory not found: {tasks_dir}[/red]")
        raise typer.Exit(code=2)

    task_dirs = sorted(
        path for path in tasks_dir.iterdir() if path.is_dir() and (path / "task.json").is_file()
    )
    if not task_dirs:
        console.print(f"[yellow]No task bundles found in {tasks_dir}[/yellow]")
        raise typer.Exit(code=2)

    rows: List[Dict[str, object]] = []
    for path in task_dirs:
        bundle = _load(path)
        with console.status(f"Verifying {bundle.task_id}...", spinner="dots"):
            bundle = _run_verification(bundle, no_docker, no_mutation, min_mutation)
        _write_verification(path, bundle.verification)
        report = bundle.verification
        assert report is not None
        rows.append(
            {
                "task_id": bundle.task_id,
                "mode": bundle.mode.value,
                "g1": report.gate_1_base_fails,
                "g2": report.gate_2_gold_passes,
                "g3": report.gate_3_regression_passes,
                "mutation": report.mutation_score,
                "valid": report.is_valid,
            }
        )

    table = Table(title="Task leaderboard", title_style="bold", header_style="bold")
    table.add_column("Task", min_width=31, overflow="fold")
    table.add_column("G1", justify="center")
    table.add_column("G2", justify="center")
    table.add_column("G3", justify="center")
    table.add_column("Mutation", justify="right")
    table.add_column("Valid", justify="center")
    for row in rows:
        table.add_row(
            str(row["task_id"]),
            _mark(bool(row["g1"])),
            _mark(bool(row["g2"])),
            _mark(bool(row["g3"])),
            f"{float(row['mutation']):.2f}%",
            "[green]YES[/green]" if row["valid"] else "[red]NO[/red]",
        )
    console.print(table)

    total = len(rows)
    valid = sum(1 for row in rows if row["valid"])
    pass_rate = round(valid / total * 100.0, 1) if total else 0.0
    avg_mutation = round(sum(float(row["mutation"]) for row in rows) / total, 2) if total else 0.0

    summary = Table(title="Summary", title_style="bold", header_style="bold")
    summary.add_column("Metric")
    summary.add_column("Value", justify="right")
    summary.add_row("Total Tasks", str(total))
    summary.add_row("Valid Tasks", str(valid))
    summary.add_row("Pass Rate %", f"{pass_rate:.1f}%")
    summary.add_row("Avg Mutation Score", f"{avg_mutation:.2f}%")
    console.print(summary)

    raise typer.Exit(code=0 if valid == total else 1)


MODE_CHOICES = {
    "ablation": GenerationMode.ABLATION,
    "timemachine": GenerationMode.TIMEMACHINE,
    "rulemixer": GenerationMode.RULEMIXER,
}


@app.command()
def generate(
    mode: str = typer.Option(
        "all", "--mode", help="all, ablation, timemachine or rulemixer"
    ),
    count: int = typer.Option(1, "--count", min=1, help="Candidates per selected mode"),
    out_dir: Path = typer.Option(Path(DEFAULT_TASKS_DIR), "--out-dir"),
    repos_dir: Path = typer.Option(Path(DEFAULT_REPOS_DIR), "--repos-dir"),
    no_docker: bool = typer.Option(False, "--no-docker", help="Verify on the host"),
    no_mutation: bool = typer.Option(False, "--no-mutation", help="Skip Gate 4"),
    min_mutation: float = typer.Option(80.0, "--min-mutation", min=0.0, max=100.0),
) -> None:
    """Generate candidates, verify them, and save the bundles under --out-dir."""

    requested = [item.strip().lower() for item in mode.split(",") if item.strip()]
    if not requested:
        console.print("[red]--mode must be all, ablation, timemachine or rulemixer[/red]")
        raise typer.Exit(code=2)

    if requested == ["all"]:
        selected = list(MODE_CHOICES.values())
    else:
        selected = []
        for name in requested:
            if name not in MODE_CHOICES:
                console.print(f"[red]Unknown mode: {escape(name)}[/red]")
                raise typer.Exit(code=2)
            chosen = MODE_CHOICES[name]
            if chosen not in selected:
                selected.append(chosen)

    repo_path = _ensure_repo(repos_dir)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    candidates: List[TaskBundle] = []
    for generation_mode in selected:
        with console.status(
            f"Generating {generation_mode.value} candidates...", spinner="dots"
        ):
            produced = generate_candidates(generation_mode, count, repo_path)
        candidates.extend(produced)
        console.print(
            f"  {generation_mode.value}: [bold]{len(produced)}[/bold] candidate(s)"
        )

    if not candidates:
        console.print("[red]No candidates were generated.[/red]")
        raise typer.Exit(code=1)

    verifier = SandboxVerifier(use_docker=not no_docker)
    total = len(candidates)
    passed_g1 = 0
    passed_regression = 0
    passed_mutation = 0
    saved = 0
    failures = []

    for candidate in candidates:
        with console.status(f"Verifying {candidate.task_id}...", spinner="dots"):
            verified = verifier.verify_bundle(
                candidate,
                run_mutation=not no_mutation,
                min_mutation_score=min_mutation,
            )
            save_task_bundle(verified, base_dir=out_dir)

        report = verified.verification
        assert report is not None
        passed_g1 += int(report.gate_1_base_fails)
        gates_ok = (
            report.gate_1_base_fails
            and report.gate_2_gold_passes
            and report.gate_3_regression_passes
        )
        passed_regression += int(gates_ok)
        mutation_ok = gates_ok and (
            no_mutation or report.mutation_score >= min_mutation
        )
        passed_mutation += int(mutation_ok)
        saved += int(report.is_valid)

        if report.is_valid:
            badge = "[green]VALID[/green]"
        else:
            badge = "[red]INVALID[/red]"
            failures.append(
                (verified.task_id, str(report.failure_reason or "verification failed"))
            )
        console.print(f"  {verified.task_id}: {badge}")

    def share(value: int) -> str:
        return f"{(value / total * 100):.0f}%"

    funnel = Table(title="Generation funnel", title_style="bold", header_style="bold")
    funnel.add_column("Stage")
    funnel.add_column("Tasks", justify="right")
    funnel.add_column("Share", justify="right")
    funnel.add_row("Candidates Generated", str(total), "100%")
    funnel.add_row("Passed Gate 1 (Base Fail)", str(passed_g1), share(passed_g1))
    funnel.add_row(
        "Passed Gate 2-3 (Gold + Regression)",
        str(passed_regression),
        share(passed_regression),
    )
    funnel.add_row(
        "Passed Gate 4 (Mutation >= 80%)",
        str(passed_mutation),
        share(passed_mutation),
    )
    funnel.add_row("Final Valid Bundles Saved", str(saved), share(saved))
    console.print(funnel)

    if no_mutation:
        console.print(
            "[yellow]Gate 4 was skipped (--no-mutation); gate 4 counts only the "
            "candidates that cleared gates 1-3.[/yellow]"
        )

    if failures:
        body = "\n".join(
            f"{task_id}: {escape(reason)}" for task_id, reason in failures
        )
        console.print(Panel(body, title="Rejected candidates", border_style="red"))

    console.print(f"Bundles written to [dim]{out_dir}[/dim]")
    raise typer.Exit(code=0 if saved == total else 1)


@app.command("seed-demo")
def seed_demo(
    repos_dir: Path = typer.Option(Path(DEFAULT_REPOS_DIR), "--repos-dir"),
    tasks_dir: Path = typer.Option(Path(DEFAULT_TASKS_DIR), "--tasks-dir"),
    force: bool = typer.Option(False, "--force", help="Overwrite an existing seed task"),
) -> None:
    """Clone click and generate the seed task that proves the verification spine."""

    repo_path = _ensure_repo(repos_dir)

    task_dir = tasks_dir / SEED_TASK_ID
    if task_dir.exists() and not force:
        console.print(
            f"[yellow]{task_dir} already exists - pass --force to regenerate it.[/yellow]"
        )
        raise typer.Exit(code=2)

    base_commit = _git(repo_path, "rev-parse", "HEAD").stdout.strip()
    console.print(f"HEAD is [cyan]{base_commit[:12]}[/cyan]")

    # Never leave the reference checkout dirty, even if diff generation fails.
    for relative in (SEED_MODULE, SEED_TEST):
        (repo_path / relative).unlink(missing_ok=True)
        _git(repo_path, "reset", "-q", "--", relative, check=False)

    try:
        base_patch = _new_file_patch(repo_path, SEED_MODULE, SEED_STUB)
        gold_patch = _replacement_patch(repo_path, SEED_MODULE, SEED_STUB, SEED_GOLD)
        test_patch = _new_file_patch(repo_path, SEED_TEST, SEED_TESTS)
    finally:
        for relative in (SEED_MODULE, SEED_TEST):
            (repo_path / relative).unlink(missing_ok=True)
            _git(repo_path, "reset", "-q", "--", relative, check=False)

    if not (base_patch and gold_patch and test_patch):
        console.print("[red]Failed to generate the seed patches.[/red]")
        raise typer.Exit(code=1)

    dirty = _git_status(repo_path)
    if dirty:
        console.print(
            "[yellow]Warning: reference checkout is not clean after seeding:[/yellow]\n"
            f"{escape(dirty)}"
        )

    bundle = TaskBundle(
        task_id=SEED_TASK_ID,
        repo_name="pallets/click",
        base_commit=base_commit,
        mode=GenerationMode.ABLATION,
        category=BehavioralCategory.ERROR_HANDLING_EDGE_CASES,
        difficulty="medium",
        problem_statement=SEED_PROBLEM_STATEMENT,
        leaked_symbols_removed=["_ELLIPSIS"],
        target_files=[SEED_MODULE],
        base_patch=base_patch,
        gold_patch=gold_patch,
        test_patch=test_patch,
    )

    if task_dir.exists():
        for child in sorted(task_dir.iterdir()):
            if child.is_file():
                child.unlink()
    written = save_task_bundle(bundle, base_dir=tasks_dir)

    table = Table(title=f"Seed task - {SEED_TASK_ID}", title_style="bold")
    table.add_column("Field")
    table.add_column("Value", justify="right")
    table.add_row("Repository", bundle.repo_name)
    table.add_row("Base commit", base_commit)
    table.add_row("Mode / category", f"{bundle.mode.value} / {bundle.category.value}")
    table.add_row("Target file", SEED_MODULE)
    table.add_row("base.patch", f"{len(base_patch.splitlines())} lines")
    table.add_row("gold.patch", f"{len(gold_patch.splitlines())} lines")
    table.add_row("test.patch", f"{len(test_patch.splitlines())} lines")
    table.add_row("Scrubbed symbols", ", ".join(bundle.leaked_symbols_removed))
    table.add_row("Location", str(written))
    console.print(table)
    console.print(
        f"Next: [bold]python -m src.cli verify {written} --no-docker[/bold]"
    )


if __name__ == "__main__":
    app()
