import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import function_app  # noqa: E402


@pytest.fixture(autouse=True)
def clear_rate_limit_state():
    """The in-memory rate limiter is module state; keep each test's requests separate."""
    with function_app._rate_limit_lock:
        function_app._rate_limit_requests.clear()
    yield
    with function_app._rate_limit_lock:
        function_app._rate_limit_requests.clear()