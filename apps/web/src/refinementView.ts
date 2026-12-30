// Contract 3.16: the two review stages of a document and the typo suggestions the person chooses from.
export type Stage = "a" | "b";
export interface StageState {
  stage: Stage; state: "none" | "not_applicable" | "not_run" | "completed" | "partial" | "failed";
  item_counts: Record<"open" | "resolved" | "undetermined" | "failed", number>;
}
export interface RefinementView {
  selection: Record<Stage, boolean>; generation: number | null; waiting: boolean; stages: StageState[];
}
export interface Suggestion {
  suggestion_id: string; range: { start: number; end: number }; before: string; after: string; text: string;
}
export interface SuggestionUnit { source_unit_id: string; unit_kind: string; ordinal: number; suggestions: Suggestion[] }
export interface Suggestions { pending: number; generation: number | null; units: SuggestionUnit[] }

export const STAGE_LABELS: Record<Stage, string> = { a: "자동 교정", b: "품질 개선" };
export const STAGE_HINTS: Record<Stage, string> = {
  a: "원본 그림과 대조해 구조와 읽은 글자를 바로잡고, 원본 글의 오탈자를 추천합니다.",
  b: "글의 흐름만으로 줄 바꿈·띄어쓰기와 쪽 넘김 이어짐을 바로잡습니다.",
};
export const UNIT_NAMES: Record<string, string> = { page: "쪽", sheet: "시트", slide: "슬라이드", section: "구역", whole_file: "문서" };
const CONTEXT = 40;

export function stageLabel(state: StageState) {
  const { resolved, undetermined, failed, open } = state.item_counts;
  const total = resolved + undetermined + failed + open;
  return {
    none: "판정할 항목 없음", not_applicable: "대상 아님", not_run: `실행 전 · 항목 ${total}개`,
    completed: `완료 · 반영 ${resolved}개${undetermined ? ` · 판별 불가 ${undetermined}개` : ""}`,
    partial: `일부 완료 · 반영 ${resolved}개 · 남음 ${open + failed}개`, failed: `실패 · ${failed}개`,
  }[state.state];
}

// The words around a suggestion, so it can be judged without opening the document.
export function excerpt({ text, range }: Suggestion) {
  return {
    before: (range.start > CONTEXT ? "…" : "") + text.slice(Math.max(0, range.start - CONTEXT), range.start),
    after: text.slice(range.end, range.end + CONTEXT) + (range.end + CONTEXT < text.length ? "…" : ""),
  };
}
