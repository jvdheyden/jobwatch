"""Model transport and provider activation have no real service dependencies."""

import json
import os

import pytest

import provider_repair
import repair_model
from discover.descriptions import original_role_excerpt


class Connection:
    status = 200

    def request(self, method, path, body, headers):
        assert (method, path) == ("POST", "/v1/responses")
        assert headers["Authorization"] == "Bearer model-key"
        assert "model-key" not in body
        self.request_body = json.loads(body)

    def getresponse(self):
        return self

    def read(self, limit):
        return json.dumps(self.body).encode()[:limit]


def test_transport_supplies_no_tools_or_credentials_to_model():
    connection = Connection()
    connection.body = {"status": "completed", "output": [
        {"type": "reasoning"},
        {"type": "message", "content": [{"type": "output_text", "text": "response"}]},
    ]}
    assert repair_model.complete(connection, {"key": "model-key", "model": "chosen", "input": "prompt"}) == "response"
    assert connection.request_body == {
        "input": "prompt", "model": "chosen", "store": False, "tools": [], "max_output_tokens": 4096,
    }


@pytest.mark.parametrize("status,body", [
    (307, {}),
    (403, {}),
    (200, {"status": "incomplete", "output": []}),
    (200, {"status": "completed", "output": [{"type": "message", "content": [{"type": "refusal"}]}]}),
])
def test_transport_never_redirects_or_uses_incomplete_response(status, body):
    connection = Connection()
    connection.status, connection.body = status, body
    with pytest.raises(ValueError):
        repair_model.complete(connection, {"key": "model-key", "input": "prompt"})


@pytest.mark.parametrize("interrupt", ["before", "after"])
def test_interrupted_activation_never_leaves_partial_source(tmp_path, monkeypatch, interrupt):
    path = tmp_path / "provider.py"
    path.write_bytes(b"old")
    path.chmod(0o640)
    replace = os.replace

    def stop(source, dest):
        if interrupt == "after":
            replace(source, dest)
        raise KeyboardInterrupt

    monkeypatch.setattr(os, "replace", stop)
    with pytest.raises(KeyboardInterrupt):
        provider_repair.activate(path, b"old", b"new")
    assert path.read_bytes() == (b"old" if interrupt == "before" else b"new")
    assert path.stat().st_mode & 0o777 == 0o640
    assert [p for p in tmp_path.iterdir() if p.is_file()] == [path]


@pytest.mark.parametrize("heading", ["What you’ll do", "Responsibilities", "Ihre Aufgaben"])
def test_official_excerpt_includes_characters_lost_by_classifier_folding(heading):
    duty = f"{heading}: Build software for München and 東京"
    page = f"Über uns. {duty}. Requirements: Experience in Python."
    assert original_role_excerpt(page) == duty
    assert not original_role_excerpt(page + " " + page)
