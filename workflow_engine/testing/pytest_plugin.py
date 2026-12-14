"""Pytest fixtures for testing workflows (API-01).

Enable in the host application's conftest.py:

    pytest_plugins = ["workflow_engine.testing.pytest_plugin"]

Then:

    def test_approval(wf_engine, wf_clock):
        wf_engine.deploy(my_definition)
        ...
        wf_clock.advance(days=7)
"""

from __future__ import annotations

import pytest

from workflow_engine.testing import FakeClock, in_memory_engine


@pytest.fixture
def wf_clock():
    """A clock that only a test moves (TIM-11)."""
    return FakeClock()


@pytest.fixture
def wf_engine(wf_clock):
    """An in-memory engine sharing the test's clock."""
    engine = in_memory_engine(clock=wf_clock)
    yield engine
    engine.close()
