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


def _entailed(user):
    return "\n".join(f"{claim['id']}: entailed" for claim in user["claims"])


def test_a_conclusion_combining_two_documents_is_verified_and_returned(world):
    from tests.support.agent import stored_answer

    _policy_documents(world)

    def answer(user):
        if "claims" in user:
            return _entailed(user)
        numbers = [item["n"] for item in user["evidence"]]
        cited = "".join(f"[{number}]" for number in numbers)
        return f"한 문서는 전체 임직원을, 다른 문서는 계약직 제외를 정해 두 문서의 지원 대상 범위가 서로 다르다.{cited}"

    world.llm.answer = answer
    run = ask(world, "두 문서의 지원 대상을 비교해 줘")
    stored = stored_answer(world, run.run_id)
    [claim] = [claim for claim in stored["claims"] if "범위가 서로 다르다" in claim["text"]]
    assert claim["support"] == "supported" and sorted(claim["citation_numbers"]) == [1, 2]  # both documents combined
    assert "범위가 서로 다르다" in stored["body"] and len(stored["citations"]) == 2


def test_an_answer_given_document_by_document_keeps_each_paragraph_with_its_own_citation(world):
    from tests.support.agent import stored_answer

    _policy_documents(world)

    def answer(user):
        if "claims" in user:
            return _entailed(user)
        by_letter = {item["document"]: item["n"] for item in user["evidence"]}
        first, second = (by_letter[letter] for letter in sorted(by_letter))
        return f"지원 대상은 전체 임직원이다.[{first}]\n지원 대상에서 계약직을 제외한다.[{second}]"

    world.llm.answer = answer
    run = ask(world, "문서별로 지원 대상을 알려 줘")
    stored = stored_answer(world, run.run_id)
    assert len(stored["claims"]) == 2 and all(claim["support"] == "supported" for claim in stored["claims"])


def test_each_evidence_item_says_which_requirement_of_the_question_it_was_judged_for(world):
    _policy_documents(world)
    ask(world, "지원 대상을 알려 줘")
    payload = next(user for kind, user in world.llm.calls if kind == "answer_generation" and "evidence" in user
                   and "claims" not in user)
    assert all(item.get("for") for item in payload["evidence"])  # linked to the question's own targets
