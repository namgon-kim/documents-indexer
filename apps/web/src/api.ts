// Client of the DocumentIndexer API (contract 10). Types follow the contract responses; the request context
// (10.1) is never built here: a trusted front proxy (or, in development, INDEXER_DEV_ACTOR) supplies it.

export type Session = { csrf: string } | { token: string };

export type Phase = "uploaded" | "inspecting" | "assessing_security" | "extracting" | "held_for_review"
  | "basic_published" | "refining" | "completed" | "failed" | "deleting" | "deleted";
export type ApprovalState = "not_evaluated" | "not_required" | "pending" | "approved" | "rejected";
export type AssessmentState = "pending" | "running" | "succeeded" | "failed";

export interface RequesterView {
  actor: { user_id: string; role: string };
  permissions: string[];
  collection_ids: string[] | null;
  development: boolean;
}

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
  execution_status: "succeeded" | "failed";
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

export interface SecurityAssessmentSettings {
  base_instructions_version: string;
  additional_instructions: string | null;
  additional_instructions_version: string | null;
  updated_by: Actor | null;
  updated_at: string | null;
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
  provider_id: string;
  model_type: string;
  provider_model_name: string;
  display_name: string;
  settings: Record<string, string | number | boolean>;
  capabilities: string[];
  enabled: boolean;
  availability: ModelAvailability;
}

export interface TaskModelDefault { task_type: string; model_id: string; fallback_model_ids: string[]; updated_at?: string }
export interface Validation { ok: boolean; error: { message: string } | null }
export interface ModelOption { model_id: string; display_name: string; model_type: string; capabilities: string[] }
export interface ModelOptions { models: ModelOption[]; default_model_id: string | null }

export type RunStatus = "queued" | "running" | "answering" | "completed" | "cancelled" | "failed";
export interface RunView { run_id: string; status: RunStatus; stop_reason: string | null; started_at: string; finished_at: string | null }

export interface Citation {
  citation_id: string;
  number: number;
  evidence_ref: { document_ids: string[]; excerpt?: string | null; element_ref?: { document_id: string; element_id: string; generation: number } | null };
  display: { document_title: string | null; location_label: string };
}

export interface Answer {
  run_id: string;
  answer_status: "answered" | "partial" | "not_found" | "ambiguous" | "conflicting" | "out_of_scope" | "indeterminate";
  body: string;
  citations: Citation[];
  goals: { goal_id: string; statement: string; verdict: string; missing: string[] }[];
  clarifications: { goal_id: string; question: string; candidates: { label: string }[] }[];
  stop_reason: string;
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
    if (options.allowDuplicate) form.set("allow_duplicate", "true");
    xhr.send(form);
  });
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

// Server-sent events over fetch (10.3): EventSource cannot send headers, so the stream is read directly and
// `Last-Event-ID` is sent on reconnection. Resolves with the last event id when the server ends the stream.
export async function streamEvents(path: string, session: Session, lastEventId: number,
                                   onEvent: (event: StreamEvent) => void, signal: AbortSignal): Promise<number> {
  const response = await fetch(appUrl(path), {
    headers: { ...authHeaders(session), ...(lastEventId ? { "Last-Event-ID": String(lastEventId) } : {}) },
    credentials: "same-origin", signal,
  });
  if (!response.ok || !response.body) throw await failure(response, "진행 상황을 받을 수 없습니다.");
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "", last = lastEventId;
  for (;;) {
    const { value, done } = await reader.read();
    if (done) return last;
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
      if (fields.event && fields.id) {
        last = Number(fields.id);
        onEvent({ id: last, event: fields.event, data: JSON.parse(fields.data || "null") });
      }
    }
  }
}

// --- labels --------------------------------------------------------------------------------------------------

export const PHASE_LABELS: Record<Phase, string> = {
  uploaded: "업로드됨", inspecting: "검사 중", assessing_security: "보안 판별", extracting: "추출 중",
  held_for_review: "품질 검토 대기", basic_published: "검색 가능", refining: "정밀 처리 중", completed: "완료",
  failed: "실패", deleting: "삭제 중", deleted: "삭제됨",
};

export const APPROVAL_LABELS: Record<ApprovalState, string> = {
  not_evaluated: "판별 전", not_required: "승인 불필요", pending: "승인 대기", approved: "승인됨", rejected: "거부됨",
};

export const WARNING_LABELS: Record<string, string> = {
  parser_unavailable_text_and_tables_only:
    "사용할 수 있는 문서 파서가 없어 텍스트 층의 글자와 표만 추출했습니다. 이미지·스캔 쪽은 처리되지 않았습니다(재처리로 다시 시도할 수 있습니다).",
};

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

export const UPLOAD_TASKS = ["layout_analysis", "embedding"] as const;
export const QUESTION_TASKS = ["answer_generation", "agent_reasoning"] as const;
export const TASK_LABELS: Record<string, string> = {
  layout_analysis: "문서 파서", ocr: "OCR", embedding: "임베딩", answer_generation: "답변 모델", agent_reasoning: "추론 모델",
  query_rewrite: "질의 재작성", reranking: "재순위", security_assessment: "보안 판별", table_recognition: "표 인식",
  chart_recognition: "차트 인식", diagram_recognition: "도식 인식", formula_recognition: "수식 인식",
  image_description: "이미지 설명", form_recognition: "서식 인식", semantic_relation_extraction: "의미 관계 추출",
  table_structure_inference: "표 구조 추론",
};

export function formatBytes(value: number) {
  return value < 1024 ? `${value} B` : value < 1048576 ? `${(value / 1024).toFixed(1)} KB` : `${(value / 1048576).toFixed(1)} MB`;
}
