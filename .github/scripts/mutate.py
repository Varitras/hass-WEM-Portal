"""Check that a test actually fails when the code it guards is broken.

A test that passes is not evidence. A test that passes *and* fails when its
fix is removed is. Every worthless test written in this repository so far
passed happily while the feature was broken, and every one of them was found
this way rather than by reading it:

  * a swap test that built the replacement object itself, so it only proved
    the constructor accepts an argument,
  * an abort test whose gate tripped one step too early, leaving the step
    that mattered untested,
  * a reload test that checked THAT a reload happened, not that it saw the
    new data - which is where the bug was,
  * a teardown test that set the flag the production code is supposed to set.

The pattern behind all four: if the test establishes the condition the
production code is supposed to establish, it tests nothing.

The harness itself is held to the same standard. "The tests noticed" is
pytest exit code 1 and nothing else - a usage error, an internal error or an
interrupted run are not evidence, and reading any non-zero exit as success
was this script telling itself what it wanted to hear.

Usage
-----
Describe each mutation in a JSON file - a list of objects with:

    path     file to mutate, relative to the repository root
    old      snippet to replace (must appear exactly once; an absent
             snippet is reported as an error, never skipped silently)
    new      replacement, usually "" or a disabling variant
    tests    -k expression selecting the test(s) that must fail

Then:

    python .github/scripts/mutate.py mutations.json

Every mutation is reverted afterwards, including on failure. Exit code is
non-zero if any mutation SURVIVED - that is, the suite stayed green while the
code was broken, which means the test does not test it.

Cases run several at a time, each in its own copy of the repository under the
system temp directory (`--jobs`, default: cores - 2, capped at 8). Copies
rather than locking, because the thing being shared is a file this script
deliberately breaks. `--jobs 1` skips the copying and works in the repository
itself, which is what to fall back to if a parallel run ever reports
something surprising.

Results are printed in PLAN order regardless, so two runs of the same plan
produce the same output.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import queue
import shutil
import re
import subprocess
import sys
import tempfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]

# Everything else is copied into each worker's tree. Listing what to EXCLUDE
# rather than what to include is the safer direction: a forgotten include is a
# tree where pytest cannot collect, and the first attempt at this lost
# pytest.ini that way - every run then ended in a collection error that read
# like a real result.
WORKTREE_EXCLUDES = (
    ".git",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
)


# pytest's exit codes. Only ONE of them means "the tests noticed": 1. The
# script used to read `returncode != 0` as caught, which let a usage error, an
# internal error or an interrupted run all report success - a broken harness
# congratulating itself, which is the failure this whole file exists against.
PYTEST_ALL_PASSED = 0
PYTEST_TESTS_FAILED = 1
PYTEST_INTERRUPTED = 2
PYTEST_INTERNAL_ERROR = 3
PYTEST_USAGE_ERROR = 4
PYTEST_NO_TESTS = 5

# A hung test run would otherwise hold a MUTATED source file indefinitely.
TEST_TIMEOUT_SECONDS = 900


def collect_test_locations() -> dict:
    """Which file each test lives in, collected once before anything is broken.

    Every mutation used to run `pytest tests/`, and collecting the whole tree
    costs about four seconds - repeated for each of a hundred-odd mutations,
    while the tests actually selected are usually one or two. Measured:
    collection was the run. Handing pytest only the files that hold the
    selected tests cuts roughly a third off the total.

    Derived rather than written into the plan by hand: a `file` field per
    mutation is one more thing to keep true when a test moves, and this stays
    correct by construction.
    """
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/", "-q", "-m", "", "--collect-only"],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=TEST_TIMEOUT_SECONDS,
    )
    if result.returncode != PYTEST_ALL_PASSED:
        raise SystemExit(
            "Could not collect the test suite, so no mutation can be run "
            f"against the right file. pytest exited {result.returncode}:\n"
            + (result.stderr or result.stdout).strip()[-2000:]
        )

    locations: dict = {}
    for line in result.stdout.splitlines():
        path, sep, rest = line.partition("::")
        if not sep or not path.endswith(".py"):
            continue
        # "tests/x.py::test_name[param]" and "tests/x.py::Class::test_name"
        name = rest.split("[")[0].split("::")[-1].strip()
        locations.setdefault(name, set()).add(path)
    return locations


def files_for(selector: str, locations: dict) -> list:
    """The files holding the tests this selector names.

    `-k` matches substrings, so the same rule applies here - a clause selects
    every test whose name contains it.
    """
    files = set()
    for clause in selector.split(" or "):
        clause = clause.strip()
        if not clause:
            continue
        for name, paths in locations.items():
            if clause in name:
                files |= paths
    return sorted(files)


class BrokenMutation(SystemExit):
    """The mutated code does not run, so its failing tests prove nothing.

    Collected rather than fatal: one broken case must not hide the next.
    """


# A failure that comes from the mutated code not running at all: a name it
# no longer has, a local it deleted, text that does not parse. A case whose
# defect IS such a crash - a deleted import - says so with
# "crash_is_the_defect".
_MUTATION_DOES_NOT_RUN = re.compile(
    r"^E\s+(NameError|UnboundLocalError|SyntaxError|IndentationError)\b", re.MULTILINE
)


def run_tests(
    selector: str,
    paths=None,
    root: Path | None = None,
    crash_is_the_defect: bool = False,
) -> bool:
    """True if the selected tests FAIL, i.e. the mutation was caught.

    `root` is the tree to run in, which is the repository itself unless a
    parallel run handed this worker a copy of it.
    """
    targets = list(paths) if paths else ["tests/"]
    try:
        result = subprocess.run(
            # -x: the question is whether at least one selected test notices,
            # not how many do.
            [
                sys.executable,
                "-m",
                "pytest",
                *targets,
                "-q",
                "-m",
                "",
                "-x",
                # The duration budget in conftest turns an otherwise GREEN
                # run red, and exit code 1 is the entire evidence here - a
                # test that merely ran slowly would be reported as a caught
                # mutation. Useful in the everyday suite, wrong as an answer
                # to "did anything notice", so it is switched off for this
                # question only.
                "--slow-test-seconds",
                "inf",
                # The same for the deprecation check after the last test: it
                # imports every module, and a mutated one that no selected
                # test loads would fail the run there - "caught" with every
                # selected test green.
                "--no-end-of-run-check",
                "-k",
                selector,
            ],
            cwd=root or REPO,
            capture_output=True,
            text=True,
            timeout=TEST_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise SystemExit(
            f"selector {selector!r}: the test run did not finish within "
            f"{TEST_TIMEOUT_SECONDS}s. The mutated file is restored, but the "
            "result says nothing - investigate before trusting this plan."
        ) from exc

    # A selector that matches nothing exits 5 and would otherwise read as
    # "caught" - the same silent pass this script exists to prevent.
    if "no tests ran" in result.stdout or result.returncode == PYTEST_NO_TESTS:
        raise SystemExit(f"selector {selector!r} matched no tests")

    if result.returncode == PYTEST_TESTS_FAILED:
        crash = _MUTATION_DOES_NOT_RUN.search(result.stdout)
        if crash and not crash_is_the_defect:
            # Every selected test fails on a crash like this, whatever it was
            # written to notice - "caught" would be the harness vouching for a
            # test that never reached its assertion. The mutation is broken.
            raise BrokenMutation(
                f"selector {selector!r}: the mutated code does not run "
                f"({crash.group(1)}), so the failure says nothing about the "
                "behaviour under test. Fix the mutation."
            )
        return True
    if result.returncode == PYTEST_ALL_PASSED:
        return False

    raise SystemExit(
        f"selector {selector!r}: pytest exited {result.returncode} "
        f"({_EXIT_REASON.get(result.returncode, 'unknown')}), which says "
        "nothing about the mutation. Last stderr:\n"
        + (result.stderr or "(empty)").strip()[-2000:]
    )


_EXIT_REASON = {
    PYTEST_INTERRUPTED: "interrupted",
    PYTEST_INTERNAL_ERROR: "internal error",
    PYTEST_USAGE_ERROR: "usage error - or a mutated module that fails to import",
}


# The rules for "a name the module does not define" - read, and assigned only
# after use. Run over the plan BEFORE a single test: a mutation whose code
# cannot run fails every selected test whatever they check, and a handler
# that catches Exception can swallow the NameError, so the test output alone
# does not always show it. The static answer does not depend on either.
UNDEFINED_NAME_RULES = "F821,F823"


def names_left_undefined(cases: list, root: Path | None = None) -> list[str]:
    """Every case whose mutated module does not parse, or uses a name it does
    not define.

    Compared against the unmutated module, and COUNTED: a name the original
    already leaves undefined must not hide a new use of it. Only Python
    modules - ruff reads anything else as broken Python. A case marked
    "crash_is_the_defect" must do exactly this, and one that no longer does
    is reported too, so the flag cannot outlive the reason it was set.
    """
    problems = []
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        originals: dict[str, str] = {}
        checked = []
        for index, case in enumerate(cases):
            label = case.get("label", case["path"])
            source = ((root or REPO) / case["path"]).read_text(encoding="utf-8")
            occurrences = source.count(case["old"])
            if occurrences != 1:
                problems.append(
                    f"{label}: snippet found {occurrences} times, expected once"
                )
                continue
            if not case["path"].endswith(".py"):
                continue
            if case["path"] not in originals:
                originals[case["path"]] = f"original_{len(originals)}.py"
                (folder / originals[case["path"]]).write_text(
                    _as_run(source), encoding="utf-8"
                )
            mutated = source.replace(case["old"], case["new"], 1)
            try:
                compile(mutated, case["path"], "exec")
            except SyntaxError as exc:
                problems.append(
                    f"{label}: does not parse ({exc.msg}, line {exc.lineno})"
                )
                continue
            (folder / f"case_{index}.py").write_text(_as_run(mutated), encoding="utf-8")
            checked.append((index, case, label))
        found = _undefined_names(folder) if checked else {}

    for index, case, label in checked:
        introduced = found.get(f"case_{index}.py", Counter()) - found.get(
            originals[case["path"]], Counter()
        )
        declared = case.get("crash_is_the_defect", False)
        if introduced and not declared:
            problems.append(f"{label}: {', '.join(sorted(introduced))}")
        if declared and not introduced:
            problems.append(
                f"{label}: marked crash_is_the_defect, but defines every name it uses"
            )
    return problems


def _as_run(source: str) -> str:
    """`source` with the bodies of its `if TYPE_CHECKING:` blocks emptied.

    Those names exist for the type checker only. ruff counts them as defined,
    so a mutation that called one passed the check above and then raised
    NameError under the test - caught, for the wrong reason. Emptied line for
    line, so the findings keep their line numbers. A mutated source that
    does not parse never gets here: names_left_undefined reports it first.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return source
    lines = source.splitlines(keepends=True)
    for node in ast.walk(tree):
        if not isinstance(node, ast.If):
            continue
        if ast.unparse(node.test) not in ("TYPE_CHECKING", "typing.TYPE_CHECKING"):
            continue
        first, last = node.body[0].lineno, node.body[-1].end_lineno or 0
        indent = lines[first - 1][: node.body[0].col_offset]
        lines[first - 1 : last] = [f"{indent}pass\n"] + ["\n"] * (last - first)
    return "".join(lines)


def _undefined_names(folder: Path) -> dict[str, Counter]:
    """ruff's undefined-name findings in `folder`, counted by file name."""
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "ruff",
            "check",
            "--isolated",
            "--no-cache",
            "--select",
            UNDEFINED_NAME_RULES,
            "--output-format",
            "json",
            str(folder),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    # 0: nothing found, 1: findings. Anything else - or no JSON, which is what
    # "No module named ruff" looks like - means the question was not answered.
    try:
        findings = json.loads(result.stdout) if result.returncode in (0, 1) else None
    except json.JSONDecodeError:
        findings = None
    if findings is None:
        raise SystemExit(
            "The undefined-name check needs ruff in this interpreter and did not "
            f"get an answer (exit {result.returncode}):\n"
            + (result.stderr or "(empty)").strip()[-2000:]
        )
    wanted = set(UNDEFINED_NAME_RULES.split(","))
    found: dict[str, Counter] = {}
    for finding in findings:
        if finding.get("code") in wanted:
            name = Path(finding["filename"]).name
            found.setdefault(name, Counter())[finding["message"]] += 1
    return found


def apply_mutation(case: dict, root: Path | None = None) -> tuple[Path, bytes]:
    """Break one file on purpose, and hand back what it takes to undo that.

    `root` is the tree to break, which is the repository itself unless a
    parallel run handed this worker a copy of it.

    The original is returned as BYTES and kept in memory. It used to be copied
    into a fresh tempfile.mkdtemp() that nothing ever removed - one directory
    per case, so a full run left as many behind as the plan has entries, each
    holding a copy of a source file.

    Bytes rather than text because restoring has to be exact: the snippets in
    the plan are written with \\n, so the match below needs a newline-normalised
    read, and writing that back would silently convert a CRLF checkout to LF.
    Two different reads, on purpose - one to compare against, one to restore.
    """
    target = (root or REPO) / case["path"]
    original = target.read_bytes()
    source = target.read_text(encoding="utf-8")
    occurrences = source.count(case["old"])
    if occurrences != 1:
        raise SystemExit(
            f"{case['path']}: snippet found {occurrences} times, expected once. "
            "A mutation that cannot be applied proves nothing - fix the snippet."
        )
    target.write_text(
        source.replace(case["old"], case["new"], 1), encoding="utf-8", newline=""
    )
    return target, original


# Every worker is a full pytest process with Home Assistant imported, so what
# runs out first is memory, not cores. The measurement below stops at six, and
# above it nobody has shown a gain - while cores-2 on a 64-core build machine
# would start 62 interpreters at once and each a copy of the tree. --jobs
# overrides this for anyone who has measured otherwise.
MAX_DEFAULT_JOBS = 8


def default_jobs() -> int:
    """Workers to use when nobody says. Two cores are left for everything else.

    Measured on this suite: a single mutation spends about 0.8s running its
    tests and roughly twice that starting pytest up, so the run is dominated
    by per-process startup - which is exactly the shape that parallelises.
    Six workers on eight cores came out at 5.3x.
    """
    return max(1, min((os.cpu_count() or 2) - 2, MAX_DEFAULT_JOBS))


def build_worktrees(count: int, into: Path, cases: list) -> list:
    """One independent copy of the repository per worker.

    The whole point of a copy: mutating a shared tree is why this ran serially
    before. Each worker breaks only its own file, so nothing has to be
    coordinated beyond handing a tree to one worker at a time.

    They are built under the system temp directory, not inside the repository,
    and that placement is doing real work: on WSL2 the repository lives on
    /mnt/c, whose filesystem calls cross into Windows and cost roughly twice
    what the Linux-native temp directory does. Measured on one mutation, 4.7s
    against 2.4s. A copy is 1.7 MB, so even eight of them are noise.
    """
    trees = []
    for index in range(count):
        tree = into / f"worker{index}"
        shutil.copytree(REPO, tree, ignore=shutil.ignore_patterns(*WORKTREE_EXCLUDES))
        # A tree missing a file the plan mutates would report every one of its
        # cases as an unrelated pytest error. Cheaper to say so here, once,
        # naming the file - the alternative is reading a wall of exit-code 4.
        for case in cases:
            if not (tree / case["path"]).exists():
                raise SystemExit(
                    f"the worker copy has no {case['path']}, which the plan "
                    "mutates. Check WORKTREE_EXCLUDES."
                )
        trees.append(tree)
    return trees


def run_case(case: dict, files: list, root: Path | None) -> bool | None:
    """One mutation, applied and reverted in `root`."""
    target, original = apply_mutation(case, root=root)
    try:
        return run_tests(
            case["tests"],
            files,
            root=root,
            crash_is_the_defect=case.get("crash_is_the_defect", False),
        )
    except BrokenMutation as broken:
        print(f"\n{case.get('label', case['path'])}: {broken}", file=sys.stderr)
        return None
    finally:
        target.write_bytes(original)


def run_in_parallel(cases: list, targets: dict, jobs: int) -> list:
    """Every case, `jobs` at a time, each in a tree of its own.

    Results come back in PLAN order rather than finishing order, so two runs
    of the same plan produce the same output and can be diffed.
    """
    holding = Path(tempfile.mkdtemp(prefix="mutate-"))
    try:
        free_trees: queue.SimpleQueue = queue.SimpleQueue()
        for tree in build_worktrees(jobs, holding, cases):
            free_trees.put(tree)

        done = 0

        def one(case):
            nonlocal done
            tree = free_trees.get()
            try:
                caught = run_case(case, targets[case["tests"]], tree)
            finally:
                free_trees.put(tree)
            done += 1
            # A counter on stderr, so stdout stays the result list - and only
            # on a terminal, because \r into a log file writes one long line.
            if sys.stderr.isatty():
                print(f"\r{done}/{len(cases)}", end="", file=sys.stderr, flush=True)
            return caught

        with ThreadPoolExecutor(max_workers=jobs) as pool:
            results = list(pool.map(one, cases))
        if sys.stderr.isatty():
            print("", file=sys.stderr)
        return results
    finally:
        _remove_worktrees(holding)


def _remove_worktrees(holding: Path) -> None:
    """Delete the worker copies, and say so when they will not go.

    Removed with errors ignored before, which is how a run that could not
    clean up left several megabytes of checkout under the temp directory with
    nothing anywhere pointing at the cause - once per run, quietly. The run
    itself still succeeds: the results are in, and leftover copies are a
    housekeeping problem, not a wrong answer.
    """
    try:
        shutil.rmtree(holding)
    except OSError as exc:
        print(
            f"warning: the worker copies could not be removed ({exc}). "
            f"They are still in {holding} and can go by hand.",
            file=sys.stderr,
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path, help="JSON file describing the mutations")
    parser.add_argument(
        "--jobs",
        type=int,
        default=default_jobs(),
        help=(
            "mutations to run at once, each in its own copy of the repository "
            f"(default: cores - 2, capped at {MAX_DEFAULT_JOBS}). 1 runs in "
            "the repository itself, unchanged from how this always worked."
        ),
    )
    args = parser.parse_args()

    cases = json.loads(args.plan.read_text(encoding="utf-8"))
    if not cases:
        # "all 0 mutations caught" is the same green line as a real run, and
        # a plan that lost its cases - a bad filter, a truncated file - would
        # report the suite as fully guarded while proving nothing at all.
        raise SystemExit(f"{args.plan} describes no mutations")
    survived = []

    locations = collect_test_locations()
    # Resolved for every case BEFORE the first mutation is applied: a selector
    # that names nothing is a broken plan, and finding that out halfway
    # through leaves the run half-done for no reason.
    targets = {}
    for case in cases:
        selector = case["tests"]
        files = files_for(selector, locations)
        if not files:
            raise SystemExit(f"selector {selector!r} matched no tests")
        targets[selector] = files

    unrunnable = names_left_undefined(cases)
    if unrunnable:
        print(
            "These mutations cannot run as written, so their "
            "failing tests would prove nothing:\n  " + "\n  ".join(unrunnable)
        )
        return 1

    jobs = max(1, args.jobs)
    if jobs == 1:
        # In the repository itself, one at a time - what this always did, and
        # what to fall back to when a parallel run reports something odd.
        results = [run_case(case, targets[case["tests"]], None) for case in cases]
    else:
        results = run_in_parallel(cases, targets, jobs)

    broken = []
    for case, caught in zip(cases, results, strict=True):
        label = case.get("label", case["path"])
        if caught is None:
            print(f"BROKEN   {label}")
            broken.append(label)
            continue
        print(f"{'caught  ' if caught else 'SURVIVED'} {label}")
        if not caught:
            survived.append(label)

    if broken:
        print(
            "\nThese mutations do not run - their failing tests prove "
            "nothing:\n  " + "\n  ".join(broken)
        )
    if survived:
        print(
            "\nThese mutations survived - the code was broken and the tests "
            "stayed green:\n  " + "\n  ".join(survived)
        )
    if broken or survived:
        return 1
    print(f"\nall {len(cases)} mutations caught")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
