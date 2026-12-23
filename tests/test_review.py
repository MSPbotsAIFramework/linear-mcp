"""Review rules for the generated Linear tools: withheld fields, paging, write-once, descriptions, default-off."""
import json

import httpx
import pytest
from mcp.server.fastmcp import FastMCP

from linear_mcp.linear_client import LinearClient
from linear_mcp.tools import generated as G
from linear_mcp.tools.generated_ops import OPS

from .test_generated import BY, _Mock, _app, _args, _text  # noqa: F401
from .test_generated import _no_sleep  # noqa: F401

@pytest.mark.parametrize("key", ["avatarUrl", "logoUrl", "emailAddress", "forwardingEmailAddress", "apiKey", "signing-secret", "access token",
                                 "hourlyRate", "cost", "price", "revenue", "budget", "externalLinks", "orgLogin", "username", "phone",
                                 "customFields", "connectionString", "command", "script"])
def test_withheld_names(key):
    assert G.withheld(key)
    assert json.loads(G.render({"x": {key: "v", "id": "1"}})) == {"x": {"id": "1"}}


@pytest.mark.parametrize("key", ["id", "name", "key", "issueCount", "costCentre", "cost_centre", "exchangeRate", "emailedAt", "displayName", "description"])
def test_kept_names(key):
    assert not G.withheld(key)


@pytest.mark.asyncio
async def test_response_drops_withheld_fields_at_depth():
    op = BY["linear_teams"]
    payload = {"data": {op["field"]: {"nodes": [{"id": "1", "name": "T", "owner": {"id": "2", "avatarUrl": "http://x", "email": "a@b"}}],
                                      "pageInfo": {"hasNextPage": False}}}}
    with _Mock(lambda n, r: (200, payload)):
        out = _text(await _app().call_tool("linear_teams", {}))
    assert "http://x" not in out and "a@b" not in out and '"id":"2"' in out


@pytest.mark.asyncio
async def test_filter_and_sort_on_withheld_fields_rejected():
    with _Mock(lambda n, r: (200, {"data": {}})) as m:
        out = _text(await _app().call_tool("linear_users", {"filter": {"or": [{"email": {"eq": "a@b"}}]}}))
        assert "invalid_argument" in out and "withholds" in out
        out = _text(await _app().call_tool("linear_users", {"filter": {"name": {"eq": "email"}}}))
        assert "invalid_argument" not in out
    assert len(m.calls) == 1


def test_withheld_names_removed_from_filter_descriptions():
    op = BY["linear_users"]
    p = [x for x in op["args"] if x["wire"] == "filter"][0]
    d = G.clean_desc(p["desc"])
    assert "email:" not in d and "name:" in d


@pytest.mark.asyncio
async def test_page_size_capped_and_next_page_hint():
    op = BY["linear_teams"]
    payload = {"data": {op["field"]: {"nodes": [{"id": "1"}], "pageInfo": {"hasNextPage": True, "endCursor": "CUR"}}}}
    with _Mock(lambda n, r: (200, payload)) as m:
        out = json.loads(_text(await _app().call_tool("linear_teams", {"first": 250})))
    assert json.loads(m.calls[0].content)["variables"]["first"] == G.MAX_PAGE
    assert "after=CUR" in out["result"]["next_page"]
    with _Mock(lambda n, r: (200, payload)) as m:
        await _app().call_tool("linear_teams", {})
    assert json.loads(m.calls[0].content)["variables"]["first"] == G.MAX_PAGE


@pytest.mark.asyncio
async def test_oversized_page_says_how_to_continue():
    op = BY["linear_teams"]
    nodes = [{"id": str(i), "description": "d" * 500} for i in range(50)]
    payload = {"data": {op["field"]: {"nodes": nodes, "pageInfo": {"hasNextPage": True, "endCursor": "C"}}}}
    with _Mock(lambda n, r: (200, payload)):
        out = json.loads(_text(await _app().call_tool("linear_teams", {})))
    assert out["truncated"] is True and "first=" in out["message"] and "endCursor" in out["message"]


WRITE = "linear_issue_create"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [500, 502, 302])
async def test_write_unknown_outcome_not_retried(status):
    with _Mock(lambda n, r: (status, {"x": 1})) as m:
        out = json.loads(_text(await _app().call_tool(WRITE, _args(BY[WRITE]))))
    assert len(m.calls) == 1
    assert out["error"]["retryable"] is False and "may already have been made" in out["error"]["message"]


@pytest.mark.asyncio
async def test_write_timeout_not_retried(monkeypatch):
    calls = []

    async def send(client, request, **kw):
        calls.append(1)
        raise httpx.ReadTimeout("t")

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    out = json.loads(_text(await _app().call_tool(WRITE, _args(BY[WRITE]))))
    assert len(calls) == 1 and out["error"]["retryable"] is False and "may already" in out["error"]["message"]


@pytest.mark.asyncio
async def test_write_empty_result_is_unknown():
    with _Mock(lambda n, r: (200, {"data": {WRITE: None}})):
        out = json.loads(_text(await _app().call_tool(WRITE, _args(BY[WRITE]))))
    assert out["error"]["retryable"] is False and "may already" in out["error"]["message"]


@pytest.mark.asyncio
async def test_write_429_is_retryable_after_exhausting_client_retries():
    with _Mock(lambda n, r: (429, {})) as m:
        out = json.loads(_text(await _app().call_tool(WRITE, _args(BY[WRITE]))))
    assert out["error"]["retryable"] is True and out["error"]["message"].startswith("Not executed")
    assert len(m.calls) == 4


@pytest.mark.asyncio
async def test_write_4xx_and_graphql_error_show_real_reason():
    with _Mock(lambda n, r: (400, {"error": "Team is archived"})):
        out = json.loads(_text(await _app().call_tool(WRITE, _args(BY[WRITE]))))
    assert out["error"]["code"] == "invalid_argument" and "Team is archived" in out["error"]["message"] and out["error"]["retryable"] is False
    with _Mock(lambda n, r: (200, {"errors": [{"message": "Entity not found", "extensions": {"code": "NOT_FOUND"}}]})) as m:
        out = json.loads(_text(await _app().call_tool(WRITE, _args(BY[WRITE]))))
    assert "Entity not found" in out["error"]["message"] and out["error"]["retryable"] is False and len(m.calls) == 1


@pytest.mark.asyncio
async def test_redirect_not_followed_on_write():
    def responder(n, r):
        return 307, {}

    with _Mock(responder) as m:
        await _app().call_tool(WRITE, _args(BY[WRITE]))
    assert len(m.calls) == 1


@pytest.mark.asyncio
async def test_descriptions_untested_and_no_confirm_param():
    app = _app()
    tools = await app.list_tools()
    assert tools
    for t in tools:
        assert "[not yet tested with a live account]" in t.description, t.name
        assert "confirm" not in t.inputSchema.get("properties", {}), t.name
        assert "<br" not in t.description
    d = next(t for t in tools if t.name == "linear_issue_delete").description
    assert "delete" in d.lower() and "cannot be undone" in d


@pytest.mark.asyncio
async def test_default_served_classes_and_manifest_size():
    app = FastMCP("t")
    G.register(app, lambda: LinearClient("k"), check_grant=lambda n: True)
    tools = await app.list_tools()
    served = {o["name"] for o in OPS if o["cls"] == "read"}
    assert {t.name for t in tools} == served
    assert BY["linear_issue_import_check_csv"]["cls"] == "restricted_read"
    assert len(json.dumps([t.model_dump(mode="json") for t in tools])) < 1_000_000
