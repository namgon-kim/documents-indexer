import { useState } from "react";
import type { FormEvent } from "react";
import { post, put, remove } from "../api";
import type { ModelProvider, RegisteredModel, Validation } from "../api";
import {
  ADAPTER_LABELS, CAPABILITY_LABELS, FIELD_LABELS, ID_PATTERN,
  activeUses, apiNameOf, categories, categoriesOf, categoryOf, withModel, withProvider, endpoint, filterModels, isUnconfirmed, idValid, serviceEditEndpoint, serviceName,
  serviceGroups, servicesFor, statusLabel, statusTone, usage, CATEGORY_DESCRIPTIONS, apiTypeName,
} from "./configuration";
import type { Category, Configuration, ScreenProps } from "./configuration";

export function Uses({ data, ids, navigate }: Pick<ScreenProps, "data" | "navigate"> & { ids: string[] }) {
  const used = usage(data, ids);
  return <div className="settings-uses"><span className="field-label">기능 지정</span>
    {used.length ? <ul>{used.map(item => <li key={item.task}>
      {item.page ? <button type="button" className="text-button" onClick={() => navigate(item.page!)}>{item.label}</button> :
        <span>{item.label} (현재 미지원 작업)</span>}
      <span className="hint"> {item.primary ? "기본" : "대체"} · {item.names.join(", ")}</span>
    </li>)}</ul> : <p className="hint">아직 어떤 기능에도 지정되지 않았습니다.</p>}
  </div>;
}
export function askChange(data: ScreenProps["data"], ids: string[], action: string) {
  const names = usage(data, ids).map(item => item.label).join(", ");
  return window.confirm(action + (names ? " 영향받는 기능: " + names + "." : "") + " 계속할까요?");
}

function StatusBadge({ data, model }: { data: Configuration; model: RegisteredModel }) {
  return <span className={"badge " + statusTone(data, model)}>{statusLabel(data, model)}</span>;
}
const STATE_LABELS: Record<string, string> = { ready: "사용 가능", disabled: "비활성", misconfigured: "설정 오류", unconfirmed: "최신 상태 미확인" };
const location = (item: ModelProvider) => item.data_location === "local" ? "내부 처리" : "외부 처리";
const address = (url: string) => url.replace(/^https?:\/\//, "").replace(/\/+$/, "");
const when = (value: string | null | undefined) => value ? new Date(value).toLocaleString("ko-KR") : "";

/**
 * A connection ID made from the connection name, or from the API host when the name has no usable characters
 * (a name with Korean or other non-ASCII text), with -2, -3, ... when it is taken. The ID keys the models and the stored credential, so it is
 * fixed once registered.
 */
export function suggestedConnectionId(name: string, url: string, taken: string[]): string {
  const slug = (value: string) => value.trim().toLowerCase().replace(/[^a-z0-9._:-]+/g, "-").replace(/^[-.]+|[-.]+$/g, "").slice(0, 120);
  let host = "";
  try { host = new URL(url).hostname.replace(/\./g, "-"); } catch { host = ""; }
  const base = (/^[\x20-\x7e]+$/.test(name.trim()) ? slug(name) : "") || slug(host) || "connection";
  let id = base, next = 2;
  while (taken.includes(id)) id = base + "-" + next++;
  return id;
}

const emptyService = {
  idTouched: false, provider_id: "", display_name: "", provider_kind: "", base_url: "", credential: "",
  data_location: "external" as ModelProvider["data_location"], enabled: true,
};
function serviceFields(form: typeof emptyService) {
  return { display_name: form.display_name, provider_kind: form.provider_kind, base_url: form.base_url,
    data_location: form.data_location, enabled: form.enabled };
}
const modelsOf = (data: Configuration, provider: ModelProvider) => data.models.filter(model => model.provider_id === provider.provider_id);

export function ModelServices({ data, session, busy, perform, patch, navigate, openModel, initialService, saved }: ScreenProps & {
  initialService?: string; saved?: string;
}) {
  const [revision, setRevision] = useState<string>();
  const [editing, setEditing] = useState<string | null>();
  const [kinds, setKinds] = useState<string[]>([]);
  const [form, setForm] = useState(emptyService);
  const [notice, setNotice] = useState("");
  const [opened, setOpened] = useState<string | undefined>(initialService ?? (data.providers.length === 1 ? data.providers[0].provider_id : undefined));
  // A model registered from another connection's dialog opens that connection, where it is listed (R02).
  const savedService = data.models.find(item => item.model_id === saved)?.provider_id;
  const [shownSave, setShownSave] = useState<string>();
  if (saved && savedService && shownSave !== saved) { setShownSave(saved); setOpened(savedService); }
  const old = data.providers.find(item => item.provider_id === editing);
  const adapter = data.adapters.find(item => item.provider_kind === form.provider_kind);
  const groups = serviceGroups(data);
  const grouped = new Set(groups.flatMap(group => group.kinds));
  function open(item?: ModelProvider, allowed: string[] = data.adapters.map(adapter => adapter.provider_kind)) {
    setNotice("");
    setKinds(allowed);
    setEditing(item?.provider_id ?? null);
    setRevision(item?.updated_at);
    setForm(item ? { ...serviceFields({ ...item, credential: "", idTouched: true, provider_id: item.provider_id }), idTouched: true, provider_id: item.provider_id, credential: "" } :
      { ...emptyService, provider_kind: allowed[0] ?? "" });
  }
  const connectionId = editing !== null || form.idTouched ? form.provider_id :
    suggestedConnectionId(form.display_name, form.base_url, data.providers.map(item => item.provider_id));
  async function save(event: FormEvent) {
    event.preventDefault();
    setNotice("");
    if (busy) return;
    if (editing !== null && (!old || old.updated_at !== revision)) return setNotice("연결 설정이 변경되었습니다. 취소한 뒤 다시 수정하세요.");
    if (!idValid(connectionId) || !adapter) return setNotice("고급 설정의 연결 ID 또는 API 유형을 확인해 주세요.");
    if (editing === null && data.providers.some(item => item.provider_id === connectionId))
      return setNotice("이미 있는 연결 ID입니다. 고급 설정에서 연결 ID를 바꾸세요.");
    if (adapter.requires_credential && !form.credential && !old?.credential_ref)
      return setNotice("이 API 유형은 인증 정보가 필요합니다.");
    if (old && !askChange(data, modelsOf(data, old).map(model => model.model_id), "연결 설정을 변경합니다.")) return;
    const id = connectionId;
    if (await perform(async () => {
      const stored = await put<ModelProvider>(editing === null ? endpoint("/v1/model-providers", id, true) : serviceEditEndpoint(id, revision!), session,
        { provider: serviceFields(form), ...(form.credential ? { credential: form.credential } : {}) });
      // Shown at once; kept even if the full read that follows fails, with its models marked unconfirmed (R03).
      if (stored?.provider_id) patch(current => withProvider(current, stored));
    })) {
      setEditing(undefined); setForm(emptyService); setOpened(id);
    }
  }
  async function toggle(item: ModelProvider) {
    if (!askChange(data, modelsOf(data, item).map(model => model.model_id),
      item.enabled ? "API 연결을 비활성화합니다." : "API 연결을 활성화합니다.")) return;
    await perform(async () => {
      const stored = await put<ModelProvider>(endpoint("/v1/model-providers", item.provider_id) + "/enabled", session, { enabled: !item.enabled });
      if (stored?.provider_id) patch(current => withProvider(current, stored));
    });
  }
  const form_ = editing !== undefined && <form className="settings-panel settings-form" data-dirty="true" onSubmit={save}>
      <header className="settings-panel-head"><h3>{editing === null ? "새 API 연결" : (old?.display_name ?? editing) + " 연결 수정"}</h3></header>
      <div className="settings-panel-body">
        {notice && <p className="settings-alert" role="alert">{notice}</p>}
        {editing !== null && (!old || old.updated_at !== revision) && <p className="settings-alert">다른 변경이 반영되었습니다. 취소 후 다시 수정하세요.</p>}
        <fieldset disabled={busy} className="settings-fields"><div className="field-grid">
          <label>연결 이름<input required value={form.display_name} placeholder="예: 사내 AI Hub, Upstage"
            onChange={event => setForm({ ...form, display_name: event.target.value })}/></label>
          <label>API 유형<select required disabled={editing !== null} value={form.provider_kind} onChange={event => setForm({ ...form, provider_kind: event.target.value })}>
            {!adapter && <option value={form.provider_kind}>지원되지 않는 API 유형</option>}
            {(editing !== null ? data.adapters : kinds.flatMap(kind => data.adapters.filter(item => item.provider_kind === kind))).map(item => <option key={item.provider_kind} value={item.provider_kind}>{ADAPTER_LABELS[item.provider_kind] ?? item.provider_kind}</option>)}
          </select><small>{adapter ? "등록 가능한 모델: " + categories(data).filter(category => category.providerKind ? category.providerKind === adapter.provider_kind :
            adapter.model_types.some(spec => spec.model_type === category.modelType)).map(category => category.label).join(", ") : ""}</small></label>
          <label>데이터 처리 위치<select value={form.data_location} onChange={event => setForm({ ...form, data_location: event.target.value as ModelProvider["data_location"] })}>
            <option value="external">외부</option><option value="local">내부</option></select>
            <small>외부 전송이 제한된 문서는 내부 처리 연결만 씁니다.</small></label>
          <label className="wide">API 주소<input required type="url" value={form.base_url} onChange={event => setForm({ ...form, base_url: event.target.value })}/></label>
          <label className="wide">인증 정보{adapter?.requires_credential ? " *" : " (선택)"}<input type="password" autoComplete="new-password"
            required={!!adapter?.requires_credential && !old?.credential_ref} value={form.credential}
            placeholder={old?.credential_ref ? "비워 두면 기존 값 유지" : "API 키 등"} onChange={event => setForm({ ...form, credential: event.target.value })}/>
            <small>저장 후에는 다시 표시하지 않습니다.</small></label>
        </div>
        <details className="advanced">
          <summary>고급 설정</summary>
          <div className="field-grid">
            <label>연결 ID<input required disabled={editing !== null} pattern={ID_PATTERN} maxLength={128} value={connectionId}
              onChange={event => setForm({ ...form, provider_id: event.target.value, idTouched: true })}/>
              <small>{editing === null ? "모델과 인증 정보가 이 ID로 연결을 찾습니다. 연결 이름(한글이면 API 주소)에서 자동으로 만들며 등록 후에는 바꿀 수 없습니다." : "등록 후에는 바꿀 수 없습니다."}</small></label>
          </div>
          <label className="check"><input type="checkbox" checked={form.enabled} onChange={event => setForm({ ...form, enabled: event.target.checked })}/> 활성</label>
        </details>
        </fieldset>
        {old && <Uses data={data} ids={modelsOf(data, old).map(model => model.model_id)} navigate={navigate}/>}
      </div>
      <footer className="settings-panel-foot"><button type="button" className="secondary" disabled={busy}
        onClick={() => { setEditing(undefined); setForm(emptyService); }}>취소</button>
        <button className="primary" disabled={busy || (editing !== null && (!old || old.updated_at !== revision))}>{editing === null ? "등록" : "저장"}</button></footer>
    </form>;
  function row(item: ModelProvider, showKind: boolean) {
        const models = modelsOf(data, item);
        const expanded = opened === item.provider_id;
        return <article className="resource" key={item.provider_id} data-open={expanded} data-highlight={initialService === item.provider_id}>
          <button type="button" className="resource-head" aria-expanded={expanded} onClick={() => setOpened(expanded ? undefined : item.provider_id)}>
            <span className="resource-title"><strong>{item.display_name}</strong>
              <small className="mono">{address(item.base_url)}</small></span>
            <span className="resource-tags">
              {showKind && <span className="tag">{ADAPTER_LABELS[item.provider_kind] ?? item.provider_kind}</span>}
              <span className="tag">{location(item)}</span>
              <span className="tag">{models.length ? "모델 " + models.length + "개" : "등록 모델 없음"}</span>
              <span className={"badge " + (item.enabled ? "completed" : "")}>{item.enabled ? "활성" : "비활성"}</span>
            </span>
            <svg className="chevron" viewBox="0 0 20 20" aria-hidden="true"><path d="m6 8 4 4 4-4"/></svg>
          </button>
          {expanded && <div className="resource-body">
            <dl className="facts">
              <div><dt>API 주소</dt><dd className="mono">{item.base_url}</dd></div>
              <div><dt>인증 정보</dt><dd>{item.credential_ref ? "등록됨" : "없음"}</dd></div>
              <div><dt>연결 ID</dt><dd className="mono">{item.provider_id}</dd></div>
              <div><dt>연결 버전</dt><dd>{item.connection_version} · {when(item.updated_at)}</dd></div>
            </dl>
            <span className="field-label">이 연결로 등록한 모델</span>
            <div className="service-models">
              {categoriesOf(data, item).map(category => {
                const inCategory = models.filter(model => categoryOf(data, model) === category.key);
                return <section key={category.key} className="service-category">
                  <header><span>{category.label}<b>{inCategory.length}</b></span>
                    <button type="button" className="add-button" disabled={busy || editing !== undefined}
                      onClick={() => openModel({ category: category.key, providerId: item.provider_id })}>+ 추가</button></header>
                  {inCategory.length ? <ul>{inCategory.map(model => <li key={model.model_id}>
                    <button type="button" className="text-button" onClick={() => navigate("models", undefined, model.model_id)}>{model.display_name}</button>
                    <span className="mono hint">{apiNameOf(model)}</span><StatusBadge data={data} model={model}/></li>)}</ul> :
                    <p className="hint">등록된 모델이 없습니다.</p>}
                </section>;
              })}
            </div>
            <Uses data={data} ids={models.map(model => model.model_id)} navigate={navigate}/>
            <div className="resource-actions">
              <button className="secondary" disabled={busy || editing !== undefined} onClick={() => open(item)}>연결 수정</button>
              <button className="secondary" disabled={busy} onClick={() => void toggle(item)}>{item.enabled ? "비활성화" : "활성화"}</button>
              <button className="secondary danger" disabled={busy || models.length > 0} title={models.length ? "등록 모델이 있는 연결은 삭제할 수 없습니다." : ""}
                onClick={() => { if (askChange(data, [], "API 연결을 삭제합니다.")) void perform(async () => {
                  await remove(endpoint("/v1/model-providers", item.provider_id), session);
                  patch(current => ({ ...current, providers: current.providers.filter(value => value.provider_id !== item.provider_id) }));
                }); }}>삭제</button>
            </div>
          </div>}
        </article>;
  }
  const formKind = editing === null ? kinds[0] : old?.provider_kind;
  const others = data.providers.filter(item => !grouped.has(item.provider_kind));
  return <section className="settings-page">
    <header className="settings-page-head">
      <div><h2>API 연결</h2><p>모델을 호출할 API의 주소와 인증 정보입니다. 외부 업체와 사내 모델 서버를 모두 여기에 등록하고, 실제 모델은 모델 목록에서 이 연결을 골라 등록합니다.</p></div>
    </header>
    {groups.map(group => {
      const services = data.providers.filter(item => group.kinds.includes(item.provider_kind));
      return <section key={group.key} className="category">
        <header className="category-head">
          <div><h3>{group.label}<span className="count">{services.length}</span></h3>
            <p>API 유형: {group.kinds.map(kind => ADAPTER_LABELS[kind] ?? kind).join(", ")}</p></div>
          <button type="button" className="secondary add" disabled={busy || editing !== undefined}
            onClick={() => open(undefined, group.kinds)}>+ 연결 추가</button>
        </header>
        {form_ && formKind && group.kinds.includes(formKind) && form_}
        {services.length ? <div className="resource-list">{services.map(item => row(item, group.kinds.length > 1))}</div> :
          !(form_ && formKind && group.kinds.includes(formKind)) && <p className="category-note">등록된 연결이 없습니다.</p>}
      </section>;
    })}
    {others.length > 0 && <section className="category"><header className="category-head"><div><h3>지원되지 않는 API 유형</h3>
      <p>현재 어댑터가 없는 연결입니다. 모델을 등록할 수 없고 비활성화나 삭제만 할 수 있습니다.</p></div></header>
      <div className="resource-list">{others.map(item => row(item, true))}</div></section>}
  </section>;
}

/** Registered models by category: each category has its own add button and list (issue #45, 2.2). */
export function ModelList({ data, session, busy, perform, patch, navigate, openModel, initialService, initialModel, saved }: ScreenProps & {
  initialService?: string; initialModel?: string; saved?: string;
}) {
  const [filter, setFilter] = useState(initialService ?? "");
  const [stateFilter, setStateFilter] = useState("");
  const [opened, setOpened] = useState<string | undefined>(initialModel);
  const [checks, setChecks] = useState<Record<string, { version: number; enabled: boolean; checkedAt: string | null; message: string }>>({});
  const visibleModels = filterModels(data.models, { providerId: filter, state: stateFilter }, data);
  // A model just saved that the filters leave out is shown on its own, without changing the filters (R02).
  const hiddenSave = data.models.find(item => item.model_id === saved && !visibleModels.includes(item));
  const all = categories(data);
  const known = new Set(all.map(category => category.key));
  const others = visibleModels.filter(model => !known.has(categoryOf(data, model)));
  const groups = [...new Set(all.map(category => category.group))];
  async function validate(item: RegisteredModel) {
    const service = data.providers.find(value => value.provider_id === item.provider_id);
    const spec = data.adapters.find(value => value.provider_kind === service?.provider_kind);
    await perform(async () => {
      const response = await post<{ model: RegisteredModel; validation: Validation }>(endpoint("/v1/models", item.model_id) + "/validate", session);
      if (response?.model?.model_id) patch(current => withModel(current, response.model));
      if (response.model.model_version !== item.model_version || response.model.enabled !== item.enabled) return;
      setChecks(current => ({ ...current, [item.model_id]: {
        version: response.model.model_version, enabled: response.model.enabled, checkedAt: response.model.availability.checked_at,
        message: response.validation.ok ?
        (spec?.validation_kind === "connection" ? "설정과 API 접속 확인 (API 모델 목록 조회 성공)" :
          "설정 형식 확인. 이 API 유형은 문서나 질의를 보내지 않고는 접속을 시험할 수 없어 첫 호출 때 확인됩니다.") :
          response.validation.error?.message ?? "검증 실패" } }));
    });
  }
  async function toggle(item: RegisteredModel) {
    if (!askChange(data, [item.model_id], item.enabled ? "모델을 비활성화합니다." : "모델을 활성화합니다.")) return;
    if (await perform(async () => {
      const stored = await put<RegisteredModel>(endpoint("/v1/models", item.model_id) + "/enabled", session, { enabled: !item.enabled });
      if (stored?.model_id) patch(current => withModel(current, stored));
    })) setChecks({});
  }
  function row(item: RegisteredModel) {
    const expanded = opened === item.model_id;
    const check = checks[item.model_id];
    return <li key={item.model_id} className="model-row" data-open={expanded} data-highlight={initialModel === item.model_id}>
      <button type="button" className="model-row-head" aria-expanded={expanded} onClick={() => setOpened(expanded ? undefined : item.model_id)}>
        <span className="resource-title"><strong>{item.display_name}</strong><small className="mono">{item.model_id}</small></span>
        <span className="model-row-meta">{serviceName(data, item.provider_id)}<small className="mono">{apiNameOf(item)}</small></span>
        <StatusBadge data={data} model={item}/>
        <svg className="chevron" viewBox="0 0 20 20" aria-hidden="true"><path d="m6 8 4 4 4-4"/></svg>
      </button>
      {expanded && <div className="resource-body">
        {isUnconfirmed(data, item) && <p className="settings-alert">API 연결을 바꾼 뒤 최신 상태를 불러오지 못했습니다. 아래 지원 기능, 버전, 설정 해시는 변경 전 값입니다. 새로 고침으로 확인하세요.</p>}
        <dl className="facts">
          <div><dt>API 연결</dt><dd><button type="button" className="text-button" onClick={() => navigate("services", item.provider_id)}>{serviceName(data, item.provider_id)}</button></dd></div>
          <div><dt>지정 가능한 기능</dt><dd>{activeUses(data, item).join(", ") || "없음"}</dd></div>
          <div><dt>지원 기능</dt><dd>{item.capabilities.map(cap => CAPABILITY_LABELS[cap] ?? cap).join(", ") || "없음"}</dd></div>
          <div><dt>모델 버전</dt><dd>{item.model_version}{item.availability.checked_at ? " · 마지막 검증 " + when(item.availability.checked_at) : ""}</dd></div>
          {Object.entries(item.settings).map(([key, value]) => <div key={key}><dt>{FIELD_LABELS[key] ?? key}</dt><dd className="mono">{String(value)}</dd></div>)}
          <div><dt>설정 해시</dt><dd className="mono">{item.settings_hash}</dd></div>
        </dl>
        {item.availability.error && !isUnconfirmed(data, item) && <p className="settings-alert">{item.availability.error.message}</p>}
        {check?.version === item.model_version && check.enabled === item.enabled && check.checkedAt === item.availability.checked_at &&
          <p className="settings-ok" role="status">모델 검증: {check.message}</p>}
        <Uses data={data} ids={[item.model_id]} navigate={navigate}/>
        <div className="resource-actions">
          <button className="secondary" disabled={busy} onClick={() => void validate(item)}>모델 검증</button>
          <button className="secondary" disabled={busy} onClick={() => openModel({ model: item })}>수정</button>
          <button className="secondary" disabled={busy} onClick={() => void toggle(item)}>{item.enabled ? "비활성화" : "활성화"}</button>
          <button className="secondary danger" disabled={busy || usage(data, [item.model_id]).length > 0}
            title={usage(data, [item.model_id]).length ? "기능에 지정된 모델은 지정을 해제한 뒤 삭제할 수 있습니다." : ""}
            onClick={() => { if (askChange(data, [item.model_id], "모델을 삭제합니다.")) void perform(async () => {
                await remove(endpoint("/v1/models", item.model_id), session);
                patch(current => ({ ...current, models: current.models.filter(value => value.model_id !== item.model_id) }));
              }); }}>삭제</button>
        </div>
      </div>}
    </li>;
  }
  function category(item: Category, nested: boolean) {
    const models = visibleModels.filter(model => categoryOf(data, model) === item.key);
    const services = servicesFor(data, item);
    return <section key={item.key} className={nested ? "category nested" : "category"} id={"category-" + item.key}>
      <header className="category-head">
        <div><h3>{item.label}<span className="count">{data.models.filter(model => categoryOf(data, model) === item.key).length}</span></h3>
          <p>{nested ? (item.providerKind ? apiTypeName(item.providerKind) + " 유형의 연결로 등록합니다." : "") :
            CATEGORY_DESCRIPTIONS[item.modelType] ?? ""}</p></div>
        <button type="button" className="secondary add" disabled={busy || !services.length}
          title={services.length ? "" : "이 분류를 지원하는 API 연결이 없습니다."}
          onClick={() => openModel({ category: item.key, providerId: services.some(service => service.provider_id === filter) ? filter : undefined })}>+ {item.label} 추가</button>
      </header>
      {!services.length && <p className="category-note">이 분류를 지원하는 API 연결이 없습니다. <button type="button" className="text-button" onClick={() => navigate("services")}>API 연결 등록</button></p>}
      {models.length ? <ul className="model-rows">{models.map(row)}</ul> :
        services.length > 0 && <p className="category-note">{filter || stateFilter ? "조건에 맞는 모델이 없습니다." : "등록된 모델이 없습니다."}</p>}
    </section>;
  }
  return <section className="settings-page">
    <header className="settings-page-head">
      <div><h2>모델 목록</h2><p>분류별로 모델을 등록하고 관리합니다. 등록한 모델은 문서 처리, 검색 및 답변, 보안 판별 메뉴에서 기능에 지정합니다.</p></div>
    </header>
    <div className="filter-bar">
      <label>API 연결<select value={filter} onChange={event => setFilter(event.target.value)}><option value="">전체</option>
        {data.providers.map(item => <option key={item.provider_id} value={item.provider_id}>{item.display_name}</option>)}</select></label>
      <label>상태<select value={stateFilter} onChange={event => setStateFilter(event.target.value)}><option value="">전체</option>
        {Object.entries(STATE_LABELS).filter(([value]) => value !== "unconfirmed" || data.unconfirmed?.length || stateFilter === value).map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select></label>
      <span className="filter-summary">모델 {data.models.length}개{filter || stateFilter ? " 중 " + visibleModels.length + "개 표시" : ""}
        {(filter || stateFilter) && <button type="button" className="text-button" onClick={() => { setFilter(""); setStateFilter(""); }}>필터 해제</button>}</span>
    </div>
    {hiddenSave && <div className="settings-note" role="status">
      <p>방금 저장한 <strong>{hiddenSave.display_name}</strong>은(는) 현재 필터({[filter && serviceName(data, filter), stateFilter && STATE_LABELS[stateFilter]].filter(Boolean).join(", ")})에 맞지 않아 목록에 보이지 않습니다. 필터는 그대로 두었습니다.</p>
      <ul className="model-rows">{row(hiddenSave)}</ul></div>}
    {!data.providers.length && <div className="settings-empty"><strong>먼저 API 연결을 등록하세요.</strong>
      <p>모델은 API 연결(주소와 인증 정보)을 골라 등록합니다.</p><button type="button" className="secondary" onClick={() => navigate("services")}>API 연결로 이동</button></div>}
    {groups.map(group => {
      const members = all.filter(item => item.group === group);
      if (members.length === 1 && members[0].label === group) return category(members[0], false);
      const modelType = members[0].modelType;
      return <section key={group} className="category">
        <header className="category-head"><div><h3>{group}<span className="count">{data.models.filter(model => model.model_type === modelType).length}</span></h3>
          <p>{CATEGORY_DESCRIPTIONS[modelType] ?? ""}{modelType === "vlm" ? "" : " API 유형마다 입력 항목이 달라 따로 등록합니다."}</p></div></header>
        {members.map(member => category(member, true))}
      </section>;
    })}
    {others.length > 0 && <section className="category"><header className="category-head"><div><h3>지원되지 않는 분류</h3>
      <p>현재 어댑터가 선언하지 않는 유형입니다. 수정할 수 없고 비활성화나 삭제만 할 수 있습니다.</p></div></header>
      <ul className="model-rows">{others.map(row)}</ul></section>}
  </section>;
}
