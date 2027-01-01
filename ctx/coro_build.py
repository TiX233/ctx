#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
废弃，请使用 co_trans.py

如果您觉得让 co_trans.py 脚本每次都经手需要编译的 c 文件判断其中是否有 _async 关键字很耗时
那么可以用此辅助脚本在编译前统一翻译所有时间戳更新的 coro 文件
需要您提供一个 coro_list.txt，并在里面提供需要翻译协程的 c 文件的路径
examples/wait_topic_keil5_stm32f103/coro_list.txt 是一个例子

Regenerate coroutine translation outputs for every file in coro_list.txt.

The normal Keil flow runs co_trans.py once per file before compiling
that file.  This script is meant to run once in "Before Build" instead:

    python ../../ctx/coro_build.py

For each .c listed in coro_list.txt it checks:

    <file>.c  vs  <file>.c.coro  and  <file>.c.coro.h

and only calls the translator when the .c file is newer, an output is missing,
co_trans.py itself is newer than the outputs, or an output is **poisoned**.

Translation failures are written by co_trans.py as poison outputs: both
``.coro`` and ``.coro.h`` are atomically replaced with ``#error`` files whose
first line starts with ``/* CTX_CO_TRANSLATION_FAILED`` (see
``co_trans.POISON_MARKER``).  Detection requires that exact first-line prefix
(after an optional UTF-8 BOM / leading whitespace); the marker appearing later
in an otherwise healthy output (for example in a generated function name or a
source comment) is not treated as poison.  ``check_needed`` always treats such
outputs as outdated, regardless of timestamps, so the next run retries the
source and a fixed source automatically replaces the poison.  A failed
``process`` still counts as failed and makes this script exit non-zero; it is
never ignored.

Usage:
    python coro_build.py [--list PATH] [--translator PATH] [--line] [--force]

Exit code is 0 on success, 1 if any file failed.  Keil should stop the build
when the exit code is non-zero (Before Build -> "Stop on exit code").
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import sys
import time
from pathlib import Path


POISON_MARKER = "CTX_CO_TRANSLATION_FAILED"
_POISON_HEAD_BYTES = 1024
_POISON_FIRST_LINE = ("/* " + POISON_MARKER).encode("ascii")


def eprint(*args: object) -> None:
    print(*args, file=sys.stderr)


def load_translator(path: Path):
    """Import co_trans.py without running its __main__ block."""
    spec = importlib.util.spec_from_file_location("co_trans_module", str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load translator: {path}")
    module = importlib.util.module_from_spec(spec)
    # Register it so dataclasses/typing introspection in the translator works.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def read_list(list_path: Path) -> list[Path]:
    """Read coro_list.txt; relative paths are relative to the list file."""
    if not list_path.is_file():
        raise FileNotFoundError(f"coro list not found: {list_path}")

    base = list_path.resolve().parent
    result: list[Path] = []
    text = list_path.read_text(encoding="utf-8-sig")
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        # Allow quoted paths, in case a path contains spaces.
        if (line.startswith('"') and line.endswith('"')) or (
            line.startswith("'") and line.endswith("'")
        ):
            line = line[1:-1]
        p = Path(line)
        if not p.is_absolute():
            p = base / p
        p = Path(os.path.normpath(str(p)))
        if not p.is_file():
            raise FileNotFoundError(
                f"{list_path.name}:{lineno}: source file not found: {p}"
            )
        result.append(p)
    return result


def output_paths(source: Path) -> tuple[Path, Path]:
    # Matches co_trans.py: base = os.path.splitext(input)[0]
    # then base + '.c.coro' / base + '.c.coro.h'
    base = os.path.splitext(str(source))[0]
    return Path(base + ".c.coro"), Path(base + ".c.coro.h")


def check_needed(
    source: Path,
    outputs: tuple[Path, Path],
    translator_mtime_ns: int,
    force: bool,
) -> tuple[bool, str]:
    # Poisoned outputs must always be retried, even if timestamps look fresh
    # (or --force would otherwise hide the poison reason).  Only a small head
    # is read; the strict first-line prefix check avoids false positives when
    # healthy output merely contains the marker text later on.
    poisoned = [p for p in outputs if is_poisoned_output(p)]
    if poisoned:
        return True, "poison detected in " + ", ".join(p.name for p in poisoned)

    if force:
        return True, "forced"

    missing = [p for p in outputs if not p.is_file()]
    if missing:
        return True, "missing " + ", ".join(p.name for p in missing)

    empty = [p for p in outputs if p.stat().st_size == 0]
    if empty:
        return True, "empty " + ", ".join(p.name for p in empty)

    source_ns = source.stat().st_mtime_ns
    oldest_output_ns = min(p.stat().st_mtime_ns for p in outputs)

    if source_ns > oldest_output_ns:
        return True, "source newer"

    if translator_mtime_ns > oldest_output_ns:
        return True, "translator newer"

    return False, "up to date"


def is_poisoned_output(path: Path) -> bool:
    """Return True only if *path* opens with the co_trans poison first line.

    An optional UTF-8 BOM and leading whitespace are skipped; the next bytes must
    start with ``/* CTX_CO_TRANSLATION_FAILED``.  Marker text elsewhere in a
    healthy output is deliberately ignored, so such files stay "up to date".
    """

    try:
        with open(path, "rb") as fh:
            head = fh.read(_POISON_HEAD_BYTES)
    except OSError:
        return False
    if head.startswith(b"\xef\xbb\xbf"):
        head = head[3:]
    head = head.lstrip(b" \t\r\n\f\v")
    return head.startswith(_POISON_FIRST_LINE)


def main() -> int:
    script_dir = Path(__file__).resolve().parent
    project_root = script_dir.parent

    parser = argparse.ArgumentParser(
        description="Regenerate coro outputs for all files in coro_list.txt."
    )
    parser.add_argument(
        "--list",
        default=str(project_root / "coro_list.txt"),
        help="path to coro_list.txt (default: ../coro_list.txt)",
    )
    parser.add_argument(
        "--translator",
        default=str(script_dir / "co_trans.py"),
        help="path to co_trans.py or legacy coro_translater.py (default: ./co_trans.py)",
    )
    parser.add_argument(
        "--line",
        action="store_true",
        help="pass --line to the translator (emit #line directives)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="regenerate every listed file, regardless of timestamps",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="only print files that are regenerated or fail",
    )
    args = parser.parse_args()

    list_path = Path(args.list).resolve()
    translator_path = Path(args.translator).resolve()

    if not translator_path.is_file():
        eprint(f"coro_build: translator not found: {translator_path}")
        return 1

    try:
        sources = read_list(list_path)
    except Exception as exc:
        eprint(f"coro_build: {exc}")
        return 1

    if not sources:
        if not args.quiet:
            print(f"coro_build: no files in {list_path.name}")
        return 0

    try:
        translator = load_translator(translator_path)
    except Exception as exc:
        eprint(f"coro_build: failed to import translator: {exc}")
        return 1

    translator_ns = translator_path.stat().st_mtime_ns
    generated = 0
    skipped = 0
    failed = 0
    started = time.perf_counter()

    if not args.quiet:
        print(f"coro_build: {len(sources)} file(s), list={list_path}")
        print(f"coro_build: translator={translator_path}")

    for source in sources:
        outputs = output_paths(source)
        try:
            needed, reason = check_needed(
                source, outputs, translator_ns, args.force
            )
        except Exception as exc:
            eprint(f"[err ] {source}: {exc}")
            failed += 1
            continue

        if not needed:
            skipped += 1
            if not args.quiet:
                print(f"[skip] {source} ({reason})")
            continue

        print(f"[gen ] {source} ({reason})")
        try:
            translator.process(str(source), args.line)
        except SystemExit as exc:
            # argparse should not run here, but do not let it kill the build
            # with a confusing half-finished state.
            eprint(f"[err ] {source}: translator exited ({exc.code})")
            failed += 1
            continue
        except Exception as exc:
            eprint(f"[err ] {source}: {exc}")
            failed += 1
            continue

        if not outputs[0].is_file() or not outputs[1].is_file():
            # The translator writes nothing when the source has no _async
            # functions.  That is not a build error, but report it clearly.
            eprint(f"[warn] {source}: no output generated (no _async functions?)")
            skipped += 1
        else:
            generated += 1

    elapsed = time.perf_counter() - started
    exit_code = 1 if failed else 0
    print(
        f"coro_build: {generated} generated, {skipped} up-to-date/skipped, "
        f"{failed} failed, {elapsed:.2f}s, exit {exit_code}"
    )
    return exit_code


if __name__ == "__main__":
    exit_code = main()
    # Use os._exit so a late stdout/stderr teardown problem cannot turn a
    # successful run into a non-zero process exit code inside Keil.
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(exit_code)
