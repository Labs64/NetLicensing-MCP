"""
NetLicensing REST API access on top of ``netlicensing-client``.

The library sends the requests (auth, headers, response checks); this module
adds the server's own rules: credential resolution, path validation, safe error
text and client-side list filtering. All requests go through one shared
``httpx.AsyncClient`` for connection reuse, and are attempted once.
All public helpers raise ``NetLicensingError`` on failure.
"""

from __future__ import annotations

import contextvars
import logging
import os
import time
from typing import Any
import re
from urllib.parse import quote, unquote, urlsplit

import httpx
import netlicensing as nlc
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)

BASE_URL: str = os.getenv(
    "NETLICENSING_BASE_URL",
    "https://go.netlicensing.io/core/v2/rest",
)
api_key_ctx: contextvars.ContextVar[str] = contextvars.ContextVar(
    "api_key", default=os.getenv("NETLICENSING_API_KEY", "")
)


def base_url_host() -> str | None:
    """Host name of ``BASE_URL`` (no scheme, credentials or path), or ``None``.

    ``None`` when the URL has no host or cannot be parsed (``urlsplit`` raises
    ``ValueError`` for e.g. ``http://[::1/core``), so callers that must never
    raise (``netlicensing_server_info``, error hints, ``/ready``) can use it.
    """
    try:
        return urlsplit(BASE_URL).hostname or None
    except ValueError:
        return None


# ── Demo-mode helpers ─────────────────────────────────────────────────────────

_last_demo_warning_time: float = 0.0

# Logged (throttled) on demo-mode API calls; also a netlicensing_server_info warning.
DEMO_MODE_WARNING = (
    "DEMO MODE ACTIVE — using sandbox demo:demo credentials. "
    "All API calls go to the NetLicensing sandbox. "
    "Set NETLICENSING_API_KEY for production use. "
    "Remove NETLICENSING_ALLOW_DEMO=true to disable this mode."
)


def _allow_demo() -> bool:
    """Return True when ``NETLICENSING_ALLOW_DEMO`` is explicitly opted-in."""
    return os.getenv("NETLICENSING_ALLOW_DEMO", "").lower() in ("true", "1", "yes")


def is_demo_mode() -> bool:
    """Return True when the current request will use demo sandbox credentials.

    Demo mode is active only when no API key is present in the context AND
    ``NETLICENSING_ALLOW_DEMO=true`` has been explicitly set.
    """
    return not api_key_ctx.get().strip() and _allow_demo()


# ── Error wrapper ────────────────────────────────────────────────────────────


_MAX_DETAIL_CHARS = 300


class NetLicensingError(Exception):
    """Raised when the NetLicensing API returns a non-2xx status.

    ``info_ids`` holds the ``id`` of each upstream ``infos.info[]`` entry
    (e.g. ``NotFoundException``); ``retry_after`` the ``Retry-After`` header
    in seconds, when the API sent one. Both feed the error hints
    (``netlicensing_mcp.errors``).
    """

    def __init__(
        self,
        status_code: int,
        detail: str,
        *,
        info_ids: tuple[str, ...] = (),
        retry_after: int | None = None,
        non_json: bool = False,
    ) -> None:
        self.status_code = status_code
        self.detail = detail
        self.info_ids = info_ids
        self.retry_after = retry_after
        # True when a non-2xx reply was not a NetLicensing JSON body (a gateway or
        # proxy page); ``detail`` is then a fixed text, never the page itself.
        self.non_json = non_json
        super().__init__(f"HTTP {status_code}: {detail}")


class ClientValidationError(NetLicensingError):
    """An argument rejected by this server before any request was sent.

    Same shape as :class:`NetLicensingError` (status 400, ``detail``), so every
    ``except NetLicensingError`` keeps working; the error hint tells these apart
    from errors the NetLicensing API returned.
    """

    def __init__(self, detail: str) -> None:
        # Never echo oversized input back: keep the message readable and bounded.
        if len(detail) > _MAX_DETAIL_CHARS:
            detail = detail[:_MAX_DETAIL_CHARS] + "… (truncated)"
        super().__init__(400, detail)


class ConfigurationError(NetLicensingError):
    """The server is set up wrongly (e.g. ``NETLICENSING_BASE_URL``); nothing was sent."""

    def __init__(self, detail: str) -> None:
        super().__init__(503, detail)


#: A fully qualified Java class name (``com.labs64.domain.vo.TransactionStatus``).
_JAVA_CLASS = re.compile(r"\b(?:[a-z][a-z0-9_]*\.){2,}[A-Z][\w$]*(?:\$[\w$]+)*")


def sanitize_detail(text: str) -> str:
    """Return a short, safe version of an upstream error message.

    Cuts a Java stack trace at its first newline or ``\tat `` frame, replaces fully
    qualified class names with ``<internal>`` and caps the length. The full text
    only goes to the log (``_to_error``).
    """
    cut = text
    for marker in ("\n", "\r", "\tat "):
        cut = cut.split(marker, 1)[0]
    cut = _JAVA_CLASS.sub("<internal>", cut).strip()
    if len(cut) > _MAX_DETAIL_CHARS:
        cut = cut[: _MAX_DETAIL_CHARS - 1].rstrip() + "…"
    return cut


def _to_error(exc: nlc.NetLicensingError) -> NetLicensingError:
    """Turn a library exception into the server's error, with safe text only."""
    if isinstance(exc, nlc.NetLicensingTimeoutError):
        return NetLicensingError(504, "NetLicensing API request timed out")
    if isinstance(exc, nlc.NetLicensingNetworkError):
        return NetLicensingError(502, "Could not reach the NetLicensing API")
    if isinstance(exc, nlc.NetLicensingResponseError):
        return NetLicensingError(502, "NetLicensing API returned a non-JSON response")
    if not isinstance(exc, nlc.NetLicensingHTTPError):
        # Paths are validated before they reach the library, so what is left is the base URL.
        return ConfigurationError(
            "The request URL is invalid: check NETLICENSING_BASE_URL (nothing was sent)."
        )
    status = exc.status_code or 502
    non_json = not exc.is_netlicensing_response
    if status >= 500 or non_json:
        logger.warning("NetLicensing error %s: %s", status, str(exc.payload)[:2000])
    if non_json:
        safe = (
            f"The request was answered with HTTP {status} by a gateway or proxy "
            "(not a NetLicensing JSON response); the page is not shown. If the input contains "
            "special characters, the request may have been blocked."
        )
    else:
        # Core often repeats the same info several times.
        values = dict.fromkeys(i.get("value") or "" for i in exc.infos)
        detail = "; ".join(v for v in values if v)
        safe = sanitize_detail(
            detail or f"NetLicensing returned HTTP {status} without a description."
        )
    if status >= 500 and "<internal>" in safe:
        safe = "NetLicensing reported an internal error (details omitted)."
    return NetLicensingError(
        status,
        safe,
        info_ids=tuple(dict.fromkeys(str(i["id"]) for i in exc.infos if i.get("id"))),
        retry_after=None if exc.retry_after is None else int(exc.retry_after),
        non_json=non_json,
    )


# ── Path validation ──────────────────────────────────────────────────────────


def _validated_path(path: str) -> str:
    """Reject path-traversal / separator injection in interpolated identifiers.

    Tool layers build REST paths like ``f"/product/{number}"`` from
    caller-controlled values. httpx applies RFC 3986 / WHATWG dot-segment
    removal, so a value of ``../token`` collapses ``/product/../token`` to
    ``/token`` — silently redirecting the request to an unintended endpoint and
    bypassing endpoint-specific redaction (e.g. token APIKEY masking).

    Validate every segment before the request is built. Each segment is
    percent-decoded *repeatedly until stable* because httpx does not decode
    ``%2f``/``%2e``, so encoded separators reach the upstream untouched — and
    any layer in front of the backend that decodes more than once would turn
    ``%252e%252e`` into ``..`` (GHSA-cwqx-x2qh-6mrx).

    Servlet-style path parameters (``;…``) are stripped before the dot-segment
    check, since Java containers resolve ``..;x`` as ``..``.
    """
    if not path.startswith("/"):
        raise ClientValidationError("Internal error: upstream path must start with '/'")
    segments = path.split("/")[1:]
    for segment in segments:
        if not segment.strip():
            raise ClientValidationError("Invalid identifier: must not be empty")
        decoded = _fully_unquote(segment)
        if "/" in decoded or "\\" in decoded:
            raise ClientValidationError("Invalid identifier: path separators are not allowed")
        if decoded.split(";", 1)[0] in {".", ".."}:
            raise ClientValidationError("Invalid identifier: path separators are not allowed")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in decoded):
            raise ClientValidationError("Invalid identifier: control characters are not allowed")
        if any(ch in segment for ch in "?#%") or any(ch.isspace() for ch in segment):
            raise ClientValidationError(
                "Invalid identifier: '?', '#', '%' and whitespace are not allowed"
            )
    # Every identifier is now a single plain segment; encode it so nothing in it
    # can be read as URL syntax (e.g. '@' → '%40').
    return "/" + "/".join(quote(segment, safe="") for segment in segments)


_MAX_DECODE_PASSES = 8


def _fully_unquote(segment: str) -> str:
    """Percent-decode *segment* until it stops changing.

    Raises ``NetLicensingError`` if the encoding is nested deeper than
    ``_MAX_DECODE_PASSES`` — no legitimate identifier needs that.
    """
    current = segment
    for _ in range(_MAX_DECODE_PASSES):
        decoded = unquote(current)
        if decoded == current:
            return decoded
        current = decoded
    raise ClientValidationError("Invalid identifier: excessive percent-encoding")


def _log_path(path: str) -> str:
    """Return *path* with the identifier of ``/token/<number>`` masked.

    For APIKEY tokens the number is the API key itself, so it must not be
    written to logs.
    """
    parts = path.split("/")
    if len(parts) > 2 and parts[1] == "token":
        parts[2:] = ["****"] * (len(parts) - 2)
    return "/".join(parts)


# ── Credentials ──────────────────────────────────────────────────────────────


def _config() -> nlc.NetLicensingConfig:
    """Library configuration for the current request.

    Built directly, so the library reads no environment variables: the only
    credentials are the ones resolved here.
    """
    global _last_demo_warning_time  # noqa: PLW0603
    api_key = api_key_ctx.get().strip()
    credentials: dict[str, str] = {}
    if api_key:
        credentials["api_key"] = api_key
    elif _allow_demo():
        # Demo mode is explicitly opted-in — emit a loud, throttled warning.
        now = time.monotonic()
        if now - _last_demo_warning_time >= 60:
            logger.warning("⚠️  %s", DEMO_MODE_WARNING)
            _last_demo_warning_time = now
        credentials = {"username": "demo", "password": "demo"}
    else:
        raise NetLicensingError(
            503,
            "No NetLicensing API key configured. "
            "Set NETLICENSING_API_KEY or supply X-NetLicensing-API-Key. "
            "For sandbox/demo access, set NETLICENSING_ALLOW_DEMO=true.",
        )
    # retries=0: no hidden repeats or Retry-After sleeps inside a tool call.
    return nlc.NetLicensingConfig(base_url=BASE_URL, retries=0, **credentials)  # type: ignore[arg-type]


# ── Shared HTTP client ──────────────────────────────────────────────────────

_client: httpx.AsyncClient | None = None


def _get_client() -> httpx.AsyncClient:
    """Return (and lazily create) the module-level ``AsyncClient``."""
    global _client  # noqa: PLW0603
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(
            timeout=httpx.Timeout(30.0, connect=10.0),
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        )
    return _client


async def close_client() -> None:
    """Shut down the shared HTTP client (call on server shutdown)."""
    global _client  # noqa: PLW0603
    if _client is not None and not _client.is_closed:
        await _client.aclose()
        _client = None


async def _send(
    method: str,
    path: str,
    *,
    params: dict[str, str] | None = None,
    data: dict[str, str] | None = None,
) -> nlc.RawResponse:
    """Send one request through the library on the shared connection pool.

    *path* must already be validated and encoded (``_validated_path``).
    """
    library = nlc.AsyncNetLicensingClient(config=_config(), http_client=_get_client())
    try:
        return await library.request(method, path, params=params, data=data)
    except nlc.NetLicensingError as exc:
        # Chain the transport error itself: server_info reads it to report "unreachable".
        raise _to_error(exc) from exc.__cause__


def _json_body(response: nlc.RawResponse) -> dict[str, Any]:
    """The JSON object of a successful response; ``{}`` for an empty body."""
    if response.payload is None:
        return {}
    if not isinstance(response.payload, dict):
        raise NetLicensingError(502, "NetLicensing API returned an unexpected response")
    return response.payload


# ── Client-side filtering ────────────────────────────────────────────────────

#: Filter fields the tool descriptions advertise. Core honours them on some list
#: endpoints only (checked against the sandbox: ``active`` works on a bare product
#: or module list but is ignored next to ``productNumber`` and on license
#: templates, ``status`` is ignored on transactions), so they are re-applied here.
CLIENT_FILTER_FIELDS = frozenset({"active", "status", "tokenType"})


def _apply_client_filter(body: dict[str, Any], filter_str: str) -> dict[str, Any]:
    """Drop list items that contradict an advertised ``key=value`` filter pair.

    An item without the property is kept (nothing to compare). When items were
    dropped, the upstream totals no longer describe the result, so ``totalitems``
    and ``totalpages`` are removed (``hasnext`` stays, since further pages may hold
    more matches).
    """
    wanted: dict[str, str] = {}
    for part in filter_str.split(";"):
        key, sep, value = part.partition("=")
        if sep and key.strip() in CLIENT_FILTER_FIELDS:
            wanted[key.strip()] = value.strip().lower()
    items_obj = body.get("items")
    if not wanted or not isinstance(items_obj, dict) or not isinstance(items_obj.get("item"), list):
        return body

    def keep(item: Any) -> bool:
        if not isinstance(item, dict):
            return True
        for prop in item.get("property") or []:
            if not isinstance(prop, dict):
                continue
            expected = wanted.get(str(prop.get("name")))
            if expected is not None and str(prop.get("value")).strip().lower() != expected:
                return False
        return True

    kept = [i for i in items_obj["item"] if keep(i)]
    dropped = len(kept) != len(items_obj["item"])
    # Core ignores ``status`` on transactions, so its totals always describe the
    # unfiltered list even when this page happened to lose nothing.
    totals_wrong = dropped or "status" in wanted
    if not totals_wrong:
        return body
    new_items = {k: v for k, v in items_obj.items() if k not in ("totalitems", "totalpages")}
    new_items["item"] = kept
    result = {**body, "items": new_items}
    if str(new_items.get("hasnext")).lower() == "true" or dropped:
        # Later pages may hold more matches, so an empty or short page is not the end.
        infos = dict(result.get("infos") or {})
        info = list(infos.get("info") or [])
        info.append(
            {
                "id": "ClientSideFilter",
                "type": "WARNING",
                "value": (
                    "The filter was applied to this page only (NetLicensing ignores it for this "
                    "list), so a short or empty page does not mean there are no more matches; "
                    "keep reading while has_more is true. Totals are not available."
                ),
            }
        )
        result["infos"] = {**infos, "info": info}
    return result


# ── Public helpers ───────────────────────────────────────────────────────────


async def nl_get(path: str, params: dict[str, str] | None = None) -> dict[str, Any]:
    safe_path = _validated_path(path)
    logger.debug("GET %s%s params_present=%s", BASE_URL, _log_path(path), bool(params))
    r = await _send("GET", safe_path, params=params or None)
    logger.debug("Response %s", r.status_code)
    body = _json_body(r)
    if params and params.get("filter"):
        body = _apply_client_filter(body, params["filter"])
    return body


def _validate_form(data: dict[str, str] | None) -> None:
    """Check a form body before sending (imported lazily: helpers imports this module)."""
    if data:
        from netlicensing_mcp.tools.helpers import validate_form_data

        validate_form_data(data)


async def nl_post(path: str, data: dict[str, str] | None = None) -> dict[str, Any]:
    safe_path = _validated_path(path)
    _validate_form(data)
    logger.debug("POST %s%s data_present=%s", BASE_URL, _log_path(path), bool(data))
    r = await _send("POST", safe_path, data=data or {})
    logger.debug("Response %s", r.status_code)
    return _json_body(r)


async def nl_put(path: str, data: dict[str, str]) -> dict[str, Any]:
    safe_path = _validated_path(path)
    _validate_form(data)
    logger.debug("PUT %s%s data_present=%s", BASE_URL, _log_path(path), bool(data))
    r = await _send("PUT", safe_path, data=data)
    logger.debug("Response %s", r.status_code)
    return _json_body(r)


async def nl_delete(path: str, params: dict[str, str] | None = None) -> int:
    """Delete a resource. Returns HTTP status code (200 or 204)."""
    safe_path = _validated_path(path)
    logger.debug("DELETE %s%s params_present=%s", BASE_URL, _log_path(path), bool(params))
    r = await _send("DELETE", safe_path, params=params or None)
    logger.debug("Response %s", r.status_code)
    return r.status_code
