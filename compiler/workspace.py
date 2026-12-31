"""Transactional model authoring, independent of optional GitLab publication.

The embedding host owns authentication and source registration. This store is
not a public endpoint: its path, source baseline, namespace and actor are host
inputs, never tool arguments. YAML is the authority; compiled JSON, HTML and
agent context are immutable products of the same committed revision.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import re
import sqlite3
import sys
from collections import Counter
from contextlib import contextmanager, nullcontext
from pathlib import Path

import yaml

from . import (
    app,
    business,
    calculation,
    calculation_archive,
    calculation_gaps,
    calculation_guide,
    calculation_lineage,
    calculation_questions,
    html_export,
)
from . import change as change_mod
from .business_contract import document_schema
from .context import Reader, registered_pointers
from .model_contract import MAX_MODEL_BYTES, SOURCE_REQUEST, Refused, compile_model, parse_document
from .source_records import SourceRecords

FORMAT = "sudograph-workspace/v1"
_MISSING = object()


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


@contextmanager
def _replay_step(index, total):
    position = {"revision_index": index, "revision_count": total, "revisions_checked": index - 1}
    try:
        yield
    except Refused as exc:
        recovery = exc.recovery if isinstance(exc.recovery, dict) else {"action": exc.recovery}
        raise Refused(exc.code, exc.reason, {**recovery, **position}, exc.status) from exc
    except (ValueError, KeyError, TypeError, RecursionError) as exc:
        raise Refused(
            "PUBLICATION_INVALID", "A stored revision could not be rebuilt",
            {**position, "action": "Check the original model inputs and compiler edition"}, 409,
        ) from exc


def _changed_blocks(saved, packet):
    """Name only compiler-defined slots. Never echo stored IDs, text or row data."""
    try:
        stored = json.loads(saved)
    except (ValueError, RecursionError):
        return ["invalid_packet"]
    blocks = stored.get("blocks") if isinstance(stored, dict) else None
    if not isinstance(blocks, list):
        return ["invalid_packet"]
    expected = packet["blocks"]
    changed = [
        block["id"] for i, block in enumerate(expected)
        if i >= len(blocks) or blocks[i] != block
    ]
    if len(blocks) > len(expected):
        changed.append("extra_blocks")
    return changed


def _field_changes(left, right, allowed):
    """Compare serialized values (including number types), only naming fixed slots."""
    return {
        key if key in allowed else "other"
        for key in left.keys() | right.keys()
        if key not in left or key not in right or _json(left[key]) != _json(right[key])
    }


def _model_drift(saved, model):
    """Summarize a refusal. Never expose job names, view IDs or customer fields."""
    try:
        stored = json.loads(saved)
        if not isinstance(stored, dict):
            return {"sections": ["invalid"]}
        sections = _field_changes(stored, model, {
            "execution", "views", "business", "projection", "source_schema",
            "calculation_views", "calculation_focus",
        })
        report = {"sections": sorted(sections) or ["serialization"]}
        if "execution" not in sections:
            return report
        old, new = stored.get("execution"), model.get("execution")
        if not all(isinstance(x, dict) and isinstance(x.get("jobs"), dict) for x in (old, new)):
            return report
        old, new = old["jobs"], new["jobs"]
        changed = imported = 0
        jobs, views = Counter(), Counter()
        for name in old.keys() | new.keys():
            if name not in old or name not in new:
                fields = {"missing" if name not in old else "unexpected"}
            elif not isinstance(old[name], dict):
                fields = {"invalid"}
            else:
                fields = _field_changes(old[name], new[name], {
                    "values", "views", "spec_digest", "imports", "bindings",
                    "checks_passed", "focus",
                })
            if not fields:
                continue
            changed += 1
            imported += bool(new.get(name, {}).get("imports"))
            jobs.update(fields)
            if "views" in fields:
                views.update(_view_changes(old[name].get("views"), new[name]["views"]))
        report.update(
            jobs_checked=len(new), jobs_changed=changed, changed_with_imports=imported,
            job_fields=dict(sorted(jobs.items())), view_fields=dict(sorted(views.items())),
        )
        return report
    except (ValueError, RecursionError):
        return {"sections": ["invalid"]}


def _view_changes(stored, expected):
    """Each changed component counts once per job, even with multiple views."""
    if not isinstance(stored, dict):
        return {"invalid"}
    changes = set()
    if stored.keys() != expected.keys():
        changes.add("inventory")
    for key in stored.keys() & expected.keys():
        if not isinstance(stored[key], dict):
            changes.add("invalid")
            continue
        changes.update(_field_changes(stored[key], expected[key], {
            "nodes", "edges", "groups", "checks", "ontology", "basis", "dimensions", "measurement",
        }))
    return changes


def _dump(value):
    return yaml.safe_dump(value, allow_unicode=True, sort_keys=False)


def _definitions(doc):
    """Merge by canonical concept, including author keys in conflict detection."""
    result = copy.deepcopy(doc)
    if "definitions" in result:
        result["definitions"] = {
            business.identity_key(doc["namespace"], item["concept"]): {"key": key, "value": item}
            for key, item in doc["definitions"].items()
        }
    return result


def _merge(base, current, incoming, path="", conflicts=None):
    if conflicts is None:
        conflicts = []
    if incoming in (base, current):
        return current
    if current == base:
        return incoming
    # Definitions and evidence are atomic. Editing a shared statement or its
    # evidence concurrently must not silently assemble a third interpretation.
    if base is _MISSING and path in {"definitions", "documents", "views", "translations"}:
        base = {}
    if all(isinstance(v, dict) for v in (base, current, incoming)) and (
        not path or path in {"definitions", "documents", "views"} or path.startswith("translations")
    ):
        result = {}
        for key in sorted(base.keys() | current.keys() | incoming.keys()):
            item = _merge(
                base.get(key, _MISSING),
                current.get(key, _MISSING),
                incoming.get(key, _MISSING),
                f"{path}.{key}".strip("."),
                conflicts,
            )
            if item is not _MISSING:
                result[key] = item
        return result
    conflicts.append(path)
    return current


def merge_documents(base, current, incoming):
    conflicts = []
    result = _merge(*(_definitions(doc) for doc in (base, current, incoming)), conflicts=conflicts)
    if conflicts:
        raise Refused(
            "MODEL_CONFLICT",
            "Concurrent edits affect the same model content",
            {"paths": conflicts, "action": "Read the current model and resolve these edits"},
            409,
        )
    if "definitions" in result:
        entries = list(result["definitions"].values())
        keys = [entry["key"] for entry in entries]
        if len(keys) != len(set(keys)):
            raise Refused(
                "MODEL_CONFLICT",
                "Concurrent definitions reuse an author key",
                "Read the current model and give distinct concepts distinct keys",
                409,
            )
        result["definitions"] = {entry["key"]: entry["value"] for entry in entries}
    return result


class Workspace:
    """One canonical model with process-safe history and idempotent operations."""

    def __init__(self, path):
        self.path = Path(path)

    @contextmanager
    def _db(self, *, write=False):
        db = sqlite3.connect(self.path.resolve().as_uri() + "?mode=rw", uri=True, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        try:
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @classmethod
    def create(
        cls, path, baseline, *, namespace, language="zh", pointers=None, record_sources=None,
        registration=None, actor="operator",
    ):
        """Operator registration. Existing stores and source rebinding are refused."""
        if not isinstance(namespace, str) or not namespace.strip():
            raise ValueError("a registered identity namespace is required")
        if not isinstance(actor, str) or not actor.strip():
            raise ValueError("a host actor is required")
        # Pin exactly the representation retained by the store. Compiler views
        # can contain integer-keyed maps; JSON object keys become strings, whose
        # sorted order differs from integer order once there are ten entries.
        baseline = json.loads(_json(baseline))
        pointers = registered_pointers([] if pointers is None else pointers)
        record_sources = {} if record_sources is None else record_sources
        if record_sources:
            from .source_payload import has_source_rows  # noqa: PLC0415 -- registration only

            if has_source_rows(baseline):
                raise Refused(
                    "SOURCE_RECORD_PRELOAD", "Live source baselines cannot embed source records",
                    "Regenerate a source projection without embedded record payloads",
                )
        SourceRecords(baseline, record_sources)
        content = _dump(
            {
                "format": SOURCE_REQUEST,
                "baseline": {
                    "manifest": "registered-source-baseline",
                    "sha256": business.digest(baseline),
                },
            }
        )
        model, registry = compile_model(content, baseline, namespace=namespace)
        settings = {
            "format": FORMAT,
            "baseline": baseline,
            "namespace": namespace,
            "language": language,
            "pointers": pointers,
            "record_sources": dict(record_sources),
        }
        revision, products = cls._compile(content, model, registry, settings, parent=None)
        if registration is not None:
            settings["registration"] = {
                **copy.deepcopy(registration), "initial_revision": revision,
            }
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Exclusive creation prevents accidentally attaching another source to
        # an existing project. The transaction below is its only initial state.
        with path.open("xb"):
            pass
        store = cls(path)
        with store._db() as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE settings (id INTEGER PRIMARY KEY CHECK (id = 1),
                    payload TEXT NOT NULL);
                CREATE TABLE revisions (id TEXT PRIMARY KEY, parent TEXT REFERENCES revisions(id),
                    content TEXT NOT NULL, registry TEXT NOT NULL, model TEXT NOT NULL,
                    html TEXT NOT NULL, context TEXT NOT NULL, actor TEXT NOT NULL);
                CREATE TABLE head (id INTEGER PRIMARY KEY CHECK (id = 1),
                    revision TEXT NOT NULL REFERENCES revisions(id));
                CREATE TABLE operations (id TEXT PRIMARY KEY,
                    digest TEXT NOT NULL, receipt TEXT NOT NULL);
            """)
            db.execute("INSERT INTO settings VALUES (1, ?)", (_json(settings),))
            store._insert(
                db,
                revision,
                parent=None,
                content=content,
                registry=registry,
                products=products,
                actor=actor,
            )
            db.execute("INSERT INTO head VALUES (1, ?)", (revision,))
        return store

    @staticmethod
    def _derive(content, model, registry, settings, *, parent, change, archived=False):
        identity = {
            "parent": parent,
            "content": content,
            "model": model,
            "registry": registry,
            "language": settings["language"],
            "pointers": settings["pointers"],
            "context_transport": "mcp",
        }
        is_live = bool(settings.get("record_sources"))
        if is_live:
            identity["record_delivery"] = "live"
        if change is not None:
            identity["change"] = change
        revision = business.digest(identity)
        model = {
            **model,
            "projection": {
                **model["projection"],
                "model_revision": revision,
                "context_transport": "mcp",
                "knowledge_pointers": settings["pointers"],
                **({"record_delivery": "live"} if is_live else {}),
            },
        }
        if change is not None or archived:
            model = json.loads(_json(model))
        packet = Reader(
            model, revision=revision, pointers=settings["pointers"], transport="mcp"
        ).pack(_archive=archived)
        return revision, model, packet

    @classmethod
    def _compile(cls, content, model, registry, settings, *, parent, change=None):
        revision, model, packet = cls._derive(
            content, model, registry, settings, parent=parent, change=change
        )
        html = app.render(model, language=settings["language"])
        return revision, {"model": model, "context": packet, "html": html}

    @staticmethod
    def _insert(db, revision, *, parent, content, registry, products, actor):
        db.execute(
            "INSERT INTO revisions VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                revision,
                parent,
                content,
                _json(registry),
                _json(products["model"]),
                products["html"],
                _json(products["context"]),
                actor,
            ),
        )

    def _row(self, db, revision=None):
        if revision is None:
            revision = db.execute("SELECT revision FROM head WHERE id = 1").fetchone()[0]
        if not isinstance(revision, str) or not revision:
            raise Refused(
                "REVISION_UNKNOWN",
                "Revision must be an opaque string identity",
                "Use the revision returned by this model's contract",
                409,
            )
        row = db.execute("SELECT * FROM revisions WHERE id = ?", (revision,)).fetchone()
        if row is None:
            raise Refused(
                "REVISION_UNKNOWN",
                "Revision does not belong to this model",
                "Read this model's contract and use its current revision",
                409,
            )
        return row

    def contract(self):
        with self._db() as db:
            settings = json.loads(
                db.execute("SELECT payload FROM settings WHERE id = 1").fetchone()[0]
            )
            row = self._row(db)
            baseline = parse_document(row["content"])["baseline"]
            schema = document_schema(settings["namespace"], baseline)
            guide = calculation_guide.add_example(schema, settings["baseline"]["source_schema"])
            digest = json.loads(row["context"])["context_digest"]
            guide["catalog_read"]["request"].update(revision=row["id"], context_digest=digest)
            return {
                "format": FORMAT,
                "revision": row["id"], "context_digest": digest,
                "namespace": settings["namespace"],
                "baseline": baseline,
                "calculation_gaps": {
                    **calculation_gaps.capability(), **guide,
                    "queries": calculation_gaps.queries(
                        json.loads(row["model"]), row["id"], digest
                    ),
                },
                "model": row["content"],
                "preflight": {"operation":"preflight", "inputs":[["request"],
                              ["revision", "context_digest"]],
                              "optional":["view", "require_source_for"],
                              "capabilities":{"operation":"capabilities"}},
                "write": {
                    "required": ["base_revision", "operation_id", "model"],
                    "accepted_format": business.FORMAT,
                    "max_model_utf8_bytes": MAX_MODEL_BYTES,
                    "calculation_change": change_mod.schema(),
                    "document_schema": schema,
                    "effects": "model, graph and context only; source is read-only",
                },
            }

    def head(self):
        """Version discovery without returning YAML, records or generated HTML."""
        with self._db() as db:
            row = db.execute(
                "SELECT r.id AS revision, json_extract(r.context, '$.context_digest') "
                "AS context_digest FROM revisions r JOIN head h ON r.id = h.revision"
            ).fetchone()
            return dict(row)

    def registration(self):
        """Private operator receipt; never a model tool's source registration API."""
        with self._db() as db:
            settings = json.loads(
                db.execute("SELECT payload FROM settings WHERE id = 1").fetchone()[0]
            )
            return settings.get("registration")

    def overview(self):
        """Private host metadata: no model/HTML decoding or record transport.

        Registration describes the immutable source baseline, not current source
        reachability. A store predating receipts returns no coverage claim.
        """
        with self._db() as db:
            row = db.execute(
                "SELECT r.id AS revision, json_extract(r.context, '$.context_digest') "
                "AS context_digest, json_extract(s.payload, '$.registration') "
                "AS source_registration "
                "FROM revisions r JOIN head h ON r.id = h.revision JOIN settings s ON s.id = 1"
            ).fetchone()
            return {**dict(row), "source_registration": (
                json.loads(row["source_registration"]) if row["source_registration"] else None
            )}

    @staticmethod
    def _history_error():
        raise Refused(
            "PUBLICATION_HISTORY",
            "Incomplete or inconsistent publication history",
            "Restore the original operation receipts, changes and parent revisions",
            409,
        )

    @classmethod
    def _change(cls, db, row, ancestors):
        records = db.execute(
            "SELECT * FROM operations WHERE json_extract(receipt, '$.revision') = ?", (row["id"],)
        ).fetchmany(2)
        if row["parent"] is None:
            if records:
                cls._history_error()
            return None
        if len(records) != 1:
            cls._history_error()
        operation = records[0]
        receipt = json.loads(operation["receipt"])
        base = receipt.get("base_revision")
        if not isinstance(base, str) or base not in ancestors:
            cls._history_error()
        merged = base != row["parent"]
        expected = {
            "format": FORMAT,
            "operation_id": operation["id"],
            "revision": row["id"],
            "base_revision": base,
            "parent_revision": row["parent"],
            "merged": merged,
            "context_digest": json.loads(row["context"])["context_digest"],
        }
        request = {"base_revision": base, "operation_id": operation["id"], "model": row["content"]}
        change = None
        if {"intent", "input_refs", "actor"} & receipt.keys():
            trace = {k: receipt.get(k) for k in ("intent", "input_refs")}
            change_mod.validate_input(trace)
            request.update(trace)
            expected.update(trace, actor=row["actor"])
            change = dict(
                trace, actor=row["actor"], base_revision=base, operation_id=operation["id"]
            )
        if _json(receipt) != _json(expected):
            cls._history_error()
        # A merged operation was submitted against an older base. Its request
        # digest covers the original branch, not the merged document.
        if merged:
            has_table = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='merge_inputs'"
            ).fetchone()
            branch = (
                has_table
                and db.execute(
                    "SELECT content FROM merge_inputs WHERE operation_id=?", (operation["id"],)
                ).fetchone()
            )
            if not branch:
                cls._history_error()
            request["model"] = branch["content"]
            inputs = [
                db.execute("SELECT content FROM revisions WHERE id=?", (key,)).fetchone()[0]
                for key in (base, row["parent"])
            ]
            merged_doc = merge_documents(*map(parse_document, [*inputs, request["model"]]))
            if _dump(merged_doc) != row["content"]:
                cls._history_error()
        if business.digest({"request": request, "actor": row["actor"]}) != operation["digest"]:
            cls._history_error()
        return change

    @classmethod
    def _rebuild(cls, row, compiled, registry, settings, *, change, archived):
        def derive(model):
            if archived and "calculation_views" in model:
                model = {**model, "views": {"|": next(iter(model["calculation_views"].values()))}}
            return cls._derive(
                row["content"], model, registry, settings,
                parent=row["parent"], change=change, archived=archived,
            )

        current = derive(compiled)
        if not archived or current[0] == row["id"] or "execution" not in compiled:
            return current

        # Early readers inserted aliases in the original YAML declaration order.
        # Rebuild from that document, never the stored product or a permutation
        # of the output. Only the original revision can select an edition.
        jobs = compiled["business"]["document"]["calculations"]
        aliases = {name: tuple(job.get("imports", {})) for name, job in jobs.items()}
        if all(list(keys) == sorted(keys) for keys in aliases.values()):
            return current
        for traversal in (False, True):
            if traversal and not any(
                len({ref["job"] for ref in job.get("imports", {}).values()}) > 1
                for job in jobs.values()
            ):
                break
            with calculation.compilation(
                _archive_aliases=aliases, _archive_traversal=traversal
            ):
                candidate = derive(calculation.attach(compiled))
                if candidate[0] == row["id"]:
                    return candidate
        return current

    @calculation.compilation()
    def _replay(self, db, settings, revision, *, audit=False):
        chain = {}
        target = revision
        while target is not None:
            if target in chain:
                self._history_error()
            link = db.execute("SELECT parent FROM revisions WHERE id=?", (target,)).fetchone()
            if not link:
                if not chain:
                    raise Refused(
                        "REVISION_UNKNOWN",
                        "Unknown publication revision",
                        "Read the original model pointer",
                        409,
                    )
                self._history_error()
            chain[target] = link["parent"]
            target = link["parent"]
        previous, seen = {}, set()
        legacy, breaks, citation_issues = None, [], []
        for index, identity in enumerate(reversed(chain), start=1):
            # Keep findings attributable even for repeated jobs in adjacent revisions.
            # A read-only audit never returns the historical products from this cache.
            scope = calculation.compilation(_citation_findings=set()) if audit else nullcontext()
            with _replay_step(index, len(chain)), scope as findings:
                row = self._row(db, identity)
                change = self._change(db, row, seen)
                archived = calculation_archive.recognizes(row["html"])
                if legacy is not None and legacy.required and not archived:
                    previous["lineage"] = sorted(legacy.required)
                inputs = {k: change[k] for k in ("intent", "input_refs")} if change else None
                model, registry = compile_model(
                    row["content"],
                    settings["baseline"],
                    previous,
                    namespace=settings["namespace"],
                    change=inputs,
                )
                if archived:
                    registry.pop("lineage", None)
                actual, model, packet = self._rebuild(
                    row, model, registry, settings, change=change, archived=archived
                )
                language = settings["language"]
                html_matches = (
                    calculation_archive.matches(row["html"], model, packet, language)
                    if archived else app.render(model, language=language) == row["html"]
                )
                checks = {
                    "revision": actual == identity,
                    "registry": _json(registry) == row["registry"],
                    "model": _json(model) == row["model"],
                    "context": _json(packet) == row["context"],
                    "html": html_matches,
                }
                if not all(checks.values()):
                    mismatches = [name for name, ok in checks.items() if not ok]
                    recovery = {
                        "action": "Restore the original source, compiler and products",
                        "revision_index": index,
                        "revision_count": len(chain),
                        "mismatches": mismatches,
                    }
                    if not checks["model"]:
                        recovery["model_drift"] = _model_drift(row["model"], model)
                    if not checks["context"]:
                        recovery["context_blocks"] = _changed_blocks(row["context"], packet)
                    raise Refused(
                        "PUBLICATION_DRIFT",
                        f"Stored publication differs at revision {index}/{len(chain)} "
                        f"({', '.join(mismatches)})",
                        recovery,
                        409,
                    )
                if findings:
                    citation_issues.append({"revision_index": index, "invalid": len(findings)})
                # These editions predate the lineage registry. Compare the
                # independently rebuilt graphs only AFTER the complete historical
                # products match. Never reinterpret a new-format registry as old.
                previous = json.loads(row["registry"])
                snapshot = (
                    calculation_lineage.HistoryInputs(model.get("business")) if archived else None
                )
                if legacy is not None and snapshot is not None:
                    loss = snapshot.losses_from(legacy)
                    if loss:
                        event = {"revision_index": index, **loss}
                        if not audit:
                            raise Refused(
                                "LINEAGE_LOST",
                                "The historical edit dropped recorded calculation lineage",
                                {
                                    "action": "Use audit_history to inspect the original chain. "
                                              "Restore inputs before publishing.",
                                    "lineage_break": event,
                                },
                                409,
                            )
                        breaks.append(event)
                legacy = snapshot
                seen.add(identity)
        if audit:
            return {
                "revision": revision, "context_digest": packet["context_digest"],
                "revisions_checked": len(seen), "lineage_breaks": breaks,
                "lineage_preserved": not breaks, "publication_authorized": False,
                **({"citation_issues": citation_issues} if citation_issues else {}),
            }
        return {
            "model": model, "context": packet, "html": row["html"],
            "language": language, "revisions_checked": len(seen),
        }

    def checked_products(self, *, revision, context_digest):
        """Rebuild every committed ancestor in one consistent database snapshot."""
        return self._pinned_replay(revision, context_digest, audit=False)

    def audit_history(self, *, revision, context_digest):
        """Verify historical bytes and report structural breaks. Never return products."""
        return self._pinned_replay(revision, context_digest, audit=True)

    def calculation_gaps(self, *, revision, context_digest, view):
        """Inspect the original, verified view without granting publication or edit rights."""
        batch = self.calculation_gaps_batch(
            revision=revision, context_digest=context_digest, views=[view]
        )
        (report,) = batch.pop("reports")
        return {**batch, **report}

    def calculation_gaps_batch(self, *, revision, context_digest, views):
        """Check one immutable history and keep each private checklist separately scoped."""
        return self._pinned_replay(
            revision, context_digest, audit=True,
            gap_views=calculation_gaps.requested_views(views),
        )

    def prepare_calculation_questions(
        self, *, revision, context_digest, view, findings, language="en"
    ):
        """Prepare private questions only. Caller input cannot send or confirm a message."""
        findings = copy.deepcopy(findings)
        calculation_questions.validate(findings, language)
        pin = {"revision": revision, "context_digest": context_digest}
        report = self.calculation_gaps(**pin, view=view)
        return calculation_questions.prepare(report, findings, language, self.head() == pin)

    def _pinned_replay(self, revision, context_digest, *, audit, gap_views=None):
        if not all(isinstance(value, str) and value for value in (revision, context_digest)):
            raise Refused(
                "PUBLICATION_PIN",
                "An explicit revision and context digest are required",
                "Use the original review pointer",
            )
        with self._db() as db:
            db.execute("BEGIN")
            settings = json.loads(
                db.execute("SELECT payload FROM settings WHERE id=1").fetchone()[0]
            )
            db.execute("PRAGMA query_only=ON")
            products = self._replay(db, settings, revision, audit=audit)
            actual = products["context_digest"] if audit else products["context"]["context_digest"]
            if actual != context_digest:
                raise Refused(
                    "CONTEXT_STALE",
                    "Context digest does not match this revision",
                    "Use the original review pointer",
                    409,
                )
            if gap_views is not None:
                if any(issue["revision_index"] == products["revisions_checked"]
                       for issue in products.get("citation_issues", [])):
                    raise Refused(
                        "CITATION_INVALID", "Invalid evidence references at this revision",
                        "Inspect audit_history and correct the citations before listing gaps", 409,
                    )
                # _replay compared this entire product inside the same read transaction.
                model = json.loads(self._row(db, revision)["model"])
                reports = calculation_gaps.checklists(model, gap_views)
                pin = {"revision": revision, "context_digest": context_digest}
                for report in reports:
                    report["follow_up"] = calculation_questions.worklist(
                        report, pin, settings["language"]
                    )
                return {**products, "format": calculation_gaps.BATCH_FORMAT, "reports": reports}
            return products

    def verify_export(self, path, *, revision, context_digest):
        """Check native or packed HTML without trusting the artifact to select the model."""
        products = self.checked_products(revision=revision, context_digest=context_digest)
        raw = Path(path).read_bytes()
        saved = raw.decode("utf8").replace("\r\n", "\n")
        expected = products["html"]
        if html_export.MARKER in saved:
            expected = html_export.pack(expected, language=products["language"])
        if saved != expected:
            raise Refused(
                "PUBLICATION_MISMATCH", "HTML differs from the registered publication",
                "Regenerate from the original workspace revision", 409,
            )
        return {
            "revision": revision, "context_digest": context_digest,
            "html_sha256": hashlib.sha256(raw).hexdigest(),
        }

    def review(self, transport, *, revision=None):
        """Host-owned presentation of an immutable committed model revision."""
        with self._db() as db:
            row = self._row(db, revision)
            settings = json.loads(
                db.execute("SELECT payload FROM settings WHERE id = 1").fetchone()[0]
            )
            model = json.loads(row["model"])
        return app.render(model, language=settings["language"], review=transport)

    def read(self, *, revision=None, product="context"):
        if not isinstance(product, str) or product not in {
            "context",
            "html",
            "model",
            "content",
            "registry",
            "change",
        }:
            raise Refused(
                "PRODUCT_UNKNOWN", "Unknown model product", "Use context, html, model or content"
            )
        with self._db() as db:
            row = self._row(db, revision)
            if product == "change":
                if row["parent"] is None:
                    return {"status":"registration", "revision":row["id"]}
                saved = db.execute(
                    "SELECT receipt FROM operations WHERE json_extract(receipt, '$.revision')=?",
                    (row["id"],),
                ).fetchmany(2)
                if len(saved) != 1:
                    self._history_error()
                receipt = json.loads(saved[0][0])
                return {**receipt, "status":"recorded" if "intent" in receipt else "unrecorded"}
            return row[product] if product in {"html", "content"} else json.loads(row[product])

    def context_read(self, request):
        if isinstance(request, dict) and request.get("id") in (
            "calculation_gaps", "calculation_gaps_batch",
        ):
            batch = request["id"] == "calculation_gaps_batch"
            scope = "views" if batch else "view"
            if set(request) != {"revision", "context_digest", "id", scope}:
                raise Refused(
                    "READ_CONTRACT", f"A checklist requires an exact revision, digest and {scope}",
                    "Use contract.calculation_gaps.queries",
                )
            read = self.calculation_gaps_batch if batch else self.calculation_gaps
            return read(revision=request["revision"], context_digest=request["context_digest"],
                        **{scope: request[scope]})
        if (
            not isinstance(request, dict)
            or set(request)
            - {"revision", "context_digest", "id", "records", "offset", "limit", "selection"}
            or not {"revision", "context_digest", "id"} <= set(request)
        ):
            raise Refused(
                "READ_CONTRACT",
                "Exact reads require revision, context_digest and id",
                "Use the pointers in the current context packet",
            )
        if (
            not isinstance(request["id"], str)
            or not request["id"]
            or not isinstance(request["context_digest"], str)
            or ("records" in request and not isinstance(request["records"], bool))
            or any(key in request and type(request[key]) is not int for key in ("offset", "limit"))
        ):
            raise Refused(
                "READ_CONTRACT",
                "Invalid identity, digest or pagination types",
                "Use the typed exact-read pointer in the context packet",
            )
        model = self.read(revision=request["revision"], product="model")
        packet = self.read(revision=request["revision"], product="context")
        if request["context_digest"] != packet["context_digest"]:
            raise Refused(
                "CONTEXT_STALE",
                "Context digest does not match this revision",
                "Refresh the context packet and reuse its exact read pointer",
                409,
            )
        with self._db() as db:
            settings = json.loads(
                db.execute("SELECT payload FROM settings WHERE id = 1").fetchone()[0]
            )
        result = Reader(
            model,
            revision=request["revision"],
            pointers=settings["pointers"],
            transport="mcp",
            record_reader=(
                SourceRecords(model, settings["record_sources"])
                if request.get("records") and settings.get("record_sources")
                else None
            ),
        ).read(
            request["id"],
            **{k: v for k, v in request.items() if k not in {"id", "revision", "context_digest"}},
        )

        if request["id"].startswith("calculation/") and not request.get("records"):
            result["gap_queries"] = calculation_gaps.queries(
                model, request["revision"], request["context_digest"]
            )
        return result

    def capabilities(self):
        with self._db() as db:
            settings = json.loads(
                db.execute("SELECT payload FROM settings WHERE id=1").fetchone()[0]
            )
        return {
            "max_model_utf8_bytes": MAX_MODEL_BYTES,
            "business": business.FORMAT,
            "calculation": calculation.FORMAT,
            "change": change_mod.FORMAT,
            "lineage": calculation_lineage.FORMAT,
            "replay": "root-to-revision",
            "history_audit": "audit_history",
            "calculation_gaps": calculation_gaps.capability(),
            "snapshot_complete": bool(settings["baseline"]["source_schema"].get("record_complete")),
            "calculation_write_requires": ["intent", "input_refs"],
            "publication": {"operator_scope":"calculation_nodes", "named_bases":False,
                            "require_source_for":"selected roots with a structural source path",
                            "supports_workbook_formulas":False},
        }

    def preflight(
        self, *, request=None, actor=None, revision=None, context_digest=None, view=None,
        require_source_for=(),
    ):
        """Preview an edit without persisting it or verify an immutable publication input."""
        required = calculation_lineage.source_requirements(require_source_for)
        if required and view is None:
            raise Refused("VIEW_UNKNOWN", "Source checks need a view", "Use business:<name>")
        if request is not None and revision is None and context_digest is None:
            products = self._edit(request, actor=actor, preview=True)
        elif request is None and revision and context_digest:
            products = self.checked_products(revision=revision, context_digest=context_digest)
            products["model_utf8_bytes"] = len(
                self.read(revision=revision, product="content").encode()
            )
        else:
            raise Refused(
                "PREFLIGHT_INPUT",
                "Choose one edit or a pinned revision",
                "Supply request or revision and context_digest",
            )
        packet = products["context"]
        result = {
            **self.capabilities(),
            "revision": packet["revision"],
            "context_digest": packet["context_digest"],
            "model_utf8_bytes": products["model_utf8_bytes"],
            "revisions_checked": products["revisions_checked"],
        }
        if view is not None:
            if not isinstance(view, str) or not products["model"].get("business"):
                raise Refused(
                    "VIEW_UNKNOWN", "Expected a named business view", "Use business:<name>"
                )
            result.update(calculation_lineage.preflight(
                products["model"]["business"], view, required
            ))
            result["gap_summary"] = calculation_gaps.checklist(products["model"], view)["summary"]
        return result

    def apply(self, request, *, actor):
        return self._edit(request, actor=actor, preview=False)

    @calculation.compilation()
    def _edit(self, request, *, actor, preview):
        """Host-authorized edit. No paths, compiler code or generated products accepted."""
        if not isinstance(actor, str) or not actor.strip():
            raise ValueError("the host must supply the authenticated actor")
        fields = {"base_revision", "operation_id", "model"}
        if not isinstance(request, dict) or set(request) not in (
            fields,
            fields | {"intent", "input_refs"},
        ):
            raise Refused(
                "WRITE_CONTRACT",
                "Expected base_revision, operation_id, model and optional intent with input_refs",
                "Read the contract; generated products and source paths are not model inputs",
            )
        if any(
            not isinstance(request[key], str)
            or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", request[key])
            for key in ("base_revision", "operation_id")
        ):
            raise Refused(
                "WRITE_CONTRACT",
                "Invalid revision or operation identity",
                "Use opaque IDs from the host",
            )
        doc = parse_document(request["model"])
        trace = None
        if "intent" in request or (isinstance(doc, dict) and "calculations" in doc):
            trace = {k: request.get(k) for k in ("intent", "input_refs")}
            change_mod.validate_input(trace)
        digest = business.digest({"request": request, "actor": actor})
        with self._db(write=not preview) as db:
            if preview:
                db.execute("BEGIN")
            operation = db.execute(
                "SELECT * FROM operations WHERE id = ?", (request["operation_id"],)
            ).fetchone()
            if operation:
                if operation["digest"] != digest:
                    raise Refused(
                        "OPERATION_CONFLICT",
                        "Operation ID was already used with another payload or actor",
                        "Reuse the original payload for retry, or allocate a new operation ID",
                        409,
                    )
                saved = json.loads(operation["receipt"])
                if not preview:
                    return saved
            settings = json.loads(
                db.execute("SELECT payload FROM settings WHERE id = 1").fetchone()[0]
            )
            base, current = self._row(db, request["base_revision"]), self._row(db)
            if preview:
                target = saved["revision"] if operation else current["id"]
                history = self._replay(db, settings, target)
                if operation:
                    return {**history, "model_utf8_bytes": len(request["model"].encode())}
            content = request["model"]
            prior = json.loads(current["registry"])
            if prior.get("compilations") and not trace:
                change_mod.refuse("This history requires intent and input_refs")
            if prior.get("compilations") and "lineage" not in prior:
                if not preview:
                    history = self._replay(db, settings, current["id"])
                overlay = history["model"].get("business")
                if overlay:
                    prior["lineage"] = sorted(calculation_lineage.obligations(overlay))
            # Validate the author's branch first, before attempting a merge.
            compile_model(
                content,
                settings["baseline"],
                json.loads(base["registry"]),
                namespace=settings["namespace"],
                change=trace,
            )
            is_merged = base["id"] != current["id"]
            if is_merged:
                content = _dump(
                    merge_documents(
                        *(
                            parse_document(value)
                            for value in (base["content"], current["content"], content)
                        )
                    )
                )
            try:
                model, registry = compile_model(
                    content,
                    settings["baseline"],
                    prior,
                    namespace=settings["namespace"],
                    change=trace,
                )
            except ValueError as error:
                if is_merged:
                    raise Refused(
                        "MODEL_CONFLICT",
                        "Merged edits fail the shared compiler",
                        {
                            "compiler": str(error),
                            "action": "Read the current model and resolve dependencies",
                        },
                        409,
                    ) from error
                raise
            change = None
            if trace:
                change = dict(
                    trace,
                    actor=actor,
                    operation_id=request["operation_id"],
                    base_revision=request["base_revision"],
                )
            revision, products = self._compile(
                content, model, registry, settings, parent=current["id"], change=change
            )
            if preview:
                return {
                    **products,
                    "model_utf8_bytes": len(content.encode()),
                    "revisions_checked": history["revisions_checked"],
                }
            self._insert(
                db,
                revision,
                parent=current["id"],
                content=content,
                registry=registry,
                products=products,
                actor=actor,
            )
            db.execute("UPDATE head SET revision = ? WHERE id = 1", (revision,))
            receipt = {
                "format": FORMAT,
                "operation_id": request["operation_id"],
                "revision": revision,
                "parent_revision": current["id"],
                "base_revision": base["id"],
                "merged": is_merged,
                "context_digest": products["context"]["context_digest"],
            }
            if trace:
                receipt.update(trace, actor=actor)
            if is_merged:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS merge_inputs "
                    "(operation_id TEXT PRIMARY KEY, content TEXT NOT NULL)"
                )
                db.execute(
                    "INSERT INTO merge_inputs VALUES (?,?)",
                    (request["operation_id"], request["model"]),
                )
            db.execute(
                "INSERT INTO operations VALUES (?, ?, ?)",
                (request["operation_id"], digest, _json(receipt)),
            )
            return receipt


def main():
    """Private host subprocess protocol; never exposes source registration to agents."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store", required=True)
    parser.add_argument("--actor", required=True)
    args = parser.parse_args()
    store = Workspace(args.store)
    for line in sys.stdin:
        try:
            request = json.loads(line)
            if not isinstance(request, dict):
                raise ValueError("request must be an object")
            operation = request.get("operation")
            if operation == "contract" and set(request) == {"operation"}:
                result = store.contract()
            elif operation == "capabilities" and set(request) == {"operation"}:
                result = store.capabilities()
            elif operation == "preflight" and set(request) <= {
                "operation", "request", "revision", "context_digest", "view", "require_source_for"
            }:
                result = store.preflight(actor=args.actor, **{
                    k:v for k,v in request.items() if k != "operation"
                })
            elif operation == "calculation_gaps" and set(request) == {
                "operation", "revision", "context_digest", "view"
            }:
                result = store.calculation_gaps(
                    revision=request["revision"], context_digest=request["context_digest"],
                    view=request["view"],
                )
            elif operation == "calculation_gaps_batch" and set(request) == {
                "operation", "revision", "context_digest", "views"
            }:
                result = store.calculation_gaps_batch(
                    revision=request["revision"], context_digest=request["context_digest"],
                    views=request["views"],
                )
            elif operation == calculation_questions.OPERATION and set(request) - {"language"} == {
                "operation", "revision", "context_digest", "view", "findings"
            }:
                result = store.prepare_calculation_questions(
                    **{key: value for key, value in request.items() if key != "operation"}
                )
            elif operation == "audit_history" and set(request) == {
                "operation", "revision", "context_digest"
            }:
                result = store.audit_history(
                    revision=request["revision"], context_digest=request["context_digest"]
                )
            elif operation == "overview" and set(request) == {"operation"}:
                result = store.overview()
            elif operation == "apply" and set(request) == {"operation", "request"}:
                result = store.apply(request["request"], actor=args.actor)
            elif operation == "context_read" and set(request) == {"operation", "request"}:
                result = store.context_read(request["request"])
            elif operation == "read" and set(request) <= {"operation", "revision", "product"}:
                result = store.read(**{k: v for k, v in request.items() if k != "operation"})
            else:
                raise Refused(
                    "WRITE_CONTRACT", "Unknown operation or arguments", "Read the contract"
                )
            response = {"ok": True, "result": result}
        except (ValueError, KeyError) as error:
            response = {
                "ok": False,
                "error": {
                    "code": getattr(error, "code", "COMPILER_REJECTED"),
                    "reason": str(error),
                    "recovery": getattr(
                        error, "recovery",
                        "Read contract.write.document_schema and the current model; "
                        "correct the model and retry",
                    ),
                },
            }
        print(_json(response), flush=True)


if __name__ == "__main__":
    main()
