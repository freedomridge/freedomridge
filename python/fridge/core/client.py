import json
import math
import os
import random
import struct
import time
import warnings
from importlib import metadata
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import quote, urlsplit

import numpy as np
import requests
from urllib3.util import Timeout

from .job import Job
from .sample import _json_value

# Default (connect, read) timeout in seconds applied to every request.
# Generous read timeout because some endpoints (large queries, histograms)
# are slow on multi-million-row datasets; override per-Client if needed.
DEFAULT_TIMEOUT = (10, 300)
# Ids per delete_embeddings request; matches the server's target-staging batch.
DELETE_EMBEDDINGS_IDS_PER_REQUEST = 50000
# The levels of a dataset share, lowest first, each including the ones before it (docs/AUTHENTICATION.md). A global
# dataset gives every signed-in user one of the first three.
ACCESS_LEVELS = ("view", "tag", "edit", "manage")
EVERYONE_LEVELS = ACCESS_LEVELS[:3]


def _check_everyone_level(level, name="level"):
    """ValueError unless `level` is None or a level a global dataset can give (EVERYONE_LEVELS)."""
    if level is not None and level not in EVERYONE_LEVELS:
        raise ValueError(f"{name} must be one of {', '.join(EVERYONE_LEVELS)}, or None, not {level!r}")


def _decode_vectors_binary(buf: bytes) -> Dict[str, Any]:
    """Decode the columnar binary page produced by GET /embeddings/vectors?format=binary.

    Layout (mirrors the scatter's binary payload): 4-byte LE header length, a JSON header padded
    to a 4-byte boundary, then int32[count] sample_id and float32[count*dim] vectors.

    Each item's "vector" is a float32 row VIEW into `buf`, not a list — every caller either
    assigns it into a preallocated array, passes it to np.asarray, or takes len(), so this is
    both compatible and allocation-free.
    """
    (header_len,) = struct.unpack_from("<I", buf, 0)
    header = json.loads(buf[4 : 4 + header_len].decode("utf-8").rstrip())
    count, dim = int(header["count"]), int(header["dim"])

    offset = 4 + header_len
    ids = np.frombuffer(buf, dtype="<i4", count=count, offset=offset)
    offset += count * 4
    if count:
        mat = np.frombuffer(buf, dtype="<f4", count=count * dim, offset=offset).reshape(count, dim)
    else:
        mat = np.empty((0, 0), dtype="<f4")

    items = [{"sample_id": int(sid), "vector": vec} for sid, vec in zip(ids, mat)]
    if "vector_versions" in header:
        for item, version in zip(items, header["vector_versions"]):
            item["vector_version"] = version
    return {
        "items": items,
        "total": header.get("total"),
    }


class StaleLassoWarning(UserWarning):
    """A filter holds a lasso drawn on an earlier layout of its map: it may select different samples now. Redraw it in
    the app, or remove it. Or it holds a region of a 3D layout on a map that has none here (a mirror does not carry
    its primary's): the region selects no samples. A bulk delete by such a filter is refused instead (an
    ``HTTPError``)."""


def _maps(names) -> str:
    return f"the {' and '.join(str(name) for name in names)} map{'s' if len(names) > 1 else ''}"


def _warn_stale_lassos(answer, stacklevel=3):
    """The server names the maps of the request's filter that were laid out again after its lasso was drawn
    (``stale_lassos``), and those a 3D region of the filter is on that have no 3D layout
    (``maps_without_3d_layout``): say each, once per call."""
    named = answer if isinstance(answer, dict) else {}
    maps = named.get("stale_lassos")
    if isinstance(maps, list) and maps:
        warnings.warn(
            f"The filter holds a lasso drawn on an earlier layout of {_maps(maps)}: it may select different samples "
            "now. Redraw it in the app, or remove it from the view.",
            StaleLassoWarning,
            stacklevel=stacklevel,
        )
    maps = named.get("maps_without_3d_layout")
    if isinstance(maps, list) and maps:
        warnings.warn(
            f"The filter holds a region of a 3D layout, and {_maps(maps)} {'has' if len(maps) == 1 else 'have'} no 3D "
            "layout here: the region selects no samples. Remove it from the view, or draw it again in the app once "
            "the map has a 3D layout.",
            StaleLassoWarning,
            stacklevel=stacklevel,
        )


class FieldTypeError(requests.HTTPError):
    """A write refused because a value doesn't fit its field's type (422, ``value_does_not_fit``): nothing of the
    request was written, and retrying won't pass. Change the field's type, or clear the field, or fix the data.

    ``fields`` lists each field at fault as the server names it: ``field``, ``type``, ``count`` (how many of the
    request's values), ``sample`` (one of them: ``{"filepath"}`` for added samples, ``{"id"}`` otherwise) and the
    ``value`` it sent (with ``value_shortened`` when cut to 200 characters). A value set on samples a filter finds
    has no ``count`` or ``sample``; a new field whose values mix a list or an object with other kinds is
    ``{"field", "type": None, "kinds"}``. A write sent in batches (``add_samples``) has written the batches before
    the refused one."""

    def __init__(self, *args, fields=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields = fields or []


def _raise_for_status(resp):
    """``raise_for_status()``, but with the server's error detail in the message.

    FastAPI puts the actionable message in the JSON ``detail`` field, which
    requests' default HTTPError ("500 Server Error: Internal Server Error for
    url: ...") throws away — a real failure reads as noise. Raises the same
    ``requests.HTTPError`` type callers already handle, carrying status,
    method + URL, and the detail (or the first 500 chars of the body); a value
    that doesn't fit its field's type raises ``FieldTypeError``, one of them.
    """
    if resp.ok:
        return
    try:
        body = resp.json()
        detail = body.get("detail", body) if isinstance(body, dict) else body
    except ValueError:
        body, detail = None, resp.text
    detail = str(detail)[:500] or resp.reason
    method = resp.request.method if resp.request is not None else ""
    msg = f"{resp.status_code} {resp.reason} for {method} {resp.url}: {detail}"
    if resp.status_code == 401:
        msg += " — call client.login(username, password) or set FRIDGE_API_TOKEN"
    if isinstance(body, dict) and body.get("code") == "value_does_not_fit":
        raise FieldTypeError(msg, response=resp, fields=body.get("fields"))
    raise requests.HTTPError(msg, response=resp)


def _map_after(answer) -> dict:
    """What an upload of places says of the map afterwards; nothing from a server older than the layouts setting."""
    return {key: answer[key] for key in ("layout_id", "layout3_id", "flat") if key in answer}


class _Session(requests.Session):
    """A requests.Session that applies a default timeout to every request.

    Plain ``requests`` defaults to no timeout, so a stalled server or a dropped
    connection hangs the SDK forever. This injects a default timeout while still
    letting individual calls pass an explicit one (``setdefault`` never
    overrides an explicit value, so long-running calls like reduce_embeddings
    keep their own larger timeouts).
    """

    # How long to retry refusals with Retry-After: busy 409 (no write committed), or nginx 429
    # (rate/connection limited before proxying). Streamed uploads are never resent.
    busy_retry_seconds = 120

    def __init__(self, timeout=DEFAULT_TIMEOUT):
        super().__init__()
        self._default_timeout = timeout
        if _SDK_VERSION:
            # The server refuses an SDK of another major version from this (backend/main.py).
            self.headers["X-Fridge-SDK-Version"] = _SDK_VERSION

    def prepare_request(self, request):
        if request.json is not None:
            # Every JSON body is written here, so a date or time anywhere in one (metadata, a filter value, a
            # lookup) is sent the one way the SDK writes them (_json_value); otherwise as requests writes json=.
            request.data = json.dumps(request.json, default=_json_value, allow_nan=False).encode()
            request.json = None
            request.headers = {"Content-Type": "application/json", **(request.headers or {})}
        return super().prepare_request(request)

    def rebuild_auth(self, prepared_request, response):
        super().rebuild_auth(prepared_request, response)
        # requests consults netrc again on redirects, even with session.auth.
        # Reapply our token only where requests considers forwarding auth safe.
        if isinstance(self.auth, _BearerAuth) and not self.should_strip_auth(
            response.request.url,
            prepared_request.url,
        ):
            self.auth(prepared_request)

    def request(self, *args, **kwargs):
        retry_busy = kwargs.pop("retry_busy", True)
        kwargs.setdefault("timeout", self._default_timeout)
        resp = super().request(*args, **kwargs)
        # A streamed upload can't be sent twice; everything else is resent unchanged.
        resendable = "files" not in kwargs and not hasattr(kwargs.get("data"), "read")
        deadline = time.monotonic() + self.busy_retry_seconds
        delay = 1.0
        swap_seen = False
        while retry_busy and resp.status_code in (409, 429) and "Retry-After" in resp.headers and resendable:
            # A map re-fit swapping its new map in holds the dataset for at most this many more seconds
            # (the server ends the swap by then): keep retrying until it is over, not just the usual window.
            # Taken once, so a server that keeps answering never extends the wait.
            # A job holding the write back (a list field being made the dataset's) says when it is expected to end, in
            # the same way: keep retrying until then, and the usual window after it.
            swap = resp.headers.get("X-Map-Swap-Seconds") or resp.headers.get("X-Job-End-Seconds")
            if swap is not None and not swap_seen:
                swap_seen = True
                deadline = max(deadline, time.monotonic() + float(swap) + self.busy_retry_seconds)
            delay = max(delay, float(resp.headers["Retry-After"]))
            # Jitter: two clients refused together must not keep retrying in lockstep.
            pause = delay * random.uniform(1.0, 1.5)
            if time.monotonic() + pause > deadline:
                break
            time.sleep(pause)
            delay = min(delay * 2, 8.0)
            resp = super().request(*args, **kwargs)
        _check_server_version(resp)
        return resp


class WorkerLeaseLost(RuntimeError):
    """The server says a compute worker no longer holds the job (its lease expired, or the job ended): stop
    working on it, without reporting."""


def _json_detail(resp):
    """The ``detail`` of a JSON error body; None for any other body."""
    try:
        body = resp.json()
    except ValueError:
        return None
    return body.get("detail") if isinstance(body, dict) else None


def _raise_lease_lost(resp) -> None:
    if resp.status_code == 409:
        detail = _json_detail(resp)
        if isinstance(detail, dict) and detail.get("code") == "lease_lost":
            raise WorkerLeaseLost(detail.get("message") or "lease lost")


class IncompatibleServerError(RuntimeError):
    """The server runs another major version than this SDK (its X-Fridge-Version header): an SDK only works with
    a server of its own major version."""


def _installed_version() -> Optional[str]:
    try:
        return metadata.version("freedomridge")
    except metadata.PackageNotFoundError:
        return None  # run from a source tree without installing: nothing to compare


_SDK_VERSION = _installed_version()


def _check_server_version(resp) -> None:
    """Refuse an answer from a server of another major version: its answers may not mean what this SDK reads
    (a re-fitted map without a model file, a removed endpoint). Servers before 2.0 send no version header."""
    server = resp.headers.get("X-Fridge-Version")
    if not server or not _SDK_VERSION or server.split(".")[0] == _SDK_VERSION.split(".")[0]:
        return
    url = urlsplit(resp.url or "")
    raise IncompatibleServerError(
        f"This Freedom Ridge SDK is {_SDK_VERSION}, and the server at {url.scheme}://{url.netloc} runs {server}. "
        f"An SDK works only with a server of its own major version: {install_command(server)}",
    )


def install_command(version: str) -> str:
    """How to install the SDK of a server's release. Releases from 2.1.1 on are on PyPI (2.0.0 and 2.1.0 only as
    the repository's tags), and a server before 2.0 sends no version to name."""
    return f'pip install "freedomridge=={version}"'


class _BearerAuth(requests.auth.AuthBase):
    """Explicit auth suppresses requests' netrc fallback while preserving proxies."""

    def __init__(self, token):
        self.token = token

    def __call__(self, request):
        request.headers['Authorization'] = f'Bearer {self.token}'
        return request


class Client:
    def __init__(self, base_url=None, api_token=None, timeout=DEFAULT_TIMEOUT):
        """Create a Freedom Ridge API client.

        Args:
            base_url: API base URL. Defaults to ``$FRIDGE_API_URL`` or
                ``http://localhost:8000/api``.
            api_token: Optional API token (Bearer). If omitted, falls back to
                ``$FRIDGE_API_TOKEN``. When set, every request is authenticated
                with ``Authorization: Bearer <token>`` and no ``login()`` is
                needed — this is the recommended auth for non-interactive
                scripts. See ``create_token()``.
            timeout: Default ``(connect, read)`` timeout in seconds.
        """
        self.base_url = base_url or os.getenv("FRIDGE_API_URL", "http://localhost:8000/api")
        self.session = _Session(timeout=timeout)  # session maintains cookies + headers
        token = api_token or os.getenv("FRIDGE_API_TOKEN")
        if token:
            self.set_token(token)

    def set_token(self, token):
        """Authenticate all subsequent requests with an API token.

        Sets the ``Authorization: Bearer <token>`` header on the session.
        Unlike ``login()``, this needs no username/password and is the
        recommended mechanism for long-running / automated jobs. Create a
        token with ``create_token()`` or in the web UI (Settings → API Tokens).
        """
        self.session.headers["Authorization"] = f"Bearer {token}"
        self.session.auth = _BearerAuth(token)

    def get_job(self, job_id) -> Job:
        """Reconnect to an existing job without submitting or restarting any work."""
        return Job(self, job_id)

    def get_job_status(self, job_id, *, timeout=None) -> dict:
        """Fetch status with an optional total HTTP timeout used by Job.wait()."""
        options: dict[str, Any] = {}
        if isinstance(self.session, _Session):
            options['retry_busy'] = False
        if timeout is not None:
            if not math.isfinite(timeout) or timeout <= 0:
                raise ValueError('timeout must be finite and positive')
            options['timeout'] = Timeout(total=timeout, connect=min(10, timeout), read=timeout)
        response = self.session.get(f'{self.base_url}/jobs/{Job(self, job_id).id}', **options)
        _raise_for_status(response)
        return response.json()

    def cancel_job(self, job_id) -> dict:
        """Request cancellation and return the server's current job status."""
        response = self.session.post(f'{self.base_url}/jobs/{Job(self, job_id).id}/cancel')
        _raise_for_status(response)
        return response.json()

    def list_jobs(self, dataset_id, *, limit=50, cursor=None, include_system_statistics=False) -> dict:
        """Page history; successful automatic incremental statistics are opt-in and retained for 24 hours."""
        params = {'limit': limit}
        if cursor is not None:
            params['cursor'] = cursor
        if include_system_statistics:
            params['include_system_statistics'] = 'true'
        response = self.session.get(f'{self.base_url}/datasets/{dataset_id}/jobs', params=params)
        _raise_for_status(response)
        return response.json()

    def login(self, username, password):
        """
        Authenticate with the API using session cookies.

        For non-interactive scripts prefer an API token (``set_token()`` /
        ``create_token()`` / ``$FRIDGE_API_TOKEN``), which doesn't expire on
        idle and never embeds a password.

        Args:
            username: Username for authentication
            password: Password for authentication

        Returns:
            dict: Response message
        """
        resp = self.session.post(f"{self.base_url}/auth/login", json={"username": username, "password": password})
        _raise_for_status(resp)
        # A Secure cookie over plain http is silently dropped by requests, so
        # login "succeeds" and then every later call 401s with no explanation
        # (SESSION_COOKIE_SECURE defaults to true server-side). Fail HERE with
        # the fix instead of letting the session limp into a wall of 401s.
        if self.base_url.lower().startswith("http://") and "Authorization" not in self.session.headers:
            # Bearer-token sessions authenticate every call via the header, so a dropped
            # session cookie is harmless there — only cookie-auth clients must fail here.
            dropped = [c.name for c in resp.cookies if c.secure]
            if dropped:
                raise RuntimeError(
                    f"login succeeded but the server set Secure cookie(s) {dropped} over plain "
                    f"http ({self.base_url}) — they will not be sent back, so every subsequent "
                    "call would fail with 401. Set SESSION_COOKIE_SECURE=false on the server "
                    "for http dev, or connect via https.",
                )
        return resp.json()

    def whoami(self):
        """Return the authenticated user (``GET /auth/me``) — a quick auth-state check."""
        resp = self.session.get(f"{self.base_url}/auth/me")
        _raise_for_status(resp)
        return resp.json()

    # --- API tokens ---

    def create_token(self, name, expires_days=90, scope="full"):
        """Create an API token (requires power_user or admin).

        Args:
            name: Human-readable label for the token.
            expires_days: Days until expiry (default 90). Pass ``None`` for the
                server default.
            scope: ``"full"`` (default), ``"worker"`` for a compute worker
                (``python -m fridge.worker``): only the worker endpoints accept it, or
                ``"mcp"`` for an AI client: only the MCP server at /mcp accepts it.

        Returns:
            dict with ``id``, ``name``, ``expires_at`` and ``token`` — the
            plaintext ``token`` is returned ONLY once here, so store it
            securely. Use it via ``Client(api_token=...)`` / ``set_token()`` /
            ``$FRIDGE_API_TOKEN``.
        """
        payload = {"name": name, "scope": scope}
        if expires_days is not None:
            payload["expires_days"] = expires_days
        resp = self.session.post(f"{self.base_url}/tokens", json=payload)
        _raise_for_status(resp)
        return resp.json()

    def list_tokens(self):
        """List your API tokens. Token values are never returned (only on creation)."""
        resp = self.session.get(f"{self.base_url}/tokens")
        _raise_for_status(resp)
        return resp.json()

    def revoke_token(self, token_id):
        """Revoke (deactivate) one of your API tokens."""
        resp = self.session.delete(f"{self.base_url}/tokens/{token_id}")
        _raise_for_status(resp)
        return resp.json()

    def register_worker(self, name, kinds, capabilities=None, hostname="", sdk_version=""):
        """Register this machine as a compute worker (needs a worker token). Returns ``worker_id`` and
        ``heartbeat_seconds``. ``python -m fridge.worker`` calls it."""
        payload = {
            "name": name,
            "kinds": list(kinds),
            "capabilities": capabilities or {},
            "hostname": hostname,
            "sdk_version": sdk_version,
        }
        resp = self.session.post(f"{self.base_url}/workers/register", json=payload)
        _raise_for_status(resp)
        return resp.json()

    def worker_heartbeat(self, worker_id):
        """Keep a registered compute worker online. A 404 means the server no longer knows it: register again."""
        resp = self.session.post(f"{self.base_url}/workers/{worker_id}/heartbeat")
        _raise_for_status(resp)
        return resp.json()

    def list_workers(self):
        """The compute workers you can see (an admin sees every one, with the server's job runners)."""
        resp = self.session.get(f"{self.base_url}/workers")
        _raise_for_status(resp)
        return resp.json()

    def claim_worker_job(self, worker_id, wait_seconds=25):
        """The next compute job for a registered worker, waiting up to ``wait_seconds`` for one (long polling);
        None when none came. Each claim also keeps the worker online. The job comes with its ``lease_token``,
        renewed with ``worker_job_heartbeat`` every ``heartbeat_seconds``."""
        resp = self.session.post(f"{self.base_url}/workers/{worker_id}/claim", json={"wait_seconds": wait_seconds})
        _raise_for_status(resp)
        return None if resp.status_code == 204 else resp.json()

    def _worker_job(self, worker_id, job_id, action, body):
        resp = self.session.post(f"{self.base_url}/workers/{worker_id}/jobs/{job_id}/{action}", json=body)
        _raise_lease_lost(resp)
        _raise_for_status(resp)
        return resp.json()

    def worker_job_heartbeat(self, worker_id, job_id, lease_token, *, done=None, total=None, message=None):
        """Renew a claimed job's lease, with progress. ``cancel_requested`` in the answer: stop and release it.
        Raises WorkerLeaseLost when the job is no longer this worker's."""
        body = {"lease_token": lease_token, "done": done, "total": total, "message": message}
        return self._worker_job(worker_id, job_id, "heartbeat", body)

    def complete_worker_job(self, worker_id, job_id, lease_token, result=None):
        """Finish a claimed job's step with its result (a map re-fit's fit: each output's sha256)."""
        return self._worker_job(worker_id, job_id, "complete", {"lease_token": lease_token, "result": result})

    def fail_worker_job(self, worker_id, job_id, lease_token, error_type, message, retryable=False):
        """Record a claimed job's error; a retryable one queues it again after the kind's retry delay."""
        body = {
            "lease_token": lease_token,
            "error": {"type": error_type[:100], "message": message[:2000]},
            "retryable": retryable,
        }
        return self._worker_job(worker_id, job_id, "fail", body)

    def release_worker_job(self, worker_id, job_id, lease_token):
        """Give a claimed job back, queued again at its last checkpoint (or cancelled, if that was asked)."""
        return self._worker_job(worker_id, job_id, "release", {"lease_token": lease_token})

    def worker_sample_links(self, worker_id, job_id, lease_token, ids):
        """Links to read samples of the claimed unit of image metrics by, at most 1,000 ids a call: by id (as text),
        ``{"url", "seconds"}`` (the link and how long it lives), or ``{"via": "server"}``: read it through the
        server (``open_worker_sample``). A link is an address to read and nothing else: never print or store it."""
        body = {"lease_token": lease_token, "ids": [int(sample_id) for sample_id in ids]}
        return self._worker_job(worker_id, job_id, "links", body)["links"]

    def open_worker_sample(self, worker_id, job_id, lease_token, sample_id):
        """A sample of the claimed unit of image metrics read through the server: the response, its body streamed
        (close it when done). 404, 403 and 503 come back as they are, their detail naming what storage answered
        (``{"code", "storage_code"}``); WorkerLeaseLost when the job is no longer this worker's."""
        url = f"{self.base_url}/workers/{worker_id}/jobs/{job_id}/media/{int(sample_id)}"
        resp = self.session.get(url, headers={"X-Fridge-Lease": str(lease_token)}, stream=True)
        if resp.status_code in (200, 403, 404, 503):
            return resp
        try:
            _raise_lease_lost(resp)
            _raise_for_status(resp)
        finally:
            resp.close()
        return resp

    def download_worker_file(self, worker_id, job_id, lease_token, name, path, block_bytes=8 * 1024**2):
        """Download one of a claimed job's inputs to ``path``, resuming a partial file with a Range request.
        Returns its size."""
        path = Path(path)
        have = path.stat().st_size if path.exists() else 0
        headers = {"X-Fridge-Lease": str(lease_token), **({"Range": f"bytes={have}-"} if have else {})}
        url = f"{self.base_url}/workers/{worker_id}/jobs/{job_id}/files/{name}"
        with self.session.get(url, headers=headers, stream=True) as resp:
            if resp.status_code == 416:  # nothing past what is already here
                return have
            _raise_lease_lost(resp)
            _raise_for_status(resp)
            with open(path, "ab" if resp.status_code == 206 else "wb") as target:
                for block in resp.iter_content(block_bytes):
                    target.write(block)
        return path.stat().st_size

    def upload_worker_file(self, worker_id, job_id, lease_token, name, path, chunk_bytes=64 * 1024**2):
        """Upload one of a claimed job's outputs in chunks of at most ``chunk_bytes`` (the server takes 64 MiB).
        A chunk the server refuses for its offset (sent twice, or after a dropped connection) resumes at the size
        the server has."""
        path = Path(path)
        size = path.stat().st_size
        url = f"{self.base_url}/workers/{worker_id}/jobs/{job_id}/files/{name}"
        offset = 0
        with open(path, "rb") as source:
            while True:
                source.seek(offset)
                chunk = source.read(chunk_bytes)
                resp = self.session.put(
                    url,
                    params={"offset": offset},
                    data=chunk,
                    headers={"X-Fridge-Lease": str(lease_token)},
                )
                _raise_lease_lost(resp)
                detail = _json_detail(resp) if resp.status_code == 409 else None
                if isinstance(detail, dict) and detail.get("code") == "offset":
                    offset = int(detail["size"])
                else:
                    _raise_for_status(resp)
                    offset = int(resp.json()["size"])
                if offset >= size:
                    return offset

    def get_datasets(self):
        # FastAPI requires trailing slash for this endpoint
        resp = self.session.get(f"{self.base_url}/datasets/")
        _raise_for_status(resp)
        return resp.json()

    def create_dataset(
        self,
        name,
        description=None,
        media_fields=None,
        storage_config_id=None,
        is_global=False,
        everyone_level=None,
    ):
        """Create a dataset (an administrator's).

        Args:
            name: Dataset name (must be unique).
            description: Optional description.
            media_fields: Optional list of media field names. Defaults to ["filepath"].
            storage_config_id: Optional storage config ID. NULL/None falls back to
                the is_default storage config, then to env-var credentials.
            is_global: If False (default), admins and the users and groups it is shared with
                see the dataset (its creator is given an edit share). If True, every signed-in
                user gets view in it, its everyone level (``set_dataset_everyone_level`` raises it).
            everyone_level: What the dataset gives every signed-in user while it is global: "view", "tag" or "edit"
                (``is_global=True, everyone_level="edit"`` makes it global at edit in one call). Sent only when given;
                the server's default is view. Given with is_global False, the dataset stays private and holds the
                level for when it is made global. Global at view or tag is made in two steps: the dataset is created
                private at that level, then made global (``PATCH {"is_global": true}``), so that a server older than
                access levels, which would ignore the level, never makes it global for every power user to change.

        Raises:
            ValueError: an everyone_level other than "view", "tag" or "edit"; nothing is sent.
            RuntimeError: is_global with everyone_level "view" or "tag", on a server older than access levels (its
                answer names no everyone_level): the dataset was created private and stays, empty and private.
            requests.HTTPError: as for any refusal; when the second step is refused, the message also says the
                dataset exists, private at its level. A 503 means something holds the database locks a new
                dataset needs (an index build, a database cleanup, a long transaction): its message says what, and
                for how long it has run; try again when it ends.
        """
        _check_everyone_level(everyone_level, "everyone_level")
        # Only the answer to the create tells a server from before access levels (it names no everyone_level): a
        # dataset can't be read before it exists. So global at view or tag is created private first.
        two_steps = bool(is_global) and everyone_level in ("view", "tag")
        payload = {
            "name": name,
            "description": description,
            "is_global": False if two_steps else is_global,
        }
        if media_fields is not None:
            payload["media_fields"] = media_fields
        if storage_config_id is not None:
            payload["storage_config_id"] = storage_config_id
        if everyone_level is not None:
            payload["everyone_level"] = everyone_level
        resp = self.session.post(f"{self.base_url}/datasets", json=payload)
        _raise_for_status(resp)
        created = resp.json()
        if not two_steps:
            return created
        if "everyone_level" not in created:
            raise RuntimeError(
                f"{name!r} was not made global at {everyone_level}: this server is older than access levels and would "
                "ignore the level, letting every power user change the dataset. It was created private "
                f"(id {created['id']}) and stays, empty and private, under that name; upgrade the server first.",
            )
        try:
            return self.update_dataset(created["id"], is_global=True)
        except requests.HTTPError as error:
            raise requests.HTTPError(
                f"{error} (dataset {name!r}, id {created['id']}, was created private at everyone level "
                f"{everyone_level} and stays so; make it global with set_dataset_everyone_level)",
                response=error.response,
            ) from error

    def delete_dataset(self, dataset_id, *, wait=True, timeout=1800):
        """Delete through a durable job (needs manage); a local wait timeout does not cancel deletion."""
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError('timeout must be finite and positive')
        resp = self.session.delete(f"{self.base_url}/datasets/{dataset_id}", timeout=(10, 30))
        _raise_for_status(resp)
        job = Job(self, resp.json()['job_id'])
        return job.wait(timeout=timeout) if wait else job

    def resume_dataset_deletion(self, dataset_id, *, wait=True, timeout=1800):
        """Continue the same cancelled/failed deletion and its checkpoint (needs manage)."""
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError('timeout must be finite and positive')
        resp = self.session.post(f"{self.base_url}/datasets/{dataset_id}/deletion/resume", timeout=(10, 30))
        _raise_for_status(resp)
        job = Job(self, resp.json()['job_id'])
        return job.wait(timeout=timeout) if wait else job

    # --- Per-dataset access control (docs/AUTHENTICATION.md) ---

    def _require_access_levels(self, dataset_id, refused):
        """Raise RuntimeError(`refused`), before anything changes, on a server older than access levels: it would
        ignore a level and make the share or the global dataset it always made, which lets power users change the
        dataset. Only a server with levels answers a dataset's ``access_level``."""
        if "access_level" not in self.get_dataset_by_id(dataset_id):
            raise RuntimeError(refused)

    def list_dataset_access(self, dataset_id):
        """Who `dataset_id` is shared with, and at what level (needs manage): ``is_global``, ``everyone_level``,
        ``grants`` (users) and ``group_grants`` (groups). See ``Dataset.list_access``."""
        resp = self.session.get(f"{self.base_url}/datasets/{dataset_id}/access")
        _raise_for_status(resp)
        return resp.json()

    def grant_dataset_access(self, dataset_id, user_id=None, *, group=None, level=None):
        """Share `dataset_id` with a user (`user_id`) or a group (`group`, its name) at `level`: "view", "tag",
        "edit" or "manage" (needs manage). Without `level` a new share is edit and an existing one keeps its level.
        Returns the share: ``dataset_id``, ``user_id`` or ``group_id`` and ``group``, and ``level``."""
        if (user_id is None) == (group is None):
            raise ValueError("Give either user_id or group")
        if level is not None and level not in ACCESS_LEVELS:
            raise ValueError(f"level must be one of {', '.join(ACCESS_LEVELS)}, not {level!r}")
        body: Dict[str, Any] = {"user_id": user_id} if group is None else {"group": group}
        if level is not None:
            body["level"] = level
        # Edit is the share a server from before access levels makes anyway: only another level is checked first.
        if level not in (None, "edit"):
            self._require_access_levels(
                dataset_id,
                f"Not shared at {level}: this server is older than access levels and would ignore the level, making "
                "a share that lets the user change the dataset. Upgrade the server first.",
            )
        resp = self.session.post(f"{self.base_url}/datasets/{dataset_id}/access", json=body)
        _raise_for_status(resp)
        answer = resp.json()
        # The backstop: a server from before access levels ignores the level and makes the share it always made, which
        # lets the user change the dataset (edit).
        if level is not None and answer.get("level", "edit") != level:
            raise RuntimeError(
                f"The dataset was shared, but not at {level}: this server is older than access levels, and a share "
                "there lets the user change the dataset. Revoke it if that isn't wanted, and upgrade the server.",
            )
        return answer

    def revoke_dataset_access(self, dataset_id, user_id=None, *, group=None):
        """Remove a user's (`user_id`) or a group's (`group`, its name) share of `dataset_id` (needs manage). No-op
        if there is none. A group's id is looked up in the dataset's access list."""
        if (user_id is None) == (group is None):
            raise ValueError("Give either user_id or group")
        if group is None:
            resp = self.session.delete(f"{self.base_url}/datasets/{dataset_id}/access/{user_id}")
        else:
            shares = self.list_dataset_access(dataset_id).get("group_grants", [])
            group_ids = [share["group_id"] for share in shares if share["name"] == group]
            if not group_ids:
                return None
            resp = self.session.delete(f"{self.base_url}/datasets/{dataset_id}/access/groups/{group_ids[0]}")
        _raise_for_status(resp)
        return None

    def set_dataset_everyone_level(self, dataset_id, level):
        """Make `dataset_id` global, giving every signed-in user `level` ("view", "tag" or "edit"), or private with
        None (needs manage). See ``Dataset.set_everyone_level``."""
        _check_everyone_level(level)
        body: Dict[str, Any] = {"is_global": False} if level is None else {"is_global": True, "everyone_level": level}
        # A server from before access levels understands is_global alone, and a global dataset there gives what edit
        # does: only view and tag are checked first.
        if level in ("view", "tag"):
            self._require_access_levels(
                dataset_id,
                f"Not made global at {level}: this server is older than access levels and would ignore the level, "
                "letting every power user change the dataset. Upgrade the server first.",
            )
        answer = self.update_dataset(dataset_id, **body)
        if level is not None and answer.get("everyone_level", "edit") != level:
            raise RuntimeError(
                f"The dataset is now global, but not at {level}: this server is older than access levels, and a "
                "global dataset there lets every power user change it. Make it private again with "
                "set_everyone_level(None) if that isn't wanted, and upgrade the server.",
            )
        return None

    def get_dataset(self, name):
        # Helper to find by name
        datasets = self.get_datasets()
        for d in datasets:
            if d['name'] == name and not d.get('deleting'):
                return d
        return None

    def get_samples(self, dataset_id, limit=None, offset=None):
        """
        Get samples from a dataset.

        Args:
            dataset_id: Dataset ID
            limit: Maximum number of samples to return
            offset: Offset for pagination

        Returns:
            dict: API response with items and total
        """
        params = {}
        # The backend GET /samples requires limit >= 1 (Query(50, ge=1)), so a
        # falsy/zero limit is dropped to let the server apply its default.
        # offset is forwarded even when 0 (offset is ge=0).
        if limit:
            params['limit'] = limit
        if offset is not None:
            params['offset'] = offset

        resp = self.session.get(f"{self.base_url}/datasets/{dataset_id}/samples", params=params)
        _raise_for_status(resp)
        return resp.json()

    def query_samples(
        self,
        dataset_id,
        limit=1000,
        offset=0,
        filters=None,
        fields=None,
        slim=False,
        skip_count=False,
        sort_by=None,
        sort_order=None,
        after_id=None,
    ):
        """Query samples with optional slim mode for fast bulk iteration."""
        payload = {"limit": limit, "offset": offset}
        if filters:
            payload["filters"] = filters
        if fields:
            payload["fields"] = fields
        if slim:
            payload["slim"] = True
        if skip_count:
            payload["skip_count"] = True
        if sort_by:
            payload["sort_by"] = sort_by
        if sort_order:
            payload["sort_order"] = sort_order
        if after_id is not None:
            payload["after_id"] = after_id
        resp = self.session.post(
            f"{self.base_url}/datasets/{dataset_id}/samples/query",
            json=payload,
        )
        _raise_for_status(resp)
        answer = resp.json()
        _warn_stale_lassos(answer)
        return answer

    def add_samples(self, dataset_id, samples, on_duplicate='error', replace_tags=False, field_types=None):
        """Add samples to a dataset.

        Args:
            dataset_id: Dataset ID
            samples: List of sample dicts
            on_duplicate: 'error' (add new samples and return duplicate conflicts with ids + existing),
                         'skip' (silently skip duplicates),
                         'update' (replace an existing sample's metadata, location, heading and array
                         fields; tags are merged, and embeddings and hashes replace only those of the same name)
            replace_tags: with 'update', an existing sample's tags become the ones sent instead of being merged
            field_types: field name to type (number, string, boolean, datetime, list or object): a field with no
                type yet takes the one named, whatever the values sent; a field that has one keeps it
        """
        payload = {"samples": samples, "on_duplicate": on_duplicate}
        if replace_tags:
            payload["replace_tags"] = True
        if field_types:
            payload["field_types"] = field_types
        resp = self.session.post(f"{self.base_url}/datasets/{dataset_id}/samples", json=payload)
        if resp.status_code == 409 and on_duplicate == 'error':
            try:
                conflict = resp.json()
            except ValueError:
                conflict = None
            if (
                isinstance(conflict, dict)
                and isinstance(conflict.get('ids'), list)
                and isinstance(conflict.get('existing'), dict)
            ):
                return conflict
        _raise_for_status(resp)
        return resp.json()

    def _upload_embeddings_batched(self, dataset_id, embeddings, batch_size, url, what):
        total = len(embeddings)
        results = []
        written = 0
        dropped = 0
        dropped_sample_ids: set[int] = set()

        for i in range(0, total, batch_size):
            batch = embeddings[i : i + batch_size]
            resp = self.session.post(url, json=batch)
            if resp.status_code == 422:
                try:
                    rejection = resp.json()
                except ValueError:
                    rejection = None
                detail = rejection.get("detail") if isinstance(rejection, dict) else None
                unknown = detail.get("unknown_sample_ids") if isinstance(detail, dict) else None
                if (
                    isinstance(unknown, list)
                    and unknown
                    and all(type(sample_id) is int for sample_id in unknown)
                    and set(unknown) <= {item["sample_id"] for item in batch}
                ):
                    rejected_ids = set(unknown)
                    retained = [item for item in batch if item["sample_id"] not in rejected_ids]
                    removed = len(batch) - len(retained)
                    dropped += removed
                    dropped_sample_ids.update(rejected_ids)
                    warnings.warn(
                        f"upload_{what}: dropped {removed} embeddings for sample IDs {sorted(rejected_ids)} "
                        f"absent from dataset {dataset_id}",
                        stacklevel=2,
                    )
                    batch = retained
                    if not batch:
                        results.append({"written": 0})
                        continue
                    # The 422 committed nothing. Retry only this remainder, at most once.
                    resp = self.session.post(url, json=batch)
            _raise_for_status(resp)
            body = resp.json()
            results.append(body)
            persisted = int(body.get("written", 0))
            # Older servers acknowledge partial uploads with 200; surface those failures too.
            if persisted != len(batch):
                raise requests.HTTPError(
                    f"upload_{what}: server persisted {persisted}/{len(batch)} {what} in this batch",
                    response=resp,
                )
            written += persisted
        return {
            "batches": len(results),
            "total": total,
            "written": written,
            "dropped": dropped,
            "dropped_sample_ids": sorted(dropped_sample_ids),
        }

    def upload_embeddings(self, dataset_id, embeddings, batch_size=1000):
        """
        Upload embeddings in batches to avoid timeout on large datasets.

        Args:
            dataset_id: Dataset ID
            embeddings: List of {sample_id, vector, field_name}
            batch_size: Number of embeddings per batch (default 1000)

        Returns:
            dict with 'batches', 'total' (submitted), 'written' (persisted),
            'dropped' (embedding rows), and 'dropped_sample_ids' (unique IDs).
            Warns and drops explicitly rejected sample IDs, retrying the rest once.
            Other failures raise. Each HTTP batch commits independently.
        """
        return self._upload_embeddings_batched(
            dataset_id,
            embeddings,
            batch_size,
            f"{self.base_url}/datasets/{dataset_id}/embeddings",
            "embeddings",
        )

    def upload_patch_embeddings(self, dataset_id, embeddings, batch_size=1000):
        """Upload patch embeddings. The field_name encoding is handled by the server.

        Args:
            dataset_id: Dataset ID
            embeddings: List of {sample_id, vector, field_name, patch_scale, patch_row, patch_col}
            batch_size: Number of embeddings per batch

        Returns:
            dict with 'batches', 'total' (submitted), 'written' (persisted),
            'dropped' (patch rows), and 'dropped_sample_ids' (unique IDs).
            Warns and drops explicitly rejected sample IDs, retrying the rest once.
            Other failures raise. Each HTTP batch commits independently.
        """
        return self._upload_embeddings_batched(
            dataset_id,
            embeddings,
            batch_size,
            f"{self.base_url}/datasets/{dataset_id}/embeddings/patches",
            "patch_embeddings",
        )

    def import_patch_vectors(
        self,
        dataset_id,
        prefix,
        *,
        field_name="clip",
        build_indexes=True,
        wait=True,
        timeout=86400,
    ):
        """Import patch vectors from Parquet files under an S3 prefix, as a server job (admin only).

        Returns the job's result with ``wait=True`` (``timeout`` seconds at most; a timeout never cancels the
        import), or the Job.
        """
        response = self.session.post(
            f"{self.base_url}/datasets/{dataset_id}/embeddings/patches/import",
            json={"prefix": prefix, "field_name": field_name, "build_indexes": build_indexes},
            timeout=(10, 120),
        )
        return self._bulk_result(response, wait=wait, timeout=timeout)

    def reduce_embeddings(self, dataset_id, field_name="clip", max_embeddings=100000):
        """
        Compute UMAP-reduced 2D embedding coordinates for visualization.
        This must be run before embeddings can be visualized in the UI.

        WARNING: This is a long-running operation. For large datasets (>100k),
        run this from a script rather than calling interactively.

        Args:
            dataset_id: Dataset ID
            field_name: Embedding field name (default: "clip")
            max_embeddings: Max embeddings to process. Set to -1 for all (default: 100000)

        Returns:
            dict: Result with total_embeddings and reduced count
        """
        print(f"Computing UMAP reduction for {field_name} embeddings...")
        if max_embeddings == -1:
            print("WARNING: Processing ALL embeddings. This may take 30+ minutes for 1M embeddings.")

        resp = self.session.post(
            f"{self.base_url}/datasets/{dataset_id}/embeddings/reduce",
            json={"field_name": field_name, "max_embeddings": max_embeddings},
            timeout=7200,  # 2 hour timeout for large reductions
        )

        if not resp.ok:
            try:
                error_detail = resp.json().get("detail", resp.text)
            except Exception:
                error_detail = resp.text
            raise Exception(f"Reduction failed: {error_detail}")

        result = resp.json()

        print(f"✅ Reduction complete! {result.get('reduced', '?')} embeddings reduced.")
        return result

    def get_vectors(self, dataset_id, field_name="clip", limit=10000, offset=0, after_id=None, pending_only=False):
        """Fetch raw embedding vectors with sample IDs, paginated.

        Pass ``after_id`` (the last sample_id of the previous page) for keyset
        pagination — O(page) at any depth, unlike ``offset`` which re-scans. The
        server returns ``total`` only on the first page (after_id 0/None); carry
        it forward. pending_only=True returns only embeddings still missing UMAP
        coordinates (the projection queue) — used by the incremental projection worker.
        """
        params = {"field_name": field_name, "limit": limit}
        if after_id is not None:
            params["after_id"] = after_id
        else:
            params["offset"] = offset
        if pending_only:
            params["pending_only"] = "true"
        # Ask for the columnar binary page. The JSON form of a 10k x 1024-d page is a ~208MB
        # string that costs the SERVER seconds to encode and this client seconds to parse, and
        # every value round-trips through a Python float on both sides. The binary bytes are
        # already the float32 buffer we want. A server that predates format= ignores the unknown
        # query param and answers JSON, which the content-type check below handles.
        params["format"] = "binary"
        resp = self.session.get(
            f"{self.base_url}/datasets/{dataset_id}/embeddings/vectors",
            params=params,
        )
        _raise_for_status(resp)
        if resp.headers.get("content-type", "").startswith("application/octet-stream"):
            return _decode_vectors_binary(resp.content)
        return resp.json()

    def get_vectors_by_ids(self, dataset_id, sample_ids, field_names) -> dict:
        """Raw vectors for specific samples: ``{sample_id: {field_name: vector}}``.

        Samples (or fields) with no stored vector are absent from the result. At most 10,000 sample ids
        per request; the caller batches.
        """
        resp = self.session.post(
            f"{self.base_url}/datasets/{dataset_id}/embeddings/vectors/by-ids",
            json={"sample_ids": list(sample_ids), "field_names": list(field_names)},
        )
        _raise_for_status(resp)
        out: dict = {}
        for item in resp.json()["items"]:
            out.setdefault(item["sample_id"], {})[item["field_name"]] = item["vector"]
        return out

    def upload_coordinates(
        self,
        dataset_id,
        field_name,
        coordinates,
        batch_size=5000,
        model_id=None,
        map_dims=None,
    ):
        """Upload 2D layout coordinates in batches, independently of vector storage.

        Projected points for a map with scheduled re-fits pass the current map's ``model_id``
        (``get_map_state``); the server refuses them (409) while a re-fit runs or after the map changed.
        Manual full layouts without that identity are refused on managed maps. Run a re-fit to
        change their layout. Managed/stale-model refusals are permanent and are not retried.

        ``map_dims`` is for a fit: the dataset's layouts setting it started with. The server refuses the
        upload (409) if the setting has changed since. Returns ``{"total"}`` and, as the server said after
        the last batch, the map's ``layout_id``, ``layout3_id`` and whether it is ``flat``.
        """
        total = len(coordinates)
        params = {"field_name": field_name}
        if model_id is not None:
            params["model_id"] = str(model_id)
        if map_dims is not None:
            params["map_dims"] = map_dims
        after: dict = {}
        for i in range(0, total, batch_size):
            batch = coordinates[i : i + batch_size]
            resp = self.session.post(
                f"{self.base_url}/datasets/{dataset_id}/embeddings/coordinates",
                params=params,
                json=batch,
            )
            _raise_for_status(resp)
            after = _map_after(resp.json())
        return {"total": total, **after}

    def upload_coordinates3(
        self,
        dataset_id,
        field_name,
        coordinates,
        batch_size=5000,
        map_dims=None,
        flat_projection=None,
    ) -> dict:
        """Upload a map's 3D layout in batches: ``[{"sample_id", "x3", "y3", "z3"}, ...]``.

        A second layout of the map's points, for the Embeddings panel's 3D view. Only a sample that is on
        the map (it has a 2D place) takes a 3D place; the others are counted in ``not_on_map``. The 2D map
        is not touched. Where the dataset's ``map_dims`` is ``'3d'``, or the map is flat already, the upload
        writes a flat map instead: its 2D places are the view of the 3D places that ``flat_projection`` (nine
        numbers, see ``fridge.flat_view``) gives, sent with every batch. ``map_dims`` is as in
        ``upload_coordinates``. For a patch map give a tile's field name (``clip_patch_4x4_r0c0``): a bare scale's
        is refused (400), as is a map with scheduled re-fits (409), which lay it out themselves. Returns
        ``{"updated", "not_on_map"}`` summed over the batches, with ``layout_id``, ``layout3_id`` and ``flat``
        as in ``upload_coordinates``.

        With no coordinates one empty request is still sent: it stores nothing, and the server answers it
        as it would the real one where the caller has no edit level (403) or the server is older than 3D
        layouts (404). ``compute_visualization(dims=3)`` asks that before its fit.
        """
        summed = {"updated": 0, "not_on_map": 0}
        params = {"field_name": field_name}
        if map_dims is not None:
            params["map_dims"] = map_dims
        for i in range(0, max(len(coordinates), 1), batch_size):
            resp = self.session.post(
                f"{self.base_url}/datasets/{dataset_id}/embeddings/coordinates3",
                params=params,
                json=(
                    coordinates[i : i + batch_size]
                    if flat_projection is None
                    else {"places": coordinates[i : i + batch_size], "flat_projection": list(flat_projection)}
                ),
            )
            _raise_for_status(resp)
            answer = resp.json()
            summed["updated"] += answer["updated"]
            summed["not_on_map"] += answer["not_on_map"]
            summed.update(_map_after(answer))
        return summed

    def layout_complete(self, dataset_id, field_name, map_dims, layout_id=None, layout3_id=None) -> dict:
        """A fit's last call, after all its uploads: ``map_dims`` is the setting it started with, and the ids are
        those its uploads were answered with, None for a layout it did not store. The server drops what the
        setting does not keep and ranks the map. Returns ``{"dropped", "reason", "removed", "ranked"}``."""
        resp = self.session.post(
            f"{self.base_url}/datasets/{dataset_id}/embeddings/layout-complete",
            json={"field_name": field_name, "map_dims": map_dims, "layout_id": layout_id, "layout3_id": layout3_id},
            timeout=(10, 3600),
        )
        _raise_for_status(resp)
        return resp.json()

    def get_map_state(self, dataset_id, field_name) -> dict:
        """A field's map: its current model (``model_id``, ``artifact_location``/``artifact_path``,
        ``artifact_checksum``) when it has scheduled re-fits, ``refitted_at``, and ``active`` while a
        re-fit runs."""
        resp = self.session.get(
            f"{self.base_url}/datasets/{dataset_id}/embeddings/map-state",
            params={"field_name": field_name},
        )
        _raise_for_status(resp)
        return resp.json()

    def list_schedules(self, dataset_id) -> list:
        """The dataset's schedules (Jobs panel → Schedules), each with its last and next run."""
        resp = self.session.get(f"{self.base_url}/datasets/{dataset_id}/schedules")
        _raise_for_status(resp)
        return resp.json()["items"]

    def create_schedule(self, dataset_id, target, *, job_type="map_refit", **rule) -> dict:
        """Add a schedule. ``rule``: enabled, frequency ('daily'/'weekly'), weekday (0 = Sunday),
        time ('HH:MM'), timezone, min_new_samples, min_days_between (None drops a condition),
        window_minutes (a run starts only this long after its time). Defaults: weekly on Sunday
        (weekday 0) at 03:00 UTC, only when >= 20,000 new samples, no minimum gap
        (min_days_between None; with one, the next check is the first time the gap allows), within
        180 minutes, off."""
        resp = self.session.post(
            f"{self.base_url}/datasets/{dataset_id}/schedules",
            json={"job_type": job_type, "target": target, **rule},
        )
        _raise_for_status(resp)
        return resp.json()

    def update_schedule(self, dataset_id, schedule_id, **changes) -> dict:
        """Change a schedule's rule or switch it on/off; unspecified settings keep their values."""
        current = next((item for item in self.list_schedules(dataset_id) if item["id"] == schedule_id), None)
        if current is None:
            raise ValueError(f"Dataset {dataset_id} has no schedule {schedule_id}")
        keys = (
            "enabled",
            "frequency",
            "weekday",
            "time",
            "timezone",
            "min_new_samples",
            "min_days_between",
            "window_minutes",
        )
        body = {key: current[key] for key in keys}
        body.update(changes)
        resp = self.session.put(f"{self.base_url}/datasets/{dataset_id}/schedules/{schedule_id}", json=body)
        _raise_for_status(resp)
        return resp.json()

    def delete_schedule(self, dataset_id, schedule_id) -> None:
        resp = self.session.delete(f"{self.base_url}/datasets/{dataset_id}/schedules/{schedule_id}")
        _raise_for_status(resp)

    def run_schedule(self, dataset_id, schedule_id) -> Job:
        """Queue the schedule's job now, ignoring its conditions; returns the (new or already running) Job."""
        resp = self.session.post(f"{self.base_url}/datasets/{dataset_id}/schedules/{schedule_id}/run")
        _raise_for_status(resp)
        return Job(self, resp.json()["job_id"])

    def hold_map_placement(self, dataset_id, field_name) -> dict:
        """Hold the server's placement of new samples on a map while a full layout of it is written; call again
        within ``renew_seconds`` to keep it. ``held_until`` is null for a field without a map."""
        resp = self.session.put(
            f"{self.base_url}/datasets/{dataset_id}/embeddings/placement-hold",
            params={"field_name": field_name},
        )
        _raise_for_status(resp)
        return resp.json()

    def release_map_placement(self, dataset_id, field_name) -> None:
        """Release a hold on a map's placement (hold_map_placement)."""
        resp = self.session.delete(
            f"{self.base_url}/datasets/{dataset_id}/embeddings/placement-hold",
            params={"field_name": field_name},
        )
        _raise_for_status(resp)

    def recompute_viz_rank(self, dataset_id, field_name, full=True) -> dict:
        """Recompute the even-coverage scatter sample-priority (viz_cell_rank) for a
        field, so the visualization query is a fast index range scan. Call after
        projecting coords: full=True after a full reduce (re-rank everything),
        full=False remains a compatibility call; coordinate writes already rank
        new points in ranked fields."""
        resp = self.session.post(
            f"{self.base_url}/datasets/{dataset_id}/embeddings/recompute-viz-rank",
            params={"field_name": field_name, "full": "true" if full else "false"},
            timeout=(10, 1800),
        )
        _raise_for_status(resp)
        return resp.json()

    def create_concept(
        self,
        dataset_id,
        name,
        seed_ids=None,
        embedding_field="clip",
        kind="seed",
        neg_ids=None,
        prompt=None,
        weight=None,
        bias=0.0,
        threshold=None,
        spec=None,
        *,
        wait=True,
        timeout=1800,
    ):
        """Create an embedding "concept" (a linear direction w → a calibrated [0,1] per-sample
        score). kind='seed' averages seed_ids into w; kind='probe' fits a logistic boundary on
        seed_ids (positives) vs neg_ids or a random background; kind='text' CLIP-encodes
        `prompt` (server-side; on a 501 the SDK encodes locally instead). Advanced: pass a raw
        `weight` vector. Returns the concept + a preview count at the threshold.

        Scoring runs as a server job; this waits for it (``timeout`` seconds, which never cancels
        the job). ``wait=False`` returns the :class:`Job` instead."""
        payload = {
            "name": name,
            "embedding_field": embedding_field,
            "kind": kind,
            "bias": bias,
        }
        if threshold is not None:
            # Omitted -> the server derives a sane default from the score range; a hardcoded
            # 0.5 matched essentially the whole dataset for text concepts (cosine ~0.55-0.65).
            payload["threshold"] = threshold
        if seed_ids is not None:
            payload["seed_ids"] = list(seed_ids)
        if neg_ids is not None:
            payload["neg_ids"] = list(neg_ids)
        if prompt is not None:
            payload["prompt"] = prompt
        if weight is not None:
            payload["weight"] = list(weight)
        if spec is not None:
            payload["spec"] = spec
        params = self._wait_params(wait, timeout)
        resp = self.session.post(
            f"{self.base_url}/datasets/{dataset_id}/concepts",
            json=payload,
            params=params,
            timeout=(10, 1800),
        )
        if resp.status_code == 501 and prompt is not None:
            # Server can't encode text — encode locally and resubmit as a raw weight
            # (kind stays 'text'; the prompt is kept in spec for provenance).
            import warnings as _w

            from .text import encode_text

            _w.warn(
                "Server has no text encoder; encoding the concept prompt locally with "
                "clip-ViT-B-32 — ensure the field was embedded with a compatible CLIP checkpoint.",
                stacklevel=2,
            )

            payload.pop("prompt", None)
            payload["weight"] = encode_text(prompt)
            payload.setdefault("spec", {})["prompt"] = prompt
            resp = self.session.post(
                f"{self.base_url}/datasets/{dataset_id}/concepts",
                json=payload,
                params=params,
                timeout=(10, 1800),
            )
        return self._job_result(resp, wait=wait, timeout=timeout)

    def list_concepts(self, dataset_id) -> list:
        """List the concepts saved on a dataset."""
        resp = self.session.get(f"{self.base_url}/datasets/{dataset_id}/concepts")
        _raise_for_status(resp)
        return resp.json()

    def concept_preview(self, dataset_id, concept_id, op=">", threshold=0.5) -> dict:
        """Count of samples passing `score <op> threshold` (index-fast; for slider tuning)."""
        resp = self.session.get(
            f"{self.base_url}/datasets/{dataset_id}/concepts/{concept_id}/preview",
            params={"op": op, "threshold": threshold},
        )
        _raise_for_status(resp)
        return resp.json()

    def rescore_concept(self, dataset_id, concept_id, full=True, *, wait=True, timeout=1800):
        """Rescore a concept (full rebuild, or incremental for new/replaced/removed vectors).
        Returns {concept_id, scored} after waiting on the server job; ``wait=False`` returns the Job."""
        resp = self.session.post(
            f"{self.base_url}/datasets/{dataset_id}/concepts/{concept_id}/rescore",
            params={"full": "true" if full else "false", **self._wait_params(wait, timeout)},
            timeout=(10, 1800),
        )
        return self._job_result(resp, wait=wait, timeout=timeout)

    def refine_concept(
        self,
        dataset_id,
        concept_id,
        keep_ids=None,
        exclude_ids=None,
        threshold=None,
        self_train=False,
        *,
        wait=True,
        timeout=1800,
    ):
        """Active-learning refine from boundary corrections: keep_ids → negatives ("don't
        exclude"), exclude_ids → positives ("exclude / more like this"). The concept becomes a
        weighted probe and is rescored. Pass the current `threshold` to preserve the cut level;
        `self_train=True` also weakly-labels the current hidden/kept split. Waits on the server
        job; ``wait=False`` returns the Job."""
        payload: Dict[str, Any] = {"self_train": bool(self_train)}
        if keep_ids is not None:
            payload["keep_ids"] = list(keep_ids)
        if exclude_ids is not None:
            payload["exclude_ids"] = list(exclude_ids)
        if threshold is not None:
            payload["threshold"] = threshold
        resp = self.session.post(
            f"{self.base_url}/datasets/{dataset_id}/concepts/{concept_id}/refine",
            json=payload,
            params=self._wait_params(wait, timeout),
            timeout=(10, 1800),
        )
        return self._job_result(resp, wait=wait, timeout=timeout)

    def rebuild_concept(
        self,
        dataset_id,
        concept_id,
        seed_ids=None,
        weight=None,
        threshold=None,
        *,
        wait=True,
        timeout=1800,
    ):
        """Overwrite-in-place: regenerate w from new seeds/weight (then full rescore in a server
        job), or — if only threshold is given — retune the saved default cut with no rescore
        (always synchronous). ``wait=False`` returns the Job of a rescore."""
        payload = {}
        if seed_ids is not None:
            payload["seed_ids"] = list(seed_ids)
        if weight is not None:
            payload["weight"] = list(weight)
        if threshold is not None:
            payload["threshold"] = threshold
        resp = self.session.post(
            f"{self.base_url}/datasets/{dataset_id}/concepts/{concept_id}/rebuild",
            json=payload,
            params=self._wait_params(wait, timeout),
            timeout=(10, 1800),
        )
        return self._job_result(resp, wait=wait, timeout=timeout)

    def delete_concept(self, dataset_id, concept_id) -> dict:
        """Delete a concept (its materialized scores cascade-delete)."""
        resp = self.session.delete(f"{self.base_url}/datasets/{dataset_id}/concepts/{concept_id}")
        _raise_for_status(resp)
        return resp.json()

    def update_sample(
        self,
        dataset_id,
        sample_id,
        tags=None,
        metadata=None,
        remove_metadata_keys=None,
        location=None,
        heading=None,
        array_fields=None,
    ):
        """
        Update a single sample's tags, metadata, and/or location.

        Args:
            dataset_id: Dataset ID
            sample_id: Sample ID to update
            tags: If provided, replaces all existing tags
            metadata: If provided, merges with existing metadata
            remove_metadata_keys: If provided, these top-level keys are removed
                from metadata after the merge. Combine with ``metadata`` to do
                an authoritative replace of a subset of keys (add/update some,
                drop others) without touching unrelated keys.
            location: If provided, replaces location (GeoJSON or tuple)
            heading: If provided, replaces heading

        Returns:
            dict: Update confirmation
        """
        payload = {}
        if tags is not None:
            payload["tags"] = tags
        if metadata is not None:
            payload["metadata"] = metadata
        if remove_metadata_keys is not None:
            payload["remove_metadata_keys"] = list(remove_metadata_keys)
        if location is not None:
            if isinstance(location, (tuple, list)) and len(location) == 2:
                payload["location"] = {"type": "Point", "coordinates": [location[0], location[1]]}
            else:
                payload["location"] = location
        if heading is not None:
            payload["heading"] = heading
        if array_fields is not None:
            payload["array_fields"] = array_fields

        resp = self.session.patch(f"{self.base_url}/datasets/{dataset_id}/samples/{sample_id}", json=payload)
        _raise_for_status(resp)
        return resp.json()

    @staticmethod
    def _wait_params(wait, timeout):
        """Validate a job wait before submitting; ``wait=False`` asks the server for 202 at once."""
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError('timeout must be finite and positive')
        return {} if wait else {'wait': 'false'}

    def _job_result(self, response, *, wait=True, timeout=1800):
        """Endpoints that run a server job answer within about five seconds: the final JSON
        (unchanged shape), or 202 {job_id, state}. Waiting returns that same JSON from the job;
        a wait timeout raises JobTimeout and never cancels the job."""
        _raise_for_status(response)
        if response.status_code != 202:
            return response.json()
        job = Job(self, response.json()['job_id'])
        return job.wait(timeout=timeout) if wait else job

    def _bulk_result(self, response, *, wait=True, timeout=1800):
        _raise_for_status(response)
        result = response.json()
        _warn_stale_lassos(result, stacklevel=4)
        if 'job_id' not in result:
            return result
        job = Job(self, result['job_id'])
        return job.wait(timeout=timeout) if wait else job

    def bulk_delete_samples(
        self,
        dataset_id,
        sample_ids=None,
        *,
        filters=None,
        selection_token=None,
        excluded_ids=None,
        wait=True,
        timeout=1800,
    ):
        """Delete a captured target; cancellation retains already deleted chunks (needs edit). Deleting an image
        deletes its object samples (``objects_deleted`` in the result, apart from ``deleted_count``)."""
        payload = {
            'sample_ids': list(sample_ids or []),
            'filters': filters,
            'selection_token': selection_token,
            'excluded_ids': excluded_ids or [],
        }
        response = self.session.post(
            f'{self.base_url}/datasets/{dataset_id}/samples/bulk-delete',
            json=payload,
            timeout=(10, 30),
        )
        return self._bulk_result(response, wait=wait, timeout=timeout)

    def find_unlinked_objects(self, dataset_id) -> dict:
        """The object samples with no image, by kind: ``{'total', 'kinds': {...}, 'linkable', 'linked', 'mirror',
        'filter'}``. For a user who may edit the dataset, objects whose image is there but not linked yet are linked
        first."""
        resp = self.session.post(f'{self.base_url}/datasets/{dataset_id}/objects/unlinked')
        _raise_for_status(resp)
        return resp.json()

    def delete_unlinked_objects(self, dataset_id, kinds=('image_gone',), *, wait=True, timeout=1800):
        """Delete the object samples with no image of these kinds (needs edit; refused on a mirror), as a bulk
        delete job. By default only those whose image is gone. With none to delete there is no job."""
        response = self.session.post(
            f'{self.base_url}/datasets/{dataset_id}/objects/unlinked/delete',
            json={'kinds': list(kinds)},
            timeout=(10, 30),
        )
        return self._bulk_result(response, wait=wait, timeout=timeout)

    def delete_embeddings(
        self,
        dataset_id,
        field_name,
        sample_ids=None,
        *,
        filters=None,
        selection_token=None,
        excluded_ids=None,
        wait=True,
        timeout=1800,
    ):
        """Delete one embedding field's vectors for a target (needs edit).

        ``sample_ids`` are sent DELETE_EMBEDDINGS_IDS_PER_REQUEST at a time, each as its own server job run to
        completion before the next; the result is ``{'deleted': n}`` over all of them. With more than one
        request ``wait=False`` is refused, because there is no single job to return. Without ``sample_ids``,
        ``filters`` or ``selection_token`` the call raises; ``filters={}`` targets every sample of the dataset.
        """
        url = f'{self.base_url}/datasets/{dataset_id}/embeddings/{field_name}/delete'
        if sample_ids is None and filters is None and selection_token is None:
            raise ValueError('Give sample_ids, filters or selection_token (filters={} for every sample)')
        if sample_ids is not None and (filters is not None or selection_token is not None):
            raise ValueError('Give either sample_ids or filters/selection_token, not both')
        sample_ids = [int(sample_id) for sample_id in sample_ids or []]
        if not sample_ids and filters is None and selection_token is None:
            return {'deleted': 0}  # an empty id list selects nothing
        chunks = [
            sample_ids[start : start + DELETE_EMBEDDINGS_IDS_PER_REQUEST]
            for start in range(0, len(sample_ids), DELETE_EMBEDDINGS_IDS_PER_REQUEST)
        ] or [[]]
        if len(chunks) > 1 and not wait:
            raise ValueError(
                f'{len(sample_ids)} sample_ids need {len(chunks)} requests, which wait=False cannot return as one '
                'Job; use wait=True, or call delete_embeddings with at most '
                f'{DELETE_EMBEDDINGS_IDS_PER_REQUEST} ids per call',
            )
        deleted = 0
        for chunk in chunks:
            payload = {
                'sample_ids': chunk,
                # The ids are the exact membership: the target filter is only for an id-free request.
                'filters': None if chunk else filters,
                'selection_token': selection_token,
                'excluded_ids': excluded_ids or [],
            }
            response = self.session.post(url, json=payload, timeout=(10, 30))
            result = self._bulk_result(response, wait=wait, timeout=timeout)
            if len(chunks) == 1:
                return result
            deleted += result['deleted']
        return {'deleted': deleted}

    def resume_bulk_job(self, job_id, *, wait=True, timeout=1800):
        response = self.session.post(f'{self.base_url}/jobs/{job_id}/resume', timeout=(10, 30))
        return self._bulk_result(response, wait=wait, timeout=timeout)

    def discard_bulk_job(self, job_id):
        """Give up a cancelled/failed bulk job: completed chunks stay, the rest never runs."""
        response = self.session.post(f'{self.base_url}/jobs/{job_id}/discard', timeout=(10, 30))
        _raise_for_status(response)
        return response.json()

    def bulk_tag_samples(
        self,
        dataset_id,
        sample_ids=None,
        add_tags=None,
        remove_tags=None,
        *,
        filters=None,
        selection_token=None,
        excluded_ids=None,
        field_name='tags',
        wait=True,
        timeout=1800,
    ):
        """
        Add or remove tags from multiple samples at once.

        Args:
            dataset_id: Dataset ID
            sample_ids: List of sample IDs to update
            add_tags: Tags to add to all samples
            remove_tags: Tags to remove from all samples

        Returns:
            dict: Update confirmation with count
        """
        payload = {
            "sample_ids": list(sample_ids or []),
            "add_tags": add_tags or [],
            "remove_tags": remove_tags or [],
            'filters': filters,
            'selection_token': selection_token,
            'excluded_ids': excluded_ids or [],
            'field_name': field_name,
            'background': not wait,
        }

        resp = self.session.post(f"{self.base_url}/datasets/{dataset_id}/samples/bulk-tag", json=payload)
        return self._bulk_result(resp, wait=wait, timeout=timeout)

    def bulk_set_metadata(
        self,
        dataset_id,
        sample_ids=None,
        metadata=None,
        remove_metadata_keys=None,
        updates=None,
        *,
        filters=None,
        selection_token=None,
        excluded_ids=None,
        wait=True,
        timeout=1800,
    ):
        """Merge metadata onto many samples in one request (bulk update_sample).

        Two modes:
          - same value: pass ``sample_ids`` + ``metadata`` (shallow-merged into
            each), with optional ``remove_metadata_keys`` dropped after merge.
          - per sample: pass ``updates=[{"sample_id": id, "metadata": {...}}]``
            to merge each sample with its own patch (e.g. per-sample scores).

        Returns {"updated_count": N, ...}.
        """
        payload: dict[str, Any]
        if updates is not None:
            payload = {"updates": list(updates)}
        else:
            payload = {"sample_ids": list(sample_ids or [])}
            if metadata is not None:
                payload["metadata"] = metadata
            if remove_metadata_keys is not None:
                payload["remove_metadata_keys"] = list(remove_metadata_keys)
        payload.update(
            filters=filters,
            selection_token=selection_token,
            excluded_ids=excluded_ids or [],
            background=not wait,
        )
        resp = self.session.post(
            f"{self.base_url}/datasets/{dataset_id}/samples/bulk-set",
            json=payload,
        )
        return self._bulk_result(resp, wait=wait, timeout=timeout)

    def refresh_stats(self, dataset_id, *, wait=True, timeout=1800, force=False):
        """Refresh captured committed work, or return a durable Job when wait=False.

        New arrivals do not extend this barrier. force=True rebuilds all blocks.
        A waiting timeout leaves the server job running and includes its ID.
        """
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError('timeout must be finite and positive')
        resp = self.session.post(
            f"{self.base_url}/datasets/{dataset_id}/refresh-stats",
            params={'wait': 'false', 'force': str(force).lower()},
            timeout=(10, 30),
        )
        _raise_for_status(resp)
        job = Job(self, resp.json()['job_id'])
        return job.wait(timeout=timeout) if wait else job

    def aggregate(self, dataset_id, aggregations, filters=None):
        """Run one or more aggregations server-side in a single request.

        Args:
            dataset_id: Dataset ID
            aggregations: list of {"field": str, "op": str, ...}. Counts:
                count, with_value (the samples that have the field). Numeric
                ops: sum, mean, std, min, max, bounds, quantiles (+ optional
                "quantiles": [..]), histogram (+ optional "bins"). Categorical
                ops: count_values, distinct, distinct_count, values (+ optional
                "limit"; uncapped by default). The operations on one field are
                answered from one read of the samples where one read can.
            filters: optional filter dict to scope the aggregation.

        Returns:
            list of result dicts (one per aggregation, in order).
        """
        payload = {"aggregations": aggregations}
        if filters:
            payload["filters"] = filters
        resp = self.session.post(f"{self.base_url}/datasets/{dataset_id}/aggregate", json=payload)
        _raise_for_status(resp)
        return resp.json().get("results", [])

    def similarity_search(
        self,
        dataset_id: int,
        sample_id: Optional[int] = None,
        vector: Optional[list] = None,
        text: Optional[str] = None,
        field_name: str = "clip",
        limit: int = 50,
        filters: Optional[dict] = None,
    ):
        """
        Search for similar samples using vector similarity.

        Args:
            dataset_id: Dataset ID to search in
            sample_id: Find samples similar to this sample's embedding
            vector: Alternatively, provide a raw embedding vector
            text: Alternatively, a natural-language prompt. Encoded server-side
                (CLIP text tower); if the server lacks transformers (501), the
                SDK encodes locally via sentence-transformers instead.
            field_name: Embedding field to use (default: "clip")
            limit: Maximum results to return
            filters: Optional filters to scope the search

        Returns:
            List of similar samples with distance scores
        """
        payload: Dict[str, Any] = {"dataset_id": dataset_id, "field_name": field_name, "limit": limit}

        if sample_id is not None:
            payload["sample_id"] = sample_id
        elif vector is not None:
            payload["vector"] = vector
        elif text is not None:
            payload["text"] = text
        else:
            raise ValueError("Either sample_id, vector, or text must be provided")

        if filters:
            payload["filters"] = filters

        resp = self.session.post(f"{self.base_url}/search", json=payload)
        if resp.status_code == 501 and text is not None:
            # Server can't encode text (no transformers there) — encode locally with the
            # same default checkpoint and retry as a plain vector search.
            import warnings as _w

            from .text import encode_text

            _w.warn(
                "Server has no text encoder; encoding locally with clip-ViT-B-32. If this field "
                "was embedded with a DIFFERENT checkpoint, results will be wrong — install "
                "transformers server-side so the field's registered model is used.",
                stacklevel=2,
            )

            payload.pop("text", None)
            payload["vector"] = encode_text(text)
            resp = self.session.post(f"{self.base_url}/search", json=payload)
        _raise_for_status(resp)
        return resp.json()

    def get_embedding_field_inventory(self, dataset_id) -> list:
        """Every embedding field actually stored, with per-field counts.

        Use this for data movement/auditing. ``get_embedding_fields`` answers the SCATTER's
        question — only fields with computed coords, with patch fields collapsed into pseudo
        scale names that match no row — so it silently omits embedded-but-unprojected fields.

        Returns:
            [{"field_name": str, "count": int}, ...]
        """
        resp = self.session.get(f"{self.base_url}/datasets/{dataset_id}/embeddings/field-inventory")
        _raise_for_status(resp)
        return resp.json()

    def register_field_model(self, dataset_id, field_name, model, force=False) -> dict:
        """Record which checkpoint produced ``field_name`` (field-global registry).

        Text search/concepts consult this to pick the matching CLIP text tower and
        to refuse text-less models (DINO etc.). ``compute_embeddings`` registers
        automatically; call this once per field when ingesting your own vectors.

        Args:
            force: overwrite an existing, DIFFERENT registration. Without it the server 409s,
                which is the right default — silently re-pointing a field's model would make
                text search use the wrong text tower for vectors already stored.
        """
        resp = self.session.post(
            f"{self.base_url}/datasets/{dataset_id}/embeddings/field-model",
            json={"field_name": field_name, "model": model, "force": force},
        )
        _raise_for_status(resp)
        return resp.json()

    def patch_similarity_search(
        self,
        dataset_id: int,
        sample_id: int,
        field_name: str = "clip",
        patch_scale: str = "4x4",
        patch_row: int = 0,
        patch_col: int = 0,
        limit: int = 50,
        filters: Optional[dict] = None,
    ):
        """Search for images with patches similar to a selected patch.

        Returns the best-matching patch per image with its grid position.
        """
        payload: Dict[str, Any] = {
            "dataset_id": dataset_id,
            "sample_id": sample_id,
            "field_name": field_name,
            "patch_scale": patch_scale,
            "patch_row": patch_row,
            "patch_col": patch_col,
            "limit": limit,
        }
        if filters:
            payload["filters"] = filters

        resp = self.session.post(f"{self.base_url}/search/patches", json=payload)
        _raise_for_status(resp)
        return resp.json()

    def upload_hashes(self, dataset_id, hashes: list):
        """Upload pre-computed image hashes.

        Args:
            dataset_id: Dataset ID
            hashes: List of dicts with keys: sample_id, field_name, hash_hex
        """
        resp = self.session.post(
            f"{self.base_url}/datasets/{dataset_id}/hashes/upload",
            json=hashes,
        )
        _raise_for_status(resp)
        return resp.json()

    def export_hashes(self, dataset_id, field_name, after_id=0, limit=10000):
        """Read back a page of stored hashes for one field, keyset-paginated.

        The counterpart to ``upload_hashes``. Pass ``after_id`` = the last ``sample_id`` of the
        previous page; rows come back ordered by ``sample_id``, so a page shorter than ``limit``
        means you have reached the end. ``get_hash_fields()`` gives the per-field total, so a
        paging caller never needs a COUNT of its own.

        Returns:
            dict with ``items``: [{sample_id, field_name, hash_hex}, ...]
        """
        resp = self.session.get(
            f"{self.base_url}/datasets/{dataset_id}/hashes/export",
            params={"field_name": field_name, "after_id": after_id, "limit": limit},
        )
        _raise_for_status(resp)
        return resp.json()

    def get_hashes_by_ids(self, dataset_id, sample_ids, field_names) -> dict:
        """Stored hashes for specific samples: ``{sample_id: {field_name: hash_hex}}``.

        The subset counterpart to ``export_hashes``. At most 10,000 sample ids per request.
        """
        resp = self.session.post(
            f"{self.base_url}/datasets/{dataset_id}/hashes/by-ids",
            json={"sample_ids": list(sample_ids), "field_names": list(field_names)},
        )
        _raise_for_status(resp)
        out: dict = {}
        for item in resp.json()["items"]:
            out.setdefault(item["sample_id"], {})[item["field_name"]] = item["hash_hex"]
        return out

    def lookup_samples(self, dataset_id, field: str, values: list) -> dict:
        """Fast bulk lookup: metadata field values -> sample IDs.

        Args:
            dataset_id: Dataset ID
            field: Metadata field name to match on (e.g. 'source_id')
            values: List of values to look up

        Returns:
            Dict mapping field values to sample IDs
        """
        result = {}
        batch_size = 10000
        total = len(values)
        for i in range(0, total, batch_size):
            batch = values[i : i + batch_size]
            resp = self.session.post(
                f"{self.base_url}/datasets/{dataset_id}/samples/lookup",
                json={"field": field, "values": batch},
                timeout=180,
            )
            _raise_for_status(resp)
            result.update(resp.json())
            print(f"  Lookup: {min(i + batch_size, total)}/{total} ({len(result)} matched)", end='\r')
        print()
        return result

    # --- Dataset metadata ---

    def get_auth_cookies(self) -> dict:
        """Get a copy of the current auth cookies for use in separate sessions."""
        return dict(self.session.cookies)

    def clone(self) -> "Client":
        """A new Client with its own session (e.g. for another thread) and the same credentials.

        Copies the cookies, headers and the explicit Bearer auth, so a token set with
        ``set_token()`` keeps winning over a ``~/.netrc`` entry in the copy too.
        """
        copy = Client(base_url=self.base_url, timeout=self.session._default_timeout)
        copy.session.cookies.update(self.get_auth_cookies())
        copy.session.headers.update(self.session.headers)
        copy.session.auth = self.session.auth
        return copy

    def get_dataset_by_id(self, dataset_id) -> dict:
        """Fetch a single dataset by ID."""
        resp = self.session.get(f"{self.base_url}/datasets/{dataset_id}")
        _raise_for_status(resp)
        return resp.json()

    def update_dataset(self, dataset_id, **kwargs) -> dict:
        """Update dataset settings (name, description, media_fields, segmentation_config, map_dims, etc.)."""
        resp = self.session.patch(f"{self.base_url}/datasets/{dataset_id}", json=kwargs)
        _raise_for_status(resp)
        return resp.json()

    # --- Sample deletion ---

    def delete_sample(self, dataset_id, sample_id) -> dict:
        """Delete a single sample from a dataset. Deleting an image deletes its object samples: ``objects_deleted``
        in the answer says how many."""
        resp = self.session.delete(f"{self.base_url}/datasets/{dataset_id}/samples/{sample_id}")
        _raise_for_status(resp)
        return resp.json()

    # --- Schema & field management ---

    def get_schema(self, dataset_id, filters=None, lightning_mode=True) -> list:
        """Get dataset field schema with stats."""
        params = {"lightning_mode": lightning_mode}
        if filters:
            import json

            params["filters"] = json.dumps(filters, default=_json_value)
        resp = self.session.get(f"{self.base_url}/datasets/{dataset_id}/schema", params=params)
        _raise_for_status(resp)
        return resp.json()

    def set_class_rule(self, dataset_id, field_name, rule) -> dict:
        """A class-probability field's default rule (None removes it: argmax)."""
        resp = self.session.put(
            f"{self.base_url}/datasets/{dataset_id}/class-rules/{quote(field_name, safe='')}",
            json={"rule": rule},
        )
        _raise_for_status(resp)
        return resp.json()

    def set_field_type(self, dataset_id, field_name, field_type, *, wait=True, timeout=3600) -> dict:
        """Change a metadata field's type. A stored value that converts to the new type is converted (a text written
        as a plain decimal number to a number, "true" and "false" to yes/no); one that neither fits nor converts
        refuses the change (HTTPError 422, ``type_change_refused``: how many, and one sample), and nothing changes.

        Types: unknown, boolean, number, string, datetime, list, object (unknown only while no value is stored).
        Remove a field's index before changing its type; native/system fields cannot change type. A change with many
        values to convert runs in a server job: this waits for it and returns the same answer
        (``{"field_name", "field_type", "converted"}``); ``wait=False`` returns the Job.
        """
        params = self._wait_params(wait, timeout)
        url = f"{self.base_url}/datasets/{dataset_id}/fields/{field_name}/type"
        if params:
            resp = self.session.patch(url, json={"field_type": field_type}, params=params)
        else:
            resp = self.session.patch(url, json={"field_type": field_type})
        return self._job_result(resp, wait=wait, timeout=timeout)

    def set_field_description(self, dataset_id, field_name, description=None, unit=None) -> dict:
        """Say what a field means: its description (at most 1,000 characters) and unit (at most 40). Needs edit.

        Only the arguments given are changed; ``""`` clears one, and a field the server describes by default gets
        that description back. Returns the field's ``description``, ``unit``, ``values_private`` and
        ``description_source`` (``"set"``, ``"default"`` or None), as the schema shows them.
        """
        body = {key: value for key, value in (("description", description), ("unit", unit)) if value is not None}
        resp = self.session.patch(
            f"{self.base_url}/datasets/{dataset_id}/fields/{quote(field_name, safe='')}/description",
            json=body,
        )
        _raise_for_status(resp)
        return resp.json()

    def promote_field(self, dataset_id, field_name, *, wait=True, timeout=3600):
        """Promote a field (adds index for faster filtering). The index builds in a server job;
        this waits for it and returns {message}. ``wait=False`` returns the Job."""
        resp = self.session.post(
            f"{self.base_url}/datasets/{dataset_id}/fields/{field_name}/promote",
            params=self._wait_params(wait, timeout),
        )
        return self._job_result(resp, wait=wait, timeout=timeout)

    def demote_field(self, dataset_id, field_name, *, wait=True, timeout=3600):
        """Demote a field (removes its index online, in a server job); this waits for it and returns
        {message}. ``wait=False`` returns the Job."""
        resp = self.session.post(
            f"{self.base_url}/datasets/{dataset_id}/fields/{field_name}/demote",
            params=self._wait_params(wait, timeout),
        )
        return self._job_result(resp, wait=wait, timeout=timeout)

    def rename_field(self, dataset_id, field_name, new_name, *, wait=True, timeout=1800, overwrite=False):
        """Rename a metadata key across every sample."""
        resp = self.session.post(
            f"{self.base_url}/datasets/{dataset_id}/fields/{field_name}/rename",
            json={"new_name": new_name, "overwrite": overwrite, "background": not wait},
        )
        return self._bulk_result(resp, wait=wait, timeout=timeout)

    def clone_field(self, dataset_id, field_name, new_name, *, wait=True, timeout=1800, overwrite=False):
        """Copy a metadata key into a new key on every sample."""
        resp = self.session.post(
            f"{self.base_url}/datasets/{dataset_id}/fields/{field_name}/clone",
            json={"new_name": new_name, "overwrite": overwrite, "background": not wait},
        )
        return self._bulk_result(resp, wait=wait, timeout=timeout)

    def clear_field(self, dataset_id, field_name, *, wait=True, timeout=1800):
        """Remove a metadata key from every sample."""
        resp = self.session.post(
            f"{self.base_url}/datasets/{dataset_id}/fields/{field_name}/clear",
            params={"background": str(not wait).lower()},
        )
        return self._bulk_result(resp, wait=wait, timeout=timeout)

    def set_field_display_type(self, dataset_id, field_name, display_type) -> dict:
        """Set the display type for a field (e.g., 'enum' for dropdowns on numeric fields)."""
        resp = self.session.post(
            f"{self.base_url}/datasets/{dataset_id}/fields/{field_name}/display-type",
            json={"display_type": display_type},
        )
        _raise_for_status(resp)
        return resp.json()

    # --- Array fields ---

    def create_array_field(self, dataset_id, name, *, wait=True, timeout=3600) -> dict:
        """Create a list field kept in a column of its own (a TEXT[] column of samples), or register one another
        dataset made. When another dataset made it and this one is large, the server makes it this dataset's in a job
        (its empty lists from before become never set first); this waits for the job and returns {message, created}.
        ``wait=False`` returns the Job instead when the server answers with one."""
        resp = self.session.post(
            f"{self.base_url}/datasets/{dataset_id}/array-fields",
            json={"field_name": name},
            params=self._wait_params(wait, timeout),
        )
        return self._job_result(resp, wait=wait, timeout=timeout)

    def list_array_fields(self, dataset_id) -> list:
        """List all dynamic array fields on a dataset."""
        resp = self.session.get(f"{self.base_url}/datasets/{dataset_id}/array-fields")
        _raise_for_status(resp)
        return resp.json()

    # --- Views ---

    def create_view(self, dataset_id, name, content, description=None, is_public=False, username=None) -> dict:
        """Create a saved view on a dataset."""
        payload = {"name": name, "content": content, "is_public": is_public}
        if description:
            payload["description"] = description
        if username:
            payload["username"] = username
        resp = self.session.post(f"{self.base_url}/datasets/{dataset_id}/views", json=payload)
        _raise_for_status(resp)
        return resp.json()

    def parse_filter_query(self, dataset_id, query, current=None) -> dict:
        """Filter query text (docs/FILTER_QUERY.md) as filters, checked against the dataset's fields:
        {filters, parts, filter, reuse}. Raises ValueError with the line, column and any suggestion
        when the text doesn't fit the dataset."""
        resp = self.session.post(
            f"{self.base_url}/datasets/{dataset_id}/filter_query/parse",
            json={"query": query, "current": current or []},
        )
        if resp.status_code == 400:
            try:
                detail = resp.json().get("detail")
            except ValueError:
                detail = None
            if isinstance(detail, dict) and detail.get("errors"):
                suggestions = detail["errors"][0].get("suggestions") or []
                hint = f" (did you mean {' or '.join(repr(s) for s in suggestions)}?)" if suggestions else ""
                raise ValueError(f"{detail['message']}{hint}")
        _raise_for_status(resp)
        return resp.json()

    def list_views(self, dataset_id) -> list:
        """List saved views for a dataset."""
        resp = self.session.get(f"{self.base_url}/datasets/{dataset_id}/views")
        _raise_for_status(resp)
        return resp.json()

    def get_view_by_slug(self, slug) -> dict:
        """Get a saved view by its slug."""
        resp = self.session.get(f"{self.base_url}/views/{slug}")
        _raise_for_status(resp)
        return resp.json()

    def delete_view(self, view_id) -> dict:
        """Delete a saved view."""
        resp = self.session.delete(f"{self.base_url}/views/{view_id}")
        _raise_for_status(resp)
        return resp.json()

    # --- Versions ---

    def get_version_status(self, dataset_id) -> dict:
        """Get current version status (latest version + has_changes flag)."""
        resp = self.session.get(f"{self.base_url}/datasets/{dataset_id}/versions/status")
        _raise_for_status(resp)
        return resp.json()

    def create_version(
        self,
        dataset_id,
        name,
        description=None,
        include_metadata=True,
        created_at=None,
        created_by=None,
    ) -> dict:
        """Create a new dataset version snapshot. For history brought in from another system: ``created_at``, an
        ISO 8601 time with a UTC offset to date the version from instead of now, and ``created_by``, who made it
        instead of you."""
        payload = {"name": name, "include_metadata": include_metadata}
        if description:
            payload["description"] = description
        if created_at is not None:
            payload["created_at"] = created_at
        if created_by is not None:
            payload["created_by"] = created_by
        resp = self.session.post(f"{self.base_url}/datasets/{dataset_id}/versions", json=payload)
        _raise_for_status(resp)
        return resp.json()

    def list_versions(self, dataset_id) -> list:
        """List all versions of a dataset."""
        resp = self.session.get(f"{self.base_url}/datasets/{dataset_id}/versions")
        _raise_for_status(resp)
        return resp.json()

    def get_version(self, dataset_id, version_id, inferred_types=False) -> dict:
        """Get a specific version's details.

        Args:
            inferred_types: for a version saved before field records were kept, also list in its
                dataset_snapshot's fields each other key with the type the server infers from the version's samples
                (which reads them all). A server older than this ignores it and lists none.
        """
        url = f"{self.base_url}/datasets/{dataset_id}/versions/{version_id}"
        resp = self.session.get(url, params={"inferred_types": "true"}) if inferred_types else self.session.get(url)
        _raise_for_status(resp)
        return resp.json()

    def get_version_views(self, dataset_id, version_id) -> Optional[list]:
        """The saved views a version recorded, each with its name, description and content; None when it
        recorded none (it was made before versions recorded views, or is hash-only)."""
        resp = self.session.get(f"{self.base_url}/datasets/{dataset_id}/versions/{version_id}/views")
        _raise_for_status(resp)
        return resp.json()["views"]

    def delete_version(self, dataset_id, version_id) -> dict:
        """Delete a dataset version. Needs manage: it can't be brought back."""
        resp = self.session.delete(f"{self.base_url}/datasets/{dataset_id}/versions/{version_id}")
        _raise_for_status(resp)
        return resp.json()

    def get_current_diff(self, dataset_id, version_id) -> dict:
        """Get diff between current state and a version."""
        resp = self.session.get(f"{self.base_url}/datasets/{dataset_id}/versions/current-diff/{version_id}")
        _raise_for_status(resp)
        return resp.json()

    def get_current_diff_samples(self, dataset_id, version_id, change_type, limit=100, offset=0) -> list:
        """Get sample IDs for a specific change type in current diff."""
        resp = self.session.get(
            f"{self.base_url}/datasets/{dataset_id}/versions/current-diff/{version_id}/samples",
            params={"change_type": change_type, "limit": limit, "offset": offset},
        )
        _raise_for_status(resp)
        return resp.json()

    def get_version_diff(self, dataset_id, version_a, version_b) -> dict:
        """Get diff between two versions."""
        resp = self.session.get(f"{self.base_url}/datasets/{dataset_id}/versions/diff/{version_a}/{version_b}")
        _raise_for_status(resp)
        return resp.json()

    def revert_version(
        self,
        dataset_id,
        version_id,
        restore_deleted=False,
        exact_membership=False,
        restore_settings=False,
    ) -> dict:
        """Revert dataset to a specific version. Needs edit.

        restore_deleted=True also re-creates samples deleted since the version
        (from snapshot; embeddings/hashes must be backfilled — see get_missing).
        restore_settings=True also puts the dataset's settings back as the version recorded them.
        exact_membership=True also removes samples added since; an image added since goes with its object samples,
        and ``samples_removed`` counts them all.
        """
        resp = self.session.post(
            f"{self.base_url}/datasets/{dataset_id}/versions/{version_id}/revert",
            params={
                "restore_deleted": restore_deleted,
                "exact_membership": exact_membership,
                "restore_settings": restore_settings,
            },
        )
        _raise_for_status(resp)
        return resp.json()

    def get_version_samples(self, dataset_id, version_id, limit=100, offset=0, full=False, after_id=None) -> dict:
        """Get samples from a specific version snapshot."""
        resp = self.session.get(
            f"{self.base_url}/datasets/{dataset_id}/versions/{version_id}/samples",
            params={"limit": limit, "offset": offset, "full": full, "after_id": after_id},
        )
        _raise_for_status(resp)
        return resp.json()

    def query_version_samples(
        self,
        dataset_id,
        version_id,
        filters=None,
        fields=None,
        limit=1000,
        after_id=None,
    ) -> list:
        """One page of a version's samples matching ``filters`` (id order, keyset-paged by ``after_id``).

        ``fields`` limits what the server reads; None returns whole rows.
        """
        payload = {"filters": filters, "fields": fields, "limit": limit, "after_id": after_id}
        resp = self.session.post(
            f"{self.base_url}/datasets/{dataset_id}/versions/{version_id}/samples/query",
            json=payload,
        )
        _raise_for_status(resp)
        return resp.json()["items"]

    def aggregate_version(self, dataset_id, version_id, aggregations, filters=None):
        """Like ``aggregate`` but over a version's stored samples. Returns one result dict per aggregation."""
        resp = self.session.post(
            f"{self.base_url}/datasets/{dataset_id}/versions/{version_id}/aggregate",
            json={"aggregations": aggregations, "filters": filters},
        )
        _raise_for_status(resp)
        return resp.json().get("results", [])

    # --- Embeddings ---

    def get_embedding_fields(self, dataset_id) -> list:
        """List available embedding field names."""
        resp = self.session.get(f"{self.base_url}/datasets/{dataset_id}/embeddings/fields")
        _raise_for_status(resp)
        return resp.json()

    def get_coverage(self, dataset_id) -> dict:
        """Per-field present/missing counts for embeddings, hashes, and location."""
        resp = self.session.get(f"{self.base_url}/datasets/{dataset_id}/coverage")
        _raise_for_status(resp)
        return resp.json()

    def get_missing(self, dataset_id, kind, field=None, limit=1000, offset=0, after_id=None) -> dict:
        """Samples lacking a derived artifact (kind='embedding'|'hash'|'location').
        Returns {items: [{id, filepath}], total}. after_id lists only samples with id > after_id."""
        params = {"kind": kind, "limit": limit, "offset": offset}
        if after_id is not None:
            params["after_id"] = after_id
        if field is not None:
            params["field"] = field
        resp = self.session.get(f"{self.base_url}/datasets/{dataset_id}/missing", params=params)
        _raise_for_status(resp)
        return resp.json()

    def query_embeddings(
        self,
        dataset_id,
        field="clip",
        filters=None,
        sample_pct=100,
        include_fields=None,
        include_3d=False,
    ) -> dict:
        """Query embeddings with optional filters and sampling.

        The answer's ``layout3_id`` names the map's 3D layout (None: it has none). With ``include_3d`` each
        point also has ``x3``, ``y3``, ``z3``, its place in that layout, or None where it has no place in it.
        """
        payload = {"field": field, "sample_pct": sample_pct}
        if filters:
            payload["filters"] = filters
        if include_fields:
            payload["include_fields"] = include_fields
        if include_3d:
            payload["include_3d"] = True
        resp = self.session.post(f"{self.base_url}/datasets/{dataset_id}/embeddings/query", json=payload)
        _raise_for_status(resp)
        return resp.json()

    def lookup_embedding_coordinates(self, dataset_id, sample_ids, field="clip", include_3d=False) -> dict:
        """Get 2D UMAP visualization coordinates for specific sample IDs.

        Returns ``{"points": [{"sample_id", "x", "y"}, ...]}`` from the
        embeddings ``/lookup`` endpoint. With ``include_3d`` each point also has ``x3``, ``y3``, ``z3``,
        its place in the map's 3D layout, or None where it has none.

        NOTE: these are the reduced 2D coordinates produced by
        ``reduce_embeddings`` / ``compute_visualization``, **not** raw embedding
        vectors. For raw vectors use ``get_vectors()``.
        """
        resp = self.session.post(
            f"{self.base_url}/datasets/{dataset_id}/embeddings/lookup",
            json={"sample_ids": sample_ids, "field": field, **({"include_3d": True} if include_3d else {})},
        )
        _raise_for_status(resp)
        return resp.json()

    # --- Hashes ---

    def get_hash_fields(self, dataset_id) -> list:
        """List available hash field names."""
        resp = self.session.get(f"{self.base_url}/datasets/{dataset_id}/hashes/fields")
        _raise_for_status(resp)
        data = resp.json()
        # Backend returns [{field_name, count}], normalize to just names
        if data and isinstance(data[0], dict):
            return [d['field_name'] for d in data]
        return data

    def get_hash_stats(self, dataset_id, filters=None) -> dict:
        """Get hash coverage and duplicate statistics."""
        if filters:
            resp = self.session.post(
                f"{self.base_url}/datasets/{dataset_id}/hashes/stats",
                json={"filters": filters},
            )
        else:
            resp = self.session.get(f"{self.base_url}/datasets/{dataset_id}/hashes/stats")
        _raise_for_status(resp)
        return resp.json()

    def find_hash_duplicates(self, dataset_id, field_name, limit=50, offset=0, filters=None) -> dict:
        """Find groups of exact-duplicate images by hash."""
        payload = {"field_name": field_name, "limit": limit, "offset": offset}
        if filters:
            payload["filters"] = filters
        resp = self.session.post(f"{self.base_url}/datasets/{dataset_id}/hashes/duplicates", json=payload)
        _raise_for_status(resp)
        return resp.json()

    def sample_duplicates(self, dataset_id, sample_id, field_name="_any") -> dict:
        """Exact duplicates of one sample (samples sharing an identical hash).

        field_name: a specific hash field, "_any" (match on >=1 of the sample's
        hash fields), or "_all" (match on every hash field it has). The sample
        itself is included in the returned sample_ids.
        """
        payload = {"sample_id": sample_id, "field_name": field_name}
        resp = self.session.post(f"{self.base_url}/datasets/{dataset_id}/hashes/sample-duplicates", json=payload)
        _raise_for_status(resp)
        return resp.json()

    # --- Quality scoring (server-side ANN over the per-field HNSW index) ---

    def _quality_post(self, dataset_id, path, payload) -> dict:
        resp = self.session.post(f"{self.base_url}/datasets/{dataset_id}/quality/{path}", json=payload)
        _raise_for_status(resp)
        return resp.json()

    def build_ann_index(self, dataset_id, field, *, wait=True, timeout=3700):
        """Build the per-field HNSW index server-side (idempotent; CONCURRENTLY).

        One-time per embedding field; required by uniqueness/duplicates and what
        makes similarity search an index scan instead of an exact seq scan. Can
        take minutes on millions of vectors: the build is a server job (progress
        and cancel in the dataset's Jobs), and this waits for it — ``timeout``
        covers the server's 3600 s build cap. ``wait=False`` returns the Job.

        The server builds one index at a time: a build that starts while another
        runs (a field index, another vector index) waits for it before it starts,
        which can take hours. ``timeout`` ends this wait, not the job: on
        ``JobTimeout`` the build still runs when its turn comes (follow it with
        ``client.get_job``, or call again later to join it).
        """
        resp = self.session.post(
            f"{self.base_url}/datasets/{dataset_id}/quality/ann-index",
            json={"field": field},
            params=self._wait_params(wait, timeout),
            timeout=(10, 300),
        )
        return self._job_result(resp, wait=wait, timeout=timeout)

    def image_metrics(self, dataset_id) -> dict:
        """What a run of image metrics on the server would take (docs/SDK.md, compute_metrics): ``samples`` (images,
        objects and samples of unknown kind), how many of them have the eight numbers (``with_numbers``) and lack them
        (``without_numbers``), ``video_or_audio``, and the unfinished ``run`` (``{"job_id", "recompute"}``) or None."""
        resp = self.session.get(f"{self.base_url}/datasets/{dataset_id}/image-metrics")
        _raise_for_status(resp)
        return resp.json()

    def compute_image_metrics_on_server(self, dataset_id, *, recompute=False, wait=True, timeout=7 * 24 * 3600):
        """Ask the server for a run of image metrics (needs edit): it reads each sample's file as the app shows it
        and writes the eight numbers. With ``wait`` returns the run's result (None to a user who didn't start the run,
        which joins it); without, the Job. A wait timeout raises JobTimeout and never stops the run."""
        resp = self.session.post(
            f"{self.base_url}/datasets/{dataset_id}/image-metrics",
            json={"recompute": recompute},
            params=self._wait_params(wait, timeout),
            timeout=(10, 30),
        )
        return self._job_result(resp, wait=wait, timeout=timeout)

    def quality_uniqueness_compute(
        self,
        dataset_id,
        field,
        k,
        ef_search,
        after_id,
        chunk,
        metadata_field,
        allow_seq_scan=False,
    ) -> dict:
        return self._quality_post(
            dataset_id,
            "uniqueness/compute",
            {
                "field": field,
                "k": k,
                "ef_search": ef_search,
                "after_id": after_id,
                "chunk": chunk,
                "metadata_field": metadata_field,
                "allow_seq_scan": allow_seq_scan,
            },
        )

    def quality_representativeness_centroid(self, dataset_id, field) -> dict:
        return self._quality_post(dataset_id, "representativeness/centroid", {"field": field})

    def quality_representativeness_compute(self, dataset_id, field, centroid, after_id, chunk, metadata_field) -> dict:
        return self._quality_post(
            dataset_id,
            "representativeness/compute",
            {
                "field": field,
                "centroid": centroid,
                "after_id": after_id,
                "chunk": chunk,
                "metadata_field": metadata_field,
            },
        )

    def quality_range(self, dataset_id, field) -> dict:
        resp = self.session.get(f"{self.base_url}/datasets/{dataset_id}/quality/range", params={"field": field})
        _raise_for_status(resp)
        return resp.json()

    def quality_normalize(self, dataset_id, metadata_field, lo, span, after_id, chunk) -> dict:
        return self._quality_post(
            dataset_id,
            "normalize",
            {"metadata_field": metadata_field, "lo": lo, "span": span, "after_id": after_id, "chunk": chunk},
        )

    def quality_duplicates_compute(
        self,
        dataset_id,
        field,
        thresh,
        k,
        ef_search,
        after_id,
        chunk,
        token,
        allow_seq_scan=False,
    ) -> dict:
        return self._quality_post(
            dataset_id,
            "duplicates/compute",
            {
                "field": field,
                "thresh": thresh,
                "k": k,
                "ef_search": ef_search,
                "after_id": after_id,
                "chunk": chunk,
                "token": token,
                "allow_seq_scan": allow_seq_scan,
            },
        )

    def quality_duplicates_finalize(self, dataset_id, token, group_field="emb_dup_group") -> dict:
        return self._quality_post(dataset_id, "duplicates/finalize", {"token": token, "group_field": group_field})

    def quality_duplicates_groups(self, dataset_id, group_field="emb_dup_group", limit=50, offset=0) -> dict:
        return self._quality_post(
            dataset_id,
            "duplicates/groups",
            {"group_field": group_field, "limit": limit, "offset": offset},
        )


# Global client instance
_client = None


def connect(url=None, api_token=None, timeout=None):
    """Configure the global Freedom Ridge client.

    Args:
        url: API base URL. Defaults to ``$FRIDGE_API_URL`` or
            ``http://localhost:8000/api``.
        api_token: Optional API token (Bearer). Falls back to
            ``$FRIDGE_API_TOKEN``. When set, no ``login()`` is needed.
        timeout: Default timeout for every request, in seconds: a number or a
            ``(connect, read)`` tuple, as ``Client`` accepts. ``None`` (the default)
            keeps ``DEFAULT_TIMEOUT``, ``(10, 300)``. Raise it for large uploads over a
            slow link (the request body is sent under the connect timeout) or long
            server-side work, e.g. ``timeout=(120, 1800)``. A call that passes its own
            timeout keeps it.

    Example:
        import fridge
        fridge.connect("http://localhost:8000/api", api_token="...")
        # or, for interactive use:
        fridge.connect("http://localhost:8000/api")
        fridge.get_client().login("user", "pass")
    """
    global _client
    _client = Client(url, api_token=api_token, timeout=DEFAULT_TIMEOUT if timeout is None else timeout)
    return _client


def get_client():
    global _client
    if _client is None:
        _client = Client()
    return _client
