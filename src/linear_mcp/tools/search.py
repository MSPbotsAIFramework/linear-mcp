"""Search candidates only become visible after verification against the existing list."""
from typing import Annotated
from uuid import UUID

from mcp.types import ToolAnnotations
from pydantic import Field, StrictStr

from .._json import dump_json_capped, error_envelope
from ._common import NO_TOKEN

Term = Annotated[StrictStr, Field(min_length=1, max_length=128)]
Page = Annotated[int, Field(strict=True, ge=0, le=4)]
Limit = Annotated[int, Field(strict=True, ge=1, le=50)]
READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True)
KINDS = {"Issues": ("issues", "title"), "Projects": ("projects", "name")}


def queries(kind):
    entity, field = KINDS[kind]
    selected = f"id archivedAt {field}"
    search = f"""
    query Search{kind}($term: String!, $first: Int!, $after: String) {{
      search{kind}(term: $term, first: $first, after: $after, includeArchived: false, includeComments: false) {{
        nodes {{ {selected} }}
        pageInfo {{ hasNextPage endCursor }}
      }}
    }}"""
    visible = f"""
    query Verify{kind}($ids: [ID!]!, $first: Int!) {{
      {entity}(first: $first, includeArchived: false, filter: {{id: {{in: $ids}}}}) {{
        nodes {{ {selected} }}
      }}
    }}"""
    return search, visible


def require(condition):
    if not condition:
        raise ValueError("Invalid search result")


def index(rows, field, limit):
    require(type(rows) is list and len(rows) <= limit)
    found = {}
    for row in rows:
        key = row["id"]
        require(type(key) is str and str(UUID(key)) == key and key not in found)
        require(row["archivedAt"] is None)
        title = row[field]
        require(type(title) is str and 0 < len(title) <= 512 and title.isprintable())
        found[key] = title
    return found


async def lookup(factory, kind, term, page, limit):
    if not term.strip() or not term.isprintable():
        return error_envelope("invalid_argument", "Search text required", False)
    try:
        client = factory()
        if client is None:
            return NO_TOKEN
        search, verify = queries(kind)
        entity, field = KINDS[kind]
        result = {"page": page, entity: []}
        after = None
        seen = set()
        for number in range(page + 1):
            data = await client.execute(search, {"term": term, "first": limit, "after": after})
            require(not data.get("errors"))
            response = data["search" + kind]
            if number == page:
                break
            info = response["pageInfo"]
            if info["hasNextPage"] is False:
                return dump_json_capped(result)
            after = info["endCursor"]
            require(info["hasNextPage"] is True and type(after) is str and 0 < len(after) <= 1024)
            require(after.isprintable() and after not in seen)
            seen.add(after)
        candidates = index(response["nodes"], field, limit)
        ids = [key for key, label in candidates.items() if term.casefold() in label.casefold()]
        if ids:
            data = await client.execute(verify, {"ids": ids, "first": len(ids)})
            require(not data.get("errors"))
            visible = index(data[entity]["nodes"], field, len(ids))
            require(visible.keys() <= set(ids))
            result[entity] = [{"id": key, field: visible[key]} for key in ids if visible.get(key) == candidates[key]]
        return dump_json_capped(result)
    except Exception:
        return error_envelope("upstream_error", "Unable to verify search results", False)


def register(mcp, factory):
    @mcp.tool(annotations=READ, meta={"category": "issues", "tags": ["issues", "search"]})
    async def linear_search_issues(term: Term, page: Page = 0, limit: Limit = 25) -> str:
        """Find visible issue titles containing text. Pages 0–4 may be empty."""
        return await lookup(factory, "Issues", term, page, limit)

    @mcp.tool(annotations=READ, meta={"category": "projects", "tags": ["projects", "search"]})
    async def linear_search_projects(term: Term, page: Page = 0, limit: Limit = 25) -> str:
        """Find visible project names containing text. Pages 0–4 may be empty."""
        return await lookup(factory, "Projects", term, page, limit)
