import json
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from linear_mcp.tools.search import register


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,field", [("Issues", "title"), ("Projects", "name")])
@pytest.mark.parametrize("case", [
    "ok", "hidden", "archive", "error", "wrong", "mixed", "stale", "nested", "duplicate",
    "cursor", "empty", "next", "bool", "large", "unsafe", "expired", "missing", "mismatch",
])
async def test_search(kind, field, case):
    server = FastMCP()
    client = AsyncMock()
    register(server, lambda: None if case == "missing" else client)
    private = "SYNTHETIC_PRIVATE"
    obj = {"id": str(UUID(int=1)), field: "Shipping Plan", "archivedAt": None, "description": private}
    entity = kind.lower()
    args = {"term": "plan"}
    item = dict(obj)
    hits = {"search" + kind: {"nodes": [item]}}
    confirmed = {entity: {"nodes": [dict(obj)]}}
    row = confirmed[entity]["nodes"][0]
    responses = [hits, confirmed]
    if case in ("next", "cursor", "expired"):
        args["page"] = 1
        info = {"hasNextPage": case != "expired", "endCursor": [] if case == "cursor" else private}
        responses.insert(0, {"search" + kind: {"pageInfo": info}})
    if case == "hidden":
        confirmed[entity]["nodes"].clear()
    if case == "archive":
        row["archivedAt"] = private
    if case == "mismatch":
        item["archivedAt"] = private
    if case == "error":
        responses[-1] = ValueError(private)
    if case == "wrong":
        row["id"] = str(UUID(int=2))
    if case == "mixed":
        hits["errors"] = [{"message": private}]
    if case == "stale":
        row[field] = private
    if case == "nested":
        item[field] = {"body": private}
    if case == "duplicate":
        hits["search" + kind]["nodes"].append(item)
    if case == "empty":
        item[field] = private
    if case == "unsafe":
        args["term"] = " "
    client.execute.side_effect = responses
    name = "linear_search_" + entity
    if case in ("bool", "large"):
        args["page"] = True if case == "bool" else 5
        with pytest.raises(ToolError):
            await server.call_tool(name, args)
        client.execute.assert_not_called()
        return
    raw = (await server.call_tool(name, args))[0][0].text
    result = json.loads(raw)
    assert private not in raw
    if case in ("ok", "next"):
        assert result[entity] == [{"id": obj["id"], field: obj[field]}]
        assert client.execute.call_args.args[1]["ids"] == [obj["id"]]
    elif case in ("hidden", "expired", "stale", "empty"):
        assert result[entity] == []
    else:
        assert "error" in result
    for call in client.execute.await_args_list:
        assert "description" not in call.args[0] and "comments {" not in call.args[0]
