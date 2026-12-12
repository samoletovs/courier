"""courier — shared NauroLabs email + lightweight feedback service.

POST /api/send            (function-key auth) — send email via ACS.
GET  /api/feedback        (anonymous)         — record a 👍/👎 vote from an email link.
GET  /api/feedback/export (function-key auth) — read a project's votes back (JSONL).

Email sends go through Azure Communication Services using a user-assigned managed
identity, gated by a recipient allowlist so it can never be an open relay. Feedback
votes are appended to a per-project append-blob in the Function's storage account
(same managed identity, Storage Blob Data Owner) — no separate database.
"""

import hashlib
import hmac
import ipaddress
import json
import logging
import math
import os
import re
import secrets
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from typing import Protocol
from urllib.parse import urlsplit

import azure.functions as func
from azure.communication.email import EmailClient
from azure.core import MatchConditions
from azure.core.exceptions import ResourceExistsError, ResourceModifiedError, ResourceNotFoundError
from azure.identity import DefaultAzureCredential
from azure.storage.blob import BlobServiceClient

app = func.FunctionApp()

MAX_BODY_BYTES = 256 * 1024  # cap payload size (HTML newsletters are small)
MAX_ADDRESS_LENGTH = 320  # RFC 5321 max email address length
SEND_RATE_LIMIT = 10
SEND_RATE_WINDOW_SECONDS = 60
SEND_RATE_LIMIT_CONTAINER = "rate-limits"
MAX_SEND_RATE_LIMIT_UPDATE_ATTEMPTS = 3
_send_rate_limit_lock = threading.Lock()
_send_rate_limit_requests: dict[str, deque[float]] = {}
# Feedback votes are counted per fixed window: stored state holds a count, never a vote time.
FEEDBACK_RATE_LIMIT = 10
FEEDBACK_RATE_WINDOW_SECONDS = 60
FEEDBACK_RATE_LIMIT_CONTAINER = "rate-limits"  # shared with send; storage lifecycle deletes feedback-* after a day
MAX_FEEDBACK_RATE_LIMIT_UPDATE_ATTEMPTS = 3
FEEDBACK_RATE_LIMIT_KEY_LABEL = b"courier/feedback-rate-limit/v1"
_PROCESS_FEEDBACK_RATE_LIMIT_KEY = secrets.token_bytes(32)
_feedback_rate_limit_lock = threading.Lock()
_feedback_rate_limit_counts: dict[str, tuple[int, int]] = {}

# --- Feedback ledger (append-blob per project) ------------------------------
FEEDBACK_CONTAINER = "feedback"
_FEEDBACK_VERDICTS = ("up", "down")
_PROJECT_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
MAX_FEEDBACK_URL = 2048
ALLOWLIST_CONTAINER = "config"
ALLOWLIST_BLOB = "recipients.json"
MAX_RECIPIENT_REQUEST_BYTES = 4096
MAX_ALLOWLIST_UPDATE_ATTEMPTS = 3
_DOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$")


def _parse_allowlist(raw_allowlist: str) -> list[str]:
    return [a.strip().lower() for a in raw_allowlist.split(",") if a.strip()]


class RecipientManager(Protocol):
    """Recipient allowlist interface used by send flows."""

    def allowlist_entries(self) -> list[str]:
        """Return normalized allowlist entries."""

    def has_entries(self) -> bool:
        """Return True when allowlist contains at least one entry."""

    def is_allowed(self, address: str) -> bool:
        """Return True when a recipient address is allowed."""


class EnvRecipientManager:
    """Recipient manager backed by ALLOWED_RECIPIENTS."""

    def __init__(self, raw_allowlist: str):
        self._allow = _parse_allowlist(raw_allowlist)

    @classmethod
    def from_env(cls) -> "EnvRecipientManager":
        return cls(os.environ.get("ALLOWED_RECIPIENTS", ""))

    def has_entries(self) -> bool:
        return bool(self._allow)

    def allowlist_entries(self) -> list[str]:
        return list(self._allow)

    def is_allowed(self, address: str) -> bool:
        return _is_allowed(address, self._allow)


def _recipient_manager() -> RecipientManager:
    entries = _read_allowlist_entries()
    return EnvRecipientManager(",".join(entries))


def _allowlist() -> list[str]:
    return _recipient_manager().allowlist_entries()


def _normalize_recipient_entry(value) -> str | None:
    if not isinstance(value, str):
        return None
    entry = value.strip().lower()
    if not entry or len(entry) > MAX_ADDRESS_LENGTH or any(c.isspace() for c in entry) or "," in entry:
        return None
    if entry.startswith("@"):
        domain = entry[1:]
    elif "@" in entry:
        parts = entry.split("@")
        if len(parts) != 2 or not parts[0] or len(parts[0]) > 64:
            return None
        domain = parts[1]
    else:
        domain = entry
    if not domain or len(domain) > 253 or not _DOMAIN_RE.fullmatch(domain):
        return None
    if any(not label or len(label) > 63 or label.startswith("-") or label.endswith("-") for label in domain.split(".")):
        return None
    return entry


def _decode_allowlist_entries(data: bytes) -> list[str]:
    entries = json.loads(data.decode("utf-8"))
    if not isinstance(entries, list) or any(_normalize_recipient_entry(entry) is None for entry in entries):
        raise ValueError("Stored recipient allowlist is invalid")
    return list(dict.fromkeys(_normalize_recipient_entry(entry) for entry in entries))


def _read_allowlist_blob(blob) -> tuple[list[str], str | None]:
    try:
        downloader = blob.download_blob()
    except ResourceNotFoundError:
        return EnvRecipientManager.from_env().allowlist_entries(), None

    properties = downloader.properties
    etag = properties.get("etag") if isinstance(properties, dict) else getattr(properties, "etag", None)
    if not etag:
        raise ValueError("Stored recipient allowlist has no ETag")
    return _decode_allowlist_entries(downloader.readall()), etag


def _read_allowlist_entries() -> list[str]:
    if not (os.environ.get("AzureWebJobsStorage__accountName") or os.environ.get("AzureWebJobsStorage")):
        return EnvRecipientManager.from_env().allowlist_entries()
    blob = _blob_service().get_blob_client(ALLOWLIST_CONTAINER, ALLOWLIST_BLOB)
    entries, _ = _read_allowlist_blob(blob)
    return entries


def _update_allowlist_entry(address: str, add: bool) -> list[str]:
    try:
        service = _blob_service()
        container = service.get_container_client(ALLOWLIST_CONTAINER)
        try:
            container.create_container()
        except ResourceExistsError:
            pass
        blob = container.get_blob_client(ALLOWLIST_BLOB)

        for attempt in range(MAX_ALLOWLIST_UPDATE_ATTEMPTS):
            entries, etag = _read_allowlist_blob(blob)
            if add:
                if address not in entries:
                    entries.append(address)
            else:
                entries = [entry for entry in entries if entry != address]

            try:
                if etag is None:
                    blob.upload_blob(json.dumps(entries), overwrite=False)
                else:
                    blob.upload_blob(
                        json.dumps(entries),
                        overwrite=True,
                        etag=etag,
                        match_condition=MatchConditions.IfNotModified,
                    )
                return entries
            except (ResourceExistsError, ResourceModifiedError) as exc:
                logging.warning(
                    "Recipient allowlist update conflict attempt=%d error=%s", attempt + 1, type(exc).__name__
                )
    except (ResourceNotFoundError, ResourceModifiedError) as exc:
        logging.error("Recipient allowlist update failed error=%s", type(exc).__name__)
        raise
    logging.error("Recipient allowlist update failed after %d attempts", MAX_ALLOWLIST_UPDATE_ATTEMPTS)
    raise RuntimeError("Recipient allowlist changed during update")


def _is_allowed(address: str, allow: list[str]) -> bool:
    address = address.strip().lower()
    if not address or "@" not in address:
        return False
    domain = address.split("@", 1)[1]
    for entry in allow:
        if entry.startswith("@"):
            if domain == entry[1:]:
                return True
        elif "@" in entry:
            if address == entry:
                return True
        elif domain == entry:  # bare domain
            return True
    return False


def _as_list(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [str(v) for v in value]
    return []


def _acs_error_code(error) -> str | None:
    """Return only the stable ACS error code; error messages may contain recipient data."""
    code = error.get("code") if isinstance(error, dict) else getattr(error, "code", None)
    return str(code)[:100] if code else None


def _send_rate_limit_retry_after(req: func.HttpRequest) -> int | None:
    function_key = req.params.get("code") or req.headers.get("x-functions-key")
    bucket = hashlib.sha256(function_key.encode("utf-8")).hexdigest() if function_key else "anonymous"
    if os.environ.get("AzureWebJobsStorage__accountName") or os.environ.get("AzureWebJobsStorage"):
        return _shared_send_rate_limit_retry_after(bucket, time.time())

    now = time.monotonic()
    with _send_rate_limit_lock:
        cutoff = now - SEND_RATE_WINDOW_SECONDS
        for stale_bucket, timestamps in list(_send_rate_limit_requests.items()):
            while timestamps and timestamps[0] <= cutoff:
                timestamps.popleft()
            if not timestamps:
                del _send_rate_limit_requests[stale_bucket]
        requests = _send_rate_limit_requests.setdefault(bucket, deque())
        if len(requests) >= SEND_RATE_LIMIT:
            return max(1, math.ceil(requests[0] + SEND_RATE_WINDOW_SECONDS - now))
        requests.append(now)
    return None


def _shared_send_rate_limit_retry_after(bucket: str, now: float) -> int | None:
    service = _blob_service()
    container = service.get_container_client(SEND_RATE_LIMIT_CONTAINER)
    try:
        container.create_container()
    except ResourceExistsError:
        pass
    blob = service.get_blob_client(SEND_RATE_LIMIT_CONTAINER, f"{bucket}.json")

    for _ in range(MAX_SEND_RATE_LIMIT_UPDATE_ATTEMPTS):
        try:
            downloader = blob.download_blob()
            properties = downloader.properties
            etag = properties.get("etag") if isinstance(properties, dict) else getattr(properties, "etag", None)
            if not etag:
                raise ValueError("Stored rate limit has no ETag")
            state = json.loads(downloader.readall().decode("utf-8"))
            if not isinstance(state, dict) or not isinstance(state.get("timestamps"), list):
                raise ValueError("Stored rate limit state is invalid")
            timestamps = [float(timestamp) for timestamp in state["timestamps"]]
        except ResourceNotFoundError:
            timestamps = []
            etag = None

        cutoff = now - SEND_RATE_WINDOW_SECONDS
        timestamps = sorted(timestamp for timestamp in timestamps if cutoff < timestamp <= now)
        if len(timestamps) >= SEND_RATE_LIMIT:
            return max(1, math.ceil(timestamps[0] + SEND_RATE_WINDOW_SECONDS - now))
        timestamps.append(now)

        try:
            if etag is None:
                blob.upload_blob(json.dumps({"timestamps": timestamps}), overwrite=False)
            else:
                blob.upload_blob(
                    json.dumps({"timestamps": timestamps}),
                    overwrite=True,
                    etag=etag,
                    match_condition=MatchConditions.IfNotModified,
                )
            return None
        except (ResourceExistsError, ResourceModifiedError):
            continue
    raise RuntimeError("Send rate limit changed during update")


def _client_ip(req: func.HttpRequest) -> str | None:
    """Best-effort client IP for anonymous endpoints.

    App Service front ends overwrite X-Client-IP. Otherwise use the last
    X-Forwarded-For entry, which is the one added by the platform; earlier entries can be
    supplied by the client.
    """
    candidate = (req.headers.get("x-client-ip") or "").strip()
    if not candidate:
        forwarded = [part.strip() for part in (req.headers.get("x-forwarded-for") or "").split(",")]
        candidate = next((part for part in reversed(forwarded) if part), "")
    if candidate.startswith("[") and "]" in candidate:
        candidate = candidate[1:].split("]", 1)[0]
    elif candidate.count(":") == 1:
        candidate = candidate.split(":", 1)[0]
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        return None


def _feedback_rate_limit_key(shared: bool) -> bytes:
    """Secret HMAC key for feedback rate-limit buckets. Never log it.

    FEEDBACK_RATE_LIMIT_KEY is preferred. Otherwise derive a key from the App Insights
    connection string: every deployed instance has it, and it is not kept in the storage
    account that holds the buckets. Without either, a per-process key keeps bucket names
    unlinkable, but each instance then counts votes separately.
    """
    material = os.environ.get("FEEDBACK_RATE_LIMIT_KEY") or os.environ.get("APPLICATIONINSIGHTS_CONNECTION_STRING")
    if material:
        return hmac.new(material.encode("utf-8"), FEEDBACK_RATE_LIMIT_KEY_LABEL, hashlib.sha256).digest()
    if shared:
        logging.warning("Feedback rate-limit key unavailable; each instance counts votes separately")
    return _PROCESS_FEEDBACK_RATE_LIMIT_KEY


def _feedback_rate_limit_retry_after(req: func.HttpRequest) -> int | None:
    """Count a vote in the client's fixed window; return seconds to wait when it is over the limit."""
    client_ip = _client_ip(req)
    if client_ip is None:
        logging.warning("Feedback client IP unavailable; using the shared anonymous rate-limit bucket")
    shared = bool(os.environ.get("AzureWebJobsStorage__accountName") or os.environ.get("AzureWebJobsStorage"))
    now = time.time()
    window_start = int(now // FEEDBACK_RATE_WINDOW_SECONDS) * FEEDBACK_RATE_WINDOW_SECONDS
    # Keyed and per window: the name cannot be brute-forced back to an IP or linked across windows.
    identity = f"{window_start}|{client_ip or 'anonymous'}".encode("utf-8")
    bucket = "feedback-" + hmac.new(_feedback_rate_limit_key(shared), identity, hashlib.sha256).hexdigest()
    allowed = _shared_feedback_vote_allowed(bucket) if shared else _local_feedback_vote_allowed(bucket, window_start)
    if allowed:
        return None
    return max(1, math.ceil(window_start + FEEDBACK_RATE_WINDOW_SECONDS - now))


def _local_feedback_vote_allowed(bucket: str, window_start: int) -> bool:
    with _feedback_rate_limit_lock:
        for stale_bucket, (stale_window, _) in list(_feedback_rate_limit_counts.items()):
            if stale_window < window_start:
                del _feedback_rate_limit_counts[stale_bucket]
        _, count = _feedback_rate_limit_counts.get(bucket, (window_start, 0))
        if count >= FEEDBACK_RATE_LIMIT:
            return False
        _feedback_rate_limit_counts[bucket] = (window_start, count + 1)
    return True


def _shared_feedback_vote_allowed(bucket: str) -> bool:
    """Count one vote in the bucket's blob, which holds only {"count": n}."""
    service = _blob_service()
    container = service.get_container_client(FEEDBACK_RATE_LIMIT_CONTAINER)
    try:
        container.create_container()
    except ResourceExistsError:
        pass
    blob = service.get_blob_client(FEEDBACK_RATE_LIMIT_CONTAINER, f"{bucket}.json")

    for _ in range(MAX_FEEDBACK_RATE_LIMIT_UPDATE_ATTEMPTS):
        try:
            downloader = blob.download_blob()
            properties = downloader.properties
            etag = properties.get("etag") if isinstance(properties, dict) else getattr(properties, "etag", None)
            if not etag:
                raise ValueError("Stored rate limit has no ETag")
            state = json.loads(downloader.readall().decode("utf-8"))
            count = state.get("count") if isinstance(state, dict) else None
            if type(count) is not int or count < 0:
                raise ValueError("Stored rate limit state is invalid")
        except ResourceNotFoundError:
            count, etag = 0, None

        if count >= FEEDBACK_RATE_LIMIT:
            return False
        state_json = json.dumps({"count": count + 1})
        try:
            if etag is None:
                blob.upload_blob(state_json, overwrite=False)
            else:
                blob.upload_blob(
                    state_json,
                    overwrite=True,
                    etag=etag,
                    match_condition=MatchConditions.IfNotModified,
                )
            return True
        except (ResourceExistsError, ResourceModifiedError):
            continue
    raise RuntimeError("Feedback rate limit changed during update")


@app.route(route="send", methods=["POST"], auth_level=func.AuthLevel.FUNCTION)
def send(req: func.HttpRequest) -> func.HttpResponse:
    if req.params.get("code") and req.headers.get("x-functions-key"):
        return func.HttpResponse(
            '{"error":"provide the function key in only one location"}',
            status_code=400,
            mimetype="application/json",
        )

    try:
        retry_after = _send_rate_limit_retry_after(req)
    except Exception:  # noqa: BLE001 — fail closed if shared rate limit state is unavailable
        logging.exception("Send rate limiter unavailable")
        return func.HttpResponse(
            '{"error":"rate limiter unavailable"}', status_code=503, mimetype="application/json"
        )
    if retry_after is not None:
        return func.HttpResponse(
            '{"error":"rate limit exceeded"}',
            status_code=429,
            mimetype="application/json",
            headers={"Retry-After": str(retry_after)},
        )

    body_bytes = req.get_body() or b""
    if len(body_bytes) > MAX_BODY_BYTES:
        return func.HttpResponse('{"error":"payload too large"}', status_code=413, mimetype="application/json")

    try:
        payload = json.loads(body_bytes.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return func.HttpResponse('{"error":"invalid JSON"}', status_code=400, mimetype="application/json")

    to = _as_list(payload.get("to"))
    cc = _as_list(payload.get("cc"))
    bcc = _as_list(payload.get("bcc"))
    subject = (payload.get("subject") or "").strip()
    html = payload.get("html") or ""
    text = payload.get("text") or ""

    if not to or not subject or not (html or text):
        return func.HttpResponse(
            '{"error":"to, subject and html|text are required"}',
            status_code=400,
            mimetype="application/json",
        )

    # Open-relay guard: every recipient must match the allowlist.
    try:
        manager = _recipient_manager()
    except Exception:  # noqa: BLE001 — fail closed if persisted policy is unavailable
        logging.exception("Recipient allowlist unavailable")
        return func.HttpResponse(
            '{"error":"recipient allowlist unavailable"}', status_code=503, mimetype="application/json"
        )
    if not manager.has_entries():
        logging.error("ALLOWED_RECIPIENTS not configured — refusing to send.")
        return func.HttpResponse('{"error":"server not configured"}', status_code=500, mimetype="application/json")

    for address in to + cc + bcc:
        if not manager.is_allowed(address):
            logging.warning("Rejected recipient outside allowlist (domain only logged).")
            return func.HttpResponse(
                '{"error":"recipient not allowed"}', status_code=403, mimetype="application/json"
            )

    endpoint = os.environ["ACS_ENDPOINT"]
    sender = os.environ["SENDER_ADDRESS"]
    client_id = os.environ.get("AZURE_CLIENT_ID")

    credential = DefaultAzureCredential(managed_identity_client_id=client_id) if client_id else DefaultAzureCredential()
    email_client = EmailClient(endpoint, credential)

    message = {
        "senderAddress": sender,
        "recipients": {
            "to": [{"address": a} for a in to],
            "cc": [{"address": a} for a in cc],
            "bcc": [{"address": a} for a in bcc],
        },
        "content": {
            "subject": subject,
            "plainText": text,
            "html": html,
        },
    }

    try:
        poller = email_client.begin_send(message)
        result = poller.result()
    except Exception as exc:  # noqa: BLE001
        # ACS messages can echo recipients or request data, so neither the response nor the
        # log carries them. The request ID ties the caller's error to this log line.
        request_id = uuid.uuid4().hex
        logging.error(
            "ACS email send failed request_id=%s error=%s status_code=%s code=%s",
            request_id,
            type(exc).__name__,
            getattr(exc, "status_code", None),
            _acs_error_code(getattr(exc, "error", None)),
        )
        return func.HttpResponse(
            json.dumps({"error": "send failed", "requestId": request_id}),
            status_code=502,
            mimetype="application/json",
        )

    status = result.get("status") if isinstance(result, dict) else getattr(result, "status", "Unknown")
    op_id = result.get("id") if isinstance(result, dict) else getattr(result, "id", None)
    status_str = str(status)
    # `begin_send().result()` blocks until the operation is terminal; "Succeeded"
    # means ACS accepted the message for delivery. Any other terminal status
    # (Failed/Canceled) is a real failure — surface it as 502 so best-effort
    # callers can log/alert instead of silently treating a 202 as success.
    accepted = status_str.lower() == "succeeded"
    logging.info(
        "Email send status=%s id=%s recipients=%d accepted=%s",
        status_str,
        op_id,
        len(to),
        accepted,
    )

    if str(status).lower() != "succeeded":
        err = result.get("error") if isinstance(result, dict) else getattr(result, "error", None)
        logging.error(
            "ACS email send did not succeed: status=%s id=%s code=%s", status, op_id, _acs_error_code(err)
        )
        return func.HttpResponse(
            json.dumps({"error": "send failed", "status": str(status), "id": op_id}),
            status_code=502,
            mimetype="application/json",
        )

    return func.HttpResponse(
        json.dumps({"status": status_str, "id": op_id}),
        status_code=202 if accepted else 502,
        mimetype="application/json",
    )


# --- Recipient management ---------------------------------------------------


@app.route(route="recipients", methods=["GET", "POST", "DELETE"], auth_level=func.AuthLevel.FUNCTION)
def recipients(req: func.HttpRequest) -> func.HttpResponse:
    """Inspect or manage the recipient allowlist (function-key auth).

    Returns the configured entries so an operator can see exactly what `send`
    will accept, and — with `?address=` — whether a candidate address passes the
    guard. POST adds and DELETE removes an entry using a JSON `address` field.
    """
    if req.method in ("POST", "DELETE"):
        body = req.get_body() or b""
        if len(body) > MAX_RECIPIENT_REQUEST_BYTES:
            return func.HttpResponse('{"error":"payload too large"}', status_code=413, mimetype="application/json")
        try:
            payload = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return func.HttpResponse('{"error":"invalid JSON"}', status_code=400, mimetype="application/json")
        address = _normalize_recipient_entry(payload.get("address") if isinstance(payload, dict) else None)
        if address is None:
            return func.HttpResponse('{"error":"invalid address"}', status_code=400, mimetype="application/json")
        try:
            entries = _update_allowlist_entry(address, add=req.method == "POST")
        except Exception as exc:  # noqa: BLE001 — do not expose storage details to callers
            logging.error("Recipient allowlist update failed error=%s", type(exc).__name__)
            return func.HttpResponse(
                '{"error":"recipient allowlist update failed"}', status_code=502, mimetype="application/json"
            )
        logging.info("Recipient allowlist updated action=%s entries=%d", req.method.lower(), len(entries))
        return func.HttpResponse(
            json.dumps({"configured": bool(entries), "count": len(entries), "entries": entries}),
            status_code=200,
            mimetype="application/json",
        )

    try:
        manager = _recipient_manager()
    except Exception:  # noqa: BLE001 — do not expose storage details to callers
        logging.exception("Recipient allowlist unavailable")
        return func.HttpResponse(
            '{"error":"recipient allowlist unavailable"}', status_code=502, mimetype="application/json"
        )
    entries = manager.allowlist_entries()
    payload: dict = {
        "configured": manager.has_entries(),
        "count": len(entries),
        "entries": entries,
    }

    address = (req.params.get("address") or "").strip()
    if len(address) > MAX_ADDRESS_LENGTH:
        return func.HttpResponse(
            '{"error":"address too long"}', status_code=400, mimetype="application/json"
        )
    if address:
        # The address is echoed back to the (key-authenticated) caller only; never logged.
        payload["check"] = {"address": address, "allowed": manager.is_allowed(address)}

    logging.info("Recipient allowlist queried entries=%d checked=%s", len(entries), bool(address))
    return func.HttpResponse(json.dumps(payload), status_code=200, mimetype="application/json")


# --- Feedback ledger --------------------------------------------------------


def _blob_service() -> BlobServiceClient:
    """BlobServiceClient for the Function's storage account (managed-identity auth)."""
    account = os.environ.get("AzureWebJobsStorage__accountName")
    if not account:
        connection_string = os.environ.get("AzureWebJobsStorage")
        if not connection_string:
            raise RuntimeError("Blob storage is not configured")
        return BlobServiceClient.from_connection_string(connection_string)
    client_id = os.environ.get("AZURE_CLIENT_ID")
    credential = (
        DefaultAzureCredential(managed_identity_client_id=client_id)
        if client_id
        else DefaultAzureCredential()
    )
    return BlobServiceClient(f"https://{account}.blob.core.windows.net", credential=credential)


def _feedback_line(project: str, verdict: str, url: str) -> str:
    """One JSONL row for a vote (UTC-timestamped)."""
    return (
        json.dumps(
            {
                "project": project,
                "verdict": verdict,
                "url": url,
                "ts": datetime.now(timezone.utc).isoformat(),
            }
        )
        + "\n"
    )


def _append_feedback(project: str, verdict: str, url: str) -> None:
    """Append one vote to feedback/{project}.jsonl, creating the container/blob if new."""
    try:
        service = _blob_service()
        container = service.get_container_client(FEEDBACK_CONTAINER)
        try:
            container.create_container()
        except ResourceExistsError:
            pass
        blob = container.get_blob_client(f"{project}.jsonl")
        if not blob.exists():
            try:
                blob.create_append_blob()
            except ResourceExistsError:
                pass
        blob.append_block(_feedback_line(project, verdict, url).encode("utf-8"))
    except Exception:
        logging.exception("Feedback append failed project=%s", project)
        raise
    logging.info("Feedback appended project=%s verdict=%s", project, verdict)


def _read_feedback(project: str) -> str:
    """Return the raw JSONL for a project, or '' if it has no votes yet."""
    try:
        blob = _blob_service().get_blob_client(FEEDBACK_CONTAINER, f"{project}.jsonl")
        data = blob.download_blob().readall().decode("utf-8")
    except ResourceNotFoundError:
        logging.info("No feedback records found project=%s", project)
        return ""
    except Exception:
        logging.exception("Feedback read failed project=%s", project)
        raise
    logging.info("Feedback read project=%s bytes=%d", project, len(data.encode("utf-8")))
    return data


@app.route(route="feedback", methods=["GET"], auth_level=func.AuthLevel.ANONYMOUS)
def feedback(req: func.HttpRequest) -> func.HttpResponse:
    """Record a 👍/👎 vote clicked from an email link. Anonymous, write-only."""
    try:
        retry_after = _feedback_rate_limit_retry_after(req)
    except Exception:  # noqa: BLE001 — fail closed if shared rate limit state is unavailable
        logging.exception("Feedback rate limiter unavailable")
        return func.HttpResponse(
            "<!DOCTYPE html><html><body><h1>Could not record — try again later</h1></body></html>",
            status_code=503,
            mimetype="text/html",
        )
    if retry_after is not None:
        return func.HttpResponse(
            "<!DOCTYPE html><html><body><h1>Too many votes — try again in a minute</h1></body></html>",
            status_code=429,
            mimetype="text/html",
            headers={"Retry-After": str(retry_after)},
        )

    project = (req.params.get("p") or "").strip().lower()
    verdict = (req.params.get("v") or "").strip().lower()
    url = (req.params.get("u") or "").strip()
    try:
        parsed_url = urlsplit(url)
        valid_url = (
            parsed_url.scheme in ("http", "https")
            and bool(parsed_url.hostname)
            and not any(char.isspace() for char in url)
        )
        _ = parsed_url.port
    except ValueError:
        valid_url = False
    if (
        not _PROJECT_RE.match(project)
        or verdict not in _FEEDBACK_VERDICTS
        or not valid_url
        or len(url) > MAX_FEEDBACK_URL
    ):
        return func.HttpResponse(
            "<!DOCTYPE html><html><body><h1>Invalid feedback link</h1></body></html>",
            status_code=400,
            mimetype="text/html",
        )

    try:
        _append_feedback(project, verdict, url)
    except Exception:  # noqa: BLE001 — best-effort; log details server-side
        return func.HttpResponse(
            "<!DOCTYPE html><html><body><h1>Could not record — try again later</h1></body></html>",
            status_code=502,
            mimetype="text/html",
        )

    emoji = "👍" if verdict == "up" else "👎"
    return func.HttpResponse(
        "<!DOCTYPE html><html><body style=\"font-family:system-ui,-apple-system,"
        "'Segoe UI',Roboto,sans-serif;text-align:center;padding:3rem;\">"
        f"<h1>{emoji} Thanks — recorded</h1><p>You can close this tab.</p></body></html>",
        mimetype="text/html",
    )


@app.route(route="feedback/export", methods=["GET"], auth_level=func.AuthLevel.FUNCTION)
def feedback_export(req: func.HttpRequest) -> func.HttpResponse:
    """Return a project's recorded votes as JSONL (function-key auth)."""
    project = (req.params.get("p") or "").strip().lower()
    if not _PROJECT_RE.match(project):
        return func.HttpResponse(
            '{"error":"invalid project"}', status_code=400, mimetype="application/json"
        )
    try:
        data = _read_feedback(project)
    except Exception:  # noqa: BLE001 — best-effort; log details server-side
        return func.HttpResponse(
            '{"error":"read failed"}', status_code=502, mimetype="application/json"
        )
    return func.HttpResponse(data, status_code=200, mimetype="application/x-ndjson")
