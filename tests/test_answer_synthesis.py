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


def test_each_evidence_item_names_its_document_so_several_can_be_combined_or_told_apart(world):
    for name, text in (("예산안.docx", "2024년 교육혁신 사업 예산은 1,200원이다."),
                       ("결산서.docx", "2024년 교육혁신 사업 결산은 1,150원이다.")):
        world.upload(docx_bytes(text), name=name)
        world.run()
    world.llm.analysis = {"goals": [goal("교육혁신 사업 예산과 결산", terms="교육혁신 사업")]}
    ask(world, "교육혁신 사업 예산과 결산을 요약해 줘")
    payload = next(user for kind, user in world.llm.calls if kind == "answer_generation")
    documents = {item["document"] for item in payload["evidence"]}
    assert documents == {"예산안.docx", "결산서.docx"}


# --- a document's name says which source, it is no claim about what the source holds ---------------------------------


NAMES = ["2024_예산안.docx", "예산안_2024.docx", "예산안.docx", "2023결산 2024예산.docx"]
HOLDS = "2024년 교육혁신 사업 예산은 1,200원이다."


def _two_documents(world, name):
    from indexer.contract.common import DocumentId  # noqa: F401

    world.upload(docx_bytes(HOLDS), name=name)
    world.run()
    world.upload(docx_bytes("2024년 교육혁신 사업 결산은 1,150원이다."), name="결산서.docx")
    world.run()
    world.llm.analysis = {"goals": [goal("교육혁신 사업 예산과 결산", terms="교육혁신 사업")]}


@pytest.mark.parametrize("name", NAMES)
def test_a_sentence_naming_its_source_is_not_judged_by_the_digits_of_the_name(world, name):
    from tests.support.agent import stored_answer

    _two_documents(world, name)

    def answer(user):
        if "claims" in user:  # the entailment call of the same task
            return "\n".join(f"{claim['id']}: entailed" for claim in user["claims"])
        mine = next(item for item in user["evidence"] if item["document"] == name)
        return f"{name}는 교육혁신 사업 예산이 1,200원이라고 한다.[{mine['n']}]"

    world.llm.answer = answer
    run = ask(world, "교육혁신 사업 예산을 알려 줘")
    stored = stored_answer(world, run.run_id)
    assert any(name in claim["text"] and claim["support"] == "supported" for claim in stored["claims"])


@pytest.mark.parametrize("name", NAMES)
def test_a_sentence_naming_a_document_it_does_not_cite_is_not_kept(world, name):
    from tests.support.agent import stored_answer

    _two_documents(world, name)

    def answer(user):
        if "claims" in user:
            return "\n".join(f"{claim['id']}: entailed" for claim in user["claims"])
        mine = next(item for item in user["evidence"] if item["document"] == name)
        return f"결산서.docx는 교육혁신 사업 예산이 1,200원이라고 한다.[{mine['n']}]"  # named B, cited A

    world.llm.answer = answer
    run = ask(world, "교육혁신 사업 예산을 알려 줘")
    stored = stored_answer(world, run.run_id)
    assert not [claim for claim in stored["claims"] if "결산서.docx" in claim["text"]]


def test_the_entailment_judge_is_told_which_document_each_evidence_is_from(world):
    _two_documents(world, "예산안.docx")
    ask(world, "교육혁신 사업 예산을 알려 줘")
    claims_calls = [user for kind, user in world.llm.calls if kind == "answer_generation" and "claims" in user]
    for call in claims_calls:
        assert all(item.get("document") for item in call["evidence"])
