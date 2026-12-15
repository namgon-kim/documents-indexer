"""How the answer is asked to be written (issue #71): the question answered directly, the evidence of several documents
combined by topic, one synthesized summary unless the question asks for documents one by one, only the range the
evidence covers — in the first generation and in the revision alike, with each evidence item naming its document."""
import pytest
from indexer.agent import answer as answer_module
from indexer.agent.answer import REVISE, RULES, SYSTEM

from tests.support.agent import agent_world, ask, goal
from tests.support.contract_suite import implementations
from tests.support.ingestion import docx_bytes

world = implementations(memory=lambda request: agent_world(request, "memory"),
                        postgres=lambda request: agent_world(request, "postgres"))

# what each written rule is about, by words only the rule uses
PRINCIPLES = {
    "the question first": "main point first",
    "shape follows the question": "Do not force a fixed template",
    "combined by topic": "combined by topic",
    "common said once": "once, citing every document",
    "differences kept apart": "Set apart the differences",
    "sources named only by the marker": "named only by its marker",
    "no source number or count as digits": "a count of documents as digits",
    "several items may be combined by a conclusion": "items a conclusion combines",
    "one synthesized summary": "one synthesized summary",
    "per document only when asked": "only when the question",
    "overviews are material": "not text to list",
    "only the covered range": "documents or parts you were given none for",
    "no uncitable range sentence": "without a citation to describe what range",
    "one fact per sentence with citations": "one fact per sentence",
    "no computed numbers": "never compute or estimate",
    "Markdown where it helps, never forced": "never force a format",
    "formatting is no exemption from citation": "Formatting never exempts",
    "nothing fetched or opened": "No links, images or HTML",
}


@pytest.mark.parametrize("prompt", [SYSTEM, REVISE], ids=["generation", "revision"])
@pytest.mark.parametrize("principle", PRINCIPLES)
def test_every_principle_is_written_into_the_generation_and_the_revision(prompt, principle):
    # the revision is a call of its own: it carries the rules, it does not refer to an earlier turn
    assert PRINCIPLES[principle] in prompt


def test_the_two_prompts_share_one_text_of_the_rules_and_keep_their_task_marker_first():
    assert RULES in SYSTEM and RULES in REVISE
    assert SYSTEM.startswith("[answer_generation]") and REVISE.startswith("[answer_revision]")
    assert answer_module.SYSTEM is SYSTEM  # what the runtime sends is this text


def test_evidence_items_tell_which_are_from_one_document_by_a_letter_never_by_the_name(world):
    for name, text in (("2024_예산안.docx", "2024년 교육혁신 사업 예산은 1,200원이다."),
                       ("결산서.docx", "2024년 교육혁신 사업 결산은 1,150원이다.")):
        world.upload(docx_bytes(text), name=name)
        world.run()
    world.llm.analysis = {"goals": [goal("교육혁신 사업 예산과 결산", terms="교육혁신 사업")]}
    ask(world, "교육혁신 사업 예산과 결산을 요약해 줘")
    payload = next(user for kind, user in world.llm.calls if kind == "answer_generation" and "evidence" in user
                   and "claims" not in user)
    assert {item["document"] for item in payload["evidence"]} == {"A", "B"}  # two documents, no name, no digit
    assert "예산안" not in str(payload) and "결산서.docx" not in str(payload)


def test_letters_run_on_without_a_digit_or_a_repeat():
    from indexer.agent.answer import _letter

    labels = [_letter(index) for index in range(60)]
    assert labels[:3] == ["A", "B", "C"] and labels[25:28] == ["Z", "AA", "AB"]
    assert len(set(labels)) == 60 and not any(char.isdigit() for label in labels for char in label)


# --- a synthesized answer goes through the claim verification and is returned ---------------------------------------


def _policy_documents(world):
    for name, text in (("지원규정.docx", "지원 대상은 전체 임직원이다."), ("예외규정.docx", "지원 대상에서 계약직을 제외한다.")):
        world.upload(docx_bytes(text), name=name)
        world.run()
    world.llm.analysis = {"goals": [goal("지원 대상", terms="지원 대상")]}


def _judge(needs):
    """An entailment judge that reads what it is given: a claim is entailed only when the evidence cited for it holds
    every text the claim rests on (`needs`: claim text → texts; a claim not listed rests on its own words)."""
    def judge(user):
        texts = {item["ref"]: item["text"] for item in user["evidence"]}
        lines = []
        for claim in user["claims"]:
            cited = " ".join(texts[ref] for ref in claim["evidence"])
            held = all(text in cited for text in needs.get(claim["claim"].strip(), [claim["claim"].strip()]))
            lines.append(f"{claim['id']}: {'entailed' if held else 'not_entailed'}")
        return "\n".join(lines)

    return judge


EVERYONE, EXCLUDED = "지원 대상은 전체 임직원이다.", "지원 대상에서 계약직을 제외한다."
CONCLUSION = "한 문서는 전체 임직원을, 다른 문서는 계약직 제외를 정해 두 문서의 지원 대상 범위가 서로 다르다."
NEEDS = {CONCLUSION: [EVERYONE, EXCLUDED]}


def _number_of(user, text):
    [number] = [item["n"] for item in user["evidence"] if text in item["text"]]
    return number


def _cited_texts(stored, claim):
    by_number = {citation["number"]: citation["evidence_ref"]["excerpt"] for citation in stored["citations"]}
    return [by_number[number] for number in claim["citation_numbers"]]


def _answered(world, question, write):
    from tests.support.agent import stored_answer

    _policy_documents(world)
    judge = _judge(NEEDS)
    world.llm.answer = lambda user: judge(user) if "claims" in user else write(user)
    return stored_answer(world, ask(world, question).run_id)


def test_a_conclusion_combining_two_documents_is_verified_and_returned(world):
    stored = _answered(world, "두 문서의 지원 대상을 비교해 줘",
                       lambda user: f"{CONCLUSION}[{_number_of(user, EVERYONE)}][{_number_of(user, EXCLUDED)}]")
    [claim] = [claim for claim in stored["claims"] if "범위가 서로 다르다" in claim["text"]]
    cited = " ".join(_cited_texts(stored, claim))
    assert claim["support"] == "supported" and EVERYONE in cited and EXCLUDED in cited  # both documents combined
    assert "범위가 서로 다르다" in stored["body"] and len(stored["citations"]) == 2


def test_a_conclusion_citing_only_one_of_its_two_grounds_is_not_returned(world):
    stored = _answered(world, "두 문서의 지원 대상을 비교해 줘",
                       lambda user: f"{CONCLUSION}[{_number_of(user, EVERYONE)}]")
    assert "범위가 서로 다르다" not in stored["body"] and stored["claims"] == []


def test_an_answer_given_document_by_document_keeps_each_paragraph_with_its_own_citation(world):
    stored = _answered(world, "문서별로 지원 대상을 알려 줘", lambda user: (
        f"{EVERYONE}[{_number_of(user, EVERYONE)}]\n{EXCLUDED}[{_number_of(user, EXCLUDED)}]"))
    assert len(stored["claims"]) == 2
    for claim in stored["claims"]:
        [cited] = _cited_texts(stored, claim)
        assert claim["support"] == "supported" and claim["text"].split("[")[0] in cited


def test_paragraphs_with_their_citations_swapped_are_not_returned(world):
    stored = _answered(world, "문서별로 지원 대상을 알려 줘", lambda user: (
        f"{EVERYONE}[{_number_of(user, EXCLUDED)}]\n{EXCLUDED}[{_number_of(user, EVERYONE)}]"))
    assert stored["claims"] == [] and EVERYONE not in stored["body"]


def test_the_judge_is_told_which_documents_the_cited_evidence_is_from(world):
    _answered(world, "두 문서의 지원 대상을 비교해 줘",
              lambda user: f"{CONCLUSION}[{_number_of(user, EVERYONE)}][{_number_of(user, EXCLUDED)}]")
    [judged] = [user for kind, user in world.llm.calls if kind == "answer_entailment"]
    assert {item["document"] for item in judged["evidence"]} == {"A", "B"}
    assert "예외규정.docx" not in str(judged)


def test_requirements_worded_alike_are_told_apart_by_their_conditions(world):
    _policy_documents(world)
    world.llm.analysis = {"goals": [
        goal("지원 대상", ref=ref, terms="지원 대상",
             conditions=[{"kind": "document", "value": value, "origin": "user_explicit"}])
        for ref, value in (("g1", "지원규정"), ("g2", "예외규정"))]}
    ask(world, "지원규정의 지원 대상과 예외규정의 지원 대상을 알려 줘")
    payload = next(user for kind, user in world.llm.calls if kind == "answer_generation" and "evidence" in user
                   and "claims" not in user)
    linked = {condition for item in payload["evidence"] for entry in item["for"] for condition in entry["conditions"]}
    assert linked == {"지원규정", "예외규정"}


def test_each_evidence_item_says_which_requirement_of_the_question_it_was_judged_for(world):
    _policy_documents(world)
    ask(world, "지원 대상을 알려 줘")
    payload = next(user for kind, user in world.llm.calls if kind == "answer_generation" and "evidence" in user
                   and "claims" not in user)
    assert all(item.get("for") for item in payload["evidence"])  # linked to the question's own targets


def test_the_judge_reads_each_evidence_item_as_the_answer_was_written_from_it(world):
    _policy_documents(world)
    world.llm.analysis = {"goals": [
        goal(statement, ref=ref, terms=statement) for ref, statement in (("g1", "전체 임직원"), ("g2", "계약직 제외"))]}
    world.llm.answer = lambda user: _judge(NEEDS)(user) if "claims" in user else (
        f"{CONCLUSION}[{_number_of(user, EVERYONE)}][{_number_of(user, EXCLUDED)}]")
    ask(world, "전체 임직원 대상과 계약직 제외를 비교해 줘")
    written = next(user for kind, user in world.llm.calls if kind == "answer_generation" and "claims" not in user)
    judged = next(user for kind, user in world.llm.calls if kind == "answer_entailment")
    own = {"n", "ref", "document"}  # the numbering and the letters are each call's own
    read = {item["text"]: {key: value for key, value in item.items() if key not in own} for item in written["evidence"]}
    assert len({str(item["for"]) for item in written["evidence"]}) > 1  # the items bear on different targets
    for item in judged["evidence"]:
        assert {key: value for key, value in item.items() if key not in own} == read[item["text"]]
