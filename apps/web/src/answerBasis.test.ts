// What a question's run did, said in the user's words (the run gives codes).
import "./testBrowser";
import assert from "node:assert/strict";
import { test } from "node:test";
import { actionLine, answerBasis, coverageGaps, stopNote } from "./answerBasis";
import type { Answer, CoverageReport } from "./api";

const complete = { state: "complete" as const, reasons: [] };
const report = (change: Partial<CoverageReport>): CoverageReport => ({
  requirement_id: "R1", coverage: { scope: complete, source_processing: complete, execution: complete },
  checked_ranges: [{ document_id: "d1" }], unconfirmed: [], not_found_in_checked_range: false,
  checks: [{ check_type: "scope_resolution", state: "completed", terms: [] },
    { check_type: "ranked_search", state: "completed", terms: ["보고서 목적"] },
    { check_type: "candidate_judgment", state: "completed", terms: [] }], ...change,
});
const answer = (change: Partial<Answer>): Answer => ({
  run_id: "r1", answer_status: "answered", body: "", citations: [{} as never, {} as never], claims: [], goals: [],
  coverage: [report({})], clarifications: [], stop_reason: "goals_resolved", ...change,
});

test("a progress event reads as what is being done, not the tool and its status", () => {
  assert.equal(actionLine({ tool: "search", status: "running", check_types: ["ranked_search"], terms: ["보고서 목적"] }),
    "‘보고서 목적’으로 관련 부분을 찾는 중");
  assert.equal(actionLine({ tool: "search", status: "succeeded", check_types: ["ranked_search"], terms: ["예산서"] }),
    "‘예산서’로 관련 부분을 찾았어요");
  assert.equal(actionLine({ tool: "internal", status: "running", internal_kind: "scope_resolution", check_types: ["scope_resolution"] }),
    "질문할 문서 범위를 정하는 중");
  assert.equal(actionLine({ tool: "read", status: "failed" }), "찾은 부분을 자세히 읽지 못해 다른 방법을 찾는 중");
  // An older event without check types still reads in words.
  assert.equal(actionLine({ tool: "search", status: "succeeded" }), "관련 부분을 찾았어요");
  assert.doesNotMatch(actionLine({ tool: "query", status: "succeeded" }), /succeeded|query/);
});

test("an answer found by search alone says it read only the top parts", () => {
  const basis = answerBasis(answer({}), () => "보고서.md");
  assert.equal(basis.headline, "문서 1개에서 근거 2개를 찾아 답했어요");
  assert.equal(basis.tone, "search");
  assert.deepEqual(basis.steps, ["질문할 문서 범위를 정했어요", "‘보고서 목적’으로 관련 부분을 찾았어요", "찾은 내용이 질문에 맞는지 판단했어요"]);
  assert.deepEqual(basis.documents, ["보고서.md"]);
  assert.match(basis.notes.join(" "), /문서 전체를 처음부터 끝까지 확인하지는 않았어요/);
});

test("a whole-range check makes the basis complete; gaps and stops are told in words", () => {
  const whole = report({ checks: [{ check_type: "range_scan", state: "completed", terms: [] }] });
  assert.equal(answerBasis(answer({ coverage: [whole] }), id => id).tone, "complete");
  const partial = report({ coverage: { scope: complete, execution: complete,
    source_processing: { state: "partial", reasons: ["index_pending"] } } });
  const basis = answerBasis(answer({ coverage: [partial], stop_reason: "limit_exhausted" }), id => id);
  assert.equal(basis.tone, "partial");
  assert.ok(basis.notes.includes("일부 문서는 처리가 끝나지 않아 확인하지 못했어요 (색인 반영을 기다리는 부분)"));
  assert.match(basis.notes.join(" "), /실행 한도를 다 써서 멈췄어요/);
  assert.equal(answerBasis(answer({ answer_status: "not_found", citations: [] }), id => id).headline,
    "문서 1개를 확인했지만 맞는 내용을 찾지 못했어요");
});

test("an answer that read the overview first says the evidence came from each part", () => {
  const read = report({ checks: [{ check_type: "overview_read", state: "completed", terms: [] },
    { check_type: "ranked_search", state: "completed", terms: ["문서 주요 내용"] },
    { check_type: "ranked_search", state: "completed", terms: ["문서 주요 내용"] }] });
  const basis = answerBasis(answer({ coverage: [read] }), id => id);
  assert.equal(basis.badge, "개요와 구역별 원문 확인");
  assert.equal(basis.steps[0], "문서 개요와 구역 요약으로 구성을 살펴봤어요");
  assert.match(basis.notes.join(" "), /개요 문장은 근거로 쓰지 않았어요/);
  assert.doesNotMatch(basis.notes.join(" "), /가장 관련 높은 부분만/);
  // An overview with no search inside sections, or an answer citing nothing, does not claim the per-section path.
  const alone = report({ checks: [{ check_type: "overview_read", state: "completed", terms: [] },
    { check_type: "ranked_search", state: "completed", terms: ["문서"] }] });
  assert.equal(answerBasis(answer({ coverage: [alone] }), id => id).badge, "검색한 부분만 확인");
  assert.equal(answerBasis(answer({ coverage: [read], citations: [] }), id => id).badge, "검색한 부분만 확인");
});

test("a substituted check is not told as unfinished", () => {
  const replaced = report({ checks: [{ check_type: "exact_match_scan", state: "substituted", terms: ["A-1"] },
    { check_type: "range_scan", state: "completed", terms: [] }] });
  assert.deepEqual(answerBasis(answer({ coverage: [replaced] }), id => id).steps, ["정한 범위를 처음부터 끝까지 읽었어요"]);
});

test("only an unusual stop is told; full coverage gives no gap lines", () => {
  assert.equal(stopNote("goals_resolved"), "");
  assert.equal(stopNote("no_progress"), "더 찾아도 새 근거가 나오지 않아 멈췄어요.");
  assert.deepEqual(coverageGaps(report({}).coverage), []);
});
