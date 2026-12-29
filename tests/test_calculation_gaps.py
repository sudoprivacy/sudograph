"""Black-box authoring and disclosure tests for the private follow-up checklist."""

from __future__ import annotations

import json
import subprocess
import sys
from hashlib import sha256

import pytest
from jsonschema import Draft202012Validator
from test_calculation_publication import _discontinuous_archive, edit, example

from compiler import business, calculation
from compiler.gateway import Denied, FileCapabilities
from compiler.model_contract import Refused
from compiler.publication import Publication
from compiler.review import ReviewGateway


def _by_hook(report):
    items = {(item["job"], item["hook"]): item for item in report["items"]}
    assert len(items) == len(report["items"]) == report["summary"]["open_hooks"]
    return items


def _call(store, message):
    run = subprocess.run(
        [sys.executable, "-m", "compiler.workspace", "--store", str(store.path), "--actor", "user"],
        input=json.dumps(message) + "\n",
        text=True,
        encoding="utf8",
        check=True,
        capture_output=True,
    )
    return json.loads(run.stdout)


def test_new_author_can_discover_create_read_and_follow_up_using_only_json_lines(tmp_path):
    store, _ = example(tmp_path)
    caps = _call(store, {"operation": "capabilities"})["result"]
    info = caps["calculation_gaps"]
    assert info["identity"] == ["job", "hook"]
    contract = _call(store, {"operation": "contract"})["result"]
    guide = contract["calculation_gaps"]
    assert guide["binding"] == "registered_key"
    assert guide["queries"] == []
    assert _call(store, guide["catalog_read"])["result"]["sources"]
    schema = contract["write"]["document_schema"]
    doc = schema["examples"][1]
    Draft202012Validator(schema).validate(doc)
    request = {
        "base_revision": contract["revision"],
        "operation_id": "initial-proposal",
        "intent": "Check the example assumptions",
        "input_refs": [{"kind": "chat", "ref": "a"}],
        "model": json.dumps(doc),
    }
    view = "business:review"
    assert view in guide["views"]
    preview = _call(store, {"operation": "preflight", "request": request, "view": view})["result"]
    assert preview["gap_summary"]["open_hooks"] == 4
    assert _call(store, {"operation": "contract"})["result"]["revision"] == contract["revision"]
    write = _call(store, {"operation": "apply", "request": request})["result"]
    pin = {k: write[k] for k in ("revision", "context_digest")}
    assert pin["revision"] == preview["revision"]
    read = _call(store, {"operation": "context_read", "request": {**pin, "id": "calculation/plan"}})
    queries = read["result"]["gap_queries"]
    assert (
        queries == _call(store, {"operation": "contract"})["result"]["calculation_gaps"]["queries"]
    )
    query = next(q for q in queries if q["view"] == view)
    assert query == {**pin, "operation": info["operation"], "view": view}
    report = _call(store, query)["result"]
    assert report["summary"] == preview["gap_summary"]
    assert not report["publication_authorized"]
    assert (
        report
        == _call(
            store,
            {
                "operation": "context_read",
                "request": {**pin, "id": "calculation_gaps", "view": view},
            },
        )["result"]
    )
    items = _by_hook(report)
    assert report["summary"]["by_kind"] == {
        "management_assumption": 1,
        "missing_document": 1,
        "evidence_unbound": 1,
        "reconciliation": 1,
    }
    estimate = items["plan", "confirm"]
    assert estimate["owner"] == "Planner"
    assert estimate["required_material"] == "Estimate rationale"
    assert estimate["resolve_when"] == "Confirm the forecast with the planner"
    assert estimate["source_pointers"] == []
    assert {e["node"]: (e["value"], e["relation"]) for e in estimate["effects"]} == {
        "total": (4, "transitive"),
        "estimate": (2, "direct"),
        "checked": (4, "transitive"),
    }
    (missing,) = items["plan", "obtain"]["effects"]
    assert missing["value"] is None and missing["completeness"] == "missing"
    (compared,) = items["plan", "explain"]["effects"]
    assert compared["residual"] == {"value": -1, "against": {"job": "plan", "node": "control"}}
    assert all("residual" not in effect for effect in estimate["effects"])
    (ref,) = items["plan", "explain"]["source_pointers"]
    source = _call(
        store,
        {
            "operation": "context_read",
            "request": {**pin, "id": ref["object"]},
        },
    )["result"]
    assert source["name"] == "Tickets"
    for extra in ({"view": "public"}, {"view": None}, {"include_private": True}, {"records": True}):
        assert not _call(store, {**query, **extra})["ok"]


def test_scope_aliases_shared_paths_and_equal_hook_names_remain_distinct(tmp_path):
    store, doc = example(tmp_path)
    jobs = doc["calculations"]
    spec = jobs["plan"]["spec"]
    jobs["plan"]["imports"]["second_route"] = {"job": "detail", "node": "total"}
    spec["nodes"]["net"]["op"] = "upstream + increment + second_route"
    spec["nodes"]["unit"] = {"op": "100", "conversion": "units per whole"}
    spec["nodes"]["display"] = {"op": "net / unit"}
    spec["hooks"]["missing"] = {
        "affects": ["upstream"],
        "resolve_when": "Verify this link",
    }
    spec["nodes"]["hidden"] = {"op": "123", "because": "sibling"}
    spec["hooks"]["sibling"] = {"affects": ["hidden"], "resolve_when": "Private sibling detail"}
    root = next(iter(doc["definitions"].values()))
    root["calculation_refs"].append({"job": "plan", "node": "display"})
    store.apply(edit(store, doc), actor="a")
    pin = store.head()
    report = store.calculation_gaps(**pin, view="business:public")
    assert "Private sibling" not in json.dumps(report)
    assert "dependency_" not in json.dumps(report)
    items = _by_hook(report)
    assert set(items) == {("detail", "missing"), ("plan", "question"), ("plan", "missing")}
    assert report["summary"] == {"open_hooks": 3, "unassigned": 3, "by_kind": {"unspecified": 3}}
    assert items["plan", "missing"]["required_material"] is None
    assert items["plan", "question"]["source_pointers"] == []
    upstream = items["detail", "missing"]
    fields = jobs["detail"]["bindings"]["Item"]
    assert upstream["source_pointers"] == [
        {"object": fields["object"]},
        {"object": fields["object"], "field": fields["fields"]["amount"]},
    ]
    assert [(e["node"], e["relation"]) for e in upstream["effects"]] == [
        ("total", "direct"),
        ("display", "transitive"),
        ("net", "transitive"),
    ]
    assert sum(e["node"] == "net" for e in upstream["effects"]) == 1
    assert {e["node"] for e in items["plan", "missing"]["effects"]} == {
        "upstream",
        "net",
        "display",
    }


def test_pinned_views_and_restricted_comparison_do_not_follow_head(tmp_path):
    store, _ = example(tmp_path)
    doc = store.contract()["write"]["document_schema"]["examples"][1]
    doc["definitions"]["comparison"]["calculation_refs"].pop()
    store.apply(edit(store, doc), actor="a")
    old = store.head()
    doc["calculations"]["plan"]["spec"]["hooks"]["confirm"]["owner"] = "New planner"
    store.apply(edit(store, doc, "changed"), actor="b")
    head = store.head()
    assert old["revision"] != head["revision"]
    view = "business:comparison"
    original = _by_hook(store.calculation_gaps(**old, view=view))
    assert set(original) == {("plan", "explain"), ("plan", "confirm")}
    assert original["plan", "explain"]["effects"][0]["residual"] == {"withheld": True}
    assert original["plan", "confirm"]["owner"] == "Planner"
    assert (
        _by_hook(store.calculation_gaps(**head, view=view))["plan", "confirm"]["owner"]
        == "New planner"
    )
    with pytest.raises(Refused) as caught:
        store.calculation_gaps(revision=old["revision"], context_digest="wrong", view=view)
    assert caught.value.code == "CONTEXT_STALE"
    with pytest.raises(Refused) as caught:
        store.calculation_gaps(**old, view="business:absent")
    assert caught.value.code == "VIEW_UNKNOWN"
    assert set(_by_hook(store.calculation_gaps(**old, view="business:unknown"))) == {
        ("plan", "obtain")
    }
    for extra in [{"records": True}, {"limit": 3}, {"selection": {}}, {"view": None}]:
        with pytest.raises(Refused):
            store.context_read({**old, "id": "calculation_gaps", "view": view, **extra})
    assert store.head() == head


@pytest.mark.parametrize(
    "follow_up",
    [
        None,
        {"kind": "invented", "required_material": "check"},
        {"kind": "missing_document", "required_material": " "},
        {"kind": "management_assumption"},
        {"kind": "evidence_unbound", "required_material": "sheet", "approved": True},
    ],
)
def test_invalid_follow_up_refused_at_authoring_boundary(tmp_path, follow_up):
    store, doc = example(tmp_path)
    doc["calculations"]["plan"]["spec"]["hooks"]["question"]["follow_up"] = follow_up
    before = store.head()
    validator = Draft202012Validator(store.contract()["write"]["document_schema"])
    assert list(validator.iter_errors(doc))
    request = edit(store, doc)
    with pytest.raises(ValueError, match="follow_up"):
        store.preflight(request=request, actor="a")
    with pytest.raises(ValueError, match="follow_up"):
        store.apply(request, actor="a")
    assert store.head() == before


def test_private_read_keeps_audited_breaks_and_refuses_tampering(tmp_path, monkeypatch):
    store, _, _ = _discontinuous_archive(tmp_path, monkeypatch)
    pin = store.head()
    audit = store.audit_history(**pin)
    before = sha256(store.path.read_bytes()).digest()
    report = store.calculation_gaps(**pin, view="business:public")
    assert not report["publication_authorized"] and not report["lineage_preserved"]
    assert report["lineage_breaks"] == audit["lineage_breaks"]
    assert report["revisions_checked"] == 4 and report["items"]
    assert not {"model", "html", "registry", "context"} & report.keys()
    assert before == sha256(store.path.read_bytes()).digest()
    with pytest.raises(Refused) as caught:
        store.preflight(**pin)
    assert caught.value.code == "LINEAGE_LOST"
    with store._db(write=True) as db:
        db.execute("UPDATE revisions SET model=' ' || model WHERE id=?", (pin["revision"],))
    with pytest.raises(Refused) as caught:
        store.calculation_gaps(**pin, view="business:public")
    assert caught.value.code == "PUBLICATION_DRIFT"


def test_invalid_historical_citation_does_not_return_an_empty_checklist(tmp_path, monkeypatch):
    store, doc = example(tmp_path)
    doc["calculations"]["plan"]["spec"]["hooks"].clear()
    with monkeypatch.context() as old:
        old.setattr(calculation, "citation_problems", lambda spec: [])
        store.apply(edit(store, doc), actor="a")
    with pytest.raises(Refused) as caught:
        store.calculation_gaps(**store.head(), view="business:public")
    assert caught.value.code == "CITATION_INVALID"


def test_follow_up_details_do_not_expand_publication_or_review_permissions(tmp_path):
    store, doc = example(tmp_path)
    hook = doc["calculations"]["plan"]["spec"]["hooks"]["question"]
    hook.update(
        owner="Internal Planner",
        follow_up={"kind": "management_assumption", "required_material": "Private working paper"},
    )
    store.apply(edit(store, doc), actor="a")
    pin = store.head()
    config = dict(workspace="main", view="business:public", **pin)
    approved = store.preflight(**pin, view=config["view"])["calculation_nodes"]
    config["calculation_nodes"] = approved
    policy = tmp_path / "grants.json"
    policy.write_text(
        json.dumps(
            {
                "credentials": [
                    {
                        "sha256": sha256(b"reader").hexdigest(),
                        "subject": "user",
                        "grants": {"selected": ["export"], "main": ["read"]},
                    }
                ]
            }
        ),
        encoding="utf8",
    )
    gateway = ReviewGateway(
        {"main": store}, FileCapabilities(policy), publications={"selected": config}
    )
    pair = gateway.execute("reader", "selected", "publication")
    assert pair == Publication(**config).render(store)
    private = store.calculation_gaps(**pin, view=config["view"])
    for text in ("Internal Planner", "Private working paper", "Check the estimate"):
        assert text in json.dumps(private)
        assert text not in json.dumps(pair)
    with pytest.raises(Denied):
        gateway.execute("reader", "selected", "calculation_gaps", **pin)
    with pytest.raises(Refused):
        gateway.execute("reader", "main", "calculation_gaps", **pin)
    with pytest.raises(Refused):
        gateway.execute("reader", "main", "page", **pin, id="calculation_gaps")


def test_hook_cannot_target_a_generated_dependency_instead_of_an_import(tmp_path):
    store, doc = example(tmp_path)
    spec = doc["calculations"]["plan"]["spec"]
    spec["hooks"]["extra"] = {
        "affects": ["dependency_" + business.digest("detail")[:16] + "_total"],
        "resolve_when": "Check the imported quantity",
    }
    with pytest.raises(ValueError, match="affects must reference local"):
        store.apply(edit(store, doc), actor="a")


def test_zero_residual_is_reported_and_unbound_conversion_is_not_a_task(tmp_path):
    store, _ = example(tmp_path)
    doc = store.contract()["write"]["document_schema"]["examples"][1]
    spec = doc["calculations"]["plan"]["spec"]
    spec["nodes"]["control"]["op"] = "4"
    spec["nodes"]["factor"] = {"op": "1", "conversion": "units"}
    spec["nodes"]["checked"]["op"] = "total * factor"
    store.apply(edit(store, doc), actor="a")
    report = store.calculation_gaps(**store.head(), view="business:review")
    assert report["summary"]["open_hooks"] == 4
    (check,) = _by_hook(report)["plan", "explain"]["effects"]
    assert check["residual"]["value"] == 0
    assert "factor" not in json.dumps(report)
