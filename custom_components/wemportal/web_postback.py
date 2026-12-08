"""The portal's async postbacks: what one sends, and how the answer reads.

A Telerik/MS-Ajax async postback is answered with `<length>|<kind>|<id>|
<content>|` repeated - the panels it redraws, the next form state, the
page's data items - instead of a page. The expert client navigates with
them, and the scraper polls the expert page's refresh timer with them. Kept
apart from the expert client so the scraper can use them without loading it.
"""

from typing import Final, NamedTuple
import logging

_LOGGER = logging.getLogger(__name__)

# Telerik RadAjax async-postback marker. Real async postbacks (module
# select, timer polls, dialog saves) carry this field set to "true" in the
# body AND the X-MicrosoftAjax: Delta=true header. The submenu unlock is
# NOT an async postback - it's a classic full postback ending in a 302
# redirect - so it must omit both.
EXPERT_ASYNCPOST_FIELD: Final = "__ASYNCPOST"

# Extra fields the MAIN PAGE's async postbacks (module select, timer polls)
# need, distinct from the dialog's (see expert_writer). Confirmed via HAR: the
# security-code fix worked with only its 4 essential fields (no need to
# replicate the page's full _ClientState clutter), so the same minimal
# approach is tried here: __ASYNCPOST plus the ScriptManager field and its
# static TSM version blob (identical across module-select and timer-poll
# in the capture, i.e. tied to the page/session, not the specific postback).
EXPERT_PAGE_TSM_FIELD: Final = "ctl00$RSMeControlNetPage"

EXPERT_PAGE_TSM_ID_FIELD: Final = "ctl00_RSMeControlNetPage_TSM"

EXPERT_PAGE_TSM_VALUE: Final = (
    ";;Telerik.Web.UI, Version=2020.1.114.45, Culture=neutral, "
    "PublicKeyToken=121fae78165ba3d4:en-US:40a36146-6362-49db-b4b5-"
    "57ab81f34dac:16e4e7cd:33715776:f7645509:24ee1bba:6d43f6d9:e330518b:"
    "2003d0b8:c128760b:88144a7a:1e771326:c8618e41:1a73651d:333f8d94;"
    "System.Web.Extensions, Version=4.0.0.0, Culture=neutral, "
    "PublicKeyToken=31bf3856ad364e35:en-US:64455737-15dd-482f-b336-"
    "7074c5c53f91:76254418;Telerik.Web.UI, Version=2020.1.114.45, "
    "Culture=neutral, PublicKeyToken=121fae78165ba3d4:en-US:40a36146-6362-"
    "49db-b4b5-57ab81f34dac:f46195d3:854aa0a7:b2e06756:92fe8ea0:fa31b949:"
    "4877f69a:607498fe:4cacbc31:2a8622d7:19620875:874f8ea2:490a9d4e:"
    "bd8f85e4:c172ae1e:9cdfc6e7:e4f8f289:ed16cbdc;"
)

# ScriptManager panel prefix per event target - the value sent is always
# "ctl00$ctl00$<panel>|<event_target>" (confirmed via HAR for both targets).
EXPERT_PAGE_TSM_PANEL_BY_TARGET: Final = {
    "ctl00$rdMain$C$controlExtension$iconMenu$rmMenuLayer": "ctl00$ctl00$rdMain$C$controlExtension$ContentWithoutGridPanel",
    "ctl00$DeviceContextControl1$timerUpdateData": "ctl00$ctl00$DeviceContextControl1Panel",
}

# Timer postback that pulls live values after navigating to a module.
EXPERT_TIMER_TARGET: Final = "ctl00$DeviceContextControl1$timerUpdateData"

WEB_ACCEPT_AJAX: Final = "*/*"

# Accept-Language is identical across every request type (confirmed via
# HAR) and was never sent at all - notable given this project's own prior
# history of portal language-mismatch bugs. Accept differs by request
# shape: navigational requests (page loads, the full submenu postback)
# send the long browser-default value; async/XHR postbacks send "*/*".
WEB_ACCEPT_LANGUAGE: Final = "de-DE,de;q=0.9,en-DE;q=0.8,en;q=0.7,en-US;q=0.6"

# The portal origin, sent on every postback (confirmed via HAR) - both
# full and async postbacks include it. Async postbacks additionally
# include X-Requested-With: XMLHttpRequest, which the ASP.NET AJAX
# infrastructure commonly checks to recognize a legitimate AJAX callback
# rather than a plain form submission. Neither header was being sent
# before, which may explain why the Fachmann permission never actually
# took effect server-side despite every postback being accepted.
WEB_PORTAL_ORIGIN: Final = "https://www.wemportal.com"

# What a poll of the expert page's refresh timer posts on top of the page's
# form state, as the page itself does: only that partial answer says when
# the refresh is done - a full page shows the timer running every time.
TIMER_POLL_FIELDS: Final = {
    "__EVENTTARGET": EXPERT_TIMER_TARGET,
    "__EVENTARGUMENT": "",
    EXPERT_ASYNCPOST_FIELD: "true",
    EXPERT_PAGE_TSM_ID_FIELD: EXPERT_PAGE_TSM_VALUE,
    EXPERT_PAGE_TSM_FIELD: (
        f"{EXPERT_PAGE_TSM_PANEL_BY_TARGET[EXPERT_TIMER_TARGET]}|{EXPERT_TIMER_TARGET}"
    ),
}


# The kind of segment that carries one hidden form field, and how an answer
# is told apart from a full page.
HIDDEN_FIELD_SEGMENT: Final = "hiddenField"
HIDDEN_FIELD_MARKER: Final = f"|{HIDDEN_FIELD_SEGMENT}|"

# Where a timer poll's answer carries the expert page's values, and the timer
# whose data item turns to [false, ...] once the portal's refresh is done.
VALUES_PANEL_ID: Final = "ctl00_ctl00_rdMain_C_controlExtension_ContentWithoutGridPanel"
TIMER_CLIENT_ID: Final = "ctl00_DeviceContextControl1_timerUpdateData"
TIMER_STOPPED_PREFIX: Final = "[false"
# The class of the panels the values sit in. A redraw without them - a
# placeholder, an error panel - is not the values.
DATA_PANEL_CLASS: Final = "rpbSimpleData"

# The segments an answer carries instead of the page when the session ran
# out (a redirect, to the login) or the server failed.
REDIRECT_SEGMENT: Final = "pageRedirect"
ERROR_SEGMENT: Final = "error"

# Above it a character takes two UTF-16 units, the unit the lengths count.
LAST_SINGLE_UNIT_CHARACTER: Final = 0xFFFF


class TimerPoll(NamedTuple):
    """What one poll of the expert page's refresh timer answered."""

    # The form state for the next poll.
    form: dict[str, str]
    # The values panel, "" if the answer did not redraw it with values.
    values: str
    # The portal says its refresh is done.
    done: bool
    # The answer is a redirect - the session ran out - or a server error.
    redirected: bool
    failed: bool


def delta_segments(content: str) -> list[tuple[str, str, str]]:
    """(kind, id, content) of each segment of an async postback's answer.

    Read by the length, not by the separator: a segment's HTML can carry the
    separator itself. The length counts UTF-16 units, as a JavaScript string
    does. A stream that stops making sense - a segment shorter than it says,
    or not closed by the separator - ends the list there.
    """
    segments = []
    position = 0
    while position < len(content):
        head = content[position:].split("|", 3)
        if len(head) < 4 or not head[0].isdigit():
            break
        length, kind, identifier = int(head[0]), head[1], head[2]
        start = position + len(head[0]) + len(kind) + len(identifier) + 3
        end = _after_units(content, start, length)
        if end is None or content[end : end + 1] != "|":
            break
        segments.append((kind, identifier, content[start:end]))
        position = end + 1
    return segments


def _after_units(content: str, start: int, units: int) -> int | None:
    """The index `units` UTF-16 units after `start`, or None if the content
    ends first or a character straddles the end."""
    position = start
    while units > 0 and position < len(content):
        units -= 2 if ord(content[position]) > LAST_SINGLE_UNIT_CHARACTER else 1
        position += 1
    if units != 0:
        return None
    return position


def read_timer_poll(content: str) -> TimerPoll:
    """What one poll of the expert page's refresh timer answered."""
    segments = delta_segments(content)
    kinds = {kind for kind, _, _ in segments}
    by_id = {identifier: segment for _, identifier, segment in segments}
    return TimerPoll(
        form={
            identifier: segment
            for kind, identifier, segment in segments
            if kind == HIDDEN_FIELD_SEGMENT
        },
        values=_with_data_panels(by_id.get(VALUES_PANEL_ID, "")),
        done=by_id.get(TIMER_CLIENT_ID, "").startswith(TIMER_STOPPED_PREFIX),
        redirected=REDIRECT_SEGMENT in kinds,
        failed=ERROR_SEGMENT in kinds,
    )


def _with_data_panels(panel: str) -> str:
    """The redrawn values panel, or "" if it carries no data panels."""
    if DATA_PANEL_CLASS not in panel:
        return ""
    return panel


def hidden_fields(content: str) -> dict[str, str]:
    """Extract hidden fields (VIEWSTATE, EVENTVALIDATION, ...).

    Handles both response shapes:
    - a normal HTML page (input[type=hidden]), and
    - a Telerik/MS-Ajax async-postback delta response, which is NOT
      HTML but a pipe-delimited stream containing e.g.
      `...|hiddenField|__VIEWSTATE|<value>|...`. A plain HTML parser
      finds nothing there, which would silently forward an empty
      VIEWSTATE and break the navigation chain.
    """
    fields = {}
    if HIDDEN_FIELD_MARKER in content:
        fields = {
            identifier: value
            for kind, identifier, value in delta_segments(content)
            if kind == HIDDEN_FIELD_SEGMENT
        }
        if fields:
            return fields
    try:
        from lxml import html

        tree = html.fromstring(content)
        for hidden_input in tree.xpath("//input[@type='hidden']"):
            name = hidden_input.get("name")
            if name:
                fields[name] = hidden_input.get("value", "")
    except Exception as exc:  # noqa: BLE001
        # Malformed/unparseable response: return whatever was collected
        # so the caller degrades gracefully instead of crashing. Logged
        # so a parsing regression (e.g. a portal format change) is visible.
        _LOGGER.debug("Could not parse hidden fields from response: %s", exc)
    return fields


def ajax_headers(referer: str) -> dict[str, str]:
    """The headers a Telerik async postback is answered with a delta for.

    Every async postback sends the same six, differing in the referer alone.
    Without the first two the portal replies with a whole page instead of the
    delta the parser expects, so they belong together rather than next to
    whichever request happens to need them.

    Navigation requests deliberately send a SMALLER set - no postback headers
    and expert_writer.WEB_ACCEPT_NAV - because they do want a whole page back.
    """
    return {
        "X-MicrosoftAjax": "Delta=true",
        "Referer": referer,
        "Origin": WEB_PORTAL_ORIGIN,
        "X-Requested-With": "XMLHttpRequest",
        "Accept": WEB_ACCEPT_AJAX,
        "Accept-Language": WEB_ACCEPT_LANGUAGE,
    }
