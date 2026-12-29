from __future__ import annotations

import copy
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from hashlib import sha256

import pytest
import yaml
from jsonschema import Draft202012Validator
from playwright.sync_api import expect, sync_playwright

from compiler import (
    app,
    business,
    calculation,
    calculation_archive,
    calculation_lineage,
    calculation_link,
    check_export,
)
from compiler.context import Reader
from compiler.gateway import Denied, FileCapabilities
from compiler.model_contract import Refused, compile_model
from compiler.publication import Publication
from compiler.review import ReviewGateway
from compiler.spec import Spec, check
from compiler.workspace import Workspace
from tools.gitlab_stack import fixture_baseline


def example(tmp_path):
    baseline = fixture_baseline(tmp_path)
    store = Workspace.create(tmp_path / "review.db", baseline, namespace="service", language="en")
    obj = next(
        o
        for s in baseline["source_schema"]["sources"]
        for o in s["objects"]
        if o["name"] == "Tickets"
    )
    fields = {f["column"]: f["id"] for f in obj["fields"]}
    inputs = {
        "spec": {
            "ontology": "Internal measures",
            "types": {
                "Item": {
                    "label": "Private inputs",
                    "id": "id",
                    "props": {
                        "id": {"type": "number", "owner": "source"},
                        "amount": {
                            "type": "number",
                            "owner": "source",
                            "nullable": True,
                            "absent": "gap",
                            "gap": "missing",
                        },
                    },
                }
            },
            "hooks": {
                "missing": {
                    "label": "Private gap",
                    "affects": ["total"],
                    "resolve_when": "Verify the original record",
                }
            },
            "nodes": {
                "total": {"label": "Subtotal", "op": "select sum(amount) from Item"},
                "unrelated": {"label": "Secret sibling", "op": "select count(*) from Item"},
            },
        },
        "bindings": {"Item": {"object": obj["id"], "raw": "private-ledger", "fields": fields}},
    }
    result = {
        "spec": {
            "ontology": "Forecast",
            "types": {},
            "nodes": {
                "net": {"label": "Projected volume", "op": "increment + upstream"},
                "increment": {"op": "1", "because": "question", "label": "Estimate"},
            },
            "hooks": {
                "question": {
                    "label": "Unconfirmed",
                    "affects": ["increment"],
                    "resolve_when": "Check the estimate",
                }
            },
        },
        "imports": {"upstream": {"job": "detail", "node": "total"}},
        "bindings": {},
        "focus": "net",
    }
    contract = store.contract()
    doc = contract["write"]["document_schema"]["examples"][0]
    item = next(iter(doc["definitions"].values()))
    item["calculation_refs"] = [{"job": "plan", "node": "net"}]
    doc["views"] = {"public": {"label": "Plan", "definitions": list(doc["definitions"])}}
    doc["default_view"] = "public"
    doc["calculations"] = {"detail": inputs, "plan": result}
    return store, doc


def edit(store, doc, op="first", **extra):
    return dict(
        base_revision=store.head()["revision"],
        operation_id=op,
        model=yaml.safe_dump(doc, allow_unicode=True),
        intent="private rationale",
        input_refs=[{"kind": "comment", "ref": "private-message"}],
        **extra,
    )


def test_calculation_preflight_and_disclosure(tmp_path):
    store, doc = example(tmp_path)
    request = edit(store, doc)
    contract = store.contract()["write"]
    Draft202012Validator(contract["document_schema"]).validate(doc)
    assert contract["max_model_utf8_bytes"] == 8 * 1024**2
    base = store.head()
    preview = store.preflight(request=request, actor="author", view="business:public")
    assert store.head() == base
    assert preview["model_utf8_bytes"] == len(request["model"].encode())
    store.apply(request, actor="author")
    pin = store.head()
    assert preview["revision"] == pin["revision"]
    args = dict(workspace="main", view="business:public", **pin)
    required = store.preflight(**pin, view="business:public")["calculation_nodes"]
    assert (
        required
        == preview["calculation_nodes"]
        == [
            {"job": "detail", "node": "total"},
            {"job": "plan", "node": "increment"},
            {"job": "plan", "node": "net"},
        ]
    )
    with pytest.raises(Refused, match="scope"):
        Publication(**args).render(store)
    pub = Publication(**args, calculation_nodes=required)
    pair = pub.render(store)
    line = pair["receipt"]["lineage"]
    assert len(line["roots"]) == 1
    assert len(line["nodes"]) == 3
    assert 'href="#calc-' in pair["html"]
    for medium in ("sheet", "html"):
        assert "Projected volume" in pair[medium] and "Subtotal" in pair[medium]
        assert "assumption" in pair[medium] and "restricted" in pair[medium]
    assert pub.verify(store, **{k: pair[k].encode() for k in ("html", "sheet")}) == pair["receipt"]
    for word in (
        "Secret sibling",
        "private-",
        "private rationale",
        "Private gap",
        "Verify the original",
    ):
        assert word not in json.dumps(pair)
    scoped = Publication(**args, calculation_nodes=[required[-1]]).render(store)
    assert "Subtotal" not in json.dumps(scoped)
    assert len(scoped["receipt"]["lineage"]["nodes"]) == 1
    assert scoped["receipt"]["selection_digest"] != pair["receipt"]["selection_digest"]
    with pytest.raises(Refused):
        pub.verify(store, html=scoped["html"].encode(), sheet=scoped["sheet"].encode())


def test_dropped_edge_and_missing_history(tmp_path):
    store, doc = example(tmp_path)
    request = edit(store, doc)
    with pytest.raises(ValueError, match="intent"):
        store.apply(
            {k: v for k, v in request.items() if k not in ("intent", "input_refs")}, actor="a"
        )
    store.apply(request, actor="a")
    for action in ("literal", "detach"):
        altered = copy.deepcopy(doc)
        if action == "literal":
            job = altered["calculations"]["plan"]
            job["spec"]["nodes"]["net"].update(op="8", because="question")
            job["spec"]["hooks"]["question"]["affects"].append("net")
        else:
            item = next(iter(altered["definitions"].values()))
            del item["calculation_refs"]
            item["version"] += 1
        with pytest.raises(Refused, match="lineage"):
            store.apply(edit(store, altered, action), actor="a")
    store.apply(edit(store, doc, "second"), actor="b")
    pin = store.head()
    assert store.preflight(**pin)["revisions_checked"] == 3
    with closing(sqlite3.connect(tmp_path / "review.db")) as db:
        db.execute("DELETE FROM operations WHERE id = 'first'")
        db.commit()
    with pytest.raises(Refused, match="history"):
        store.checked_products(**pin)


def test_native_links_and_restricted_reader(tmp_path):

    store, doc = example(tmp_path)
    store.apply(edit(store, doc), actor="author")
    pin = store.head()
    path = tmp_path / "graph.html"
    path.write_bytes(store.read(product="html").encode())
    publication = Publication(
        "main", **pin, view="business:public", calculation_nodes=[{"job": "plan", "node": "net"}]
    )
    public = tmp_path / "selected.html"
    public.write_bytes(publication.render(store)["html"].encode())
    errors = []
    with sync_playwright() as service:
        browser = service.chromium.launch()
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 1000})
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(path.as_uri())
            page.wait_for_function("typeof businessNodes !== 'undefined' && businessNodes.size > 0")
            assert page.locator("#projection option[value^='calculation:']").count() == 2
            assert page.locator("#projection option[value=all]").evaluate("n => n.hidden")
            page.evaluate("() => select([...businessNodes.values()][0])")
            page.locator("button[data-calculation-node=net]").click()
            expect(page.locator("#projection")).to_have_value("calculation:plan:|")
            page.locator("button[data-calculation-node=upstream]").click()
            page.locator("button[data-calculation-node=total]").click()
            expect(page.locator("#projection")).to_have_value("calculation:detail:|")
            page.locator("button[data-calculation-source]").last.click()
            expect(page.locator("#panel")).to_contain_text("amount")
            page.goto(public.as_uri())
            page.get_by_role("link", name="Projected volume").click()
            expect(page.locator("article:target")).to_contain_text("8.0")
            page.get_by_role("link", name="restricted calculation").first.click()
            expect(page.locator("article:target")).to_contain_text("restricted calculation")
            assert errors == []
        finally:
            browser.close()


def test_large_utf8_document_and_private_protocol(tmp_path):

    store, doc = example(tmp_path)
    request = edit(store, doc)
    request["model"] += "# " + "界" * 900_000
    before = store.head()
    messages = [
        {"operation": "capabilities"},
        {"operation": "preflight", "request": request, "view": "business:public"},
    ]
    run = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8",
            "-m",
            "compiler.workspace",
            "--store",
            str(store.path),
            "--actor",
            "author",
        ],
        input="".join(json.dumps(message, ensure_ascii=False) + "\n" for message in messages),
        text=True,
        encoding="utf8",
        capture_output=True,
        check=True,
    )
    caps, result = [json.loads(line)["result"] for line in run.stdout.splitlines()]
    assert store.head() == before
    assert caps["snapshot_complete"] and caps["calculation"] == "sudograph-calculation/v1"
    assert result["model_utf8_bytes"] == len(request["model"].encode()) > 2 * 1024**2
    assert result["revision"] == store.apply(request, actor="author")["revision"]
    assert store.read(product="change")["input_refs"] == request["input_refs"]
    request["model"] = "界" * (caps["max_model_utf8_bytes"] // 3 + 1)
    with pytest.raises(Refused) as error:
        store.preflight(request=request, actor="author")
    assert error.value.code == "MODEL_LIMIT"
    assert error.value.recovery["model_utf8_bytes"] > caps["max_model_utf8_bytes"]


def test_projection_is_bound_to_the_host_not_the_caller(tmp_path):

    store, doc = example(tmp_path)
    store.apply(edit(store, doc), actor="author")
    pin = store.head()
    refs = store.preflight(**pin, view="business:public")["calculation_nodes"]
    policy = tmp_path / "grants.json"
    policy.write_text(
        json.dumps(
            {
                "credentials": [
                    {
                        "sha256": sha256(b"approved").hexdigest(),
                        "subject": "reader",
                        "grants": {"selected": ["export"]},
                    }
                ]
            }
        ),
        encoding="utf8",
    )
    approved = [refs[-1]]
    config = dict(workspace="main", **pin, view="business:public", calculation_nodes=approved)
    gateway = ReviewGateway(
        {"main": store}, FileCapabilities(policy), publications={"selected": config}
    )
    approved.extend(refs[:-1])
    with pytest.raises(Refused):
        gateway.execute("approved", "selected", "publication", calculation_nodes=refs)
    with pytest.raises(Denied):
        gateway.execute("approved", "main", "page")
    pair = gateway.execute("approved", "selected", "publication")
    assert "Subtotal" not in json.dumps(pair)
    (node,) = pair["receipt"]["lineage"]["nodes"]
    assert node["provisional"] and node["completeness"] == "partial"
    html, sheet, scope = (tmp_path / key for key in ("view.html", "view.xml", "scope.json"))
    html.write_bytes(pair["html"].encode())
    sheet.write_bytes(pair["sheet"].encode())
    args = [
        str(html),
        "--workspace",
        str(store.path),
        "--view",
        "business:public",
        "--revision",
        pin["revision"],
        "--context-digest",
        pin["context_digest"],
        "--sheet",
        str(sheet),
        "--calculation-nodes",
        str(scope),
    ]
    scope.write_text(json.dumps([refs[-1]]))
    assert check_export.main(args) == 0
    scope.write_text(json.dumps(refs))
    assert check_export.main(args) == 2
    config["calculation_nodes"] = [*refs, {"job": "detail", "node": "unrelated"}]
    with pytest.raises(Refused, match="scope"):
        Publication(**config).render(store)


def test_merge_replays_submitted_branch_and_all_original_inputs(tmp_path):
    store, doc = example(tmp_path)
    store.apply(edit(store, doc), actor="a")
    left = copy.deepcopy(doc)
    left["views"]["public"]["label"] = "Changed label"
    right = copy.deepcopy(doc)
    right["calculations"]["plan"]["spec"]["nodes"]["net"]["label"] = "Different label"
    old = store.head()
    second = edit(store, right, "other")
    store.apply(edit(store, left, "changed"), actor="a")
    merged = store.apply(second, actor="b")
    assert merged["merged"]
    assert store.preflight(**store.head())["revisions_checked"] == 4
    assert store.apply(second, actor="b") == merged
    with closing(sqlite3.connect(store.path)) as db:
        db.execute("UPDATE merge_inputs SET content=content || ' '")
        db.commit()
    with pytest.raises(Refused, match="history"):
        store.checked_products(**store.head())
    assert store.preflight(**old)["revisions_checked"] == 2


@pytest.mark.parametrize("target", ["receipt", "actor", "context", "html", "registry", "model"])
def test_tampering_with_an_ancestor_refuses_current_export(tmp_path, target):
    store, doc = example(tmp_path)
    first = store.apply(edit(store, doc), actor="a")
    store.apply(edit(store, doc, "later"), actor="b")
    with closing(sqlite3.connect(store.path)) as db:
        if target == "receipt":
            db.execute("UPDATE operations SET receipt=json_set(receipt,'$.intent','replacement')")
        else:
            db.execute(
                f"UPDATE revisions SET {target}={target}||' ' WHERE id=?", (first["revision"],)
            )
        db.commit()
    with pytest.raises(Refused):
        store.checked_products(**store.head())


def test_case_and_floor_include_unselected_branches_in_lineage(tmp_path):
    store, doc = example(tmp_path)
    job = doc["calculations"]["plan"]
    job["spec"]["nodes"]["net"]["op"] = (
        "CASE WHEN upstream > 0 THEN FLOOR(upstream) ELSE increment END"
    )
    store.apply(edit(store, doc), actor="a")
    refs = store.preflight(**store.head(), view="business:public")["calculation_nodes"]
    assert {r["node"] for r in refs} == {"total", "increment", "net"}
    result = store.read(product="model")["execution"]["jobs"]["plan"]
    assert result["values"]["|"]["net"] == 7


def test_invalid_job_and_binding_never_advance_head(tmp_path):
    store, doc = example(tmp_path)
    original = store.head()
    for field in ("cycle", "field", "path", "missing", "shadow"):
        bad = copy.deepcopy(doc)
        plan = bad["calculations"]["plan"]
        detail = bad["calculations"]["detail"]
        if field == "cycle":
            plan["imports"]["upstream"] = {"job": "plan", "node": "net"}
        elif field == "field":
            detail["bindings"]["Item"]["fields"]["amount"] = "not-a-field"
        elif field == "path":
            detail["spec"]["types"]["Item"]["backing"] = "not-a-binding"
        elif field == "missing":
            del bad["calculations"]["detail"]
        else:
            plan["imports"]["net"] = {"job": "detail", "node": "total"}
        with pytest.raises(ValueError):
            store.apply(edit(store, bad), actor="a")
        assert store.head() == original


def test_replay_reports_first_mismatching_products_without_echoing_payloads(tmp_path, capsys):
    store, doc = example(tmp_path)
    store.apply(edit(store, doc), actor="a")
    pin = store.head()
    with closing(sqlite3.connect(store.path)) as db:
        # Keep the revision, model and context digest intact. In particular,
        # comparing only the digest would miss the changed rendered context.
        db.execute(
            "UPDATE revisions SET context=json_set(context, '$.blocks[0].text', ?, "
            "'$.blocks[0].id', ?, '$.text', ?), html=html||? WHERE parent IS NULL",
            ("private-source", "private-id", "private-text", "private-markup"),
        )
        db.commit()
    original = sha256(store.path.read_bytes()).digest()
    with pytest.raises(Refused) as caught:
        store.preflight(**pin, view="business:public")
    err = caught.value
    assert (err.code, err.status) == ("PUBLICATION_DRIFT", 409)
    assert err.recovery["revision_index"] == 1
    assert err.recovery["revision_count"] == 2
    assert err.recovery["mismatches"] == ["context", "html"]
    assert err.recovery["context_blocks"] == ["source_catalog"]
    assert err.recovery["action"]
    assert "private" not in json.dumps([err.reason, err.recovery])
    path = tmp_path / "reader.html"
    path.write_bytes(store.read(product="html").encode())
    assert check_export.main([
        str(path), "--workspace", str(store.path), "--revision", pin["revision"],
        "--context-digest", pin["context_digest"],
    ]) == 2
    refusal = capsys.readouterr().err
    assert "revision 1/2 (context, html)" in refusal
    assert json.loads(refusal.splitlines()[-1])["context_blocks"] == ["source_catalog"]
    assert "private" not in refusal
    assert sha256(store.path.read_bytes()).digest() == original


def test_replay_reports_multiple_mismatches_on_a_non_root_revision(tmp_path):
    store, doc = example(tmp_path)
    store.apply(edit(store, doc), actor="a")
    pin = store.head()
    with closing(sqlite3.connect(store.path)) as db:
        db.execute(
            "UPDATE revisions SET registry=registry||' ', model=model||' ' WHERE id=?",
            (pin["revision"],),
        )
        db.commit()
    with pytest.raises(Refused) as caught:
        store.preflight(**pin)
    assert caught.value.code == "PUBLICATION_DRIFT"
    details = caught.value.recovery
    assert details["revision_index"] == details["revision_count"] == 2
    assert details["mismatches"] == ["registry", "model"]


@pytest.mark.parametrize(
    ("damage", "section", "component"),
    [
        ("label", "views", "nodes"),
        ("value", "values", None),
        ("edge", "views", "edges"),
        ("extra", "views", "other"),
        ("missing", "missing", None),
        ("invalid", "invalid", None),
    ],
)
def test_replay_counts_execution_drift_without_exposing_identifiers(
    tmp_path, damage, section, component
):
    store, doc = example(tmp_path)
    store.apply(edit(store, doc), actor="a")
    pin = store.head()
    product = store.read(product="model")
    jobs = product["execution"]["jobs"]
    view = jobs["plan"]["views"]["|"]
    if damage == "label":
        view["nodes"][0]["label"] = "undisclosed"
    if damage == "value":
        # True and 1 compare equal in Python but are different publication values.
        assert jobs["plan"]["values"]["|"]["increment"] == 1
        jobs["plan"]["values"]["|"]["increment"] = True
    if damage == "edge":
        view["edges"].reverse()
    if damage == "extra":
        view["undisclosed"] = "private"
    if damage == "missing":
        del jobs["plan"]
    if damage == "invalid":
        jobs["plan"] = ["undisclosed"]
    with closing(sqlite3.connect(store.path)) as db:
        db.execute(
            "UPDATE revisions SET model=? WHERE id=?",
            (json.dumps(product, sort_keys=True, separators=(",", ":")), pin["revision"]),
        )
        db.commit()
    with pytest.raises(Refused) as caught:
        store.preflight(**pin)
    assert caught.value.code == "PUBLICATION_DRIFT"
    report = caught.value.recovery
    assert report["mismatches"] == ["model"]
    assert report["model_drift"] == {
        "sections": ["execution"],
        "jobs_checked": 2,
        "jobs_changed": 1,
        "changed_with_imports": 1,
        "job_fields": {section: 1},
        "view_fields": {component: 1} if component else {},
    }
    for text in ("undisclosed", "private", "plan", "detail", "increment", "upstream"):
        assert text not in json.dumps(report)


@pytest.mark.parametrize("visit_imports", [False, True])
def test_archived_alias_order_must_come_from_the_author_document(
    tmp_path, monkeypatch, visit_imports
):
    store, doc = example(tmp_path)
    jobs = doc["calculations"]
    jobs["second"] = copy.deepcopy(jobs["detail"])
    jobs["plan"]["imports"] = {
        "upstream": {"job": "detail", "node": "total"},
        "another": {"job": "second", "node": "total"},
        "third": {"job": "detail", "node": "unrelated"},
    }
    request = edit(store, doc)
    request["model"] = yaml.safe_dump(doc, sort_keys=False)
    order = list(jobs["plan"]["imports"])
    original = Workspace._compile
    render = app.render

    def write_old(content, model, registry, settings, **kwargs):
        if "execution" in model:
            model["views"] = {"|": next(iter(model["calculation_views"].values()))}
            registry.pop("lineage", None)
        return original(content, model, registry, settings, **kwargs)

    def old_render(model, **kwargs):
        # The earlier reader did not yet embed the new calculation input index.
        with monkeypatch.context() as patch:
            patch.setattr(calculation_lineage, "graph", lambda _: {})
            return render(model, **kwargs)

    def old_compose(name, definitions, specs, closure, **kwargs):
        with monkeypatch.context() as patch:
            patch.setattr(calculation_link, "sorted", old_order, raising=False)
            return compose(name, definitions, specs, closure, **kwargs)

    def old_order(items):
        return order if set(items) == set(order) else sorted(items)

    compose = calculation_link.compose
    # Reproduce the historical producer, not a permutation of a stored product.
    with monkeypatch.context() as patch:
        if visit_imports:
            patch.setattr(calculation_link, "sorted", old_order, raising=False)
        patch.setattr(calculation_link, "compose", old_compose)
        patch.setattr(Workspace, "_compile", staticmethod(write_old))
        patch.setattr(app, "render", old_render)
        store.apply(request, actor="a")
    pin = store.head()
    html = store.read(product="html")
    _, _, payload = html.partition("const BUNDLE = ")
    bundle, end = json.JSONDecoder().raw_decode(payload)
    tail = payload[end:]
    assets = {k: bundle["ui"][k] for k in ("catalogs", "reader_policy", "subgraph_contract")}
    digest = sha256(json.dumps(assets, ensure_ascii=False).encode()).hexdigest()
    model = store.read(product="model")

    def aliases(product):
        nodes = product["execution"]["jobs"]["plan"]["views"]["|"]["nodes"]
        return [node["id"] for node in nodes if node["id"] in order]

    assert aliases(model) == order != sorted(order)
    # Without an independently registered edition there must be no fallback.
    with pytest.raises(Refused, match="Stored publication differs"):
        store.preflight(**pin)
    with monkeypatch.context() as patch:
        edition = len(tail), sha256(tail.encode()).hexdigest()
        patch.setitem(calculation_archive._RENDERERS, edition, digest)
        # The initial registration uses the current test template as well.
        patch.setattr(calculation_archive, "recognizes", lambda candidate: candidate == html)
        rebuilt = store.checked_products(**pin)
        assert rebuilt["model"] == model and rebuilt["html"] == html
        following = edit(store, doc, op="following")
        following["model"] = request["model"]
        store.apply(following, actor="a")
        assert aliases(store.read(product="model")) == sorted(order)
        assert store.preflight(**store.head())["revisions_checked"] == 3
        # Even a pure list permutation, with every value unchanged, is tampering.
        model["execution"]["jobs"]["plan"]["views"]["|"]["nodes"].reverse()
        with closing(sqlite3.connect(store.path)) as db:
            db.execute(
                "UPDATE revisions SET model=? WHERE id=?",
                (json.dumps(model, sort_keys=True, separators=(",", ":")), pin["revision"]),
            )
            db.commit()
        with pytest.raises(Refused) as caught:
            store.checked_products(**store.head())
        assert caught.value.code == "PUBLICATION_DRIFT"
        assert caught.value.recovery["revision_index"] == 2
        assert caught.value.recovery["model_drift"]["view_fields"] == {"nodes": 1}


def _write_archive(store, request, monkeypatch):
    """Produce the original receipt and products without a modern lineage registry."""
    actor, content = "author", request["model"]
    parent = request["base_revision"]
    trace = {k: request[k] for k in ("intent", "input_refs")}
    change = {**trace, "actor": actor, "operation_id": request["operation_id"],
              "base_revision": parent}
    registry = store.read(product="registry")
    with store._db(write=True) as db:
        settings = json.loads(db.execute("SELECT payload FROM settings").fetchone()[0])
        model, registry = compile_model(
            content, settings["baseline"], registry, namespace=settings["namespace"], change=trace
        )
        registry.pop("lineage", None)
        model["views"] = {"|": next(iter(model["calculation_views"].values()))}
        with monkeypatch.context() as patch:
            patch.setattr(calculation_lineage, "graph", lambda _: {})
            revision, products = Workspace._compile(
                content, model, registry, settings, parent=parent, change=change
            )
        store._insert(db, revision, parent=parent, content=content, registry=registry,
                      products=products, actor=actor)
        db.execute("UPDATE head SET revision=?", (revision,))
        receipt = {
            **change, "format": "sudograph-workspace/v1", "revision": revision,
            "context_digest": products["context"]["context_digest"],
            "parent_revision": parent, "merged": False,
        }
        db.execute("INSERT INTO operations VALUES (?,?,?)", (
            request["operation_id"], business.digest({"request": request, "actor": actor}),
            json.dumps(receipt),
        ))
    return products["html"]


def _discontinuous_archive(tmp_path, monkeypatch):
    store, doc = example(tmp_path)
    # One source edge is replaced by an import. That input source still exists
    # elsewhere in the graph. Global inventory equality cannot prove continuity.
    jobs = doc["calculations"]
    jobs["detail"]["spec"]["nodes"]["extra"] = {"op": "select sum(amount) from Item"}
    original_html = store.read(product="html")
    first = _write_archive(store, edit(store, doc), monkeypatch)
    prior = store.head()
    jobs["detail"]["spec"]["nodes"]["total"]["op"] = "unrelated"
    jobs["plan"]["imports"]["upstream"]["node"] = "extra"
    second = _write_archive(store, edit(store, doc, "replace"), monkeypatch)
    doc["views"]["public"]["label"] = "Later"
    third = _write_archive(store, edit(store, doc, "later"), monkeypatch)
    _, _, payload = first.partition("const BUNDLE = ")
    bundle, end = json.JSONDecoder().raw_decode(payload)
    tail = payload[end:]
    assets = {k: bundle["ui"][k] for k in ("catalogs", "reader_policy", "subgraph_contract")}
    digest = sha256(json.dumps(assets, ensure_ascii=False).encode()).hexdigest()
    key = (len(tail), sha256(tail.encode()).hexdigest())
    monkeypatch.setitem(calculation_archive._RENDERERS, key, digest)
    native = store.read(revision=prior["revision"], product="html")
    assert native == first and second != third
    # The source-only registration predates this synthetic renderer edition.
    recognizes = calculation_archive.recognizes
    monkeypatch.setattr(calculation_archive, "recognizes",
                        lambda html: html != original_html and recognizes(html))
    return store, prior, doc


def test_history_replay_is_not_publication_or_edit_permission(tmp_path, monkeypatch):
    store, prior, doc = _discontinuous_archive(tmp_path, monkeypatch)
    pin = store.head()
    original = sha256(store.path.read_bytes()).digest()
    assert store.preflight(**prior)["revisions_checked"] == 2
    with pytest.raises(Refused) as stop:
        store.preflight(**pin)
    assert stop.value.code == "LINEAGE_LOST"
    refusal = stop.value.recovery
    assert refusal["revision_index"] == 3 and refusal["revision_count"] == 4
    assert refusal["revisions_checked"] == 2
    report = store.audit_history(**pin)
    assert report["revisions_checked"] == 4 and not report["publication_authorized"]
    assert not report["lineage_preserved"]
    breakdown, = report["lineage_breaks"]
    assert breakdown["revision_index"] == 3
    assert breakdown["removed"] == {"source": 2, "import": 1}
    assert breakdown["added"] == {"node": 1, "import": 1}
    assert breakdown["affected_source_paths"] == {"partial": 1, "retained": 1}
    assert refusal["lineage_break"] == breakdown
    assert not {"model", "html", "context", "registry"} & report.keys()
    for text in ("private", "unrelated", "detail", "upstream", "Projected", "amount"):
        assert text not in json.dumps([report, refusal])
    with pytest.raises(Refused, match="lineage"):
        Publication("original", **pin, view="business:public").render(store)
    with pytest.raises(Refused, match="lineage"):
        store.apply(edit(store, doc, "again"), actor="next")
    with pytest.raises(Refused) as stale:
        store.audit_history(revision=pin["revision"], context_digest="wrong")
    assert stale.value.code == "CONTEXT_STALE"
    assert store.head() == pin and sha256(store.path.read_bytes()).digest() == original


@pytest.mark.parametrize("damage", ["receipt", "html", "registry"])
def test_audit_rejects_damage_after_a_historical_break(tmp_path, monkeypatch, damage):
    store, _, _ = _discontinuous_archive(tmp_path, monkeypatch)
    pin = store.head()
    with store._db(write=True) as db:
        if damage == "receipt":
            db.execute("DELETE FROM operations WHERE id='later'")
        elif damage == "html":
            db.execute("UPDATE revisions SET html=' '||html WHERE id=?", (pin["revision"],))
        else:
            db.execute("UPDATE revisions SET registry=registry||' ' WHERE id=?", (pin["revision"],))
    with pytest.raises(Refused) as caught:
        store.audit_history(**pin)
    assert caught.value.code == ("PUBLICATION_HISTORY" if damage == "receipt"
                                 else "PUBLICATION_DRIFT")
    assert caught.value.recovery["revision_index"] == 4
    assert caught.value.recovery["revisions_checked"] == 3


def test_history_counts_disjoint_and_lost_sources_per_formula(tmp_path):
    _, doc = example(tmp_path)
    jobs = doc["calculations"]
    jobs["alternative"] = copy.deepcopy(jobs["detail"])
    jobs["alternative"]["bindings"]["Item"]["object"] = "other-object"
    jobs["detail"]["spec"]["nodes"]["sibling"] = {"op": "select sum(amount) from Item"}
    overlay = {"document": doc, "definitions": {}}
    before = calculation_lineage.HistoryInputs(overlay)
    assert set(before.required) == calculation_lineage.obligations(overlay)
    jobs["detail"]["imports"] = {"new_input": {"job": "alternative", "node": "total"}}
    # The original object and field are still in use by the sibling.
    jobs["detail"]["spec"]["nodes"]["total"]["op"] = "new_input"
    changed = calculation_lineage.HistoryInputs(overlay)
    assert changed.losses_from(before) == {
        "removed": {"source": 2}, "added": {"import": 1, "node": 1},
        "affected_source_paths": {"disjoint": 1},
    }
    jobs["detail"]["spec"]["nodes"]["total"]["op"] = "7"
    flattened = calculation_lineage.HistoryInputs(overlay)
    assert flattened.losses_from(changed)["affected_source_paths"] == {"lost": 1}
    assert flattened.losses_from(flattened) is None


def test_history_audit_is_explicit_and_returns_no_export(tmp_path):
    store, doc = example(tmp_path)
    store.apply(edit(store, doc), actor="a")
    pin = store.head()
    assert store.capabilities()["history_audit"] == "audit_history"
    messages = [
        {"operation": "audit_history", **pin},
        {"operation": "audit_history", **pin, "allow_loss": True},
        {"operation": "preflight", **pin, "audit": True},
    ]
    run = subprocess.run(
        [sys.executable, "-m", "compiler.workspace", "--store", str(store.path), "--actor", "a"],
        input="".join(json.dumps(message) + "\n" for message in messages),
        text=True, capture_output=True, check=True,
    )
    valid, *invalid = map(json.loads, run.stdout.splitlines())
    assert valid["result"] == {
        **pin, "revisions_checked": 2, "lineage_preserved": True, "lineage_breaks": [],
        "publication_authorized": False,
    }
    assert len(invalid) == 2 and all(not response["ok"] for response in invalid)


def test_source_archive_requires_the_whole_historical_packet_and_reader(tmp_path, monkeypatch):
    store, doc = example(tmp_path)
    pin = store.head()
    native = store.read(product="context")
    # Model one archive edition using the stock UI as a stand-in for the
    # historical static assets. Pin the template and catalogue independently.
    model = store.read(product="model")
    pack = Reader.pack
    with monkeypatch.context() as patch:
        patch.setattr(Reader, "pack", lambda self: pack(self, _archive=True))
        packet = Reader(model, revision=pin["revision"], transport="mcp").pack()
        html = app.render(model, language="en")
    assert native["context_digest"] == packet["context_digest"]
    assert native["blocks"] != packet["blocks"]
    assert html != store.read(product="html")

    def save(context, reader):
        with closing(sqlite3.connect(store.path)) as db:
            db.execute(
                "UPDATE revisions SET context=?, html=? WHERE parent IS NULL",
                (json.dumps(context, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                 reader),
            )
            db.commit()

    save(packet, html)
    with pytest.raises(Refused):
        store.checked_products(**pin)
    _, _, payload = html.partition("const BUNDLE = ")
    bundle, end = json.JSONDecoder().raw_decode(payload)
    tail = payload[end:]
    key = len(tail), sha256(tail.encode()).hexdigest()
    ui = bundle["ui"]
    assets = {k: ui[k] for k in ("catalogs", "reader_policy", "subgraph_contract")}
    digest = sha256(json.dumps(assets, ensure_ascii=False).encode()).hexdigest()
    monkeypatch.setitem(calculation_archive._RENDERERS, key, "0" * 64)
    with pytest.raises(Refused):
        store.checked_products(**pin)
    monkeypatch.setitem(calculation_archive._RENDERERS, key, digest)
    before = sha256(store.path.read_bytes()).digest()
    products = store.checked_products(**pin)
    assert products["context"] == packet and products["html"] == html
    assert sha256(store.path.read_bytes()).digest() == before
    store.apply(edit(store, doc), actor="a")
    assert store.preflight(**store.head(), view="business:public")["revisions_checked"] == 2
    path = tmp_path / "historical.html"
    path.write_bytes(html.encode())
    assert store.verify_export(path, **pin)["revision"] == pin["revision"]
    for saved, reader in (
        (native, html),
        (packet, html + " "),
        (packet, html.replace("const BUNDLE = ", "const BUNDLE =  ", 1)),
        (packet, html.replace(pin["revision"], "wrong", 1)),
    ):
        assert saved != packet or reader != html
        save(saved, reader)
        with pytest.raises(Refused) as caught:
            store.preflight(**store.head())
        assert caught.value.code == "PUBLICATION_DRIFT"
        assert caught.value.recovery["revision_index"] == 1


def test_source_coverage_separates_reachable_bindings_and_constant_leaves(tmp_path):
    store, doc = example(tmp_path)
    nodes = doc["calculations"]["plan"]["spec"]["nodes"]
    nodes.update({
        "scale": {"op": "100", "conversion": "units per whole"},
        "estimate": {"op": "increment * scale"},
    })
    root = {"job": "plan", "node": "net"}
    estimate = {"job": "plan", "node": "estimate"}
    next(iter(doc["definitions"].values()))["calculation_refs"].append(estimate)
    request = edit(store, doc)
    base = store.head()
    preview = store.preflight(request=request, actor="author", view="business:public")
    report = preview["source_coverage"]
    assert report["mode"] == "structural"
    assert report["totals"]["nodes"] == 5
    assert report["totals"]["source_edges"] == 2  # row set and field
    assert report["totals"]["leaf_counts"] == {"cited_literal": 1, "conversion": 1}
    assert report["unbound_leaves"] == [
        {"job": "plan", "node": "increment", "kind": "cited_literal"},
        {"job": "plan", "node": "scale", "kind": "conversion"},
    ]
    linked = next(r for r in report["roots"] if r["node"] == "net")
    assert linked["source_reachable"] and linked["source_edges"] == 2
    assert linked["leaf_counts"] == {"cited_literal": 1}
    constant = next(r for r in report["roots"] if r["node"] == "estimate")
    assert not constant["source_reachable"] and constant["source_edges"] == 0
    assert constant["leaf_counts"] == report["totals"]["leaf_counts"]
    assert "private" not in json.dumps(report)
    with pytest.raises(Refused) as missing:
        store.preflight(request=request, actor="author", view="business:public",
                        require_source_for=[root, estimate])
    assert missing.value.code == "SOURCE_REQUIRED"
    assert store.head() == base
    store.apply(request, actor="author")
    pin = store.head()
    assert store.preflight(
        **pin, view="business:public", require_source_for=[root]
    )["source_coverage"] == report
    args = dict(workspace="main", **pin, view="business:public", calculation_nodes=[root, estimate])
    with pytest.raises(Refused) as missing:
        Publication(**args, require_source_for=[estimate]).render(store)
    assert missing.value.code == "SOURCE_REQUIRED"
    assert "estimate" not in str(missing.value)
    with pytest.raises(Refused):
        store.preflight(**pin, require_source_for=[root])
    with pytest.raises(Refused):
        store.preflight(**pin, view="business:public",
                        require_source_for=[{"job": "detail", "node": "total"}])
    # The required source path can be behind a restricted boundary. Its
    # presence does not grant export of a single extra node or field.
    strict = Publication(**args, require_source_for=[root])
    pair = strict.render(store)
    assert "source_policy_digest" in pair["receipt"]
    assert len(pair["receipt"]["lineage"]["nodes"]) == 2
    for text in ("increment", "cited_literal", "conversion", "source_edges", "Subtotal"):
        assert text not in json.dumps(pair)
    regular = Publication(**args).render(store)
    assert "source_policy_digest" not in regular["receipt"]
    with pytest.raises(Refused, match="differs"):
        strict.verify(store, html=regular["html"].encode(), sheet=regular["sheet"].encode())
    for field, value in (("html", pair["html"]), ("sheet", pair["sheet"])):
        (tmp_path / field).write_bytes(value.encode())
    (tmp_path / "scope").write_text(json.dumps([root, estimate]))
    (tmp_path / "required").write_text(json.dumps([root]))
    command = [
        str(tmp_path / "html"), "--sheet", str(tmp_path / "sheet"), "--workspace", str(store.path),
        "--view", "business:public", "--revision", pin["revision"], "--context-digest",
        pin["context_digest"], "--calculation-nodes", str(tmp_path / "scope"),
    ]
    assert check_export.main(command) == 2
    assert check_export.main([*command, "--require-source-for", str(tmp_path / "required")]) == 0


def test_unrelated_bindings_and_notes_do_not_establish_a_source(tmp_path):
    store, doc = example(tmp_path)
    doc["calculations"]["plan"]["spec"]["nodes"]["net"]["op"] = "increment + increment"
    store.apply(edit(store, doc), actor="a")
    pin = store.head()
    root = {"job": "plan", "node": "net"}
    report = store.preflight(**pin, view="business:public")["source_coverage"]
    assert report["totals"] == {"nodes": 2, "source_edges": 0, "leaf_counts": {"cited_literal": 1}}
    assert not report["roots"][0]["source_reachable"]
    with pytest.raises(Refused) as caught:
        store.preflight(**pin, view="business:public", require_source_for=[root])
    assert caught.value.code == "SOURCE_REQUIRED"
    for scope in (None, True, [], [root, root], [{**root, "verified": True}], "*"):
        with pytest.raises(ValueError):
            Publication("main", **pin, view="business:public", calculation_nodes=[root],
                        require_source_for=scope)

    policy = tmp_path / "grants.json"
    policy.write_text(json.dumps({"credentials": [{
        "sha256": sha256(b"reader").hexdigest(), "subject": "reader",
        "grants": {"checked": ["export"]},
    }]}))
    config = dict(workspace="main", **pin, view="business:public", calculation_nodes=[root],
                  require_source_for=[root])
    gateway = ReviewGateway(
        {"main": store}, FileCapabilities(policy), publications={"checked": config}
    )
    config["require_source_for"].clear()
    with pytest.raises(Refused) as failure:
        gateway.execute("reader", "checked", "publication")
    assert failure.value.code == "SOURCE_REQUIRED"
    with pytest.raises(Refused) as override:
        gateway.execute("reader", "checked", "publication", require_source_for=[])
    assert override.value.code == "READ_CONTRACT"


@pytest.mark.parametrize("case", ["removed", "misdirected", "unknown", "removed_after_commit"])
def test_literal_needs_its_own_evidence_even_with_a_sourced_sibling(tmp_path, case):
    store, doc = example(tmp_path)
    spec = doc["calculations"]["plan"]["spec"]
    if case == "removed_after_commit":
        store.apply(edit(store, doc), actor="author")
    if case in {"removed", "removed_after_commit"}:
        spec["hooks"].clear()
    elif case == "misdirected":
        spec["hooks"]["question"]["affects"] = ["net"]
    else:
        spec["nodes"]["increment"]["because"] = "unknown"
    head = store.head()
    request = edit(store, doc, "invalid")
    root = [{"job": "plan", "node": "net"}]
    with pytest.raises(ValueError, match=r"increment.*(hook|affects)"):
        store.preflight(
            request=request, actor="author", view="business:public", require_source_for=root
        )
    with pytest.raises(ValueError, match=r"increment.*(hook|affects)"):
        store.apply(request, actor="author")
    assert store.head() == head


def test_registered_raw_hook_and_conversion_are_valid_independent_reasons(tmp_path):
    store, doc = example(tmp_path)
    detail = doc["calculations"]["detail"]["spec"]
    detail["nodes"]["rate"] = {"op": "1", "because": "private-ledger"}
    detail["nodes"]["units"] = {"op": "100", "conversion": "units per whole"}
    detail["nodes"]["total"]["op"] = "(select sum(amount) from Item) * rate / units"
    request = edit(store, doc)
    preview = store.preflight(request=request, actor="author", view="business:public")
    store.apply(request, actor="author")
    receipt = Publication(
        "original", **store.head(), view="business:public",
        calculation_nodes=preview["calculation_nodes"],
    ).render(store)["receipt"]
    nodes = {item["node"]: item for item in receipt["lineage"]["nodes"]}
    assert not nodes["rate"]["provisional"] and not nodes["units"]["provisional"]
    assert nodes["increment"]["provisional"]
    assert nodes["increment"]["completeness"] == "partial"


def test_generated_import_name_cannot_stand_in_for_local_evidence(tmp_path):
    store, doc = example(tmp_path)
    node = doc["calculations"]["plan"]["spec"]["nodes"]["increment"]
    node["because"] = "dependency_" + business.digest("detail")[:16] + "_private-ledger"
    with pytest.raises(ValueError, match=r"increment.*raw"):
        store.apply(edit(store, doc), actor="author")


def test_historical_invalid_citation_is_auditable_but_never_publishable(tmp_path, monkeypatch):
    store, doc = example(tmp_path)
    doc["calculations"]["plan"]["spec"]["hooks"].clear()
    # Reproduce the earlier writer, which only checked references in op@basis.
    with monkeypatch.context() as old:
        old.setattr(calculation, "citation_problems", lambda spec: [])
        store.apply(edit(store, doc), actor="author")
        doc["views"]["public"]["label"] = "Updated"
        store.apply(edit(store, doc, "second"), actor="author")
    pin = store.head()
    before = sha256(store.path.read_bytes()).digest()
    report = store.audit_history(**pin)
    assert report["revisions_checked"] == 3
    assert report["citation_issues"] == [
        {"revision_index": 2, "invalid": 1},
        {"revision_index": 3, "invalid": 1},
    ]
    assert report["publication_authorized"] is False
    assert not {"model", "html", "context", "registry"} & report.keys()
    assert "increment" not in json.dumps(report) and "question" not in json.dumps(report)
    with pytest.raises(Refused) as caught:
        store.preflight(**pin, view="business:public")
    assert caught.value.code == "PUBLICATION_INVALID"
    assert caught.value.recovery["revision_index"] == 2
    with pytest.raises(Refused) as caught:
        Publication("original", **pin, view="business:public").render(store)
    assert caught.value.code == "PUBLICATION_INVALID"
    assert sha256(store.path.read_bytes()).digest() == before
    with store._db(write=True) as db:
        db.execute("UPDATE revisions SET html=' '||html WHERE id=?", (pin["revision"],))
    with pytest.raises(Refused) as caught:
        store.audit_history(**pin)
    assert caught.value.code == "PUBLICATION_DRIFT"


@pytest.mark.parametrize("bad", ["missing", None, [], " "])
def test_standalone_literal_checks_its_citation_even_with_a_conversion(bad):
    spec = Spec(
        name="Measures", types={},
        nodes={"scale": {"op": "100", "conversion": "units per whole", "because": bad}},
    )
    assert any("not a raw or a hook" in issue for issue in check(spec))
