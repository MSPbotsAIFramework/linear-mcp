import json
import httpx
import pytest
import respx

from linear_mcp.config import Settings
from linear_mcp.server import create_mcp_server
from linear_mcp.linear_client import DEFAULT_BASE_URL
from linear_mcp.tools.priority import QUERY, LABELS


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "ok", "dup", "negative", "bad", "short", "long", "wrong", "bool", "float",
    "null", "denied", "missing", "partial", "redirect", "nested", "timeout"
])
@respx.mock
async def test_priority(case):
    data = [{"label": label, "priority": i, "other": "secret"} for i,label in enumerate(LABELS)]
    if case in ("dup", "negative", "bad", "bool", "float"):
        data[0]["priority"] = dict(dup=1,negative=-1,bad=5,bool=False,float=0.0)[case]
    if case == "short": data.pop()
    if case == "long": data.append(data[0])
    if case == "wrong": data[0]["label"] = "secret"
    if case == "nested": data[0]["label"] = ["secret"]
    payload = {"data": {"issuePriorityValues": None if case=="null" else data[::-1]}}
    if case == "partial": payload["errors"] = [{"message":"secret"}]
    route = respx.post(DEFAULT_BASE_URL)
    if case == "timeout":
        route.mock(side_effect=httpx.ReadTimeout("secret"))
    else:
        route.mock(return_value=httpx.Response(
            {"denied":403,"redirect":302}.get(case,200),json=payload,
            headers={"Location":"https://example.invalid/", "Set-Cookie":"k=secret"}))
    server = create_mcp_server(Settings(mcp_transport="http" if case=="missing" else "stdio",
                                        linear_api_key="" if case=="missing" else "mock"))
    for _ in range(2):
        out = (await server.call_tool("linear_list_issue_priorities", {}))[0][0].text
        assert "secret" not in out
        if case=="ok":
            assert json.loads(out)["priorities"] == [{"priority":i,"label":v} for i,v in enumerate(LABELS)]
        else:
            assert "error" in json.loads(out)
    assert route.call_count == (0 if case=="missing" else 2)
    for req, _ in route.calls:
        assert "cookie" not in req.headers and req.headers["authorization"] == "mock"
        assert json.loads(req.content) == {"query":QUERY}
