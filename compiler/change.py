"""Content-bound compilation records shared by model writers and offline builds.

Records are provenance, not business approval or cryptographic authorization.
Private reasons and references stay in the writer's journal/registry. Products
carry digests so renderer validation detects stale or missing compilation data.
"""

from __future__ import annotations

import hashlib
import json
import re

FORMAT = "sudograph-compilation-record/v1"
KINDS = ("chat", "comment", "document", "source", "diagnostic")


def digest(value):
    return hashlib.sha256(
        json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf8")
    ).hexdigest()


def schema():
    text = {"type": "string", "minLength": 1, "pattern": r"\S"}
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["intent", "input_refs"],
        "properties": {
            "intent": {
                **text,
                "maxLength": 4096,
                "description": "What changes and why, including unresolved scope.",
            },
            "input_refs": {
                "type": "array",
                "minItems": 1,
                "maxItems": 64,
                "uniqueItems": True,
                "description": "Actual input references, without implying approval or access.",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["kind", "ref"],
                    "properties": {
                        "kind": {"enum": list(KINDS)},
                        "ref": {**text, "maxLength": 2048},
                    },
                },
            },
        },
    }


def refuse(reason):
    # Late import preserves the existing public exception without making the
    # business compiler depend on the workspace or its persistence adapter.
    from .model_contract import Refused  # noqa: PLC0415

    raise Refused(
        "WRITE_CONTRACT",
        reason,
        "Supply intent and input_refs for this model content, or reuse its exact recorded "
        "compilation. For file builds use --change with the schema from contract.write. "
        "A changed YAML document cannot reuse another content digest's record.",
    )


def validate_input(value):
    if not isinstance(value, dict) or set(value) != {"intent", "input_refs"}:
        refuse("Compilation requires intent and nonempty input_refs")
    intent, refs = value["intent"], value["input_refs"]
    valid = (
        isinstance(intent, str)
        and bool(intent.strip())
        and len(intent) <= 4096
        and isinstance(refs, list)
        and 1 <= len(refs) <= 64
    )
    if valid:
        valid = all(
            isinstance(ref, dict)
            and set(ref) == {"kind", "ref"}
            and ref["kind"] in KINDS
            and isinstance(ref["ref"], str)
            and bool(ref["ref"].strip())
            and len(ref["ref"]) <= 2048
            for ref in refs
        )
    if not valid or len({digest(ref) for ref in refs}) != len(refs):
        refuse("Compilation requires intent and nonempty input_refs")


def resolve(document, supplied=None, previous=None):
    """Require a new explanation or an exact previously compiled document."""
    content_digest = digest(document)
    if supplied is not None:
        validate_input(supplied)
        return {"format": FORMAT, "document_digest": content_digest, **supplied}
    record = (previous or {}).get("compilations", {}).get(content_digest)
    if (
        not isinstance(record, dict)
        or set(record) != {"format", "document_digest", "intent", "input_refs"}
        or record.get("format") != FORMAT
        or record.get("document_digest") != content_digest
    ):
        refuse("No recorded compilation for this YAML content; provide intent and input_refs")
    validate_input({key: record[key] for key in ("intent", "input_refs")})
    return record


def proof(document, record):
    return {"document_digest": digest(document), "record_digest": digest(record)}


def check_product(document, recorded):
    if (
        not isinstance(recorded, dict)
        or set(recorded) != {"document_digest", "record_digest"}
        or recorded.get("document_digest") != digest(document)
        or not isinstance(recorded.get("record_digest"), str)
        or not re.fullmatch(r"[a-f0-9]{64}", recorded["record_digest"])
    ):
        refuse("Missing or stale compilation record; the YAML content must be compiled with intent")


def retain(previous, document, supplied):
    record = resolve(document, supplied, previous)
    return {**(previous or {}).get("compilations", {}), digest(document): record}
