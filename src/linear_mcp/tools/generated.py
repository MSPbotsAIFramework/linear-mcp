"""Registrar for the tools generated from the public Linear GraphQL schema (see generated_ops.py).

One tool per Query / Mutation root field. Every generated tool is shipped switched off: it carries _meta.requiresExplicitGrant=true and is listed and run only
for requests that ask for it (explicit.py). Without a check_grant callable none is registered at all.
The GraphQL document is built from constants only; user input travels in GraphQL variables.
Change tools have no confirm parameter. Writes are sent once and never follow redirects; the client retries 429 / RATELIMITED only (nothing was executed then).
Fields that look like secrets, links, contact data or prices are withheld from every response and from filters / sorts.
"""
import inspect
import json
import re
from typing import Annotated, Any, Literal

from mcp.types import ToolAnnotations
from pydantic import Field

from ..linear_client import LinearError
from .generated_ops import OPS, SELECTIONS
from . import explicit

# Classes that are registered. Every one of them is switched off by default (requiresExplicitGrant, see explicit.py).
SERVED = ("read", "restricted_read", "write", "high_risk")
# Tools that would return a password, key or token in plain text are never registered. No Linear operation does: secret-like
# fields are not in any selection and are also stripped by withheld().
NEVER_SERVED = frozenset()
# The only tools that return a secret in plain text: (text added to the selection, key that is kept in that tool's result).
SECRET_OPS = {
    "linear_webhook_create": ("updatedAt url }", "updatedAt url secret }", "secret"),
    "linear_integration_gitlab_connect": ("lastSyncId success", "lastSyncId success webhookSecret", "webhookSecret"),
    "linear_integration_git_hub_enterprise_server_connect": ("setupUrl success", "setupUrl success webhookSecret", "webhookSecret"),
    "linear_integration_github_commit_create": ("lastSyncId success", "lastSyncId success webhookSecret", "webhookSecret"),
}

MAX_CHARS = 24000
MAX_ITEMS = 50
MAX_STR = 600
MAX_PAGE = 50
_PY = {"string": str, "integer": int, "number": float, "boolean": bool, "object": dict[str, Any], "any": Any}

# Response keys that are never returned, and that filter / sort / enum arguments of read tools may not name either
# (checked on the snake_case form of camelCase, hyphenated and spaced names). Keeps cost_centre, tax and currency-rate names.
DROP_PATTERN = re.compile(
    r"(^|_)(cost|costs|price|prices|pricing|margin|revenue|budget|hourly_rate|billing_rate|rate_card|token|tokens|secret|secrets|password|passwd|"
    r"passphrase|credential|credentials|api_key|apikey|private_key|signing_key|access_key|hash|email|emails|email_address|phone|mobile|username|login|"
    r"command|script|trace|log|logs|request_body|error_request|error_response_body|error_response_headers|automation_params|uri_params|connection_string|published_id|custom_field|custom_fields|"
    r"address|report_access\w*|external_links?\w*|url|urls|link|links)(_|$)"
    r"|(^|_)(custom|external)_link", re.IGNORECASE)
_KEEP = re.compile(r"cost_cent(re|er)")
UNTESTED = True
_UNTESTED_NOTE = " [not yet tested with a live account]"


def norm(name: Any) -> str:
    """camelCase / hyphen / space form -> snake_case lower."""
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(name))
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", s)
    return re.sub(r"[\s\-]+", "_", s).lower()


def withheld(name: Any) -> bool:
    n = norm(name)
    return bool(DROP_PATTERN.search(n)) and not _KEEP.search(n)


def error_envelope(code: str, message: str, retryable: bool = False) -> str:
    return json.dumps({"error": {"code": code, "message": message[:400], "retryable": retryable}}, ensure_ascii=False)


def slim(o: Any, keep: str = "", cap: bool = True) -> Any:
    """Drop withheld and empty values, cap long strings and lists so responses stay small."""
    if isinstance(o, dict):
        out = {}
        for k, v in o.items():
            if k != "__typename" and k != keep and withheld(k):
                continue
            v = slim(v, keep, cap)
            if v is None or v == "" or v == [] or v == {}:
                continue
            out[k] = v
        return out
    if isinstance(o, list):
        items = [slim(v, keep, cap) for v in o[:MAX_ITEMS]]
        if len(o) > MAX_ITEMS:
            items.append({"_truncated": f"{len(o) - MAX_ITEMS} more items omitted"})
        return items
    if cap and isinstance(o, str) and len(o) > MAX_STR:
        return o[:MAX_STR] + "…"
    return o


def render(data: Any, keep: str = "", cap: bool = True) -> str:
    """JSON text of a trimmed result. A connection that does not fit says how to fetch it in smaller pages."""
    data = slim(data, keep, cap)
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    if len(text) <= MAX_CHARS:
        return text
    res = data.get("result") if isinstance(data, dict) else None
    nodes = res.get("nodes") if isinstance(res, dict) else None
    if isinstance(nodes, list) and len(nodes) > 1:
        k = max(1, len(nodes) * MAX_CHARS // len(text) - 1)
        return json.dumps({"truncated": True, "message": f"Response too large for {len(nodes)} items. Repeat the same call with first={k} "
                           "(or lower), then pass the returned pageInfo.endCursor as after to get the next page."}, ensure_ascii=False)
    return json.dumps({"truncated": True, "message": "Response too large; only the start is shown.", "partial": text[:MAX_CHARS]}, ensure_ascii=False)


def with_paging(result: Any) -> Any:
    """Tell the caller how to continue when a connection has more pages."""
    if isinstance(result, dict) and isinstance(result.get("pageInfo"), dict) and result["pageInfo"].get("hasNextPage"):
        cur = result["pageInfo"].get("endCursor")
        return {**result, "next_page": f"More results exist. Call again with the same arguments and after={cur}."}
    return result


def bad_reference(v: Any) -> bool:
    """A filter / sort value that names a withheld field as a key."""
    if isinstance(v, dict):
        return any((k not in ("and", "or") and withheld(k)) or bad_reference(x) for k, x in v.items())
    if isinstance(v, list):
        return any(bad_reference(x) for x in v)
    return False


def clean_desc(desc: str) -> str:
    """Remove 'field: Type (text);' entries of withheld fields from a filter description."""
    if "Fields of " not in desc:
        return desc
    head, _, rest = desc.partition(": ")
    parts = rest.split("; ")
    return head + ": " + "; ".join(x for x in parts if not withheld(x.split(":", 1)[0].strip()))


def document(op: dict) -> str:
    """Static GraphQL document of an operation (selection from SELECTIONS, variables for every argument)."""
    decl = ", ".join(f"${a['wire']}: {a['gtype']}" for a in op["args"])
    use = ", ".join(f"{a['wire']}: ${a['wire']}" for a in op["args"])
    sel = SELECTIONS[op["ret"]]
    if op["name"] in SECRET_OPS:
        sel = sel.replace(SECRET_OPS[op["name"]][0], SECRET_OPS[op["name"]][1], 1)
    return (f"{op['kind']} {op['field'][0].upper() + op['field'][1:]}Tool" + (f"({decl})" if decl else "")
            + " { " + op["field"] + (f"({use})" if use else "") + (f" {{ {sel} }}" if sel else "") + " }")


def _ann(op):
    if op["cls"] in ("read", "restricted_read"):
        return ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True)
    return ToolAnnotations(readOnlyHint=False, destructiveHint=_destructive(op), idempotentHint=False, openWorldHint=True)


def _destructive(op) -> bool:
    f = op["field"].lower()
    if _delete_op(op) or any(w in f for w in ("remove", "rotate", "disable", "retire", "disconnect", "revoke", "reset")):
        return True
    return op["cls"] == "high_risk" and not f.endswith(("create", "connect", "add", "unarchive", "canceldelete", "deletechallenge"))


def _ptype(p):
    t = p["type"]
    if t == "array":
        if p.get("enum"):
            return list[Literal[tuple(p["enum"])]]
        return list[_PY.get(p["item"] or "string", str)]
    if p.get("enum"):
        return Literal[tuple(p["enum"])]
    return _PY.get(t, str)


def _delete_op(op) -> bool:
    f = op["field"].lower()
    if "unarchive" in f or "canceldelete" in f or "deletechallenge" in f:
        return False
    return "delete" in f or "archive" in f


def _paged(op) -> bool:
    return any(p["wire"] == "first" for p in op["args"]) and any(p["wire"] == "after" for p in op["args"])


def _desc(op, p) -> str:
    desc = p["desc"] or p["wire"]
    if op["kind"] == "query":
        desc = clean_desc(desc)
    if p["wire"] in ("first", "last") and _paged(op):
        desc = f"Page size, 1 to {MAX_PAGE} (default {MAX_PAGE}). Pass the returned pageInfo.endCursor as `after` for the next page."
    if p.get("enum"):
        enums = [e for e in p["enum"] if op["kind"] != "query" or not withheld(e)]
        desc = f"{desc} (one of: {', '.join(map(str, enums))})"
    return desc


def _build_fn(op, client_factory, check_grant):
    is_write = op["cls"] in ("write", "high_risk")
    sig = []
    for p in op["args"]:
        p = dict(p)
        if p.get("enum") and op["kind"] == "query":
            p["enum"] = [e for e in p["enum"] if not withheld(e)] or None
        ann = Annotated[_ptype(p), Field(description=f"[{p['gtype']}] {_desc(op, p)}"[:3000])]
        if p["req"]:
            sig.append(inspect.Parameter(p["py"], inspect.Parameter.KEYWORD_ONLY, annotation=ann))
        else:
            sig.append(inspect.Parameter(p["py"], inspect.Parameter.KEYWORD_ONLY, default=None, annotation=ann | None))
    sig.sort(key=lambda x: x.default is not inspect.Parameter.empty)
    doc = document(op)

    async def fn(**kw):
        if check_grant is None or check_grant(op["name"]) is not True:
            return error_envelope("unauthorized", "Explicit grant required")
        client = client_factory()
        if client is None:
            return error_envelope("not_configured", "No Linear API key. Send the X-Linear-Api-Key header.")
        variables = {}
        for p in op["args"]:
            v = kw.get(p["py"])
            if v is None:
                continue
            if isinstance(v, float) and v.is_integer() and p["type"] == "integer":
                v = int(v)
            if op["kind"] == "query" and (bad_reference(v) or (p.get("enum") and isinstance(v, str) and withheld(v))):
                return error_envelope("invalid_argument", f"{p['wire']} refers to a field that this tool withholds.")
            variables[p["wire"]] = v
        if _paged(op):
            for k in ("first", "last"):
                if isinstance(variables.get(k), int):
                    variables[k] = max(1, min(variables[k], MAX_PAGE))
            if "first" not in variables and "last" not in variables:
                variables["first"] = MAX_PAGE
        try:
            data = await client.execute(doc, variables, write=is_write)
        except LinearError as e:
            if is_write and e.code == "rate_limited":
                return error_envelope("rate_limited", "Not executed: Linear rate limit reached. Wait a moment, then the same call can be sent again.", True)
            if is_write and e.unknown and e.data is not None:
                return json.dumps({"error": {"code": "upstream_error", "message": e.message[:400], "retryable": False},
                                   "data": slim(e.data, SECRET_OPS[op["name"]][2] if op["name"] in SECRET_OPS else "", cap=op["name"] not in SECRET_OPS)}, ensure_ascii=False)
            if is_write and e.unknown:
                return error_envelope("upstream_error", "The change may already have been made. Check in Linear before sending it again.", False)
            return error_envelope(e.code, e.message, e.retryable and not is_write)
        except Exception:  # network / unexpected: never leak details
            if is_write:
                return error_envelope("upstream_error", "The change may already have been made. Check in Linear before sending it again.", False)
            return error_envelope("upstream_error", "Network error calling the Linear API.", True)
        if is_write and isinstance(data, dict) and set(data) == {"raw_response"}:  # a 200 that is not JSON confirms nothing
            return error_envelope("upstream_error", "Linear answered with something that is not JSON. The change may already have been made. Check in Linear before sending it again.", False)
        result = data.get(op["field"]) if isinstance(data, dict) else data
        if result is None and is_write:
            return error_envelope("upstream_error", "Linear answered without a result. The change may already have been made. Check in Linear before sending it again.", False)
        return render({"result": with_paging(result)}, SECRET_OPS[op["name"]][2] if op["name"] in SECRET_OPS else "", cap=op["name"] not in SECRET_OPS)

    fn.__signature__ = inspect.Signature(sig, return_annotation=str)
    fn.__annotations__ = {q.name: q.annotation for q in sig} | {"return": str}
    fn.__name__ = op["name"]
    fn.__doc__ = op["summary"] or op["name"]
    return fn


INTAKE_OPS = frozenset({"linear_email_intake_address", "linear_email_intake_addresses", "linear_email_intake_address_create",
                        "linear_email_intake_address_rotate", "linear_email_intake_address_update"})


def _note(op) -> str:
    note = {"read": "",
            "restricted_read": " [restricted read: may return personal data (names, titles, sessions, audit and notification content), "
                               "integration and organization settings; emails, links, tokens and secrets are withheld]",
            "write": " [write: creates or changes data in Linear; sent once, never retried]",
            "high_risk": " [high risk: changes access, integrations, sharing or removes data in Linear; sent once, never retried]"}[op["cls"]]
    if op["cls"] in ("write", "high_risk") and _delete_op(op):
        note += (" [delete: removes or archives the record; cannot be undone through this connector unless a matching restore or unarchive tool exists]")
    if op["kind"] == "query" and _paged(op):
        note += f" Paged: first (max {MAX_PAGE}) and after; the result lists pageInfo.endCursor for the next page."
    if op["name"] in INTAKE_OPS:
        note += " [the inbound email address is withheld: anyone who knows it can create issues, so it is never returned; read it in Linear]"
    return note + _UNTESTED_NOTE


def register(mcp, client_factory, *, check_grant=None, existing=(), served=SERVED):
    for op in OPS:
        if op["name"] in existing or op["name"] in NEVER_SERVED or check_grant is None or op["cls"] not in served:
            continue  # all generated tools (reads too) are only registered behind the grant gate
        meta = {"category": "generated", "tags": ["generated", op["cls"]], "requiresExplicitGrant": True,
                "operationId": ("Query." if op["kind"] == "query" else "Mutation.") + op["field"]}
        mcp.add_tool(_build_fn(op, client_factory, check_grant), name=op["name"],
                     description=("Returns a secret in plain text. " if op["name"] in SECRET_OPS else "") + (op["summary"] or op["name"]) + f" (GraphQL {op['kind']} {op['field']})" + _note(op),
                     annotations=_ann(op), meta=meta)
    if check_grant is not None:
        explicit.install(mcp, [op["name"] for op in OPS if op["name"] not in existing and op["name"] not in NEVER_SERVED and op["cls"] in served])
