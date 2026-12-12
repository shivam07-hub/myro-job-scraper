"""Make the flat scraper modules importable from tests/.

The providers and top-level modules use flat imports (`from schema import ...`,
`import providers.zwayam`), which assume the scraper/ directory is on sys.path.
With the tests now in scraper/tests/, add the parent (scraper/) so those imports
resolve no matter where pytest is invoked from.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest


@pytest.fixture(autouse=True)
def _keep_reports_out_of_real_logs(tmp_path, monkeypatch):
    # Test reports in the real logs/ look like production runs; a fixture
    # report dated 2026_08_07 was misread as a crashed poll in 2026-09.
    monkeypatch.setattr("source_matching_facts.LOG_DIR", tmp_path / "logs")


@pytest.fixture(autouse=True)
def _no_description_cache_from_real_runs(monkeypatch):
    # Providers reuse descriptions from the last complete run folder; tests
    # must not depend on whatever run folders exist on this machine.
    monkeypatch.setattr("config.DESCRIPTION_REUSE", False)


@pytest.fixture(autouse=True)
def _no_waiting_between_workday_reads(monkeypatch):
    # Real runs pace detail reads seconds apart; tests must not sleep.
    monkeypatch.setattr("config.WORKDAY_JD_READ_INTERVAL", 0.0)
    monkeypatch.setattr("providers.workday._RATE_LIMIT_WAITS", (0.0, 0.0))


@pytest.fixture(autouse=True)
def _network_is_up(monkeypatch):
    # main.run checks DNS before each company; tests must not touch the network.
    monkeypatch.setattr("network_guard.network_available", lambda *a, **k: True)
