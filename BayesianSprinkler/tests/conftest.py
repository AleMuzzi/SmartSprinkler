"""Shared guards for the whole test suite.

``TEST_CONFIG`` keeps the production ESP URL, so any code path that re-reads
``GET /status`` would otherwise put a real request on the LAN from a test run.
The grow-light status path now does exactly that (it must report the physical
relay, not a stale snapshot), so the refresh helper is stubbed out here for
every test; its logic is exercised directly in ``test_lighting.py`` against
the real function with a mocked ``ESP32Client``.
"""

from unittest.mock import patch

import pytest


@pytest.fixture(autouse=True)
def no_live_esp_refresh():
    """Never let a test poll the real device for its status."""
    with patch("bayesian_sprinkler.api._refresh_esp_status") as refresh:
        yield refresh
