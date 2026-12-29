"""Execute native specs over complete, registered source snapshots.

Authors supply formulas and canonical bindings. Source paths, SQL connections,
inline source rows and executable Python are outside this contract. The existing
spec checker, expression engine, lineage and renderer supply the calculations.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from contextvars import ContextVar

from . import app, business, calculation_guide
from . import compile as engine
from .spec import Spec, _check_structure, citation_problems

FORMAT = "sudograph-calculation/v1"
SPEC_FIELDS = {"ontology", "types", "nodes", "hooks", "checks", "dimensions", "bases", "bridges"}


def schema():
    text = {"type": "string", "minLength": 1}
    spec_fields = {
        key: {
            "type": "array" if key in {"dimensions", "bases"} else
            "string" if key == "ontology" else "object"
        }
        for key in sorted(SPEC_FIELDS)
    }
    spec_fields.update(calculation_guide.declarations())
    return {
        "type": "object",
        "minProperties": 1,
        "additionalProperties": {
            "type": "object",
            "additionalProperties": False,
            "required": ["spec", "bindings"],
            "properties": {
                "focus": text,
                "imports": {
                    "type": "object",
                    "additionalProperties": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["job", "node"],
                        "properties": {"job": text, "node": text, "label": text},
                    },
                },
                "spec": {
                    "type": "object",
                    "required": ["ontology", "types", "nodes"],
                    "additionalProperties": False,
                    "properties": spec_fields,
                },
                "bindings": {
                    "type": "object",
                    "additionalProperties": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["object", "raw", "fields"],
                        "properties": {
                            "object": text,
                            "raw": text,
                            "fields": {
                                "type": "object",
                                "minProperties": 1,
                                "additionalProperties": text,
                            },
                        },
                    },
                },
            },
        },
    }


_products = ContextVar("calculation_products", default=None)


@contextmanager
def compilation(*, _archive_aliases=None, _archive_traversal=False, _citation_findings=None):
    """Share one rebuild across validators, never across workspaces or requests."""
    # A declaration-ordered edition owns a private cache: mapping digests
    # alone cannot distinguish its historical order from canonical order.
    # A renderer compatibility attempt belongs to its parent revision. Other
    # nested callers (in particular edits) always start with strict validation.
    parent = _products.get()
    if _archive_aliases is not None and parent is not None:
        _citation_findings = parent[3]
    token = _products.set(({}, _archive_aliases, _archive_traversal, _citation_findings))
    try:
        yield _citation_findings
    finally:
        _products.reset(token)


def compile_jobs(jobs, source_model):
    if not isinstance(jobs, dict) or not jobs:
        raise ValueError("calculations require named jobs")
    local = _products.get()
    try:
        if local is None:
            return _compile_jobs(jobs, source_model)
        local, aliases, traversal, findings = local
        key = business.digest([jobs, source_model])
        if key not in local:
            local.clear()
            product = _compile_jobs(
                jobs, source_model, aliases=aliases, traversal=traversal, findings=findings
            )
            local[key] = json.dumps(product, allow_nan=False)
        return json.loads(local[key])
    except (
        TypeError,
        AttributeError,
        KeyError,
        IndexError,
        ArithmeticError,
        RecursionError,
    ) as exc:
        raise ValueError("invalid calculation input or failed expression") from exc


def _compile_jobs(jobs, source_model, *, aliases=None, traversal=False, findings=None):
    # A source-only reader avoids recursion through business-product validation.
    from .calculation_link import compose, dependencies  # noqa: PLC0415
    from .context import Reader  # noqa: PLC0415

    business.mapping(jobs, set(jobs), set(), "calculations")
    if not jobs or not source_model.get("record_complete"):
        raise ValueError("calculations require a complete registered source snapshot")
    reader = Reader({"source_schema": source_model, "projection": {"mode": "source_projection"}})
    result, specs = {}, {}
    for name, job in jobs.items():
        business.text(name, "calculation name")
        if ":" in name or "|" in name:
            raise ValueError("calculation names cannot contain view separators")
        business.mapping(job, {"spec", "bindings", "focus", "imports"}, {"spec", "bindings"}, name)
        business.mapping(job["spec"], SPEC_FIELDS, {"ontology", "types", "nodes"}, name + ".spec")
    closures = dependencies(jobs, declared=aliases if traversal else None)
    for name, job in sorted(jobs.items()):
        config = json.loads(json.dumps(job["spec"], sort_keys=True))
        business.mapping(config, SPEC_FIELDS, {"ontology", "types", "nodes"}, name + ".spec")
        types = config["types"]
        if "focus" in job:
            business.text(job["focus"], name + ".focus")
            if job["focus"] not in set(config["nodes"]) | set(job.get("imports", {})):
                raise ValueError("calculation focus must name a declared calculation node")
        bindings = job["bindings"]
        business.mapping(bindings, set(types), set(types), name + ".bindings")
        rows, raw = {}, {}
        for type_name, definition in types.items():
            if "backing" in definition:
                raise ValueError("calculation types bind canonical snapshot objects, not paths")
            binding = bindings[type_name]
            business.mapping(
                binding, {"object", "raw", "fields"}, {"object", "raw", "fields"}, name + ".binding"
            )
            oid, rid = binding["object"], binding["raw"]
            if oid not in reader.objects or rid in raw:
                raise ValueError("calculation binding needs a registered object and unique raw ID")
            props = definition.get("props", {})
            direct = {key for key, value in props.items() if "op" not in value}
            business.mapping(binding["fields"], direct, direct, name + ".fields")
            columns = {}
            for prop, fid in binding["fields"].items():
                field = reader.fields.get(fid)
                if not field or field["parent"] != oid:
                    raise ValueError("calculation field does not belong to its bound object")
                columns[prop] = field["column"]
                if props[prop].get("owner") == "source":
                    if props[prop].get("from") not in (None, rid):
                        raise ValueError("calculation property changed its registered raw binding")
                    props[prop]["from"] = rid
            raw[rid] = {
                "label": reader.objects[oid]["name"],
                "connector": oid,
                "provides": [key for key in sorted(direct) if props[key].get("owner") == "source"],
            }
            rows[type_name] = []
            offset = 0
            while True:
                page = reader.page(oid, offset=offset, limit=100)
                rows[type_name].extend(
                    {prop: row[page["columns"].index(col)] for prop, col in columns.items()}
                    for row in page["rows"]
                )
                if page["next_offset"] is None:
                    break
                offset = page["next_offset"]
            ids = definition.get("id")
            if isinstance(ids, str):
                keys = [row.get(ids) for row in rows[type_name]]
                if any(key is None for key in keys) or len(set(keys)) != len(keys):
                    raise ValueError("calculation source has missing or duplicate identities")
        specs[name] = Spec(
            name=config["ontology"],
            raw=raw,
            instances=rows,
            **{
                key: config.get(key, [] if key in {"dimensions", "bases"} else {})
                for key in SPEC_FIELDS - {"ontology"}
            },
        )
    # Generated dependency aliases must not turn an unknown local citation
    # into an apparent source. Each declaring job is checked exactly once.
    for name, spec in specs.items():
        issues = citation_problems(spec)
        names = spec.nodes.keys() | jobs[name].get("imports", {}).keys()
        for key, hook in spec.hooks.items():
            if (
                isinstance(hook, dict) and isinstance(hook.get("affects"), list)
                and any(not isinstance(n, str) or n not in names for n in hook["affects"])
            ):
                issues.append(f"hook {key}: affects must reference local nodes or imports")
        for key, node in spec.nodes.items():
            if "plug_against" in node and node["plug_against"] not in names:
                issues.append(f"node {key}: plug_against must name a local node or import")
            if "residual_to" in node and node["residual_to"] not in spec.hooks:
                issues.append(f"node {key}: residual_to must name a local hook")
        if issues:
            if findings is None:
                raise ValueError("calculation spec refused: " + "; ".join(issues))
            findings.update((name, issue) for issue in issues)
    for name, job in sorted(jobs.items()):
        compiled_spec = compose(name, jobs, specs, closures[name], declared=aliases)
        problems = _check_structure(compiled_spec)
        if problems:
            raise ValueError("calculation spec refused: " + "; ".join(problems))
        bundle = app.bundle(compiled_spec)
        values = {}
        for key in bundle["views"]:
            basis, _, coord = key.partition("|")
            if coord:
                raise ValueError("snapshot calculations currently require an unsliced source job")
            compiled = engine.compile_spec(compiled_spec, basis=basis or None)
            if not compiled.passed:
                raise ValueError(
                    "calculation checks failed: "
                    + str([vars(item) for item in compiled.checks if not item.ok])
                )
            values[key] = {
                k: v
                for k, v in compiled.values.items()
                if k in job["spec"]["nodes"] or k in job.get("imports", {})
            }
        result[name] = {
            "spec_digest": business.digest(job),
            "bindings": job["bindings"],
            "values": values,
            "views": bundle["views"],
            "checks_passed": True,
            **(
                {
                    "imports": {
                        alias: {**ref, "upstream_spec_digest": business.digest(jobs[ref["job"]])}
                        for alias, ref in job["imports"].items()
                    }
                }
                if job.get("imports")
                else {}
            ),
            **({"focus": job["focus"]} if "focus" in job else {}),
        }
    # Stored and exported products use JSON object keys (including numeric row IDs).
    payload = {"format": FORMAT, "source_digest": business.digest(source_model), "jobs": result}
    return json.loads(json.dumps(payload, allow_nan=False))


def attach(model):
    jobs = model.get("business", {}).get("document", {}).get("calculations")
    if jobs is None:
        return model
    execution = compile_jobs(jobs, model["source_schema"])
    # Stable job names qualify selections; node identities remain spec-owned.
    views = {
        name + ":" + key: view
        for name, job in execution["jobs"].items()
        for key, view in job["views"].items()
    }
    focuses = {
        name + ":" + key: job["focus"]
        for name, job in execution["jobs"].items()
        for key in job["views"]
        if "focus" in job
    }
    # The first job is not a model-wide calculation. Only named entries
    # select jobs. Keep a neutral, empty landing graph for older readers.
    return {
        **model,
        "execution": execution,
        "views": {
            "|": {
                "ontology": model["ontology"],
                "nodes": [],
                "edges": [],
                "checks": [],
                "groups": [],
                "basis": None,
                "dimensions": {},
            }
        },
        "calculation_views": views,
        **({"calculation_focus": focuses} if focuses else {}),
    }


def validate(model):
    if "calculations" not in model["business"]["document"]:
        if {"execution", "calculation_views", "calculation_focus"} & model.keys():
            raise ValueError("unbound calculation products")
        return
    rebuilt = attach(
        {
            key: value
            for key, value in model.items()
            if key not in {"execution", "calculation_views", "calculation_focus"}
        }
    )
    # Existing pinned snapshots stored a redundant first-job view. Its bytes
    # must match the rebuilt job exactly and the selector never advertises it.
    old_view = {"|": next(iter(rebuilt["calculation_views"].values()))}
    if model.get("views") not in (rebuilt["views"], old_view):
        raise ValueError("invalid calculation overview")
    for key in ("execution", "calculation_views", "calculation_focus"):
        if model.get(key) != rebuilt.get(key):
            raise ValueError("compiled calculations differ from the checked source and formulas")
