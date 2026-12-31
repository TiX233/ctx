#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Optional real-ltx integration test for ``ctx/co_trans.py`` output.

This layer compiles ONE fixture (``tests/fixtures/real_ltx/smoke.c``) against the
real ``examples/ltx/ltx.c`` + ``ctx/ctx.c`` implementation using the test-only
virtual-clock platform layer in ``tests/support/ltx_test_config``.  It checks
that generated code is not only compatible with the minimal test runtime, but
also runs on the real ltx V4 scheduler, alarms, topics, ctx state machine and
pool implementation, deterministically and without Windows-specific code.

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
CONFIG_DIR = SUPPORT_DIR / "ltx_test_config"
REAL_LTX_SOURCE = REPO_ROOT / "examples" / "ltx" / "ltx.c"
REAL_CTX_SOURCE = REPO_ROOT / "ctx" / "ctx.c"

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


if __name__ == "__main__":
    unittest.main(verbosity=2)
