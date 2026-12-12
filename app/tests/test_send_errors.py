"""Send failures must not leak ACS exception or error details to callers or logs."""

import json
import logging
import os
import sys
from unittest.mock import MagicMock, patch

import azure.functions as func
import pytest
from azure.core.exceptions import HttpResponseError

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import function_app  # noqa: E402

SENTINEL = "sentinel-private-value"
SEND_ENV = {
    "ALLOWED_RECIPIENTS": "allowed@example.com",
    "ACS_ENDPOINT": "https://example.communication.azure.com",
    "SENDER_ADDRESS": "sender@example.com",
    "AzureWebJobsStorage__accountName": "",
    "AzureWebJobsStorage": "",
}


def _send_request() -> func.HttpRequest:
    return func.HttpRequest(
        method="POST",
        url="http://localhost/api/send",
        body=b'{"to":"allowed@example.com","subject":"Test","text":"Body"}',
    )


def _send_with_client(email_client: MagicMock, caplog) -> func.HttpResponse:
    caplog.set_level(logging.INFO)
    with patch.dict(os.environ, SEND_ENV), patch(
        "function_app._send_rate_limit_retry_after", return_value=None
    ), patch("function_app.EmailClient", return_value=email_client), patch("function_app.DefaultAzureCredential"):
        return function_app.send(_send_request())


def _acs_error() -> HttpResponseError:
    return HttpResponseError(message=f"Recipient allowed@example.com rejected: {SENTINEL}")


@pytest.mark.parametrize("failing_call", ["begin_send", "result"])
def test_acs_exception_returns_generic_502_without_details(failing_call, caplog):
    email_client = MagicMock()
    if failing_call == "begin_send":
        email_client.begin_send.side_effect = _acs_error()
    else:
        email_client.begin_send.return_value.result.side_effect = _acs_error()

    response = _send_with_client(email_client, caplog)

    assert response.status_code == 502
    body = response.get_body().decode("utf-8")
    assert SENTINEL not in body
    assert "allowed@example.com" not in body
    assert "HttpResponseError" not in body
    payload = json.loads(body)
    assert payload["error"] == "send failed"
    assert set(payload) == {"error", "requestId"}
    assert payload["requestId"] in caplog.text
    assert "HttpResponseError" in caplog.text
    assert SENTINEL not in caplog.text
    assert "allowed@example.com" not in caplog.text


def test_failed_terminal_status_returns_operation_id_without_acs_error_detail(caplog):
    email_client = MagicMock()
    email_client.begin_send.return_value.result.return_value = {
        "status": "Failed",
        "id": "operation-123",
        "error": {"code": "EmailDroppedAllRecipientsSuppressed", "message": f"allowed@example.com {SENTINEL}"},
    }

    response = _send_with_client(email_client, caplog)

    assert response.status_code == 502
    body = response.get_body().decode("utf-8")
    assert SENTINEL not in body
    assert "allowed@example.com" not in body
    assert json.loads(body) == {"error": "send failed", "status": "Failed", "id": "operation-123"}
    assert "operation-123" in caplog.text
    assert "EmailDroppedAllRecipientsSuppressed" in caplog.text
    assert SENTINEL not in caplog.text
    assert "allowed@example.com" not in caplog.text
