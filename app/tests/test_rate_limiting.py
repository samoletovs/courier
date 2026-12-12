"""Tests for send and feedback endpoint rate limiting."""

import hashlib
import json
import os
import sys
from unittest.mock import MagicMock, patch

import azure.functions as func
from azure.core.exceptions import ResourceExistsError, ResourceModifiedError, ResourceNotFoundError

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
SHARED_STORAGE_ENV = {"AzureWebJobsStorage__accountName": "stcouriertest", "FEEDBACK_RATE_LIMIT_KEY": "feedback-test-key"}
FEEDBACK_PARAMS = {"p": "dispatch", "v": "up", "u": "https://newsletter.example.com/issue/42"}
CLIENT_IP = "203.0.113.7"
# 23.46 seconds into the fixed window that starts at 1_700_000_100.
VOTE_TIME = 1_700_000_123.456789


def _feedback_request(headers: dict) -> func.HttpRequest:
    return func.HttpRequest(
        method="GET",
        url="http://localhost/api/feedback",
        params=FEEDBACK_PARAMS,
        headers=headers,
        body=b"",
    )


def _vote(client_ip: str = CLIENT_IP) -> int:
    return function_app.feedback(_feedback_request({"x-client-ip": client_ip})).status_code


class FakeRateLimitStore:
    """Blob Storage stand-in with the create-only and If-Match semantics the limiter relies on."""

    def __init__(self):
        self.blobs: dict[str, tuple[bytes, str]] = {}
        self.service = MagicMock()
        self.service.get_blob_client.side_effect = self._blob_client

    def _blob_client(self, container: str, name: str):
        assert container == "rate-limits"
        blob = MagicMock()

        def download_blob():
            if name not in self.blobs:
                raise ResourceNotFoundError("missing")
            data, etag = self.blobs[name]
            downloader = MagicMock()
            downloader.properties = {"etag": etag}
            downloader.readall.return_value = data
            return downloader

        def upload_blob(data, overwrite, **kwargs):
            current = self.blobs.get(name)
            if not overwrite and current is not None:
                raise ResourceExistsError("exists")
            if overwrite and (current is None or kwargs.get("etag") != current[1]):
                raise ResourceModifiedError("changed")
            version = 1 if current is None else int(current[1].strip('"')) + 1
            self.blobs[name] = (data.encode("utf-8") if isinstance(data, str) else data, f'"{version}"')

        blob.download_blob.side_effect = download_blob
        blob.upload_blob.side_effect = upload_blob
        return blob


def test_feedback_allows_ten_votes_per_minute_then_returns_429():
    with patch.dict(os.environ, NO_STORAGE_ENV), patch("function_app._append_feedback") as append:
        with patch("function_app.time.time", return_value=120.0):
            statuses = [_vote() for _ in range(10)]
        with patch("function_app.time.time", return_value=150.0):
            response = function_app.feedback(_feedback_request({"x-client-ip": CLIENT_IP}))
        with patch("function_app.time.time", return_value=180.0):
            next_window = _vote()

    assert statuses == [200] * 10
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "30"
    assert next_window == 200
    assert append.call_count == 11


def test_feedback_rate_limit_is_scoped_to_client_ip():
    with patch.dict(os.environ, NO_STORAGE_ENV), patch("function_app._append_feedback"), patch(
        "function_app.time.time", return_value=120.0
    ):
        for _ in range(10):
            _vote()
        limited = _vote()
        other_client = _vote("198.51.100.20")

    assert limited == 429
    assert other_client == 200


def test_feedback_rate_limit_ignores_client_supplied_forwarded_for_entries():
    with patch.dict(os.environ, NO_STORAGE_ENV), patch("function_app._append_feedback"), patch(
        "function_app.time.time", return_value=120.0
    ):
        responses = [
            function_app.feedback(_feedback_request({"x-forwarded-for": f"192.0.2.{attempt}, {CLIENT_IP}:5{attempt:04d}"}))
            for attempt in range(11)
        ]

    assert [response.status_code for response in responses] == [200] * 10 + [429]


def test_shared_feedback_limit_counts_fixed_windows_with_accurate_retry_after():
    store = FakeRateLimitStore()

    with patch.dict(os.environ, SHARED_STORAGE_ENV), patch(
        "function_app._blob_service", return_value=store.service
    ), patch("function_app._append_feedback") as append:
        with patch("function_app.time.time", return_value=VOTE_TIME):
            statuses = [_vote() for _ in range(10)]
            response = function_app.feedback(_feedback_request({"x-client-ip": CLIENT_IP}))
        with patch("function_app.time.time", return_value=1_700_000_160.0):
            next_window = _vote()

    assert statuses == [200] * 10
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "37"
    assert next_window == 200
    assert append.call_count == 11


def test_shared_feedback_bucket_stores_no_ip_unkeyed_hash_or_vote_time(caplog):
    store = FakeRateLimitStore()
    caplog.set_level("DEBUG")

    with patch.dict(os.environ, SHARED_STORAGE_ENV), patch(
        "function_app._blob_service", return_value=store.service
    ), patch("function_app._append_feedback"), patch("function_app.time.time", return_value=VOTE_TIME):
        assert _vote() == 200
        assert _vote() == 200

    [(blob_name, (data, _))] = store.blobs.items()
    stored = blob_name + "\n" + data.decode("utf-8")
    assert blob_name.startswith("feedback-")
    assert CLIENT_IP not in stored
    assert hashlib.sha256(CLIENT_IP.encode("utf-8")).hexdigest() not in stored
    # Neither the vote time nor its whole second may be stored; the ledger row records it.
    assert str(int(VOTE_TIME)) not in stored
    assert all(isinstance(value, int) for value in json.loads(data).values())
    assert SHARED_STORAGE_ENV["FEEDBACK_RATE_LIMIT_KEY"] not in caplog.text


def test_feedback_bucket_name_is_keyed_and_shared_across_instances(monkeypatch):
    def bucket_name(env: dict) -> str:
        store = FakeRateLimitStore()
        with patch.dict(os.environ, {**SHARED_STORAGE_ENV, **env}), patch(
            "function_app._blob_service", return_value=store.service
        ), patch("function_app._append_feedback"), patch("function_app.time.time", return_value=VOTE_TIME):
            assert _vote() == 200
        [name] = store.blobs
        return name

    assert bucket_name({"FEEDBACK_RATE_LIMIT_KEY": "first-key"}) != bucket_name({"FEEDBACK_RATE_LIMIT_KEY": "second-key"})

    # Without the optional setting, production derives the key from its existing App Insights
    # setting, so every instance must pick the same bucket even though process keys differ.
    fallback = {"FEEDBACK_RATE_LIMIT_KEY": "", "APPLICATIONINSIGHTS_CONNECTION_STRING": "InstrumentationKey=test"}
    first_instance = bucket_name(fallback)
    monkeypatch.setattr(function_app, "_PROCESS_FEEDBACK_RATE_LIMIT_KEY", b"another-instance", raising=False)
    assert bucket_name(fallback) == first_instance
    assert bucket_name({**fallback, "APPLICATIONINSIGHTS_CONNECTION_STRING": "InstrumentationKey=other"}) != first_instance


def test_feedback_fails_closed_when_rate_limiter_is_unavailable():
    with patch.dict(os.environ, SHARED_STORAGE_ENV), patch(
        "function_app._blob_service", side_effect=RuntimeError("storage unavailable")
    ), patch("function_app._append_feedback") as append:
        response = function_app.feedback(_feedback_request({"x-client-ip": CLIENT_IP}))

    assert response.status_code == 503
    append.assert_not_called()
