#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Regression tests that translate the repository examples with ``ctx/co_trans.py``.

The examples are *copied* into a throw-away workspace before translating, so
the committed example sources and their checked-in ``.coro``/``.coro.h`` files
are never touched (the tests snapshot the watched directories before/after and
compare).  Four sources are covered:

* ``examples/events_cmake_win/main.c``  -> task_wait_events, task_events_publisher
* ``examples/mutex_cmake_win/main.c``   -> task_1, task_2, task_3
* ``examples/wait_topic_keil5_stm32f103/Core/Src/app_btn.c``      -> btn_check
* ``examples/wait_topic_keil5_stm32f103/Core/Src/app_led_blink.c`` -> led_blink

Every case is checked for:

* successful translation via the new CLI and creation of both outputs;
* no active ``_async/_await/_await_static/_yield/_var_local/_var_frame`` token
  in the generated files (comments, strings and preprocessor lines ignored);
* template V2.2 / design section 7 structure: ``CTX_CO_`` header guard,
  ``struct _coval_<f>`` frames, ``_co_<f>`` prototypes/wrappers,
  ``_cocb_<f>`` callbacks, and a first ``#include`` of the generated header;
* application-level expectations (the awaits were really translated into
  ``_co_<callee>`` calls; the mutex example's safe ``_var_local`` local is not
  promoted into the frame).

For the two Windows examples an additional compile-only check is attempted
with the real ``ctx``/``events``/``mutex``/``ltx`` headers and the stock
example flags (``-std=c99 -Wall -g -O0``).  A preflight compile of just the
headers decides whether the platform headers (``windows.h`` etc.) are usable
in this environment; if not, the compile check is skipped with a clear reason
while the translation/structure checks still run and can fail.  The examples
are never executed: their schedulers never return and they rely on real wall
clock time.  The Keil sources need the STM32 HAL/CMSIS toolchain and are
therefore only translated and structurally checked.

One extra lightweight integration regression covers ``ctx/coro_build.py``:
the two Keil sources and ``coro_list.txt`` are copied into a temporary
directory (keeping the list's ``Core/Src/...`` layout), ``coro_build.py
--list ... --force`` must succeed and generate both output pairs through the
default ``ctx/co_trans.py`` translator, and a second invocation without
``--force`` must report both files as up-to-date/skipped without rewriting
them.

Run with::

    python -m unittest discover -s tests -p "test_co_trans_examples.py" -v
    python tests/test_co_trans_examples.py -v
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import unittest
from dataclasses import dataclass
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
SUPPORT_DIR = TESTS_DIR / "support"
REPO_ROOT = TESTS_DIR.parent

if str(SUPPORT_DIR) not in sys.path:
    sys.path.insert(0, str(SUPPORT_DIR))

from co_testlib import (  # noqa: E402
    TRANSLATOR_PATH,
    expected_outputs,
    find_c_compiler,
    read_text,
    run_cli,
    run_command,
    snapshot_tree,
    temp_workspace,
)

EVENTS_DIR = REPO_ROOT / "examples" / "events_cmake_win"
MUTEX_DIR = REPO_ROOT / "examples" / "mutex_cmake_win"
KEIL_ROOT = REPO_ROOT / "examples" / "wait_topic_keil5_stm32f103"
KEIL_SRC_DIR = KEIL_ROOT / "Core" / "Src"
KEIL_LIST = KEIL_ROOT / "coro_list.txt"
CORO_BUILD = REPO_ROOT / "ctx" / "coro_build.py"

# Compile-only settings for the Windows examples; mirror examples/*/CMakeLists.txt.
EXAMPLE_CFLAGS = ("-std=c99", "-Wall", "-g", "-O0")
EXAMPLE_STRICT_CFLAGS = ("-std=c99", "-Wall", "-Wextra", "-O0")

_ACTIVE_RE = re.compile(r"\b(_async|_await_static|_await|_yield|_var_local|_var_frame)\b")


@dataclass(frozen=True)
class ExampleCase:
    name: str
    source: Path
    support_entries: tuple[str, ...]  # files/directories copied next to the source
    expected_functions: tuple[str, ...]
    expected_coro_patterns: tuple[str, ...]  # evidence that awaits were translated
    watched_dir: Path  # repository directory that must stay byte-identical
    compile_kind: str | None = None  # "events" / "mutex" / None (translate only)


EXAMPLES = (
    ExampleCase(
        name="events",
        source=EVENTS_DIR / "main.c",
        support_entries=("main.h", "ltx_config"),
        expected_functions=("task_wait_events", "task_events_publisher"),
        expected_coro_patterns=("_co_ctx_wait_events(", "_co_delay_ticks("),
        watched_dir=EVENTS_DIR,
        compile_kind="events",
    ),
    ExampleCase(
        name="mutex",
        source=MUTEX_DIR / "main.c",
        support_entries=("main.h", "ltx_config"),
        expected_functions=("task_1", "task_2", "task_3"),
        expected_coro_patterns=(
            "_co_ctx_mutex_take(",
            "_co_ctx_mutex_give(",
            "_co_delay_ticks(",
        ),
        watched_dir=MUTEX_DIR,
        compile_kind="mutex",
    ),
    ExampleCase(
        name="keil_btn",
        source=KEIL_SRC_DIR / "app_btn.c",
        support_entries=(),
        expected_functions=("btn_check",),
        expected_coro_patterns=("_co_wait_topic(", "_co_led_blink("),
        watched_dir=KEIL_SRC_DIR,
    ),
    ExampleCase(
        name="keil_led_blink",
        source=KEIL_SRC_DIR / "app_led_blink.c",
        support_entries=(),
        expected_functions=("led_blink",),
        expected_coro_patterns=("_co_delay_ticks(", "led_set("),
        watched_dir=KEIL_SRC_DIR,
    ),
)


# ---------------------------------------------------------------------------
# Generated-code inspection (kept local so this module is self-contained)
# ---------------------------------------------------------------------------

def _strip_c_non_code(text: str) -> str:
    """Remove comments, string/char literals and preprocessor lines from C text."""
    cleaned: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            end = text.find("*/", i + 2)
            i = n if end < 0 else end + 2
            cleaned.append(" ")
        elif ch == "/" and i + 1 < n and text[i + 1] == "/":
            end = text.find("\n", i + 2)
            i = n if end < 0 else end
            cleaned.append(" ")
        elif ch in "\"'":
            quote = ch
            i += 1
            while i < n:
                if text[i] == "\\":
                    i += 2
                    continue
                if text[i] == quote:
                    i += 1
                    break
                if text[i] == "\n":
                    break
                i += 1
            cleaned.append(" ")
        else:
            cleaned.append(ch)
            i += 1
    return "\n".join(
        line for line in "".join(cleaned).splitlines() if not line.lstrip().startswith("#")
    )


def active_async_keywords(text: str) -> list[str]:
    return sorted(set(_ACTIVE_RE.findall(_strip_c_non_code(text))))


def _struct_block(header_text: str, function: str) -> str:
    match = re.search(
        rf"struct\s+_coval_{re.escape(function)}\s*\{{(.*?)\}}\s*;",
        header_text,
        re.DOTALL,
    )
    return match.group(1) if match else ""


def _check_generated_contract(
    test: unittest.TestCase,
    example: ExampleCase,
    header_text: str,
    coro_text: str,
    header_name: str,
) -> None:
    active = sorted(
        set(active_async_keywords(header_text)) | set(active_async_keywords(coro_text))
    )
    test.assertEqual(
        active,
        [],
        msg=(
            f"{example.name}: generated output still contains active async "
            f"keywords {active}\n----- header -----\n{header_text[:3000]}\n"
            f"----- coro head -----\n{coro_text[:3000]}"
        ),
    )

    guard = re.search(r"^\s*#\s*ifndef\s+([A-Za-z_]\w*)", header_text, re.MULTILINE)
    test.assertIsNotNone(guard, msg=f"{example.name}: header has no include guard")
    assert guard is not None
    test.assertTrue(
        guard.group(1).startswith("CTX_CO_"),
        msg=f"{example.name}: header guard {guard.group(1)!r} must start with CTX_CO_",
    )

    includes = re.findall(r'^\s*#\s*include\s+"([^"]+)"', coro_text, re.MULTILINE)
    test.assertTrue(includes, msg=f"{example.name}: generated .coro has no #include")
    test.assertEqual(
        Path(includes[0]).name,
        Path(header_name).name,
        msg=f"{example.name}: first #include must be the generated header",
    )

    for func in example.expected_functions:
        test.assertIn(
            f"struct _coval_{func}",
            header_text,
            msg=f"{example.name}: header lacks struct _coval_{func}",
        )
        test.assertRegex(
            header_text,
            rf"\b_co_{re.escape(func)}\s*\(",
            msg=f"{example.name}: header lacks _co_{func} prototype",
        )
        test.assertRegex(
            coro_text,
            rf"\b_cocb_{re.escape(func)}\s*\(",
            msg=f"{example.name}: .coro lacks _cocb_{func} callback",
        )
        test.assertRegex(
            coro_text,
            rf"\b_co_{re.escape(func)}\s*\(",
            msg=f"{example.name}: .coro lacks _co_{func} wrapper",
        )
    for pattern in example.expected_coro_patterns:
        test.assertIn(
            pattern,
            coro_text,
            msg=f"{example.name}: generated .coro should translate awaits into {pattern!r}",
        )


# ---------------------------------------------------------------------------
# Test class
# ---------------------------------------------------------------------------

class ExampleTranslationTests(unittest.TestCase):
    """Copy -> translate -> structural / compile-only validation of examples."""

    maxDiff = None

    @classmethod
    def setUpClass(cls) -> None:
        if not TRANSLATOR_PATH.is_file():
            raise unittest.SkipTest(
                f"translator not delivered yet: {TRANSLATOR_PATH}; "
                "skipping example translation regression tests"
            )
        for example in EXAMPLES:
            if not example.source.is_file():
                raise RuntimeError(f"example source missing: {example.source}")

    def _example(self, name: str) -> ExampleCase:
        for example in EXAMPLES:
            if example.name == name:
                return example
        raise AssertionError(f"unknown example case: {name}")

    # -- copying / translating ---------------------------------------------

    def _copy_example(self, example: ExampleCase, workspace: Path) -> Path:
        """Copy the source and its support entries into *workspace* root."""
        source_dir = example.source.parent
        for entry in example.support_entries:
            src = source_dir / entry
            dst = workspace / entry
            if src.is_dir():
                shutil.copytree(src, dst)
            elif src.is_file():
                shutil.copyfile(src, dst)
            else:
                raise RuntimeError(f"example support entry missing: {src}")
        target = workspace / example.source.name
        shutil.copyfile(example.source, target)
        self.assertEqual(
            target.read_bytes(),
            example.source.read_bytes(),
            msg=f"copy of {example.source} differs from the original",
        )
        return target

    def _translate(self, example: ExampleCase, workspace: Path) -> tuple[Path, Path, str, str]:
        """Copy, run the new CLI on the copy, return (coro, header, header_text, coro_text)."""
        before = snapshot_tree(example.watched_dir)
        source = self._copy_example(example, workspace)
        result = run_cli([str(source)], cwd=workspace, timeout=120)
        self.assertEqual(
            result.returncode,
            0,
            msg=(
                f"{example.name}: translator CLI failed (exit {result.returncode})\n"
                f"source: {example.source}\n----- stdout -----\n{result.stdout}\n"
                f"----- stderr -----\n{result.stderr}"
            ),
        )
        self.assertIn(
            "Generated:",
            result.stdout,
            msg=(
                f"{example.name}: CLI success output should mention 'Generated:'\n"
                f"stdout: {result.stdout!r}"
            ),
        )
        coro_path, header_path = expected_outputs(source)
        self.assertTrue(
            coro_path.is_file(), msg=f"{example.name}: missing generated {coro_path}"
        )
        self.assertTrue(
            header_path.is_file(), msg=f"{example.name}: missing generated {header_path}"
        )
        # Translation must not rewrite the input source nor leave anything in
        # the repository examples directory.
        self.assertEqual(
            source.read_bytes(),
            example.source.read_bytes(),
            msg=f"{example.name}: translator modified its input source",
        )
        self.assertEqual(
            snapshot_tree(example.watched_dir),
            before,
            msg=(
                f"{example.name}: repository directory {example.watched_dir} was "
                "modified by translation (expected only temp copies to change)"
            ),
        )
        try:
            header_text = read_text(header_path)
            coro_text = read_text(coro_path)
        except UnicodeDecodeError as exc:
            self.fail(f"{example.name}: generated files are not UTF-8: {exc}")
        return coro_path, header_path, header_text, coro_text

    # -- tests --------------------------------------------------------------

    def test_examples_translate_and_keep_structure(self) -> None:
        for example in EXAMPLES:
            with self.subTest(example=example.name):
                with temp_workspace(prefix=f"co_trans_example_{example.name}_") as workspace:
                    _coro, header_path, header_text, coro_text = self._translate(
                        example, workspace
                    )
                    _check_generated_contract(
                        self, example, header_text, coro_text, header_path.name
                    )

    def test_mutex_var_local_is_not_promoted(self) -> None:
        """task_1's ``_var_local uint8_t flag_is_time_out`` must stay on the stack."""
        example = next(item for item in EXAMPLES if item.name == "mutex")
        with temp_workspace(prefix="co_trans_example_mutex_varlocal_") as workspace:
            _coro, _header, header_text, coro_text = self._translate(example, workspace)
            block = _struct_block(header_text, "task_1")
            self.assertTrue(block, msg="task_1 frame struct not found in generated header")
            self.assertNotIn(
                "flag_is_time_out",
                block,
                msg=(
                    "safe _var_local flag_is_time_out must not be a frame field "
                    f"(design section 8.4); frame block was:\n{block}"
                ),
            )
            self.assertNotIn(
                "->flag_is_time_out",
                coro_text,
                msg="safe _var_local flag_is_time_out must not be accessed through the frame",
            )
            self.assertRegex(
                coro_text,
                r"\buint8_t\s+flag_is_time_out\b",
                msg="task_1 should still declare flag_is_time_out as a stack local",
            )

    def test_events_events_get_is_not_promoted(self) -> None:
        """``events_get`` is only read via binary ``&`` after its await.

        Acceptance feedback: ``events_wait_for & (~events_get)`` used to mark
        every local in the expression as address-escaped, which over-promoted
        the await receiver ``events_get`` into the frame.  Binary ``&`` must not
        mark address escapes, so ``events_get`` stays a stack local and the
        generated header must not contain an ``events_get`` frame field.
        """
        example = self._example("events")
        with temp_workspace(prefix="co_trans_example_events_get_") as workspace:
            _coro, _header, header_text, coro_text = self._translate(example, workspace)
            block = _struct_block(header_text, "task_wait_events")
            self.assertTrue(block, msg="task_wait_events frame struct not found in generated header")
            self.assertNotIn(
                "events_get",
                block,
                msg=(
                    "events_get must not be a frame field: binary & must not mark "
                    f"address escapes (frame block was:\n{block})"
                ),
            )
            self.assertNotIn(
                "->events_get",
                coro_text,
                msg="events_get must not be accessed through the frame",
            )
            self.assertRegex(
                coro_text,
                r"\buint32_t\s+events_get\b",
                msg="task_wait_events should still declare events_get as a stack local",
            )
            self.assertRegex(
                coro_text,
                r"events_wait_for\s*&\s*\(\s*~\s*events_get\s*\)",
                msg="the bitwise-& expressions should be preserved",
            )

    def test_keil_coro_build_list_integration(self) -> None:
        """``coro_build.py --list`` drives ``co_trans.py`` by default and skips up-to-date files."""
        self.assertTrue(CORO_BUILD.is_file(), msg=f"missing coro_build.py: {CORO_BUILD}")
        self.assertTrue(KEIL_LIST.is_file(), msg=f"missing Keil coro_list.txt: {KEIL_LIST}")
        rel_sources = (
            ("Core/Src/app_btn.c", self._example("keil_btn")),
            ("Core/Src/app_led_blink.c", self._example("keil_led_blink")),
        )
        original_list = KEIL_LIST.read_bytes()
        watched_before = snapshot_tree(KEIL_SRC_DIR)

        with temp_workspace(prefix="co_trans_example_coro_build_") as workspace:
            # The repository list uses paths relative to its own directory:
            # ./Core/Src/app_btn.c and ./Core/Src/app_led_blink.c.  Recreate
            # that layout so the copied list drives the copied sources.
            for rel, _example in rel_sources:
                destination = workspace / rel
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(KEIL_ROOT / rel, destination)
            list_path = workspace / "coro_list.txt"
            shutil.copyfile(KEIL_LIST, list_path)

            def run_build(*extra: str) -> subprocess.CompletedProcess[str]:
                return run_command(
                    [sys.executable, str(CORO_BUILD), "--list", str(list_path), *extra],
                    cwd=workspace,
                    timeout=120,
                )

            # 1. --force regenerates both files through the default translator.
            first = run_build("--force")
            self.assertEqual(
                first.returncode,
                0,
                msg=(
                    "coro_build.py --list --force failed\n"
                    f"----- stdout -----\n{first.stdout}\n----- stderr -----\n{first.stderr}"
                ),
            )
            self.assertIn(
                "coro_build: translator=",
                first.stdout,
                msg=f"coro_build should report the translator it used:\n{first.stdout}",
            )
            self.assertIn(
                str(TRANSLATOR_PATH.resolve()),
                first.stdout,
                msg=(
                    "coro_build.py must default to the new ctx/co_trans.py; got:\n"
                    f"{first.stdout}"
                ),
            )
            self.assertNotIn("coro_translater.py", first.stdout)
            self.assertIn("2 generated, 0 up-to-date/skipped, 0 failed", first.stdout)
            self.assertEqual(first.stdout.count("[gen ]"), 2)
            self.assertNotIn("[skip]", first.stdout)

            generated: dict[Path, tuple[bytes, int]] = {}
            for rel, example in rel_sources:
                source = workspace / rel
                self.assertEqual(
                    source.read_bytes(),
                    (KEIL_ROOT / rel).read_bytes(),
                    msg=f"coro_build modified its input {rel}",
                )
                coro_path, header_path = expected_outputs(source)
                self.assertTrue(
                    coro_path.is_file(), msg=f"coro_build did not generate {coro_path.name}"
                )
                self.assertTrue(
                    header_path.is_file(), msg=f"coro_build did not generate {header_path.name}"
                )
                _check_generated_contract(
                    self,
                    example,
                    read_text(header_path),
                    read_text(coro_path),
                    header_path.name,
                )
                generated[coro_path] = (
                    coro_path.read_bytes(),
                    coro_path.stat().st_mtime_ns,
                )
                generated[header_path] = (
                    header_path.read_bytes(),
                    header_path.stat().st_mtime_ns,
                )

            # 2. A second run without --force must treat both as up to date.
            second = run_build()
            self.assertEqual(
                second.returncode,
                0,
                msg=(
                    "coro_build.py (up-to-date check) failed\n"
                    f"----- stdout -----\n{second.stdout}\n----- stderr -----\n{second.stderr}"
                ),
            )
            self.assertIn(str(TRANSLATOR_PATH.resolve()), second.stdout)
            self.assertIn("0 generated, 2 up-to-date/skipped, 0 failed", second.stdout)
            self.assertEqual(
                second.stdout.count("[skip]"),
                2,
                msg=f"expected two [skip] lines, got:\n{second.stdout}",
            )
            self.assertNotIn("[gen ]", second.stdout)
            for path, (content, mtime_ns) in generated.items():
                self.assertEqual(
                    path.read_bytes(),
                    content,
                    msg=f"coro_build rewrote an up-to-date output: {path}",
                )
                self.assertEqual(
                    path.stat().st_mtime_ns,
                    mtime_ns,
                    msg=f"coro_build touched an up-to-date output: {path}",
                )

        self.assertEqual(
            KEIL_LIST.read_bytes(),
            original_list,
            msg="repository coro_list.txt was modified",
        )
        self.assertEqual(
            snapshot_tree(KEIL_SRC_DIR),
            watched_before,
            msg="repository Keil example sources/outputs were modified",
        )

    def test_events_example_compiles_with_real_ltx_headers(self) -> None:
        example = next(item for item in EXAMPLES if item.name == "events")
        self._compile_only(example)

    def test_mutex_example_compiles_with_real_ltx_headers(self) -> None:
        example = next(item for item in EXAMPLES if item.name == "mutex")
        self._compile_only(example)

    # -- compile-only helper ------------------------------------------------

    def _compile_only(self, example: ExampleCase) -> None:
        cc = find_c_compiler()
        if cc is None:
            self.skipTest(
                "no C compiler found (set CC or install gcc/clang/cc); "
                f"skipping compile-only check of {example.name}"
            )
        if example.compile_kind not in ("events", "mutex"):
            self.skipTest(f"{example.name} has no compile-only configuration")

        with temp_workspace(prefix=f"co_trans_example_compile_{example.name}_") as workspace:
            main_c = self._copy_example(example, workspace)
            translate = run_cli([str(main_c)], cwd=workspace, timeout=120)
            self.assertEqual(
                translate.returncode,
                0,
                msg=(
                    f"{example.name}: translation failed before compile-only check\n"
                    f"stderr:\n{translate.stderr}"
                ),
            )

            component = "events" if example.compile_kind == "events" else "mutex"
            include_dirs = [
                workspace,
                REPO_ROOT / "ctx",
                REPO_ROOT / "ctx" / component,
                REPO_ROOT / "examples" / "ltx",
                workspace / "ltx_config",
            ]
            include_flags = [f"-I{directory}" for directory in include_dirs]
            header = f"ctx_{component}.h"
            probe = workspace / "header_probe.c"
            probe.write_text(
                '#include "main.h"\n'
                '#include "ltx.h"\n'
                '#include "ctx.h"\n'
                f'#include "{header}"\n'
                "int main(void) { return 0; }\n",
                encoding="utf-8",
                newline="\n",
            )
            probe_obj = workspace / "header_probe.o"
            preflight = run_command(
                [cc, *EXAMPLE_CFLAGS, *include_flags, "-c", str(probe), "-o", str(probe_obj)],
                cwd=workspace,
                timeout=120,
            )
            if preflight.returncode != 0:
                self.skipTest(
                    f"{example.name}: platform headers required to compile this example "
                    f"are not usable with {Path(cc).name} in this environment; "
                    "translation/structure checks still ran.\n"
                    f"----- preflight stderr (first 1500 chars) -----\n"
                    f"{preflight.stderr[:1500]}"
                )

            # 1. Stock example flags must compile the translated source (and the
            #    generated .coro/.coro.h it includes) cleanly.
            obj = workspace / "main.o"
            stock = run_command(
                [cc, *EXAMPLE_CFLAGS, *include_flags, "-c", str(main_c), "-o", str(obj)],
                cwd=workspace,
                timeout=120,
            )
            self.assertEqual(
                stock.returncode,
                0,
                msg=(
                    f"{example.name}: compile-only check failed with real ltx/ctx "
                    f"headers (project flags {' '.join(EXAMPLE_CFLAGS)})\n"
                    f"----- command -----\n{' '.join(str(arg) for arg in stock.args)}\n"
                    f"----- stderr -----\n{stock.stderr}"
                ),
            )
            self.assertTrue(obj.is_file(), msg=f"{example.name}: compiler produced no object")

            # 2. The translator-generated code should not add warnings of its
            #    own under -Wall -Wextra (the example/core sources may have
            #    legacy warnings, so only diagnostics in the generated files
            #    count here; strict -Werror coverage lives in the property tests).
            strict_obj = workspace / "main_extra.o"
            strict = run_command(
                [cc, *EXAMPLE_STRICT_CFLAGS, *include_flags, "-c", str(main_c),
                 "-o", str(strict_obj)],
                cwd=workspace,
                timeout=120,
            )
            self.assertEqual(
                strict.returncode,
                0,
                msg=(
                    f"{example.name}: -Wall -Wextra compile of the translated example "
                    f"failed\n----- stderr -----\n{strict.stderr}"
                ),
            )
            generated_warnings = [
                line
                for line in strict.stderr.splitlines()
                if "warning:" in line and re.search(r"\.coro(?:\.h)?:\d+(?::\d+)?:", line)
            ]
            self.assertEqual(
                generated_warnings,
                [],
                msg=(
                    f"{example.name}: translator-generated code emitted warnings under "
                    f"-Wall -Wextra\n" + "\n".join(generated_warnings)
                ),
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
