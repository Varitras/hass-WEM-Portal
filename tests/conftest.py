"""Shared pytest configuration for the CI suite.

The Home Assistant test plugin (which provides the `hass` fixture and
installs a matching Home Assistant) registers itself; see ha_helpers.py for
which one each environment has. This file centralises the
`time.sleep` mock so the integration's real server-load pacing sleeps never
run in tests. Importing the modules here also makes collection fail loudly
if the integration cannot be imported against the installed HA version.

Also holds the runtime budget per test - see durations.py for the accident
that one exists for - and the check that fails a test during which Home
Assistant reported the integration (deprecations.py).
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

import pytest

from custom_components.wemportal import expert_writer, wemportalapi

from .deprecations import REPORTS, assert_listening, import_every_module
from .durations import SLOW_TEST_SECONDS, over_budget

if TYPE_CHECKING:
    from collections.abc import Generator, Iterator

# Summed per test across setup, call and teardown, and read at the end of
# the session. A dict at module level because that is what a pytest hook
# has: the hooks are functions, not a fixture with somewhere to keep state.
_durations: dict = {}


def pytest_addoption(parser):
    """--update-golden rewrites the recorded mapper output.

    Deliberately an explicit flag rather than "write the file if it is
    missing": a snapshot that regenerates itself compares against whatever
    the code happens to do today and can never fail.
    """
    parser.addoption(
        "--update-golden",
        action="store_true",
        default=False,
        help="rewrite the recorded mapper snapshot instead of comparing to it",
    )
    parser.addoption(
        "--slow-test-seconds",
        type=float,
        default=SLOW_TEST_SECONDS,
        help=(
            "fail the session if a single test takes longer than this "
            "(0 makes every test late, which is how the check is tested)"
        ),
    )
    parser.addoption(
        "--no-end-of-run-check",
        action="store_true",
        default=False,
        help=(
            "leave out the deprecation check after the last test, for a run "
            "whose exit status must come from the selected tests alone"
        ),
    )


def pytest_runtest_logreport(report):
    """Add up what one test costs, fixtures included."""
    _durations[report.nodeid] = _durations.get(report.nodeid, 0.0) + report.duration


def pytest_sessionfinish(session: pytest.Session) -> None:
    """Turn a green run red on what the tests themselves could not see.

    The deprecation check comes first: a run it fails is not green any more,
    and the duration budget only speaks about green runs.
    """
    if not session.config.getoption("--no-end-of-run-check"):
        fail_on_reports_after_the_last_test(session)
    _fail_on_a_slow_test(session)


def fail_on_reports_after_the_last_test(session: pytest.Session) -> None:
    """
    Fail the run on what no test was there to see.

    Reports after the last test's own check, such as from a session
    fixture torn down with it, and deprecated constants in modules the
    selected tests never imported, or that do not import at all. A run that
    already failed is only told: its exit status says more about what went
    wrong, and nothing is imported over a collection error. Under xdist,
    only the controller's own imports count here.
    """
    would_pass = session.exitstatus in (
        pytest.ExitCode.OK,
        pytest.ExitCode.NO_TESTS_COLLECTED,
    )
    problems = []
    if would_pass:
        try:
            import_every_module()
        except Exception as error:  # noqa: BLE001 -- any import failure fails the run
            problems.append(f"importing the integration failed: {error!r}")
    problems += [record.getMessage() for record in REPORTS.take()]
    for problem in problems:
        sys.stderr.write(f"Home Assistant reported after the last test: {problem}\n")
    if problems and would_pass:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def _fail_on_a_slow_test(session):
    """Turn a green run red when a test ran far longer than it should.

    Only a green one: a failing suite has more urgent news, and a test that
    is slow *because* it failed is not the subject here.
    """
    if session.exitstatus != pytest.ExitCode.OK:
        return

    late = over_budget(_durations, session.config.getoption("--slow-test-seconds"))
    if not late:
        return

    listed = "\n  ".join(f"{seconds:7.2f}s {node_id}" for node_id, seconds in late)
    print(
        f"\nSLOWER THAN THE BUDGET ALLOWS:\n  {listed}\n\n"
        "A test in the minutes is nearly always a wait that was meant to be "
        "shortened and no longer is - check what the test patches against "
        "where the production code now reads it. If the time is genuinely "
        "warranted, raise SLOW_TEST_SECONDS in tests/durations.py and say "
        "in the commit why."
    )
    session.exitstatus = pytest.ExitCode.TESTS_FAILED


@pytest.fixture(autouse=True)
def no_deprecation_reported() -> Iterator[None]:
    """
    Fail a test during which Home Assistant reported the integration.

    What arrived before it fails it too: a deprecated constant reports while
    the tests are collected, and the first test of a run -- or of each xdist
    worker -- is where that can still fail something. Autouse here, above
    the test modules, so pytest sets it up before their fixtures and hass:
    it outlasts Home Assistant and also sees what it reports while stopping.
    The other autouse fixtures in this file are set up before it (pytest
    orders them by name) and none of them starts Home Assistant.
    """
    REPORTS.check("before this test, outside any test")
    yield
    REPORTS.check("during this test")


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call() -> Generator[None, object, object]:
    """
    Fail a test that stopped the deprecation check hearing reports.

    Checked right after the test body, while its fixtures still hold:
    caplog puts the levels back at its own teardown.
    """
    result = yield
    assert_listening()
    return result


@pytest.fixture(autouse=True)
def _no_real_portal(monkeypatch):
    """Nothing in the suite may reach wemportal.com. Global on purpose.

    The expert client uses curl_cffi, which pytest's socket guard does not
    cover, so an expert path reached by accident really did perform a failed
    login against a live third-party service - on every run, and plausibly a
    contributor to a 403 that took hours to diagnose.

    This lived as a module-local fixture in test_e2e.py, which meant it
    protected exactly one file: a new test module would have had no guard at
    all, and `_mock_sleep` below would have removed the pacing between the
    requests it then made. A protection whose absence is silent belongs where
    every module gets it.

    Blocks the TRANSPORT rather than the client's methods: several of those
    methods are themselves under test, and stubbing them out would disable
    the logic instead of the traffic. A test that installs its own fake
    session on the instance is unaffected.
    """
    from custom_components.wemportal import scraper

    class _NoNetworkSession:
        """Looks like a session, refuses to be one."""

        def __init__(self, *_args, **_kwargs):
            self.cookies = {}
            self.headers = {}

        def _refuse(self, *_args, **_kwargs):
            raise AssertionError(
                "a test reached the real portal - install a fake session or "
                "stub the client method instead"
            )

        get = post = _refuse

        def close(self):
            pass

    for module in (expert_writer, scraper):
        monkeypatch.setattr(module.requests, "Session", _NoNetworkSession)
    yield


@pytest.fixture(autouse=True)
def _mock_sleep(monkeypatch):
    """Neutralise real time.sleep() for the whole test process.

    The production code deliberately sleeps between portal requests; in tests
    those waits must be instant. Mocking centrally (not per test) keeps later
    tests that hit the same code paths fast too.

    Reaching only these two modules is not on offer, and the wording that
    suggested it cost a test: both attributes ARE the one `time` module, so
    this replaces time.sleep everywhere, for every test of the run. A test that
    needs one thing to happen after another therefore cannot get it from a
    sleep - it has to wait for the thing itself (tests/test_mutation_harness.py
    does, after its sleeps turned out to be returning instantly).
    """
    monkeypatch.setattr(wemportalapi.time, "sleep", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(expert_writer.time, "sleep", lambda *_args, **_kwargs: None)
    yield


@pytest.fixture(autouse=True)
def _no_leftover_account_memory():
    """The IP backoff and the per-account state outlive the test that set
    them. Production wants exactly that - a fresh api object must not forget
    a rate limit, and a reload must not repeat every warning. A test run must
    not inherit either: without this, the first test to earn a 403 makes
    every later test's request raise ForbiddenError before it is even sent,
    and the first warning swallows its siblings in every later test.
    """
    from custom_components.wemportal import models, transport

    transport.reset_cooldowns_for_tests()
    models.reset_account_states_for_tests()
    yield
    transport.reset_cooldowns_for_tests()
    models.reset_account_states_for_tests()
