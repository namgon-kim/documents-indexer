// What a question's run did and how far its answer was checked, in the user's words. The run reports check types,
// coverage states and stop reasons as codes; these functions turn them into sentences (no server call, no model).
import type { Answer, Completeness, CoverageGapReason, CoverageReport } from "./api";

const quoted = (terms: string[] | undefined) => terms?.length ? terms.map(term => `‘${term}’`).join(", ") : "";

// The final consonant of the last Hangul syllable of a text (0 when none, 8 for ㄹ), to pick a particle.
function finalConsonant(text: string): number {
  const last = [...text.replace(/[’'"\s]+$/, "")].pop() ?? "";
  const code = last.charCodeAt(0) - 0xac00;
  return code >= 0 && code < 11172 ? code % 28 : 0;
}
const withRo = (text: string) => text + (finalConsonant(text) && finalConsonant(text) !== 8 ? "으로" : "로");
const withIga = (text: string) => text + (finalConsonant(text) ? "이" : "가");

// One check in the present ("…하는 중") and the past ("…했어요").
const PHRASES: Record<string, (terms: string) => [string, string]> = {
  scope_resolution: () => ["질문할 문서 범위를 정하는 중", "질문할 문서 범위를 정했어요"],
  ranked_search: terms => terms ? [`${withRo(terms)} 관련 부분을 찾는 중`, `${withRo(terms)} 관련 부분을 찾았어요`]
    : ["관련 부분을 찾는 중", "관련 부분을 찾았어요"],
  target_identification: () => ["질문에 맞는 표를 찾는 중", "질문에 맞는 표를 찾았어요"],
  exact_match_scan: terms => [`${withIga(terms || "이름")} 나오는 곳을 빠짐없이 훑는 중`, `${withIga(terms || "이름")} 나오는 곳을 빠짐없이 훑었어요`],
  entity_occurrence_scan: () => ["언급된 곳을 빠짐없이 훑는 중", "언급된 곳을 빠짐없이 훑었어요"],
  structured_query: () => ["표 데이터를 조회하는 중", "표 데이터를 조회했어요"],
  range_scan: () => ["정한 범위를 처음부터 끝까지 읽는 중", "정한 범위를 처음부터 끝까지 읽었어요"],
  content_read: () => ["원문을 직접 읽는 중", "원문을 직접 읽었어요"],
  relation_lookup: () => ["관련 항목을 이어서 확인하는 중", "관련 항목을 이어서 확인했어요"],
  calculation: () => ["근거 값으로 계산하는 중", "근거 값으로 계산했어요"],
  candidate_judgment: () => ["찾은 내용이 질문에 맞는지 판단하는 중", "찾은 내용이 질문에 맞는지 판단했어요"],
  overview_read: () => ["문서 개요와 구역 요약으로 구성을 살펴보는 중", "문서 개요와 구역 요약으로 구성을 살펴봤어요"],
};
// Internal steps and tools, for events that name no check.
const OTHER: Record<string, [string, string]> = {
  scope_resolution: PHRASES.scope_resolution(""),
  state_judgment: ["확인한 내용을 정리하는 중", "확인한 내용을 정리했어요"],
  model_judgment: ["찾은 내용이 질문에 맞는지 판단하는 중", "찾은 내용이 질문에 맞는지 판단했어요"],
  search: ["관련 부분을 찾는 중", "관련 부분을 찾았어요"], read: ["찾은 부분을 자세히 읽는 중", "찾은 부분을 자세히 읽었어요"],
  query: ["표 데이터를 조회하는 중", "표 데이터를 조회했어요"], calculate: ["근거 값으로 계산하는 중", "근거 값으로 계산했어요"],
  lookup_entity: ["관련 항목을 찾는 중", "관련 항목을 찾았어요"], get_relations: ["관련 항목을 이어서 확인하는 중", "관련 항목을 이어서 확인했어요"],
};

function phrase(checkType: string, terms?: string[]): [string, string] | undefined {
  return PHRASES[checkType]?.(quoted(terms));
}

export interface ActionEvent { tool?: string; status?: string; internal_kind?: string; check_types?: string[]; terms?: string[] }

// The latest step of a running question as one line ("‘보고서 목적’(으)로 관련 부분을 찾는 중").
export function actionLine(event: ActionEvent): string {
  const checkType = event.check_types?.find(type => PHRASES[type]);
  const [present, past] = (checkType && phrase(checkType, event.terms))
    ?? OTHER[event.internal_kind ?? ""] ?? OTHER[event.tool ?? ""] ?? ["확인하는 중", "확인했어요"];
  if (event.status === "succeeded") return past;
  if (event.status === "failed") return present.replace(/는 중$/, "지 못해 다른 방법을 찾는 중");
  if (event.status === "cancelled") return "검색을 멈췄어요";
  return present;
}

// Checks that look at every part of their range; a ranked search only looks at the parts it ranks highest.
const WHOLE_RANGE = new Set(["exact_match_scan", "entity_occurrence_scan", "structured_query", "range_scan"]);

const GAP_WORDS: Partial<Record<CoverageGapReason, string>> = {
  unprocessed: "처리되지 않은 부분", deferred: "처리가 미뤄진 부분", failed: "처리에 실패한 부분", degraded_property: "품질이 낮은 부분",
  not_classified: "분류되지 않은 부분", not_published: "아직 검색에 반영되지 않은 문서", attachment_pending: "처리 중인 첨부",
  index_pending: "색인 반영을 기다리는 부분", method_incomplete: "끝나지 않은 확인", method_failed: "실패한 확인",
  capability_missing: "처리 기능이 없는 부분", limit_exhausted: "실행 한도", ambiguous_scope: "모호한 범위",
};
const because = (value: Completeness) => {
  const reasons = [...new Set(value.reasons.map(reason => GAP_WORDS[reason]).filter(Boolean))];
  return reasons.length ? ` (${reasons.join(", ")})` : "";
};

// The coverage gaps of one requirement, one sentence per kind of gap; empty when everything was checked.
export function coverageGaps(coverage: CoverageReport["coverage"]): string[] {
  const lines: string[] = [];
  const say = (value: Completeness, partial: string, unknown: string) => {
    if (value.state === "partial") lines.push(partial + because(value));
    else if (value.state === "unknown") lines.push(unknown + because(value));
  };
  say(coverage.scope, "질문 범위의 일부 문서를 확인하지 못했어요", "질문 범위를 모두 확인했는지 알 수 없어요");
  say(coverage.source_processing, "일부 문서는 처리가 끝나지 않아 확인하지 못했어요", "문서 처리가 끝났는지 알 수 없어요");
  say(coverage.execution, "확인 작업을 끝까지 마치지 못했어요", "확인 작업을 마쳤는지 알 수 없어요");
  return lines;
}

const STOP_NOTES: Record<string, string> = {
  no_executable_action: "더 해 볼 확인 방법이 없어 여기서 멈췄어요.",
  no_progress: "더 찾아도 새 근거가 나오지 않아 멈췄어요.",
  cycle_detected: "같은 확인이 되풀이되어 멈췄어요.",
  limit_exhausted: "정해진 실행 한도를 다 써서 멈췄어요. 범위를 좁혀 다시 물어보세요.",
  cancelled: "검색을 중단했어요.",
  internal_error: "처리 중 오류가 나서 멈췄어요. 잠시 뒤 다시 물어보세요.",
};
// Why the run stopped, only when it is worth telling (stopping after judging every goal is the normal end).
export function stopNote(reason: string | null | undefined): string {
  return reason && reason !== "goals_resolved" ? STOP_NOTES[reason] ?? "" : "";
}

export interface AnswerBasis {
  headline: string;
  tone: "complete" | "search" | "partial" | "unknown";
  badge: string;
  steps: string[];
  documents: string[];
  notes: string[];
}

// The basis of a finished answer: what was checked, how, and what was left out.
export function answerBasis(answer: Answer, documentName: (id: string) => string): AnswerBasis {
  const reports = answer.coverage ?? [];
  const documents = [...new Set(reports.flatMap(report => report.checked_ranges.map(range => range.document_id)))];
  const cited = answer.citations.length;
  const checks = reports.flatMap(report => report.checks);
  const seen = new Set<string>();
  const steps = checks.flatMap(check => {
    const words = phrase(check.check_type, check.terms);
    if (!words || check.state === "substituted") return [];  // replaced by a substitute check, told by its own step
    const line = check.state === "completed" ? words[1] : words[0].replace(/는 중$/, "다가 마치지 못했어요");
    if (seen.has(line)) return [];
    seen.add(line);
    return [line];
  });
  const gaps = reports.flatMap(report => coverageGaps(report.coverage));
  const unconfirmed = reports.reduce((sum, report) => sum + report.unconfirmed.length, 0);
  // The overview path counts only when the sources it pointed at were read and the answer cites something.
  const overview = checks.some(check => check.check_type === "overview_read" && check.state === "completed")
    && checks.some(check => check.check_type === "content_read" && check.state === "completed") && cited > 0;
  const searchOnly = !overview && checks.some(check => check.check_type === "ranked_search")
    && !checks.some(check => WHOLE_RANGE.has(check.check_type));
  const notes = [...new Set(gaps)];
  if (unconfirmed) notes.push(`확인하지 못한 곳이 ${unconfirmed}곳 있어요.`);
  if (reports.some(report => report.not_found_in_checked_range)) notes.push("확인한 범위 안에서는 질문에 맞는 내용을 찾지 못했어요.");
  if (searchOnly && !gaps.length) notes.push("검색에서 가장 관련 높은 부분만 읽었어요. 문서 전체를 처음부터 끝까지 확인하지는 않았어요.");
  if (overview && !gaps.length) notes.push("문서 개요와 구역 요약으로 구성을 파악하고, 요약이 가리키는 원문을 직접 읽어 근거로 썼어요. 요약 문장은 근거로 쓰지 않았어요.");
  const stop = stopNote(answer.stop_reason);
  if (stop) notes.push(stop);

  const scope = documents.length ? `문서 ${documents.length}개` : "문서";
  const headline = !reports.length ? "어디까지 확인했는지 정보가 없어요"
    : answer.answer_status === "not_found" ? `${scope}를 확인했지만 맞는 내용을 찾지 못했어요`
      : cited ? `${scope}에서 근거 ${cited}개를 찾아 답했어요` : `${scope}를 확인했어요`;
  const tone: AnswerBasis["tone"] = !reports.length ? "unknown" : gaps.length || unconfirmed ? "partial"
    : searchOnly || overview ? "search" : "complete";
  const badge = overview && tone === "search" ? "개요와 구역별 원문 확인"
    : { complete: "범위 전체 확인", search: "검색한 부분만 확인", partial: "일부만 확인", unknown: "확인 범위 모름" }[tone];
  return { headline, tone, badge, steps, documents: documents.map(documentName), notes };
}
