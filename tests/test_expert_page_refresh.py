"""The expert page is read once the portal has the device's current values.

The page the portal serves carries its own copy of the values. The device's
current ones arrive over the next seconds, pulled by a timer the page runs in
a browser, in more than one wave - on one installation the second wave came
with the fourth poll, and a poll in between changed nothing. The scraper read
the first answer, so its readings lagged the device by up to one interval.

The answers below are synthetic: the delta stream's framing and the ids the
scraper looks for, as the portal sends them, with made-up values.
"""

import pytest

from custom_components.wemportal.scraper import WemPortalScraper

MAIN_URL = "https://www.wemportal.com/Web/Default.aspx"
LOGIN_URL = "https://www.wemportal.com/Web/Login.aspx"
VALUES_PANEL = "ctl00_ctl00_rdMain_C_controlExtension_ContentWithoutGridPanel"
TIMER = "ctl00_DeviceContextControl1_timerUpdateData"


def _panel(value):
    return f"""
    <div class="RadPanelBar RadPanelBar_Default rpbSimpleData">
      <table><thead><tr>
        <th class="simpleDataHeaderTextCell"><span>Heat pump</span></th>
      </tr></thead></table>
      <div class="rpTemplate">
        <table class="simpleDataTable"><tbody><tr>
          <td class="simpleDataNameCell"><span>Outside temperature</span></td>
          <td class="simpleDataValueCell"><span>{value} °C</span></td>
        </tr></tbody></table>
      </div>
    </div>"""


def _expert_page(value):
    return (
        "<html><body>"
        '<input type="hidden" name="__VIEWSTATE" id="__VIEWSTATE" value="vs" />'
        '<input type="hidden" name="__EVENTVALIDATION" id="__EVENTVALIDATION" '
        'value="ev0" />'
        '<input type="hidden" name="__ECNPAGEVIEWSTATE" id="__ECNPAGEVIEWSTATE" '
        'value="223###state" />'
        f"{_panel(value)}</body></html>"
    )


def _segment(kind, identifier, content):
    return f"{len(content)}|{kind}|{identifier}|{content}|"


def _delta(value=None, finished=False, validation="ev1"):
    """A timer poll's answer: the values panel (with `value`), the next form
    state, and - once the refresh is done - the timer switched off."""
    parts = [_segment("#", "", "4")]
    if value is not None:
        # A pipe ahead of the values, as the portal's HTML can carry one: the
        # stream is framed by lengths, not by its separator.
        parts.append(_segment("updatePanel", VALUES_PANEL, "<b>|</b>" + _panel(value)))
    parts.append(_segment("hiddenField", "__EVENTVALIDATION", validation))
    if finished:
        parts.append(_segment("dataItemJson", TIMER, "[false,1000]"))
    return "".join(parts)


class _Answer:
    def __init__(self, text, status_code=200, url=MAIN_URL):
        self.text = text
        self.status_code = status_code
        self.url = url


class _Portal:
    """The main page, the expert postback, then one answer per timer poll."""

    def __init__(self, polls):
        self._polls = list(polls)
        self.cookies = {}
        self.timer_posts = []
        self.timeouts = []

    def get(self, *_args, **_kwargs):
        return _Answer(_expert_page("1.0"))

    def post(self, _url, data=None, headers=None, timeout=None, **_kwargs):
        if data.get("__EVENTTARGET") != "ctl00$DeviceContextControl1$timerUpdateData":
            return _Answer(_expert_page("1.0"))
        self.timer_posts.append((dict(data), dict(headers or {})))
        self.timeouts.append(timeout)
        answer = self._polls.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def _scraper(polls, budget=None):
    scraper = WemPortalScraper("user@example.org", "secret", budget=budget)
    scraper.session = _Portal(polls)
    return scraper


def _outside_temperature(scraper):
    readings = scraper.parse_expert_page(scraper._load_expert_page())
    return readings[0]["heat_pump-outside_temperature"].value


def test_the_expert_page_is_read_after_the_second_wave_of_fresh_values():
    """Values changed with the second and with the fourth poll, the third
    changed nothing, and the fourth switched the timer off. The answer to the
    expert postback was read as it came - a value one interval old."""
    scraper = _scraper(
        [
            _Answer(_delta("1.0")),
            _Answer(_delta("2.0")),
            _Answer(_delta("2.0")),
            _Answer(_delta("3.0", finished=True)),
        ]
    )

    assert _outside_temperature(scraper) == 3.0
    assert len(scraper.session.timer_posts) == 4, (
        "polling went on after the portal said the refresh was done"
    )


def test_each_poll_carries_the_form_state_of_the_previous_answer():
    """The portal refuses a postback whose form state is not the latest."""
    scraper = _scraper(
        [
            _Answer(_delta("1.0", validation="ev1")),
            _Answer(_delta("2.0", finished=True, validation="ev2")),
        ]
    )

    _outside_temperature(scraper)

    first, second = (data for data, _ in scraper.session.timer_posts)
    assert first["__EVENTVALIDATION"] == "ev0"
    assert second["__EVENTVALIDATION"] == "ev1"


def test_a_poll_is_sent_the_way_the_page_sends_it():
    """Only the partial answer a browser asks for says when the refresh is
    done; a full page shows the timer as running every time."""
    scraper = _scraper([_Answer(_delta("2.0", finished=True))])

    _outside_temperature(scraper)

    ((data, headers),) = scraper.session.timer_posts
    assert data["__ASYNCPOST"] == "true"
    assert data["ctl00$RSMeControlNetPage"] == (
        "ctl00$ctl00$DeviceContextControl1Panel|"
        "ctl00$DeviceContextControl1$timerUpdateData"
    )
    assert headers["X-MicrosoftAjax"] == "Delta=true"
    # The page's script version, which the browser sends with every postback
    # once its scripts are loaded; the page itself renders the field empty.
    assert data["ctl00_RSMeControlNetPage_TSM"].startswith(";;Telerik.Web.UI")


def test_polling_stops_after_six_polls_with_the_last_values():
    """A refresh that never reports itself done does not hold the scrape."""
    scraper = _scraper([_Answer(_delta(str(n))) for n in range(1, 8)])

    assert _outside_temperature(scraper) == 6.0
    assert len(scraper.session.timer_posts) == 6


def test_a_poll_without_the_values_keeps_the_last_ones():
    scraper = _scraper([_Answer(_delta("2.0")), _Answer(_delta(None, finished=True))])

    assert _outside_temperature(scraper) == 2.0


def test_a_poll_that_fails_in_transit_keeps_the_page_read_so_far():
    """The page from before is what the scrape returned until now: a lost
    poll is no reason to lose it."""
    scraper = _scraper([_Answer(_delta("2.0")), TimeoutError("no answer")])

    assert _outside_temperature(scraper) == 2.0
    assert len(scraper.session.timer_posts) == 2


def test_a_poll_answered_with_an_error_keeps_the_page_read_so_far():
    scraper = _scraper([_Answer(_delta("2.0")), _Answer("oops", status_code=500)])

    assert _outside_temperature(scraper) == 2.0
    assert len(scraper.session.timer_posts) == 2


def test_a_poll_that_lands_on_the_login_page_ends_the_polling():
    """A session that ran out answers every poll with the login page."""
    scraper = _scraper(
        [_Answer(_delta("2.0"))] + [_Answer("<html>login</html>", url=LOGIN_URL)] * 5
    )

    assert _outside_temperature(scraper) == 2.0
    assert len(scraper.session.timer_posts) == 2


def test_a_refusal_during_polling_is_not_swallowed():
    """A 403 is the rate limit speaking; it has to reach the cooldown."""
    from custom_components.wemportal.exceptions import ForbiddenError

    scraper = _scraper([_Answer(_delta("2.0")), _Answer("no", status_code=403)])

    with pytest.raises(ForbiddenError):
        scraper._load_expert_page()


def test_no_poll_is_started_without_the_time_for_it():
    """On a slow portal the polls could spend the rest of the cycle, and the
    deadline would then discard the complete page read before them."""
    scraper = _scraper([_Answer(_delta("2.0"))], budget=lambda: 11.0)

    assert _outside_temperature(scraper) == 1.0
    assert scraper.session.timer_posts == []


def test_a_poll_waits_no_longer_than_a_poll_needs():
    """Answers took well under a second; the scrape's 30 s would let six
    slow polls take three minutes."""
    scraper = _scraper([_Answer(_delta("2.0", finished=True))])

    _outside_temperature(scraper)

    assert scraper.session.timeouts == [10]


def test_polls_are_two_seconds_apart(monkeypatch):
    """As the page itself polls; back to back they would only add load."""
    import custom_components.wemportal.scraper as scraper_module

    pauses = []
    monkeypatch.setattr(scraper_module.time, "sleep", pauses.append)
    scraper = _scraper([_Answer(_delta("2.0")), _Answer(_delta("3.0", finished=True))])

    _outside_temperature(scraper)

    assert pauses == [2, 2]


def test_a_redrawn_panel_without_values_keeps_the_last_ones():
    """A placeholder or an error panel in the values' place is not the page."""
    scraper = _scraper(
        [
            _Answer(_delta("2.0")),
            _Answer(_segment("updatePanel", VALUES_PANEL, "<div>Loading</div>")),
            _Answer(_delta(None, finished=True)),
        ]
    )

    assert _outside_temperature(scraper) == 2.0


def test_a_poll_that_times_out_on_the_rest_of_the_cycle_is_the_deadline():
    """The poll's timeout was what was left of the cycle, so running out of
    it is the cycle stopping itself, not a lost request."""
    from custom_components.wemportal.exceptions import PollDeadlineExceeded

    # Enough for a poll when it starts, nothing left when it has timed out.
    remaining = iter([30.0, 30.0, 13.0, 1.0, 0.0])
    scraper = _scraper([TimeoutError("no answer")], budget=lambda: next(remaining))

    with pytest.raises(PollDeadlineExceeded):
        scraper._load_expert_page()


def test_a_poll_answered_with_a_redirect_ends_the_polling_and_the_session():
    """A session that ran out is redirected inside the delta (HTTP 200), so
    the address alone does not show it."""
    scraper = _scraper(
        [
            _Answer(_delta("2.0")),
            _Answer(_segment("pageRedirect", "", "/Web/Login.aspx")),
        ]
        + [_Answer(_delta("3.0"))] * 4
    )
    scraper.cookie = {"ASP.NET_SessionId": "abc"}

    assert _outside_temperature(scraper) == 2.0
    assert len(scraper.session.timer_posts) == 2
    assert scraper.cookie == {}, "the dead session would be tried again"


def test_a_poll_answered_with_a_server_error_ends_the_polling():
    scraper = _scraper(
        [_Answer(_delta("2.0")), _Answer(_segment("error", "500", "Server error"))]
        + [_Answer(_delta("3.0"))] * 4
    )

    assert _outside_temperature(scraper) == 2.0
    assert len(scraper.session.timer_posts) == 2


def test_a_redrawn_panel_that_reads_as_nothing_keeps_the_last_values():
    """The panel class alone is no proof: an empty skeleton carries it too,
    and replacing the page with it failed the scrape after a fresh login."""
    skeleton = '<div class="RadPanelBar RadPanelBar_Default rpbSimpleData"></div>'
    scraper = _scraper(
        [
            _Answer(_delta("2.0")),
            _Answer(_segment("updatePanel", VALUES_PANEL, skeleton)),
            _Answer(_delta(None, finished=True)),
        ]
    )

    assert _outside_temperature(scraper) == 2.0


def test_a_session_redirected_mid_poll_is_not_handed_back_for_reuse():
    """The scrape hands its session cookies back to the api, which gives
    them to the next scrape; a dead session there costs a wasted try."""
    scraper = _scraper(
        [
            _Answer(_delta("2.0")),
            _Answer(_segment("pageRedirect", "", "/Web/Login.aspx")),
        ]
    )
    scraper.cookie = {"ASP.NET_SessionId": "abc"}

    readings = scraper.scrape()

    assert readings[0]["cookie"] == {}


def test_a_session_that_lands_on_the_login_page_mid_poll_is_not_handed_back():
    scraper = _scraper(
        [_Answer(_delta("2.0")), _Answer("<html>login</html>", url=LOGIN_URL)]
    )
    scraper.cookie = {"ASP.NET_SessionId": "abc"}

    readings = scraper.scrape()

    assert readings[0]["cookie"] == {}
