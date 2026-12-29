"""Machine-discoverable examples and field contracts for private calculation authoring."""

from __future__ import annotations

import copy

from .spec import FOLLOW_UP_KINDS


def declarations():
    text = {"type": "string", "minLength": 1, "pattern": r"\S"}
    node = {
        "type": "object",
        "properties": {
            "label": text,
            "op": {**text, "description": "Expression. Use NULL with a hook for unknown amounts."},
            "because": {
                **text,
                "description": "Local registered raw or hook naming this node in affects.",
            },
            "conversion": {**text, "description": "Mechanical unit conversion only."},
            "plug_against": {**text, "description": "Independent comparison node."},
            "residual_to": {**text, "description": "Hook receiving result minus comparison."},
        },
        "dependentRequired": {"plug_against": ["residual_to"], "residual_to": ["plug_against"]},
        "patternProperties": {"^(op|because)@.+$": text},
    }
    hook = {
        "type": "object",
        "required": ["affects", "resolve_when"],
        "properties": {
            "label": text,
            "owner": {"anyOf": [text, {"type": "null"}]},
            "resolve_when": text,
            "affects": {"type": "array", "items": text, "minItems": 1, "uniqueItems": True},
            "follow_up": {
                "type": "object",
                "required": ["kind", "required_material"],
                "additionalProperties": False,
                "properties": {
                    "kind": {"enum": list(FOLLOW_UP_KINDS)},
                    "required_material": text,
                },
            },
        },
    }
    return {
        "nodes": {"type": "object", "additionalProperties": node},
        "hooks": {"type": "object", "additionalProperties": hook},
    }


def _sample_key(schema):
    # Never transfer a source value or guess that an arbitrary column holds money.
    for source in schema["sources"]:
        for obj in source["objects"]:
            keys = [f for f in obj["fields"] if f.get("primary_key")]
            if len(keys) != 1:
                continue
            col = keys[0]
            kind = (col.get("declared_type") or "").upper()
            if kind in {"INTEGER", "INT", "TEXT"}:
                return obj["id"], col["id"], "string" if kind == "TEXT" else "number"
    return None


def _question(node, label, kind, owner, material, *, resolution):
    return {
        "affects": [node],
        "label": label,
        "owner": owner,
        "resolve_when": resolution,
        "follow_up": {"kind": kind, "required_material": material},
    }


def add_example(schema, source):
    """Append one editable example with three connected, independently selectable results."""
    sample = _sample_key(source) if source.get("record_complete") else None
    obj, field, kind = sample or ("<object id>", "<unique key field id>", "number")
    doc = copy.deepcopy(schema["examples"][0])
    original = next(iter(doc["definitions"].values()))
    doc["definitions"] = {}
    doc["views"] = {}
    for name, label, targets in (
        ("forecast", "Recorded count plus an estimate", ["total"]),
        ("unknown", "An unknown quantity", ["pending"]),
        ("comparison", "Check against an independent control", ["checked", "control"]),
    ):
        doc["definitions"][name] = {
            **original,
            "concept": label,
            "label": label,
            "statement": label,
            "calculation_refs": [{"job": "plan", "node": n} for n in targets],
        }
        doc["views"][name] = {"label": label, "definitions": [name]}
    doc["views"]["review"] = {
        "label": "All three questions",
        "definitions": list(doc["definitions"]),
    }
    doc["default_view"] = "review"
    doc["calculations"] = {
        "plan": {
            "spec": {
                "ontology": "Illustrative counts",
                "types": {
                    "Item": {
                        "label": "Recorded items",
                        "id": "key",
                        "props": {
                            "key": {"type": kind, "owner": "source"},
                        },
                    }
                },
                "nodes": {
                    "recorded": {"op": "select count(*) from Item"},
                    "estimate": {"op": "2", "because": "confirm"},
                    "total": {"op": "recorded + estimate"},
                    "pending": {"op": "NULL", "because": "obtain"},
                    "control": {"op": "5", "because": "bind"},
                    "checked": {"op": "total", "plug_against": "control", "residual_to": "explain"},
                },
                "hooks": {
                    "confirm": _question(
                        "estimate",
                        "Proposed additional count",
                        "management_assumption",
                        "Planner",
                        "Estimate rationale",
                        resolution="Confirm the forecast with the planner",
                    ),
                    "obtain": _question(
                        "pending",
                        "Unknown count",
                        "missing_document",
                        "Coordinator",
                        "Original count sheet",
                        resolution="Obtain the sheet and enter the observed count",
                    ),
                    "bind": _question(
                        "control",
                        "Supplied control count",
                        "evidence_unbound",
                        "Reviewer",
                        "Control sheet reference",
                        resolution="Bind the independent count to the control sheet",
                    ),
                    "explain": _question(
                        "checked",
                        "Difference from control",
                        "reconciliation",
                        "Reviewer",
                        "Reconciliation note",
                        resolution="Verify both counts and account for the difference",
                    ),
                },
            },
            "bindings": {"Item": {"object": obj, "raw": "records", "fields": {"key": field}}},
        }
    }
    schema["examples"].append(doc)
    return {
        "example": "write.document_schema.examples[1]",
        "binding": "registered_key" if sample else "replace_placeholders",
        "catalog_read": {"operation": "context_read", "request": {"id": "catalog"}},
        "interpretation": {
            "management_assumption": "Confirm an estimate with its owner.",
            "evidence_unbound": "Link evidence already available.",
            "missing_document": "Obtain the missing original.",
            "reconciliation": "Investigate the signed difference. Include both results to see it.",
            "unspecified": "No follow_up classification supplied. Ask before inferring a cause.",
            "conversion": "Mechanical factor. No collection task is implied.",
        },
        "views": ["business:" + key for key in doc["views"]],
        "instructions": [
            "Use a complete snapshot. Choose a registered object and unique key from the catalog.",
            "Illustrative counts only. Replace the example assumptions and supply real input_refs.",
            "Edit the current model. Preserve existing definitions, versions and dependencies.",
            "Send the complete document as YAML or JSON text with base_revision, operation_id, "
            "intent and input_refs. Preflight the same request and business view before apply.",
            "After apply use the receipt revision and context_digest for calculation_gaps. "
            "A preview is not a saved revision.",
        ],
    }
