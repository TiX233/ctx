#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Shared, dependency-free helpers for ``ctx/co_trans.py`` tests.

This module is intentionally small and stable: unit, CLI, compile/run and
property tests all reuse it.  It only uses the Python standard library, never
swallows exceptions, and never writes inside the repository: every caller is
expected to create a temporary workspace with :func:`temp_workspace`.

Typical import from a test module (works with ``python -m unittest discover``
and with a direct ``python tests/xxx.py`` invocation)::

    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent / "support"))
    from co_testlib import TRANSLATOR_PATH, run_cli, translate_code, write_source

Stable public API
-----------------
Constants:
    REPO_ROOT, TESTS_DIR, TRANSLATOR_PATH, DEFAULT_CFLAGS

Translator access:
    load_translator()                      import ctx/co_trans.py (cached)
    translate_code(source, filename, ...)  call translate_source()
    expected_outputs(source_path)          (.c.coro, .c.coro.h) naming contract

Running the CLI:
    run_cli(args, cwd=None, timeout=120)   subprocess python co_trans.py ...
    run_command(argv, ...)                 generic subprocess wrapper (UTF-8)
    run_executable(exe, args, ...)         run a compiled test binary

Workspaces and files:
    temp_workspace(prefix=...)             context manager -> Path
    write_source(directory, name, source)  write exact bytes, no newline munging
    read_text(path)                        read UTF-8 without newline munging
    snapshot_tree(root)                    {relative path: bytes} for files
    list_tree(root)                        sorted relative paths of all entries

C compiler helpers (used by compile/run tests; skipped cleanly when absent):
    find_c_compiler()                      CC env var, then gcc/clang/cc
    compile_c(sources, output, ...)        strict C99 compile/link, raises CompileError
    CompileError                           RuntimeError carrying command/stdout/stderr
"""

from __future__ import annotations

import contextlib
import functools
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Iterable, Iterator, Mapping, Sequence, Union

REPO_ROOT = Path(__file__).resolve().parents[2]
TESTS_DIR = REPO_ROOT / "tests"
TRANSLATOR_PATH = REPO_ROOT / "ctx" / "co_trans.py"

# Flags required by the design contract for generated C (section 7).
DEFAULT_CFLAGS = ("-std=c99", "-Wall", "-Wextra", "-Werror", "-pedantic")

PathLike = Union[str, os.PathLike]


# ---------------------------------------------------------------------------
# Translator access
# ---------------------------------------------------------------------------

@functools.lru_cache(maxsize=None)
def load_translator():
    """Import ``ctx/co_trans.py`` as a module and return it.

    The module is registered in ``sys.modules`` so dataclasses defined there
    work correctly.  Raises ``FileNotFoundError`` when the translator has not
    been delivered yet, and re-raises any exception raised while importing it.
    """
    if not TRANSLATOR_PATH.is_file():
        raise FileNotFoundError(
            f"translator not found: {TRANSLATOR_PATH} (ctx/co_trans.py is required)"
        )
    module_name = "co_trans_under_test"
    spec = importlib.util.spec_from_file_location(module_name, TRANSLATOR_PATH)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load translator module from {TRANSLATOR_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(module_name, None)
        raise
    return module


def translate_code(
    source: str,
    filename: str = "<memory>",
    *,
    enable_line: bool = False,
):
    """Call ``translate_source`` on in-memory text; never writes files.

    Raises ``TranslationError`` (or any other exception the translator raises)
    unchanged so tests can inspect ``.diagnostics``.
    """
    translator = load_translator()
    return translator.translate_source(source, filename, enable_line=enable_line)


def expected_outputs(source_path: PathLike) -> tuple[Path, Path]:
    """Return the output paths mandated by the old naming contract.

    ``os.path.splitext(input)[0] + ".c.coro"`` and ``+ ".c.coro.h"``.
    Note that ``foo.c`` and ``foo.h`` therefore map to the same output pair;
    tests use this helper to check conflict handling without calling into the
    translator's own implementation.
    """
    base = os.path.splitext(os.fspath(source_path))[0]
    return Path(base + ".c.coro"), Path(base + ".c.coro.h")


# ---------------------------------------------------------------------------
# Subprocess helpers
# ---------------------------------------------------------------------------

def _utf8_python_env(overrides: Mapping[str, str] | None = None) -> dict[str, str]:
    """Environment for child Python processes: UTF-8 stdio, no .pyc pollution."""
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if overrides:
        env.update({str(k): str(v) for k, v in overrides.items()})
    return env


def run_command(
    argv: Sequence[PathLike],
    *,
    cwd: PathLike | None = None,
    env: Mapping[str, str] | None = None,
    input_text: str | None = None,
    timeout: float = 120,
    errors: str = "replace",
) -> subprocess.CompletedProcess[str]:
    """Run a command without a shell and capture UTF-8 text output.

    ``env`` is the complete environment when provided (pass
    ``{**os.environ, ...}`` to extend it); ``None`` inherits the current one.
    Never checks the return code; callers assert on ``returncode``.
    Decode failures follow ``errors`` (strict for the translator CLI helper).
    """
    command = [os.fspath(arg) for arg in argv]
    return subprocess.run(
        command,
        cwd=None if cwd is None else os.fspath(cwd),
        env=None if env is None else dict(env),
        input=input_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors=errors,
        timeout=timeout,
    )


def run_cli(
    args: Sequence[PathLike],
    *,
    cwd: PathLike | None = None,
    timeout: float = 120,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run ``python ctx/co_trans.py <args...>`` as a subprocess.

    The child gets UTF-8 stdio and no bytecode writing.  ``env`` here is an
    optional *overlay* on top of that environment.  Output is decoded strictly
    as UTF-8, which is part of the CLI contract.  ``cwd`` defaults to the repo
    root.  Does not assert the return code.
    """
    if not TRANSLATOR_PATH.is_file():
        raise FileNotFoundError(
            f"translator not found: {TRANSLATOR_PATH} (ctx/co_trans.py is required)"
        )
    command = [sys.executable, str(TRANSLATOR_PATH)]
    command.extend(os.fspath(arg) for arg in args)
    return run_command(
        command,
        cwd=REPO_ROOT if cwd is None else cwd,
        env=_utf8_python_env(env),
        timeout=timeout,
        errors="strict",
    )


def run_executable(
    exe: PathLike,
    args: Sequence[PathLike] = (),
    *,
    cwd: PathLike | None = None,
    timeout: float = 60,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a compiled test binary and return its UTF-8 output (no check)."""
    command = [os.fspath(exe), *(os.fspath(arg) for arg in args)]
    return run_command(command, cwd=cwd, env=env, timeout=timeout, errors="replace")


# ---------------------------------------------------------------------------
# Workspaces and files
# ---------------------------------------------------------------------------

@contextlib.contextmanager
def temp_workspace(prefix: str = "co_trans_test_") -> Iterator[Path]:
    """Yield a fresh temporary directory; removed when the block exits."""
    with tempfile.TemporaryDirectory(prefix=prefix) as tmp:
        yield Path(tmp)


def write_source(
    directory: PathLike,
    name: str,
    source: str,
    *,
    encoding: str = "utf-8",
) -> Path:
    """Write ``source`` to ``directory/name`` exactly as given and return the path.

    No newline translation happens (``\\n`` stays LF, ``\\r\\n`` stays CRLF).
    Pass ``encoding="utf-8-sig"`` to prepend a UTF-8 BOM.  Parent directories
    are created as needed.  Use relative ``name`` for files in the workspace.
    """
    path = Path(directory) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding=encoding, newline="") as handle:
        handle.write(source)
    return path


def read_text(path: PathLike, *, encoding: str = "utf-8") -> str:
    """Read a text file without newline translation (CRLF stays visible)."""
    with open(path, "r", encoding=encoding, newline="") as handle:
        return handle.read()


def snapshot_tree(root: PathLike) -> dict[str, bytes]:
    """Return ``{relative POSIX path: bytes}`` for every regular file under root.

    Directories are not included; use :func:`list_tree` when empty leftover
    directories matter.  A missing root yields an empty mapping.
    """
    root_path = Path(root)
    if not root_path.exists():
        return {}
    files: dict[str, bytes] = {}
    for path in sorted(root_path.rglob("*")):
        if path.is_file():
            files[path.relative_to(root_path).as_posix()] = path.read_bytes()
    return files


def list_tree(root: PathLike) -> list[str]:
    """Return sorted relative POSIX paths of files and directories under root.

    Directory entries end with ``/``.  Useful to prove that a failed run left
    neither half-written outputs nor temporary files behind.
    """
    root_path = Path(root)
    if not root_path.exists():
        return []
    entries: list[str] = []
    for path in sorted(root_path.rglob("*")):
        rel = path.relative_to(root_path).as_posix()
        entries.append(rel + "/" if path.is_dir() else rel)
    return entries


# ---------------------------------------------------------------------------
# C compiler helpers
# ---------------------------------------------------------------------------

class CompileError(RuntimeError):
    """Raised when compiling/linking a test program fails."""

    def __init__(
        self,
        command: Sequence[str],
        returncode: int,
        stdout: str,
        stderr: str,
    ) -> None:
        self.command = list(command)
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        rendered = " ".join(self.command)
        super().__init__(
            f"C compiler failed (exit {returncode}): {rendered}\n"
            f"--- stdout ---\n{stdout}\n--- stderr ---\n{stderr}"
        )


@functools.lru_cache(maxsize=None)
def find_c_compiler() -> str | None:
    """Return a C compiler executable, or ``None`` if none is available.

    ``CC`` is honoured first (as an executable name or path), then ``gcc``,
    ``clang`` and ``cc`` are tried via ``PATH``.  Cached for the process.
    """
    candidates: list[str] = []
    env_cc = os.environ.get("CC", "").strip()
    if env_cc:
        candidates.append(env_cc)
    candidates.extend(["gcc", "clang", "cc"])
    for candidate in candidates:
        found = shutil.which(candidate)
        if found:
            return found
    return None


def compile_c(
    sources: Sequence[PathLike],
    output: PathLike,
    *,
    include_dirs: Sequence[PathLike] = (),
    extra_flags: Sequence[str] = (),
    cwd: PathLike | None = None,
    cc: str | None = None,
    timeout: float = 120,
) -> Path:
    """Compile/link C sources with strict flags and return the output path.

    Defaults to ``-std=c99 -Wall -Wextra -Werror -pedantic``; additional flags
    go after the sources (so link flags such as ``-lm`` work).  Relative paths
    are resolved against ``cwd`` (default: current directory).  Raises
    :class:`RuntimeError` when no compiler is available and :class:`CompileError`
    on any compiler failure; never returns a path to a missing binary.
    """
    compiler = cc or find_c_compiler()
    if compiler is None:
        raise RuntimeError(
            "no C compiler found (set CC or install gcc/clang; compile tests should skip)"
        )
    if isinstance(sources, (str, os.PathLike)):
        raise TypeError("sources must be a sequence of paths, not a single path")
    base = Path(cwd) if cwd is not None else Path.cwd()
    source_list = [Path(s) if Path(s).is_absolute() else base / s for s in sources]
    out_path = Path(output) if Path(output).is_absolute() else base / output
    out_path.parent.mkdir(parents=True, exist_ok=True)
    include_list = [Path(d) if Path(d).is_absolute() else base / d for d in include_dirs]
    command = [
        compiler,
        *DEFAULT_CFLAGS,
        *(f"-I{include}" for include in include_list),
        "-o",
        str(out_path),
        *(str(src) for src in source_list),
        *extra_flags,
    ]
    result = run_command(command, cwd=cwd, timeout=timeout, errors="replace")
    if result.returncode != 0:
        raise CompileError(command, result.returncode, result.stdout, result.stderr)
    if not out_path.is_file():
        raise CompileError(
            command,
            result.returncode,
            result.stdout,
            result.stderr + f"\ncompiler reported success but output is missing: {out_path}",
        )
    return out_path
