#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Randomised differential tests for ``ctx/co_trans.py``.

For every seed in a fixed, reproducible set this module:

  1. generates a self-contained dual-mode C program with
     ``tests/support/program_gen.py`` (one ``_async void root(void)`` root plus
     ``_async int helper0/1/2(...)`` helpers; no external dependencies);
  2. writes it to a throw-away workspace and runs the new translator CLI;
  3. checks the generated files structurally (header guard, frame structs,
     prototypes, ``#include`` self-consistency) and that no active
     ``_async/_await/_await_static/_yield/_var_local/_var_frame`` token remains
     outside comments, strings and preprocessor lines;
  4. compiles the *same source bytes* twice with GCC using
     ``-std=c99 -Wall -Wextra -Werror -pedantic -O0``:
       * synchronous reference: ``-DCTX_TEST_SYNC``; ``_await`` & co. are empty
         macros and ``main`` calls ``root()`` directly (no generated files);
       * coroutine build: includes the generated ``.coro.h``/``.coro`` and runs
         ``root`` on the deterministic ``tests/support/ctx_test_runtime``
         scheduler (the program itself asserts clean pool/scheduler stats);
  5. runs both binaries and requires byte-identical stdout and identical exit
     code 0.

The generated programs cover (see ``program_gen.CORE_FEATURES`` for the exact
tags, verified by ``GeneratorTests``): locals live across await, for/while/do
loops with loop-carried variables, if/else, switch/case/default with guaranteed
fallthrough, break/continue, await in declaration initialiser / simple
assignment / discard form (local, member, pointer-member, global member and
global subscript lvalues), ``_yield`` (including at the end of an if block),
nested awaits through the helper chain, early returns, strings/member access,
locals that share a spelling with struct members, designated initialisers,
strings/comments that merely spell async keywords, and -- on a deterministic
subset of seeds -- const await receivers, ``_await_static`` reuse, address
escape, builtin ``delay_ticks`` and early root return.

Configuration (environment variables):

  CO_TRANS_FUZZ_CASES   number of cases; default 50.  Any integer >= 1 is
                        accepted so a single seed can be reproduced quickly;
                        values above 50 expand the fixed seed set.
  CO_TRANS_FUZZ_SEED    base seed; default 0.  Cases use base, base+1, ...
  CO_TRANS_FUZZ_KEEP    when set to ``1``, successful workspaces are kept too
                        (failed workspaces are always kept for debugging).

Missing GCC or a missing new translator produces a clear skip, never a false
pass.  A failing case reports the seed, the kept workspace, the source digest
and an excerpt, compiler output / stdout diff, and a one-case reproduction
command.

Run with::

    python -m unittest discover -s tests -p "test_co_trans_property.py" -v
    python tests/test_co_trans_property.py -v
    CO_TRANS_FUZZ_SEED=7 CO_TRANS_FUZZ_CASES=1 python tests/test_co_trans_property.py -v
"""

from __future__ import annotations

import difflib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
SUPPORT_DIR = TESTS_DIR / "support"

if str(SUPPORT_DIR) not in sys.path:
    sys.path.insert(0, str(SUPPORT_DIR))

import program_gen  # noqa: E402
from co_testlib import (  # noqa: E402
    CompileError,
    DEFAULT_CFLAGS,
    TRANSLATOR_PATH,
    compile_c,
    expected_outputs,
    find_c_compiler,
    read_text,
    run_cli,
    run_command,
    run_executable,
)

RUNTIME_SOURCE = SUPPORT_DIR / "ctx_test_runtime.c"
_ACTIVE_RE = re.compile(
    r"\b(_async|_await_static|_await|_yield|_var_local|_var_frame)\b"
)
MIN_STDOUT_LINES = 20  # both binaries print far more; guards against hollow passes


# ---------------------------------------------------------------------------
# Configuration helpers
# ---------------------------------------------------------------------------

def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw.strip(), 0)
    except ValueError:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from None


def _env_positive_int(name: str, default: int) -> int:
    value = _env_int(name, default)
    if value < 1:
        raise ValueError(f"{name} must be >= 1, got {value}")
    return value


def configured_case_count() -> int:
    """Number of cases for this process (env override or the default 50)."""
    return _env_positive_int("CO_TRANS_FUZZ_CASES", program_gen.DEFAULT_CASE_COUNT)


def configured_base_seed() -> int:
    """Base seed for this process (env override or the default 0)."""
    return _env_int("CO_TRANS_FUZZ_SEED", program_gen.DEFAULT_BASE_SEED)


def configured_seeds() -> list[int]:
    return program_gen.default_seeds(configured_case_count(), configured_base_seed())


# ---------------------------------------------------------------------------
# Generated-code inspection
# ---------------------------------------------------------------------------

def _strip_c_non_code(text: str) -> str:
    """Return *text* with comments, string/char literals and pp-lines removed.

    This is deliberately conservative: the generated C is plain, so a small
    state machine is enough to make the "no active async keywords" check
    meaningful without depending on the translator's own lexer.
    """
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
                if text[i] == "\n":  # unterminated literal; stop at end of line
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
    """Sorted active (non-comment/non-string) async keyword spellings in *text*."""
    return sorted(set(_ACTIVE_RE.findall(_strip_c_non_code(text))))


def _check_generated_structure(
    test: unittest.TestCase,
    header_text: str,
    coro_text: str,
    functions: tuple[str, ...],
    header_name: str,
) -> None:
    """Assert the template-V2.2 / design-contract structure of generated files."""
    active = sorted(
        set(active_async_keywords(header_text)) | set(active_async_keywords(coro_text))
    )
    test.assertEqual(
        active,
        [],
        msg=(
            f"generated files still contain active async keywords {active}\n"
            f"----- {header_name} -----\n{header_text[:2000]}\n"
            f"----- coro head -----\n{coro_text[:2000]}"
        ),
    )

    guard = re.search(r"^\s*#\s*ifndef\s+([A-Za-z_]\w*)", header_text, re.MULTILINE)
    test.assertIsNotNone(
        guard, msg=f"generated header has no #ifndef guard:\n{header_text[:2000]}"
    )
    assert guard is not None  # for type checkers; assertIsNotNone already failed above
    test.assertTrue(
        guard.group(1).startswith("CTX_CO_"),
        msg=f"header guard {guard.group(1)!r} must start with CTX_CO_ (design section 7)",
    )

    includes = re.findall(r'^\s*#\s*include\s+"([^"]+)"', coro_text, re.MULTILINE)
    test.assertTrue(includes, msg=f"generated .coro has no #include:\n{coro_text[:1000]}")
    test.assertEqual(
        Path(includes[0]).name,
        Path(header_name).name,
        msg=(
            f"first #include in generated .coro must be the generated header "
            f"{Path(header_name).name!r}, got {includes[0]!r}"
        ),
    )

    for func in functions:
        test.assertIn(
            f"struct _coval_{func}",
            header_text,
            msg=f"generated header lacks frame struct _coval_{func}:\n{header_text[:4000]}",
        )
        test.assertRegex(
            header_text,
            rf"\b_co_{re.escape(func)}\s*\(",
            msg=f"generated header lacks _co_{func} prototype:\n{header_text[:4000]}",
        )
        test.assertRegex(
            coro_text,
            rf"\b_cocb_{re.escape(func)}\s*\(",
            msg=f"generated .coro lacks _cocb_{func} callback",
        )
        test.assertRegex(
            coro_text,
            rf"\b_co_{re.escape(func)}\s*\(",
            msg=f"generated .coro lacks _co_{func} wrapper",
        )


# ---------------------------------------------------------------------------
# Generator-only tests (no compiler / translator required)
# ---------------------------------------------------------------------------

_ASYNC_HEAD_RE = re.compile(
    r"^_async\s+(?:void|int)\s+([A-Za-z_]\w*)\s*\(([^)]*)\)\s*\{", re.MULTILINE
)
_DECL_RE = re.compile(
    r"\b(?:const\s+)?(?:int|struct\s+rec)\s+\*?\s*([A-Za-z_]\w*)\s*(?==|;|,)"
)


def _async_function_parts(source: str) -> dict[str, tuple[list[str], str]]:
    """Return ``{name: (parameter_names, body_text)}`` for every async function."""
    functions: dict[str, tuple[list[str], str]] = {}
    for match in _ASYNC_HEAD_RE.finditer(source):
        name = match.group(1)
        params = [
            re.search(r"([A-Za-z_]\w*)\s*$", part.strip()).group(1)
            for part in match.group(2).split(",")
            if part.strip() and part.strip() != "void"
        ]
        start = source.index("{", match.start())
        depth = 0
        end = -1
        for index in range(start, len(source)):
            if source[index] == "{":
                depth += 1
            elif source[index] == "}":
                depth -= 1
                if depth == 0:
                    end = index
                    break
        if end < 0:
            raise AssertionError(f"unbalanced braces in generated function {name}")
        functions[name] = (params, source[start + 1 : end])
    return functions


def _local_declarations(body: str) -> list[str]:
    # Strip comments/strings first: the generated bodies contain inert keyword
    # text in comments that must not be mistaken for real declarations.
    return _DECL_RE.findall(_strip_c_non_code(body))


class GeneratorTests(unittest.TestCase):
    """The generator itself: determinism, coverage and C-subset invariants."""

    maxDiff = None

    def test_default_case_count_is_at_least_50(self) -> None:
        self.assertGreaterEqual(program_gen.DEFAULT_CASE_COUNT, 50)
        seeds = program_gen.default_seeds()
        self.assertEqual(len(seeds), program_gen.DEFAULT_CASE_COUNT)
        self.assertEqual(seeds[0], program_gen.DEFAULT_BASE_SEED)
        self.assertEqual(seeds, list(range(program_gen.DEFAULT_BASE_SEED,
                                           program_gen.DEFAULT_BASE_SEED + len(seeds))))

    def test_generate_case_is_deterministic(self) -> None:
        for seed in (0, 1, 7, 49):
            with self.subTest(seed=seed):
                first = program_gen.generate_case(seed, source_name=f"case_{seed}.c")
                second = program_gen.generate_case(seed, source_name=f"case_{seed}.c")
                self.assertEqual(first.source, second.source)
                self.assertEqual(first.source_sha256, second.source_sha256)
                self.assertEqual(first.async_functions, program_gen.ASYNC_FUNCTIONS)
                self.assertTrue(first.source.isascii())
                self.assertTrue(first.source.endswith("\n"))
        self.assertNotEqual(
            program_gen.generate_case(0).source, program_gen.generate_case(1).source
        )

    def test_source_name_controls_generated_includes(self) -> None:
        spec = program_gen.generate_case(5, source_name="case_5.c")
        self.assertEqual(spec.source_name, "case_5.c")
        self.assertEqual(spec.coro_name, "case_5.c.coro")
        self.assertEqual(spec.header_name, "case_5.c.coro.h")
        self.assertIn('#include "case_5.c.coro.h"', spec.source)
        self.assertIn('#include "case_5.c.coro"', spec.source)
        self.assertEqual(spec.source.count('#include "case_5.c.coro.h"'), 1)
        self.assertEqual(spec.source.count('#include "case_5.c.coro"'), 1)
        # The source must never depend on the source file's own basename.
        self.assertNotIn("prog.c", spec.source)

        default = program_gen.generate_case(5)
        self.assertIn('#include "prog.c.coro.h"', default.source)
        self.assertIn('#include "prog.c.coro"', default.source)

        with self.assertRaises(ValueError):
            program_gen.generate_case(1, source_name="../evil.c")
        with self.assertRaises(ValueError):
            program_gen.generate_case(1, source_name="no_extension")

    def test_dual_mode_preprocessor_contract(self) -> None:
        spec = program_gen.generate_case(3, source_name="case_3.c")
        source = spec.source
        stripped = _strip_c_non_code(source)

        # Sync reference: direct root() call, no generated include, no _co_root.
        self.assertIn("#ifdef CTX_TEST_SYNC", source)
        self.assertIn("    root();", source)
        self.assertIn("_co_root(NULL, NULL);", source)
        self.assertIn('#ifndef CTX_TEST_SYNC\n#include "case_3.c.coro.h"', source)
        self.assertIn('#ifndef CTX_TEST_SYNC\n#include "case_3.c.coro"', source)
        # Generated sources are only included inside #ifndef CTX_TEST_SYNC blocks,
        # and root() is only called in the #ifdef CTX_TEST_SYNC main branch.
        self.assertLess(source.index("#ifdef CTX_TEST_SYNC"), source.index("    root();"))
        self.assertLess(source.index("    root();"), source.index("_co_root(NULL, NULL);"))
        self.assertLess(
            source.index('#include "case_3.c.coro.h"'),
            source.index("_async int helper0"),
        )
        self.assertLess(source.index("int main(void)"), source.index('#include "case_3.c.coro"'))
        # _start_async with a zero-argument root is not pedantic-clean; the
        # generator uses the equivalent direct wrapper call instead.
        self.assertNotIn("_start_async", stripped)
        # The runtime header's macros are active in the synchronous-reference
        # source.  _await_static only appears on seeds that exercise it.
        self.assertRegex(stripped, r"\b_await\b")
        self.assertRegex(stripped, r"\b_yield\b")
        self.assertEqual(
            "_await_static" in stripped,
            "await_static_reuse" in spec.features,
            msg=f"seed 3: _await_static usage does not match features {spec.features}",
        )
        # Only _async function definitions are active.
        self.assertEqual(stripped.count("_async"), len(program_gen.ASYNC_FUNCTIONS))

    def test_required_features_are_covered(self) -> None:
        specs = list(
            program_gen.generate_cases(
                program_gen.default_seeds(), source_name="case_{seed}.c"
            )
        )
        self.assertEqual(len(specs), program_gen.DEFAULT_CASE_COUNT)
        coverage = program_gen.coverage_of(specs)

        missing_core = sorted(program_gen.CORE_FEATURES - set(coverage))
        missing_optional = sorted(program_gen.OPTIONAL_FEATURES - set(coverage))
        self.assertEqual(missing_core, [], msg=f"uncovered core features: {missing_core}")
        self.assertEqual(
            missing_optional, [], msg=f"uncovered optional features: {missing_optional}"
        )
        for spec in specs:
            self.assertTrue(
                program_gen.CORE_FEATURES <= set(spec.features),
                msg=f"seed {spec.seed} misses core features "
                f"{sorted(program_gen.CORE_FEATURES - set(spec.features))}",
            )
        # Optional features must be spread, not concentrated in one seed.
        for feature in sorted(program_gen.OPTIONAL_FEATURES):
            seeds = coverage[feature]
            self.assertGreaterEqual(len(seeds), 2, msg=f"{feature} only in {seeds}")
            self.assertLess(len(seeds), len(specs), msg=f"{feature} is in every seed")

    def test_generated_c_respects_subset_invariants(self) -> None:
        """Every program: unique locals, no static/array async locals, returns."""
        for seed in program_gen.default_seeds():
            with self.subTest(seed=seed):
                spec = program_gen.generate_case(seed, source_name=f"case_{seed}.c")
                parts = _async_function_parts(spec.source)
                self.assertEqual(
                    set(parts), set(program_gen.ASYNC_FUNCTIONS),
                    msg=f"unexpected async functions: {sorted(parts)}",
                )
                self.assertEqual(parts["root"][0], [], msg="root must take (void)")

                for name, (params, body) in parts.items():
                    locals_ = _local_declarations(body)
                    declared = params + locals_
                    self.assertEqual(
                        len(declared), len(set(declared)),
                        msg=f"seed {seed} {name}: duplicate local/parameter names {declared}",
                    )
                    self.assertEqual(
                        set(declared) & set(program_gen._RESERVED_NAMES),
                        set(),
                        msg=f"seed {seed} {name}: shadows program-level name",
                    )
                    # No storage class / array / typedef inside an async body.
                    for forbidden in (r"\bstatic\b", r"\bextern\b", r"\btypedef\b",
                                      r"\bregister\b"):
                        self.assertNotRegex(
                            _strip_c_non_code(body), forbidden,
                            msg=f"seed {seed} {name}: forbidden {forbidden} in async body",
                        )
                    self.assertNotRegex(
                        _strip_c_non_code(body),
                        r"\b(?:int|struct\s+rec)\s+[A-Za-z_]\w*\s*\[",
                        msg=f"seed {seed} {name}: array local in async body",
                    )
                    # Every function returns (helpers return int, root returns void).
                    self.assertRegex(_strip_c_non_code(body), r"\breturn\b")

                # Locals deliberately share member spellings in root and helper2.
                root_locals = set(_local_declarations(parts["root"][1]))
                self.assertTrue({"val", "tag", "cnt"} <= root_locals, msg=root_locals)
                h2_params, h2_body = parts["helper2"]
                h2_locals = set(_local_declarations(h2_body))
                self.assertIn("val", h2_params)
                self.assertTrue({"tag", "cnt"} <= h2_locals, msg=h2_locals)
                self.assertRegex(h2_body, r"\.val\b|\.tag\b|\.cnt\b")

                # Member/designator access is present despite those local names.
                self.assertRegex(parts["root"][1], r"\.val\s*=\s*val\b|\.val\s*=\s*_await")
                self.assertRegex(parts["root"][1], r"\.tag\s*=\s*tag\b|\.cnt\s*=\s*cnt\b")

    def test_all_optional_feature_variants_are_valid_c(self) -> None:
        """Spot-check that a seed with each optional combination still parses."""
        # Every optional feature is toggled by one of these moduli; cover all
        # residues for each toggle so no combination is left ungenerated.
        for seed in range(0, 30):
            with self.subTest(seed=seed):
                spec = program_gen.generate_case(seed, source_name=f"case_{seed}.c")
                self.assertTrue(spec.source.isascii())
                self.assertIn("_async void root(void)", spec.source)
                self.assertIn("_async int helper0(", spec.source)
                self.assertIn("_async int helper1(", spec.source)
                self.assertIn("_async int helper2(", spec.source)
                if "await_static_reuse" in spec.features:
                    self.assertIn("_co_static_obj(static_helper_obj, helper0);", spec.source)
                    self.assertIn("_await_static(&static_helper_obj) helper0(", spec.source)
                else:
                    self.assertNotIn("_co_static_obj", spec.source)
                    self.assertNotIn("_await_static(&static_helper_obj)", spec.source)
                if "const_await_declaration" in spec.features:
                    self.assertRegex(spec.source, r"\bconst int \w+ = _await helper0\(")
                else:
                    self.assertNotRegex(spec.source, r"\bconst int \w+ = _await helper0\(")
                if "address_escape_promotion" in spec.features:
                    self.assertIn("bump(&", spec.source)
                else:
                    self.assertNotIn("bump", spec.source)

    def test_cli_dump_helper(self) -> None:
        """``python program_gen.py SEED --out DIR`` writes the reproducible case."""
        with tempfile.TemporaryDirectory(prefix="program_gen_cli_") as tmp:
            result = run_command(
                [sys.executable, str(SUPPORT_DIR / "program_gen.py"), "11",
                 "--out", tmp, "--name", "case_11.c"],
                timeout=60,
            )
            self.assertEqual(result.returncode, 0, msg=result.stdout + result.stderr)
            written = Path(tmp) / "case_11.c"
            self.assertTrue(written.is_file())
            self.assertEqual(
                read_text(written),
                program_gen.generate_case(11, source_name="case_11.c").source,
            )


# ---------------------------------------------------------------------------
# Differential tests (GCC + translator required)
# ---------------------------------------------------------------------------

class PropertyDifferentialTests(unittest.TestCase):
    """Translate, strict-compile and run every configured seed in both modes."""

    maxDiff = None

    @classmethod
    def setUpClass(cls) -> None:
        cls.case_count = configured_case_count()
        cls.base_seed = configured_base_seed()
        cls.seeds = configured_seeds()
        cls.keep_success = os.environ.get("CO_TRANS_FUZZ_KEEP", "").strip() == "1"

        # Validate configuration before deciding to skip, so a typo in the
        # environment is always reported even on machines without gcc.
        if cls.case_count != len(cls.seeds):
            raise AssertionError("configured seed count mismatch")
        if not TRANSLATOR_PATH.is_file():
            raise unittest.SkipTest(
                f"translator not delivered yet: {TRANSLATOR_PATH}; "
                "skipping randomised differential tests"
            )
        cc = find_c_compiler()
        if cc is None:
            raise unittest.SkipTest(
                "no C compiler found (set CC or install gcc/clang/cc); "
                "skipping randomised differential tests"
            )

        # Compile the shared deterministic runtime once; each case links it.
        cls._runtime_dir = tempfile.TemporaryDirectory(prefix="co_trans_prop_runtime_")
        runtime_obj = Path(cls._runtime_dir.name) / "ctx_test_runtime.o"
        command = [
            cc,
            *DEFAULT_CFLAGS,
            "-O0",
            f"-I{SUPPORT_DIR}",
            "-c",
            str(RUNTIME_SOURCE),
            "-o",
            str(runtime_obj),
        ]
        result = run_command(command, timeout=120)
        if result.returncode != 0:
            cls._runtime_dir.cleanup()
            raise RuntimeError(
                "tests/support/ctx_test_runtime.c does not compile cleanly with "
                f"strict flags ({' '.join(DEFAULT_CFLAGS)}):\n"
                f"----- stdout -----\n{result.stdout}\n----- stderr -----\n{result.stderr}"
            )
        cls.runtime_obj = runtime_obj

    @classmethod
    def tearDownClass(cls) -> None:
        runtime_dir = getattr(cls, "_runtime_dir", None)
        if runtime_dir is not None:
            runtime_dir.cleanup()

    # -- failure diagnostics ------------------------------------------------

    def _repro_lines(self, seed: int) -> str:
        return (
            f"reproduce:\n"
            f"  PowerShell: $env:CO_TRANS_FUZZ_SEED={seed}; $env:CO_TRANS_FUZZ_CASES=1; "
            f"python tests/test_co_trans_property.py -v\n"
            f"  POSIX:      CO_TRANS_FUZZ_SEED={seed} CO_TRANS_FUZZ_CASES=1 "
            f"python tests/test_co_trans_property.py -v\n"
            f"  dump source: python tests/support/program_gen.py {seed} --out <dir>"
        )

    def _context(self, seed: int, workspace: Path, source: Path,
                 spec: program_gen.ProgramSpec, *, excerpt_lines: int = 40) -> str:
        excerpt = "\n".join(spec.source.splitlines()[:excerpt_lines])
        return (
            f"seed={seed}  base_seed={self.base_seed}  cases={self.case_count}\n"
            f"workspace (kept for debugging): {workspace}\n"
            f"source: {source}\n"
            f"source sha256: {spec.source_sha256}  lines: {len(spec.source.splitlines())}\n"
            f"----- source excerpt (first {excerpt_lines} lines) -----\n{excerpt}\n"
            f"{self._repro_lines(seed)}"
        )

    # -- one case -----------------------------------------------------------

    def _run_case(self, seed: int) -> None:
        workspace = Path(tempfile.mkdtemp(prefix=f"co_trans_prop_{seed}_"))
        keep = False
        try:
            self._execute_case(seed, workspace)
            keep = self.keep_success
        except BaseException:
            keep = True
            raise
        finally:
            if not keep:
                shutil.rmtree(workspace, ignore_errors=True)

    def _execute_case(self, seed: int, workspace: Path) -> None:
        spec = program_gen.generate_case(seed, source_name=f"case_{seed}.c")
        source = spec.write_to(workspace)

        # 1. translate with the new translator CLI; generated files land next
        #    to the source inside the throw-away workspace.
        result = run_cli([str(source)], cwd=workspace, timeout=120)
        if result.returncode != 0:
            self.fail(
                f"translator CLI failed for seed {seed} (exit {result.returncode})\n"
                f"{self._context(seed, workspace, source, spec)}\n"
                f"----- translator stdout -----\n{result.stdout}\n"
                f"----- translator stderr -----\n{result.stderr}"
            )
        coro_path, header_path = expected_outputs(source)
        if not coro_path.is_file() or not header_path.is_file():
            self.fail(
                f"translator did not produce both generated files for seed {seed}\n"
                f"expected: {coro_path} and {header_path}\n"
                f"{self._context(seed, workspace, source, spec, excerpt_lines=12)}\n"
                f"----- translator stdout -----\n{result.stdout}\n"
                f"----- translator stderr -----\n{result.stderr}"
            )
        try:
            coro_text = read_text(coro_path)
            header_text = read_text(header_path)
        except UnicodeDecodeError as exc:
            self.fail(f"generated files are not valid UTF-8 (seed {seed}): {exc}")

        # 2. structure + no active async keywords.
        try:
            _check_generated_structure(
                self, header_text, coro_text, spec.async_functions, header_path.name
            )
        except AssertionError as exc:
            self.fail(
                f"generated structure check failed for seed {seed}: {exc}\n"
                f"{self._context(seed, workspace, source, spec, excerpt_lines=12)}"
            )

        # 3. strict compile: synchronous reference and translated coroutine.
        builds = (
            ("sync", spec.sync_compile_flags, workspace / f"case_{seed}_sync.exe"),
            ("coro", spec.compile_flags, workspace / f"case_{seed}_coro.exe"),
        )
        executables: dict[str, Path] = {}
        for label, flags, exe in builds:
            try:
                compile_c(
                    sources=[source, self.runtime_obj],
                    output=exe,
                    include_dirs=[workspace, SUPPORT_DIR],
                    extra_flags=[*flags, "-O0"],
                    cwd=workspace,
                )
            except CompileError as exc:
                self.fail(
                    f"{label} build did not compile for seed {seed}\n"
                    f"{self._context(seed, workspace, source, spec)}\n"
                    f"----- compiler output -----\n{exc}"
                )
            executables[label] = exe

        # 4. run both binaries; the coroutine build asserts its own runtime
        #    stats (steps/pools/live objects) and exits non-zero on trouble.
        outputs: dict[str, subprocess.CompletedProcess[str]] = {}
        for label, _flags, _exe in builds:
            try:
                completed = run_executable(executables[label], cwd=workspace, timeout=30)
            except subprocess.TimeoutExpired:
                self.fail(
                    f"{label} binary timed out after 30s for seed {seed} "
                    f"(possible infinite loop / lost wakeup)\n"
                    f"{self._context(seed, workspace, source, spec)}"
                )
            outputs[label] = completed
            if completed.returncode != 0:
                other = "coro" if label == "sync" else "sync"
                self.fail(
                    f"{label} binary exited {completed.returncode} for seed {seed}"
                    f"{' (runtime self-check failed)' if label == 'coro' else ''}\n"
                    f"{self._context(seed, workspace, source, spec)}\n"
                    f"----- {label} stdout -----\n{completed.stdout[:4000]}\n"
                    f"----- {label} stderr -----\n{completed.stderr[:4000]}"
                    + (
                        f"\n----- {other} stderr -----\n{outputs[other].stderr[:2000]}"
                        if other in outputs
                        else ""
                    )
                )

        sync_run = outputs["sync"]
        coro_run = outputs["coro"]

        # 5. identical stdout and exit code.
        if coro_run.stdout != sync_run.stdout:
            diff = list(
                difflib.unified_diff(
                    sync_run.stdout.splitlines(),
                    coro_run.stdout.splitlines(),
                    fromfile="sync-reference stdout",
                    tofile="translated-coroutine stdout",
                    lineterm="",
                )
            )
            diff_text = "\n".join(diff[:120])
            if len(diff) > 120:
                diff_text += f"\n... ({len(diff) - 120} more diff lines; see workspace)"
            self.fail(
                f"stdout mismatch between synchronous reference and translated "
                f"coroutine for seed {seed}\n"
                f"{self._context(seed, workspace, source, spec)}\n"
                f"----- stdout diff ({len(diff)} lines) -----\n{diff_text}\n"
                f"----- sync stderr -----\n{sync_run.stderr[:2000]}\n"
                f"----- coro stderr -----\n{coro_run.stderr[:2000]}"
            )
        self.assertEqual(
            coro_run.returncode,
            sync_run.returncode,
            msg=(
                f"exit code mismatch for seed {seed}: sync={sync_run.returncode}, "
                f"coro={coro_run.returncode}\n"
                f"{self._context(seed, workspace, source, spec)}"
            ),
        )
        line_count = len(sync_run.stdout.splitlines())
        self.assertGreaterEqual(
            line_count,
            MIN_STDOUT_LINES,
            msg=(
                f"seed {seed}: both builds produced only {line_count} stdout lines; "
                f"the differential comparison would be hollow\n"
                f"{self._context(seed, workspace, source, spec)}"
            ),
        )

    # -- tests --------------------------------------------------------------

    def test_configured_seed_set(self) -> None:
        self.assertEqual(len(self.seeds), self.case_count)
        self.assertEqual(
            self.seeds,
            [self.base_seed + offset for offset in range(self.case_count)],
        )
        if os.environ.get("CO_TRANS_FUZZ_CASES", "").strip() == "":
            self.assertGreaterEqual(
                self.case_count, 50,
                msg="default case count must be at least 50 (design section 11.3)",
            )

    def test_differential_default_seeds(self) -> None:
        """Every configured seed: translate, strict-compile, run, compare.

        Each seed is a subTest so one bad seed does not hide the rest; every
        failure message identifies the seed and keeps its workspace.
        """
        for seed in self.seeds:
            with self.subTest(seed=seed):
                self._run_case(seed)

    def test_seed_set_is_not_a_single_case(self) -> None:
        """Guard against a misconfigured env silently shrinking the default set."""
        if os.environ.get("CO_TRANS_FUZZ_CASES", "").strip() == "":
            self.assertGreaterEqual(len(self.seeds), 50)


if __name__ == "__main__":
    unittest.main(verbosity=2)
