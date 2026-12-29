// Client of the DocumentIndexer API (contract 10). Types follow the contract responses; the request context
// (10.1) is never built here: a trusted front proxy (or, in development, INDEXER_DEV_ACTOR) supplies it.

export type Session = { csrf: string } | { token: string };

export type Phase = "uploaded" | "inspecting" | "assessing_security" | "extracting" | "held_for_review"
  | "basic_published" | "refining" | "completed" | "failed" | "deleting" | "deleted";
export type ApprovalState = "not_evaluated" | "not_required" | "pending" | "approved" | "rejected";
// `skipped`: the disabled assessment mode left the document unassessed (contract 3.13 #51).
export type AssessmentState = "pending" | "running" | "succeeded" | "failed" | "skipped";

export interface RequesterView {
  actor: { user_id: string; role: string };
  permissions: string[];
  collection_ids: string[] | null;
  development: boolean;
}

export type ReprocessState = "waiting" | "running" | "publishing" | "approval_required" | "held_for_review" | "paused"
  | "completed" | "failed" | "cancelled" | "rejected";
// The latest reprocess of a document, apart from the searchable state of its active generation.
export interface ReprocessStatus { state: ReprocessState; job_id: string; updated_at: string }

export interface DocumentStatusView {
  document_id: string;
  file_name: string;
  phase: Phase;
  refinement_progress: number | null;
  searchable: boolean;
  paused: boolean;
  failure: { reason: string; user_action: string } | null;
  assessment_state?: AssessmentState | null;
  approval_state?: ApprovalState | null;
  warnings: string[];
  updated_at: string;
  reprocess?: ReprocessStatus | null;
  extraction?: ExtractionProgress | null;
  // What the extraction of the active generation read with a parser (pages and images, and the images alone).
  reading?: ReadingSummary | null;
  // With `paused`: a running job still finishing its step, or nothing running any more.
  pause_state?: "stopping" | "stopped" | null;
}

// The parser calls of an extraction in progress (counts only: a parser reports nothing inside one call).
export interface ExtractionProgress {
  units: number;
  done: number;
  failed: number;
  waiting: number;
  calling_since: string | null;
  last_progress_at: string | null;
  last_error: string | null;
}

export interface ReadingCounts { units: number; done: number; failed: number; waiting: number; }
export interface ReadingSummary {
  units: ReadingCounts; images: ReadingCounts;
  // Ranges a reprocess of the unprocessed ranges would read, and why it cannot be asked for (null: it can).
  unprocessed: number; reprocess_unavailable: string | null;
  unplaced_pages?: number;
  // The page OCR in force when the extraction was planned and what decided each value, and the image OCR's state.
  page_ocr?: { whole_document: boolean; ocr: string; dpi: number | null; basis: { whole_document: string; ocr: string; dpi: string }; parser: { model: { model_id: string } } | null } | null;
  image_ocr?: { model: { model: { model_id: string } } | null; deferred: number; reason: "no_model" | "external_denied" | null } | null;
}

export interface DocumentAttributes {
  collection_id: string;
  tags: string[];
  access_tags: string[];
  format: string;
  size_bytes: number;
  created_at: string;
  title: string | null;
}

export interface DocumentListItem { status: DocumentStatusView; document?: DocumentAttributes }

export interface Continuation { has_more: boolean; next_cursor: string | null }
export interface Page<T> { items: T[]; continuation: Continuation; total_count: number | null }

export interface Actor { actor_type: "user" | "system"; user_id?: string | null; role?: string | null }

export interface SecurityFinding {
  category: string;
  reason: string;
  source_locations: { source_unit_id: string; page_number?: number | null; sheet_name?: string | null; slide_number?: number | null }[];
  confidence: number | null;
}

export interface SecurityAssessment {
  assessment_id: string;
  trigger: string;
  execution_status: "succeeded" | "failed" | "skipped";
  mode?: SecurityAssessmentMode;
  classification: "general" | "sensitive" | "undetermined" | null;
  findings: SecurityFinding[];
  criteria: { base_version: string; additional_instructions_version: string | null };
  error?: { message: string } | null;
  assessed_at: string;
}

export interface DocumentSecurityState {
  classification: "general" | "sensitive" | "undetermined" | null;
  assessment_state: AssessmentState;
  latest_assessment_id: string | null;
  approval_state: ApprovalState;
  approval_basis_assessment_ids: string[];
  state_version: number;
  updated_at: string;
}

export interface SecurityDecision {
  decision_id: string;
  decision: "approved" | "rejected";
  reason: string;
  decided_by: Actor;
  decided_at: string;
}

export interface SecurityReviewItem {
  document_id: string;
  title: string | null;
  file_name: string;
  owner: Actor | null;
  security: DocumentSecurityState;
  latest_assessment: SecurityAssessment | null;
}

// How documents are assessed (contract 3.13 #51); `content` is reserved and refused by the API.
export type SecurityAssessmentMode = "disabled" | "document" | "content";

export interface SecurityAssessmentSettings {
  base_instructions_version: string;
  additional_instructions: string | null;
  additional_instructions_version: string | null;
  updated_by: Actor | null;
  updated_at: string | null;
  mode: SecurityAssessmentMode;
}

export interface ModelProvider {
  provider_id: string;
  provider_kind: string;
  display_name: string;
  base_url: string;
  credential_ref: string | null;
  data_location: "external" | "local";
  enabled: boolean;
  connection_version: number;
  updated_at: string;
}

export interface ModelAvailability { state: "ready" | "disabled" | "misconfigured"; checked_at: string | null; error?: { message: string } | null }

export interface RegisteredModel {
  model_id: string;
  model_version: number;
  settings_hash: string;
  provider_id: string;
  model_type: string;
  provider_model_name: string;
  display_name: string;
  settings: Record<string, string | number | boolean>;
  capabilities: string[];
  enabled: boolean;
  availability: ModelAvailability;
}

/** The OCR of a page document's page reading (contract 2.4): all pages read with forced OCR, and the DPI it renders at. */
export interface PageOcr { whole_document?: boolean; ocr?: "auto" | "force"; dpi?: number }
export interface TaskModelDefault { task_type: string; model_id: string; fallback_model_ids: string[]; page_ocr?: PageOcr | null; updated_at?: string }
export interface Validation { ok: boolean; error: { message: string } | null }
export interface ModelOption { model_id: string; display_name: string; model_type: string; capabilities: string[] }
export interface ModelOptions { models: ModelOption[]; default_model_id: string | null }

export type RunStatus = "queued" | "running" | "answering" | "completed" | "cancelled" | "failed";
export interface RunView { run_id: string; status: RunStatus; stop_reason: string | null; started_at: string; finished_at: string | null }

export interface SourceLocation {
  document_id: string; source_unit_id: string; unit_kind: string; page_number?: number | null; printed_page_label?: string | null;
  sheet_name?: string | null; a1_range?: string | null; slide_number?: number | null;
}
export interface ElementRange { kind: string; [field: string]: unknown }
export interface ElementRef { document_id: string; generation: number; element_id: string; element_type: string; range?: ElementRange | null }
// A checked range (contract 1.5): an element reference or a source range of a document.
export type CheckedRange = ElementRef | { document_id: string; source_unit_ids?: string[] | null; region_ids?: string[] | null;
  source_locations?: SourceLocation[] | null };
export interface TypedValue { raw: string | null; value: string | number | boolean | null; value_type: string; unit?: string | null;
  formula?: string | null; display_format?: string | null; normalized_text?: string | null }

export interface EvidenceRef {
  kind: "element" | "query_result" | "calculation" | "check_result";
  document_ids: string[];
  excerpt?: string | null;
  element_ref?: ElementRef | null;
  inputs?: EvidenceRef[] | null;
  values?: TypedValue[] | null;
  source_locations: SourceLocation[];
  quality_status: string;
}

export interface Citation {
  citation_id: string;
  number: number;
  evidence_ref: EvidenceRef;
  display: { document_title: string | null; location_label: string };
}

export type CoverageGapReason = "unprocessed" | "deferred" | "failed" | "degraded_property" | "not_classified" | "not_published"
  | "attachment_pending" | "index_pending" | "method_incomplete" | "method_failed" | "capability_missing" | "limit_exhausted"
  | "ambiguous_scope" | "unknown";
export interface Completeness { state: "complete" | "partial" | "unknown"; reasons: CoverageGapReason[]; unconfirmed_ranges?: CheckedRange[] | null }
export interface RequirementCoverage { scope: Completeness; source_processing: Completeness; execution: Completeness }
export interface CoverageReport {
  requirement_id: string;
  coverage: RequirementCoverage;
  checked_ranges: CheckedRange[];
  unconfirmed: { range: CheckedRange; reason: CoverageGapReason }[];
  checks: { check_type: string; state: string; terms: string[] }[];
  not_found_in_checked_range: boolean;
}

export interface Claim {
  claim_id: string; text: string; goal_id: string; citation_numbers: number[]; support: string;
  derived_from?: { run_id: string; tool_call_id: string } | null;
}

export interface Answer {
  run_id: string;
  answer_status: "answered" | "partial" | "not_found" | "ambiguous" | "conflicting" | "out_of_scope" | "indeterminate";
  body: string;
  citations: Citation[];
  claims: Claim[];
  steps?: { goal_id: string; claim_ids: string[] }[] | null;
  goals: { goal_id: string; statement: string; verdict: string; missing: string[] }[];
  coverage: CoverageReport[];
  clarifications: { goal_id: string; question: string; candidates: { label: string }[] }[];
  stop_reason: string;
  completed_at?: string;
}

export interface RunResult { run: RunView; answer: Answer | null }

export class ApiError extends Error {
  constructor(message: string, public status: number, public code?: string) {
    super(message);
  }
}

// The app root as the browser sees it; a proxy may mount the app under a path prefix (server sets <base>).
export const appBase = new URL(".", document.baseURI).pathname;
export function appUrl(path: string) {
  return path.startsWith("/") ? appBase + path.slice(1) : path;
}
// Page name relative to the app root: "", "chat", "reviews", "settings" or "embed".
export const route = (location.pathname.startsWith(appBase) ? location.pathname.slice(appBase.length)
  : location.pathname.replace(/^\/+/, "")).replace(/\/+$/, "");

function authHeaders(session?: Session): Record<string, string> {
  if (!session) return {};
  return "token" in session ? { Authorization: "Bearer " + session.token } : { "X-CSRF-Token": session.csrf };
}

async function failure(response: Response, fallback: string): Promise<ApiError> {
  const payload = await response.json().catch(() => undefined);
  return new ApiError(payload?.error?.message || fallback, response.status, payload?.error?.code);
}

export async function request<T>(method: string, path: string, session?: Session, body?: unknown): Promise<T> {
  const response = await fetch(appUrl(path), {
    method,
    credentials: session && "token" in session ? "omit" : "same-origin",
    headers: { ...authHeaders(session), ...(body !== undefined ? { "Content-Type": "application/json" } : {}) },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!response.ok) throw await failure(response, "요청을 처리할 수 없습니다.");
  if (response.status === 204) return undefined as T;
  return response.json() as Promise<T>;
}

export const get = <T>(path: string, session?: Session) => request<T>("GET", path, session);
export const post = <T>(path: string, session: Session | undefined, body: unknown = {}) => request<T>("POST", path, session, body);
export const put = <T>(path: string, session: Session, body: unknown) => request<T>("PUT", path, session, body);
export const remove = <T>(path: string, session: Session) => request<T>("DELETE", path, session);

export interface UploadOptions {
  collectionId: string;
  tags: string[];
  modelSelection: Record<string, string[]>;
  denyExternalTransfer: boolean;
  allowDuplicate?: boolean;
  /** Chosen for this document only: a field left out is decided by the operator's default. */
  pageOcr?: PageOcr;
}

export function upload(file: File, options: UploadOptions, session: Session,
                       progress: (value: number | null) => void): Promise<{ document_id: string; processing: DocumentStatusView }> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", appUrl("/v1/ingest"));
    xhr.responseType = "json";
    for (const [name, value] of Object.entries(authHeaders(session))) xhr.setRequestHeader(name, value);
    xhr.upload.onprogress = event => progress(event.lengthComputable ? event.loaded / event.total : null);
    xhr.onload = () => xhr.status === 202 ? resolve(xhr.response)
      : reject(new ApiError(xhr.response?.error?.message || "업로드가 완료되지 않았습니다.", xhr.status, xhr.response?.error?.code));
    xhr.onerror = () => reject(new ApiError("연결이 끊겼습니다. 문서 목록을 확인한 뒤 다시 시도해 주세요.", 0));
    const form = new FormData();
    form.set("file", file);
    form.set("collection_id", options.collectionId);
    if (options.tags.length) form.set("tags", JSON.stringify(options.tags));
    if (Object.keys(options.modelSelection).length) form.set("model_selection", JSON.stringify(options.modelSelection));
    if (options.denyExternalTransfer) form.set("document_policy", JSON.stringify({ external_transfer: "denied" }));
    if (options.pageOcr && Object.keys(options.pageOcr).length) form.set("page_ocr", JSON.stringify(options.pageOcr));
    if (options.allowDuplicate) form.set("allow_duplicate", "true");
    xhr.send(form);
  });
}

export async function blob(path: string, session: Session) {
  const response = await fetch(appUrl(path), { headers: authHeaders(session), credentials: "same-origin" });
  if (!response.ok) throw await failure(response, "원본 그림을 열 수 없습니다.");
  return response.blob();
}

export async function download(path: string, session: Session, filename: string) {
  const response = await fetch(appUrl(path), { headers: authHeaders(session), credentials: "same-origin" });
  if (!response.ok) throw await failure(response, "원본 파일을 내려받을 수 없습니다.");
  const url = URL.createObjectURL(await response.blob());
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export interface StreamEvent { id: number; event: string; data: unknown }
// The caller's position in an event stream: advanced on every received event, so a reconnection after an
// abnormal disconnect resumes after the last event actually handled.
export interface StreamCursor { last: number }

// Server-sent events over fetch (10.3): EventSource cannot send headers, so the stream is read directly and
// `Last-Event-ID` is sent on reconnection. Events at or before `cursor.last` are dropped (no event is handled
// twice); resolves when the server ends the stream.
export async function streamEvents(path: string, session: Session, cursor: StreamCursor,
                                   onEvent: (event: StreamEvent) => void, signal: AbortSignal): Promise<void> {
  const response = await fetch(appUrl(path), {
    headers: { ...authHeaders(session), ...(cursor.last ? { "Last-Event-ID": String(cursor.last) } : {}) },
    credentials: "same-origin", signal,
  });
  if (!response.ok || !response.body) throw await failure(response, "진행 상황을 받을 수 없습니다.");
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) return;
    buffer += value;
    let end: number;
    while ((end = buffer.indexOf("\n\n")) >= 0) {
      const block = buffer.slice(0, end);
      buffer = buffer.slice(end + 2);
      const fields: Record<string, string> = {};
      for (const line of block.split("\n")) {
        if (!line || line.startsWith(":")) continue;
        const colon = line.indexOf(": ");
        if (colon > 0) fields[line.slice(0, colon)] = line.slice(colon + 2);
      }
      const id = Number(fields.id);
      if (fields.event && Number.isFinite(id) && id > cursor.last) {
        cursor.last = id;
        onEvent({ id, event: fields.event, data: JSON.parse(fields.data || "null") });
      }
    }
  }
}

// Every page of a paged list (`continuation.next_cursor`), in the order the server returns them.
export async function allPages<T, R = Page<T>>(path: string, session: Session, pick: (value: R) => Page<T> = value => value as unknown as Page<T>) {
  const items: T[] = [];
  let cursor: string | null = null;
  do {
    const separator = path.includes("?") ? "&" : "?";
    const page: Page<T> = pick(await get<R>(path + (cursor ? `${separator}cursor=${encodeURIComponent(cursor)}` : ""), session));
    items.push(...page.items);
    cursor = page.continuation.has_more ? page.continuation.next_cursor : null;
  } while (cursor);
  return items;
}

// Waits before the next reconnection: 1, 2, 4 … up to 30 seconds.
export function backoff(attempt: number, signal?: AbortSignal) {
  return new Promise<void>(resolve => {
    const timer = setTimeout(resolve, Math.min(30000, 1000 * 2 ** Math.min(attempt, 5)));
    signal?.addEventListener("abort", () => { clearTimeout(timer); resolve(); }, { once: true });
  });
}

// --- labels --------------------------------------------------------------------------------------------------

export const APPROVAL_LABELS: Record<ApprovalState, string> = {
  not_evaluated: "판별 전", not_required: "승인 불필요", pending: "승인 대기", approved: "승인됨", rejected: "거부됨",
};

export const WARNING_LABELS: Record<string, string> = {
  // A warning says only that something was left unread for want of the model: what that is differs by document.
  layout_analysis_unavailable:
    "사용할 수 있는 문서 분석 모델이 없어 정밀 분석으로 읽지 못한 부분이 있습니다(재처리로 다시 시도할 수 있습니다).",
  ocr_unavailable:
    "사용할 수 있는 이미지 분석 모델이 없어 읽지 않은 부분이 있습니다(재처리로 다시 시도할 수 있습니다).",
};

export const FAILURE_REASON_LABELS: Record<string, string> = {
  encrypted: "암호가 걸린 문서입니다.", distribution_restricted: "배포용으로 제한된 문서입니다.",
  corrupted: "문서 구조를 읽을 수 없습니다.", unsupported_format: "지원하지 않는 형식입니다.",
  size_limit_exceeded: "파일 크기가 업로드 한도를 넘습니다.",
  extraction_limit_exceeded: "문서(시트·표·이미지)가 직접 추출할 수 있는 크기를 넘습니다.",
  provider_unavailable: "외부 처리 서비스에 연결하지 못했습니다.", internal: "처리 중 오류가 발생했습니다.",
};

/** The next step for a failure. A size limit is not fixed by converting the format, so it gets its own advice. */
export function failureActionLabel(failure: { reason: string; user_action: string }): string {
  if (failure.reason === "extraction_limit_exceeded" || failure.reason === "size_limit_exceeded")
    return "시트를 나누거나 행·열을 줄여 다시 올려 주세요.";
  return USER_ACTION_LABELS[failure.user_action] ?? "";
}

export const USER_ACTION_LABELS: Record<string, string> = {
  reupload_decrypted: "암호를 해제한 파일을 다시 올려 주세요.", convert_format: "지원 형식으로 변환해 다시 올려 주세요.",
  wait_for_retry: "자동 재시도를 기다려 주세요.", review_and_publish: "품질 검토가 필요합니다.",
  wait_for_security_approval: "보안 승인을 기다려 주세요.", resume: "재개할 수 있습니다.",
  contact_operator: "운영자에게 문의해 주세요.", none: "",
};

export const ANSWER_STATUS_LABELS: Record<Answer["answer_status"], string> = {
  answered: "답변", partial: "일부 답변", not_found: "찾지 못함", ambiguous: "확인 필요", conflicting: "근거 충돌",
  out_of_scope: "범위 밖", indeterminate: "확인 불가",
};

export const RUN_STATUS_LABELS: Record<RunStatus, string> = {
  queued: "대기 중", running: "확인 중", answering: "답변 작성 중", completed: "완료", cancelled: "중단됨", failed: "실패",
};

export const REPROCESS_LABELS: Record<ReprocessState, string> = {
  waiting: "재처리 대기", running: "재처리 중", publishing: "재처리 반영 중", approval_required: "재처리 보안 승인 대기",
  held_for_review: "재처리 품질 검토 대기", paused: "재처리 일시 중단", completed: "재처리 완료", failed: "재처리 실패",
  cancelled: "재처리 취소됨", rejected: "재처리 보안 승인 거부",
};
// Reprocess states that are still moving (the event stream stays open); held_for_review waits for a person.
export const REPROCESS_ACTIVE = new Set<ReprocessState>(["waiting", "running", "publishing", "approval_required", "paused"]);

export const COMPLETENESS_LABELS: Record<Completeness["state"], string> = { complete: "완전", partial: "일부", unknown: "알 수 없음" };

// The mark of evidence that was not taken from the source's own text (1.5): it says how it was read, not that it is
// doubted. Content read from the source, or confirmed by a user, carries none.
export function qualityNote(quality: string) {
  if (quality === "degraded") return "문서 분석·OCR이 읽은 글";
  if (quality === "unprocessed") return "처리되지 않은 내용";
  return null;
}

export function locationLabel(location: SourceLocation) {
  if (location.page_number) return `${location.printed_page_label ?? location.page_number}쪽`;
  if (location.sheet_name) return `${location.sheet_name} 시트${location.a1_range ? ` ${location.a1_range}` : ""}`;
  if (location.slide_number) return `슬라이드 ${location.slide_number}`;
  return location.unit_kind === "whole_file" ? "파일 전체" : "원본 단위";
}

export const UPLOAD_TASKS = ["layout_analysis", "ocr", "table_recognition", "chart_recognition", "diagram_recognition",
  "formula_recognition", "form_recognition", "image_description", "embedding"] as const;
export const QUESTION_TASKS = ["answer_generation", "agent_reasoning", "query_rewrite", "embedding", "reranking"] as const;
// Task types that take several models in one request (1.10 ModelSelection): only embedding.
export const MULTI_MODEL_TASKS = new Set<string>(["embedding"]);
export const ALL_TASKS = ["agent_reasoning", "answer_generation", "query_rewrite", "security_assessment", "layout_analysis", "ocr",
  "table_recognition", "chart_recognition", "diagram_recognition", "formula_recognition", "image_description", "form_recognition",
  "semantic_relation_extraction", "table_structure_inference", "document_summarization", "embedding", "reranking"] as const;
export const TASK_LABELS: Record<string, string> = {
  layout_analysis: "정밀 분석", ocr: "이미지 분석", embedding: "임베딩", answer_generation: "답변 모델", agent_reasoning: "추론 모델",
  query_rewrite: "질의 재작성", reranking: "재순위", security_assessment: "보안 판별", table_recognition: "표 인식",
  chart_recognition: "차트 인식", diagram_recognition: "도식 인식", formula_recognition: "수식 인식",
  image_description: "이미지 설명", form_recognition: "서식 인식", semantic_relation_extraction: "의미 관계 추출",
  table_structure_inference: "표 구조 추론", document_summarization: "문서 개요 생성",
};

export function formatBytes(value: number) {
  return value < 1024 ? `${value} B` : value < 1048576 ? `${(value / 1024).toFixed(1)} KB` : `${(value / 1048576).toFixed(1)} MB`;
}
