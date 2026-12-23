"""Registrar for the tools generated from the public Linear GraphQL schema (see generated_ops.py).

One tool per Query / Mutation root field. Every generated tool is shipped switched off: it carries _meta.requiresExplicitGrant=true and is listed and run only
for requests that ask for it (explicit.py). Without a check_grant callable none is registered at all.
write / high_risk tools additionally need confirm=true.
The GraphQL document is built from constants only; user input travels in GraphQL variables.
Writes are never retried except on rate limiting (the client retries 429 / RATELIMITED only for them).
"""
import inspect
import json
from typing import Annotated, Any, Literal

from mcp.types import ToolAnnotations
from pydantic import Field

from ..linear_client import LinearError
from .generated_ops import OPS, SELECTIONS
from . import explicit

MAX_CHARS = 24000
MAX_ITEMS = 50
MAX_STR = 600
# Classes that are registered at all. The header that opens gated tools can be set by any caller (explicit.py), so it is
# no protection for tools that change data or return secrets: those stay out until something stronger decides (T-725).
SERVED = ("read",)
_PY = {"string": str, "integer": int, "number": float, "boolean": bool, "object": dict[str, Any], "any": Any}


def error_envelope(code: str, message: str, retryable: bool = False) -> str:
    return json.dumps({"error": {"code": code, "message": message[:400], "retryable": retryable}}, ensure_ascii=False)


def slim(o: Any) -> Any:
    """Drop empty values, cap long strings and lists so responses stay small."""
    if isinstance(o, dict):
        out = {}
        for k, v in o.items():
            v = slim(v)
            if v is None or v == "" or v == [] or v == {}:
                continue
            out[k] = v
        return out
    if isinstance(o, list):
        items = [slim(v) for v in o[:MAX_ITEMS]]
        if len(o) > MAX_ITEMS:
            items.append({"_truncated": f"{len(o) - MAX_ITEMS} more items omitted"})
        return items
    if isinstance(o, str) and len(o) > MAX_STR:
        return o[:MAX_STR] + "…"
    return o


def render(data: Any) -> str:
    text = json.dumps(slim(data), ensure_ascii=False, separators=(",", ":"))
    if len(text) > MAX_CHARS:
        text = json.dumps({"truncated": True, "partial": text[:MAX_CHARS]}, ensure_ascii=False)
    return text


def document(op: dict) -> str:
    """Static GraphQL document of an operation (selection from SELECTIONS, variables for every argument)."""
    decl = ", ".join(f"${a['wire']}: {a['gtype']}" for a in op["args"])
    use = ", ".join(f"{a['wire']}: ${a['wire']}" for a in op["args"])
    sel = SELECTIONS[op["ret"]]
    return (f"{op['kind']} {op['field'][0].upper() + op['field'][1:]}Tool" + (f"({decl})" if decl else "")
            + " { " + op["field"] + (f"({use})" if use else "") + (f" {{ {sel} }}" if sel else "") + " }")


def _ann(op):
    if op["cls"] in ("read", "restricted_read"):
        return ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True)
    return ToolAnnotations(readOnlyHint=False, destructiveHint=op["cls"] == "high_risk", idempotentHint=False, openWorldHint=True)


def _ptype(p):
    t = p["type"]
    if t == "array":
        if p.get("enum"):
            return list[Literal[tuple(p["enum"])]]
        return list[_PY.get(p["item"] or "string", str)]
    if p.get("enum"):
        return Literal[tuple(p["enum"])]
    return _PY.get(t, str)


def _build_fn(op, client_factory, check_grant):
    confirm_needed = op["cls"] in ("write", "high_risk")
    sig = []
    for p in op["args"]:
        desc = p["desc"] or p["wire"]
        if p.get("enum"):
            desc = f"{desc} (one of: {', '.join(map(str, p['enum']))})"
        ann = Annotated[_ptype(p), Field(description=f"[{p['gtype']}] {desc}"[:3000])]
        if p["req"]:
            sig.append(inspect.Parameter(p["py"], inspect.Parameter.KEYWORD_ONLY, annotation=ann))
        else:
            sig.append(inspect.Parameter(p["py"], inspect.Parameter.KEYWORD_ONLY, default=None, annotation=ann | None))
    if confirm_needed:
        sig.append(inspect.Parameter("confirm", inspect.Parameter.KEYWORD_ONLY, default=False,
                                     annotation=Annotated[bool, Field(description="Must be true to execute this change")]))
    sig.sort(key=lambda x: x.default is not inspect.Parameter.empty)
    doc = document(op)

    async def fn(**kw):
        if check_grant is None or check_grant(op["name"]) is not True:
            return error_envelope("unauthorized", "Explicit grant required")
        if confirm_needed and kw.pop("confirm", False) is not True:
            return error_envelope("invalid_argument", "Explicit confirmation required (confirm=true)")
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
            variables[p["wire"]] = v
        try:
            data = await client.execute(doc, variables, write=confirm_needed)
        except LinearError as e:
            return error_envelope(e.code, e.message, e.retryable and not confirm_needed)
        except Exception:  # network / unexpected: never leak details
            return error_envelope("upstream_error", "Network error calling the Linear API.", not confirm_needed)
        result = data.get(op["field"]) if isinstance(data, dict) else data
        return render({"result": result})

    fn.__signature__ = inspect.Signature(sig, return_annotation=str)
    fn.__annotations__ = {q.name: q.annotation for q in sig} | {"return": str}
    fn.__name__ = op["name"]
    fn.__doc__ = op["summary"] or op["name"]
    return fn


def register(mcp, client_factory, *, check_grant=None, existing=(), served=SERVED):
    for op in OPS:
        if op["name"] in existing or check_grant is None or op["cls"] not in served:
            continue  # all generated tools (reads too) are only registered behind the grant gate
        meta = {"category": "generated", "tags": ["generated", op["cls"]], "requiresExplicitGrant": True,
                "operationId": ("Query." if op["kind"] == "query" else "Mutation.") + op["field"]}
        note = {"read": "", "restricted_read": " [sensitive data]", "write": " [write: needs confirm=true]",
                "high_risk": " [high risk: needs confirm=true]"}[op["cls"]]
        mcp.add_tool(_build_fn(op, client_factory, check_grant), name=op["name"],
                     description=(op["summary"] or op["name"]) + f" (GraphQL {op['kind']} {op['field']})" + note,
                     annotations=_ann(op), meta=meta)
    if check_grant is not None:
        explicit.install(mcp, [op["name"] for op in OPS if op["name"] not in existing and op["cls"] in served])
