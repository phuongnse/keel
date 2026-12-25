"""Check JSON from outside against a schema: an agent's structured result and a request to the
engine.

Both are untrusted, so Keel checks them itself before anything uses them. Only the parts of JSON
Schema that `keel/engine/prompts.py` and `keel/engine/cli.py` use are supported: `type` (one or
a list), `enum`, `properties`, `required`, `items`, `minItems` and `additionalProperties`.
"""

from __future__ import annotations

TYPES = {
    "object": dict,
    "array": list,
    "string": str,
    "integer": int,
    "boolean": bool,
    "null": type(None),
}


def _is(value, kind):
    # Python counts true and false as integers, JSON does not.
    return isinstance(value, TYPES[kind]) and (kind == "boolean" or not isinstance(value, bool))


def _named(kind):
    return kind if kind == "null" else f"{'an' if kind[0] in 'aeiou' else 'a'} {kind}"


def problems(value, schema, where="result"):
    """The ways `value` breaks `schema`, as short sentences. Empty when it fits."""
    kinds = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
    kind = next((kind for kind in kinds if _is(value, kind)), None)
    if not kind:
        return [f"{where} must be {' or '.join(map(_named, kinds))}"]
    found = []
    if "enum" in schema and value not in schema["enum"]:
        allowed = ", ".join(repr(item) for item in schema["enum"])
        found.append(f"{where} must be one of {allowed}")
    if kind == "object":
        properties = schema.get("properties", {})
        found += [
            f"{where}.{key} is missing" for key in schema.get("required", ()) if key not in value
        ]
        for key, item in value.items():
            if key in properties:
                found += problems(item, properties[key], f"{where}.{key}")
            elif schema.get("additionalProperties") is False:
                found.append(f"{where}.{key} is not allowed")
    if kind == "array" and len(value) < schema.get("minItems", 0):
        found.append(f"{where} must not be empty")
    if kind == "array" and "items" in schema:
        for index, item in enumerate(value):
            found += problems(item, schema["items"], f"{where}[{index}]")
    return found
