import { useState } from "react";
import type { FormEvent } from "react";
import { post, put, remove } from "../api";
import type { ModelProvider, RegisteredModel, Validation } from "../api";
import {
  ADAPTER_LABELS, CAPABILITY_LABELS, FIELD_LABELS, ID_PATTERN, TYPE_LABELS,
  activeUses, endpoint, filterModels, idValid, serviceEditEndpoint, serviceName, statusLabel, usage,
} from "./configuration";
import type { ScreenProps } from "./configuration";

export function Uses({ data, ids, navigate }: Pick<ScreenProps, "data" | "navigate"> & { ids: string[] }) {
  const used = usage(data, ids);
  return <div className="settings-uses"><strong>기본·대체 모델 지정</strong>
    {used.length ? used.map(item => <div key={item.task}>
      {item.page ? <button type="button" className="text-button" onClick={() => navigate(item.page!)}>{item.label}</button> :
        <span>{item.label} (현재 미지원 작업)</span>}
      <span className="hint"> · {item.names.join(", ")} · {item.primary ? "기본 모델 포함" : "대체 모델"}</span>
    </div>) : <p className="hint">기본·대체 모델로 지정된 기능이 없습니다.</p>}
  </div>;
}
export function askChange(data: ScreenProps["data"], ids: string[], action: string) {
  const names = usage(data, ids).map(item => item.label).join(", ");
  return window.confirm(action + (names ? " 영향받는 기능: " + names + "." : "") + " 계속할까요?");
}

const emptyService = {
  provider_id: "", display_name: "", provider_kind: "", base_url: "", credential: "",
  data_location: "external" as ModelProvider["data_location"], enabled: true,
};
function serviceFields(form: typeof emptyService) {
  return { display_name: form.display_name, provider_kind: form.provider_kind, base_url: form.base_url,
    data_location: form.data_location, enabled: form.enabled };
}

export function ModelServices({ data, session, busy, perform, navigate, openModel, initialService }: ScreenProps & { initialService?: string }) {
  const [revision, setRevision] = useState<string>();
  const [editing, setEditing] = useState<string | null>();
  const [form, setForm] = useState(emptyService);
  const [notice, setNotice] = useState("");
  const [checked, setChecked] = useState<Record<string, { revision: string; message: string }>>({});
  const old = data.providers.find(item => item.provider_id === editing);
  const adapter = data.adapters.find(item => item.provider_kind === form.provider_kind);
  function open(item?: ModelProvider) {
    setNotice("");
    setEditing(item?.provider_id ?? null);
    setRevision(item?.updated_at);
    setForm(item ? { ...serviceFields({ ...item, credential: "" }), provider_id: item.provider_id, credential: "" } :
      { ...emptyService, provider_kind: data.adapters[0]?.provider_kind ?? "" });
  }
  async function save(event: FormEvent) {
    event.preventDefault();
    setNotice("");
    if (busy) return;
    if (editing !== null && (!old || old.updated_at !== revision)) return setNotice("서비스 설정이 변경되었습니다. 취소한 뒤 다시 수정하세요.");
    if (!idValid(form.provider_id) || !adapter) return setNotice("서비스 식별자 또는 API 유형을 확인해 주세요.");
    if (editing === null && data.providers.some(item => item.provider_id === form.provider_id))
      return setNotice("이미 등록된 서비스 식별자입니다.");
    if (adapter.requires_credential && !form.credential && !old?.credential_ref)
      return setNotice("이 API 유형은 인증 정보가 필요합니다.");
    if (old && !askChange(data, data.models.filter(model => model.provider_id === old.provider_id).map(model => model.model_id),
      "연결 설정을 변경합니다.")) return;
    if (await perform(async () => {
      await put(editing === null ? endpoint("/v1/model-providers", form.provider_id, true) : serviceEditEndpoint(form.provider_id, revision!), session,
        { provider: serviceFields(form), ...(form.credential ? { credential: form.credential } : {}) });
    })) {
      setEditing(undefined); setForm(emptyService); setChecked({});
    }
  }
  async function validate(item: ModelProvider) {
    const spec = data.adapters.find(value => value.provider_kind === item.provider_kind);
    await perform(async () => {
      const result = await post<{ provider: ModelProvider; validation: Validation }>(endpoint("/v1/model-providers", item.provider_id) + "/validate", session);
      const message = result.validation.ok ? (spec?.validation_kind === "connection" ?
        "API 목록 조회 성공 · 개별 모델 호출은 미확인" : "설정 검사 통과 · 실제 연결 및 호출은 미확인") :
        result.validation.error?.message ?? "확인 실패";
      if (result.provider.updated_at === item.updated_at) setChecked(current => ({ ...current,
        [item.provider_id]: { revision: item.updated_at, message } }));
    });
  }
  async function toggle(item: ModelProvider) {
    if (!askChange(data, data.models.filter(model => model.provider_id === item.provider_id).map(model => model.model_id),
      item.enabled ? "모델 서비스를 비활성화합니다." : "모델 서비스를 활성화합니다.")) return;
    if (await perform(async () => {
      await put(endpoint("/v1/model-providers", item.provider_id) + "/enabled", session, { enabled: !item.enabled });
    })) setChecked({});
  }
  return <section className="card settings-screen">
    <div className="section-heading"><div><h2>모델 서비스</h2><p className="hint">모델이 공통으로 사용하는 API 주소와 인증 정보를 관리합니다.</p></div>
      <button className="primary" disabled={busy || editing !== undefined || !data.adapters.length} onClick={() => open()}>서비스 추가</button></div>
    {editing !== undefined && <form className="settings-editor" data-dirty="true" onSubmit={save}>
      <h3>{editing === null ? "서비스 등록" : "서비스 수정"}</h3>
      {notice && <p className="settings-inline-notice" role="alert">{notice}</p>}
      {editing !== null && (!old || old.updated_at !== revision) && <p className="settings-inline-notice">다른 변경이 반영되었습니다. 취소 후 다시 수정하세요.</p>}
      <fieldset disabled={busy} className="settings-form-fields"><div className="settings-grid">
        <label>서비스 별칭<input required value={form.display_name} onChange={event => setForm({ ...form, display_name: event.target.value })}/></label>
        <label>서비스 식별자<input required disabled={editing !== null} pattern={ID_PATTERN} maxLength={128} value={form.provider_id}
          onChange={event => setForm({ ...form, provider_id: event.target.value })}/></label>
        <label>API 유형<select required value={form.provider_kind} onChange={event => setForm({ ...form, provider_kind: event.target.value })}>
          {!adapter && <option value={form.provider_kind}>지원되지 않는 API 유형</option>}
          {data.adapters.map(item => <option key={item.provider_kind} value={item.provider_kind}>{ADAPTER_LABELS[item.provider_kind] ?? item.provider_kind}</option>)}
        </select></label>
        <label>API 주소<input required type="url" value={form.base_url} onChange={event => setForm({ ...form, base_url: event.target.value })}/></label>
        <label>데이터 처리 위치<select value={form.data_location} onChange={event => setForm({ ...form, data_location: event.target.value as ModelProvider["data_location"] })}>
          <option value="external">외부</option><option value="local">내부</option></select>
          <small className="hint">외부 전송 제한 정책에 사용됩니다.</small></label>
        <label>인증 정보{adapter?.requires_credential ? " (필수)" : " (선택)"}<input type="password" autoComplete="new-password"
          required={!!adapter?.requires_credential && !old?.credential_ref} value={form.credential}
          placeholder={old?.credential_ref ? "비워 두면 기존 값 유지" : "API Key 등"} onChange={event => setForm({ ...form, credential: event.target.value })}/></label>
        <label className="check"><input type="checkbox" checked={form.enabled} onChange={event => setForm({ ...form, enabled: event.target.checked })}/> 활성</label>
      </div>
      </fieldset>
      {old && <Uses data={data} ids={data.models.filter(model => model.provider_id === old.provider_id).map(model => model.model_id)} navigate={navigate}/>}
      <div className="actions"><button className="primary" disabled={busy || (editing !== null && (!old || old.updated_at !== revision))}>저장</button><button type="button" className="secondary" disabled={busy}
        onClick={() => { setEditing(undefined); setForm(emptyService); }}>취소</button></div>
    </form>}
    {!data.providers.length && <div className="empty-state"><strong>등록된 모델 서비스가 없습니다.</strong><p>서비스를 추가한 다음 모델을 등록하세요.</p></div>}
    {data.providers.map(item => {
      const models = data.models.filter(model => model.provider_id === item.provider_id);
      return <article className="settings-resource" key={item.provider_id} data-highlight={initialService === item.provider_id}>
        <div className="section-heading"><div><h3>{item.display_name}</h3><p className="hint">{ADAPTER_LABELS[item.provider_kind] ?? item.provider_kind} · {item.data_location === "local" ? "내부" : "외부"}</p></div>
          <span className="pill">{item.enabled ? "활성" : "비활성"}</span></div>
        <p className="hint settings-wrap">{item.base_url} · 인증 정보 {item.credential_ref ? "등록됨" : "없음"}</p>
        <p className="hint">서비스 식별자 {item.provider_id} · 연결 버전 {item.connection_version} · {new Date(item.updated_at).toLocaleString("ko-KR")}</p>
        {checked[item.provider_id]?.revision === item.updated_at && <p className="hint" role="status">마지막 연결 확인 요청: {checked[item.provider_id].message}</p>}
        <div className="settings-uses"><strong>등록된 모델 ({models.length})</strong>
          {models.map(model => <div key={model.model_id}><button type="button" className="text-button" onClick={() => navigate("models", item.provider_id, model.model_id)}>{model.display_name}</button> <span className="hint">· {TYPE_LABELS[model.model_type] ?? model.model_type} · {statusLabel(model)}</span></div>)}
          <div className="actions"><button type="button" className="secondary" disabled={busy || editing !== undefined || !data.adapters.some(adapter => adapter.provider_kind === item.provider_kind && adapter.model_types.length > 0)} onClick={() => openModel({ providerId: item.provider_id })}>모델 추가</button>
          <button type="button" className="text-button" onClick={() => navigate("models", item.provider_id)}>이 서비스의 모델 관리</button></div>
        </div>
        <Uses data={data} ids={models.map(model => model.model_id)} navigate={navigate}/>
        <div className="actions"><button className="secondary" disabled={busy} onClick={() => void validate(item)}>연결 확인</button>
          <button className="secondary" disabled={busy || editing !== undefined} onClick={() => open(item)}>수정</button>
          <button className="secondary" disabled={busy} onClick={() => void toggle(item)}>{item.enabled ? "비활성화" : "활성화"}</button>
          <button className="secondary" disabled={busy || models.length > 0} title={models.length ? "등록 모델이 있는 서비스는 삭제할 수 없습니다." : ""}
            onClick={() => { if (askChange(data, [], "모델 서비스를 삭제합니다.")) void perform(async () => { await remove(endpoint("/v1/model-providers", item.provider_id), session); }); }}>삭제</button>
        </div>
      </article>;
    })}
  </section>;
}

export function ModelList({ data, session, busy, perform, navigate, openModel, initialService, initialModel }: ScreenProps & { initialService?: string; initialModel?: string }) {
  const [filter, setFilter] = useState(initialService ?? "");
  const [typeFilter, setTypeFilter] = useState("");
  const [stateFilter, setStateFilter] = useState("");
  const [checks, setChecks] = useState<Record<string, { version: number; enabled: boolean; checkedAt: string | null; message: string }>>({});
  const choices = [...new Set([...data.adapters.flatMap(item => item.model_types.map(spec => spec.model_type)),
    ...data.models.map(item => item.model_type)])];
  const visibleModels = filterModels(data.models, { providerId: filter, modelType: typeFilter, state: stateFilter });
  async function validate(item: RegisteredModel) {
    const service = data.providers.find(value => value.provider_id === item.provider_id);
    const spec = data.adapters.find(value => value.provider_kind === service?.provider_kind);
    await perform(async () => {
      const response = await post<{ model: RegisteredModel; validation: Validation }>(endpoint("/v1/models", item.model_id) + "/validate", session);
      if (response.model.model_version !== item.model_version || response.model.enabled !== item.enabled) return;
      setChecks(current => ({ ...current, [item.model_id]: {
        version: response.model.model_version, enabled: response.model.enabled, checkedAt: response.model.availability.checked_at,
        message: response.validation.ok ?
        (spec?.validation_kind === "connection" ? "설정 검사 및 API 목록 조회 성공 · 개별 모델 호출 미확인" :
          "설정 검사 통과 · 실제 연결 및 호출 미확인") : response.validation.error?.message ?? "검증 실패" } }));
    });
  }
  async function toggle(item: RegisteredModel) {
    if (!askChange(data, [item.model_id], item.enabled ? "모델을 비활성화합니다." : "모델을 활성화합니다.")) return;
    if (await perform(async () => {
      await put(endpoint("/v1/models", item.model_id) + "/enabled", session, { enabled: !item.enabled });
    })) setChecks({});
  }
  return <section className="card settings-screen">
    <div className="section-heading"><div><h2>모델 목록</h2><p className="hint">모든 서비스의 등록 모델을 한곳에서 조회·수정·검증하고 기능별 사용처를 확인합니다.</p></div>
      <button className="primary" disabled={busy || !data.providers.length} onClick={() => openModel({ providerId: filter || undefined, modelType: typeFilter || undefined })}>모델 추가</button></div>
    {!data.providers.length && <p className="hint">먼저 <button className="text-button" onClick={() => navigate("services")}>모델 서비스</button>를 등록하세요.</p>}
    <div className="settings-grid">
      <label>서비스<select value={filter} onChange={event => setFilter(event.target.value)}><option value="">모든 서비스</option>
        {data.providers.map(item => <option key={item.provider_id} value={item.provider_id}>{item.display_name}</option>)}</select></label>
      <label>모델 용도<select value={typeFilter} onChange={event => setTypeFilter(event.target.value)}><option value="">모든 용도</option>
        {choices.map(item => <option key={item} value={item}>{TYPE_LABELS[item] ?? item}</option>)}</select></label>
      <label>상태<select value={stateFilter} onChange={event => setStateFilter(event.target.value)}><option value="">모든 상태</option>
        <option value="ready">사용 가능</option><option value="disabled">비활성</option><option value="misconfigured">설정 오류</option></select></label>
    </div>
    <div className="settings-list-summary"><span>등록 모델 {data.models.length}개 · 표시 {visibleModels.length}개</span>
      {(filter || typeFilter || stateFilter) && <button type="button" className="text-button" onClick={() => { setFilter(""); setTypeFilter(""); setStateFilter(""); }}>전체 모델 보기</button>}
    </div>
    {choices.filter(choice => !typeFilter || choice === typeFilter).map(choice => {
      const models = visibleModels.filter(item => item.model_type === choice);
      return models.length > 0 && <div key={choice}><h3 className="settings-category">{TYPE_LABELS[choice] ?? choice}</h3>
        {models.map(item => <article className="settings-resource" key={item.model_id} data-highlight={initialModel === item.model_id}>
          <div className="section-heading"><div><h3>{item.display_name}</h3><p className="hint"><button type="button" className="text-button" onClick={() => navigate("services", item.provider_id)}>{serviceName(data, item.provider_id)}</button> · {item.provider_model_name}</p></div>
            <span className="pill">{statusLabel(item)}</span></div>
          <p className="hint">지정 가능한 용도: {activeUses(data, item).join(", ") || "현재 지원되는 실행 기능 없음"}</p>
          <p className="hint">지원 기능: {item.capabilities.map(cap => CAPABILITY_LABELS[cap] ?? cap).join(", ") || "없음"}</p>
          <p className="hint">모델 ID {item.model_id} · 버전 {item.model_version}{item.availability.checked_at ? " · " + new Date(item.availability.checked_at).toLocaleString("ko-KR") : ""}</p>
          {item.availability.error && <p className="settings-inline-notice">{item.availability.error.message}</p>}
          {checks[item.model_id]?.version === item.model_version && checks[item.model_id]?.enabled === item.enabled &&
            checks[item.model_id]?.checkedAt === item.availability.checked_at && <p className="hint" role="status">마지막 모델 검증 요청: {checks[item.model_id].message}</p>}
          <details><summary>모델 상세 정보</summary>
            <p className="hint settings-wrap">설정 해시: {item.settings_hash}</p>
            {Object.entries(item.settings).map(([key, value]) => <p className="hint settings-wrap" key={key}>{FIELD_LABELS[key] ?? key}: {String(value)}</p>)}
            <p className="hint">확인 기록은 연결 확인을 포함하며 개별 모델 실행 성공을 보장하지 않습니다.</p>
          </details>
          <Uses data={data} ids={[item.model_id]} navigate={navigate}/>
          <div className="actions"><button className="secondary" disabled={busy} onClick={() => void validate(item)}>모델 검증</button>
            <button className="secondary" disabled={busy} onClick={() => openModel({ model: item })}>수정</button>
            <button className="secondary" disabled={busy} onClick={() => void toggle(item)}>{item.enabled ? "비활성화" : "활성화"}</button>
            <button className="secondary" disabled={busy || usage(data, [item.model_id]).length > 0}
              onClick={() => { if (askChange(data, [item.model_id], "모델을 삭제합니다.")) void perform(async () => { await remove(endpoint("/v1/models", item.model_id), session); }); }}>삭제</button></div>
        </article>)}</div>;
    })}
    {!visibleModels.length && <div className="empty-state"><strong>{data.models.length ? "선택한 조건에 해당하는 모델이 없습니다." : "등록된 모델이 없습니다."}</strong>{data.models.length > 0 && <p>위의 전체 모델 보기에서 필터를 초기화할 수 있습니다.</p>}</div>}
  </section>;
}
