"""HTTP helpers for deterministic discovery providers."""

from __future__ import annotations

import errno
import gzip
import http.client
import json
import math
import socket
import ssl
import string
import time
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from discover.descriptions import DescriptionFailure
from discover.pacing import (
    RequestBudget,
    RequestDeferred,
    RequestLimitReached,
    RequestPolicy,
    RouteDenied,
    budget_context,
    origin_key,
    policy_context,
)



# Some public career pages reject obviously scripted user agents with a 403.
# Use a stable browser-like agent so deterministic HTML discovery still works.
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/136.0.0.0 Safari/537.36"
)


# Intermediate CAs some career sites omit from their TLS chain; see the file header.
MISSING_INTERMEDIATES_PATH = Path(__file__).with_name("missing_intermediates.pem")


def ssl_context() -> ssl.SSLContext:
    """Return the default verifying context plus bundled missing intermediates.

    Partial-chain trust is cleared so a bundled intermediate only completes a chain
    to a system root; it never becomes a trust anchor on its own.
    """
    context = ssl.create_default_context()
    context.verify_flags &= ~ssl.VERIFY_X509_PARTIAL_CHAIN
    context.load_verify_locations(cafile=str(MISSING_INTERMEDIATES_PATH))
    return context


def _create_ipv4_connection(
    address: tuple[str, int],
    timeout: float | object = socket._GLOBAL_DEFAULT_TIMEOUT,
    source_address: tuple[str, int] | None = None,
) -> socket.socket:
    host, port = address
    last_error: OSError | None = None
    for family, socktype, proto, _, socket_address in socket.getaddrinfo(
        host,
        port,
        socket.AF_INET,
        socket.SOCK_STREAM,
    ):
        sock: socket.socket | None = None
        try:
            sock = socket.socket(family, socktype, proto)
            if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(socket_address)
            return sock
        except OSError as exc:
            last_error = exc
            if sock is not None:
                sock.close()
    if last_error is not None:
        raise last_error
    raise OSError(f"getaddrinfo returned no IPv4 addresses for {host}")


class _IPv4HTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._create_connection = _create_ipv4_connection


class _IPv4HTTPSHandler(HTTPSHandler):
    def https_open(self, request: Request) -> Any:
        return self.do_open(
            _IPv4HTTPSConnection,
            request,
            context=self._context,
        )


def retry_after_seconds(exc: HTTPError, fallback: float | None, *, now: float | None = None) -> float | None:
    value = (exc.headers.get("Retry-After", "") if exc.headers else "").strip()
    if value.isascii() and value.isdecimal():
        seconds = float(value)
        return seconds if math.isfinite(seconds) else fallback
    try:
        retry_at = parsedate_to_datetime(value)
        if retry_at.tzinfo is not None:
            return max(0.0, retry_at.timestamp() - (time.time() if now is None else now))
    except (ValueError, OverflowError, OSError):
        pass
    return fallback


def is_denied(exc: Exception) -> bool:
    return isinstance(exc, RouteDenied) or isinstance(exc, HTTPError) and (
        exc.code in {401, 403} or (exc.headers is not None and exc.headers.get("Cf-Mitigated", "").lower() == "challenge")
    )


def is_suspended(exc: Exception) -> bool:
    """Whether admission or access rules interrupted this provider request."""
    return isinstance(exc, RequestDeferred) or is_denied(exc)


def description_request_failure(exc: Exception) -> DescriptionFailure:
    """Map a failed description read to a bounded, observable reason."""
    if is_denied(exc):
        return "access_denied"
    if isinstance(exc, RequestLimitReached):
        return "budget_exhausted"
    if isinstance(exc, RequestDeferred):
        return "request_deferred"
    if isinstance(exc, HTTPError):
        if exc.code == 429:
            return "rate_limited"
        if exc.code in {408, 504}:
            return "timeout"
    if isinstance(exc, URLError):
        exc = exc.reason
    if isinstance(exc, TimeoutError):
        return "timeout"
    return "unknown"


def is_retryable(exc: Exception) -> bool:
    if is_denied(exc):
        return False
    if isinstance(exc, HTTPError):
        return exc.code in {408, 429, 500, 502, 503, 504}
    if isinstance(exc, URLError):
        exc = exc.reason
    if isinstance(exc, OSError) and exc.errno in {
        errno.ENETDOWN, errno.ENETRESET, errno.ENETUNREACH, errno.EHOSTUNREACH,
    }:
        return True
    return isinstance(exc, (
        TimeoutError, ConnectionError, ssl.SSLEOFError, ssl.SSLZeroReturnError, http.client.IncompleteRead,
        socket.gaierror, EOFError, json.JSONDecodeError,
    ))


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def urlopen(request, *, timeout, context):
    return build_opener(HTTPSHandler(context=context), _NoRedirect()).open(request, timeout=timeout)


def _read_probe(response) -> tuple[str, str, int, list[str]]:
    """Keep redirects identifiable and bound even compressed vacancy samples."""
    limit = 2 * 1024 * 1024
    if "gzip" in (response.headers.get("Content-Encoding") or "").lower():
        with gzip.GzipFile(fileobj=response) as stream:
            body = stream.read(limit + 1)
    else:
        body = response.read(limit + 1)
    if len(body) > limit:
        raise ValueError("HTTP response exceeded the 2 MiB probe limit")
    charset = response.headers.get_content_charset() or "utf-8"
    return body.decode(charset, errors="replace"), response.geturl(), response.status, []


def _fetch(
    request: Request, timeout_seconds: int, *, attempts: int, ipv4: bool = False, interval: float = 0.1,
    defer_rate_limit: bool = False, json_response: bool = False, probe: bool = False,
    follow_redirects: bool = True, redirect_log: list[str] | None = None,
) -> Any:
    policy = policy_context.get() or RequestPolicy()
    if budget_context.get() is None:
        budget = RequestBudget(deadline=policy.monotonic() + 3 * timeout_seconds + 10)
    else:
        budget = budget_context.get()
    context = opener = None
    redirects = 0
    redirect_until = 0.0
    while True:
        url = request.full_url
        generation, timeout = policy.reserve(url, timeout_seconds, budget, interval, not_before=redirect_until)
        try:
            if context is None:
                context = ssl_context()
                if ipv4:
                    opener = build_opener(_IPv4HTTPSHandler(context=context), _NoRedirect())
            response = opener.open(request, timeout=timeout) if opener else urlopen(request, timeout=timeout, context=context)
            with response:
                if (response.headers.get("Cf-Mitigated") or "").lower() == "challenge":
                    raise HTTPError(url, 403, "Access challenge", response.headers, None)
                if probe:
                    result = _read_probe(response)
                else:
                    content_type = response.headers.get_content_charset() or "utf-8"
                    body = response.read()
                    if "gzip" in (response.headers.get("Content-Encoding") or "").lower():
                        body = gzip.decompress(body)
                    text = body.decode(content_type, errors="replace")
                    result = json.loads(text) if json_response else text
        except Exception as exc:
            if isinstance(exc, HTTPError):
                exc.close()
            hint = retry_after_seconds(exc, None, now=policy.wall()) if isinstance(exc, HTTPError) else None
            if is_denied(exc):
                if hint is not None:
                    policy.backoff(url, hint)
                policy.deny(url)
                raise
            if isinstance(exc, HTTPError) and exc.code in {301, 302, 303, 307, 308} and exc.headers:
                if hint is not None:
                    redirect_until = policy.wall() + hint
                    policy.backoff(url, hint, increase=False)
                location = exc.headers.get("Location") or exc.headers.get("URI")
                target = ""
                if location:
                    # urllib decodes HTTP headers as Latin-1. Retain the
                    # original bytes and any existing percent escapes.
                    escaped = quote(urlsplit(location).geturl(), safe=string.punctuation, encoding="iso-8859-1")
                    target = urljoin(url, escaped)
                scheme = urlsplit(target).scheme
                safe_scheme = scheme == "https" or (scheme == "http" and urlsplit(url).scheme == "http")
                can_get = request.get_method() == "GET" or exc.code in {301, 302, 303}
                if not follow_redirects:
                    raise
                if safe_scheme and can_get and redirects < 5:
                    if redirect_log is not None:
                        redirect_log.append(target)
                    redirects += 1
                    headers = {"User-Agent": USER_AGENT}
                    if origin_key(target) == origin_key(url):
                        headers = {
                            key: value for key, value in request.headers.items()
                            if key.lower() not in {"content-type", "content-length", "transfer-encoding"}
                        }
                    request = Request(target, headers=headers)
                    continue
            if not is_retryable(exc):
                raise
            policy.backoff(url, hint)
            attempts -= 1
            if not attempts or defer_rate_limit and isinstance(exc, HTTPError) and exc.code == 429:
                raise
        else:
            policy.success(url, generation)
            return result


def probe_page(url: str, timeout_seconds: int, *, follow_redirects: bool = True) -> tuple[str, str, int, list[str]]:
    """Fetch a bounded vacancy sample with pacing and redirect identity."""
    try:
        return _fetch(Request(url, headers={"User-Agent": USER_AGENT}), timeout_seconds, attempts=1, probe=True,
                      follow_redirects=follow_redirects)
    except HTTPError as exc:
        return "", exc.geturl(), exc.code, []
    except (RequestDeferred, RouteDenied) as exc:
        return "", url, 0, [str(exc)]


def fetch_text(
    url: str, timeout_seconds: int, headers: dict[str, str] | None = None, *,
    raise_on_rate_limit: bool = False, interval: float = 0.1,
) -> str:
    request = Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    return _fetch(request, timeout_seconds, attempts=3, interval=interval, defer_rate_limit=raise_on_rate_limit)


def fetch_text_ipv4(url: str, timeout_seconds: int) -> str:
    """Fetch HTTPS content over IPv4 for hosts whose IPv6 edge rejects automation."""
    return _fetch(Request(url, headers={"User-Agent": USER_AGENT}), timeout_seconds, attempts=3, ipv4=True)


def fetch_json(
    url: str, timeout_seconds: int, headers: dict[str, str] | None = None, *,
    raise_on_rate_limit: bool = False, interval: float = 0.1,
) -> Any:
    options = {"raise_on_rate_limit": True} if raise_on_rate_limit else {}
    if interval != 0.1:
        options["interval"] = interval
    return json.loads(fetch_text(url, timeout_seconds, headers=headers, **options))


def post_json(
    url: str, payload: Any, timeout_seconds: int, headers: dict[str, str] | None = None, *,
    raise_on_rate_limit: bool = False, read_only: bool = False,
) -> Any:
    request_headers = {"User-Agent": USER_AGENT, "Content-Type": "application/json", "Accept": "application/json"}
    request_headers.update(headers or {})
    request = Request(url, data=json.dumps(payload).encode(), headers=request_headers)
    return _fetch(request, timeout_seconds, attempts=3 if read_only else 1,
                  defer_rate_limit=raise_on_rate_limit, json_response=True)
