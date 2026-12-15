"""The Markdown of an answer (contract 9.1, 9.4, 9.5; issue #72): whatever claims are left out — by verification or
when a stored answer is given again — what stays keeps its structure, its citations and its spans, and nothing of a
left-out claim or a structure around nothing remains. Checked over every subset of the claims of each block and of
every pair of blocks."""
import itertools
from random import Random

import pytest
from indexer.agent import markdown
from indexer.agent.answer import Draft, build_body
from indexer.agent.citation_text import citation_numbers, orphaned_headings, split_units
from indexer.agent.claims import Verified
from indexer.agent.redaction import redact
from indexer.contract.answer import Answer, ClaimSupport
from markdown_it import MarkdownIt

from tests.support.agent import agent_world, ask, goal, stored_answer
from tests.support.contract_suite import implementations
from tests.support.ingestion import docx_bytes
from tests.test_agent_units import evidence_ref

# Each block states `{a}`, `{b}`, `{c}`: a claim each, marked by its own word so that it can be followed.
BLOCKS = {
    "paragraph": "{a} 문장이다.[1] {b} 문장이다.[1]",
    "soft lines": "{a} 문장이다.[1]\n{b} 문장이다.[1]",
    "emphasis": "**{a} 강조다.** [1] *{b} 기울임*이다.[1]",
    "heading": "## {a} 제목[1]\n\n{b} 내용이다.[1]\n\n### {c} 소제목[1]",
    "setext heading": "{a} 제목[1]\n===\n\n{b} 내용이다.[1]",
    "bullets": "- {a} 항목[1]\n- {b} 항목[1]\n- {c} 항목[1]",
    "ordered": "1. {a} 항목[1]\n2. {b} 항목[1]\n3. {c} 항목[1]",
    "tasks": "- [ ] {a} 할 일[1]\n- [x] {b} 한 일[1]",
    "nested": "- {a} 상위[1]\n  - {b} 하위[1]\n    - {c} 손자[1]",
    "item of two sentences": "- {a} 문장이다.[1] {b} 문장이다.[1]\n- {c} 항목[1]",
    "item over two lines": "- {a} 문장이다.[1]\n  {b} 문장이다.[1]\n- {c} 항목[1]",
    "quote": "> {a} 인용이다.[1]\n> {b} 인용이다.[1]",
    "table": "| 구분 | 값 |\n|---|---|\n| {a} | 하나 [1] |\n| {b} | 둘 [1] |",
    "table without outer pipes": "구분 | 값\n---|---\n{a} | 하나 [1]\n{b} | 둘 [1]",
    "table cited after the row": "| 구분 | 값 |\n|---|---|\n| {a} | 하나 |[1]\n| {b} | 둘 | [1]",
    "table cell of two sentences": "| 구분 | 값 |\n|---|---|\n| {a} | 하나다. 둘이다. [1] |\n| {b} | a \\| b [1] |",
    "code": "```bash\n{a} run x[0] `y`\n```\n[1]\n\n{b} 설명이다.[1]",
    "code in a list": "- {a} 절차[1]\n\n  ```\n  {b} run\n\n  again\n  ```\n  [1]\n- {c} 항목[1]",
    "indented code": "{a} 설명이다.[1]\n\n    {b} run x[0]\n\n[1]",
    "indented code in an item": "- {a} 절차[1]\n\n  ```python\n  def f():\n      return 1  # {b}\n  ```\n  [1]\n- {c} 항목[1]",
    "code on the marker line": "- ```bash\n      {a} ls\n  ```\n  [1]\n\n- {b} 항목[1]\n    - {c} 하위[1]",
    "task lists nested": "- [ ] {a} 상위[1]\n  - [ ] {b} 하위[1]\n    - [x] {c} 손자[1]",
    "emphasis around citations": "| **구분 [1]** | 값 |\n|---|---|\n| **({a})**[1]후 | 하나 [1] |\n| {b} | 둘 [1] |\n| **{c}** [1] | 셋 |",
    "emphasis broken by a citation": "## **{a}[1]**\n\n**({b})**[1]후 이다.[1]\n**{c} [1]** 이다.[1]",
    "task box with text": "- [x] {a} 충족[1] \\[ ] {b} 칸이다.[1]",
    "marks inside a line": "{a} 이다.[1] - {b} 이다.[1] # {c} 이다.[1]",
    "number inside a paragraph": "{a} 이다.[1]\n2. {b} 이다.[1] --- {c} 이다.[1]",
    "rule between": "{a} 문장이다.[1]\n\n---\n\n{b} 문장이다.[1]",
}
WORDS = [("가가", "나나", "다다"), ("라라", "마마", "바바")]
_RENDER = MarkdownIt("commonmark").enable("table")


def draft_of(text, kept_words):
    """A draft whose claims are supported exactly when their word is kept."""
    draft = Draft({1: "E1"}, markdown.normalize(text))
    draft.units = split_units(draft.body)
    every = {word for words in WORDS for word in words}
    for unit in draft.units:
        if unit.formatting:
            continue
        [word] = [word for word in every if word in unit.text]  # one claim, one word
        support = ClaimSupport.SUPPORTED if word in kept_words else ClaimSupport.UNSUPPORTED
        draft.verified.append(Verified(unit, support, "G1", [1], ["E1"]))
    return draft


def word_of(text):
    [word] = [word for words in WORDS for word in words if word in text]
    return word


def shape(body):
    """What the screen shows each claim as: its kind, its statement and the containers it is in."""
    lines = body.split("\n")
    tokens = _RENDER.parse(body)
    offsets = list(itertools.accumulate([0] + [len(line) + 1 for line in lines]))

    def line_of(unit):
        return next(index for index in range(len(lines)) if offsets[index] <= unit.start < offsets[index + 1])

    units = [(unit, line_of(unit)) for unit in split_units(body) if not unit.formatting]
    items = [token.map for token in tokens if token.type == "list_item_open"]
    quotes = [token.map for token in tokens if token.type == "blockquote_open"]
    found = {}
    for unit, line in units:
        # the claims of the list items it is nested under: those that own an item holding its line
        above = {word_of(other.text) for other, first in units for start, end in items
                 if start == first and start < line < end}
        inside = sum(start <= line < end for start, end in quotes)
        listed = any(start <= line < end for start, end in items)
        found[word_of(unit.text)] = (unit.kind, unit.level, unit.statement, inside, listed, above)
    return found


def sound(body):
    """No structure around nothing."""
    tokens = _RENDER.parse(body)
    for before, after in itertools.pairwise(tokens):
        assert (before.type, after.type) != ("list_item_open", "list_item_close"), body
        assert (before.type, after.type) != ("blockquote_open", "blockquote_close"), body
        assert (before.type, after.type) != ("tbody_open", "tbody_close"), body
    if any(token.type == "table_open" for token in tokens):
        assert any(token.type == "tbody_open" for token in tokens), body
    assert "\n\n\n" not in body or "```" in body or "    " in body, body
    assert body == body.strip("\n"), repr(body)


def build(first, second=None):
    texts = [block.format(**dict(zip("abc", words, strict=True)))
             for block, words in zip([first, second], WORDS, strict=True) if block is not None]
    return "\n\n".join(texts)


PAIRS = [pytest.param(block, None, id=name) for name, block in BLOCKS.items()] + [
    pytest.param(a, b, id=f"{first} + {second}") for (first, a), (second, b) in itertools.product(BLOCKS.items(), repeat=2)]


@pytest.mark.parametrize("first,second", PAIRS)
def test_every_subset_of_claims_leaves_the_rest_as_it_was(first, second):
    text = build(first, second)
    words = [word for block, group in zip([first, second], WORDS, strict=True) if block is not None
             for key, word in zip("abc", group, strict=True) if "{" + key + "}" in block]
    whole = shape(markdown.normalize(text))
    assert set(whole) == set(words)
    sizes = range(len(words) + 1) if len(words) <= 4 else (0, 1, 2, len(words) - 1, len(words))
    for count in sizes:
        for kept in itertools.combinations(words, count):
            draft = draft_of(text, set(kept))
            body, claims, numbered = build_body(draft)
            if not kept:
                assert body == "" and claims == [] and numbered == []
                continue
            sound(body)
            # what a left-out heading or list item gave its subject to goes with it, and a heading over nothing
            said = {word_of(claim.text) for claim in claims}
            left_out = {unit.index for unit in split_units(markdown.normalize(text))
                        if not unit.formatting and word_of(unit.text) not in kept}
            document = markdown.parse(markdown.normalize(text))
            gone = document.dependents(left_out)
            every = split_units(markdown.normalize(text))
            gone |= orphaned_headings(every, {unit.index for unit in every if not unit.formatting}, gone)
            expected = {word_of(unit.text) for unit in split_units(markdown.normalize(text))
                        if not unit.formatting and unit.index not in gone}
            assert said == expected, (body, said, expected)
            after = shape(body)
            assert set(after) == said, body
            for word in said:
                *stays, listed, above = after[word]
                *was, was_listed, was_above = whole[word]
                assert stays == was, body  # kind, heading level, what it says (code and its indentation) and quotes
                # under the same claims that are still there; in a list, unless every item above it was emptied
                assert above == was_above & said, body
                assert listed == was_listed or was_listed and not above, body
            for claim in claims:
                [span] = claim.body_spans
                assert body[span.start:span.end] == claim.text
            assert all(word not in body for word in set(words) - said), body
            assert [number for number, _ in numbered] == ([1] if citation_numbers(body) else [])


@pytest.mark.parametrize("first,second", PAIRS)
def test_a_stored_answer_given_again_is_the_answer_without_the_restricted_claims(first, second):
    """9.5 cuts the stored body the way the answer was assembled: giving it again with a claim restricted is the body
    that would have been built without that claim."""
    text = build(first, second)
    words = [word for block, group in zip([first, second], WORDS, strict=True) if block is not None
             for key, word in zip("abc", group, strict=True) if "{" + key + "}" in block]
    body, claims, _ = build_body(draft_of(text, set(words)))
    stored = Answer.model_validate({
        "run_id": "r1", "answer_status": "answered", "body": body,
        "claims": [claim.to_contract() for claim in claims],
        "citations": [{"citation_id": "r1:1", "number": 1, "evidence_ref": evidence_ref("d1").to_contract(),
                       "display": {"document_title": None, "location_label": "1쪽"}, "region_image_available": False}],
        "goals": [], "coverage": [], "clarifications": [], "stop_reason": "goals_resolved", "snapshot_id": "s1",
        "completed_at": "2026-01-01T00:00:00Z"})
    for claim in claims:
        view = redact(stored, lambda documents: True, drop={claim.claim_id})
        rest = set(words) - {word_of(claim.text)}
        expected, expected_claims, _ = build_body(draft_of(text, rest))
        if view is None:
            assert not expected_claims or len(claims) == 1, body
            continue
        sound(view.body)
        assert shape(view.body) == shape(expected), (body, view.body)
        for kept in view.claims:
            [span] = kept.body_spans
            assert view.body[span.start:span.end] == kept.text


# --- the answer model's text as a body ------------------------------------------------------------------------


@pytest.mark.parametrize("text,expected", [
    ("[공고](https://a.example/x) 참고.[1]", "공고 (https://a.example/x) 참고.[1]"),
    ("![그림 설명](https://a.example/p.png?q=1) 이다.[1]", "그림 설명 이다.[1]"),
    ("결과다.[1](각주)", "결과다.[1]\\(각주)"),
    ("[공고](<예산 500억 원>) 참고.[1]", "공고 (예산 500억 원) 참고.[1]"),
    ("`[a](b)` 는 코드다.[1]", "`[a](b)` 는 코드다.[1]"),
    ("첫 줄\r\n둘째 줄[1]", "첫 줄\n둘째 줄[1]"),
    # every form of link the parser knows: the label and the address are what is kept, a title is not
    ("[지원 대상은 임직원이다.](https://example.test/hidden (추가 정보)) [1]",
     "지원 대상은 임직원이다. (https://example.test/hidden) [1]"),
    ('[가](https://a.example "숨은 말")[1]', "가 (https://a.example)[1]"),
    ("이다.[1]\n\n[1]: https://a.example", "이다.[1]\n\n[1]\\: https://a.example"),
    ("이다.[1]\n\n[a]: https://a.example '말'", "이다.[1]\n\n\\[a]: https://a.example '말'"),
    ("<https://a.example/x> 참고.[1]", "https://a.example/x 참고.[1]"),
    ("~~취소~~ <b>굵게</b>[1]", "\\~\\~취소\\~\\~ \\<b>굵게\\</b>[1]"),
    ("| 가 | 나 |\n|---|---|\n| 1 | 2 | [1] |", "| 가 | 나 |\n|---|---|\n| 1 | 2 [1] |"),
    ("| 가 | 나 |\n|---|---|\n| 1 | [1] |", "| 가 | 나 |\n|---|---|\n| 1 | [1] |"),
    ("    x = 1\n\n[1]", "```\nx = 1\n```\n[1]"),
])
def test_links_images_and_row_citations_are_written_so_that_what_is_shown_is_what_is_verified(text, expected):
    assert markdown.normalize(text) == expected


def test_brackets_in_code_are_code_not_citations():
    units = split_units("`a[0]` 를 쓴다.[2]\n\n```\nx[1] = y[9]\n```\n[3]")
    assert [citation_numbers(unit.marks) for unit in units] == [[2], [3]]
    assert units[0].claim == "`a[0]` 를 쓴다." and "x[1] = y[9]" in units[1].claim


@pytest.mark.parametrize("text", [
    "지원 대상은 전체 임직원이다.[1]\n[2]: https://a.example/hidden",
    "[1]: https://a.example/hidden\n\n지원 대상은 전체 임직원이다.[1]",
    "| 2024년 예산 1,200원 |\n|---|\n\n지원 대상은 전체 임직원이다.[1]",
])
def test_what_the_screen_would_not_show_or_no_claim_holds_is_not_kept(text):
    draft = Draft({1: "E1"}, markdown.normalize(text))
    draft.units = split_units(draft.body)
    draft.verified = [Verified(unit, ClaimSupport.SUPPORTED if "임직원" in unit.text else ClaimSupport.UNSUPPORTED,
                               "G1", [1], ["E1"]) for unit in draft.units if not unit.formatting]
    body, _, _ = build_body(draft)
    assert body == "지원 대상은 전체 임직원이다.[1]"


# --- through a question run ------------------------------------------------------------------------------------

world = implementations(memory=lambda request: agent_world(request, "memory"),
                        postgres=lambda request: agent_world(request, "postgres"))


def test_a_markdown_answer_is_verified_stored_and_shown_again_with_its_structure(world):
    world.upload(docx_bytes("지원 대상은 전체 임직원이다.", "지원 금액은 100만원이다."), name="규정.docx")
    world.run()
    world.llm.analysis = {"goals": [goal("지원 대상", terms="지원 대상")]}

    def write(user):
        if "claims" in user:
            return "\n".join(f"{claim['id']}: entailed" for claim in user["claims"])
        [n] = [item["n"] for item in user["evidence"] if "전체 임직원" in item["text"]]
        [amount] = [item["n"] for item in user["evidence"] if "100만원" in item["text"]]
        return (f"## 지원 대상[{n}]\n\n- **지원 대상**은 전체 임직원이다.[{n}]\n- 근거가 없는 항목이다.\n\n"
                f"| 구분 | 금액 |\n|---|---|\n| 지원 금액 | 100만원 |[{amount}]\n\n## 근거 없는 제목\n\n내용 없는 절이다.")

    world.llm.answer = write
    run = ask(world, "지원 대상을 알려 줘")
    stored = stored_answer(world, run.run_id)
    assert stored["body"] == ("## 지원 대상[1]\n\n- **지원 대상**은 전체 임직원이다.[1]\n\n"
                              "| 구분 | 금액 |\n|---|---|\n| 지원 금액 | 100만원 [2] |")
    for claim in stored["claims"]:
        [span] = claim["body_spans"]
        assert stored["body"][span["start"]:span["end"]] == claim["text"]
    judged = [claim for kind, user in world.llm.calls if kind == "answer_entailment" for claim in user["claims"]]
    assert [claim["claim"] for claim in judged if claim.get("kind") == "heading"] == ["지원 대상"]


@pytest.mark.parametrize("text", [
    "지원 대상은 임직원이다.[1]\n\n[a]: /u\n\"예산은 999억 원이다.\"",
    "지원 대상은 임직원이다.[1]\n\n[a]:\n999억원예산확정",
    "지원 대상은 임직원이다.[1]\n\n[a]: /u '\n예산은 999억 원이다.\n'",
    "지원 대상은 임직원이다.[1]\n\n[a\nb]: /url-999",
    "지원 대상은 임직원이다.[1]\n\n- [1]: https://a.example/999",
    "지원 대상은 임직원이다.[1]\n\n> [^a]: 999억 원이다.[1]",
    "지원 대상은 임직원이다.[1]\n[a]: /999",
])
def test_nothing_the_screen_would_hide_is_in_a_body(text):
    body = markdown.normalize(text)
    env = {}
    _RENDER.parse(body, env)
    assert not env.get("references"), body
    draft = Draft({1: "E1"}, body)
    draft.units = split_units(body)
    draft.verified = [Verified(unit, ClaimSupport.SUPPORTED if "임직원" in unit.text else ClaimSupport.UNSUPPORTED,
                               "G1", [1], ["E1"]) for unit in draft.units if not unit.formatting]
    assert build_body(draft)[0] == "지원 대상은 임직원이다.[1]"


def test_a_heading_goes_with_its_section_though_questions_follow():
    body = "## 개요[1]\n\n가가 내용이다.[1]\n\n## 나나 절[1]\n\n다다 내용이다.[1]\n\n추가로 확인이 필요합니다.\n\n- 어느 연도인가요?"
    units = split_units(body)
    claimed = {unit.index for unit in units[:4]}
    found = orphaned_headings(units, claimed, {units[3].index})
    assert [unit.text for unit in units if unit.index in found] == ["나나 절[1]"]


@pytest.mark.parametrize("text", [
    "| 항목 | 내용 |\n|---|---|\n| 다다 | 500원 |\n\n[2]\n\n가가 결론이다.[1]",
    "| 구분 | 금액 [2] |\n|---|---|\n| 가가 | 500원 [1] |",
    "가가 결론이다.[1]\n\n---\n\n| 가 |\n|---|\n| 나나 [1] |\n\n[2]",
])
def test_a_citation_no_claim_holds_is_not_kept(text):
    draft = Draft({1: "E1", 2: "E2"}, markdown.normalize(text))
    draft.units = split_units(draft.body)
    draft.verified = [Verified(unit, ClaimSupport.SUPPORTED if "가가" in unit.statement else
                               ClaimSupport.UNSUPPORTED, "G1", [1], ["E1"])
                      for unit in draft.units if not unit.formatting]
    body, claims, numbered = build_body(draft)
    assert numbered == [(1, "E1")] and citation_numbers(body) == [1], body
    [claim] = claims
    assert claim.citation_numbers == [1]


# --- any Markdown --------------------------------------------------------------------------------------------

_INLINE = ["가", "나 ", "다.", " ", " ", "[1]", "[2]", "**", "*", "_", "`", "~~", "#", "-", "+", "=", ">", "|",
           "\\", "(", ")", "<", "&amp;", ":", "!", "[", "]", "2.", "1)", "http://a.b", "[x](u (t))", "![i](u)", "<b>",
           "```", "~~~", "---", ". "]
_STARTS = ["", "", "", "- ", "1. ", "3. ", "  ", "    ", "> ", "# ", "## ", "| ", "```", "- [ ] ", "   - ", "> - ",
           "|---|---|", "[a]: ", "---", "===", ":--", "\t"]


def _any_markdown(random):
    lines = []
    for _ in range(random.randint(1, 8)):
        kind = random.random()
        if kind < .2:
            lines.append("")
        elif kind < .32:
            lines += ["| 가 | 나 |", "|---|---|"] + [f"| {random.choice(['다', '`a|b`', 'x\\|y'])} | 마 [1] |"
                                                   for _ in range(random.randint(0, 2))]
        elif kind < .4:
            indent = random.choice(["", "  ", "> "])
            lines += [indent + "```", indent + "  x[0] " + random.choice(_INLINE), indent + "```"]
        else:
            lines.append(random.choice(_STARTS) + "".join(random.choice(_INLINE)
                                                          for _ in range(random.randint(0, 9))))
    return "\n".join(lines)


def _said(units):
    return [(unit.kind, unit.claim, unit.marks) for unit in units if not unit.formatting]


@pytest.mark.parametrize("start", range(0, 20_000, 2000))
def test_leaving_units_out_never_changes_how_the_rest_is_read(start):
    """The body is written from the tree: whatever the answer model wrote and whatever is left out, what stays is read
    again as the same units with the same words and citations."""
    for seed in range(start, start + 2000):
        random = Random(seed)
        source = _any_markdown(random)
        body = markdown.normalize(source)
        units = split_units(body)
        claims = [unit for unit in units if not unit.formatting]
        for _ in range(3):
            removed = {unit.index for unit in claims if random.random() < .5}
            written, _ = markdown.parse(body).write(removed)
            gone = markdown.parse(body).dependents(removed)
            assert _said(split_units(written)) == _said([unit for unit in units if unit.index not in gone]), (
                source, removed, written)


def test_a_task_box_is_text_that_is_verified_with_its_item():
    [unit] = [unit for unit in split_units(markdown.normalize("- [x] 지원 자격을 충족한다.[1]")) if not unit.formatting]
    assert unit.claim == "[x] 지원 자격을 충족한다." and markdown.normalize("- [x] 가나.[1]") == "- \\[x] 가나.[1]"


@pytest.mark.parametrize("text,expected", [
    ("| **금액 [1]** | 구분 |\n|---|---|\n| 1,000원 | 예산 [2] |", "| 금액 | 구분 |\n|---|---|\n| 1,000원 | 예산 [1] |"),
    ("## **[1]**\n\n내용이다.[2]", "내용이다.[1]"),
])
def test_formatting_that_would_not_read_back_is_written_as_text(text, expected):
    draft = Draft({1: "E1", 2: "E2"}, markdown.normalize(text))
    draft.units = split_units(draft.body)
    draft.verified = [Verified(unit, ClaimSupport.SUPPORTED, "G1", [2], ["E2"])
                      for unit in draft.units if not unit.formatting and "[2]" in unit.marks]
    body = build_body(draft)[0]
    assert body == expected and markdown.normalize(body) == body


# --- code is what it is written as; a subject goes with its heading ----------------------------------------------


def _verify_text(text, evidence_text):
    from indexer.agent.answer import verify_text

    from tests.test_agent_units import ledger_with

    ledger, _, requirement = ledger_with()
    item, _ = ledger.add_evidence(evidence_ref(text=evidence_text), "T1")
    ledger.assess(item.evidence_id, requirement.requirement_id, markdown_stance(), "model")
    return verify_text(text, {1: item.evidence_id}, ledger, set(ledger.evidence)).verified


def markdown_stance():
    from indexer.contract.agent import Stance

    return Stance.SUPPORTS


@pytest.mark.parametrize("claim,evidence,support", [
    # a bracket in code is code: it is not stripped as a citation, so the number in it is a number
    ("`items[999]` 를 쓴다.[1]", "`items` 를 쓴다.", ClaimSupport.UNSUPPORTED),
    ("```\nitems[999]\n```\n[1]", "items", ClaimSupport.UNSUPPORTED),
    # as written: the code of a claim is in the evidence exactly, or it is a question of meaning for the model
    ("```\nfor x in xs:\n    print(x)\n```\n[1]", "for x in xs:\n    print(x)", ClaimSupport.SUPPORTED),
    ("```\nfor x in xs:\nprint(x)\n```\n[1]", "for x in xs:\n    print(x)", ClaimSupport.UNVERIFIABLE),
    # a part of a line is another statement
    ("```\nactive = True\n```\n[1]", "inactive = True", ClaimSupport.UNVERIFIABLE),
    ("```\nenabled = True\n```\n[1]", "# enabled = True", ClaimSupport.UNVERIFIABLE),
    ("```\nprint(result)\n```\n[1]", "    print(result)", ClaimSupport.UNVERIFIABLE),
    ("`enabled = True` 이다.[1]", "# enabled = True 이다.", ClaimSupport.UNVERIFIABLE),
    ("`Items` 를 쓴다.[1]", "`items` 를 쓴다.", ClaimSupport.UNVERIFIABLE),
    ("`items` 를 쓴다.[1]", "`items` 를 쓴다.", ClaimSupport.SUPPORTED),
])
def test_code_is_confirmed_only_as_written(claim, evidence, support):
    [item] = [item for item in _verify_text(claim, evidence) if not item.unit.formatting]
    assert item.support == support


def test_code_that_differs_only_in_indentation_or_case_is_not_the_same_question_for_the_model():
    from indexer.agent.answer import claim_key

    def key(text):
        [item] = [item for item in _verify_text(text, "x") if not item.unit.formatting]
        return claim_key(item)

    assert key("```\nfor x:\n    print(x)\n```\n[1]") != key("```\nfor x:\nprint(x)\n```\n[1]")
    assert key("`Items` 이다.[1]") != key("`items` 이다.[1]")
    assert key("지원  대상이다.[1]") == key("지원 대상이다.[1]") and key("Abc 이다.[1]") == key("ABC 이다.[1]")


SECTIONS = ("## 국내 사업장[1]\n\n가가 연차 15일이다.[1]\n\n## 해외 사업장[1]\n\n나나 연차 20일이다.[1]\n\n"
            "### 다다 하위 절[1]\n\n라라 내용이다.[1]\n\n## 기타[1]\n\n마마 내용이다.[1]")


def test_a_removed_heading_takes_what_is_under_it_so_that_nothing_is_said_about_another_subject():
    draft = Draft({1: "E1"}, markdown.normalize(SECTIONS))
    draft.units = split_units(draft.body)
    draft.verified = [Verified(unit, ClaimSupport.UNSUPPORTED if "해외" in unit.text else ClaimSupport.SUPPORTED,
                               "G1", [1], ["E1"]) for unit in draft.units if not unit.formatting]
    body, claims, _ = build_body(draft)
    assert body == ("## 국내 사업장[1]\n\n가가 연차 15일이다.[1]\n\n## 기타[1]\n\n마마 내용이다.[1]")
    assert len(claims) == 4


def test_a_removed_list_item_takes_the_lists_under_it():
    text = "- 해외 사업장[1]\n  - 나나 연차 20일[1]\n- 국내 사업장[1]\n  - 가가 연차 15일[1]"
    draft = Draft({1: "E1"}, markdown.normalize(text))
    draft.units = split_units(draft.body)
    draft.verified = [Verified(unit, ClaimSupport.UNSUPPORTED if unit.text.startswith("해외") else
                               ClaimSupport.SUPPORTED, "G1", [1], ["E1"]) for unit in draft.units]
    assert build_body(draft)[0] == "- 국내 사업장[1]\n  - 가가 연차 15일[1]"


def test_a_stored_answer_given_again_loses_the_sections_of_a_restricted_heading_too():
    stored_text = markdown.normalize(SECTIONS)
    body, claims, _ = build_body(_everything_supported(stored_text))
    stored = _stored(body, claims)
    heading = next(claim for claim in claims if claim.text.startswith("해외"))
    view = redact(stored, lambda documents: True, drop={heading.claim_id})
    assert view.body == "## 국내 사업장[1]\n\n가가 연차 15일이다.[1]\n\n## 기타[1]\n\n마마 내용이다.[1]"
    assert [claim.text for claim in view.claims] == ["국내 사업장[1]", "가가 연차 15일이다.[1]", "기타[1]",
                                                      "마마 내용이다.[1]"]


def _everything_supported(text):
    draft = Draft({1: "E1"}, markdown.normalize(text))
    draft.units = split_units(draft.body)
    draft.verified = [Verified(unit, ClaimSupport.SUPPORTED, "G1", [1], ["E1"])
                      for unit in draft.units if not unit.formatting]
    return draft


def _stored(body, claims):
    return Answer.model_validate({
        "run_id": "r1", "answer_status": "answered", "body": body,
        "claims": [claim.to_contract() for claim in claims],
        "citations": [{"citation_id": "r1:1", "number": 1, "evidence_ref": evidence_ref("d1").to_contract(),
                       "display": {"document_title": None, "location_label": "1쪽"}, "region_image_available": False}],
        "goals": [], "coverage": [], "clarifications": [], "stop_reason": "goals_resolved", "snapshot_id": "s1",
        "completed_at": "2026-01-01T00:00:00Z"})


@pytest.mark.parametrize("body", [
    "첫째이다.[1] 둘째이다.[2]\n- 어느 것인가요?",  # the questions of an answer were appended without a blank line
    "10~20명이다.[1]\n둘째이다.[2]",
    "항목 a_b이다.[1]\n둘째 *이다.[2]",
    "표는 <b> 이다.[1]\n\n둘째 & 이다.[2]",
])
def test_an_answer_stored_before_is_given_again_without_a_restricted_claim(body):
    first, second = body.index("[1]") + 3, body.index("[2]") + 3
    start = body.rindex("\n", 0, body.index("[2]")) + 1 if "\n" in body[:body.index("[2]")] else body.index("[1]") + 4
    claims = [
        {"claim_id": "K1", "text": body[:first], "goal_id": "G1", "citation_numbers": [1], "support": "supported",
         "dependency_document_ids": ["d1"], "dependency_evidence_ids": ["E1"], "body_spans": [{"start": 0, "end": first}]},
        {"claim_id": "K2", "text": body[start:second], "goal_id": "G1", "citation_numbers": [2], "support": "supported",
         "dependency_document_ids": ["d2"], "dependency_evidence_ids": ["E2"],
         "body_spans": [{"start": start, "end": second}]}]
    stored = Answer.model_validate({
        "run_id": "r1", "answer_status": "answered", "body": body, "claims": claims,
        "citations": [{"citation_id": f"r1:{n}", "number": n, "evidence_ref": evidence_ref(f"d{n}").to_contract(),
                       "display": {"document_title": None, "location_label": "1쪽"}, "region_image_available": False}
                      for n in (1, 2)],
        "goals": [], "coverage": [], "clarifications": [], "stop_reason": "goals_resolved", "snapshot_id": "s1",
        "completed_at": "2026-01-01T00:00:00Z"})
    view = redact(stored, lambda documents: "d1" not in documents)
    assert view is not None and [claim.claim_id for claim in view.claims] == ["K2"]
    assert "[2]" not in view.body and view.body.count("[1]") == 1 and "첫째" not in view.body and "10~20명" not in view.body
    [span] = view.claims[0].body_spans
    assert view.body[span.start:span.end] == view.claims[0].text


def test_table_rows_with_other_column_labels_are_other_questions_for_the_model():
    from indexer.agent.answer import claim_key

    def key(text):
        [item] = [item for item in _verify_text(text, "x") if item.unit.kind == "row"]
        return claim_key(item), item.unit.claim

    first = key("| 외부 전송 | 허용 여부 |\n|---|---|\n| 가능 | 가능 [1] |")
    second = key("| 외부 전송 | 금지 여부 |\n|---|---|\n| 가능 | 가능 [1] |")
    assert first[0] != second[0] and "허용 여부" in first[1] and "금지 여부" in second[1]


def test_a_list_item_whose_table_is_left_out_takes_its_nested_list_and_no_claim_is_kept_without_its_text():
    text = "- 가가 항목[1]\n\n  | 구분 | 값 |\n  |---|---|\n  | 나나 | 하나 [1] |\n\n  - 다다 하위[1]"
    draft = Draft({1: "E1"}, markdown.normalize(text))
    draft.units = split_units(draft.body)
    draft.verified = [Verified(unit, ClaimSupport.UNSUPPORTED if "나나" in unit.statement else ClaimSupport.SUPPORTED,
                               "G1", [1], ["E1"]) for unit in draft.units if not unit.formatting]
    body, claims, _ = build_body(draft)
    for claim in claims:
        [span] = claim.body_spans
        assert body[span.start:span.end] == claim.text
    assert "나나" not in body and all(claim.text in body for claim in claims)
