"""The portal's async postbacks: what one sends, and how the answer reads.

A Telerik/MS-Ajax async postback is answered with `<length>|<kind>|<id>|
<content>|` repeated - the panels it redraws, the next form state, the
page's data items - instead of a page. The expert client navigates with
them, and the scraper polls the expert page's refresh timer with them. Kept
apart from the expert client so the scraper can use them without loading it.
"""

from typing import Final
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


def delta_segments(content: str) -> list[tuple[str, str, str]]:
    """(kind, id, content) of each segment of an async postback's answer.

    Read by the length, not by the separator: a segment's HTML can carry the
    separator itself. A stream that stops making sense ends the list there.
    """
    segments = []
    position = 0
    while position < len(content):
        head = content[position:].split("|", 3)
        if len(head) < 4 or not head[0].isdigit():
            break
        length, kind, identifier = int(head[0]), head[1], head[2]
        start = position + len(head[0]) + len(kind) + len(identifier) + 3
        segments.append((kind, identifier, content[start : start + length]))
        position = start + length + 1
    return segments


def read_timer_poll(content: str) -> tuple[dict[str, str], str, bool]:
    """What one poll of the expert page's refresh timer answered.

    The form state for the next poll, the values panel ("" if the answer did
    not redraw it), and whether the portal says its refresh is done.
    """
    fields = {}
    values = ""
    done = False
    for kind, identifier, segment in delta_segments(content):
        if kind == HIDDEN_FIELD_SEGMENT:
            fields[identifier] = segment
        elif identifier == VALUES_PANEL_ID:
            values = segment
        elif identifier == TIMER_CLIENT_ID:
            done = segment.startswith(TIMER_STOPPED_PREFIX)
    return fields, values, done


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
