"""The CI matrix must test the Home Assistant releases it claims to test.

The "current HA" job installed the plugin unpinned, which reads like "newest
Home Assistant" but is not: the plugin ships a normal, non-prerelease version
for every Home Assistant BETA too, so pip resolved to one pinning
homeassistant==2026.8.0b3. Nothing then covered the release people actually
run, and the job stayed green while saying "current HA".

Only the selection logic is exercised here - no PyPI access, so this stays a
fast unit test rather than a network-dependent one.
"""

import importlib.util
import io
import re
import urllib.error
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[1] / ".github" / "scripts" / "resolve_ha_plugin.py"
)


def _load():
    spec = importlib.util.spec_from_file_location("resolve_ha_plugin", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


resolve_ha_plugin = _load()


@pytest.mark.parametrize(
    ("pin", "expected"),
    [
        ("homeassistant==2026.7.4", False),
        ("homeassistant==2026.8.0b3", True),
        ("homeassistant==2026.8.0b0", True),
        ("homeassistant==2026.8.0rc1", True),
        ("homeassistant==2026.8.0a1", True),
        # No pin at all: we cannot tell what would be installed, and the whole
        # point of the script is not having to guess.
        (None, True),
        # Named without a version - what an unrelated 2020 release under the
        # same package name still says. Not a final release either.
        ("homeassistant", True),
        ("homeassistant>=2026.11", True),
    ],
)
def test_a_prerelease_pin_is_recognised(pin, expected):
    assert resolve_ha_plugin.is_prerelease(pin) is expected


def test_the_newest_final_release_wins_over_newer_betas():
    """The real situation at the time this was written: three plugin releases
    newer than the newest one pinning a final Home Assistant."""
    pins = {
        "0.13.351": "homeassistant==2026.8.0b3",
        "0.13.350": "homeassistant==2026.8.0b2",
        "0.13.349": "homeassistant==2026.8.0b0",
        "0.13.348": "homeassistant==2026.7.4",
        "0.13.347": "homeassistant==2026.7.3",
    }

    assert resolve_ha_plugin.newest_stable(pins) == "0.13.348"


def test_the_newest_final_home_assistant_wins_in_todays_scheme():
    """Since 2026.11 the plugin's version is the Home Assistant version, its
    betas included, and the package name also carries four releases from
    2020 that ask for Home Assistant without a version."""
    pins = {
        "2026.11.2": "homeassistant==2026.11.2",
        "2026.11.1": "homeassistant==2026.11.1",
        "2026.11.0b6": "homeassistant==2026.11.0b6",
        "2026.11.0": "homeassistant==2026.11.0",
        "0.1.0": "homeassistant",
    }

    assert resolve_ha_plugin.newest_stable(pins) == "2026.11.2"
    del pins["2026.11.2"], pins["2026.11.1"], pins["2026.11.0"]
    with pytest.raises(SystemExit):
        resolve_ha_plugin.newest_stable(pins)


def test_versions_are_compared_numerically_not_as_text():
    """ "0.13.9" must not outrank "0.13.348" - which it does as a string."""
    pins = {
        "0.13.9": "homeassistant==2026.1.0",
        "0.13.348": "homeassistant==2026.7.4",
    }

    assert resolve_ha_plugin.newest_stable(pins) == "0.13.348"


def test_nothing_usable_fails_loudly():
    """Falling back to "install whatever" would put the beta straight back."""
    with pytest.raises(SystemExit):
        resolve_ha_plugin.newest_stable({"0.13.351": "homeassistant==2026.8.0b3"})


def test_an_explicit_requirement_is_passed_through(capsys):
    """The pinned minimum-version entry must reach pip unchanged - and must
    not trigger a PyPI lookup."""
    resolve_ha_plugin.main(
        ["resolve_ha_plugin.py", "pytest-homeassistant-custom-component==0.13.190"]
    )

    assert capsys.readouterr().out.strip() == (
        "PLUGIN_SPEC=pytest-homeassistant-custom-component==0.13.190"
    )


# --- the linter has to agree with the floor the matrix tests ------------

REPO = Path(__file__).resolve().parents[1]
WORKFLOW = REPO / ".github" / "workflows" / "test.yaml"


def test_ruff_targets_the_python_the_minimum_job_runs():
    """Two files that have to move together.

    ruff.toml names the oldest Python this integration supports, and the
    minimum job in the matrix runs exactly that one. Raised in one place
    only, the linter would start allowing syntax the supported floor cannot
    parse - and the job that exists to catch precisely that would not see it,
    because Ruff never runs against the older version at all.
    """
    config = (REPO / "ruff.toml").read_text(encoding="utf-8")
    target = re.search(r'target-version\s*=\s*"py(\d)(\d+)"', config)
    assert target, "ruff.toml names no target version"
    ruff_python = f"{target[1]}.{target[2]}"

    workflow = WORKFLOW.read_text(encoding="utf-8")
    minimum = re.search(
        r'name:\s*"minimum HA[^"]*"\s*\n\s*python-version:\s*"([\d.]+)"', workflow
    )
    assert minimum, "the matrix has no minimum job to compare against"

    assert ruff_python == minimum[1], (
        f"Ruff targets Python {ruff_python} but the minimum job runs {minimum[1]}"
    )


def test_the_workflow_still_runs_ruff():
    """Formatting that only one machine checks survives until the first
    commit written somewhere else."""
    workflow = WORKFLOW.read_text(encoding="utf-8")

    assert "ruff check ." in workflow
    assert "ruff format --check ." in workflow
    assert re.search(r'pip install "ruff==[\d.]+"', workflow), (
        "an unpinned Ruff lets the CI enforce whatever it decides this week"
    )


def _minimum_job_label() -> str:
    """The name of the matrix job that tests the oldest supported release."""
    workflow = (
        Path(__file__).resolve().parents[1] / ".github" / "workflows" / "test.yaml"
    ).read_text(encoding="utf-8")
    labels = re.findall(r'- name: "(minimum[^"]*)"', workflow)
    assert len(labels) == 1, f"expected one minimum job, found {labels}"
    return labels[0]


def test_the_minimum_job_names_the_version_hacs_declares():
    """Three places say which Home Assistant is the oldest supported one -
    hacs.json, the pinned plugin release, and the job's own name - and the
    only thing holding them together was a comment saying "raise both
    together, never one alone".

    The pin cannot be checked here without asking PyPI which Home Assistant
    a plugin release ships, and this file stays network-free on purpose. The
    label can: raise hacs.json alone and the job goes on announcing the
    version it no longer tests, which is the half that lies to a reader.
    """
    import json

    declared = json.loads(
        (Path(__file__).resolve().parents[1] / "hacs.json").read_text(encoding="utf-8")
    )["homeassistant"]
    # "2026.8.0" -> "2026.8"; the label names the release, not the patch.
    release = ".".join(declared.split(".")[:2])

    assert release in _minimum_job_label(), (
        f"hacs.json declares {declared} as the minimum, but the matrix job is "
        f'called "{_minimum_job_label()}". Raise the job name AND its pinned '
        "plugin release together - the pin is what decides what is tested."
    )


CHECK_MIN_HA = REPO / ".github" / "scripts" / "check_min_ha.py"


def _load_min_ha_check():
    """The version comparison, without importing Home Assistant.

    The script reads homeassistant.const at import time, which is the point
    of it - here only the comparison is wanted, so it is loaded as source.
    """
    namespace: dict = {}
    source = CHECK_MIN_HA.read_text(encoding="utf-8")
    body = source[source.index("def feature_release") : source.index("def main")]
    exec(compile(body, str(CHECK_MIN_HA), "exec"), namespace)  # noqa: S102
    return namespace["feature_release"]


def test_a_patch_release_still_counts_as_the_declared_minimum():
    """hacs.json names a patch; the plugin pins whichever patch of that
    feature release it ships. Comparing them literally would fail the job for
    being right."""
    feature_release = _load_min_ha_check()

    assert feature_release("2026.8.3") == feature_release("2026.8.0")
    assert feature_release("2026.9.0") != feature_release("2026.8.0")


def test_the_minimum_job_actually_checks_the_version_it_installed():
    """The half the offline test above cannot do.

    Only PyPI knows which Home Assistant a given plugin release ships, so
    nothing here can tell whether the pin still matches hacs.json - the job
    would go on announcing a minimum it no longer tests. Inside the job the
    version is installed and can just be read, which is what this wires up.
    """
    workflow = WORKFLOW.read_text(encoding="utf-8")

    assert "check_min_ha.py" in workflow, (
        "the minimum job does not verify the Home Assistant it installed, so "
        "a wrong pin runs green under the right label"
    )
    assert re.search(r"if:\s*matrix\.check-declared-minimum", workflow), (
        "the check has to be bound to the minimum job, not run for every one"
    )
    assert "check-declared-minimum: true" in workflow, (
        "no matrix entry opts into the check, so it never runs"
    )


CHECK_CURRENT_HA = REPO / ".github" / "scripts" / "check_current_ha.py"
CHECK_SH = REPO / ".github" / "scripts" / "check.sh"


def _load_current_ha_check():
    """The pin parser alone, without Home Assistant or the network."""
    namespace: dict = {"re": re}
    source = CHECK_CURRENT_HA.read_text(encoding="utf-8")
    body = source[source.index("def pinned_home_assistant") : source.index("def main")]
    exec(compile(body, str(CHECK_CURRENT_HA), "exec"), namespace)  # noqa: S102
    return namespace["pinned_home_assistant"]


def test_the_current_version_check_reads_the_resolved_pin():
    """The plugin pins one exact release; that is the version to compare with.

    Anything looser has to be refused rather than guessed at - a range would
    hand the comparison nothing definite, and "probably fine" is how the
    current leg came to run last month's release unnoticed.
    """
    pinned_home_assistant = _load_current_ha_check()

    assert pinned_home_assistant("homeassistant==2026.9.0") == "2026.9.0"
    with pytest.raises(SystemExit):
        pinned_home_assistant("homeassistant>=2026.9")


def test_the_current_leg_checks_the_version_it_runs():
    """The local twin of the minimum job's check, and it runs BEFORE the suite
    whose result it qualifies - a check after a green run is a footnote."""
    script = CHECK_SH.read_text(encoding="utf-8")

    assert "check_current_ha.py" in script, (
        "check.sh does not compare its current interpreter with what CI "
        "resolves, so a venv that aged past CI runs green"
    )
    assert script.index("check_current_ha.py") < script.index(
        'pytest tests/ -q -m ""'
    ), "the version check has to come before the suite it vouches for"


CHECK_GITLEAKS_PIN = REPO / ".github" / "scripts" / "check_gitleaks_pin.py"


def _load_gitleaks_pin_check():
    """The workflow parser alone, without the network."""
    namespace: dict = {"re": re}
    source = CHECK_GITLEAKS_PIN.read_text(encoding="utf-8")
    body = source[
        source.index("def pinned_version") : source.index("def latest_release")
    ]
    exec(compile(body, str(CHECK_GITLEAKS_PIN), "exec"), namespace)  # noqa: S102
    return namespace["pinned_version"]


def test_the_gitleaks_pin_check_reads_the_workflow_pin():
    """Dependabot never sees a version pinned in a run step, so this check is
    the only thing watching it - and a workflow without the pin has to be
    refused, not read as "nothing to compare"."""
    pinned_version = _load_gitleaks_pin_check()

    assert (
        pinned_version('        env:\n          GITLEAKS_VERSION: "8.30.1"\n')
        == "8.30.1"
    )
    with pytest.raises(SystemExit):
        pinned_version("        run: gitleaks git .\n")


def test_the_gitleaks_pin_is_checked_by_the_local_gate():
    """The pin Dependabot cannot reach is checked by the local gate instead."""
    script = CHECK_SH.read_text(encoding="utf-8")

    assert "check_gitleaks_pin.py" in script, (
        "check.sh does not compare the pinned gitleaks release with the latest, "
        "so the pin ages until somebody remembers"
    )


def test_the_type_check_runs_the_same_home_assistant_as_the_current_job():
    """A checker that vouches for another release vouches for nothing.

    requirements_test.txt is deliberately unpinned - a pin there once hid a
    real incompatibility for months. With the old plugin it resolved to a
    release shipping a Home Assistant BETA; the test job goes through
    resolve_ha_plugin.py, and mypy installing from the requirements file
    instead put the two jobs
    on different type surfaces without either of them saying so.
    """
    workflow = WORKFLOW.read_text(encoding="utf-8")
    mypy_job = workflow[workflow.index("  mypy:") : workflow.index("  pytest:")]
    # Lines that DO something, not lines that talk about it. The comment
    # above the install step names the requirements file to explain why it is
    # not used, and a plain substring search read that as the file being used
    # - the same blindness as a guard satisfied by its own banner, arriving
    # from the other side.
    steps = [line for line in mypy_job.splitlines() if not line.strip().startswith("#")]

    assert any("resolve_ha_plugin.py latest-stable-ha" in line for line in steps), (
        "the type check resolves its Home Assistant some other way than the "
        "job whose type surface it is supposed to be checking"
    )
    assert not [line for line in steps if "requirements_test.txt" in line], (
        "the unpinned requirements file is back, so this job can install a "
        "Home Assistant beta the tests never run against"
    )


class _Answer:
    """What urlopen hands back: a context manager with a readable body."""

    def __enter__(self):
        return io.BytesIO(b'{"ok": true}')

    def __exit__(self, *_exc):
        return False


def _portal_answering(monkeypatch, *outcomes):
    """urlopen yielding `outcomes` in order - an exception is raised, anything
    else answers. Sleeps are recorded, never waited out."""
    calls = []
    waits = []
    queue = list(outcomes)

    def urlopen(url, timeout):
        calls.append(url)
        outcome = queue.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return _Answer()

    monkeypatch.setattr(resolve_ha_plugin.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(resolve_ha_plugin.time, "sleep", waits.append)
    return calls, waits


def test_one_dropped_connection_does_not_fail_the_whole_run(monkeypatch):
    """A tag build went red on 2026-09-10 because one of ~21 PyPI requests did
    not get through; the same commit had passed four seconds earlier. A
    network blip on somebody else's server is not a reason to fail CI."""
    calls, waits = _portal_answering(
        monkeypatch, urllib.error.URLError("connection reset"), "ok"
    )

    assert resolve_ha_plugin._fetch("https://pypi.org/x") == {"ok": True}
    assert len(calls) == 2, "the failed request was not tried again"
    assert waits, "tried again without giving the network a moment"


def test_a_pypi_that_stays_down_still_refuses_to_guess(monkeypatch):
    """The retry is not a fallback. After the last attempt the error goes
    through, and the run stops rather than testing an unknown version."""
    down = urllib.error.URLError("unreachable")
    calls, _waits = _portal_answering(monkeypatch, *([down] * 10))

    with pytest.raises(urllib.error.URLError):
        resolve_ha_plugin._fetch("https://pypi.org/x")

    assert len(calls) == resolve_ha_plugin.FETCH_ATTEMPTS


def test_an_answer_that_is_an_answer_is_not_retried(monkeypatch):
    """A 404 is PyPI saying the thing does not exist. Asking again changes
    nothing and only hides that the matrix names something wrong."""
    missing = urllib.error.HTTPError("https://pypi.org/x", 404, "Not Found", {}, None)
    calls, _waits = _portal_answering(monkeypatch, missing, "ok")

    with pytest.raises(urllib.error.HTTPError):
        resolve_ha_plugin._fetch("https://pypi.org/x")

    assert len(calls) == 1


WORKFLOWS = sorted(
    (Path(__file__).resolve().parents[1] / ".github" / "workflows").glob("*.y*ml")
)


def test_the_workflow_scan_finds_the_workflows():
    """An empty list parametrizes the test below into a skip, which reads as
    green: a moved folder would have turned the check off without a word."""
    assert WORKFLOWS, "no workflow file found under .github/workflows"


@pytest.mark.parametrize("workflow", WORKFLOWS, ids=lambda path: path.name)
def test_a_feature_branch_runs_through_its_pull_request_only(workflow):
    """A bare `push:` beside `pull_request:` ran every workflow twice for
    each commit pushed to a branch with a pull request - the full suite and
    the mutation run among them. Pushes count on master only, where the merge
    commit and the release are checked; and never `branches` beside
    `branches-ignore`, which makes GitHub reject the whole file."""
    import yaml

    triggers = yaml.safe_load(workflow.read_text(encoding="utf-8"))
    # PyYAML reads the bare key `on` as the boolean True.
    triggers = triggers.get("on", triggers.get(True))
    push = triggers.get("push") if isinstance(triggers, dict) else None

    assert push is not None, f"{workflow.name} no longer runs on master"
    assert push.get("branches") == ["master"], (
        f"{workflow.name} runs on every pushed branch: {push}"
    )
    assert "branches-ignore" not in push


# --- the test plugin keeps Home Assistant's own Bluetooth pins ---------


def test_the_resolved_plugin_keeps_home_assistants_bluetooth_pins(capsys, monkeypatch):
    """The plugin's autouse Bluetooth fixture patches `habluetooth`, but the
    version Home Assistant pins comes only with the `bluetooth` extra. Without
    it pip took the newest habluetooth, and 10.0 dropped what the fixture
    patches: every test failed at setup."""
    monkeypatch.setattr(resolve_ha_plugin, "resolve_from_pypi", lambda: "2026.12.3")

    resolve_ha_plugin.main(["resolve_ha_plugin.py", "latest-stable-ha"])

    assert capsys.readouterr().out.strip() == (
        "PLUGIN_SPEC=pytest-homeassistant[bluetooth]==2026.12.3"
    )


def test_the_minimum_job_pins_the_habluetooth_of_its_home_assistant():
    """The old plugin has no `bluetooth` extra but patches the same function,
    so the job names the version itself: without it the newest habluetooth
    came in here too."""
    import yaml

    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    job = next(
        job
        for job in workflow["jobs"].values()
        if "include" in job.get("strategy", {}).get("matrix", {})
    )
    minimum = next(
        entry
        for entry in job["strategy"]["matrix"]["include"]
        if entry.get("check-declared-minimum")
    )
    installs = [step["run"] for step in job["steps"] if "pip install" in str(step)]

    assert re.fullmatch(r"habluetooth==[\d.]+", minimum.get("bluetooth-pin", ""))
    assert any("${{ matrix.bluetooth-pin }}" in install for install in installs)


_PLUGIN_INSTALL = re.compile(r"pip install\b.*\bpytest-homeassistant(?!-custom)")


@pytest.mark.parametrize("workflow", WORKFLOWS, ids=lambda path: path.name)
def test_every_plugin_install_keeps_home_assistants_bluetooth_pins(workflow):
    """The same extra wherever a workflow names the plugin itself rather than
    taking the resolver's answer."""
    lines = workflow.read_text(encoding="utf-8").splitlines()
    installs = [line for line in lines if _PLUGIN_INSTALL.search(line)]

    assert all("pytest-homeassistant[bluetooth]" in line for line in installs), (
        f"{workflow.name} installs the test plugin without its Bluetooth pins"
    )
