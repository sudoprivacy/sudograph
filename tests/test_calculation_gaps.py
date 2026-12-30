"""Black-box authoring and disclosure tests for the private follow-up checklist."""

from __future__ import annotations

import json
import subprocess
import sys
from hashlib import sha256

import pytest
from jsonschema import Draft202012Validator
from test_calculation_publication import _discontinuous_archive, edit, example

from compiler import business, calculation, calculation_lineage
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
    assert report["summary"] == {
        "open_hooks": 3,
        "unassigned": 3,
        "unclassified": 3,
        "missing_material": 3,
        "needs_details": 3,
        "dispatch_ready": 0,
        "distinct_actions": 3,
        "reused_actions": 0,
        "items_with_reused_action": 0,
        "items_with_reused_fallback": 0,
        "by_kind": {"unspecified": 3},
    }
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
    batch = store.calculation_gaps_batch(**pin, views=["business:public"])
    assert not batch["publication_authorized"] and not batch["lineage_preserved"]
    assert batch["lineage_breaks"] == audit["lineage_breaks"]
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
    with pytest.raises(Refused) as caught:
        store.calculation_gaps_batch(**pin, views=["business:public"])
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
    with pytest.raises(Refused) as caught:
        store.calculation_gaps_batch(**store.head(), views=["business:public"])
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
    with pytest.raises(Denied):
        gateway.execute(
            "reader", "selected", "calculation_gaps_batch", **pin, views=[config["view"]]
        )
    with pytest.raises(Refused):
        gateway.execute("reader", "main", "calculation_gaps_batch", **pin, views=[config["view"]])
    with pytest.raises(Refused):
        gateway.execute("reader", "main", "page", **pin, id="calculation_gaps_batch")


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


def test_dispatch_blockers_and_repeated_instructions_are_view_local(tmp_path):
    store, _ = example(tmp_path)
    doc = store.contract()["write"]["document_schema"]["examples"][1]
    hooks = doc["calculations"]["plan"]["spec"]["hooks"]
    for key in ("confirm", "obtain"):
        hooks[key].pop("follow_up")
        hooks[key]["resolve_when"] = "Verify count" if key == "confirm" else "VERIFY   Count "
    hooks["bind"]["owner"] = None
    for key in ("explain", "bind"):
        hooks[key]["follow_up"]["required_material"] = "Count sheet"

    request = edit(store, doc)
    preview = store.preflight(request=request, actor="a", view="business:review")
    store.apply(request, actor="a")
    pin = store.head()
    result = store.calculation_gaps_batch(
        **pin, views=["business:review", "business:forecast", "business:unknown"]
    )
    review, forecast, unknown = result["reports"]
    assert (
        review["summary"]
        == preview["gap_summary"]
        == {
            "open_hooks": 4,
            "dispatch_ready": 1,
            "needs_details": 3,
            "unassigned": 1,
            "unclassified": 2,
            "missing_material": 2,
            "by_kind": {"unspecified": 2, "evidence_unbound": 1, "reconciliation": 1},
            "distinct_actions": 2,
            "reused_actions": 2,
            "items_with_reused_action": 4,
            "items_with_reused_fallback": 2,
        }
    )
    items = _by_hook(review)
    assert items["plan", "obtain"]["next_action"] == "VERIFY   Count "
    assert items["plan", "obtain"]["owner"] == "Coordinator"
    assert items["plan", "obtain"]["readiness"] == {
        "ready": False,
        "blockers": ["unclassified", "missing_material"],
        "action_source": "resolve_when",
        "action_uses": 2,
    }
    assert items["plan", "bind"]["readiness"]["blockers"] == ["unassigned"]
    assert items["plan", "explain"]["readiness"] == {
        "ready": True,
        "blockers": [],
        "action_source": "required_material",
        "action_uses": 2,
    }
    for small in (forecast, unknown):
        assert small["summary"]["reused_actions"] == 0
        assert small["items"][0]["readiness"]["action_uses"] == 1
        assert small["summary"]["items_with_reused_fallback"] == 0


def test_batch_verifies_once_and_cannot_borrow_another_views_control(tmp_path, monkeypatch):
    store, _ = example(tmp_path)
    doc = store.contract()["write"]["document_schema"]["examples"][1]
    doc["definitions"]["restricted"] = {
        **doc["definitions"]["comparison"],
        "label": "Restricted comparison",
        "concept": "Restricted comparison",
        "calculation_refs": [{"job": "plan", "node": "checked"}],
    }
    doc["views"]["restricted"] = {"label": "Scoped", "definitions": ["restricted"]}
    store.apply(edit(store, doc), actor="a")
    pin = store.head()
    doc["calculations"]["plan"]["spec"]["hooks"]["confirm"]["owner"] = "Later owner"
    store.apply(edit(store, doc, "newer"), actor="a")
    head = store.head()
    assert head != pin
    views = ["business:restricted", "business:review", "business:comparison"]
    singles = [store.calculation_gaps(**pin, view=view) for view in views]
    calls = []
    replay, graph = store._replay, calculation_lineage.graph

    def count_graph(overlay):
        calls.append("graph")
        return graph(overlay)

    def count_replay(db, settings, revision, *, audit):
        assert db.in_transaction and db.execute("PRAGMA query_only").fetchone()[0]
        calls.append((revision, audit))
        result = replay(db, settings, revision, audit=audit)
        # Count traversals after historical compilation has finished.
        patch.setattr(calculation_lineage, "graph", count_graph)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(store, "_replay", count_replay)
        batch = store.calculation_gaps_batch(**pin, views=views)
    assert calls == [(pin["revision"], True), "graph"]
    assert batch["format"] == "sudograph-calculation-gaps-batch/v1"
    assert batch["publication_authorized"] is False and batch["revisions_checked"] == 2
    assert [report["view"] for report in batch["reports"]] == views
    assert "Later owner" not in json.dumps(batch)
    evidence = {key: value for key, value in batch.items() if key not in {"format", "reports"}}
    assert [{**evidence, **report} for report in batch["reports"]] == singles
    restricted, review, comparison = batch["reports"]
    assert _by_hook(restricted)["plan", "explain"]["effects"][0]["residual"] == {"withheld": True}
    assert "Control sheet reference" not in json.dumps(restricted)
    assert _by_hook(comparison)["plan", "explain"]["effects"][0]["residual"]["value"] == -1
    assert review["summary"]["dispatch_ready"] == 4
    assert review["summary"]["needs_details"] == 0
    assert store.head() == head


def test_agent_discovers_batch_and_mixed_or_invalid_requests_never_return_partial_data(tmp_path):
    store, _ = example(tmp_path)
    doc = store.contract()["write"]["document_schema"]["examples"][1]
    store.apply(edit(store, doc), actor="a")
    guide = _call(store, {"operation": "contract"})["result"]["calculation_gaps"]
    caps = _call(store, {"operation": "capabilities"})["result"]["calculation_gaps"]
    spec = caps["batch"]
    assert spec == guide["batch"]
    assert set(caps["readiness"]["blockers"]) == {"unassigned", "unclassified", "missing_material"}
    queries = guide["queries"][:2]
    views = [q["view"] for q in queries]
    Draft202012Validator(spec["views"]).validate(views)
    pin = {k: queries[0][k] for k in ("revision", "context_digest")}
    query = {"operation": spec["operation"], **pin, "views": views}
    result = _call(store, query)["result"]
    assert [report["view"] for report in result["reports"]] == views
    read = {**pin, "id": spec["context_read_id"], "views": views}
    assert _call(store, {"operation": "context_read", "request": read})["result"] == result
    for extra in ({"records": True}, {"view": views[0]}, {"authorized": True}, {"selection": {}}):
        with pytest.raises(Refused) as caught:
            store.context_read({**read, **extra})
        assert caught.value.code == "READ_CONTRACT"
    for extra in (
        {"views": [views[0], "business:absent"]},
        {"view": views[0]},
        {"context_digest": "wrong"},
        {"revision": "unknown"},
        {"context_digest": ""},
        {"authorized": True},
    ):
        reply = _call(store, {**query, **extra})
        assert not reply["ok"] and "result" not in reply and "reports" not in json.dumps(reply)


def test_batch_rejects_malformed_or_unbounded_scopes_before_replay(tmp_path, monkeypatch):
    store, _ = example(tmp_path)
    pin = store.head()
    monkeypatch.setattr(store, "_replay", lambda *a, **kw: pytest.fail("unexpected replay"))
    one = "business:public"
    limit = store.capabilities()["calculation_gaps"]["batch"]["views"]["maxItems"]
    for invalid in (
        None,
        one,
        {},
        [],
        [one, one],
        [one, None],
        [one, {}],
        ["business: "],
        ["public"],
        ["*"],
        [f"business:view{i}" for i in range(limit + 1)],
    ):
        with pytest.raises(Refused):
            store.calculation_gaps_batch(**pin, views=invalid)
    with pytest.raises(Refused) as caught:
        store.calculation_gaps_batch(**{**pin, "revision": None}, views=[one])
    assert caught.value.code == "PUBLICATION_PIN"
