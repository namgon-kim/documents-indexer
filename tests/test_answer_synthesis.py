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
    "only the covered range": "never write as though documents or parts",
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
