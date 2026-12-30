import errno
import gzip
import ssl
from datetime import datetime, timezone
from email.message import Message
from email.utils import format_datetime
from http.client import IncompleteRead
from io import BytesIO
from json import JSONDecodeError
from urllib.error import HTTPError, URLError
from urllib.request import AbstractHTTPHandler, OpenerDirector

import pytest

from discover import http
from discover.pacing import RequestDeferred, RequestPolicy, RouteDenied, policy_context, request_budget


LISTING = "https://board.example.test/search"
DETAIL = "https://board.example.test/job/1"
OTHER = "https://other.example.test/search"


class Clock:
    elapsed = 0.0

    def wall(self):
        return 1800000000 + self.elapsed

    def monotonic(self):
        return self.elapsed

    def sleep(self, seconds):
        self.elapsed += seconds

    def policy(self, path=None):
        return RequestPolicy(path, wall=self.wall, monotonic=self.monotonic, sleep=self.sleep, jitter=lambda: 1)


def reply():
    response = BytesIO(b'{"jobs": []}')
    response.headers = Message()
    return response


def error(url, code, **headers):
    message = Message()
    for key, value in headers.items():
        message[key] = value
    return HTTPError(url, code, "test response", message, None)


@pytest.fixture
def use_policy():
    token = policy_context.set(None)
    try:
        yield policy_context.set
    finally:
        policy_context.reset(token)


@pytest.mark.parametrize("header", ["seconds", "date"])
def test_restart_defers_same_origin_details_and_allows_other_origin(tmp_path, monkeypatch, use_policy, header):
    clock = Clock()
    calls = []

    def transport(request, **kwargs):
        url = request.full_url
        calls.append((url, clock.elapsed))
        if url == LISTING:
            value = "90" if header == "seconds" else format_datetime(
                datetime.fromtimestamp(clock.wall() + 90, timezone.utc), usegmt=True)
            raise error(url, 429, **{"Retry-After": value})
        return reply()

    monkeypatch.setattr(http, "urlopen", transport)
    use_policy(clock.policy(tmp_path))
    with pytest.raises(HTTPError, match="429"):
        http.fetch_json(LISTING, 5, raise_on_rate_limit=True)
    use_policy(clock.policy(tmp_path))  # No timing is shared in memory.
    with pytest.raises(RequestDeferred, match="cooldown"):
        http.fetch_text(DETAIL, 5)
    assert http.fetch_json(OTHER, 5) == {"jobs": []}
    assert clock.elapsed == 0
    clock.sleep(90)
    assert http.fetch_json(DETAIL, 5) == {"jobs": []}
    assert calls == [(LISTING, 0), (OTHER, 0), (DETAIL, 90)]


@pytest.mark.parametrize(("hint", "delay"), [("0", 0.1), ("invalid", 0.5)])
def test_retry_delay_and_physical_request_budget(monkeypatch, use_policy, hint, delay):
    clock = Clock()
    policy = clock.policy()
    use_policy(policy)
    attempts = []

    def transport(request, **kwargs):
        attempts.append(clock.elapsed)
        raise error(request.full_url, 429, **{"Retry-After": hint})

    monkeypatch.setattr(http, "urlopen", transport)
    with request_budget(requests=2), pytest.raises(RequestDeferred, match="budget"):
        http.fetch_json(LISTING, 5)
    assert attempts == pytest.approx([0, delay], abs=1e-6)
    assert policy.requests == 2


def test_access_denial_is_path_scoped_and_never_retried(monkeypatch, use_policy):
    clock = Clock()
    use_policy(clock.policy())
    requests = []

    def transport(request, **kwargs):
        requests.append(request.full_url)
        if request.full_url == LISTING:
            raise error(LISTING, 403, **{"Cf-Mitigated": "challenge"})
        return reply()

    monkeypatch.setattr(http, "urlopen", transport)
    with pytest.raises(HTTPError, match="403"):
        http.fetch_text(LISTING, 5)
    with pytest.raises(RouteDenied):
        http.fetch_text(LISTING + "?offset=7", 5)
    http.fetch_text(DETAIL, 5)
    assert requests == [LISTING, DETAIL]


def test_transport_and_service_retries_are_limited_to_reads(monkeypatch, use_policy):
    clock = Clock()
    use_policy(clock.policy())
    calls = []

    def transport(request, **kwargs):
        calls.append((request.get_method(), clock.elapsed))
        if len(calls) <= 2:
            raise error(LISTING, 503)
        if len(calls) == 3:
            raise TimeoutError
        return reply()

    monkeypatch.setattr(http, "urlopen", transport)
    with pytest.raises(HTTPError, match="503"):
        http.post_json(LISTING, {}, 5)
    assert calls == [("POST", 0)]
    assert http.post_json(LISTING, {}, 5, read_only=True) == {"jobs": []}
    assert [time for _, time in calls] == [0, 0.5, 1.5, 3.5]


def test_late_success_does_not_clear_newer_cooldown(tmp_path, monkeypatch, use_policy):
    clock = Clock()
    early, late = clock.policy(tmp_path), clock.policy(tmp_path)
    use_policy(early)
    seen = []

    def transport(request, **kwargs):
        seen.append((request.full_url, clock.elapsed))
        if request.full_url == LISTING:
            token = policy_context.set(late)
            try:
                with pytest.raises(HTTPError, match="429"):
                    http.fetch_text(DETAIL, 5, raise_on_rate_limit=True)
            finally:
                policy_context.reset(token)
        else:
            raise error(DETAIL, 429, **{"Retry-After": "100"})
        return reply()

    monkeypatch.setattr(http, "urlopen", transport)
    http.fetch_text(LISTING, 5)
    with pytest.raises(RequestDeferred):
        http.fetch_text(DETAIL, 5)
    assert [url for url, _ in seen] == [LISTING, DETAIL]
    assert seen[1][1] == pytest.approx(0.1, abs=1e-6)


def test_healthy_spacing_has_a_small_fixed_cost(monkeypatch, use_policy):
    clock = Clock()
    policy = clock.policy()
    use_policy(policy)
    monkeypatch.setattr(http, "urlopen", lambda *a, **k: reply())
    for _ in range(10):
        http.fetch_json(LISTING, 5)
    assert policy.requests == 10
    assert policy.waited == pytest.approx(0.9, abs=1e-5)


@pytest.mark.parametrize("code", [302, 503])
def test_retry_after_on_redirect_and_challenge_preserves_origin_timing(tmp_path, monkeypatch, use_policy, code):
    clock = Clock()
    calls = []

    def transport(request, **kwargs):
        url = request.full_url
        calls.append((url, clock.elapsed))
        if url == LISTING:
            headers = {"Location": OTHER} if code == 302 else {"Cf-Mitigated": "challenge"}
            raise error(LISTING, code, **headers, **{"Retry-After": "90"})
        return reply()

    monkeypatch.setattr(http, "urlopen", transport)
    use_policy(clock.policy(tmp_path))
    expected = RequestDeferred if code == 302 else HTTPError
    with pytest.raises(expected):
        http.fetch_text(LISTING, 5)
    assert calls == [(LISTING, 0)]
    use_policy(clock.policy(tmp_path))
    with pytest.raises(RequestDeferred):
        http.fetch_text(DETAIL, 5)
    http.fetch_text(OTHER, 5)
    assert calls[-1] == (OTHER, 0)


def test_adapter_owned_throttling_still_allows_transport_to_retry_503(monkeypatch, use_policy):
    clock = Clock()
    use_policy(clock.policy())
    requests = []

    def transport(request, **kwargs):
        requests.append(clock.elapsed)
        if len(requests) == 1:
            raise error(LISTING, 503)
        return reply()

    monkeypatch.setattr(http, "urlopen", transport)
    assert http.fetch_json(LISTING, 5, raise_on_rate_limit=True) == {"jobs": []}
    assert requests == [0, 0.5]


@pytest.mark.parametrize("target", [DETAIL, OTHER])
def test_redirected_post_sends_a_get_without_body_headers(monkeypatch, use_policy, target):
    use_policy(Clock().policy())
    prepared = []
    handler = AbstractHTTPHandler()
    handler.add_parent(OpenerDirector())

    def transport(request, **kwargs):
        request = handler.do_request_(request)
        prepared.append(request)
        if request.full_url == LISTING:
            request.add_unredirected_header("Cookie", "only-this-request=test")
            raise error(LISTING, 303, Location=target)
        return reply()

    monkeypatch.setattr(http, "urlopen", transport)
    assert http.post_json(LISTING, {"query": "job"}, 5, headers={"X-Test": "same-origin"}, read_only=True) == {"jobs": []}
    post, get = prepared
    assert post.has_header("Content-length") and post.has_header("Content-type")
    assert get.get_method() == "GET" and get.data is None
    assert all(not get.has_header(name) for name in ("Content-length", "Content-type", "Transfer-encoding", "Cookie"))
    assert get.has_header("X-test") is (target == DETAIL)


def test_retry_after_is_kept_when_redirect_cannot_be_followed(monkeypatch, use_policy):
    clock = Clock()
    use_policy(clock.policy())
    calls = []

    def transport(request, **kwargs):
        calls.append(request.full_url)
        raise error(LISTING, 302, Location="http://board.example.test/search", **{"Retry-After": "90"})

    monkeypatch.setattr(http, "urlopen", transport)
    with pytest.raises(HTTPError, match="302"):
        http.fetch_json(LISTING, 5)
    with pytest.raises(RequestDeferred, match="cooldown"):
        http.fetch_json(DETAIL, 5)
    assert calls == [LISTING]


@pytest.mark.parametrize("failure", ["incomplete-read", "truncated-gzip"])
def test_interrupted_read_is_retried_with_a_new_request(monkeypatch, use_policy, failure):
    class Interrupted(BytesIO):
        def read(self, *args):
            raise IncompleteRead(b'{"jobs":', 12)

    clock = Clock()
    use_policy(clock.policy())
    calls = []

    def transport(request, **kwargs):
        calls.append(clock.elapsed)
        if len(calls) == 1:
            headers = Message()
            if failure == "truncated-gzip":
                response = BytesIO(gzip.compress(b'{"jobs": []}')[:-4])
                headers["Content-Encoding"] = "gzip"
            else:
                response = Interrupted()
            response.headers = headers
            return response
        return reply()

    monkeypatch.setattr(http, "urlopen", transport)
    assert http.fetch_json(LISTING, 5) == {"jobs": []}
    assert calls == [0, 0.5]


def test_interrupted_json_does_not_repeat_an_unknown_post(monkeypatch, use_policy):
    clock = Clock()
    policy = clock.policy()
    use_policy(policy)

    def transport(*args, **kwargs):
        response = BytesIO(b'{"incomplete')
        response.headers = Message()
        return response

    monkeypatch.setattr(http, "urlopen", transport)
    with pytest.raises(JSONDecodeError):
        http.post_json(LISTING, {}, 5)
    assert policy.requests == 1
    assert clock.elapsed == 0


def test_temporary_socket_route_failure_is_retried(monkeypatch, use_policy):
    clock = Clock()
    use_policy(clock.policy())
    calls = []

    def transport(*args, **kwargs):
        calls.append(clock.elapsed)
        if len(calls) == 1:
            raise URLError(OSError(errno.EHOSTUNREACH, "No route to host"))
        return reply()

    monkeypatch.setattr(http, "urlopen", transport)
    assert http.fetch_json(LISTING, 5) == {"jobs": []}
    assert calls == [0, 0.5]


def test_tls_certificate_failure_is_not_retried(monkeypatch, use_policy):
    clock = Clock()
    policy = clock.policy()
    use_policy(policy)

    def transport(*args, **kwargs):
        raise URLError(ssl.SSLCertVerificationError(ssl.SSL_ERROR_SSL, "Certificate did not verify"))

    monkeypatch.setattr(http, "urlopen", transport)
    with pytest.raises(URLError, match="Certificate did not verify"):
        http.fetch_json(LISTING, 5)
    assert policy.requests == 1
    assert clock.elapsed == 0


@pytest.mark.parametrize(("location", "escaped"), [
    ("/open jobs", "/open%20jobs"), ("/caf\xe9", "/caf%E9"), ("/job%20page", "/job%20page"),
])
def test_redirect_target_preserves_urllib_path_quoting(monkeypatch, use_policy, location, escaped):
    use_policy(Clock().policy())
    calls = []

    def transport(request, **_):
        calls.append(request.full_url)
        if len(calls) == 1:
            raise error(LISTING, 302, Location=location)
        return reply()

    monkeypatch.setattr(http, "urlopen", transport)
    assert http.fetch_json(LISTING, 5) == {"jobs": []}
    assert calls == [LISTING, "https://board.example.test" + escaped]


def test_nested_attempts_are_charged_to_parent_budget(monkeypatch, use_policy):
    clock = Clock()
    policy = clock.policy()
    use_policy(policy)
    calls = []

    def transport(request, **_):
        calls.append(request.full_url)
        if len(calls) == 1:
            raise error(LISTING, 503)
        return reply()

    monkeypatch.setattr(http, "urlopen", transport)
    with request_budget(requests=3):
        with request_budget(120, requests=20):
            http.fetch_json(LISTING, 5)
        http.fetch_json(OTHER, 5)
        with pytest.raises(RequestDeferred, match="Physical request budget"):
            http.fetch_json(OTHER, 5)
    assert calls == [LISTING, LISTING, OTHER]
