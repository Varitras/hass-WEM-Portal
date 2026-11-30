"""CI test suite for the wemportal integration.

Runs against real Home Assistant via its test plugin (see ha_helpers.py)
on GitHub Actions (see .github/workflows/test.yaml). Unlike the local-only
suite, these tests import the integration directly and rely on Home
Assistant actually being installed.

Runs before conftest.py imports the integration, which is why the
deprecation check starts listening here: a deprecated constant is reported
the moment a module imports it, during collection (tests/deprecations.py).
"""

import logging

from .deprecations import REPORTS

logging.getLogger().addHandler(REPORTS)
