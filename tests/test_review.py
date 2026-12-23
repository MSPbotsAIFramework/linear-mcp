"""Review rules for the generated Linear tools: withheld fields, paging, write-once, descriptions, default-off."""
import json
import re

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
    served = {o["name"] for o in OPS if o["name"] not in G.NEVER_SERVED}
    assert {t.name for t in tools} == served
    assert all(t.meta["requiresExplicitGrant"] is True for t in tools)
    assert BY["linear_issue_import_check_csv"]["cls"] == "restricted_read"
    assert len(json.dumps([t.model_dump(mode="json") for t in tools])) < 3_000_000


SECRET_TOOLS = {"linear_integration_git_hub_enterprise_server_connect": "webhookSecret", "linear_webhook_create": "secret", "linear_integration_gitlab_connect": "webhookSecret",
                "linear_integration_github_commit_create": "webhookSecret"}


@pytest.mark.asyncio
@pytest.mark.parametrize("name,key", sorted(SECRET_TOOLS.items()))
async def test_secret_is_returned_only_by_its_own_tool(name, key):
    op = BY[name]
    assert key in G.document(op)
    app = _app()
    tool = next(t for t in await app.list_tools() if t.name == name)
    assert tool.description.startswith("Returns a secret in plain text")
    body = {"success": True, "webhookSecret": "S3CRET", "webhook": {"id": "w", "secret": "S3CRET"}}
    with _Mock(lambda n, r: (200, {"data": {op["field"]: body}})):
        out = _text(await app.call_tool(name, _args(op)))
    assert "S3CRET" in out
    for other in OPS:
        if other["name"] != name:
            assert key not in G.document(other) or other["name"] in SECRET_TOOLS


@pytest.mark.asyncio
async def test_secret_tool_string_not_cut_but_normal_tool_is():
    op = BY["linear_webhook_create"]
    tok = "T" * 2500
    with _Mock(lambda n, r: (200, {"data": {op["field"]: {"success": True, "webhook": {"id": "w", "secret": tok}}}})):
        out = _text(await _app().call_tool(op["name"], _args(op)))
    assert tok in out
    op = BY["linear_webhook_update"]
    with _Mock(lambda n, r: (200, {"data": {op["field"]: {"success": True, "webhook": {"id": "w", "label": "L" * 2500}}}})):
        out = _text(await _app().call_tool(op["name"], _args(op)))
    assert "L" * 2500 not in out and "L" * 600 in out


@pytest.mark.asyncio
async def test_other_tools_strip_secret():
    op = BY["linear_webhook_update"]
    with _Mock(lambda n, r: (200, {"data": {op["field"]: {"success": True, "webhook": {"id": "w", "secret": "S3CRET"}}}})):
        out = _text(await _app().call_tool(op["name"], _args(op)))
    assert "S3CRET" not in out


def test_unarchive_and_cancel_are_not_destructive_but_archive_is():
    for n in ("linear_issue_unarchive", "linear_organization_cancel_delete", "linear_organization_delete_challenge", "linear_webhook_create"):
        assert not G._destructive(BY[n]), n
    for n in ("linear_issue_archive", "linear_webhook_delete", "linear_notification_archive_all", "linear_issue_remove_label"):
        assert G._destructive(BY[n]), n


@pytest.mark.asyncio
async def test_write_graphql_error_with_unknown_code_is_unknown_outcome():
    op = BY["linear_webhook_delete"]
    body = {"errors": [{"message": "Internal server error", "extensions": {"code": "INTERNAL_SERVER_ERROR"}}], "data": None}
    with _Mock(lambda n, r: (200, body)):
        out = _text(await _app().call_tool(op["name"], _args(op)))
    assert "may already have been made" in out and "\"retryable\": false" in out


def test_error_echo_fields_are_withheld_and_ghes_secret_is_exposed():
    assert G.withheld("errorRequest") and G.withheld("errorResponseHeaders") and G.withheld("errorResponseBody")
    assert "webhookSecret" in G.document(BY["linear_integration_git_hub_enterprise_server_connect"])


@pytest.mark.asyncio
@pytest.mark.parametrize("code,expect", [("INTERNAL_SERVER_ERROR", "may already have been made"), ("NOT_FOUND", "Entity not found")])
async def test_error_after_rate_limit_in_200_is_reported_not_retried(code, expect):
    op = BY["linear_webhook_delete"]
    seq = iter([{"errors": [{"message": "slow", "extensions": {"code": "RATELIMITED"}}]},
                {"errors": [{"message": "Entity not found", "extensions": {"code": code}}]}] * 3)
    with _Mock(lambda n, r: (200, next(seq))) as m:
        out = _text(await _app().call_tool(op["name"], _args(op)))
    assert expect in out and "Not executed" not in out and len(m.calls) == 2


PARTIAL = {"data": {"issueCreate": {"success": True, "issue": {"id": "1"}}},
           "errors": [{"message": "no access", "extensions": {"code": "FORBIDDEN"}}]}


@pytest.mark.asyncio
async def test_write_with_data_and_errors_is_unknown_outcome_with_data():
    with _Mock(lambda n, r: (200, PARTIAL)) as m:
        out = json.loads(_text(await _app().call_tool(WRITE, _args(BY[WRITE]))))
    assert len(m.calls) == 1
    assert out["error"]["code"] != "unauthorized" and out["error"]["retryable"] is False
    assert "may already have been carried out, verify first" in out["error"]["message"]
    assert out["data"]["issueCreate"]["issue"]["id"] == "1"


@pytest.mark.asyncio
async def test_write_with_null_data_and_forbidden_stays_unauthorized():
    body = {"data": {"issueCreate": None}, "errors": PARTIAL["errors"]}
    with _Mock(lambda n, r: (200, body)):
        out = json.loads(_text(await _app().call_tool(WRITE, _args(BY[WRITE]))))
    assert out["error"]["code"] == "unauthorized"


@pytest.mark.asyncio
async def test_write_data_and_errors_after_rate_limit_retry_is_unknown_outcome():
    limited = {"errors": [{"message": "slow", "extensions": {"code": "RATELIMITED"}}]}
    replies = iter([limited, PARTIAL])
    with _Mock(lambda n, r: (200, next(replies))) as m:
        out = json.loads(_text(await _app().call_tool(WRITE, _args(BY[WRITE]))))
    assert len(m.calls) == 2
    assert out["error"]["retryable"] is False and "verify first" in out["error"]["message"] and out["data"]


@pytest.mark.asyncio
async def test_read_with_data_and_errors_still_fails_as_before():
    op = BY["linear_teams"]
    body = {"data": {op["field"]: {"nodes": [{"id": "1"}]}}, "errors": PARTIAL["errors"]}
    with _Mock(lambda n, r: (200, body)):
        out = json.loads(_text(await _app().call_tool("linear_teams", {})))
    assert out["error"]["code"] == "unauthorized"


INTAKE = ["linear_email_intake_address", "linear_email_intake_addresses", "linear_email_intake_address_create",
          "linear_email_intake_address_rotate", "linear_email_intake_address_update"]


@pytest.mark.parametrize("name", INTAKE)
def test_intake_address_not_selected_and_description_says_withheld(name):
    op = BY[name]
    doc = G.document(op)
    assert not re.search(r"\baddress\b", doc)
    assert "inbound email address is withheld" in G._note(op)


def test_address_key_is_withheld_everywhere():
    assert G.withheld("address")
    assert json.loads(G.render({"x": {"address": "a@in.linear.app", "id": "1"}})) == {"x": {"id": "1"}}


@pytest.mark.asyncio
async def test_intake_tool_result_has_no_address_and_filter_cannot_name_it():
    op = BY["linear_email_intake_address"]
    payload = {"data": {op["field"]: {"id": "1", "address": "secret@in.linear.app", "enabled": True}}}
    with _Mock(lambda n, r: (200, payload)):
        out = _text(await _app().call_tool(op["name"], _args(op)))
    assert "secret@in" not in out and '"id":"1"' in out
    assert not [a for a in BY["linear_email_intake_addresses"]["args"] if a["wire"] in ("filter", "address") or "address" in str(a.get("enum")).lower()]
