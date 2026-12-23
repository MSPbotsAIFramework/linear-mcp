"""Offline tests for the Linear tools generated from the public GraphQL schema: one parametrized case per operation.

Checks method, URL, headers, GraphQL document, variables, grant/confirm gating, _meta/annotations by class, response
trimming and the error envelope (writes: 429 retry only, never retryable=true). In-process mock transport; no network, no credentials.
"""
import json

import httpx
import pytest
from mcp.server.fastmcp import FastMCP

from linear_mcp.linear_client import DEFAULT_BASE_URL, LinearClient
from linear_mcp.tools import generated as G
from linear_mcp.tools.generated_ops import OPS, SELECTIONS

BY = {o["name"]: o for o in OPS}


class _Mock:
    """Patches httpx.AsyncClient.send (also covers the shared module-level client)."""

    def __init__(self, responder):
        self.responder, self.calls = responder, []

    def __enter__(self):
        mock = self

        async def send(client, request, **kw):
            await request.aread()
            mock.calls.append(request)
            status, body = mock.responder(len(mock.calls), request)
            return httpx.Response(status, json=body, request=request, headers={"Retry-After": "0"})

        self._orig = httpx.AsyncClient.send
        httpx.AsyncClient.send = send
        return self

    def __exit__(self, *a):
        httpx.AsyncClient.send = self._orig


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    import asyncio

    async def _fast(*a, **k):
        return None

    monkeypatch.setattr(asyncio, "sleep", _fast)


def _val(p):
    t = p["type"]
    if t == "array":
        if p.get("enum"):
            return [p["enum"][0]]
        return {"string": ["a", "b"], "integer": [1, 2], "number": [1.5], "boolean": [True]}.get(p["item"], [{"k": "v"}])
    if p.get("enum"):
        return p["enum"][0]
    return {"string": "v1", "integer": 7, "number": 1.5, "boolean": True, "object": {"k": "v"}, "any": {"k": "v"}}[t]


def _args(op):
    a = {p["py"]: _val(p) for p in op["args"]}
    return a


_GRANT = {"fn": lambda n: True}
_APP = FastMCP("t")
G.register(_APP, lambda: LinearClient("lin_api_test"), check_grant=lambda n: _GRANT["fn"](n), served=("read", "restricted_read", "write", "high_risk"))


def _app(grant=lambda n: True):
    _GRANT["fn"] = grant if grant is not None else (lambda n: False)
    return _APP


def _text(res):
    content = getattr(res, "content", None) or (res[0] if isinstance(res, tuple) else res)
    return "\n".join(getattr(c, "text", str(c)) for c in content)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(BY))
async def test_tool(name):
    op = BY[name]
    payload = {"data": {op["field"]: {"a": [1], "b": None, "c": "", "d": {}}}}
    with _Mock(lambda n, r: (200, payload)) as mock:
        out = _text(await _app().call_tool(name, _args(op)))
    assert len(mock.calls) == 1
    req = mock.calls[0]
    assert req.method == "POST" and str(req.url) == DEFAULT_BASE_URL
    assert req.headers["Authorization"] == "lin_api_test" and req.headers["Content-Type"] == "application/json"
    body = json.loads(req.content)
    assert body["query"] == G.document(op)
    assert body["query"].startswith(op["kind"] + " ") and f" {op['field']}" in body["query"]
    assert body["variables"] == {p["wire"]: _val(p) for p in op["args"]}  # every argument reaches the wire under its schema name
    for p in op["args"]:
        assert f"${p['wire']}: {p['gtype']}" in body["query"] and f"{p['wire']}: ${p['wire']}" in body["query"]
    exp = {"result": {"a": [1]}}
    if not any(p["wire"] in ("first", "last") for p in op["args"]) or op["kind"] != "query":
        assert json.loads(out) == exp  # nulls / empty values trimmed


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(BY))
async def test_gating_and_meta(name):
    op = BY[name]
    app = _app(grant=None)
    tool = app._tool_manager.get_tool(name)
    assert tool.meta["requiresExplicitGrant"] is True
    a = tool.annotations
    assert a.readOnlyHint is (op["cls"] in ("read", "restricted_read"))
    with _Mock(lambda n, r: (200, {"data": {}})) as mock:
        assert "unauthorized" in _text(await app.call_tool(name, _args(op)))
        app2 = _app(grant=lambda n: n == name)
        assert "confirm" not in tool.parameters["properties"]
        app3 = _app(grant=lambda n: n != name)
        assert "unauthorized" in _text(await app3.call_tool(name, _args(op)))
        assert mock.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(BY))
async def test_error_envelope(name):
    op = BY[name]
    is_write = op["cls"] in ("write", "high_risk")
    app = _app()
    for status, code in ((401, "unauthorized"), (429, "rate_limited"), (500, "upstream_error")):
        with _Mock(lambda n, r: (status, {"error": "boom"})) as mock:
            data = json.loads(_text(await app.call_tool(name, _args(op))))
        assert data["error"]["code"] == code
        assert data["error"]["retryable"] is (status == 429 or (status == 500 and not is_write))
        if is_write and status == 500:
            assert "may already have been made" in data["error"]["message"]
        if is_write and status == 429:
            assert data["error"]["message"].startswith("Not executed")
        # reads retry 429/5xx (1 + 3); writes retry 429 only and never 5xx
        want = 4 if (status == 429 or (status == 500 and not is_write)) else 1
        assert len(mock.calls) == want, (status, len(mock.calls))
    with _Mock(lambda n, r: (200, {"errors": [{"message": "bad", "extensions": {"code": "INVALID_INPUT"}}]})):
        data = json.loads(_text(await app.call_tool(name, _args(op))))
    assert data["error"]["code"] == "invalid_argument" and data["error"]["retryable"] is False


@pytest.mark.asyncio
async def test_registry_complete_and_unique():
    names = [t.name for t in await _app().list_tools()]
    assert len(OPS) == len(BY) and set(BY) <= set(names)
    assert all(o["ret"] in SELECTIONS for o in OPS)


def test_slim_caps():
    big = {"items": [{"id": i, "v": None} for i in range(200)], "s": "x" * 5000}
    out = json.loads(G.render(big))
    assert len(out["items"]) == G.MAX_ITEMS + 1 and "_truncated" in out["items"][-1]
    assert len(out["s"]) <= G.MAX_STR + 1
    huge = {"k%d" % i: "y" * 500 for i in range(200)}
    assert json.loads(G.render(huge))["truncated"] is True


@pytest.mark.asyncio
async def test_default_registration_hides_generated_tools():
    app = FastMCP("t")
    G.register(app, lambda: LinearClient("k"))  # no grant gate -> nothing generated is visible (reads included)
    assert [t.name for t in await app.list_tools()] == []


@pytest.mark.asyncio
async def test_graphql_rate_limit_inside_http_200_retried_for_writes():
    op = BY["linear_issue_create"]
    rl = {"errors": [{"message": "slow", "extensions": {"code": "RATELIMITED"}}]}
    ok = {"data": {"issueCreate": {"success": True}}}
    with _Mock(lambda n, r: (200, rl if n == 1 else ok)) as mock:
        out = json.loads(_text(await _app().call_tool("linear_issue_create", _args(op))))
    assert out == {"result": {"success": True}} and len(mock.calls) == 2


@pytest.mark.asyncio
async def test_non_json_200_on_write_is_unknown_but_read_unchanged():
    async def send(client, request, **kw):
        await request.aread()
        return httpx.Response(200, content=b"<html>ok</html>", headers={"Content-Type": "text/html"}, request=request)

    orig = httpx.AsyncClient.send
    httpx.AsyncClient.send = send
    try:
        op = BY["linear_issue_create"]
        out = json.loads(_text(await _app().call_tool("linear_issue_create", _args(op))))
        assert out["error"]["retryable"] is False and "may already have been made" in out["error"]["message"]
        read = next(o for o in OPS if o["cls"] == "read")
        out = _text(await _app().call_tool(read["name"], _args(read)))
        assert "may already have been made" not in out
    finally:
        httpx.AsyncClient.send = orig


_FORBIDDEN = __import__("re").compile(r"secret|token|password|apikey|signingkey|hash|calend|uploadurl|csvfileurl|authsettings|securitysettings", __import__("re").I)


def test_selections_never_return_credential_like_fields():
    """Return selections must not contain secrets, bearer-style hashes/signed or private links, or sign-in/security config blobs."""
    import re
    for typ, sel in SELECTIONS.items():
        bad = [w for w in re.findall(r"[A-Za-z_]+", sel) if _FORBIDDEN.search(w)]
        assert not bad, (typ, bad)


def test_credential_argument_operations_are_not_plain_read_or_write():
    """Operations that take a third-party token as an argument: queries are restricted_read, mutations high_risk."""
    assert BY["linear_issue_import_jql_check"]["cls"] == "restricted_read"
    for n in ("linear_issue_import_create_jira", "linear_issue_import_create_csvjira", "linear_issue_import_create_asana", "linear_issue_import_create_clubhouse"):
        assert BY[n]["cls"] == "high_risk", n
