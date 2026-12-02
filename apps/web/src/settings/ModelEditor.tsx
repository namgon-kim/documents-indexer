import { useEffect, useId, useRef, useState } from "react";
import type { FormEvent } from "react";
import { put } from "../api";
import type { RegisteredModel } from "../api";
import { Uses, askChange } from "./ModelManagement";
import {
  ADAPTER_LABELS, CAPABILITY_LABELS, FIELD_HINTS, FIELD_LABELS, ID_PATTERN, TYPE_LABELS,
  endpoint, idValid, modelEditEndpoint, parseSettings, providersForPurpose, providerForPurpose,
  purposeTypes, supportedPurposeNames,
} from "./configuration";
import type { ModelEditorRequest, ScreenProps } from "./configuration";

const emptyModel = { model_id: "", provider_id: "", model_type: "", provider_model_name: "", display_name: "", enabled: true,
  values: {} as Record<string, string> };

export function ModelEditor({ data, session, busy, perform, navigate, request, onClose, onSaved, saving }: ScreenProps & {
  request: ModelEditorRequest; onClose: () => void; onSaved: (id: string) => void; saving: boolean;
}) {
  const original = request.model;
  const editing = original?.model_id ?? null;
  const revision = original ? { version: original.model_version, enabled: original.enabled } : undefined;
  const [form, setForm] = useState(() => original ? {
    model_id: original.model_id, provider_id: original.provider_id, model_type: original.model_type,
    provider_model_name: original.provider_model_name, display_name: original.display_name, enabled: original.enabled,
    values: Object.fromEntries(Object.entries(original.settings).map(([key, value]) => [key, String(value)])),
  } : { ...emptyModel, model_type: request.modelType ?? "", provider_id: request.modelType ?
    providerForPurpose(data, request.modelType, request.providerId ?? "") : request.providerId ?? "" });
  const [notice, setNotice] = useState("");
  const dialog = useRef<HTMLDialogElement>(null);
  const title = useId();
  useEffect(() => {
    const node = dialog.current;
    if (node && !node.open) node.showModal();
    return () => { if (node?.open) node.close(); };
  }, []);
  const provider = data.providers.find(item => item.provider_id === form.provider_id);
  const adapter = data.adapters.find(item => item.provider_kind === provider?.provider_kind);
  const type = adapter?.model_types.find(item => item.model_type === form.model_type);
  const old = data.models.find(item => item.model_id === editing);
  const conflict = editing !== null && (!old || !revision || old.model_version !== revision.version || old.enabled !== revision.enabled);
  const choices = purposeTypes(data);
  const providers = providersForPurpose(data, form.model_type);
  const selectedUnsupported = !!form.provider_id && !providers.some(item => item.provider_id === form.provider_id);
  function changePurpose(model_type: string) {
    setNotice("");
    setForm(current => ({ ...current, model_type, provider_id: providerForPurpose(data, model_type, current.provider_id),
      values: {}, provider_model_name: "" }));
  }
  function changeProvider(provider_id: string) {
    setNotice("");
    setForm(current => ({ ...current, provider_id, values: {}, provider_model_name: "" }));
  }
  async function save(event: FormEvent) {
    event.preventDefault(); setNotice("");
    if (busy) return;
    if (conflict) return setNotice("모델 설정이 변경되었습니다. 취소한 뒤 다시 수정하세요.");
    if (!type || !idValid(form.model_id)) return setNotice("모델 ID 및 지원되는 모델 용도를 확인해 주세요.");
    if (editing === null && data.models.some(item => item.model_id === form.model_id)) return setNotice("이미 등록된 모델 ID입니다.");
    let settings: RegisteredModel["settings"];
    try { settings = parseSettings(type, form.values); } catch (error) { return setNotice((error as Error).message); }
    const name = form.model_type === "embedding" ? form.provider_model_name || String(settings.document_model ?? "") : form.provider_model_name;
    if (!name.trim()) return setNotice("API 모델 이름을 입력해 주세요.");
    if (old && !askChange(data, [old.model_id], "모델 설정을 변경합니다.")) return;
    if (await perform(async () => {
      try { await put(editing === null ? endpoint("/v1/models", form.model_id, true) :
        modelEditEndpoint(form.model_id, revision!.version, revision!.enabled), session, { model: {
        provider_id: form.provider_id, model_type: form.model_type, display_name: form.display_name,
        provider_model_name: name, settings, enabled: form.enabled,
      } }); } catch (error) {
        setNotice(error instanceof Error ? error.message : "모델 저장에 실패했습니다.");
        throw error;
      }
    })) onSaved(form.model_id);
  }
  return <dialog ref={dialog} className="settings-model-dialog" aria-labelledby={title}
    onCancel={event => { event.preventDefault(); if (!saving) onClose(); }}>
    <form className="settings-editor" data-dirty="true" onSubmit={save}>
      <div className="section-heading"><div><h3 id={title}>{editing === null ? "모델 등록" : "모델 수정"}</h3>
        <p className="hint">모델 용도를 먼저 선택한 후 해당 용도를 지원하는 서비스를 선택하세요.</p></div>
        <button type="button" className="secondary" disabled={saving} onClick={onClose} aria-label="닫기">닫기</button></div>
      {notice && <p className="settings-inline-notice" role="alert">{notice}</p>}
      {conflict && <p className="settings-inline-notice">다른 변경이 반영되었습니다. 취소 후 다시 수정하세요.</p>}
      <fieldset disabled={busy} className="settings-form-fields"><div className="settings-grid">
        <label>모델 용도<select required value={form.model_type} onChange={event => changePurpose(event.target.value)}>
          <option value="">용도를 선택하세요</option>
          {form.model_type && !choices.includes(form.model_type) && <option value={form.model_type}>지원되지 않는 모델 유형 ({form.model_type})</option>}
          {choices.map(item => <option key={item} value={item}>{TYPE_LABELS[item] ?? item}</option>)}
        </select></label>
        <label>모델 서비스<select required disabled={!form.model_type} value={form.provider_id} onChange={event => changeProvider(event.target.value)}>
          <option value="">{form.model_type ? "서비스를 선택하세요" : "용도를 먼저 선택하세요"}</option>
          {selectedUnsupported && <option disabled={!!form.model_type} value={form.provider_id}>{provider?.display_name ?? form.provider_id}{form.model_type ? " (미지원)" : ""}</option>}
          {providers.map(item => <option key={item.provider_id} value={item.provider_id}>{item.display_name} · {ADAPTER_LABELS[item.provider_kind] ?? item.provider_kind}{item.enabled ? "" : " (비활성)"}</option>)}
        </select></label>
      </div>
      {form.model_type && !providers.length && <p className="settings-inline-notice">이 용도를 지원하는 모델 서비스가 없습니다. 모델 서비스에서 호환 API를 먼저 등록하세요.</p>}
      {type && <>
        <p className="hint">연결 가능한 기능: {supportedPurposeNames(data, type).join(", ") || "현재 지원되는 실행 기능 없음"} · 등록만으로 기본 모델이 지정되지는 않습니다.</p>
        <div className="settings-grid">
        <label>모델 이름<input required value={form.display_name} onChange={event => setForm({ ...form, display_name: event.target.value })}/></label>
        <label>모델 ID<input required disabled={editing !== null} maxLength={128} pattern={ID_PATTERN} value={form.model_id} onChange={event => setForm({ ...form, model_id: event.target.value })}/></label>
        {form.model_type !== "embedding" ? <label>API 모델 이름<input required value={form.provider_model_name}
          onChange={event => setForm({ ...form, provider_model_name: event.target.value })}/></label> :
          <label>등록용 API 모델 이름 <input readOnly value={form.provider_model_name || form.values.document_model || ""}/>
            <small className="hint">신규 등록 시 문서 인코더 이름을 사용합니다. 실제 호출에는 아래 인코더 설정을 사용합니다.</small></label>}
        <label className="check"><input type="checkbox" checked={form.enabled} onChange={event => setForm({ ...form, enabled: event.target.checked })}/> 활성</label>
        </div>
        <h4>모델 상세 설정</h4><div className="settings-grid">
        {type.settings.length === 0 && <p className="hint">추가 설정 항목이 없습니다.</p>}
        {type.settings.map(field => <label key={field.key}>{FIELD_LABELS[field.key] ?? field.key}{field.required ? " *" : ""}
          {field.types.includes("bool") ? <select required={field.required} value={form.values[field.key] ?? ""} onChange={event =>
            setForm({ ...form, values: { ...form.values, [field.key]: event.target.value } })}><option value="">선택 안 함</option>
            <option value="true">예</option><option value="false">아니요</option></select> :
            <input required={field.required} type={field.types.includes("int") || field.types.includes("float") ? "number" : "text"}
              min={field.types.includes("int") ? 1 : undefined} step={field.types.includes("int") ? 1 : field.types.includes("float") ? "any" : undefined}
              value={form.values[field.key] ?? ""} onChange={event => {
                const values = { ...form.values };
                if (event.target.value === "" && !field.required) delete values[field.key]; else values[field.key] = event.target.value;
                setForm({ ...form, values });
              }}/>}
          {FIELD_HINTS[field.key] && <small className="hint">{FIELD_HINTS[field.key]}</small>}
          {field.key === "mode" && provider?.provider_kind === "paddle_vl" && <small className="hint">PaddleOCR-VL에서는 사용하지 않습니다.</small>}</label>)}
      </div><p className="hint">지원 기능: {type.capabilities.map(cap => CAPABILITY_LABELS[cap] ?? cap).join(", ")}</p>
      </>}
      </fieldset>
      {old && <Uses data={data} ids={[old.model_id]} navigate={navigate}/>}
      <div className="actions"><button className="primary" disabled={busy || !type || conflict}>저장</button><button type="button" className="secondary" disabled={saving} onClick={onClose}>취소</button></div>
    </form>
  </dialog>;
}
