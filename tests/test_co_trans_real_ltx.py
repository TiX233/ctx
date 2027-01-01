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
  wait_topic/timer detachment, pausing a READY parent with a completed child
  (round-3 contract: ``ctx_coro_pause`` owns all scheduling detach and must be
  called before ``ctx_coro_destroy``), and a static ``_await_static`` child.
  The fixture/driver are compiled with the full strict flag set; only the
  published ``ctx/ctx.c`` is compiled with ``-Wno-unused-parameter`` for its
  historical unused parameters.

The module also carries a single ``CORE_NUM=2`` compile/link regression for the
published multi-core ``ctx/ctx.c``: it uses a portable temporary ``ltx_config.h``
(no-op critical sections and hooks, virtual tick; no Windows headers), asserts
that the experimental ``#warning`` appears in the compiler diagnostics, that
both published sources compile, and that a minimal caller links and runs
``ctx_coro_pause`` + ``ctx_coro_destroy`` safely on a zero-initialized object
(pause first even for this early-return path). The multi-core
``#warning`` is expected, so ``ctx.c`` is intentionally compiled without
``-Werror``; a warning must never be reported as a product failure.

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
    run_command,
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
       ``ctx_clean_num`` reset on completion (callback-end store is now only a
       comment; normal scope exits restore 0);
    1. dynamic parent -> child chain paused then destroyed while suspended in
       nested scopes: pause removes the stale child timer, destroy runs
       leaf->root clean and does no scheduling detach;
    2. no-scope task paused then destroyed during ``delay_ticks(50)``: pause
       removes the timer, the low clean bits are 0 so destroy skips the cleanup
       callback entirely, and post-await business never runs;
    3. task suspended in ``wait_topic(timeout=100)`` paused then destroyed, then
       topic published: pause removes the subscription + timeout alarm, no
       stale wake-up, destroy runs clean once;
    4. READY parent with a completed child: pause removes the queued READY
       parent topic and pauses the completed child; destroy then cleans the
       still-active parent scope, skips the completed child's callback (low
       clean bits 0), frees the chain, and a new task reusing the freed pool
       blocks runs exactly once;
    5. static ``_await_static`` child paused/destroyed through the static
       handle: pause and destroy both climb to the dynamic parent, destroy
       cleans child then parent, clears the static links, keeps the static frame
       intact, and a repeated pause/destroy skips the callback (low bits 0) and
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


MULTICORE_LTX_CONFIG = """\
/* Portable test-only ltx_config.h for the CORE_NUM=2 compile/link regression.
 * It is NOT a real multi-core platform layer: critical sections are no-ops and
 * the scheduler is never started. The test only compiles published ctx.c/ltx.c,
 * checks the experimental #warning and links a minimal ctx_coro_destroy call.
 */
#ifndef __LTX_CONFIG_H__
#define __LTX_CONFIG_H__

#include <stdint.h>

typedef uint32_t TickType_t;
#define LTX_MAX_TICK                    ((TickType_t)-2)
#define LTX_INFINITE_TICK               ((TickType_t)-1)

#define ltx_cfg_CORE_NUM                2
#define ltx_cfg_USE_CTX

typedef int spin_type_t;
#define _LTX_CRITICAL_INTO()            do { } while (0)
#define _LTX_CRITICAL_OUTO()            do { } while (0)

/* ltx.c's multi-core dispatcher calls these hooks around subscriber callbacks.
 * A real port would enter callbacks inside a critical section / set flags. */
#define ltx_hook_before_user_call_back() do { } while (0)
#define ltx_hook_after_user_call_back()  do { } while (0)

#define ltx_cfg_USE_IDLE_SLEEP
void ltx_link_probe_idle_in(uint8_t core_id, TickType_t sleep_ticks);
#define ltx_hook_idle_in(core_id, sleep_ticks) \\
    ltx_link_probe_idle_in((core_id), (sleep_ticks))
#define _LTX_SET_SCHEDULE_FLAG()        do { } while (0)

TickType_t ltx_link_probe_get_tick(void);
#define ltx_Sys_get_tick()              ltx_link_probe_get_tick()

#define ltx_section(x)                  __attribute__((section(x)))
#define ltx_used                        __attribute__((used))
#define ltx_align(n)                    __attribute__((aligned(n)))
#define ltx_weak
#define ltx_inline                      static __inline
#define LTX_API

#endif /* __LTX_CONFIG_H__ */
"""

MULTICORE_MAIN_H = """\
#ifndef __MAIN_H__
#define __MAIN_H__

#include <stdint.h>
#include <stddef.h>
#include <stdio.h>

#endif /* __MAIN_H__ */
"""

MULTICORE_LINK_MAIN = """\
/* Minimal CORE_NUM=2 caller: pause before destroy, as the contract requires for
 * every destroy call site. Production ctx_coro_pause() must be safe for NULL and
 * for a zero-initialized object (callback == NULL, no links/no alarm); after
 * that pause, ctx_coro_destroy() must be a safe no-op. Linking this against the
 * multi-core ctx.o/ltx.o proves the published definitions exist and that the
 * early-return paths run safely without a scheduler.
 */
#include "ltx.h"
#include "ctx.h"

#include <stdio.h>
#include <string.h>

TickType_t ltx_link_probe_get_tick(void)
{
    return 0;
}

void ltx_link_probe_idle_in(uint8_t core_id, TickType_t sleep_ticks)
{
    (void)core_id;
    (void)sleep_ticks;
}

int main(void)
{
    struct coro_stu never_started;

    memset(&never_started, 0, sizeof(never_started));

    ctx_coro_pause(&never_started);
    ctx_coro_pause(NULL);
    ctx_coro_destroy(&never_started);
    ctx_coro_destroy(NULL);

    if (never_started.callback != NULL || never_started.father != NULL ||
        never_started.son != NULL || never_started.ctx_clean_num != 0) {
        printf("FAIL multicore link probe: destroy mutated an unstarted object\\n");
        return 1;
    }

    printf("PASS multicore ctx_coro_destroy link probe (CORE_NUM=%d)\\n",
           (int)ltx_cfg_CORE_NUM);
    return 0;
}
"""


class RealLtxMulticoreDestroyLinkTests(unittest.TestCase):
    """CORE_NUM=2 compile + link regression for the published ctx_coro_destroy.

    The round-3 contract requires the multi-core branch to compile and link and
    to emit an experimental ``#warning`` telling callers to pause first and
    drain callbacks. The test compiles ``ctx/ctx.c`` and ``examples/ltx/ltx.c``
    with a portable temporary configuration (``CORE_NUM=2``, no-op critical
    sections/hooks, virtual tick; no Windows headers), asserts the warning text
    is present in the compiler output, links a minimal caller against the real
    objects and runs it. The caller obeys the contract for every destroy call
    site: ``ctx_coro_pause(&never_started); ctx_coro_pause(NULL);`` before
    ``ctx_coro_destroy(...)``; production pause must be safe for NULL and a
    zero-initialized object, and destroy must then be a safe no-op.

    ``ctx.c`` is deliberately compiled WITHOUT ``-Werror`` here: the expected
    multi-core ``#warning`` must not be treated as a product failure. A failed
    compile for any other reason, a missing warning, or a link failure is still
    reported as a test failure.
    """

    maxDiff = None

    @classmethod
    def setUpClass(cls) -> None:
        if find_c_compiler() is None:
            raise unittest.SkipTest(
                "no C compiler found (set CC or install gcc/clang/cc); "
                "skipping optional multi-core link regression"
            )
        missing = [
            str(path)
            for path in (
                REAL_CTX_SOURCE,
                REAL_LTX_SOURCE,
                REPO_ROOT / "examples" / "ltx" / "ltx.h",
                REPO_ROOT / "ctx" / "ctx.h",
            )
            if not path.is_file()
        ]
        if missing:
            raise unittest.SkipTest(
                "optional multi-core layer unavailable; missing: " + ", ".join(missing)
            )

    def _compile_strict_obj(
        self, label: str, source: Path, output: Path, include_dirs: list[Path], workspace: Path
    ) -> Path:
        try:
            return compile_c(
                sources=[source],
                output=output,
                include_dirs=include_dirs,
                extra_flags=["-O2", "-c"],
                cwd=workspace,
            )
        except CompileError as exc:
            self.fail(f"multi-core link regression: {label} failed strict compile\n{exc}")

    def test_multicore_ctx_destroy_compiles_links_and_warns(self) -> None:
        compiler = find_c_compiler()
        self.assertIsNotNone(compiler)
        with temp_workspace(prefix="co_trans_real_ltx_mc_") as workspace:
            config_dir = workspace / "mc_config"
            config_dir.mkdir()
            (config_dir / "ltx_config.h").write_text(
                MULTICORE_LTX_CONFIG, encoding="utf-8"
            )
            (config_dir / "main.h").write_text(MULTICORE_MAIN_H, encoding="utf-8")
            main_source = workspace / "multicore_link_main.c"
            main_source.write_text(MULTICORE_LINK_MAIN, encoding="utf-8")

            include_dirs = [
                config_dir,
                REPO_ROOT / "ctx",
                REPO_ROOT / "examples" / "ltx",
            ]
            ctx_obj = workspace / "ctx_mc.o"

            # Deliberately no -Werror: the multi-core #warning (and pedantic's
            # "#warning is a GCC extension") is the expected behaviour under
            # test. Unused parameters in published ctx.c are historical; the
            # warning text we assert on is unaffected by silencing them.
            command = [
                compiler,
                "-std=c99",
                "-Wall",
                "-Wextra",
                "-pedantic",
                "-Wno-unused-parameter",
                "-O2",
                "-c",
                str(REAL_CTX_SOURCE),
                "-o",
                str(ctx_obj),
                *(f"-I{path}" for path in include_dirs),
            ]
            ctx_result = run_command(
                command, cwd=workspace, timeout=120, errors="replace"
            )
            diagnostics = (ctx_result.stdout or "") + "\n" + (ctx_result.stderr or "")
            self.assertEqual(
                ctx_result.returncode,
                0,
                msg=(
                    "CORE_NUM=2 ctx/ctx.c failed to compile\n"
                    f"command: {' '.join(command)}\n"
                    f"stdout:\n{ctx_result.stdout}\nstderr:\n{ctx_result.stderr}"
                ),
            )
            for token in ("#warning", "ctx_coro_destroy", "multi-core", "experimental"):
                self.assertIn(
                    token,
                    diagnostics,
                    msg=(
                        f"expected multi-core #warning token {token!r} missing from "
                        f"ctx.c compiler diagnostics\nstdout:\n{ctx_result.stdout}\n"
                        f"stderr:\n{ctx_result.stderr}"
                    ),
                )

            ltx_obj = self._compile_strict_obj(
                "examples/ltx/ltx.c", REAL_LTX_SOURCE, workspace / "ltx_mc.o",
                include_dirs, workspace,
            )
            main_obj = self._compile_strict_obj(
                "multicore_link_main.c", main_source, workspace / "multicore_link_main.o",
                include_dirs, workspace,
            )

            exe = workspace / "multicore_link.exe"
            try:
                compile_c(
                    sources=[ctx_obj, ltx_obj, main_obj],
                    output=exe,
                    extra_flags=["-O2"],
                    cwd=workspace,
                )
            except CompileError as exc:
                self.fail(
                    "CORE_NUM=2 ctx/ctx.c + examples/ltx/ltx.c + minimal caller "
                    f"failed to link\n{exc}"
                )

            result = run_executable(exe, cwd=workspace, timeout=15)
            self.assertEqual(
                result.returncode,
                0,
                msg=(
                    f"multi-core link probe exited {result.returncode}\n"
                    f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
                ),
            )
            self.assertIn(
                "PASS multicore ctx_coro_destroy link probe (CORE_NUM=2)",
                result.stdout,
                msg=f"multi-core link probe PASS marker missing:\n{result.stdout}",
            )
            self.assertNotIn("FAIL", result.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
