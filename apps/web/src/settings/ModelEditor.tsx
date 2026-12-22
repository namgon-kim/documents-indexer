import { useEffect, useId, useRef, useState } from "react";
import type { FormEvent } from "react";
import { put } from "../api";
import type { RegisteredModel } from "../api";
import { Uses, askChange } from "./ModelManagement";
import {
  ADAPTER_LABELS, CATEGORY_DESCRIPTIONS, FIELD_HINTS, FIELD_LABELS, ID_PATTERN,
  categories, categoryOf, endpoint, fieldsFor, idValid, modelEditEndpoint, parseSettings, servicesFor, withModel,
} from "./configuration";
import type { FieldSpec, ModelEditorRequest, ScreenProps, TypeSpec } from "./configuration";

/** Declared settings the runtime does not read: kept as stored, never asked for. */
const UNUSED_FIELDS = new Set(["context_tokens"]);
const NAME_EXAMPLES: Record<string, string> = {
  llm: "예: gpt-4o-mini", embedding: "예: text-embedding-3-large", "document_parser:upstage": "예: document-parse", "document_parser:paddle_vl": "예: PaddleOCR-VL", "ocr:upstage": "예: ocr", "vlm:openai_compatible": "예: gpt-4o-mini (이미지 입력을 받는 모델)",
  reranker: "예: rerank-v3.5",
};
/**
 * The stored model of a save. An existing model keeps what the dialog does not show or change: its
 * `provider_model_name` when the dialog edits encoders rather than that name (embedding models, R01), and every
 * stored setting the dialog does not show (context_tokens, PaddleOCR-VL's mode, R04), so a save that changes only
 * the display name or the enabled flag leaves the settings hash as it was.
 */
export function modelBody(input: {
  spec: TypeSpec; fields: FieldSpec[]; values: Record<string, string>; apiName: string; embedding: boolean;
  original?: RegisteredModel;
}): { provider_model_name: string; settings: RegisteredModel["settings"] } {
  const values = { ...input.values };
  if (input.embedding && !values.query_model) values.query_model = values.document_model ?? "";
  const settings = parseSettings({ ...input.spec, settings: input.fields }, values);
  const shown = new Set(input.fields.map(field => field.key));
  for (const [key, value] of Object.entries(input.original?.settings ?? {})) if (!shown.has(key)) settings[key] = value;
  // The dialog's API model name of an embedding model is its document encoder; the stored name is not edited.
  const keep = input.original && input.embedding;
  return { provider_model_name: keep ? input.original!.provider_model_name : input.apiName.trim(), settings };
}

/** A model ID made from the API model name (the characters an ID allows). */
export const suggestedId = (name: string) => name.trim().replace(/[^A-Za-z0-9._:-]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 128);

/**
 * The one model dialog. A new model is always registered in a category chosen before the dialog opens (the
 * category's add button on the model list, a service, or a function setting): the model type, and for a document
 * parser the adapter, are fixed, and only services that support them can be chosen.
 *
 * Only what identifies the model is asked up front (the service and the API model name, or for an embedding model
 * its two encoders and dimension). The display name and the model ID default to the API model name; optional adapter
 * settings with their defaults sit under 고급 설정.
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
    display_name: original.display_name, enabled: original.enabled, idTouched: true,
    values: Object.fromEntries(Object.entries(original.settings)
      .filter(([key, value]) => !(key === "query_model" && value === original.settings.document_model))
      .map(([key, value]) => [key, String(value)])),
  } : {
    model_id: "", provider_model_name: "", display_name: "", enabled: true, idTouched: false, values: {} as Record<string, string>,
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
  const embedding = modelType === "embedding";
  const provider = data.providers.find(item => item.provider_id === form.provider_id);
  // The fields follow the API type: with no service chosen yet they are shown when every candidate shares one, so
  // the dialog looks the same whether it was opened from a service or from the model list.
  const kinds = [...new Set(services.map(item => item.provider_kind))];
  const kind = provider?.provider_kind ?? (kinds.length === 1 ? kinds[0] : undefined);
  const adapter = data.adapters.find(item => item.provider_kind === kind);
  const type = adapter?.model_types.find(item => item.model_type === modelType);
  const fields = (type ? fieldsFor(type, kind) : []).filter(field => !UNUSED_FIELDS.has(field.key));
  // An embedding model has one API model name for documents and queries (document_model = query_model). A
  // different query model (e.g. Upstage Solar's passage/query pair) is an advanced setting.
  const ENCODERS = ["document_model", "query_model"];
  const main = fields.filter(field => field.required && !ENCODERS.includes(field.key));
  const queryField = embedding ? fields.find(field => field.key === "query_model") : undefined;
  const advanced = [...(queryField ? [{ ...queryField, required: false }] : []), ...fields.filter(field => !field.required)];
  const apiName = embedding ? form.values.document_model ?? "" : form.provider_model_name;
  const modelId = form.idTouched ? form.model_id : suggestedId(apiName);
  const old = data.models.find(item => item.model_id === editing);
  const conflict = editing !== null && (!old || !revision || old.model_version !== revision.version || old.enabled !== revision.enabled);
  const label = category?.label ?? modelType;
  async function save(event: FormEvent) {
    event.preventDefault(); setNotice("");
    if (busy) return;
    if (conflict) return setNotice("모델 설정이 변경되었습니다. 닫은 뒤 다시 수정하세요.");
    if (!type || !provider) return setNotice("API 연결을 선택해 주세요.");
    if (!apiName.trim()) return setNotice("API 모델 이름을 입력해 주세요.");
    if (!idValid(modelId)) return setNotice("고급 설정의 모델 ID는 영문, 숫자, . _ : - 만 쓸 수 있습니다.");
    if (editing === null && data.models.some(item => item.model_id === modelId))
      return setNotice("같은 모델 ID(" + modelId + ")가 이미 있습니다. 고급 설정에서 모델 ID를 바꾸세요.");
    let body: ReturnType<typeof modelBody>;
    try { body = modelBody({ spec: type, fields, values: form.values, apiName, embedding, original }); }
    catch (error) { return setNotice((error as Error).message); }
    if (old && !askChange(data, [old.model_id], "모델 설정을 변경합니다.")) return;
    if (await perform(async () => {
      let saved: RegisteredModel;
      try {
        saved = await put<RegisteredModel>(editing === null ? endpoint("/v1/models", modelId, true) :
          modelEditEndpoint(modelId, revision!.version, revision!.enabled), session, { model: {
          provider_id: form.provider_id, model_type: modelType, display_name: form.display_name.trim() || apiName.trim(),
          ...body, enabled: form.enabled,
        } });
      } catch (error) {
        setNotice(error instanceof Error ? error.message : "모델 저장에 실패했습니다.");
        throw error;
      }
      // Shown at once with the models already listed; the full read that follows replaces it.
      if (saved?.model_id) patch(current => withModel(current, saved));
    })) onSaved(modelId);
  }
  const set = (change: Partial<typeof form>) => setForm(current => ({ ...current, ...change }));
  const setValue = (field: FieldSpec, value: string) => {
    const values = { ...form.values };
    if (value === "" && !field.required) delete values[field.key]; else values[field.key] = value;
    set({ values });
  };
  const input = (field: FieldSpec, placeholder?: string) => field.types.includes("bool") ?
    <select required={field.required} value={form.values[field.key] ?? ""} onChange={event => setValue(field, event.target.value)}>
      <option value="">기본값</option><option value="true">예</option><option value="false">아니요</option></select> :
    <input required={field.required} placeholder={placeholder} value={form.values[field.key] ?? ""}
      type={field.types.includes("int") || field.types.includes("float") ? "number" : "text"}
      min={field.types.includes("int") ? 1 : undefined} step={field.types.includes("int") ? 1 : field.types.includes("float") ? "any" : undefined}
      onChange={event => setValue(field, event.target.value)}/>;
  return <dialog ref={dialog} className="model-dialog" aria-labelledby={title}
    onCancel={event => { event.preventDefault(); if (!saving) onClose(); }}>
    <form data-dirty="true" onSubmit={save}>
      <header className="model-dialog-head">
        <div><h3 id={title}>{editing === null ? label + " 추가" : (old?.display_name ?? editing) + " 수정"}</h3>
          <p className="hint">{category ? CATEGORY_DESCRIPTIONS[category.modelType] ?? "" : ""}</p></div>
        <button type="button" className="icon-button" disabled={saving} onClick={onClose} aria-label="닫기">
          <svg viewBox="0 0 20 20" aria-hidden="true"><path d="m5 5 10 10M15 5 5 15"/></svg></button>
      </header>
      <div className="model-dialog-body">
        {notice && <p className="settings-alert" role="alert">{notice}</p>}
        {conflict && <p className="settings-alert">다른 변경이 먼저 반영되었습니다. 닫은 뒤 다시 수정하세요.</p>}
        {!category ? <p className="settings-alert">지원되지 않는 모델 분류입니다.</p> : !services.length ?
          <div className="settings-empty"><strong>{label}을(를) 지원하는 API 연결이 없습니다.</strong>
            <p>{category.providerKind ? (ADAPTER_LABELS[category.providerKind] ?? category.providerKind) + " API 연결을" : "이 분류를 지원하는 API 연결을"} 먼저 등록하세요.</p>
            <button type="button" className="secondary" onClick={() => { onClose(); navigate("services"); }}>API 연결로 이동</button></div> :
        <fieldset disabled={busy} className="settings-fields">
          <label className="field">API 연결<select required disabled={editing !== null} value={form.provider_id}
            onChange={event => set({ provider_id: event.target.value, values: {} })}>
            <option value="">연결을 선택하세요</option>
            {services.map(item => <option key={item.provider_id} value={item.provider_id}>{item.display_name} · {ADAPTER_LABELS[item.provider_kind] ?? item.provider_kind}{item.enabled ? "" : " (비활성)"}</option>)}
          </select></label>
          <label className="field">API 모델 이름 *<input required value={apiName} placeholder={NAME_EXAMPLES[categoryKey ?? ""]}
            onChange={event => embedding ? set({ values: { ...form.values, document_model: event.target.value } }) :
              set({ provider_model_name: event.target.value })}/>
            <small>{embedding ? "API에 보내는 모델 이름입니다. 문서 색인과 질문 검색에 같은 모델을 씁니다." : "API에 그대로 보내는 모델 이름입니다."}</small></label>
          {main.length > 0 && <div className="field-grid">
            {main.map(field => <label key={field.key}>{FIELD_LABELS[field.key] ?? field.key}{field.required ? " *" : ""}
              {input(field)}{FIELD_HINTS[field.key] && <small>{FIELD_HINTS[field.key]}</small>}</label>)}
          </div>}
          <label className="field">표시 이름<input value={form.display_name} placeholder={apiName || "비우면 API 모델 이름"}
            onChange={event => set({ display_name: event.target.value })}/><small>기능 설정과 업로드·질문 화면의 선택지에 보이는 이름입니다.</small></label>
          <details className="advanced" open={editing !== null && advanced.some(field => form.values[field.key] !== undefined)}>
            <summary>고급 설정</summary>
            <div className="field-grid">
              <label>모델 ID<input required disabled={editing !== null} maxLength={128} pattern={ID_PATTERN} value={modelId}
                onChange={event => set({ model_id: event.target.value, idTouched: true })}/>
                <small>{editing === null ? "기능 설정이 참조하는 ID입니다. API 모델 이름에서 자동으로 만들며 등록 후에는 바꿀 수 없습니다." : "등록 후에는 바꿀 수 없습니다."}</small></label>
              {advanced.map(field => field.key === "query_model" ?
                <label key={field.key} className="wide">질의용 모델 이름 (다를 때만){input(field, apiName || "API 모델 이름과 같음")}
                  <small>질문 검색에 문서와 다른 모델을 쓰는 경우에만 입력합니다. 예: Upstage Solar는 문서용 solar-embedding-1-large-passage, 질의용 solar-embedding-1-large-query.</small></label> :
                <label key={field.key}>{FIELD_LABELS[field.key] ?? field.key}
                {input(field, FIELD_HINTS[field.key]?.startsWith("미입력 시") ? FIELD_HINTS[field.key].replace("미입력 시 ", "기본 ") : undefined)}
                {FIELD_HINTS[field.key] && !FIELD_HINTS[field.key].startsWith("미입력 시") && <small>{FIELD_HINTS[field.key]}</small>}</label>)}
            </div>
            <label className="check"><input type="checkbox" checked={form.enabled} onChange={event => set({ enabled: event.target.checked })}/> 활성</label>
          </details>
        </fieldset>}
        {old && <Uses data={data} ids={[old.model_id]} navigate={navigate}/>}
      </div>
      <footer className="model-dialog-foot">
        {editing === null && services.length > 0 && <span className="hint">등록 후 기능별 설정에서 기본 모델로 지정합니다.</span>}
        <button type="button" className="secondary" disabled={saving} onClick={onClose}>취소</button>
        <button className="primary" disabled={busy || !type || conflict}>{editing === null ? "등록" : "저장"}</button>
      </footer>
    </form>
  </dialog>;
}
