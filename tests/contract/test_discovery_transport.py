"""HTTP belongs behind discover.http, including in browser adapters and shared code."""

import ast
from importlib.util import resolve_name
from pathlib import Path

import pytest


# Block transport entry points, not whole stdlib modules (parsing, errors, types).
NETWORK = {
    "urllib.request": {"urlopen", "urlretrieve", "build_opener", "install_opener",
                       "OpenerDirector", "URLopener", "FancyURLopener", "HTTPHandler", "HTTPSHandler"},
    "http.client": {"HTTPConnection", "HTTPSConnection"},
    "socket": {"socket", "create_connection", "SocketType"},
    "asyncio": {"open_connection"},
    "discover.http": {"urlopen", "build_opener", "HTTPSHandler", "_fetch", "_IPv4HTTPSHandler",
                      "_IPv4HTTPSConnection", "_create_ipv4_connection"},
}
CLIENTS = {"requests", "httpx", "httpcore", "aiohttp", "urllib3", "pycurl", "curl_cffi",
           "httplib2", "httpx_socks", "tls_client", "websocket", "websockets"}


def _transport(name):
    # Also catch clients accessed via imports held by the transport module.
    if name.startswith(("discover.http.socket.", "discover.http.http.client.")):
        name = name.removeprefix("discover.http.")
    parts = name.split(".")
    if parts[0] in CLIENTS and len(parts) > 1:
        return not any(p in {"exceptions", "errors", "URL", "URLTypes", "QueryParams", "Headers"}
                       or p.endswith(("Error", "Exception")) for p in parts)
    if any(name.startswith(module + ".") and name[len(module) + 1:].split(".")[0] in attrs
           for module, attrs in NETWORK.items()):
        return True
    # Playwright navigation and DOM observation are separate. Its API client isn't.
    return (".request." in name or ".APIRequestContext." in name) and parts[-1] in {
        "get", "post", "put", "patch", "head", "delete", "fetch", "new_context",
    }


def _imports(tree, package):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for item in node.names:
                # Without an alias the entire qualified name is available.
                yield item.asname or item.name, item.name
        if isinstance(node, ast.ImportFrom):
            module = resolve_name("." * node.level + (node.module or ""), package)
            for item in node.names:
                yield item.asname or item.name, f"{module}.{item.name}"


def _violations(scripts):
    """Follow ordinary local imports, including re-exports outside the provider tree."""
    modules = {path.relative_to(scripts).with_suffix("").as_posix().replace("/", ".").removesuffix(".__init__"): path
               for path in scripts.rglob("*.py")}
    pending = {name for name in modules if name == "discover" or name.startswith("discover.")}
    trees, aliases = {}, {}
    while pending:
        module = pending.pop()
        if module in trees or module == "discover.http":
            continue
        path = modules[module]
        package = module if path.stem == "__init__" else module.rpartition(".")[0]
        tree = trees[module] = ast.parse(path.read_text())
        for local, target in _imports(tree, package):
            aliases[f"{module}.{local}"] = target
            while target:
                if target in modules:
                    pending.add(target)
                target = target.rpartition(".")[0]

    def resolve(name):
        seen = set()
        while True:
            prefix = name
            while prefix and prefix not in aliases:
                prefix = prefix.rpartition(".")[0]
            if not prefix or prefix in seen:
                break
            seen.add(prefix)
            name = aliases[prefix] + name[len(prefix):]
        return name

    def qualified(module, node):
        if isinstance(node, ast.Name):
            return resolve(f"{module}.{node.id}")
        if isinstance(node, ast.Attribute):
            return resolve(f"{qualified(module, node.value)}.{node.attr}")
        return ""

    for module, tree in trees.items():
        # Check references too, so assigning or passing a client to a helper counts.
        annotations = {part for node in ast.walk(tree) for field in ("annotation", "returns")
                       if (annotation := getattr(node, field, None)) for part in ast.walk(annotation)}
        for node in ast.walk(tree):
            if node in annotations:
                continue
            if isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Load):
                name = qualified(module, node)
                if _transport(name):
                    yield f"{module}:{node.lineno} uses {name}"
            if isinstance(node, ast.ImportFrom) and node.names[0].name == "*":
                yield f"{module}:{node.lineno} hides imports behind *"
            if isinstance(node, ast.Call) and qualified(module, node.func) in {
                "subprocess.run", "subprocess.Popen", "subprocess.call", "subprocess.check_call",
                "subprocess.check_output", "os.system", "os.popen",
            }:
                command = node.args[0] if node.args else None
                if isinstance(command, (ast.List, ast.Tuple)) and command.elts:
                    command = command.elts[0]
                if isinstance(command, ast.Constant) and isinstance(command.value, str):
                    executable = command.value.split()
                    if executable and Path(executable[0]).name in {"curl", "wget", "http", "https"}:
                        yield f"{module}:{node.lineno} launches {executable[0]}"


def test_discovery_uses_shared_http(repo_root):
    errors = sorted(set(_violations(repo_root / "scripts")))
    assert not errors, "Use discover.http for discovery requests:\n" + "\n".join(errors)


@pytest.mark.parametrize("snippet", [
    "import urllib.request as web; web.urlopen(url)",
    "import urllib.request; urllib.request.urlretrieve(url)",
    "from urllib import request as r; r.build_opener().open(url)",
    "from urllib.request import urlopen as read; fetch = read; fetch(url)",
    "import requests as r; r.Session().get(url)",
    "from httpx import Client as C; C().get(url)",
    "import aiohttp; aiohttp.ClientSession()",
    "from http import client; client.HTTPSConnection(host)",
    "from socket import create_connection as connect; connect(addr)",
    "import urllib3; urllib3.PoolManager()",
    "from discover import http as h; h.urlopen(req)",
    "from .http import _fetch as get; get(req)",
    "page.request.get(url)",
    "import subprocess as sp; sp.run(['curl', url])",
    "from discover.http import socket as s; s.create_connection(addr)",
    "import nested.network; nested.network.load(url)",
    "from helper import download; download(url)",
    "from helper import fetch as read; read(url)",
])
def test_transport_bypass_is_rejected(tmp_path, snippet):
    (tmp_path / "discover").mkdir()
    (tmp_path / "discover/browser.py").write_text(snippet)
    helper = ("from urllib.request import urlopen as fetch" if "fetch as read" in snippet
              else "def download(url):\n    import requests\n    return requests.get(url)")
    if "nested.network" in snippet:
        (tmp_path / "nested").mkdir()
        (tmp_path / "nested/network.py").write_text("import httpx; load = httpx.get")
    (tmp_path / "helper.py").write_text(helper)
    assert list(_violations(tmp_path))


def test_legitimate_provider_imports_and_navigation(tmp_path):
    (tmp_path / "discover").mkdir()
    (tmp_path / "discover/browser.py").write_text("""
from urllib import parse as urls
from urllib.error import HTTPError
import http.client as client
from discover import http
from playwright.sync_api import sync_playwright
def lookup(response: client.HTTPResponse) -> client.HTTPConnection | None:
    try:
        page.goto(urls.urljoin(base, path))
        http.fetch_text_ipv4(url)
        http.fetch_json(url, 5)
    except HTTPError:
        pass
""")
    assert not list(_violations(tmp_path))
