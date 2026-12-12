"""Size and complexity may only ever go down (the anti-erosion ratchet).

Every other disease the rebuild closed has a guard that keeps it closed -
mypy for the types, the module-global scan for the globals, the boundary
register for unchecked answers. The god module had none: nothing stopped
wemportalapi.py from growing back to three thousand lines, one reasonable
method at a time. That is what this file is.

Two different rules, because the two numbers behave differently:

  Lines are a CEILING. They move on almost every change, so demanding an
  exact match would mean a budget commit for every added comment. A file
  simply may not grow past what is written here.

  Complexity is a RATCHET - an exact match. It changes rarely, and when a
  function does get simpler, that progress should be locked in rather than
  left as headroom for the next person to spend.

Adding an entry is allowed. It is meant to be a visible, deliberate act in
a diff, which is exactly what was missing while the god module grew.
"""

import ast
import pathlib

from .complexity import functions, score

PACKAGE = (
    pathlib.Path(__file__).resolve().parents[1] / "custom_components" / "wemportal"
)

# No module may pass this without an entry below. The number is not sacred:
# it sits above the ordinary modules and below the two that carry the
# history.
LINE_LIMIT = 900

# The ones that are over, frozen at what they weigh today. wemportalapi
# and expert_writer are the remaining god modules - wemportalapi lost the
# transport and the statistics path in the rebuild and should keep
# shrinking; expert_writer is a Telerik form protocol written out longhand,
# where the length is mostly literal field ids. config_flow dropped back
# under the limit when its options flow left for options_flow.py.
LINE_BUDGETS = {
    # 2485 after the weekly-programme path left for schedule.py; raised here
    # for the type-annotation phase, which adds lines - multi-line signatures,
    # the TYPE_CHECKING import, the narrowing asserts - without adding code
    # paths.
    # Up again by 18 from 2562 for behaviour, not layout: a failing scrape in
    # `both` mode is said once and its recovery once, instead of every attempt.
    # And by 15 more for a third outcome of a device's read: nothing to read,
    # which a no-op device had passed off as a successful refresh.
    # And by 6 for opening a cycle's heavy-fetch turn and claiming it; the rule
    # itself lives in models.HeavyFetchTurns.
    # And by 12 for one rule on whether a device's definitions can be read,
    # shared by the check that makes the re-read due and the read itself,
    # and for moving that re-read to where the API is actually read.
    # And by 23 for a web login turned away once: the scrape's own failure
    # handling is where it is told apart from the block, and where the five
    # minutes it waits instead are set and read.
    # And by 9 for one check of the retry time, asked by both collectors.
    # And by 1 for dropping the dead cookie of a turned-away web login, and
    # by 9 for learning it from the scraper on every other failure too.
    # And by 9 for telling a failed refresh of a working parameter list from
    # a refusal of the account, in a helper of its own.
    # And by 1 for the API gate's own tick tolerance.
    # And by 9 for a `both`-mode tick saying it read nothing, so it does not
    # pass for a recovery.
    # And by 12 for keeping an empty list and stopping on a dead session in
    # that same refresh.
    # And by 6 for a login ending the auth streak even on a tick that read
    # nothing, and 2 for why the two gates' tick margins differ.
    # And by 6 for knowing a dead session by its cause, not by the login flag.
    # And by 4 for a scrape keeping the programme week the API found.
    # And by 8 for telling the forgetting of a dropped parameter where the
    # merge put its value, and whether the scrape still feeds that row.
    # And by 5 for carrying the programme week only onto a row the merge
    # still maps, where its fetch and its forgetting can find it.
    # And by 21 for carrying it only through a parameter some module still
    # describes, onto the row its fetch maintains: the map outlives a module
    # gone from the device list, and lists more rows than the fetch keeps.
    # And by 22 for a read-back after a write that must carry what was
    # written, not merely succeed.
    # And by 16 for its log calls naming devices by the shortened id only -
    # every one of them is a call the wrapping no longer fits on one line -
    # and by 5 for the offline line choosing its level instead of storing a
    # logger method under a name the log-call scan cannot see. And by 2 for
    # refusing a page with folded panels inside the scrape's try, where the
    # failure is counted - the check itself lives in scraper.py.
    # And by 3 for the poll's re-login failure, cleared with its deadline.
    # And by 1 for keeping the web repair to `both` mode. And by 57 for the
    # cycle class: a null status read as missing, a new module the portal
    # fails skipped while the described ones are read, and the scrape
    # backoff counted in web intervals.
    # And by 16 for one answer to "which rows does the value read own",
    # shared by both ageing passes.
    # And by 7 for carrying the scraper's own device across a refresh of the
    # device list, which is where that list is rebuilt.
    # And by 5 for the two status rows' words, fixed so that automations keep
    # comparing against them whatever language the user reads.
    # Down to 2279: the discovery half moved to discovery.py.
    # And up by 4: the device pass leaves the statistics rows alone only
    # while their own fetch still asks the device.
    # Down to 2257: the constructor arguments that only the old instance
    # swap needed are gone, less 7 for a read-back that reports every portal
    # error instead of raising it past the write, 18 for reading a write's
    # companions again before sending them, and 3 for the per-request
    # re-login flag. And by 5 for building the scraper in one place, for the
    # scrape and for the login check that moved out of transport.py.
    # And by 6 for keeping the bursts out of the setup's cycle and letting a
    # follow-up read inside the interval.
    # And by 25 for a companion read that has to carry the companions, and for
    # the wording it shares with the read-back.
    # And by 56 for stopping a room setpoint that would cross its
    # neighbour: the check needs the write's lock, a read of its own and the
    # answer that read got, all of which live here. The rule itself is in
    # models.py.
    # And by 8 for reading the statistics interval from the options, held
    # between the floor and ceiling every interval shares.
    # And by 2 for each statistics group's day cycle and the lock its store
    # snapshot takes, created with the instance they belong to.
    "wemportalapi.py": 2359,
    # Lowered from 2447: the expert number entity (the Home Assistant view
    # half) moved to expert_number.py, leaving the protocol client here.
    # And by 12 for keeping a reused session only once it reached the
    # Fachmann level, which the portal can quietly answer with the user one.
    # And by 3 for asking the gates before the login a dead reuse falls to.
    # And by 2 for naming the options of a dropdown of words by their word.
    # And by 27 for refusing a word two options answer to, and for keeping
    # a number off the word lookup.
    # And by 14 for saying a failing expert read once per id and reason.
    # Down to 1860 when the async postback protocol moved to web_postback.py,
    # which the scraper shares.
    "expert_writer.py": 1860,
    # Over the limit by 33 for reading the expert page once the portal has
    # refreshed it: the polls, their own timeout, the check that the cycle
    # has time for one, that a redraw holds readings, and forgetting a
    # session that ran out. How an answer reads lives in web_postback.py.
    "scraper.py": 933,
    # Over the limit by 37 for the statistics' day cycles: a third store,
    # loaded before the first read and refusing the setup when it cannot be
    # read, saved before the listeners publish, removed with its corrupt
    # copies - beside the two stores it shares the unload lock and gate with.
    "coordinator.py": 937,
}

# SonarSource's own default. Above it, a function is one somebody has to
# re-read from the top to change safely.
COMPLEXITY_LIMIT = 15

# What is over the limit today, exactly. Each of these was looked at during
# the complexity cleanup and left deliberately: they are long because the
# thing they describe has that many cases, and splitting them would have
# produced pass-through helpers rather than smaller thoughts.
COMPLEXITY_BUDGETS = {
    # One over the default for the question an empty API value has to ask
    # before it may leave a merged row alone: does the scrape still feed it.
    # And one more for the portal's "--" counting as empty there too.
    # 19: a reading under its own key takes the API's unit like a plain
    # sensor does - its first unitless answer had kept it unitless all run.
    "mapper.py::_merge_into_scraped": 19,
    # 31: a dropdown of words is named by its words as well, since its
    # number is a posted index the portal never shows.
    "expert_writer.py::WemPortalExpertClient.parse_parameter_form": 31,
    # The per-parameter ageing decision, split out of _clear_unanswered once
    # the merge map carried a device-scoped key of its own - the split the old
    # 27-budget comment foresaw. _clear_unanswered itself dropped to 9; this is
    # the one thought that stayed dense: several reasons a reading may be kept
    # or cleared, each its own guard, plus the scrape freshness the two sources
    # in `both` mode need weighed together.
    "mapper.py::_clear_module_readings": 16,
    # The service write took the account lock on the event loop and released it
    # in the awaiting coroutine's finally; owning it in the worker thread - so a
    # cancellation cannot free it while the thread still drives the portal, like
    # the three sibling expert paths already do - added the acquire/release
    # guard and a busy handler. Extracting it would be the pass-through helper
    # this file's header warns against.
    # And by 2 for a refusal the client already said: raised to the caller
    # without a second, ERROR-level line.
    "__init__.py::_async_register_expert_service": 30,
    "sensor.py::_parse_schedule": 21,
    # 19 before the AuthError shield in front of its catch-all, which is
    # exactly the one branch.
    "wemportalapi.py::WemPortalApi._fetch_parameter_values": 20,
    # 18 until reading the scraper device id moved into a helper of its own.
    "__init__.py::async_setup_entry": 17,
    "options_flow.py::WemportalOptionsFlow._validate_configure_input": 17,
    "mapper.py::_writeable_entity": 17,
}


def _line_counts():
    return {
        source_file.name: len(source_file.read_text(encoding="utf-8").splitlines())
        for source_file in sorted(PACKAGE.glob("*.py"))
    }


def _complexities():
    found = {}
    for source_file in sorted(PACKAGE.glob("*.py")):
        tree = ast.parse(source_file.read_text(encoding="utf-8"))
        for name, node in functions(tree):
            found[f"{source_file.name}::{name}"] = score(node)
    return found


def test_no_module_grows_past_its_budget():
    """The guard the god module never had."""
    too_big = {
        name: count
        for name, count in _line_counts().items()
        if count > LINE_BUDGETS.get(name, LINE_LIMIT)
    }

    assert not too_big, (
        f"module(s) over budget: {too_big}. Split the module, or - if the "
        "growth is genuinely warranted - raise its entry in LINE_BUDGETS in "
        "the same commit, so the decision is visible in the diff."
    )


def test_a_shrunk_module_is_not_left_with_its_old_budget():
    """Otherwise the ceiling drifts away from reality and stops meaning
    anything: a file that halved would still be allowed to double back."""
    counts = _line_counts()
    stale = {
        name: (budget, counts.get(name))
        for name, budget in LINE_BUDGETS.items()
        if counts.get(name) is None or budget - counts[name] > 200
    }

    assert not stale, (
        f"LINE_BUDGETS entries far above the real size (budget, actual): "
        f"{stale}. Lower them to today's count - locking in the shrink is "
        "the point of the ratchet."
    )


def test_no_function_is_more_complex_than_its_budget():
    """New complexity has to be declared, and declaring it is the moment to
    ask whether the function is describing one thing or three."""
    over = {
        name: value
        for name, value in _complexities().items()
        if value > COMPLEXITY_BUDGETS.get(name, COMPLEXITY_LIMIT)
    }

    assert not over, (
        f"function(s) over budget: {over}. Cognitive complexity counts "
        "NESTING, so pulling a nested branch into a named helper usually "
        "costs more than it saves unless the helper is a real thought. If "
        "the complexity is warranted, add the entry to COMPLEXITY_BUDGETS."
    )


def test_a_simplified_function_lowers_its_budget():
    """The ratchet itself: progress is written down, not left as headroom.

    Also catches the entry for a function that was renamed or deleted -
    an exemption nobody can find is an exemption nobody removes.
    """
    complexities = _complexities()
    drifted = {
        name: (budget, complexities.get(name))
        for name, budget in COMPLEXITY_BUDGETS.items()
        if complexities.get(name) != budget
    }

    assert not drifted, (
        f"COMPLEXITY_BUDGETS out of step (budget, actual; None = gone): "
        f"{drifted}. Set each to the current value, or drop the entry when "
        "the function is gone or back under the limit."
    )


def test_the_measuring_stick_still_measures():
    """Guards the guard: a scorer that returned 0 for everything would make
    every budget above pass. The shape below is the textbook example -
    three levels of nesting, one boolean sequence."""
    tree = ast.parse(
        "def f(items):\n"
        "    for item in items:\n"  # +1
        "        if item and item.ok:\n"  # +2 (nesting 1) +1 (bool seq)
        "            while item.next:\n"  # +3 (nesting 2)
        "                item = item.next\n"
    )

    assert score(tree.body[0]) == 7
