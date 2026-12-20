"""Detail reads restricted to non-deprecated fields already present in list tools."""

from uuid import UUID
from mcp.types import ToolAnnotations
from .._json import dump_json_capped, error_envelope
from ..linear_client import LinearError
from ._common import NO_TOKEN

FIELDS = {
    "team": ("team", "id name key"),
    "project": ("project", "id name"),
    "user": ("user", "id name active"),
    "label": ("issueLabel", "id name color"),
    "workflow_state": ("workflowState", "id name type position"),
}
READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True)


def register(mcp, client_factory):
    def bind(category, field, fields):
        # All GraphQL syntax is from constants. Only variables contain user input.
        team_check = "team { id }" if category == "workflow_state" else ""
        query = f"query Lookup($id: String!) {{ {field}(id: $id) {{ {fields} archivedAt {team_check} }} }}"

        tool = mcp.tool(
            name=f"linear_get_{category}",
            description=f"Get a visible Linear {category.replace('_', ' ')} summary by UUID.",
            annotations=READ,
            meta={
                "category": category,
                "tags": ["linear", category],
                "operationId": "Query." + field,
                "requiresExplicitGrant": False,
            },
        )

        async def lookup(id: UUID, team_id=None) -> str:
            client = client_factory()
            if client is None:
                return NO_TOKEN
            try:
                result = await client.execute(query, {"id": str(id)})
            except LinearError as exc:
                return error_envelope(exc.code, "Linear lookup failed", exc.retryable)
            row = result.get(field) if isinstance(result, dict) else None
            if (
                not isinstance(row, dict)
                or row.get("id") != str(id)
                or row.get("archivedAt", True) is not None
                or (
                    team_id is not None
                    and (
                        not isinstance(row.get("team"), dict)
                        or row["team"].get("id") != str(team_id)
                    )
                )
            ):
                return error_envelope("not_found", "Record not found or not visible", False)
            return dump_json_capped(
                {k: row[k] for k in fields.split() if type(row.get(k)) in (str, int, float, bool)}
            )

        if category == "workflow_state":

            @tool
            async def get_team_state(id: UUID, team_id: UUID) -> str:
                return await lookup(id, team_id)
        else:

            @tool
            async def get_summary(id: UUID) -> str:
                return await lookup(id)

    for category, (field, fields) in FIELDS.items():
        bind(category, field, fields)
