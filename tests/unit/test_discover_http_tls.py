from __future__ import annotations

import ssl

import pytest

import probe_career_source
import source_quality
from discover import http


SECTIGO_OV_R36 = "Sectigo Public Server Authentication CA OV R36"


def _common_names(context: ssl.SSLContext) -> set[str]:
    return {value for cert in context.get_ca_certs() for rdn in cert["subject"] for key, value in rdn if key == "commonName"}


def test_ssl_context_adds_missing_intermediates_without_partial_chain_trust():
    context = http.ssl_context()

    # jobsearch.harman.com sends only its leaf; without this intermediate Python
    # fails with CERTIFICATE_VERIFY_FAILED (observed in December 2026).
    assert SECTIGO_OV_R36 in _common_names(context)
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    assert not context.verify_flags & ssl.VERIFY_X509_PARTIAL_CHAIN


class _Response:
    status = 200
    headers = type("Headers", (), {"get_content_charset": lambda self: "utf-8", "get": lambda self, *_: ""})()

    def read(self, *_):
        return b'{"ok": true}'

    def geturl(self):
        return HARMAN_URL

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def _capture_urlopen(module, monkeypatch, seen):
    def fake_urlopen(_request, timeout, context):
        seen["context"] = context
        return _Response()

    monkeypatch.setattr(module, "urlopen", fake_urlopen)


def _capture_ipv4_opener(monkeypatch, seen):
    def fake_build_opener(handler, *_):
        seen["context"] = handler._context
        return type("Opener", (), {"open": lambda self, *_args, **_kwargs: _Response()})()

    monkeypatch.setattr(http, "build_opener", fake_build_opener)


HARMAN_URL = "https://jobsearch.harman.com/en_US/careers/SearchJobs"
FETCH_PATHS = {
    "fetch_text": (lambda mp, seen: _capture_urlopen(http, mp, seen), lambda: http.fetch_text(HARMAN_URL, 5)),
    "fetch_text_ipv4": (_capture_ipv4_opener, lambda: http.fetch_text_ipv4(HARMAN_URL, 5)),
    "post_json": (lambda mp, seen: _capture_urlopen(http, mp, seen), lambda: http.post_json(HARMAN_URL, {}, 5)),
    "source_quality.fetch_text": (
        lambda mp, seen: _capture_urlopen(source_quality, mp, seen),
        lambda: source_quality.fetch_text(HARMAN_URL, 5),
    ),
    "probe_career_source.fetch_http": (
        lambda mp, seen: _capture_urlopen(probe_career_source, mp, seen),
        lambda: probe_career_source.fetch_http(HARMAN_URL, 5),
    ),
}


@pytest.mark.parametrize("path", sorted(FETCH_PATHS))
def test_every_https_fetch_path_verifies_with_the_shared_context(path, monkeypatch):
    install, fetch = FETCH_PATHS[path]
    seen = {}
    install(monkeypatch, seen)

    fetch()

    assert SECTIGO_OV_R36 in _common_names(seen["context"])
    assert not seen["context"].verify_flags & ssl.VERIFY_X509_PARTIAL_CHAIN
