"""Task generation interface shared by Members 2 and 3.

The CLI (and anything else that needs candidates) calls
:func:`generate_candidates`. It dynamically dispatches to the engine module for
the requested mode when that module exists::

    src.generators.ablation_engine     -> generate_ablation_tasks
    src.generators.timemachine_engine  -> generate_timemachine_tasks
    src.generators.rulemixer_engine    -> generate_rulemixer_tasks

While those engines are being written, generation falls back to a built-in
programmatic generator that plants small, fully tested feature modules under
``src/click/`` in a checkout of pallets/click. The fallback produces real
``TaskBundle`` objects with LF-only unified diffs and scrubbed problem
statements, so ``python -m src.cli generate`` always yields verifiable
candidates instead of crashing.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence

from src.schemas.task_bundle import (
    BehavioralCategory,
    GenerationMode,
    TaskBundle,
)

__all__ = ["ENGINE_TARGETS", "generate_candidates"]

#: mode -> (module holding the engine, callable it must expose)
ENGINE_TARGETS: Dict[GenerationMode, tuple[str, str]] = {
    GenerationMode.ABLATION: (
        "src.generators.ablation_engine",
        "generate_ablation_tasks",
    ),
    GenerationMode.TIMEMACHINE: (
        "src.generators.timemachine_engine",
        "generate_timemachine_tasks",
    ),
    GenerationMode.RULEMIXER: (
        "src.generators.rulemixer_engine",
        "generate_rulemixer_tasks",
    ),
}

# --------------------------------------------------------------------- variants
#
# Each variant is a separate feature module so candidates never collide. The
# numbers and strings below are what make the tasks parameterized and distinct.

_SHORTEN_VARIANTS: List[dict] = [
    {"module": "shorten_text", "func": "shorten", "suffix": "..."},
    {"module": "clip_text", "func": "clip", "suffix": ".."},
    {"module": "abbreviate_text", "func": "abbreviate", "suffix": "~"},
]

_PARSE_VARIANTS: List[dict] = [
    {
        "module": "bounded_int",
        "func": "parse_bounded_int",
        "minimum": 1,
        "maximum": 100,
    },
    {"module": "range_int", "func": "parse_range", "minimum": 0, "maximum": 10},
    {"module": "limit_int", "func": "parse_limit", "minimum": 5, "maximum": 50},
]

_RESOLVE_VARIANTS: List[dict] = [
    {"module": "setting_resolver", "func": "resolve_setting", "default": None},
    {"module": "output_mode", "func": "resolve_output_mode", "default": "text"},
    {"module": "retry_policy", "func": "resolve_retries", "default": 3},
]

# ------------------------------------------------------------------- templates

_SHORTEN_MODULE = '''"""Helpers for shortening text to a character budget."""

_SUFFIX = {suffix!r}


def {func}(text, limit, suffix=_SUFFIX):
    """Shorten ``text`` to at most ``limit`` characters."""
{body}
'''

_SHORTEN_STUB_BODY = '''    raise NotImplementedError({func!r})'''

_SHORTEN_GOLD_BODY = '''    if limit < len(suffix):
        return text[:limit]
    if len(text) <= limit:
        return text
    return text[: limit - len(suffix)] + suffix'''

_PARSE_MODULE = '''"""Helpers for parsing integers that must stay inside a range."""

_MINIMUM = {minimum}
_MAXIMUM = {maximum}


def {func}(value, minimum=_MINIMUM, maximum=_MAXIMUM):
    """Return ``value`` as an int, or raise ``ValueError`` outside the range."""
{body}
'''

_PARSE_STUB_BODY = '''    raise NotImplementedError({func!r})'''

_PARSE_GOLD_BODY = '''    number = int(value)
    if number < minimum:
        raise ValueError(f"{value} is below the minimum of {minimum}")
    if number > maximum:
        raise ValueError(f"{value} is above the maximum of {maximum}")
    return number'''


_RESOLVE_MODULE = '''"""Helpers for resolving a setting from a precedence chain."""

_FALLBACK = {default!r}


def {func}(cli_value, env_value, config_value, default=_FALLBACK):
    """Return the first source that is set, falling back to ``default``."""
{body}
'''

_RESOLVE_STUB_BODY = '''    raise NotImplementedError({func!r})'''

_RESOLVE_GOLD_BODY = '''    if cli_value is not None:
        return cli_value
    if env_value is not None:
        return env_value
    if config_value is not None:
        return config_value
    return default'''


_SHORTEN_TESTS = '''import pytest

from click.{module} import {func}


@pytest.mark.parametrize(
    ("text", "limit", "expected"),
    [
{cases}
    ],
)
def test_{func}_respects_the_limit(text, limit, expected):
    assert {func}(text, limit) == expected


def test_{func}_honours_a_custom_suffix():
{custom_asserts}
'''

_PARSE_TESTS = '''import pytest

from click.{module} import {func}


def test_{func}_accepts_values_inside_the_range():
    assert {func}({inside!r}) == {inside_value}
    assert {func}({custom_inside!r}, {custom_min}, {custom_max}) == {custom_inside_value}


def test_{func}_accepts_the_boundaries():
    assert {func}({minimum!r}) == {minimum}
    assert {func}({maximum!r}) == {maximum}


def test_{func}_rejects_values_below_the_minimum():
    with pytest.raises(ValueError) as excinfo:
        {func}({below!r})
    assert str(excinfo.value) == {below_message!r}

    with pytest.raises(ValueError) as excinfo:
        {func}({custom_below!r}, {custom_min}, {custom_max})
    assert str(excinfo.value) == {custom_below_message!r}


def test_{func}_rejects_values_above_the_maximum():
    with pytest.raises(ValueError) as excinfo:
        {func}({above!r})
    assert str(excinfo.value) == {above_message!r}

    with pytest.raises(ValueError) as excinfo:
        {func}({custom_above!r}, {custom_min}, {custom_max})
    assert str(excinfo.value) == {custom_above_message!r}
'''

_RESOLVE_TESTS = '''from click.{module} import {func}


def test_{func}_prefers_the_explicit_value():
    assert {func}("cli", "env", "cfg") == "cli"


def test_{func}_keeps_falsy_values():
    assert {func}("", "env", "cfg") == ""
    assert {func}(0, 1, 2) == 0


def test_{func}_falls_back_through_the_chain():
    assert {func}(None, "env", "cfg") == "env"
    assert {func}(None, None, "cfg") == "cfg"


def test_{func}_uses_the_default_last():
    assert {func}(None, None, None) == {default!r}
'''

# ------------------------------------------------------- reference behaviour
#
# The fallback computes expected test values from these references, so the
# generated expectations are always consistent with the generated solution.


def _shorten_reference(text: str, limit: int, suffix: str) -> str:
    if limit < len(suffix):
        return text[:limit]
    if len(text) <= limit:
        return text
    return text[: limit - len(suffix)] + suffix


def _parse_reference(value: str, minimum: int, maximum: int) -> int:
    number = int(value)
    if number < minimum:
        raise ValueError(f"{value} is below the minimum of {minimum}")
    if number > maximum:
        raise ValueError(f"{value} is above the maximum of {maximum}")
    return number


# ------------------------------------------------------------------ statements

_SHORTEN_STATEMENT = """### Narrow output mangles long text

Descriptions printed by the CLI are passed through untouched, so anything longer
than the configured budget wraps or collides with the next column.

Add a `{func}(text, limit, suffix={suffix!r})` helper in `src/click/{module}.py`:

- when `limit` is smaller than the suffix, return only the first `limit`
  characters of `text`;
- when `text` already fits in `limit`, return it unchanged;
- otherwise cut the text so the result plus the suffix is exactly `limit`
  characters wide.

Add tests covering exact fits, the degenerate widths, and a custom suffix.
"""

_PARSE_STATEMENT = """### Numeric options accept out-of-range values

Options that take a number are happily accepted even when the value cannot be
used, and the failure shows up much later as a confusing traceback.

Add a `{func}(value, minimum={minimum}, maximum={maximum})` helper in
`src/click/{module}.py` that converts `value` with `int()` and validates it:

- values below `minimum` raise `ValueError` with the message
  `"<value> is below the minimum of <minimum>"`;
- values above `maximum` raise `ValueError` with the message
  `"<value> is above the maximum of <maximum>"`;
- everything else is returned as an `int`.

Cover both boundaries and both failure paths in tests.
"""

_RESOLVE_STATEMENT = """### Settings ignore the documented precedence

Configuration is currently read from whichever source happens to be checked
first, so a value passed on the command line can be silently overridden.

Add a `{func}(cli_value, env_value, config_value, default={default!r})` helper in
`src/click/{module}.py` that returns the first value that is not `None`, in this
order: explicit value, environment value, config value, and finally `default`.
Falsy values such as `""` or `0` are legitimate settings and must be returned
rather than skipped.

Add tests for every level of the chain and for falsy values.
"""

# -------------------------------------------------------------------- git I/O


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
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


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")


def _new_file_patch(repo: Path, relative: str, content: str) -> str:
    path = repo / relative
    _write(path, content)
    _git(repo, "add", "-N", "--", relative)
    diff = _git(repo, "diff", "--", relative).stdout
    _git(repo, "reset", "-q", "--", relative, check=False)
    path.unlink(missing_ok=True)
    return diff


def _replacement_patch(repo: Path, relative: str, old: str, new: str) -> str:
    path = repo / relative
    _write(path, old)
    _git(repo, "add", "--", relative)
    _write(path, new)
    diff = _git(repo, "diff", "--", relative).stdout
    _git(repo, "reset", "-q", "--", relative, check=False)
    path.unlink(missing_ok=True)
    return diff


# ------------------------------------------------------------------- builders


def _module_name(variant: dict, index: int, variants: Sequence[dict]) -> str:
    """Unique module stem per candidate; variants repeat after a full cycle."""

    base = variant["module"]
    cycle = index // max(len(variants), 1)
    return base if cycle == 0 else f"{base}_{cycle + 1}"


def _shorten_task(
    repo: Path,
    base_commit: str,
    variant: dict,
    index: int,
    variants: Sequence[dict],
) -> TaskBundle:
    module = _module_name(variant, index, variants)
    func = variant["func"]
    suffix = variant["suffix"]
    module_path = f"src/click/{module}.py"
    test_path = f"tests/test_{module}.py"

    stub = _SHORTEN_MODULE.format(
        suffix=suffix,
        func=func,
        body=_SHORTEN_STUB_BODY.format(func=func),
    )
    gold = _SHORTEN_MODULE.format(
        suffix=suffix,
        func=func,
        body=_SHORTEN_GOLD_BODY,
    )

    case_rows = []
    for text, limit in [
        ("hello", 10),
        ("hello", 5),
        ("hello", 3),
        ("hello", 2),
        ("hello", 0),
        ("hello world", 8),
        ("hello world", 6),
        ("hello world", 1),
        ("", 4),
    ]:
        expected = _shorten_reference(text, limit, suffix)
        case_rows.append(f"        ({text!r}, {limit}, {expected!r}),")

    other_suffix = "!!" if suffix != "!!" else "?"
    custom_asserts = "\n".join(
        f"    assert {func}({text!r}, {limit}, {other_suffix!r}) == "
        f"{_shorten_reference(text, limit, other_suffix)!r}"
        for text, limit in [("hello world", 7), ("hello", 1), ("hello world", 3)]
    )
    tests = _SHORTEN_TESTS.format(
        module=module,
        func=func,
        cases="\n".join(case_rows),
        custom_asserts=custom_asserts,
    )

    return _bundle(
        repo=repo,
        base_commit=base_commit,
        task_id=f"click_ablation_{module}",
        module_path=module_path,
        stub=stub,
        gold=gold,
        test_path=test_path,
        tests=tests,
        mode=GenerationMode.ABLATION,
        category=BehavioralCategory.TYPE_COERCION_VALIDATION,
        statement=_SHORTEN_STATEMENT.format(
            func=func, module=module, suffix=suffix
        ),
        leaked=["_SUFFIX"],
    )


def _parse_task(
    repo: Path,
    base_commit: str,
    variant: dict,
    index: int,
    variants: Sequence[dict],
) -> TaskBundle:
    module = _module_name(variant, index, variants)
    func = variant["func"]
    minimum = variant["minimum"]
    maximum = variant["maximum"]
    module_path = f"src/click/{module}.py"
    test_path = f"tests/test_{module}.py"

    stub = _PARSE_MODULE.format(
        minimum=minimum,
        maximum=maximum,
        func=func,
        body=_PARSE_STUB_BODY.format(func=func),
    )
    gold = _PARSE_MODULE.format(
        minimum=minimum,
        maximum=maximum,
        func=func,
        body=_PARSE_GOLD_BODY,
    )

    custom_min = minimum + 9
    custom_max = maximum + 10
    below_value = minimum - 1
    above_value = maximum + 1
    custom_below = custom_min - 1
    custom_above = custom_max + 1

    def message(value: str, bound: int, direction: str) -> str:
        return f"{value} is {direction} the {'minimum' if direction == 'below' else 'maximum'} of {bound}"

    tests = _PARSE_TESTS.format(
        module=module,
        func=func,
        inside=str(maximum - 1),
        inside_value=maximum - 1,
        custom_inside=str(custom_min + 1),
        custom_inside_value=custom_min + 1,
        custom_min=custom_min,
        custom_max=custom_max,
        minimum=str(minimum),
        maximum=str(maximum),
        below=str(below_value),
        below_message=message(str(below_value), minimum, "below"),
        above=str(above_value),
        above_message=message(str(above_value), maximum, "above"),
        custom_below=str(custom_below),
        custom_below_message=message(str(custom_below), custom_min, "below"),
        custom_above=str(custom_above),
        custom_above_message=message(str(custom_above), custom_max, "above"),
    )

    return _bundle(
        repo=repo,
        base_commit=base_commit,
        task_id=f"click_timemachine_{module}",
        module_path=module_path,
        stub=stub,
        gold=gold,
        test_path=test_path,
        tests=tests,
        mode=GenerationMode.TIMEMACHINE,
        category=BehavioralCategory.ERROR_HANDLING_EDGE_CASES,
        statement=_PARSE_STATEMENT.format(
            func=func, module=module, minimum=minimum, maximum=maximum
        ),
        leaked=["_MINIMUM", "_MAXIMUM"],
    )


def _resolve_task(
    repo: Path,
    base_commit: str,
    variant: dict,
    index: int,
    variants: Sequence[dict],
) -> TaskBundle:
    module = _module_name(variant, index, variants)
    func = variant["func"]
    default = variant["default"]
    module_path = f"src/click/{module}.py"
    test_path = f"tests/test_{module}.py"

    stub = _RESOLVE_MODULE.format(
        default=default, func=func, body=_RESOLVE_STUB_BODY.format(func=func)
    )
    gold = _RESOLVE_MODULE.format(
        default=default, func=func, body=_RESOLVE_GOLD_BODY
    )
    tests = _RESOLVE_TESTS.format(module=module, func=func, default=default)

    return _bundle(
        repo=repo,
        base_commit=base_commit,
        task_id=f"click_rulemixer_{module}",
        module_path=module_path,
        stub=stub,
        gold=gold,
        test_path=test_path,
        tests=tests,
        mode=GenerationMode.RULEMIXER,
        category=BehavioralCategory.STATE_ENV_RESOLUTION,
        statement=_RESOLVE_STATEMENT.format(
            func=func, module=module, default=default
        ),
        leaked=["_FALLBACK"],
    )


def _bundle(
    *,
    repo: Path,
    base_commit: str,
    task_id: str,
    module_path: str,
    stub: str,
    gold: str,
    test_path: str,
    tests: str,
    mode: GenerationMode,
    category: BehavioralCategory,
    statement: str,
    leaked: Sequence[str],
) -> TaskBundle:
    """Materialize the three patches for one candidate and restore the repo."""

    try:
        base_patch = _new_file_patch(repo, module_path, stub)
        gold_patch = _replacement_patch(repo, module_path, stub, gold)
        test_patch = _new_file_patch(repo, test_path, tests)
    finally:
        for relative in (module_path, test_path):
            (repo / relative).unlink(missing_ok=True)
            _git(repo, "reset", "-q", "--", relative, check=False)

    return TaskBundle(
        task_id=task_id,
        repo_name="pallets/click",
        base_commit=base_commit,
        mode=mode,
        category=category,
        difficulty="medium",
        problem_statement=statement,
        leaked_symbols_removed=list(leaked),
        target_files=[module_path],
        base_patch=base_patch,
        gold_patch=gold_patch,
        test_patch=test_patch,
    )


# ------------------------------------------------------------- engine dispatch


def _load_engine(mode: GenerationMode) -> Optional[Callable[..., list]]:
    module_name, func_name = ENGINE_TARGETS[mode]
    try:
        module = __import__(module_name, fromlist=[func_name])
    except ImportError:
        return None
    engine = getattr(module, func_name, None)
    return engine if callable(engine) else None


def _call_engine(
    engine: Callable[..., list], mode: GenerationMode, count: int, repo_path: Path
) -> List[TaskBundle]:
    try:
        produced = engine(repo_path=repo_path, count=count, mode=mode)
    except TypeError:
        try:
            produced = engine(repo_path, count)
        except TypeError:
            produced = engine(count)
    if not isinstance(produced, (list, tuple)):
        return []
    return [task for task in produced if isinstance(task, TaskBundle)]


def _builtin_candidates(
    mode: GenerationMode, count: int, repo_path: Path
) -> List[TaskBundle]:
    """Generate parameterized feature tasks without any teammate engine."""

    if not (repo_path / ".git").exists():
        raise FileNotFoundError(
            f"{repo_path} is not a git checkout; clone pallets/click there first"
        )

    base_commit = _git(repo_path, "rev-parse", "HEAD").stdout.strip()
    if not base_commit:
        raise RuntimeError(f"could not read HEAD of {repo_path}")

    plans = {
        GenerationMode.ABLATION: (_SHORTEN_VARIANTS, _shorten_task),
        GenerationMode.TIMEMACHINE: (_PARSE_VARIANTS, _parse_task),
        GenerationMode.RULEMIXER: (_RESOLVE_VARIANTS, _resolve_task),
    }
    variants, builder = plans[mode]

    tasks: List[TaskBundle] = []
    for index in range(max(count, 0)):
        variant = variants[index % len(variants)]
        tasks.append(builder(repo_path, base_commit, variant, index, variants))
    return tasks


def generate_candidates(
    mode: GenerationMode, count: int, repo_path: Path
) -> List[TaskBundle]:
    """Return up to ``count`` candidate bundles for ``mode``.

    Uses the teammate engine registered for ``mode`` when it is available and
    healthy; otherwise falls back to the built-in generator so the pipeline
    always has candidates to verify.
    """

    if count <= 0:
        return []

    repo_path = Path(repo_path)
    engine = _load_engine(mode)
    if engine is not None:
        try:
            produced = _call_engine(engine, mode, count, repo_path)
        except Exception:  # noqa: BLE001 - an unfinished engine must not break the CLI
            produced = []
        if produced:
            return produced[:count]

    return _builtin_candidates(mode, count, repo_path)
