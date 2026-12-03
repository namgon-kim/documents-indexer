import { useEffect, useId, useRef, useState } from "react";
import type { FormEvent } from "react";
import { put } from "../api";
import type { RegisteredModel } from "../api";
import { Uses, askChange } from "./ModelManagement";
import {
  ADAPTER_LABELS, CAPABILITY_LABELS, CATEGORY_DESCRIPTIONS, FIELD_HINTS, FIELD_LABELS, ID_PATTERN,
  categories, categoryOf, endpoint, fieldsFor, idValid, modelEditEndpoint, parseSettings, servicesFor, supportedPurposeNames, withModel,
} from "./configuration";
import type { ModelEditorRequest, ScreenProps } from "./configuration";

/**
 * The one model dialog. A new model is always registered in a category chosen before the dialog opens (the
 * category's add button on the model list, a service, or a function setting): the model type, and for a document
 * parser the adapter, are fixed, and only services that support them can be chosen.
 */
export function ModelEditor({ data, session, busy, perform, patch, navigate, request, onClose, onSaved, saving }: ScreenProps & {
  request: ModelEditorRequest; onClose: () => void; onSaved: (id: string) => void; saving: boolean;
}) {
  const original = request.model;
  const editing = original?.model_id ?? null;
  const revision = original ? { version: original.model_version, enabled: original.enabled } : undefined;
  const categoryKey = original ? categoryOf(data, original) : request.category;
  const category = categories(data).find(item => item.key === categoryKey);
  const services = category ? servicesFor(data, category) : [];
  const [form, setForm] = useState(() => original ? {
    model_id: original.model_id, provider_id: original.provider_id, provider_model_name: original.provider_model_name,
    display_name: original.display_name, enabled: original.enabled,
    values: Object.fromEntries(Object.entries(original.settings).map(([key, value]) => [key, String(value)])),
  } : {
    model_id: "", provider_model_name: "", display_name: "", enabled: true, values: {} as Record<string, string>,
    provider_id: services.some(item => item.provider_id === request.providerId) ? request.providerId! :
      services.length === 1 ? services[0].provider_id : "",
  });
  const [notice, setNotice] = useState("");
  const dialog = useRef<HTMLDialogElement>(null);
  const title = useId();
  useEffect(() => {
    const node = dialog.current;
    if (node && !node.open) node.showModal?.();
    return () => { if (node?.open) node.close(); };
  }, []);
  const modelType = original?.model_type ?? category?.modelType ?? "";
  const provider = data.providers.find(item => item.provider_id === form.provider_id);
  // The fields follow the API type: with no service chosen yet they are shown when every candidate shares one, so
  // the dialog looks the same whether it was opened from a service or from the model list.
  const kinds = [...new Set(services.map(item => item.provider_kind))];
  const kind = provider?.provider_kind ?? (kinds.length === 1 ? kinds[0] : undefined);
  const adapter = data.adapters.find(item => item.provider_kind === kind);
  const type = adapter?.model_types.find(item => item.model_type === modelType);
  const fields = type ? fieldsFor(type, kind) : [];
  const old = data.models.find(item => item.model_id === editing);
  const conflict = editing !== null && (!old || !revision || old.model_version !== revision.version || old.enabled !== revision.enabled);
  const label = category?.label ?? modelType;
  async function save(event: FormEvent) {
    event.preventDefault(); setNotice("");
    if (busy) return;
    if (conflict) return setNotice("모델 설정이 변경되었습니다. 닫은 뒤 다시 수정하세요.");
    if (!type || !provider) return setNotice("모델 서비스를 선택해 주세요.");
    if (!idValid(form.model_id)) return setNotice("모델 ID는 영문, 숫자, . _ : - 만 쓸 수 있습니다.");
    if (editing === null && data.models.some(item => item.model_id === form.model_id)) return setNotice("이미 등록된 모델 ID입니다.");
    let settings: RegisteredModel["settings"];
    try { settings = parseSettings({ ...type, settings: fields }, form.values); } catch (error) { return setNotice((error as Error).message); }
    const name = modelType === "embedding" ? form.provider_model_name || String(settings.document_model ?? "") : form.provider_model_name;
    if (!name.trim()) return setNotice("API 모델 이름을 입력해 주세요.");
    if (old && !askChange(data, [old.model_id], "모델 설정을 변경합니다.")) return;
    if (await perform(async () => {
      let saved: RegisteredModel;
      try {
        saved = await put<RegisteredModel>(editing === null ? endpoint("/v1/models", form.model_id, true) :
          modelEditEndpoint(form.model_id, revision!.version, revision!.enabled), session, { model: {
          provider_id: form.provider_id, model_type: modelType, display_name: form.display_name,
          provider_model_name: name, settings, enabled: form.enabled,
        } });
      } catch (error) {
        setNotice(error instanceof Error ? error.message : "모델 저장에 실패했습니다.");
        throw error;
      }
      // Shown at once with the models already listed; the full read that follows replaces it.
      if (saved?.model_id) patch(current => withModel(current, saved));
    })) onSaved(form.model_id);
  }
  const set = (change: Partial<typeof form>) => setForm(current => ({ ...current, ...change }));
  return <dialog ref={dialog} className="model-dialog" aria-labelledby={title}
    onCancel={event => { event.preventDefault(); if (!saving) onClose(); }}>
    <form data-dirty="true" onSubmit={save}>
      <header className="model-dialog-head">
        <div><span className="eyebrow">{category?.group && category.group !== label ? category.group : editing === null ? "모델 추가" : "모델 수정"}</span>
          <h3 id={title}>{editing === null ? label + " 추가" : old?.display_name ?? editing}</h3>
          <p className="hint">{category ? CATEGORY_DESCRIPTIONS[category.modelType] ?? "" : ""}</p></div>
        <button type="button" className="icon-button" disabled={saving} onClick={onClose} aria-label="닫기">
          <svg viewBox="0 0 20 20" aria-hidden="true"><path d="m5 5 10 10M15 5 5 15"/></svg></button>
      </header>
      <div className="model-dialog-body">
        {notice && <p className="settings-alert" role="alert">{notice}</p>}
        {conflict && <p className="settings-alert">다른 변경이 먼저 반영되었습니다. 닫은 뒤 다시 수정하세요.</p>}
        {!category ? <p className="settings-alert">지원되지 않는 모델 분류입니다.</p> : !services.length ?
          <div className="settings-empty"><strong>{label}을(를) 지원하는 모델 서비스가 없습니다.</strong>
            <p>{category.providerKind ? (ADAPTER_LABELS[category.providerKind] ?? category.providerKind) + " API 유형의" : "이 분류를 지원하는 API 유형의"} 모델 서비스를 먼저 등록하세요.</p>
            <button type="button" className="secondary" onClick={() => { onClose(); navigate("services"); }}>모델 서비스로 이동</button></div> :
        <fieldset disabled={busy} className="settings-fields">
          <div className="field-grid">
            <label className="wide">모델 서비스<select required disabled={editing !== null} value={form.provider_id}
              onChange={event => set({ provider_id: event.target.value, values: {} })}>
              <option value="">서비스를 선택하세요</option>
              {services.map(item => <option key={item.provider_id} value={item.provider_id}>{item.display_name} · {ADAPTER_LABELS[item.provider_kind] ?? item.provider_kind}{item.enabled ? "" : " (비활성)"}</option>)}
            </select></label>
            <label>표시 이름<input required value={form.display_name} onChange={event => set({ display_name: event.target.value })}/></label>
            <label>모델 ID<input required disabled={editing !== null} maxLength={128} pattern={ID_PATTERN} value={form.model_id}
              onChange={event => set({ model_id: event.target.value })}/><small>기능 설정이 이 ID로 모델을 참조합니다. 등록 후 바꿀 수 없습니다.</small></label>
            {modelType !== "embedding" && <label className="wide">API 모델 이름<input required value={form.provider_model_name}
              onChange={event => set({ provider_model_name: event.target.value })}/><small>모델 서비스 API에 보내는 모델 이름입니다.</small></label>}
          </div>
          {type && fields.length > 0 && <section className="field-section"><h4>상세 설정</h4>
            <div className="field-grid">
              {fields.map(field => <label key={field.key}>{FIELD_LABELS[field.key] ?? field.key}{field.required ? " *" : ""}
                {field.types.includes("bool") ? <select required={field.required} value={form.values[field.key] ?? ""}
                  onChange={event => set({ values: { ...form.values, [field.key]: event.target.value } })}><option value="">선택 안 함</option>
                  <option value="true">예</option><option value="false">아니요</option></select> :
                  <input required={field.required} type={field.types.includes("int") || field.types.includes("float") ? "number" : "text"}
                    min={field.types.includes("int") ? 1 : undefined} step={field.types.includes("int") ? 1 : field.types.includes("float") ? "any" : undefined}
                    value={form.values[field.key] ?? ""} onChange={event => {
                      const values = { ...form.values };
                      if (event.target.value === "" && !field.required) delete values[field.key]; else values[field.key] = event.target.value;
                      set({ values });
                    }}/>}
                {FIELD_HINTS[field.key] && <small>{FIELD_HINTS[field.key]}</small>}</label>)}
            </div>
            {modelType === "embedding" && <p className="hint">문서 인코더 이름이 등록용 API 모델 이름이 됩니다. 실제 호출에는 두 인코더 설정을 씁니다.</p>}
          </section>}
          {type && <dl className="model-facts">
            <div><dt>지원 기능</dt><dd>{type.capabilities.map(cap => CAPABILITY_LABELS[cap] ?? cap).join(", ")}</dd></div>
            <div><dt>지정 가능한 기능</dt><dd>{supportedPurposeNames(data, { model_type: modelType, capabilities: type.capabilities }).join(", ") || "없음"}</dd></div>
          </dl>}
          <label className="check"><input type="checkbox" checked={form.enabled} onChange={event => set({ enabled: event.target.checked })}/> 활성</label>
          {editing === null && <p className="hint">등록만으로 기본 모델이 바뀌지는 않습니다. 기능별 설정에서 지정하세요.</p>}
        </fieldset>}
        {old && <Uses data={data} ids={[old.model_id]} navigate={navigate}/>}
      </div>
      <footer className="model-dialog-foot">
        <button type="button" className="secondary" disabled={saving} onClick={onClose}>취소</button>
        <button className="primary" disabled={busy || !type || conflict}>{editing === null ? "등록" : "저장"}</button>
      </footer>
    </form>
  </dialog>;
}
