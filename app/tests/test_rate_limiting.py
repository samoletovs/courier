"""Tests for send and feedback endpoint rate limiting."""

import os
import sys
from unittest.mock import MagicMock, patch

import azure.functions as func
from azure.core.exceptions import ResourceModifiedError, ResourceNotFoundError

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import function_app  # noqa: E402


def _send_request(function_key: str) -> func.HttpRequest:
    return func.HttpRequest(
        method="POST",
        url="http://localhost/api/send",
        params={"code": function_key},
        body=b"not-json",
    )


def test_send_returns_429_after_rate_limit(monkeypatch):
    monkeypatch.setattr(function_app, "SEND_RATE_LIMIT", 2)

    with patch.dict(os.environ, {"AzureWebJobsStorage__accountName": "", "AzureWebJobsStorage": ""}), patch(
        "function_app.time.monotonic", return_value=100
    ):
        assert function_app.send(_send_request("caller-key")).status_code == 400
        assert function_app.send(_send_request("caller-key")).status_code == 400
        response = function_app.send(_send_request("caller-key"))

    assert response.status_code == 429
    assert response.headers["Retry-After"] == "60"


def test_send_rate_limit_is_scoped_to_function_key(monkeypatch):
    monkeypatch.setattr(function_app, "SEND_RATE_LIMIT", 1)

    with patch.dict(os.environ, {"AzureWebJobsStorage__accountName": "", "AzureWebJobsStorage": ""}), patch(
        "function_app.time.monotonic", return_value=100
    ):
        assert function_app.send(_send_request("first-key")).status_code == 400
        assert function_app.send(_send_request("second-key")).status_code == 400
        assert function_app.send(_send_request("first-key")).status_code == 429


def test_send_rejects_function_key_in_multiple_locations():
    request = func.HttpRequest(
        method="POST",
        url="http://localhost/api/send",
        params={"code": "query-key"},
        headers={"x-functions-key": "header-key"},
        body=b"not-json",
    )

    response = function_app.send(request)

    assert response.status_code == 400


def test_shared_rate_limit_retries_after_concurrent_blob_update(monkeypatch):
    monkeypatch.setattr(function_app, "SEND_RATE_LIMIT", 2)
    state = {"value": None, "etag": None, "conflict": False}
    blob = MagicMock()

    def download_blob():
        if state["value"] is None:
            raise ResourceNotFoundError("missing")
        downloader = MagicMock()
        downloader.properties = {"etag": state["etag"]}
        downloader.readall.return_value = state["value"]
        return downloader

    def upload_blob(data, overwrite, **kwargs):
        if not overwrite and state["value"] is not None:
            raise ResourceModifiedError("already created")
        if overwrite and state["conflict"]:
            state["conflict"] = False
            state["value"] = b'{"timestamps":[100.1,100.1]}'
            state["etag"] = '"2"'
            raise ResourceModifiedError("concurrent update")
        if overwrite:
            assert kwargs["etag"] == state["etag"]
        state["value"] = data.encode("utf-8") if isinstance(data, str) else data
        state["etag"] = '"1"' if state["etag"] is None else '"2"'

    blob.download_blob.side_effect = download_blob
    blob.upload_blob.side_effect = upload_blob
    container = MagicMock()
    service = MagicMock()
    service.get_container_client.return_value = container
    service.get_blob_client.return_value = blob

    with patch.dict(os.environ, {"AzureWebJobsStorage__accountName": "stcouriertest"}), patch(
        "function_app._blob_service", return_value=service
    ), patch("function_app.time.time", return_value=100.1):
        assert function_app.send(_send_request("caller-key")).status_code == 400
        state["conflict"] = True
        response = function_app.send(_send_request("caller-key"))

    assert response.status_code == 429
    blob.upload_blob.assert_called()

NO_STORAGE_ENV = {"AzureWebJobsStorage__accountName": "", "AzureWebJobsStorage": ""}
FEEDBACK_PARAMS = {"p": "dispatch", "v": "up", "u": "https://newsletter.example.com/issue/42"}


def _feedback_request(headers: dict) -> func.HttpRequest:
    return func.HttpRequest(
        method="GET",
        url="http://localhost/api/feedback",
        params=FEEDBACK_PARAMS,
        headers=headers,
        body=b"",
    )


def test_feedback_allows_ten_votes_per_minute_then_returns_429():
    with patch.dict(os.environ, NO_STORAGE_ENV), patch("function_app._append_feedback") as append, patch(
        "function_app.time.monotonic", return_value=100
    ):
        statuses = [function_app.feedback(_feedback_request({"x-client-ip": "203.0.113.7"})).status_code for _ in range(10)]
        response = function_app.feedback(_feedback_request({"x-client-ip": "203.0.113.7"}))

    assert statuses == [200] * 10
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "60"
    assert append.call_count == 10

    with patch.dict(os.environ, NO_STORAGE_ENV), patch("function_app._append_feedback"), patch(
        "function_app.time.monotonic", return_value=160.5
    ):
        assert function_app.feedback(_feedback_request({"x-client-ip": "203.0.113.7"})).status_code == 200


def test_feedback_rate_limit_is_scoped_to_client_ip():
    with patch.dict(os.environ, NO_STORAGE_ENV), patch("function_app._append_feedback"), patch(
        "function_app.time.monotonic", return_value=100
    ):
        for _ in range(10):
            function_app.feedback(_feedback_request({"x-client-ip": "203.0.113.7"}))
        limited = function_app.feedback(_feedback_request({"x-client-ip": "203.0.113.7"}))
        other_client = function_app.feedback(_feedback_request({"x-client-ip": "198.51.100.20"}))

    assert limited.status_code == 429
    assert other_client.status_code == 200


def test_feedback_rate_limit_ignores_client_supplied_forwarded_for_entries():
    with patch.dict(os.environ, NO_STORAGE_ENV), patch("function_app._append_feedback"), patch(
        "function_app.time.monotonic", return_value=100
    ):
        responses = [
            function_app.feedback(_feedback_request({"x-forwarded-for": f"192.0.2.{attempt}, 203.0.113.7:5{attempt:04d}"}))
            for attempt in range(11)
        ]

    assert [response.status_code for response in responses] == [200] * 10 + [429]


def test_shared_feedback_rate_limit_does_not_store_raw_client_ip():
    blob = MagicMock()
    blob.download_blob.side_effect = ResourceNotFoundError("missing")
    service = MagicMock()
    service.get_blob_client.return_value = blob

    with patch.dict(os.environ, {"AzureWebJobsStorage__accountName": "stcouriertest"}), patch(
        "function_app._blob_service", return_value=service
    ), patch("function_app._append_feedback"), patch("function_app.time.time", return_value=100.0):
        response = function_app.feedback(_feedback_request({"x-client-ip": "203.0.113.7"}))

    assert response.status_code == 200
    container, blob_name = service.get_blob_client.call_args.args
    assert container == "rate-limits"
    assert blob_name.startswith("feedback-")
    assert "203.0.113.7" not in blob_name
    blob.upload_blob.assert_called_once()


def test_feedback_fails_closed_when_rate_limiter_is_unavailable():
    with patch.dict(os.environ, {"AzureWebJobsStorage__accountName": "stcouriertest"}), patch(
        "function_app._blob_service", side_effect=RuntimeError("storage unavailable")
    ), patch("function_app._append_feedback") as append:
        response = function_app.feedback(_feedback_request({"x-client-ip": "203.0.113.7"}))

    assert response.status_code == 503
    append.assert_not_called()
