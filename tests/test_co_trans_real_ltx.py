#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Optional real-ltx integration tests for ``ctx/co_trans.py`` output.

This layer compiles fixtures against the real ``examples/ltx/ltx.c`` +
``ctx/ctx.c`` implementation using the test-only virtual-clock platform layer
in ``tests/support/ltx_test_config``.  It checks that generated code is not
only compatible with the minimal test runtime, but also runs on the real ltx V4
scheduler, alarms, topics, ctx state machine and pool implementation,
deterministically and without Windows-specific code.

Two fixtures are covered:

* ``tests/fixtures/real_ltx/smoke.c`` (driver ``real_ltx_main.c``): await/yield,
  delay, wait_topic and _await_static on the real ltx scheduler.
* ``tests/fixtures/real_ltx/clean_smoke.c`` (driver ``real_ltx_clean_main.c``):
  six phases of ``_scope``/``_clean`` cancellation and normal cleanup on the
  real ltx+ctx runtime, including nested parent/child chains, a no-scope task,
  wait_topic/timer detachment, destroying a READY parent with a completed
  child (the production ``ctx_coro_destroy`` fix) and a static ``_await_static``
  child.  The fixture/driver are compiled with the full strict flag set; only
  the published ``ctx/ctx.c`` is compiled with ``-Wno-unused-parameter`` for
  its historical unused parameters.

The primary compile/run coverage is in ``tests/test_co_trans_compile.py``; this
file is optional integration and skips cleanly when the compiler or the new
translator is unavailable.  It never writes inside the repository: the fixture
copy, generated files and executable all live in a temporary workspace.
"""

from __future__ import annotations

import shutil
import sys
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent
SUPPORT_DIR = TESTS_DIR / "support"
FIXTURE = TESTS_DIR / "fixtures" / "real_ltx" / "smoke.c"
DRIVER = SUPPORT_DIR / "real_ltx_main.c"
CLEAN_FIXTURE = TESTS_DIR / "fixtures" / "real_ltx" / "clean_smoke.c"
CLEAN_DRIVER = SUPPORT_DIR / "real_ltx_clean_main.c"
CONFIG_DIR = SUPPORT_DIR / "ltx_test_config"
REAL_LTX_SOURCE = REPO_ROOT / "examples" / "ltx" / "ltx.c"
REAL_CTX_SOURCE = REPO_ROOT / "ctx" / "ctx.c"

CLEAN_PHASES = 6
CLEAN_EXPECTED_TICKS = (4, 8, 11, 12, 13, 16)
CLEAN_EXPECTED_TRACES = (
    "ABcCdGxyzDeprqF",
    "ABNCDTKdmaQR",
    "ndKQR",
    "wdcDPR",
    "TfcDxERrAqF",
    "PpSsdKcCQR",
)

if str(SUPPORT_DIR) not in sys.path:
    sys.path.insert(0, str(SUPPORT_DIR))

from co_testlib import (  # noqa: E402
    CompileError,
    TRANSLATOR_PATH,
    compile_c,
    expected_outputs,
    find_c_compiler,
    run_cli,
    run_executable,
    temp_workspace,
)

OPT_LEVELS = ("-O0", "-O2")


class RealLtxSmokeTests(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls) -> None:
        if find_c_compiler() is None:
            raise unittest.SkipTest(
                "no C compiler found (set CC or install gcc/clang/cc); "
                "skipping optional real-ltx integration test"
            )
        if not TRANSLATOR_PATH.is_file():
            raise unittest.SkipTest(
                f"translator not delivered yet: {TRANSLATOR_PATH}; "
                "skipping optional real-ltx integration test"
            )
        missing = [
            str(path)
            for path in (
                FIXTURE,
                DRIVER,
                CONFIG_DIR / "main.h",
                CONFIG_DIR / "ltx_config.h",
                REAL_LTX_SOURCE,
                REAL_CTX_SOURCE,
            )
            if not path.is_file()
        ]
        if missing:
            raise unittest.SkipTest(
                "optional real-ltx layer unavailable; missing: " + ", ".join(missing)
            )

    def _compile_and_run(self, opt_flag: str) -> tuple[int, str, str]:
        with temp_workspace(prefix="co_trans_real_ltx_") as workspace:
            source = workspace / FIXTURE.name
            shutil.copyfile(FIXTURE, source)

            translated = run_cli([str(source)], timeout=120)
            self.assertEqual(
                translated.returncode,
                0,
                msg=(
                    "translator CLI failed for real-ltx smoke fixture\n"
                    f"stdout:\n{translated.stdout}\nstderr:\n{translated.stderr}"
                ),
            )
            coro_path, header_path = expected_outputs(source)
            self.assertTrue(coro_path.is_file(), msg=f"missing {coro_path}")
            self.assertTrue(header_path.is_file(), msg=f"missing {header_path}")

            exe = workspace / "real_ltx_smoke.exe"
            try:
                compile_c(
                    sources=[source, DRIVER, REAL_CTX_SOURCE, REAL_LTX_SOURCE],
                    output=exe,
                    # Search order matters: ltx_test_config supplies main.h and
                    # ltx_config.h (virtual tick, no Windows headers), then the
                    # real ltx/ctx sources, then the workspace's generated files.
                    include_dirs=[
                        CONFIG_DIR,
                        REPO_ROOT / "examples" / "ltx",
                        REPO_ROOT / "ctx",
                        workspace,
                    ],
                    # Published ctx.c has historical unused-parameter warnings;
                    # generated fixture code and the driver stay fully strict.
                    extra_flags=[opt_flag, "-Wno-unused-parameter"],
                    cwd=workspace,
                )
            except CompileError as exc:
                self.fail(
                    f"real-ltx compile failed for smoke.c ({opt_flag})\n{exc}"
                )

            result = run_executable(exe, cwd=workspace, timeout=30)
            return result.returncode, result.stdout, result.stderr

    def _check(self, opt_flag: str) -> None:
        rc, stdout, stderr = self._compile_and_run(opt_flag)
        self.assertEqual(
            rc,
            0,
            msg=(
                f"real-ltx smoke ({opt_flag}) exited {rc}\n"
                f"stdout:\n{stdout}\nstderr:\n{stderr}"
            ),
        )
        self.assertIn("PASS real_ltx_smoke", stdout)
        self.assertIn("real-ltx virtual tick: 22", stdout)
        trace_lines = [line for line in stdout.splitlines() if line.startswith("[tick ")]
        self.assertEqual(
            len(trace_lines),
            15,
            msg=f"expected 15 trace events from real ltx, got {len(trace_lines)}\n{stdout}",
        )
        self.assertNotIn("FAIL", stdout)

    def test_real_ltx_smoke_O0(self) -> None:
        self._check("-O0")

    def test_real_ltx_smoke_O2(self) -> None:
        self._check("-O2")


class RealLtxCleanTests(unittest.TestCase):
    """Real ltx+ctx ``_scope``/``_clean`` cancellation integration (-O0/-O2).

    Each run executes six phases on the real ltx V4 scheduler with the
    virtual-clock test config:

    0. normal nested scopes + dynamic child (static root): clean order and
       ``ctx_clean_num`` reset on completion;
    1. dynamic parent -> child chain destroyed while suspended in nested
       scopes: leaf->root clean and stale child timer removal;
    2. no-scope task cancelled during ``delay_ticks(50)``: clean prologue skips
       post-await business and the timer is detached;
    3. task suspended in ``wait_topic(timeout=100)`` destroyed, then topic
       published: subscription + timeout alarm removed, no stale wake-up;
    4. READY parent with a completed child destroyed: the production
       ``ctx_coro_destroy`` physically detaches the queued READY topic, cleans
       the completed child without rerunning its clean, frees the chain, and a
       new task reusing the freed pool blocks runs exactly once;
    5. static ``_await_static`` child cancelled through the static handle:
       destroy climbs to the dynamic parent, cleans child then parent, clears
       the static links, keeps the static frame intact, and a repeated destroy
       is a safe no-op.

    The fixture/driver/real ltx.c are compiled with
    ``-std=c99 -Wall -Wextra -Werror -pedantic``; only published ``ctx/ctx.c``
    gets ``-Wno-unused-parameter``.  The driver drains all 20 pool objects and
    20 frames after the last phase, so a leaked dynamic coroutine/frame cannot
    pass silently (it blocks in production ``ctx_mem_run_out`` and the test
    times out with the phase output above it).
    """

    maxDiff = None

    @classmethod
    def setUpClass(cls) -> None:
        if find_c_compiler() is None:
            raise unittest.SkipTest(
                "no C compiler found (set CC or install gcc/clang/cc); "
                "skipping optional real-ltx clean integration test"
            )
        if not TRANSLATOR_PATH.is_file():
            raise unittest.SkipTest(
                f"translator not delivered yet: {TRANSLATOR_PATH}; "
                "skipping optional real-ltx clean integration test"
            )
        missing = [
            str(path)
            for path in (
                CLEAN_FIXTURE,
                CLEAN_DRIVER,
                CONFIG_DIR / "main.h",
                CONFIG_DIR / "ltx_config.h",
                REAL_LTX_SOURCE,
                REAL_CTX_SOURCE,
            )
            if not path.is_file()
        ]
        if missing:
            raise unittest.SkipTest(
                "optional real-ltx clean layer unavailable; missing: " + ", ".join(missing)
            )
        if not (len(CLEAN_EXPECTED_TICKS) == len(CLEAN_EXPECTED_TRACES) == CLEAN_PHASES):
            raise AssertionError("clean expected tick/trace tables are inconsistent")

    def _compile_obj(
        self,
        label: str,
        source: Path,
        output: Path,
        include_dirs: list[Path],
        opt_flag: str,
        *,
        extra_flags: tuple[str, ...] = (),
    ) -> Path:
        try:
            return compile_c(
                sources=[source],
                output=output,
                include_dirs=include_dirs,
                extra_flags=[opt_flag, "-c", *extra_flags],
                cwd=output.parent,
            )
        except CompileError as exc:
            self.fail(f"real-ltx clean: {label} failed to compile ({opt_flag})\n{exc}")

    def _compile_and_run(self, opt_flag: str) -> tuple[int, str, str]:
        with temp_workspace(prefix="co_trans_real_ltx_clean_") as workspace:
            source = workspace / CLEAN_FIXTURE.name
            shutil.copyfile(CLEAN_FIXTURE, source)

            translated = run_cli([str(source)], timeout=120)
            self.assertEqual(
                translated.returncode,
                0,
                msg=(
                    "translator CLI failed for real-ltx clean fixture\n"
                    f"stdout:\n{translated.stdout}\nstderr:\n{translated.stderr}"
                ),
            )
            coro_path, header_path = expected_outputs(source)
            self.assertTrue(coro_path.is_file(), msg=f"missing {coro_path}")
            self.assertTrue(header_path.is_file(), msg=f"missing {header_path}")

            # Search order: test virtual-clock config first, then real ltx/ctx
            # sources, then the workspace's generated files.
            include_dirs = [
                CONFIG_DIR,
                REPO_ROOT / "examples" / "ltx",
                REPO_ROOT / "ctx",
                workspace,
            ]
            # Fixture (with generated clean state machine), driver and real
            # ltx.c are FULLY strict.  Only the published ctx.c carries
            # historical unused-parameter warnings.
            fixture_obj = self._compile_obj(
                "clean_smoke.c (translated fixture)", source,
                workspace / "clean_smoke.o", include_dirs, opt_flag,
            )
            driver_obj = self._compile_obj(
                "real_ltx_clean_main.c", CLEAN_DRIVER,
                workspace / "real_ltx_clean_main.o", include_dirs, opt_flag,
            )
            ltx_obj = self._compile_obj(
                "examples/ltx/ltx.c", REAL_LTX_SOURCE,
                workspace / "ltx.o", include_dirs, opt_flag,
            )
            ctx_obj = self._compile_obj(
                "ctx/ctx.c", REAL_CTX_SOURCE,
                workspace / "ctx.o", include_dirs, opt_flag,
                extra_flags=("-Wno-unused-parameter",),
            )

            exe = workspace / "real_ltx_clean.exe"
            try:
                compile_c(
                    sources=[fixture_obj, driver_obj, ltx_obj, ctx_obj],
                    output=exe,
                    extra_flags=[opt_flag],
                    cwd=workspace,
                )
            except CompileError as exc:
                self.fail(f"real-ltx clean link failed ({opt_flag})\n{exc}")

            result = run_executable(exe, cwd=workspace, timeout=30)
            return result.returncode, result.stdout, result.stderr

    def _check(self, opt_flag: str) -> None:
        rc, stdout, stderr = self._compile_and_run(opt_flag)
        self.assertEqual(
            rc,
            0,
            msg=(
                f"real-ltx clean ({opt_flag}) exited {rc}\n"
                f"stdout:\n{stdout}\nstderr:\n{stderr}"
            ),
        )
        self.assertNotIn(
            "FAIL", stdout, msg=f"clean fixture self-check failed ({opt_flag}):\n{stdout}"
        )
        self.assertNotIn(
            "FAIL", stderr, msg=f"clean fixture wrote FAIL to stderr ({opt_flag}):\n{stderr}"
        )

        for phase, (expected_tick, expected_trace) in enumerate(
            zip(CLEAN_EXPECTED_TICKS, CLEAN_EXPECTED_TRACES)
        ):
            self.assertIn(
                f"real-ltx clean phase {phase} virtual tick: {expected_tick} "
                f"(expected {expected_tick})",
                stdout,
                msg=(
                    f"phase {phase} tick line missing/wrong ({opt_flag}); the scheduler "
                    f"may have woken a stale timer or ended early\n"
                    f"stdout:\n{stdout}\nstderr:\n{stderr}"
                ),
            )
            self.assertIn(
                f"real-ltx clean phase {phase} trace: {expected_trace} "
                f"(expected {expected_trace})",
                stdout,
                msg=(
                    f"phase {phase} trace mismatch ({opt_flag}); expected "
                    f"{expected_trace!r}\nstdout:\n{stdout}\nstderr:\n{stderr}"
                ),
            )

        self.assertIn(
            "real-ltx clean: draining pools (20 objects + 20 frames)", stdout,
            msg=f"pool drain marker missing ({opt_flag}):\n{stdout}",
        )
        self.assertIn(
            "PASS real_ltx_clean (real ltx+ctx, 6 phases, virtual tick=16)", stdout,
            msg=f"missing PASS marker ({opt_flag}):\n{stdout}",
        )

    def test_real_ltx_clean_O0(self) -> None:
        self._check("-O0")

    def test_real_ltx_clean_O2(self) -> None:
        self._check("-O2")


if __name__ == "__main__":
    unittest.main(verbosity=2)
