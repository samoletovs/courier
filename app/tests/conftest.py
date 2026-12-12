import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import function_app  # noqa: E402


def _clear_rate_limit_state():
    with function_app._send_rate_limit_lock:
        function_app._send_rate_limit_requests.clear()
    with function_app._feedback_rate_limit_lock:
        function_app._feedback_rate_limit_counts.clear()


@pytest.fixture(autouse=True)
def clear_rate_limit_state():
    """The in-memory rate limiters are module state; keep each test's requests separate."""
    _clear_rate_limit_state()
    yield
    _clear_rate_limit_state()