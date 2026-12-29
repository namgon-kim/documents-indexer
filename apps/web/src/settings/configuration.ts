import type { ModelProvider, PageOcr, RegisteredModel, Session, TaskModelDefault } from "../api";

export type SettingValue = string | number | boolean;
export interface FieldSpec { key: string; types: string[]; required: boolean }
export interface TypeSpec {
  model_type: string; capabilities: string[]; settings: FieldSpec[];
  /** A document parser's declaration of its page OCR: forced OCR and the DPI range (null: no DPI). */
  page_ocr?: { forced_ocr: boolean; dpi_range: [number, number] | null };
}
export interface AdapterSpec {
  provider_kind: string; requires_credential: boolean; validation_kind: "connection" | "configuration";
  model_types: TypeSpec[];
}
export interface TaskSpec {
  task_type: string; active: boolean; model_types: string[]; capabilities: string[]; fallback_supported: boolean;
}
export interface Configuration {
  adapters: AdapterSpec[]; tasks: TaskSpec[]; providers: ModelProvider[];
  models: RegisteredModel[]; defaults: TaskModelDefault[];
  /** Screen only, never sent by the server: connections changed here whose models' state was not read again since.
   * The server updates those models with the connection (disabled, validation reset); a full read replaces this. */
  unconfirmed?: string[];
}
export type Page = "services" | "models" | "ingestion" | "embedding" | "search" | "agent" | "security";
/** Opens the model dialog for one category (new model) or for an existing model (its category follows from it). */
export interface ModelEditorRequest { category?: string; providerId?: string; model?: RegisteredModel }
export interface ScreenProps {
  data: Configuration; session: Session; busy: boolean;
  perform: (action: () => Promise<void>) => Promise<boolean>;
  /** Applies a change already saved on the server to the shown configuration until the next full read. */
  patch: (update: (data: Configuration) => Configuration) => void;
  navigate: (page: Page, service?: string, model?: string) => void;
  openModel: (request: ModelEditorRequest) => void;
}
export const GROUPS: { label: string; pages: { page: Page; label: string }[] }[] = [
  { label: "모델 관리", pages: [{ page: "services", label: "API 연결" }, { page: "models", label: "모델 목록" }] },
  { label: "문서 처리", pages: [{ page: "ingestion", label: "문서 분석 및 텍스트 추출" }] },
  { label: "검색 및 답변", pages: [{ page: "embedding", label: "임베딩 및 색인" }, { page: "search", label: "검색 및 재순위" },
    { page: "agent", label: "Agent 및 답변 생성" }] },
  { label: "보안 판별", pages: [{ page: "security", label: "판별 모델 및 지침" }] },
];
export const TASKS: Record<string, { page: Page; label: string; description: string }> = {
  layout_analysis: { page: "ingestion", label: "정밀 분석", description: "문서(쪽 전체)를 통째로 읽어 제목·표 같은 구조까지 추출합니다. 문서가 복잡하거나 여러 요소가 섞여 있을 때 쓰며 비용이 많이 듭니다. 업로드·재처리에서 문서마다 지정한 때만 호출합니다. Upstage Document Parse나 비전 모델(VLM)을 지정합니다." },
  ocr: { page: "ingestion", label: "이미지 분석", description: "이미지 한 장씩 글자를 읽습니다. PDF의 그림과 스캔된 쪽(쪽 전체가 사진인 쪽), 이미지 파일, Office·HWP 문서의 그림이 대상입니다. Upstage OCR이나 비전 모델(VLM)을 지정합니다." },
  embedding: { page: "embedding", label: "기본 임베딩 모델", description: "신규 문서의 색인에 사용하는 기본 모델입니다. 기존 색인의 검색은 해당 공간과 호환되는 질의 인코더를 사용합니다." },
  document_summarization: { page: "embedding", label: "문서 개요 생성 모델", description: "색인할 때 문서 개요와 구역 요약을 만들어 넓은 질문의 탐색 진입점으로 씁니다. 답변의 근거로는 쓰지 않고 원문을 다시 확인합니다. 지정하지 않으면 만들지 않습니다." },
  reranking: { page: "search", label: "재순위 모델", description: "검색 후보의 관련도를 다시 평가합니다. 사용할 수 없는 경우 기존 검색 순위를 유지할 수 있습니다." },
  agent_reasoning: { page: "agent", label: "Agent 추론 모델", description: "목표 분석, 검색어 생성, 근거 판단 및 도구 선택에 사용합니다." },
  answer_generation: { page: "agent", label: "답변 생성 모델", description: "확보한 근거를 바탕으로 최종 답변을 작성합니다." },
  security_assessment: { page: "security", label: "보안 판별 모델", description: "문서 및 검색 근거의 보안 판별에 사용합니다. 일반 사용자가 변경할 수 없습니다." },
};
export const TYPE_LABELS: Record<string, string> = {
  llm: "언어 모델 (LLM)", embedding: "임베딩 모델", document_parser: "문서 분석 모델",
  reranker: "재순위 모델", ocr: "이미지 분석 (OCR)", vlm: "비전 언어 모델 (VLM)",
};
export const ADAPTER_LABELS: Record<string, string> = {
  openai_compatible: "OpenAI 호환 API", upstage: "Upstage", paddle_vl: "PaddleOCR-VL", cohere: "Cohere",
};
/** The API type with "API" said once ("OpenAI 호환 API" already ends in it). */
export const apiTypeName = (kind: string) => (ADAPTER_LABELS[kind] ?? kind).replace(/ API$/, "") + " API";
export const CAPABILITY_LABELS: Record<string, string> = {
  text_generation: "텍스트 생성", structured_output: "구조화 출력", document_embedding: "문서 임베딩",
  query_embedding: "질의 임베딩", layout_analysis: "레이아웃 분석", text_recognition: "텍스트 인식", reranking: "재순위",
};
export const FIELD_LABELS: Record<string, string> = {
  context_tokens: "컨텍스트 토큰 수", reasoning_effort: "추론 수준", temperature: "temperature",
  max_output_tokens: "최대 출력 토큰 수", document_model: "문서 인코더", query_model: "질의 인코더",
  dimension_count: "벡터 차원 수", max_input_bytes: "최대 입력 크기 (바이트)", batch_size: "배치 크기",
  mode: "처리 모드", options: "추가 API 옵션", sync_timeout: "동기 처리 제한 시간 (초)", layout_prompt: "정밀 분석 지시문", ocr_prompt: "이미지 분석 지시문",
};
export const FIELD_HINTS: Record<string, string> = {
  context_tokens: "모델이 한 번에 받는 컨텍스트 길이(토큰)입니다. 보안 판별이 이 값에 맞춰 문서를 나눠 보냅니다. 비우면 한 번에 모두 보내고, 모델이 너무 길다고 거절하면 나눠 다시 보냅니다.",
  reasoning_effort: "추론 모델에 보내는 값 (예: none, minimal, low, medium, high). 비우면 보내지 않고 모델 기본값을 씁니다.",
  temperature: "비우면 보내지 않습니다. 추론 모델은 대개 1만 받습니다(추론 수준이 none이면 0 가능).",
  max_output_tokens: "한 번에 생성할 최대 토큰. 비우면 모델이 거부할 때 알려 준 상한을 자동으로 씁니다.",
  batch_size: "미입력 시 24", sync_timeout: "미입력 시 900초", max_input_bytes: "미입력 시 모델별 입력 제한 없음",
  layout_prompt: "쪽 한 장을 JSON 요소(제목·문단·목록·표·그림 등)로 답하게 하는 지시문. 비우면 기본 지시문을 씁니다. 답이 JSON 형식이 아니면 그 쪽은 읽지 못한 쪽으로 남습니다.",
  ocr_prompt: "이미지의 글자만 옮겨 적게 하는 지시문. 비우면 기본 지시문(보이는 글자만 출력, 글자가 없으면 빈 응답)을 씁니다. 읽는 순서·줄 합치기 같은 규칙을 많이 붙이면 추론 모델의 계산량만 크게 늘 수 있습니다.",
  options: "key=value;key=value 형식 (예약 키 제외)", mode: "Upstage 처리 모드 (예: standard, enhanced). 비우면 Upstage 기본값", dimension_count: "모델이 반환하는 벡터의 길이 (예: 1024)",
};
export const ID_PATTERN = "[A-Za-z0-9._:\\-]+";
export const idValid = (id: string) => /^[A-Za-z0-9._:-]{1,128}$/.test(id);
export const endpoint = (path: string, id: string, create = false) =>
  path + "/" + encodeURIComponent(id) + (create ? "?create_only=true" : "");
export const serviceEditEndpoint = (id: string, revision: string) =>
  endpoint("/v1/model-providers", id) + "?expected_updated_at=" + encodeURIComponent(revision);
export const modelEditEndpoint = (id: string, version: number, enabled: boolean) =>
  endpoint("/v1/models", id) + "?expected_model_version=" + version + "&expected_enabled=" + enabled;
export const modelName = (data: Configuration, id: string) => data.models.find(model => model.model_id === id)?.display_name ?? id;
export const serviceName = (data: Configuration, id: string) => data.providers.find(provider => provider.provider_id === id)?.display_name ?? id;
export const taskName = (id: string) => TASKS[id]?.label ?? id;
export const usage = (data: Configuration, ids: string[]) => data.defaults.flatMap(item => {
  const names = [item.model_id, ...item.fallback_model_ids].filter(id => ids.includes(id));
  return names.length ? [{ task: item.task_type, page: TASKS[item.task_type]?.page, label: taskName(item.task_type),
    names: names.map(id => modelName(data, id)), primary: ids.includes(item.model_id) }] : [];
});
/** What the model's adapter declares about the page OCR (forced OCR, DPI range): undefined when it declares none. */
export const pageOcrSupport = (data: Pick<Configuration, "adapters" | "providers" | "models">, modelId: string) => {
  const model = data.models.find(item => item.model_id === modelId);
  const kind = data.providers.find(item => item.provider_id === model?.provider_id)?.provider_kind;
  return data.adapters.find(item => item.provider_kind === kind)?.model_types
    .find(spec => spec.model_type === model?.model_type)?.page_ocr;
};
/**
 * Why a page OCR default cannot be saved with the model (the server decides the same from the adapter's declaration):
 * the reason, or "" when it can.
 */
export function pageOcrProblem(page: PageOcr, support: ReturnType<typeof pageOcrSupport>): string {
  if (page.ocr === "force" && !support?.forced_ocr) return "선택한 모델은 문서 전체 강제 OCR을 지원하지 않습니다.";
  if (page.dpi === undefined) return "";
  if (!Number.isInteger(page.dpi) || page.dpi <= 0) return "DPI는 양의 정수로 입력해 주세요.";
  if (!support?.dpi_range) return "선택한 모델은 DPI 지정을 지원하지 않습니다.";
  const [low, high] = support.dpi_range;
  return page.dpi < low || page.dpi > high ? `DPI는 ${low}–${high} 범위여야 합니다.` : "";
}
export const compatible = (model: RegisteredModel, task: TaskSpec) =>
  task.model_types.includes(model.model_type) && task.capabilities.every(cap => model.capabilities.includes(cap));
/**
 * Only an OpenAI-compatible API can be reached without sending a document or a query (`GET /models`); the other API
 * types are checked by their settings alone, so their check is not shown as a verified connection.
 */
export const checksConnection = (data: Configuration, model: Pick<RegisteredModel, "provider_id">) => {
  const kind = data.providers.find(item => item.provider_id === model.provider_id)?.provider_kind;
  return data.adapters.find(item => item.provider_kind === kind)?.validation_kind === "connection";
};
/** The model's connection changed here and its state was not read again: its availability, capabilities, version and hash
 * are the values from before the change (R03-1). */
export const isUnconfirmed = (data: Pick<Configuration, "unconfirmed">, model: Pick<RegisteredModel, "provider_id">) =>
  !!data.unconfirmed?.includes(model.provider_id);
const unconfirmed = isUnconfirmed;
export const statusLabel = (data: Configuration, model: RegisteredModel) => unconfirmed(data, model) ? "최신 상태 미확인" :
  model.availability.state === "disabled" ? "비활성" :
  model.availability.state === "misconfigured" ? "설정 오류" : !model.availability.checked_at ? "미검증" :
    checksConnection(data, model) ? "연결 확인됨" : "설정 확인됨";
export function parseSettings(spec: TypeSpec, values: Record<string, string>): Record<string, SettingValue> {
  const result: Record<string, SettingValue> = {};
  for (const field of spec.settings) {
    const value = values[field.key];
    if (value === undefined || value === "") {
      if (field.required) throw new Error((FIELD_LABELS[field.key] ?? field.key) + "을(를) 입력해 주세요.");
      if (value === "" && field.types.includes("str")) result[field.key] = value;
      continue;
    }
    if (field.types.includes("float")) {  // a number setting (int or float), e.g. temperature 0 or 0.2
      const num = Number(value);
      if (!Number.isFinite(num)) throw new Error((FIELD_LABELS[field.key] ?? field.key) + "에는 숫자를 입력해 주세요.");
      result[field.key] = num;
    } else if (field.types.includes("int")) {
      const num = Number(value);
      if (!/^[-+]?\d+$/.test(value) || !Number.isSafeInteger(num) || num <= 0)
        throw new Error((FIELD_LABELS[field.key] ?? field.key) + "에는 양의 정수를 입력해 주세요.");
      result[field.key] = num;
    } else if (field.types.includes("bool")) {
      if (value !== "true" && value !== "false") throw new Error("참/거짓 값을 선택해 주세요.");
      result[field.key] = value === "true";
    } else if (field.types.includes("str")) result[field.key] = value;
    else throw new Error("지원하지 않는 설정 자료형입니다.");
  }
  return result;
}
export function moveFallback(ids: string[], index: number, direction: -1 | 1): string[] {
  const target = index + direction;
  if (index < 0 || index >= ids.length || target < 0 || target >= ids.length) return ids;
  const result = [...ids];
  [result[index], result[target]] = [result[target], result[index]];
  return result;
}

/**
 * Model categories, derived from the adapters the server declares: one per model type, except document parsers,
 * which get one per adapter (Upstage Document Parse, PaddleOCR-VL) since each takes its own settings.
 */
export interface Category { key: string; modelType: string; providerKind?: string; label: string; group: string }
const TYPE_ORDER = ["llm", "embedding", "document_parser", "ocr", "vlm", "reranker"];
export const PARSER_LABELS: Record<string, string> = { upstage: "Upstage Document Parse", paddle_vl: "PaddleOCR-VL" };
/** The image OCR is a model type of its own: one category per adapter, like the document parsers. */
export const OCR_LABELS: Record<string, string> = { upstage: "Upstage OCR API" };
/** A vision model serves both readings (the task decides how it reads); one category per adapter that offers it. */
export const VLM_LABELS: Record<string, string> = { openai_compatible: "OpenAI 호환 비전 모델 (VLM)" };
/** Types whose models are registered per adapter, with the label each adapter has for the type. */
const PER_ADAPTER: Record<string, Record<string, string>> = { document_parser: PARSER_LABELS, ocr: OCR_LABELS, vlm: VLM_LABELS };
export const CATEGORY_DESCRIPTIONS: Record<string, string> = {
  llm: "Agent 추론, 답변 생성, 보안 판별에 쓰는 생성 모델입니다.",
  embedding: "문서 색인과 질문 검색에 쓰는 임베딩 모델입니다.",
  document_parser: "쪽을 통째로 읽어 레이아웃 분석과 텍스트 추출에 씁니다.",
  ocr: "이미지 한 장씩의 글자를 읽습니다.",
  vlm: "정밀 분석과 이미지 분석 어느 쪽으로도 지정할 수 있습니다. 작업마다 읽는 방식과 지시문이 다릅니다.",
  reranker: "검색 후보의 관련도를 다시 매깁니다.",
};
export function categories(data: Configuration): Category[] {
  const types = [...new Set(data.adapters.flatMap(adapter => adapter.model_types.map(spec => spec.model_type)))]
    .sort((a, b) => rank(a) - rank(b));
  return types.flatMap(modelType => !PER_ADAPTER[modelType]
    ? [{ key: modelType, modelType, label: TYPE_LABELS[modelType] ?? modelType, group: TYPE_LABELS[modelType] ?? modelType }]
    : data.adapters.filter(adapter => adapter.model_types.some(spec => spec.model_type === modelType))
      .sort((a, b) => parserRank(a.provider_kind) - parserRank(b.provider_kind)).map(adapter => ({
      key: modelType + ":" + adapter.provider_kind, modelType, providerKind: adapter.provider_kind,
      label: PER_ADAPTER[modelType][adapter.provider_kind] ?? ADAPTER_LABELS[adapter.provider_kind] ?? adapter.provider_kind,
      group: TYPE_LABELS[modelType],
    })));
}
const parserRank = (kind: string) => (Object.keys(PARSER_LABELS).indexOf(kind) + 1) || 99;
const rank = (type: string) => (TYPE_ORDER.indexOf(type) + 1) || TYPE_ORDER.length + 1;
/** The category of a registered model: its type, and for a document parser the adapter of its service. */
export function categoryOf(data: Configuration, model: Pick<RegisteredModel, "model_type" | "provider_id">): string {
  if (!PER_ADAPTER[model.model_type]) return model.model_type;
  const kind = data.providers.find(item => item.provider_id === model.provider_id)?.provider_kind;
  return model.model_type + ":" + (kind ?? "unknown");
}
/** Services that can register a model of the category: the adapter declares its type (and is its adapter). */
export const servicesFor = (data: Configuration, category: Category) => data.providers.filter(provider =>
  (!category.providerKind || provider.provider_kind === category.providerKind) &&
  data.adapters.some(adapter => adapter.provider_kind === provider.provider_kind &&
    adapter.model_types.some(spec => spec.model_type === category.modelType)));
/** Categories a service can register models in. */
export const categoriesOf = (data: Configuration, provider: ModelProvider) =>
  categories(data).filter(category => servicesFor(data, category).some(item => item.provider_id === provider.provider_id));
/**
 * Services grouped the way the model list is: by the model categories their API type serves (OpenAI-compatible
 * APIs serve language and embedding models, Upstage and PaddleOCR-VL document parsing, Cohere reranking).
 */
/** What a connection is for, in the services' group headings (a connection is not a model). */
const API_WORDS: Record<string, string> = { llm: "언어", embedding: "임베딩", document_parser: "문서 분석", ocr: "이미지 분석", vlm: "비전", reranker: "재순위" };
export interface ServiceGroup { key: string; label: string; kinds: string[]; modelType: string }
export function serviceGroups(data: Configuration): ServiceGroup[] {
  const all = categories(data);
  const groups = new Map<string, ServiceGroup>();
  const first = (kind: string) => all.findIndex(category => category.providerKind === kind ||
    (!category.providerKind && data.adapters.some(adapter => adapter.provider_kind === kind &&
      adapter.model_types.some(spec => spec.model_type === category.modelType))));
  for (const adapter of [...data.adapters].sort((a, b) => first(a.provider_kind) - first(b.provider_kind))) {
    const served = all.filter(category => category.providerKind ? category.providerKind === adapter.provider_kind :
      adapter.model_types.some(spec => spec.model_type === category.modelType));
    if (!served.length) continue;
    const types = [...new Set(served.map(category => category.modelType))];
    const key = types.join("|");
    const group = groups.get(key) ?? { key, label: types.map(type => API_WORDS[type] ?? type).join("·") + " API", kinds: [], modelType: types[0] };
    group.kinds.push(adapter.provider_kind);
    groups.set(key, group);
  }
  return [...groups.values()].sort((a, b) => rank(a.modelType) - rank(b.modelType));
}
/** Settings the adapter actually reads (PaddleOCR-VL ignores the Upstage `mode`). */
export const fieldsFor = (spec: TypeSpec, providerKind: string | undefined) =>
  spec.settings.filter(field => !(providerKind === "paddle_vl" && field.key === "mode"));
export const supportedPurposeNames = (data: Configuration, model: Pick<RegisteredModel, "model_type" | "capabilities">) =>
  data.tasks.filter(task => task.active && task.model_types.includes(model.model_type) &&
    task.capabilities.every(cap => model.capabilities.includes(cap))).map(task => taskName(task.task_type));
export const activeUses = supportedPurposeNames;
/** `state` "unconfirmed" selects the models whose state is not known since a connection change; they match no other state. */
export function filterModels(models: RegisteredModel[], filters: { providerId: string; state: string }, data: Pick<Configuration, "unconfirmed"> = {}) {
  const stateOf = (model: RegisteredModel) => isUnconfirmed(data, model) ? "unconfirmed" : model.availability.state;
  return models.filter(model => (!filters.providerId || model.provider_id === filters.providerId) &&
    (!filters.state || stateOf(model) === filters.state));
}
/** The name a model is called with: an embedding model's document encoder, otherwise its API model name. */
export const apiNameOf = (model: RegisteredModel) =>
  model.model_type === "embedding" && typeof model.settings.document_model === "string" ? model.settings.document_model :
    model.provider_model_name;
/** The configuration with one model inserted or replaced, kept in place until the next full read. */
export function withModel(data: Configuration, model: RegisteredModel): Configuration {
  const exists = data.models.some(item => item.model_id === model.model_id);
  return { ...data, models: exists ? data.models.map(item => item.model_id === model.model_id ? model : item) : [...data.models, model] };
}
/** The configuration with one connection inserted or replaced from a save response. Its models' state changed on the
 * server too and is not in that response, so it is shown as unconfirmed until the next full read (R03-1). */
export function withProvider(data: Configuration, provider: ModelProvider): Configuration {
  const exists = data.providers.some(item => item.provider_id === provider.provider_id);
  return { ...data, providers: exists ? data.providers.map(item => item.provider_id === provider.provider_id ? provider : item) : [...data.providers, provider],
    unconfirmed: [...new Set([...(data.unconfirmed ?? []), provider.provider_id])] };
}
export type StatusTone = "completed" | "partial" | "failed" | "";
export const statusTone = (data: Configuration, model: RegisteredModel): StatusTone => unconfirmed(data, model) ? "partial" :
  model.availability.state === "misconfigured" ? "failed" : model.availability.state === "disabled" ? "" :
    !model.availability.checked_at ? "partial" : checksConnection(data, model) ? "completed" : "";
