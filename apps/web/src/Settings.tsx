import { useEffect, useState } from "react";
import type { FormEvent } from "react";
import { ALL_TASKS, TASK_LABELS, get, post, put, remove } from "./api";
import type { ModelProvider, RegisteredModel, SecurityAssessmentSettings, Session, TaskModelDefault, Validation } from "./api";

const PROVIDER_KINDS = ["openai_compatible", "upstage", "paddle_vl", "cohere"];
const MODEL_TYPES = ["llm", "embedding", "reranker", "document_parser", "ocr", "vlm"];
const EMPTY_PROVIDER = { provider_id: "", provider_kind: "openai_compatible", display_name: "", base_url: "",
  data_location: "external" as "external" | "local", enabled: true, credential: "" };
// The execution conditions a model's capabilities were found under: model type, connection, provider model and settings.
interface ModelBasis { provider_id: string; model_type: string; provider_model_name: string; settings: string; capabilities: string[] }
// `basis` of a model being edited (null for a new model: the registry fills the capabilities).
const EMPTY_MODEL = { model_id: "", provider_id: "", model_type: "llm", provider_model_name: "", display_name: "",
  settings: "{}", enabled: true, basis: null as ModelBasis | null };

// Settings compared regardless of key order.
function canonical(settings: Record<string, unknown>) {
  return JSON.stringify(Object.keys(settings).sort().map(key => [key, settings[key]]));
}

// Only the writable fields of the settings API (`ProviderFields`, `ModelFields` forbid others): read-only values
// such as `connection_version`, `updated_at`, `model_version` or `availability` are never sent back.
function providerFields(form: typeof EMPTY_PROVIDER) {
  return { provider_kind: form.provider_kind, display_name: form.display_name, base_url: form.base_url,
    data_location: form.data_location, enabled: form.enabled };
}

function availability(model: RegisteredModel) {
  return model.availability.state === "ready" ? (model.availability.checked_at ? "사용 가능" : "사용 가능 · 검증 전")
    : model.availability.state === "disabled" ? "사용 중지" : "설정 오류";
}

function Providers({ session, providers, reload, onError }: {
  session: Session; providers: ModelProvider[]; reload: () => void; onError: (reason: unknown) => void;
}) {
  const [form, setForm] = useState(EMPTY_PROVIDER);
  const [message, setMessage] = useState("");

  async function save(event: FormEvent) {
    event.preventDefault();
    const { provider_id, credential } = form;
    try {
      // The credential is write-only: sent once, never shown again; leaving it blank keeps the current one.
      await put(`/v1/model-providers/${encodeURIComponent(provider_id)}`, session,
        { provider: providerFields(form), ...(credential ? { credential } : {}) });
      setForm(EMPTY_PROVIDER); setMessage("저장했습니다."); reload();
    } catch (reason) { onError(reason); }
  }

  async function validate(id: string) {
    try {
      const result = await post<{ validation: Validation }>(`/v1/model-providers/${encodeURIComponent(id)}/validate`, session, {});
      setMessage(result.validation.ok ? `${id}: 연결을 확인했습니다.` : `${id}: ${result.validation.error?.message ?? "연결 검증에 실패했습니다."}`);
      reload();
    } catch (reason) { onError(reason); }
  }

  return <details className="settings-panel" open><summary>공급자 연결 <small>{providers.length}개</small></summary><fieldset>
    {message && <p className="hint" role="status">{message}</p>}
    {providers.map(item => <div key={item.provider_id} className="list-row">
      <div><strong>{item.display_name}</strong><p className="hint">{item.provider_kind} · {item.base_url} · {item.data_location === "external" ? "외부" : "로컬"}
        · 인증 정보 {item.credential_ref ? "설정됨" : "없음"}{item.enabled ? "" : " · 사용 중지"} · 연결 버전 {item.connection_version}</p></div>
      <div className="actions">
        <button className="secondary" onClick={() => void validate(item.provider_id)}>연결 검증</button>
        <button className="secondary" onClick={() => setForm({ provider_id: item.provider_id, provider_kind: item.provider_kind, display_name: item.display_name,
          base_url: item.base_url, data_location: item.data_location, enabled: item.enabled, credential: "" })}>수정</button>
        <button className="secondary" onClick={() => void put(`/v1/model-providers/${encodeURIComponent(item.provider_id)}`, session,
          { provider: providerFields({ ...item, credential: "", enabled: !item.enabled }) }).then(reload).catch(onError)}>{item.enabled ? "사용 중지" : "사용"}</button>
        <button className="secondary" onClick={() => void remove(`/v1/model-providers/${encodeURIComponent(item.provider_id)}`, session)
          .then(reload).catch(onError)}>삭제</button>
      </div></div>)}
    <form className="settings-grid" onSubmit={event => void save(event)}>
      <label>연결 ID<input required value={form.provider_id} onChange={event => setForm({ ...form, provider_id: event.target.value })}/></label>
      <label>공급자 종류<select value={form.provider_kind} onChange={event => setForm({ ...form, provider_kind: event.target.value })}>
        {PROVIDER_KINDS.map(kind => <option key={kind}>{kind}</option>)}</select></label>
      <label>표시 이름<input required value={form.display_name} onChange={event => setForm({ ...form, display_name: event.target.value })}/></label>
      <label>접속 주소<input required value={form.base_url} onChange={event => setForm({ ...form, base_url: event.target.value })}/></label>
      <label>데이터 위치<select value={form.data_location} onChange={event => setForm({ ...form, data_location: event.target.value as "external" | "local" })}>
        <option value="external">외부</option><option value="local">로컬</option></select></label>
      <label>인증 정보 (쓰기 전용)<input type="password" autoComplete="new-password" value={form.credential}
        placeholder="비워 두면 기존 값 유지" onChange={event => setForm({ ...form, credential: event.target.value })}/></label>
      <button className="primary settings-save">연결 저장</button>
    </form>
  </fieldset></details>;
}

function Models({ session, providers, models, reload, onError }: {
  session: Session; providers: ModelProvider[]; models: RegisteredModel[]; reload: () => void; onError: (reason: unknown) => void;
}) {
  const [form, setForm] = useState(EMPTY_MODEL);
  const [message, setMessage] = useState("");

  async function save(event: FormEvent) {
    event.preventDefault();
    let settings: Record<string, unknown>;
    try {
      const parsed: unknown = JSON.parse(form.settings || "{}");
      // Only a plain object: null, an array, a string or a number is an input error like invalid JSON.
      if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) throw new TypeError("not an object");
      settings = parsed as Record<string, unknown>;
    } catch { return setMessage("모델 설정은 JSON 객체로 입력해 주세요."); }
    // The current capabilities are kept only under the same execution conditions; otherwise they are left out and
    // the registry takes the new adapter's declaration (an LLM's list does not fit an embedding model).
    const basis = form.basis;
    const same = !!basis && basis.provider_id === form.provider_id && basis.model_type === form.model_type
      && basis.provider_model_name === form.provider_model_name && basis.settings === canonical(settings);
    const model = { provider_id: form.provider_id, model_type: form.model_type, provider_model_name: form.provider_model_name,
      display_name: form.display_name, settings, enabled: form.enabled, ...(same ? { capabilities: basis.capabilities } : {}) };
    try {
      await put(`/v1/models/${encodeURIComponent(form.model_id)}`, session, { model });
      setForm(EMPTY_MODEL); setMessage("저장했습니다."); reload();
    } catch (reason) { onError(reason); }
  }

  async function validate(id: string) {
    try {
      const result = await post<{ validation: Validation }>(`/v1/models/${encodeURIComponent(id)}/validate`, session, {});
      setMessage(result.validation.ok ? `${id}: 사용할 수 있습니다.` : `${id}: ${result.validation.error?.message ?? "검증에 실패했습니다."}`);
      reload();
    } catch (reason) { onError(reason); }
  }

  return <details className="settings-panel" open><summary>등록 모델 <small>{models.length}개</small></summary><fieldset>
    {message && <p className="hint" role="status">{message}</p>}
    {models.map(item => <div key={item.model_id} className="list-row">
      <div><strong>{item.display_name}</strong><p className="hint">{item.model_type} · {item.provider_id}/{item.provider_model_name} · 설정 버전 {item.model_version} · {availability(item)}</p>
        <p className="hint">{item.capabilities.join(", ")}</p></div>
      <div className="actions">
        <button className="secondary" onClick={() => void validate(item.model_id)}>검증</button>
        <button className="secondary" onClick={() => setForm({ model_id: item.model_id, provider_id: item.provider_id, model_type: item.model_type,
          provider_model_name: item.provider_model_name, display_name: item.display_name, settings: JSON.stringify(item.settings), enabled: item.enabled,
          basis: { provider_id: item.provider_id, model_type: item.model_type, provider_model_name: item.provider_model_name,
            settings: canonical(item.settings), capabilities: item.capabilities } })}>수정</button>
        <button className="secondary" onClick={() => void remove(`/v1/models/${encodeURIComponent(item.model_id)}`, session).then(reload).catch(onError)}>삭제</button>
      </div></div>)}
    <form className="settings-grid" onSubmit={event => void save(event)}>
      <label>모델 ID<input required value={form.model_id} onChange={event => setForm({ ...form, model_id: event.target.value })}/></label>
      <label>연결<select required value={form.provider_id} onChange={event => setForm({ ...form, provider_id: event.target.value })}>
        <option value="">선택</option>{providers.map(item => <option key={item.provider_id} value={item.provider_id}>{item.display_name}</option>)}</select></label>
      <label>모델 유형<select value={form.model_type} onChange={event => setForm({ ...form, model_type: event.target.value })}>
        {MODEL_TYPES.map(type => <option key={type}>{type}</option>)}</select></label>
      <label>공급자 모델 이름<input required value={form.provider_model_name} onChange={event => setForm({ ...form, provider_model_name: event.target.value })}/></label>
      <label>표시 이름<input required value={form.display_name} onChange={event => setForm({ ...form, display_name: event.target.value })}/></label>
      <label>모델 설정 (JSON, 비밀값 제외)<input value={form.settings} onChange={event => setForm({ ...form, settings: event.target.value })}/></label>
      <label><input type="checkbox" checked={form.enabled} onChange={event => setForm({ ...form, enabled: event.target.checked })}/> 사용</label>
      {form.basis && <p className="hint">능력 {form.basis.capabilities.join(", ") || "없음"} · 연결·유형·공급자 모델·설정을 바꾸지 않으면 그대로 유지하고, 바꾸면 새 기준으로 다시 정합니다.</p>}
      <button className="primary settings-save">모델 저장</button>
    </form>
  </fieldset></details>;
}

// Every task type of the contract (model_refs.TaskType) can have a default model.
const DEFAULT_TASKS = ALL_TASKS;

function TaskDefaults({ session, models, defaults, reload, onError }: {
  session: Session; models: RegisteredModel[]; defaults: TaskModelDefault[]; reload: () => void; onError: (reason: unknown) => void;
}) {
  const [candidates, setCandidates] = useState<Record<string, RegisteredModel[]>>({});
  useEffect(() => {
    for (const task of DEFAULT_TASKS) {
      void get<{ models: RegisteredModel[] }>(`/v1/models?task_type=${task}`, session)
        .then(value => setCandidates(current => ({ ...current, [task]: value.models }))).catch(onError);
    }
  }, [models]);

  async function change(task: string, modelId: string, fallbacks: string[]) {
    try { await put("/v1/task-model-defaults", session, { defaults: [{ task_type: task, model_id: modelId, fallback_model_ids: fallbacks }] }); reload(); }
    catch (reason) { onError(reason); }
  }

  return <details className="settings-panel" open><summary>작업 유형별 기본 모델</summary><fieldset>
    <p className="hint">선택지는 작업 유형에 맞는 모델 유형·능력을 가진 등록 모델입니다. 대체 모델은 기본 모델을 쓸 수 없을 때 순서대로 씁니다.</p>
    <div className="settings-grid">{DEFAULT_TASKS.map(task => {
      const current = defaults.find(item => item.task_type === task);
      const options = candidates[task] ?? [];
      return <label key={task}>{TASK_LABELS[task] ?? task}
        <select value={current?.model_id ?? ""} onChange={event => event.target.value && void change(task, event.target.value,
          (current?.fallback_model_ids ?? []).filter(id => id !== event.target.value))}>
          <option value="">지정 안 함</option>{options.map(item => <option key={item.model_id} value={item.model_id}>{item.display_name}</option>)}</select>
        {current && <select value="" onChange={event => event.target.value && void change(task, current.model_id,
          [...current.fallback_model_ids, event.target.value])}>
          <option value="">대체 모델 추가{current.fallback_model_ids.length ? ` (현재 ${current.fallback_model_ids.join(" → ")})` : ""}</option>
          {options.filter(item => item.model_id !== current.model_id && !current.fallback_model_ids.includes(item.model_id))
            .map(item => <option key={item.model_id} value={item.model_id}>{item.display_name}</option>)}</select>}
        {current?.fallback_model_ids.length ? <button type="button" className="text-button" onClick={() => void change(task, current.model_id, [])}>대체 모델 비우기</button> : null}
      </label>;
    })}</div>
  </fieldset></details>;
}

function AssessmentSettings({ session, onError }: { session: Session; onError: (reason: unknown) => void }) {
  const [settings, setSettings] = useState<SecurityAssessmentSettings>();
  const [text, setText] = useState("");
  const [saved, setSaved] = useState("");
  useEffect(() => {
    void get<SecurityAssessmentSettings>("/v1/security-assessment-settings", session).then(value => {
      setSettings(value); setText(value.additional_instructions ?? "");
    }).catch(onError);
  }, [session]);

  async function save(event: FormEvent) {
    event.preventDefault();
    try {
      const value = await put<SecurityAssessmentSettings>("/v1/security-assessment-settings", session, { additional_instructions: text.trim() || null });
      setSettings(value); setSaved("저장했습니다. 기존 문서는 자동으로 다시 판별하지 않습니다(필요하면 재처리).");
    } catch (reason) { onError(reason); }
  }

  return <details className="settings-panel" open><summary>보안 판별 <small>{settings ? `기본 지침 ${settings.base_instructions_version}` : ""}</small></summary><fieldset>
    <p className="hint">판별 모델은 작업 유형별 기본 모델의 "보안 판별"에서 지정합니다. 추가 지침은 기본 지침 뒤에 판단 기준으로만 덧붙으며 승인 필요 판정은 바꾸지 않습니다.</p>
    {settings && <p className="hint">추가 지침 버전 {settings.additional_instructions_version ?? "없음"}
      {settings.updated_at ? ` · ${settings.updated_by?.user_id ?? ""} · ${new Date(settings.updated_at).toLocaleString("ko-KR")}` : ""}</p>}
    {saved && <p className="hint" role="status">{saved}</p>}
    <form onSubmit={event => void save(event)} className="settings-grid">
      <label style={{ gridColumn: "1 / -1" }}>추가 판별 지침<textarea rows={6} maxLength={20000} value={text} onChange={event => setText(event.target.value)}/></label>
      <button className="primary settings-save">지침 저장</button>
    </form>
  </fieldset></details>;
}

export function Settings({ session, onError }: { session: Session; onError: (reason: unknown) => void }) {
  const [providers, setProviders] = useState<ModelProvider[]>([]);
  const [models, setModels] = useState<RegisteredModel[]>([]);
  const [defaults, setDefaults] = useState<TaskModelDefault[]>([]);

  function reload() {
    void get<{ providers: ModelProvider[] }>("/v1/model-providers", session).then(value => setProviders(value.providers)).catch(onError);
    void get<{ models: RegisteredModel[] }>("/v1/models", session).then(value => setModels(value.models)).catch(onError);
    void get<TaskModelDefault[]>("/v1/task-model-defaults", session).then(setDefaults).catch(onError);
  }
  useEffect(reload, [session]);

  return <div className="server-settings">
    <div className="settings-heading"><div><span className="eyebrow">SETTINGS</span><h2>설정</h2>
      <p className="hint">모델 연결과 기본 모델, 보안 판별 지침을 관리합니다. 인증 정보는 저장 후 다시 표시하지 않습니다.</p></div></div>
    <Providers session={session} providers={providers} reload={reload} onError={onError}/>
    <Models session={session} providers={providers} models={models} reload={reload} onError={onError}/>
    <TaskDefaults session={session} models={models} defaults={defaults} reload={reload} onError={onError}/>
    <AssessmentSettings session={session} onError={onError}/>
  </div>;
}
