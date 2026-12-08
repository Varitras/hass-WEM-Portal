"""How an async postback's answer is read.

The answer is `<length>|<kind>|<id>|<content>|` repeated. ASP.NET writes the
length in UTF-16 units - what a JavaScript string counts - so a character
outside the Basic Multilingual Plane counts twice there and once in Python.
Read by Python's count, one emoji ahead shifted everything after it: the
form state, the timer and the values were lost. A stream the reader cannot
frame ends where it stops making sense, rather than handing on a piece.
"""

from custom_components.wemportal.web_postback import hidden_fields, read_timer_poll

VALUES_PANEL = "ctl00_ctl00_rdMain_C_controlExtension_ContentWithoutGridPanel"
TIMER = "ctl00_DeviceContextControl1_timerUpdateData"


def _segment(kind, identifier, content):
    units = len(content.encode("utf-16-le")) // 2
    return f"{units}|{kind}|{identifier}|{content}|"


EMOJI_PANEL = _segment(
    "updatePanel", "ctl00_ctl00_DeviceContextControl1Panel", "Home 🏠"
)


def test_a_character_counted_twice_by_the_portal_does_not_shift_the_form_state():
    """The expert client navigates on these fields, and the reader it used
    before - which split at the separator - found them."""
    answer = EMOJI_PANEL + _segment("hiddenField", "__VIEWSTATE", "abc")

    assert hidden_fields(answer) == {"__VIEWSTATE": "abc"}


def test_a_character_counted_twice_by_the_portal_does_not_shift_the_values():
    answer = (
        EMOJI_PANEL
        + _segment(
            "updatePanel", VALUES_PANEL, '<div class="rpbSimpleData">values</div>'
        )
        + _segment("dataItemJson", TIMER, "[false,1000]")
    )

    poll = read_timer_poll(answer)

    assert poll.values == '<div class="rpbSimpleData">values</div>'
    assert poll.done


def test_a_segment_shorter_than_announced_is_not_handed_on():
    """A piece of the values panel would replace the complete page."""
    answer = _segment("hiddenField", "__VIEWSTATE", "abc") + (
        f"5000|updatePanel|{VALUES_PANEL}|<div>val"
    )

    poll = read_timer_poll(answer)

    assert poll.values == ""
    assert poll.form == {"__VIEWSTATE": "abc"}


def test_an_answer_that_redirects_ends_the_polling():
    """A session that ran out is answered with a redirect inside the delta,
    not with the login page's address."""
    poll = read_timer_poll(_segment("pageRedirect", "", "/Web/Login.aspx"))

    assert poll.redirected
    assert not poll.done


def test_an_answer_that_reports_an_error_ends_the_polling():
    poll = read_timer_poll(_segment("error", "500", "Server error"))

    assert poll.failed


def test_a_length_that_ends_inside_a_character_is_no_boundary():
    """Half of a character counted twice cannot be where a segment ends."""
    assert hidden_fields("1|hiddenField|__VIEWSTATE|🏠|") == {}


def test_a_segment_not_closed_where_its_length_ends_is_not_handed_on():
    """A length one short would hand on the value without its last character."""
    assert hidden_fields("2|hiddenField|__VIEWSTATE|abc|") == {}
