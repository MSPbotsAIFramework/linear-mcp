"""Read the public priority dictionary without loading any issue or user."""
import httpx

from .._json import dump_json_capped, error_envelope
from ._common import NO_TOKEN

QUERY = "query PriorityScale { issuePriorityValues { priority label } }"
LABELS = ("No priority", "Urgent", "High", "Medium", "Low")


def register(mcp, client_factory):
    @mcp.tool(
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
        meta={"category": "issues", "tags": ["linear", "issues", "priority"],
              "operationId": "Query.issuePriorityValues", "requiresExplicitGrant": False},
    )
    async def linear_list_issue_priorities() -> str:
        """Read the verified Linear priority labels and codes for creating or updating issues."""
        try:
            client = client_factory()
            if client is None:
                return NO_TOKEN
            data = await client.priority_dictionary(QUERY)
            rows = data["issuePriorityValues"]
            if type(rows) is not list or len(rows) != len(LABELS):
                raise ValueError
            found = {}
            for row in rows:
                code = row["priority"]
                if (type(code) is not int or code in found or not 0 <= code < len(LABELS)
                        or type(row["label"]) is not str or row["label"].casefold() != LABELS[code].casefold()):
                    raise ValueError
                found[code] = LABELS[code]
            return dump_json_capped({"priorities": [
                {"priority": k, "label": found[k]} for k in sorted(found)
            ]})
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (401, 403):
                return error_envelope("unauthorized", "Check Linear access", False)
        except Exception:
            pass
        return error_envelope("upstream_error", "Unable to verify priority scale", False)
