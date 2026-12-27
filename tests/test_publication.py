"""A publication is derived from a registered revision, never from a supplied bundle."""

import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from hashlib import sha256
from xml.etree import ElementTree

import pytest
import yaml

from compiler import app, business, check_export, html_export
from compiler.gateway import Denied, FileCapabilities
from compiler.model_contract import Refused
from compiler.review import ReviewGateway
from compiler.review_host import execute
from compiler.workspace import Workspace
from tools.gitlab_stack import fixture_baseline


def apply(store, doc, key):
    store.apply({
        "base_revision": store.head()["revision"], "operation_id": key,
        "model": yaml.safe_dump(doc),
    }, actor="editor")
    return store.head()


@pytest.fixture
def example(tmp_path):
    baseline = fixture_baseline(tmp_path)
    store = Workspace.create(tmp_path / "model.db", baseline, namespace="service", language="en")
    field = baseline["source_schema"]["sources"][0]["objects"][0]["fields"][0]["id"]

    def subject(label, targets):
        return {
            "concept": label, "category": "meaning", "role": "business",
            "label": label, "statement": "Pending verification", "origin": "inferred",
            "contributor": "model", "targets": targets, "version": 1,
            "purpose": {"stakeholder": "Planner", "decision": "Check staffing"},
        }

    private = "private-ticket-evidence"
    doc = {
        "format": business.FORMAT, "namespace": "service", "baseline": store.contract()["baseline"],
        "documents": {"memo": {"uri": "https://private.invalid/memo", "text": private,
                               "sha256": sha256(private.encode()).hexdigest()}},
        "definitions": {
            "volume": subject("Ticket volume", [field]),
            "policy": {**subject("Capacity", []), "applies_to": ["volume"],
                       "statement": "=1+2 <script>alert(1)</script>"},
            "separate": subject("Other internal task", []),
            "source": {
                "role": "source_evidence", "concept": "Internal note", "category": "meaning",
                "label": "Restricted note", "statement": private, "origin": "provided",
                "contributor": "source", "targets": [field], "version": 1,
                "applies_to": ["volume"],
                "evidence": [{"kind": "document", "ref": "memo", "quote": private}],
            },
        },
        "views": {"plan": {"label": "Planning", "definitions": ["policy"]},
                  "other": {"label": "Details", "definitions": ["separate"]}},
    }
    pin = apply(store, doc, "initial")
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"credentials": [{
        "sha256": sha256(b"publisher").hexdigest(), "subject": "reviewer",
        "grants": {"summary": ["export"]},
    }]}), encoding="utf8")
    return store, doc, pin, policy, field


def gateway(store, policy, pin, view="business:plan"):
    return ReviewGateway({"source": store}, FileCapabilities(policy), publications={
        "summary": {"workspace": "source", **pin, "view": view},
    })


def test_html_cannot_verify_its_own_workspace_lineage(example, tmp_path, capsys):
    store, _, pin, _, _ = example
    path = tmp_path / "page.html"
    path.write_text(store.read(product="html"), encoding="utf8")
    with pytest.raises(ValueError, match=r"Workspace\.verify_export"):
        app.check_export(path, store.read(product="model"), language="en")
    assert check_export.main([str(path)]) == 2
    assert check_export.main([str(path), "--reader-only"]) == 0
    assert not json.loads(capsys.readouterr().out)["source_authority_verified"]
    args = [str(path), "--workspace", str(store.path), "--revision", pin["revision"],
            "--context-digest", pin["context_digest"]]
    assert check_export.main(args) == 0
    assert json.loads(capsys.readouterr().out)["revision"] == pin["revision"]
    packed = html_export.pack(store.read(product="html"), language="en")
    path.write_bytes(packed.replace("\n", "\r\n").encode())
    assert store.verify_export(path, **pin)["html_sha256"] == sha256(path.read_bytes()).hexdigest()
    # A different internally valid model can still have identical scalar results.
    other = Workspace.create(tmp_path / "other.db", fixture_baseline_copy(store), namespace="other")
    path.write_text(other.read(product="html"), encoding="utf8")
    assert check_export.main(args) == 2


def fixture_baseline_copy(store):
    with closing(sqlite3.connect(store.path)) as db:
        return json.loads(db.execute("SELECT payload FROM settings").fetchone()[0])["baseline"]


def test_cached_html_cannot_replace_the_registered_export(example):
    store, _, _, _, _ = example

    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("UPDATE revisions SET html='unverified' WHERE id=?", (store.head()["revision"],))
    with pytest.raises(Refused, match="publication"):
        execute(store, "operator", "model", {"operation": "export"}, export=True)


def test_selected_pair_uses_original_closure_without_private_payloads(example, tmp_path):
    store, doc, pin, policy, field = example
    service = gateway(store, policy, pin)
    doc["definitions"]["volume"].update(version=2, statement="New definition")
    apply(store, doc, "advance")
    result = service.execute("publisher", "summary", "publication")
    assert service.execute("publisher", "summary", "export") == result["html"]
    receipt = result["receipt"]
    assert receipt["revision"] == pin["revision"] != store.head()["revision"]
    assert receipt["context_digest"] == pin["context_digest"]
    assert receipt["view"] == "business:plan"
    model = store.read(revision=pin["revision"], product="model")
    selected = model["business"]["views"]["plan"]["definitions"]
    assert len(selected) == 2
    xml = ElementTree.fromstring(result["sheet"])
    assert not any("Formula" in attr for elem in xml.iter() for attr in elem.attrib)
    assert "=1+2 <script>alert(1)</script>" in list(xml.itertext())
    assert "<script>" not in result["html"]
    for key in ("html", "sheet"):
        artifact = result[key]
        assert receipt[key + "_sha256"] == sha256(artifact.encode()).hexdigest()
        for value in (*selected, "Ticket volume", "Capacity", "unbound", "withheld", "inferred"):
            assert value in artifact
    for value in (field, "private-ticket-evidence", "private.invalid", "Other internal task",
                  "New definition", "Restricted note", "source_schema", "snapshots", "sqlite:"):
        assert value not in json.dumps(result)
    html, sheet = tmp_path / "view.html", tmp_path / "view.xml"
    html.write_bytes(result["html"].encode())
    sheet.write_bytes(result["sheet"].encode())
    args = [str(html), "--workspace", str(store.path), "--revision", pin["revision"],
            "--context-digest", pin["context_digest"], "--view", "business:plan"]
    assert check_export.main(args) == 2
    args += ["--sheet", str(sheet)]
    assert check_export.main(args) == 0
    # Regeneration in a new process exercises persisted data, including key order.
    replay = subprocess.run(
        [sys.executable, "-m", "compiler.check_export", *args],
        text=True, encoding="utf8", capture_output=True, check=True,
    )
    assert json.loads(replay.stdout)["selection_digest"] == receipt["selection_digest"]
    other = gateway(store, policy, pin, "business:other").execute(
        "publisher", "summary", "publication"
    )
    newer = gateway(store, policy, store.head()).execute("publisher", "summary", "publication")
    sheet.write_bytes(newer["sheet"].encode())
    assert check_export.main(args) == 2
    sheet.write_bytes(other["sheet"].encode())
    assert check_export.main(args) == 2
    sheet.write_bytes(result["sheet"].encode())
    html.write_bytes(result["html"].replace("Ticket volume", "Same total").encode())
    assert check_export.main(args) == 2


def test_publication_alias_does_not_widen_a_grant(example):
    store, _, pin, policy, _ = example
    service = gateway(store, policy, pin)
    assert service.discover("publisher")["views"] == []
    assert service.discover("publisher")["publications"] == ["summary"]
    assert "publications" not in service.discover("stranger")
    assert "publication" not in service.discover("stranger")["operations"]
    for op in ("head", "graph", "page", "context"):
        with pytest.raises(Denied):
            service.execute("publisher", "summary", op)
    for op in ("export", "publication"):
        with pytest.raises(Denied):
            service.execute("publisher", "source", op)
        with pytest.raises(Denied):
            service.execute("stranger", "summary", op)
        for params in ({"revision": None}, {"view": "business:other"}, {"model": {}}):
            with pytest.raises(Refused):
                service.execute("publisher", "summary", op, **params)
    with pytest.raises(ValueError):
        ReviewGateway({"source": store}, service.authority, publications={
            "source": {"workspace": "source", **pin, "view": "business:plan"},
        })


def test_unknown_scope_and_mixed_revision_fail_closed(example):
    store, _, pin, policy, _ = example
    for diff in ({"revision": "a" * 64}, {"context_digest": "b" * 64}):
        with pytest.raises(Refused):
            gateway(store, policy, {**pin, **diff}).execute("publisher", "summary", "export")
    for diff in ({"revision": None}, {"context_digest": ""}, {"revision": True}):
        with pytest.raises(ValueError):
            gateway(store, policy, {**pin, **diff})
    with pytest.raises(Refused):
        gateway(store, policy, pin, "business:missing").execute("publisher", "summary", "export")


def test_export_rechecks_the_grant_after_compilation(example, monkeypatch):
    store, _, pin, policy, _ = example
    service = gateway(store, policy, pin)
    original = app.render

    def revoke(*args, **kwargs):
        payload = original(*args, **kwargs)
        policy.write_text('{"credentials":[]}', encoding="utf8")
        return payload

    monkeypatch.setattr(app, "render", revoke)
    with pytest.raises(Denied):
        service.execute("publisher", "summary", "publication")


def test_mixed_source_even_with_a_matching_context_record_is_refused(example):
    store, doc, pin, policy, _ = example
    doc["definitions"]["policy"]["statement"] = "Replacement statement"
    doc["definitions"]["policy"]["version"] += 1
    current = apply(store, doc, "replace")
    # A new valid compilation is still the wrong parent. Do not accept products
    # transplanted together, even if their renderer and internal hashes match.
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("""
            UPDATE revisions SET (content, registry, model, html, context) =
                (SELECT content, registry, model, html, context FROM revisions WHERE id=?)
            WHERE id=?
        """, (current["revision"], pin["revision"]))
    with pytest.raises(Refused, match="publication"):
        gateway(store, policy, pin).execute("publisher", "summary", "publication")


def test_no_result_on_actor_change_or_missing_verdict(example):
    store, _, pin, policy, _ = example
    service = gateway(store, policy, pin)

    class Authority:
        def __init__(self, actors):
            self.actors = iter(actors)

        def require(self, *args):
            return next(self.actors)

    for actors in ([None], ["publisher", "other"]):
        service.authority = Authority(actors)
        with pytest.raises(Denied):
            service.execute("publisher", "summary", "publication")
