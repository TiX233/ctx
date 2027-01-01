#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Real C compile/run tests for ``ctx/co_trans.py`` output.

Each fixture in ``tests/fixtures/*.c`` is a small, self-checking coroutine
program.  For every fixture and optimization level (-O0, -O2) this module:

  1. copies the fixture into a throw-away workspace (never writes in tests/);
  2. runs the new translator CLI to produce <fixture>.c.coro(.h);
  3. compiles the fixture + ``tests/support/ctx_test_runtime.c`` with
     ``-std=c99 -Wall -Wextra -Werror -pedantic``;
  4. runs the executable and requires exit code 0, its "PASS <fixture>" marker,
     and clean runtime pool/scheduler accounting (asserted inside the fixture).

Fixtures exercise the runtime's per-dispatch and per-cleanup stack clobber, so
an automatic variable that the translator failed to promote reads poisoned stack
bytes after resume / during cancellation instead of silently working by accident.

Fixture matrix (``tests/fixtures/``):

* ``01_args_returns`` - int/pointer/struct parameters and returns, await
  declaration/assignment receivers, ignored return, pointer address escape;
* ``02_loops_yield`` - external and for-init loop counters, yield/await loops,
  suspend at the end of a loop body;
* ``03_switch_fallthrough`` - switch/case/default, fallthrough, break, await
  ending a case immediately before the next case label;
* ``04_goto_labels`` - backward/forward goto with awaits;
* ``05_control_flow`` - nested if, do-while, continue, break, and returns at
  several nesting levels;
* ``06_await_static_reuse`` - reuse of one static coroutine object/frame;
* ``07_multi_root`` - several root tasks with interleaved delay/yield;
* ``08_custom_retval_no_free`` - custom retval/no-free macros, including macro
  consumption when an await's return value is ignored;
* ``09_identifier_protection`` - members/tags/strings/char/label vs local name
  collisions;
* ``10_array_address_escape`` - local array and scalar address escape across
  awaits;
* ``11_var_local_safe`` - supported _var_local loop and declaration patterns;
* ``12_line_mapping`` - --line build and behavior equivalence;
* ``13_wait_topic`` - built-in wait_topic success and timeout.
* ``14_static_async`` - _async static linkage propagation to generated
  prototypes/definitions.
* ``15_clean_normal_nested`` - normal nested/sequential _scope/_clean blocks,
  child-coroutine clean, and ctx_clean_num reset to 0 on a static root.
* ``16_clean_cancel_nested`` - ctx_coro_destroy() from another running task
  while parent/child scopes are suspended; leaf-to-root clean order, no
  post-clean business code, resource release, timer detached, pool accounting.
* ``17_clean_early_exit`` - return (void/non-void), break/continue across two
  scopes, and goto leaving scopes; inline clean order and post-clean transfers.
* ``18_clean_use_promotion`` - clean reads reassigned scalar, local array,
  struct and pointer locals outside the scope; cancellation relies on forced
  promotion and the pre-cleanup stack poison; task without a scope also cancels
  without running post-await code.
* ``19_clean_static_child`` - destroy a static _await_static child handle while
  its scope is active: climbs to the dynamic root, runs child then parent clean,
  leaves the static object/frame intact but removes its task-table record.
* ``20_clean_ready_completed`` - destroy a READY root whose child has already
  completed; completed child and root are both detached/cleaned, the physical
  READY-queue entry is removed, and a subsequent task can reuse the freed pool
  block safely.
* ``21_clean_topic_detach`` - destroy a task suspended on wait_topic with a long
  timeout inside a scope; topic waiter and timer are detached, later publish
  wakes nothing, and the scheduler ends at the driver's tick rather than the
  cancelled timeout.
* ``22_clean_static_lifecycle`` - never-started static object destroy is a safe
  no-op; a normally completed static root can be destroyed without rerunning its
  clean, its frame stays intact, its task-table record is removed, and a second
  destroy of the forgotten static root is safe.
* ``23_clean_static_child_completed`` - a completed static child still has a
  father pointer to its live parent while parent->son is already NULL; destroy
  of the child uses valid-link checks, treats it as the effective root, does not
  destroy the parent, does not rerun child clean, and clears child links.
* ``24_clean_topic_peer_destroy`` - two waiters on one topic are woken by a
  publish; waiter A destroys waiter B while B is READY with an active scope, so
  B's ready entry is removed and B's clean runs without its post-wait code.

Clean/destroy runtime scope and limitations:

* ``ctx_coro_destroy`` handles the whole effective root-to-leaf chain, detaches
  every node from ready/timer/topic waiting, runs clean callbacks leaf-to-root
  after stack poisoning, frees dynamic frames/objects, and clears father/son
  links. It follows only reciprocal tracked links; stale father/son pointers
  make the current node the effective root/leaf instead of being followed.
* Destroying a chain from another task's callback is supported (including a
  topic-woken task destroying a peer waiter). Destroying the caller's own chain
  is intentionally unsupported and is counted in ``errors``.
* The test runtime's ``ltx_Topic_publish`` enqueues waiters rather than invoking
  ltx subscriber callbacks, so the production "destroy another subscriber
  during the same subscriber callback" dispatch cannot be reproduced here;
  fixture 24 models the nearest equivalent after publish. This is documented in
  ``tests/support/ctx_test_runtime.h`` and ``works/dev-runtime/``.
* Static/off-pool objects are never physically freed by the test runtime; their
  task-table records are removed (``rt_forget``). ``ctx_coro_destroy`` on an
  unstarted static object (``callback == NULL``) is a safe no-op. A completed
  static root may be destroyed (its clean must not rerun) and repeated destroy
  is safe.

Missing translator or C compiler produces a clear skip, never a false pass.
No third-party dependencies; run with::

    python -m unittest discover -s tests -p "test_co_trans_compile.py" -v
    python tests/test_co_trans_compile.py -v
"""

from __future__ import annotations

import re
import shutil
import sys
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
SUPPORT_DIR = TESTS_DIR / "support"
FIXTURES_DIR = TESTS_DIR / "fixtures"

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

RUNTIME_SOURCE = SUPPORT_DIR / "ctx_test_runtime.c"
# Optimization level is appended by compile_c; all other flags come from
# co_testlib.DEFAULT_CFLAGS: -std=c99 -Wall -Wextra -Werror -pedantic.
OPT_LEVELS = ("-O0", "-O2")
LINE_FIXTURE = FIXTURES_DIR / "12_line_mapping.c"


def _fixtures() -> tuple[Path, ...]:
    """Every top-level *.c fixture, in a stable order.

    A subdirectory can hold fixtures for optional layers (for example a real
    ltx smoke test) without being picked up by this independent-runtime test
    class.
    """
    return tuple(sorted(FIXTURES_DIR.glob("*.c")))


class CompileAndRunFixtureTests(unittest.TestCase):
    """Translate, compile and run every fixture at -O0 and -O2."""

    maxDiff = None

    @classmethod
    def setUpClass(cls) -> None:
        if find_c_compiler() is None:
            raise unittest.SkipTest(
                "no C compiler found (set CC or install gcc/clang/cc); "
                "skipping real C compile/run fixtures"
            )
        if not TRANSLATOR_PATH.is_file():
            raise unittest.SkipTest(
                f"translator not delivered yet: {TRANSLATOR_PATH}; "
                "skipping real C compile/run fixtures"
            )
        fixtures = _fixtures()
        if not fixtures:
            raise RuntimeError(f"no fixture *.c files found in {FIXTURES_DIR}")

    def _translate(self, source: Path, *extra_args: str) -> tuple[Path, Path]:
        result = run_cli([str(source), *extra_args], timeout=120)
        self.assertEqual(
            result.returncode,
            0,
            msg=(
                f"translator CLI failed for {source.name}\n"
                f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
            ),
        )
        coro_path, header_path = expected_outputs(source)
        self.assertTrue(
            coro_path.is_file(), msg=f"missing generated file: {coro_path}"
        )
        self.assertTrue(
            header_path.is_file(), msg=f"missing generated file: {header_path}"
        )
        self.assertTrue(
            source.read_text(encoding="utf-8").strip(),
            msg=f"fixture source unexpectedly empty: {source}",
        )
        return coro_path, header_path

    def _build_and_run(
        self,
        fixture: Path,
        opt_flag: str,
        *,
        line: bool = False,
        require_line_directives: bool = False,
    ) -> tuple[int, str, str, Path]:
        """Return (returncode, stdout, stderr, generated_coro_path)."""
        with temp_workspace(prefix="co_trans_compile_") as workspace:
            source = workspace / fixture.name
            shutil.copyfile(fixture, source)

            args = ["--line"] if line else []
            coro_path, _ = self._translate(source, *args)

            if require_line_directives:
                generated = coro_path.read_text(encoding="utf-8")
                directives = re.findall(
                    r'^\s*#line\s+\d+\s+"([^"]+)"', generated, re.MULTILINE
                )
                self.assertTrue(
                    directives,
                    msg=(
                        f"--line produced no #line directives in {coro_path.name}\n"
                        f"----- generated head -----\n{generated[:1200]}"
                    ),
                )
                self.assertIn(
                    fixture.name,
                    directives,
                    msg=(
                        f"--line directives should name the source basename "
                        f"{fixture.name!r}; got {directives!r}"
                    ),
                )

            exe = workspace / "fixture.exe"
            try:
                compile_c(
                    sources=[source, RUNTIME_SOURCE],
                    output=exe,
                    include_dirs=[workspace, SUPPORT_DIR],
                    extra_flags=[opt_flag],
                    cwd=workspace,
                )
            except CompileError as exc:
                self.fail(
                    f"compile failed for {fixture.name} ({opt_flag}, line={line})\n"
                    f"{exc}"
                )

            result = run_executable(exe, cwd=workspace, timeout=30)
            return result.returncode, result.stdout, result.stderr, coro_path

    def _check_fixture(self, fixture: Path, opt_flag: str) -> None:
        self.assertTrue(fixture.is_file(), msg=f"missing fixture: {fixture}")
        rc, stdout, stderr, _ = self._build_and_run(fixture, opt_flag)
        marker = f"PASS {fixture.stem}"
        self.assertEqual(
            rc,
            0,
            msg=(
                f"{fixture.name} ({opt_flag}) exited {rc}\n"
                f"stdout:\n{stdout}\nstderr:\n{stderr}"
            ),
        )
        self.assertIn(
            marker,
            stdout,
            msg=(
                f"{fixture.name} ({opt_flag}) did not print {marker!r}\n"
                f"stdout:\n{stdout}\nstderr:\n{stderr}"
            ),
        )
        self.assertNotIn("FAIL ", stdout, msg=f"fixture self-check failed:\n{stdout}")

    def _check_line_mapping(self, opt_flag: str) -> None:
        """--line build must compile, run and produce the same stdout as no-line."""
        self.assertTrue(LINE_FIXTURE.is_file(), msg=f"missing fixture: {LINE_FIXTURE}")

        plain_rc, plain_out, plain_err, _ = self._build_and_run(LINE_FIXTURE, opt_flag)
        self.assertEqual(
            plain_rc,
            0,
            msg=(
                f"12_line_mapping.c ({opt_flag}, no --line) exited {plain_rc}\n"
                f"stdout:\n{plain_out}\nstderr:\n{plain_err}"
            ),
        )

        line_rc, line_out, line_err, _ = self._build_and_run(
            LINE_FIXTURE,
            opt_flag,
            line=True,
            require_line_directives=True,
        )
        self.assertEqual(
            line_rc,
            0,
            msg=(
                f"12_line_mapping.c ({opt_flag}, --line) exited {line_rc}\n"
                f"stdout:\n{line_out}\nstderr:\n{line_err}"
            ),
        )
        self.assertIn("PASS 12_line_mapping", line_out)
        self.assertEqual(
            plain_out,
            line_out,
            msg="--line build output differs from the non-line build",
        )


def _install_fixture_tests() -> None:
    """Generate one test method per fixture × optimization level."""
    for fixture in _fixtures():
        for opt_flag in OPT_LEVELS:
            suffix = opt_flag.lstrip("-")  # O0 / O2
            method_name = f"test_{fixture.stem}_{suffix}"

            def test(self: CompileAndRunFixtureTests, _fixture=fixture, _opt=opt_flag) -> None:
                self._check_fixture(_fixture, _opt)

            test.__name__ = method_name
            test.__doc__ = f"Translate, compile and run {fixture.name} at {opt_flag}."
            setattr(CompileAndRunFixtureTests, method_name, test)


# Explicit test methods for --line (generated dynamically like the fixtures).
for _opt in OPT_LEVELS:
    _suffix = _opt.lstrip("-")

    def _line_test(self: CompileAndRunFixtureTests, _opt_flag=_opt) -> None:
        self._check_line_mapping(_opt_flag)

    _line_test.__name__ = f"test_line_mapping_{_suffix}"
    _line_test.__doc__ = (
        f"12_line_mapping.c with/without --line at {_opt} produces identical output."
    )
    setattr(CompileAndRunFixtureTests, f"test_line_mapping_{_suffix}", _line_test)

_install_fixture_tests()


if __name__ == "__main__":
    unittest.main(verbosity=2)
