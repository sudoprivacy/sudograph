"""A fresh agent can discover evidence reads and ask without gaining dispatch rights."""

from __future__ import annotations

import json
from hashlib import sha256

import pytest
from jsonschema import Draft202012Validator
from test_calculation_gaps import _call
from test_calculation_publication import edit, example

from compiler import calculation_questions
from compiler.model_contract import Refused


def _finding(**fields):
    return {
        "job": "plan",
        "hook": "question",
        "subject": "December service",
        "checked": "The January invoice covers several orders. No confirmation is linked.",
        "observation": "unknown",
        "input_refs": [],
        **fields,
    }


def _workspace(tmp_path):
    store, doc = example(tmp_path)
    store.apply(edit(store, doc), actor="author")
    return store, doc


def _request(store, **fields):
    return {
        **store.head(),
        "view": "business:public",
        "findings": [_finding()],
        **fields,
    }


def test_fresh_agent_follows_returned_actions_and_prepares_a_visible_question(tmp_path):
    store, _ = _workspace(tmp_path)
    before = sha256(store.path.read_bytes()).digest()
    caps = _call(store, {"operation": "capabilities"})["result"]
    guide = caps["calculation_gaps"]["follow_up"]
    contract = _call(store, {"operation": "contract"})["result"]
    assert guide == contract["calculation_gaps"]["follow_up"]
    (query,) = contract["calculation_gaps"]["queries"]
    report = _call(store, query)["result"]
    work = report["follow_up"]
    assert work["next_action"] == "inspect_evidence"
    assert work["prepare"]["operation"] == guide["operation"]
    assert work["prepare"]["view"] == query["view"]
    entries = {(x["job"], x["hook"]): x for x in work["entries"]}
    assert len(entries) == len(work["entries"]) == report["summary"]["open_hooks"] == 2
    assert not entries["plan", "question"]["reads"]
    reads = entries["detail", "missing"]["reads"]
    assert len(reads) == 2
    for read in reads:
        assert all(read["request"][key] == query[key] for key in ("revision", "context_digest"))
        assert _call(store, read)["ok"]
    finding = _finding(
        subject="十二月服务",
        checked="只查到次年一月的合并发票，尚未找到服务确认记录。",
        clarify="哪条开票分项对应这笔服务？",
    )
    Draft202012Validator(guide["finding"]).validate(finding)
    request = {**work["prepare"], "language": "zh", "findings": [finding]}
    result = _call(store, request)["result"]
    assert result["next_action"] == "ask_user"
    assert not result["publication_authorized"]
    (draft,) = result["questions"]
    assert draft["target"] == {
        **store.head(),
        "view": query["view"],
        "job": "plan",
        "hook": "question",
    }
    assert draft["suggested_kind"] is None and draft["changes"] == {}
    assert draft["delivery"] == "not_sent"
    assert (
        not draft["recipient_confirmed"]
        and not draft["business_verified"]
        and not draft["resolved"]
    )
    form = draft["form"]
    assert finding["subject"] in form["description"] and finding["checked"] in form["description"]
    (field,) = form["questions"]
    assert field["required"] and field["kind"] == "text"
    assert field["prompt"] == finding["clarify"]
    fallback = {k: v for k, v in finding.items() if k != "clarify"}
    default = _call(store, {**request, "findings": [fallback]})["result"]
    assert "是否已经存在" in default["questions"][0]["form"]["questions"][0]["prompt"]
    assert "private-message" not in json.dumps(form)
    for extra in ({"recipient": "someone"}, {"sent": True}, {"approve": True}, {"ask_user": True}):
        assert not _call(store, {**request, **extra})["ok"]
    assert before == sha256(store.path.read_bytes()).digest()


@pytest.mark.parametrize(
    ("observation", "refs", "kind", "hint"),
    [
        ("located", [("document", "record-v2#row-5")], "evidence_unbound", "row and field"),
        ("not_obtained", [("comment", "reply-1")], "missing_document", "Who can provide"),
        (
            "conflicting",
            [("document", "first"), ("document", "second")],
            "reconciliation",
            "difference",
        ),
        ("estimate_only", [("chat", "forecast-basis")], "management_assumption", "estimate"),
    ],
)
def test_suggestions_preserve_evidence_and_show_the_diff(tmp_path, observation, refs, kind, hint):
    store, _ = _workspace(tmp_path)
    finding = _finding(
        observation=observation,
        input_refs=[{"kind": k, "ref": v} for k, v in refs],
        owner="Review team",
        required_material="Signed service acceptance",
    )
    response = store.prepare_calculation_questions(**_request(store, findings=[finding]))
    (proposal,) = response["questions"]
    assert proposal["input_refs"] == finding["input_refs"]
    assert proposal["suggested_kind"] == kind
    assert proposal["changes"] == {
        "kind": {"from": "unspecified", "to": kind},
        "owner": {"from": None, "to": finding["owner"]},
        "required_material": {"from": None, "to": finding["required_material"]},
    }
    assert hint in proposal["form"]["questions"][0]["prompt"]
    focused = {**finding, "clarify": "Which team should verify this entry?"}
    revised = store.prepare_calculation_questions(**_request(store, findings=[focused]))
    (question,) = revised["questions"]
    assert question["form"]["questions"][0]["prompt"] == focused["clarify"]
    assert question["changes"] == proposal["changes"]
    assert proposal["resolve_when"] == "Check the estimate"
    assert proposal["delivery"] == "not_sent" and not proposal["resolved"]


@pytest.mark.parametrize(
    ("language", "specific", "location", "privacy", "review"),
    [
        ("zh", "对应哪条明细？", "哪个版本、哪一行、哪个字段", "无需重发文件", "仍需复核"),
        ("en", "Which line item matches?", "version, row and field", "do not resend", "review"),
    ],
)
def test_located_question_keeps_reminders_separate_from_prompt(
    tmp_path, *, language, specific, location, privacy, review
):
    store, _ = _workspace(tmp_path)
    finding = _finding(
        observation="located",
        checked="The source field is already known. Only the matching line is unclear.",
        input_refs=[{"kind": "document", "ref": "table-v2#row-8"}],
    )

    def prepare(**extra):
        request = _request(store, language=language, findings=[{**finding, **extra}])
        (draft,) = store.prepare_calculation_questions(**request)["questions"]
        assert draft["delivery"] == "not_sent" and not draft["resolved"]
        form = draft["form"]
        (field,) = form["questions"]
        return form["description"], field

    original, default = prepare()
    description, focused = prepare(clarify=specific)
    assert focused["prompt"] == specific
    assert location in default["prompt"]
    assert location not in description
    assert original == description
    assert privacy in description.lower() and review in description.lower()
    assert focused["id"] != default["id"]


def test_one_replay_distinct_hooks_and_no_cross_target_citations(tmp_path, monkeypatch):
    store, doc = _workspace(tmp_path)
    binding = doc["calculations"]["detail"]["bindings"]["Item"]
    source = {"kind": "source", "ref": binding["fields"]["amount"]}
    one = _finding(job="detail", hook="missing", observation="located", input_refs=[source])
    two = _finding()
    original = store._replay
    calls = []

    def replay(*args, **kw):
        calls.append(kw["audit"])
        return original(*args, **kw)

    monkeypatch.setattr(store, "_replay", replay)
    result = store.prepare_calculation_questions(**_request(store, findings=[one, two]))
    assert calls == [True]
    assert len(result["questions"]) == 2
    assert len({x["form"]["questions"][0]["id"] for x in result["questions"]}) == 2
    with pytest.raises(Refused, match="outside"):
        store.prepare_calculation_questions(
            **_request(store, findings=[one, {**two, "input_refs": [source]}])
        )
    with pytest.raises(Refused, match="exact view"):
        store.prepare_calculation_questions(
            **_request(store, findings=[one, _finding(hook="absent")])
        )
    with pytest.raises(Refused) as caught:
        store.prepare_calculation_questions(**_request(store, context_digest="wrong"))
    assert caught.value.code == "CONTEXT_STALE"


def test_invalid_finding_does_not_start_replay(tmp_path, monkeypatch):
    store, _ = example(tmp_path)
    monkeypatch.setattr(store, "_replay", lambda *a, **kw: pytest.fail("unexpected replay"))
    ref = {"kind": "document", "ref": "file"}
    for findings in (
        [],
        None,
        [_finding(), _finding()],
        [_finding(owner="  ")],
        [_finding(input_refs=[ref, ref])],
        [_finding(observation="located")],
        [_finding(observation="not_obtained", input_refs=[ref])],
        [_finding(observation="conflicting", input_refs=[ref, {"kind": "chat", "ref": "file "}])],
        [
            _finding(
                observation="estimate_only", input_refs=[{"kind": "diagnostic", "ref": "warning"}]
            )
        ],
        [_finding(observation="resolved")],
        [_finding(required_material="Ask for another copy")],
        [_finding(checked=" ")],
        [_finding(clarify="  ")],
        [_finding(recipient="third-party")],
        [_finding(business_verified=True)],
        [_finding(delivery="answered")],
        [_finding(hook=str(i)) for i in range(65)],
    ):
        with pytest.raises(Refused) as caught:
            store.prepare_calculation_questions(**_request(store, findings=findings))
        assert caught.value.code == "QUESTION_CONTRACT"


def _ask(store, ask_user, authorize, **extra):
    return calculation_questions.ask(
        store,
        **{
            **store.head(),
            "view": "business:public",
            "finding": _finding(),
            "language": "en",
            "authorize": authorize,
            "ask_user": ask_user,
            **extra,
        },
    )


def test_interactive_answer_is_bound_to_the_question_and_never_closes_it(tmp_path):
    store, _ = _workspace(tmp_path)
    target = {**store.head(), "view": "business:public", "job": "plan", "hook": "question"}
    events = []

    def require(**scope):
        assert scope == target
        events.append("check")

    def display(scope, form):
        assert scope == target
        assert "December service" in form["description"]
        (field,) = form["questions"]
        events.append("question")
        return [{"id": field["id"], "value": "The original is at sheet 1, row 5."}]

    answer = _ask(store, display, require)
    assert events == ["check", "check", "question", "check"]
    assert answer["target"] == target and answer["delivery"] == "answered"
    assert answer["answer"] == "The original is at sheet 1, row 5."
    assert not answer["resolved"] and not answer["business_verified"]
    assert answer["next_action"] == "recheck_evidence"
    assert (
        store.calculation_gaps(**store.head(), view=target["view"])["summary"]["dispatch_ready"]
        == 0
    )


@pytest.mark.parametrize("when", [1, 2, 3])
def test_revocation_blocks_display_or_answer_and_never_retries(tmp_path, when):
    store, _ = _workspace(tmp_path)
    checks = []
    displayed = []

    def require(**target):
        checks.append(target)
        if len(checks) == when:
            raise PermissionError("revoked")

    def display(target, form):
        displayed.append(target)
        return [{"id": form["questions"][0]["id"], "value": "Private answer"}]

    with pytest.raises(PermissionError, match="revoked"):
        _ask(store, display, require)
    assert len(displayed) == int(when == 3)


def test_stale_or_unmatched_answers_and_absent_channel_fail_closed(tmp_path):
    store, doc = _workspace(tmp_path)
    original = store.head()
    calls = []

    def display(target, form):
        calls.append(target)
        return [{"id": "other", "value": "Not this question"}]

    def permit(**scope):
        return None

    for missing in ({"authorize": None}, {"ask_user": None}, {"authorize": lambda **scope: True}):
        with pytest.raises(Refused):
            _ask(store, **{"ask_user": display, "authorize": permit, **missing})
    assert not calls
    with pytest.raises(Refused) as caught:
        _ask(store, display, permit)
    assert caught.value.code == "QUESTION_UNCONFIRMED" and len(calls) == 1

    def update_while_waiting(target, form):
        calls.append(target)
        doc["calculations"]["plan"]["spec"]["hooks"]["question"]["owner"] = "Changed owner"
        store.apply(edit(store, doc, "newer"), actor="author")
        return [{"id": form["questions"][0]["id"], "value": "Reply on older version"}]

    with pytest.raises(Refused) as caught:
        _ask(store, update_while_waiting, permit)
    assert caught.value.code == "CONTEXT_STALE"
    assert (
        store.prepare_calculation_questions(**_request(store, **original))["next_action"]
        == "refresh"
    )
    with pytest.raises(Refused) as caught:
        _ask(store, display, permit, **original)
    assert caught.value.code == "CONTEXT_STALE" and len(calls) == 2


def test_lost_reply_is_uncertain_and_never_automatically_resent(tmp_path):
    store, _ = _workspace(tmp_path)
    calls = []

    def lose_reply(target, form):
        calls.append(target)
        raise TimeoutError("no receipt")

    with pytest.raises(Refused) as caught:
        _ask(store, lose_reply, lambda **scope: None)
    assert caught.value.code == "QUESTION_UNCONFIRMED"
    assert "Do not automatically resend" in caught.value.recovery
    assert len(calls) == 1


def test_no_question_on_damaged_history_or_with_non_authoring_operations(tmp_path):
    store, _ = _workspace(tmp_path)
    request = _request(store)
    with pytest.raises(Refused):
        store.context_read({**request, "id": "prepare_calculation_questions"})
    with store._db(write=True) as db:
        db.execute("UPDATE revisions SET html=html || ' ' WHERE parent IS NULL")
    with pytest.raises(Refused) as caught:
        _ask(store, lambda *_: pytest.fail("displayed unchecked question"), lambda **scope: None)
    assert caught.value.code == "PUBLICATION_DRIFT"
