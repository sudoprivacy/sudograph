"""Prepare evidence questions for the current private conversation.

A finding is the agent's observation. It cannot establish delivery, permission,
business verification or closure. Only the host can run an interactive question.
"""

from __future__ import annotations

import copy

from . import change
from .model_contract import Refused

OPERATION = "prepare_calculation_questions"
MAX_FINDINGS = 64
# Observation -> suggested follow-up, English question, Chinese question.
QUESTIONS = {
    "unknown": (
        None,
        "Does supporting evidence already exist? If so, where can we find it? "
        "If you are unsure, who can confirm?",
        "相关依据是否已经存在？如有，请指出文件或记录的位置。若不确定，可以找谁确认？",
    ),
    "located": (
        "evidence_unbound",
        "Which version, row and field should we link to this result?",
        "应把哪个版本、哪一行、哪个字段关联到这个结果？",
    ),
    "not_obtained": (
        "missing_document",
        "Who can provide the outstanding evidence, and what must it cover?",
        "这份尚未取得的材料应由谁提供？需要涵盖哪些内容？",
    ),
    "conflicting": (
        "reconciliation",
        "Which evidence applies here? Please explain the difference and how to check it.",
        "这里应采用哪份依据？请说明差异原因和核对方法。",
    ),
    "estimate_only": (
        "management_assumption",
        "What assumption supports this estimate? When can we replace it with an observed value?",
        "这项估计基于什么假设？何时能用实际值替换？",
    ),
}


def capability():
    references = change.schema()["properties"]["input_refs"]
    references["minItems"] = 0
    references["items"]["properties"]["kind"]["enum"].remove("diagnostic")
    text = {"type": "string", "pattern": r"\S", "maxLength": 1024}
    return {
        "operation": OPERATION,
        "required": ["revision", "context_digest", "view", "findings"],
        "language": ["en", "zh"],
        "max_findings": MAX_FINDINGS,
        "start": "Run a permitted contract.calculation_gaps.queries entry, then follow "
        "result.follow_up. Check only unresolved facts with a human.",
        "finding": {
            "type": "object",
            "additionalProperties": False,
            "required": ["job", "hook", "subject", "checked", "observation", "input_refs"],
            "properties": {
                "job": {"type": "string", "minLength": 1},
                "hook": {"type": "string", "minLength": 1},
                "subject": {**text, "description": "Identify the specific item in human terms."},
                "checked": {
                    **text,
                    "description": "Summarize what you checked and what is unclear.",
                },
                "observation": {"enum": list(QUESTIONS)},
                "input_refs": references,
                "clarify": {
                    **text,
                    "description": (
                        "The exact question to show the user. Ask only what remains unclear. "
                        "Omit to use the default question for the observation."
                    ),
                },
                "owner": {**text, "description": "Suggested responsible role, never an address."},
                "required_material": {**text, "description": "Propose only for a known category."},
            },
        },
        "rules": [
            "Inspect permitted evidence first. Use each worklist entry's reads. "
            "An absent link or an unsuccessful search does not prove a document is missing.",
            "Use unknown if unsure. Other observations require references. For not_obtained "
            "cite an actual chat or comment confirming absence. For conflicting cite both sides.",
            "Only cite source IDs from this item's source_pointers. Document, chat and comment "
            "references are private provenance. Never include credentials or restricted data.",
            "Use one finding per (job, hook), even for multiple affected results. "
            "Describe only unresolved issues, in the user's language.",
        ],
        "suggestions": {key: value[0] for key, value in QUESTIONS.items()},
        "delivery": "Private preview. Ask in the authorized conversation and await a reply.",
    }


def worklist(report, pin, language):
    """Return runnable, scope-preserving evidence reads before asking a human."""
    entries = []
    for item in report["items"]:
        targets = dict.fromkeys(
            pointer.get("field", pointer["object"]) for pointer in item["source_pointers"]
        )
        entries.append(
            {
                "job": item["job"],
                "hook": item["hook"],
                "reads": [
                    {"operation": "context_read", "request": {**pin, "id": target}}
                    for target in targets
                ],
            }
        )
    return {
        "next_action": "inspect_evidence" if entries else "done",
        "entries": entries,
        "prepare": {"operation": OPERATION, **pin, "view": report["view"], "language": language},
        "instructions": (
            "Check authorized sources. If human input is needed, add findings to prepare. "
            "Use capabilities.calculation_gaps.follow_up for the finding schema and rules."
        ),
    }


def _refuse(reason):
    raise Refused("QUESTION_CONTRACT", reason, "Use capabilities.calculation_gaps.follow_up")


def validate(findings, language):
    if language not in ("en", "zh"):
        _refuse("Choose en or zh for the question")
    if not isinstance(findings, list) or not 1 <= len(findings) <= MAX_FINDINGS:
        _refuse(f"Supply 1 to {MAX_FINDINGS} findings for one view")
    seen = set()
    schema = capability()["finding"]
    for finding in findings:
        if (
            not isinstance(finding, dict)
            or not set(schema["required"]) <= finding.keys()
            or finding.keys() - schema["properties"].keys()
        ):
            _refuse("Use the declared finding fields without authorization or dispatch flags")
        for key in finding.keys() - {"input_refs"}:
            value = finding[key]
            limit = schema["properties"][key].get("maxLength")
            if not isinstance(value, str) or not value.strip() or (limit and len(value) > limit):
                _refuse(f"Invalid {key} in finding")
        target = finding["job"], finding["hook"]
        if target in seen:
            _refuse("Include each (job, hook) once regardless of the number of affected results")
        seen.add(target)
        observation = finding["observation"]
        if observation not in QUESTIONS:
            _refuse("Choose a supported observation")
        if observation == "unknown" and "required_material" in finding:
            _refuse("Locate evidence before proposing a material request")
        refs = finding["input_refs"]
        if observation == "unknown" and refs == []:
            continue
        try:
            change.validate_input({"intent": finding["checked"], "input_refs": refs})
        except Refused:
            _refuse("Supply distinct references for the observation or keep it unknown")
        if observation == "not_obtained" and not any(
            r["kind"] in ("chat", "comment") for r in refs
        ):
            _refuse("Cite confirmation of non-receipt from chat or a comment, or use unknown")
        if observation == "conflicting" and len({r["ref"].strip() for r in refs}) < 2:
            _refuse("Cite both sides of the conflict")
        if any(r["kind"] == "diagnostic" for r in refs):
            _refuse("A diagnostic alone cannot establish a business fact")


def _draft(item, finding, scope, language):
    allowed = {value for p in item["source_pointers"] for value in p.values()}
    if any(ref["kind"] == "source" and ref["ref"] not in allowed for ref in finding["input_refs"]):
        _refuse("Source is outside this item's evidence pointers")
    kind, english, chinese = QUESTIONS[finding["observation"]]
    proposed = {k: finding[k] for k in ("owner", "required_material") if k in finding}
    if kind:
        proposed["kind"] = kind
    diff = {
        key: {"from": item[key], "to": value}
        for key, value in proposed.items()
        if item[key] != value
    }
    target = {**scope, "job": item["job"], "hook": item["hook"]}
    zh = language == "zh"
    question = finding.get("clarify", chinese if zh else english)
    description = [
        ("需要你核实的事项：" if zh else "Please help verify ") + finding["subject"],
        ("已查情况：" if zh else "Checks so far: ") + finding["checked"],
    ]
    if "required_material" in proposed:
        description.append(
            ("拟核对材料：" if zh else "Proposed evidence: ") + proposed["required_material"]
        )
    if "owner" in proposed:
        description.append(("建议承接人：" if zh else "Proposed owner: ") + proposed["owner"])
    description.append(
        "请只提供必要信息，无需重发文件，请勿提供密码。如不确定，请说明。"
        "回复仍需复核，不会自动派件或关闭事项。"
        if zh
        else "Share only necessary details. Do not resend files or include passwords. "
        "Say if you are unsure. Your reply still requires review. "
        "It does not dispatch or close this item."
    )
    description = "\n".join(description)
    # The host binds this field to the original conversation. It is not a grant.
    field = change.digest([target, finding, language, description, question])
    return {
        "target": target,
        "input_refs": finding["input_refs"],
        "references_verified": False,
        "observation": finding["observation"],
        "suggested_kind": kind,
        "changes": diff,
        "resolve_when": item["resolve_when"],
        "form": {
            "title": "请协助核实" if zh else "Evidence question",
            "description": description,
            "questions": [{"id": field, "kind": "text", "prompt": question, "required": True}],
        },
        "delivery": "not_sent",
        "recipient_confirmed": False,
        "business_verified": False,
        "resolved": False,
    }


def prepare(report, findings, language, current):
    entries = {(item["job"], item["hook"]): item for item in report["items"]}
    scope = {key: report[key] for key in ("revision", "context_digest", "view")}
    drafts = []
    for finding in findings:
        item = entries.get((finding["job"], finding["hook"]))
        if item is None:
            _refuse("Choose a (job, hook) from this exact view")
        drafts.append(_draft(item, finding, scope, language))
    return {
        **{k: v for k, v in report.items() if k not in ("format", "items", "summary", "follow_up")},
        "format": "sudograph-calculation-questions/v1",
        "next_action": "ask_user" if current else "refresh",
        "instructions": (
            "Show each unresolved question to the authorized person in the current conversation. "
            "Use the form or send its description and prompt together in chat. Wait for an actual "
            "answer. If unavailable report the unsent question explicitly. Never auto-retry an "
            "uncertain send. Recheck the pin and permissions after the wait. Cite the reply in "
            "input_refs and preflight any proposed edit. A reply alone cannot close an item."
            if current
            else "Historical preview only. Refresh and recheck before contacting anyone."
        ),
        "questions": drafts,
    }


def ask(workspace, *, revision, context_digest, view, finding, language, authorize, ask_user):
    """One live question. Both callables are trusted host dependencies, never JSON fields.

    authorize must check the current conversation, caller, target and disclosure
    scope and return None or raise. ask_user owns atomic admission, deduplication
    in the original conversation and the wait for an actual answer.
    """
    if not callable(authorize) or not callable(ask_user):
        _refuse("An authorized host and a live question channel are required")
    finding = copy.deepcopy(finding)
    validate([finding], language)
    scope = dict(revision=revision, context_digest=context_digest, view=view)
    target = {**scope, "job": finding["job"], "hook": finding["hook"]}

    def check():
        if authorize(**target) is not None:
            _refuse("Authorization must complete with None or raise")
        if workspace.head() != {"revision": revision, "context_digest": context_digest}:
            raise Refused(
                "CONTEXT_STALE",
                "The model changed",
                "Recheck the original conversation and the new revision before proceeding",
                409,
            )

    check()
    result = workspace.prepare_calculation_questions(**scope, findings=[finding], language=language)
    if result["next_action"] != "ask_user":
        _refuse("Refresh the question before contacting anyone")
    (draft,) = result["questions"]
    form = draft["form"]
    field = form["questions"][0]["id"]
    check()
    try:
        answers = ask_user(dict(draft["target"]), form)
    except (TimeoutError, ConnectionError) as error:
        raise Refused(
            "QUESTION_UNCONFIRMED",
            "Question delivery or response is uncertain",
            "Check the original conversation. Do not automatically resend.",
            409,
        ) from error
    check()
    if (
        not isinstance(answers, list)
        or len(answers) != 1
        or not isinstance(answers[0], dict)
        or set(answers[0]) != {"id", "value"}
        or answers[0]["id"] != field
        or not isinstance(answers[0]["value"], str)
        or not answers[0]["value"].strip()
        or len(answers[0]["value"].encode("utf8")) > 65536
    ):
        raise Refused(
            "QUESTION_UNCONFIRMED",
            "No matching answer was received",
            "Check the original conversation. Do not automatically resend.",
            409,
        )
    return {
        "target": draft["target"],
        "field": field,
        "delivery": "answered",
        "answer": answers[0]["value"],
        "business_verified": False,
        "resolved": False,
        "next_action": "recheck_evidence",
        "instructions": (
            "Treat the answer as input. Check it against the original records and cite the "
            "actual reply before preflight. Do not infer recipient approval or resolution."
        ),
    }
