import { useEffect, useRef, useState } from "react";
import { createCounter, createLatest } from "./ordering";
import type { FormEvent } from "react";
import {
  APPROVAL_LABELS, ApiError, COMPLETENESS_LABELS, MULTI_MODEL_TASKS, PHASE_LABELS, REPROCESS_ACTIVE, REPROCESS_LABELS,
  TASK_LABELS, UPLOAD_TASKS, USER_ACTION_LABELS, WARNING_LABELS, backoff, download, formatBytes, get, locationLabel, post, put,
  streamEvents, upload,
} from "./api";
import type {
  Completeness, DocumentListItem, DocumentStatusView, ElementRef, ModelOptions, Page, RequesterView, Session, SourceLocation,
  StreamCursor,
} from "./api";

const ACTIVE = new Set(["uploaded", "inspecting", "assessing_security", "extracting", "refining", "deleting"]);
const PAUSABLE = new Set(["uploaded", "inspecting", "assessing_security", "extracting", "refining"]);
const REPROCESSABLE = new Set(["basic_published", "completed", "held_for_review"]);

// Live while the document's own processing moves, or while a reprocess job is unfinished (the phase alone does
// not show it). Whether the document is searchable is only ever read from the server's `searchable`.
function isLive(view: DocumentStatusView) {
  return (ACTIVE.has(view.phase) && !view.paused) || (!!view.reprocess && REPROCESS_ACTIVE.has(view.reprocess.state));
}

function reprocessBadge(view: DocumentStatusView) {
  const state = view.reprocess?.state;
  if (!state) return "";
  if (state === "failed" || state === "rejected") return "badge failed";
  if (state === "held_for_review" || state === "approval_required" || state === "paused") return "badge partial";
  if (REPROCESS_ACTIVE.has(state)) return "badge processing";
  return state === "completed" ? "badge completed" : "badge";
}

// What happened to the reprocess; searchability is shown separately from `searchable` (never inferred from here).
const REPROCESS_RESULTS: Partial<Record<string, string>> = {
  completed: "재처리 결과가 반영되었습니다.",
  failed: "재처리에 실패했습니다. 다시 재처리할 수 있습니다.",
  held_for_review: "재처리 결과가 품질 검토를 기다립니다.",
  approval_required: "재처리 결과가 보안 승인을 기다립니다.",
  cancelled: "재처리가 취소되었습니다.",
  paused: "재처리가 일시 중단되었습니다.",
  rejected: "재처리 결과의 보안 승인이 거부되어 남은 재처리 작업이 취소되었습니다.",
};

// Model choice per task type: one model, or several for the task types that take several (embedding).
export function ModelChoice({ task, label, options, value, onChange }: {
  task: string; label: string; options?: ModelOptions; value: string[]; onChange: (value: string[]) => void;
}) {
  const fallback = `기본 모델${options?.default_model_id ? ` (${options.default_model_id})` : ""}`;
  if (!MULTI_MODEL_TASKS.has(task)) return <label>{label}
    <select value={value[0] ?? ""} onChange={event => onChange(event.target.value ? [event.target.value] : [])}>
      <option value="">{fallback}</option>
      {options?.models.map(item => <option key={item.model_id} value={item.model_id}>{item.display_name}</option>)}
    </select></label>;
  return <fieldset className="model-multi"><legend>{label} <small>{value.length ? `${value.length}개 선택` : fallback}</small></legend>
    {options?.models.map(item => <label key={item.model_id} className="check"><input type="checkbox" checked={value.includes(item.model_id)}
      onChange={event => onChange(event.target.checked ? [...value, item.model_id] : value.filter(id => id !== item.model_id))}/> {item.display_name}</label>)}
    {options && !options.models.length && <p className="hint">고를 수 있는 모델이 없습니다.</p>}
  </fieldset>;
}

export function selectedModels(selection: Record<string, string[]>) {
  return Object.fromEntries(Object.entries(selection).filter(([, ids]) => ids.length));
}

function completeness(value: Completeness) {
  return COMPLETENESS_LABELS[value.state] + (value.reasons.length ? ` (${value.reasons.join(", ")})` : "");
}

const UNIT_KINDS: Record<string, string> = {
  page: "쪽", sheet: "시트", slide: "슬라이드", section: "구역", attachment: "첨부", embedded_object: "포함 개체", mail_body: "메일 본문",
  whole_file: "파일 전체",
};

interface SourceUnit {
  source_unit_id: string; unit_kind: string; ordinal: number; label?: string | null; source_layer: string; category?: string | null;
  classification_state: string; child_document_id?: string | null;
  evidence_coverage: { generation: number | null; evidence_kind: string; may_contain: string; extracted: Completeness; validated: Completeness }[];
}

// A content request refused because the requester (no longer) has access, or the document is gone.
function notAccessible(reason: unknown) {
  return reason instanceof ApiError && (reason.status === 403 || reason.status === 404);
}
const NOT_ACCESSIBLE = "지금은 이 내용을 볼 수 없습니다. 문서가 없어졌거나 접근 권한·보안 승인 상태가 바뀌었습니다.";

// The pre-inspection source units of a document (3.2) with what each was found to contain and how far it was extracted.
// Mounted afresh (`key`) whenever the row's status view is refreshed, so only data read for the current state is shown.
function SourceUnits({ id, session, onError }: { id: string; session: Session; onError: (reason: unknown) => void }) {
  const [units, setUnits] = useState<SourceUnit[]>();
  const [cursor, setCursor] = useState<string | null>(null);
  const [total, setTotal] = useState<number | null>(null);
  const [failure, setFailure] = useState("");
  const mounted = useRef(true);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);

  async function load(next?: string) {
    try {
      const page = await get<Page<SourceUnit>>(`/v1/documents/${id}/source-units` + (next ? `?cursor=${encodeURIComponent(next)}` : ""), session);
      if (!mounted.current) return;
      setUnits(current => next ? [...(current ?? []), ...page.items] : page.items);
      setCursor(page.continuation.has_more ? page.continuation.next_cursor : null);
      setTotal(page.total_count);
    } catch (reason) {
      if (!mounted.current) return;
      // Never keep what was shown once the server refuses it; a transient error on "더 보기" keeps the read pages.
      if (notAccessible(reason) || !next) { setUnits(undefined); setCursor(null); setFailure(notAccessible(reason) ? NOT_ACCESSIBLE : "원본 구조를 불러오지 못했습니다."); }
      if (!notAccessible(reason)) onError(reason);
    }
  }
  useEffect(() => { void load(); }, [id, session]);

  if (failure) return <p className="hint">{failure}</p>;
  if (!units) return <p className="hint">불러오는 중…</p>;
  if (!units.length) return <p className="hint">원본 단위 정보가 없습니다.</p>;
  return <div>
    <p className="hint">원본 단위 {total ?? units.length}개</p>
    {units.map(unit => <div key={unit.source_unit_id} className="list-row"><div>
      <strong>{unit.label || `${UNIT_KINDS[unit.unit_kind] ?? unit.unit_kind} ${unit.ordinal}`}</strong>
      <p className="hint">{UNIT_KINDS[unit.unit_kind] ?? unit.unit_kind} · 층 {unit.source_layer}{unit.category ? ` · 유형 ${unit.category}` : ""}
        {unit.classification_state !== "classified" ? ` · ${unit.classification_state === "skipped_by_category" ? "분류 생략" : "분류 안 됨"}` : ""}
        {unit.child_document_id ? " · 하위 문서" : ""}</p>
      {unit.evidence_coverage.filter(item => item.may_contain !== "no").map((item, index) => <p key={index} className="hint">
        {item.evidence_kind}{item.may_contain === "unknown" ? " (포함 여부 모름)" : ""} · 추출 {completeness(item.extracted)} · 검증 {completeness(item.validated)}
        {item.generation ? ` · 세대 ${item.generation}` : ""}</p>)}
    </div></div>)}
    {cursor && <button className="secondary" onClick={() => void load(cursor)}>더 보기</button>}
  </div>;
}

interface ElementData {
  element_id: string; generation: number; element_type: string; text_role?: string | null; parent_element_id: string | null; order: number;
  text: string; source_locations: SourceLocation[]; quality_status: string; provenance: { origin: string; confidence: number | null };
  extension?: Record<string, unknown> | null;
}
interface ReadView { element: ElementData; context_elements?: ElementData[] | null; region_image_available: boolean }

const QUALITY: Record<string, string> = { accepted: "검증됨", degraded: "품질 낮음", unprocessed: "처리 안 됨", user_verified: "사용자 확인" };

// One stored element (6.4 ReadView): its type, text, source locations and nearby elements.
export function ElementView({ reference, session }: { reference: ElementRef; session: Session }) {
  const [view, setView] = useState<ReadView>();
  const [failure, setFailure] = useState("");
  const range = reference.range ? JSON.stringify(reference.range) : "";
  useEffect(() => {
    // Only the response of the current reference is shown; a refused or failed read shows nothing of an earlier one.
    let current = true;
    setView(undefined); setFailure("");
    const query = new URLSearchParams({ generation: String(reference.generation) });
    if (range) query.set("range", range);
    void get<ReadView>(`/v1/documents/${reference.document_id}/elements/${encodeURIComponent(reference.element_id)}?${query}`, session)
      .then(value => { if (current) setView(value); })
      .catch(reason => { if (current) { setView(undefined); setFailure(notAccessible(reason) ? NOT_ACCESSIBLE : reason instanceof Error ? reason.message : "요소를 열 수 없습니다."); } });
    return () => { current = false; };
  }, [reference.document_id, reference.element_id, reference.generation, range, session]);
  if (failure) return <p className="hint">{failure}</p>;
  if (!view) return <p className="hint">불러오는 중…</p>;
  const element = view.element;
  return <div className="evidence element-view">
    <p className="hint">{element.element_type}{element.text_role ? ` (${element.text_role})` : ""} · 세대 {element.generation} · {QUALITY[element.quality_status] ?? element.quality_status}
      · 출처 {element.provenance.origin}{element.provenance.confidence !== null ? ` ${Math.round(element.provenance.confidence * 100)}%` : ""}
      · 위치 {element.source_locations.map(locationLabel).join(", ")}</p>
    <p className="result-text">{element.text || "텍스트가 없는 요소입니다."}</p>
    {element.extension && <details><summary className="link-button">구조 정보</summary>
      <pre className="result-text">{JSON.stringify(element.extension, null, 2)}</pre></details>}
    {view.context_elements?.length ? <details><summary className="link-button">주변 요소 {view.context_elements.length}개</summary>
      {view.context_elements.map(item => <p key={item.element_id} className="hint">{item.element_type} · {item.text.slice(0, 160)}</p>)}</details> : null}
  </div>;
}

// Request order across the screen: a document's view is replaced only by the response of a request started after
// the one whose response is shown (a slower, older response never reverts a newer status).
const nextRequest = createCounter();

function badgeClass(view: DocumentStatusView) {
  if (view.phase === "failed" || view.approval_state === "rejected") return "badge failed";
  if (view.approval_state === "pending" || view.phase === "held_for_review" || view.warnings.length) return "badge partial";
  if (ACTIVE.has(view.phase)) return "badge processing";
  return view.searchable ? "badge completed" : "badge";
}

function statusLabel(view: DocumentStatusView) {
  if (view.paused) return "일시 중단";
  if (view.approval_state === "pending") return "보안 승인 대기";
  if (view.approval_state === "rejected") return "보안 승인 거부";
  const progress = view.phase === "refining" && view.refinement_progress !== null
    ? ` · 정밀 처리 ${Math.round(view.refinement_progress * 100)}%` : "";
  return PHASE_LABELS[view.phase] + progress;
}

function parseTags(text: string) {
  return [...new Set(text.split(",").map(item => item.trim()).filter(Boolean))];
}

function UploadCard({ session, requester, onUploaded, onError }: {
  session: Session; requester: RequesterView; onUploaded: () => void; onError: (reason: unknown) => void;
}) {
  const collections = requester.collection_ids ?? [];
  const [file, setFile] = useState<File>();
  const [collection, setCollection] = useState(collections[0] ?? "");
  const [tags, setTags] = useState("");
  const [deny, setDeny] = useState(false);
  const [options, setOptions] = useState<Record<string, ModelOptions>>({});
  const [selection, setSelection] = useState<Record<string, string[]>>({});
  const [progress, setProgress] = useState<number | null>();
  const [duplicate, setDuplicate] = useState(false);

  useEffect(() => {
    for (const task of UPLOAD_TASKS) {
      void get<ModelOptions>(`/v1/model-options?task_type=${task}`, session)
        .then(value => setOptions(current => ({ ...current, [task]: value }))).catch(onError);
    }
  }, [session]);

  async function submit(event: FormEvent, allowDuplicate = false) {
    event.preventDefault();
    if (!file || !collection) return;
    setDuplicate(false);
    const modelSelection = selectedModels(selection);
    try {
      setProgress(0);
      await upload(file, { collectionId: collection, tags: parseTags(tags), modelSelection, denyExternalTransfer: deny, allowDuplicate },
        session, setProgress);
      setFile(undefined); setTags(""); setDeny(false);
      onUploaded();
    } catch (reason) {
      if (reason instanceof ApiError && reason.code === "DUPLICATE_DOCUMENT") setDuplicate(true);
      else onError(reason);
    } finally { setProgress(undefined); }
  }

  return <section className="card upload-card" aria-labelledby="upload-title">
    <div className="section-heading"><div><span className="section-kicker">UPLOAD</span><h2 id="upload-title">문서 등록</h2></div></div>
    <form onSubmit={event => void submit(event)}>
      <label className="file-drop">
        <input type="file" onChange={event => setFile(event.target.files?.[0])} aria-label="업로드할 파일"/>
        <strong>{file ? file.name : "파일을 선택하거나 끌어다 놓으세요"}</strong>
        <span>{file ? formatBytes(file.size) : "PDF · DOCX · HWP(X) · XLSX · PPTX · 이미지 · 텍스트, 200MB 이하"}</span>
      </label>
      <label>컬렉션
        {collections.length ? <select value={collection} onChange={event => setCollection(event.target.value)}>
          {collections.map(item => <option key={item} value={item}>{item}</option>)}
        </select> : <input value={collection} onChange={event => setCollection(event.target.value)} placeholder="컬렉션 ID"/>}
      </label>
      <label>태그 <input value={tags} onChange={event => setTags(event.target.value)} placeholder="쉼표로 구분 (예: 계약, 2024)"/></label>
      <details className="settings"><summary>처리 옵션 <span>모델 · 외부 전송</span></summary>
        {UPLOAD_TASKS.map(task => <ModelChoice key={task} task={task} label={TASK_LABELS[task]} options={options[task]}
          value={selection[task] ?? []} onChange={value => setSelection(current => ({ ...current, [task]: value }))}/>)}
        <label><input type="checkbox" checked={deny} onChange={event => setDeny(event.target.checked)}/> 이 문서의 내용을 외부 모델로 보내지 않음</label>
      </details>
      {duplicate && <div className="settings-notice" role="status"><p>같은 파일이 이미 등록되어 있습니다.</p>
        <button type="button" className="secondary" onClick={event => void submit(event as unknown as FormEvent, true)}>그래도 새 문서로 등록</button></div>}
      <button className="primary" disabled={!file || !collection || progress !== undefined}>
        {progress !== undefined ? `업로드 중${progress !== null ? ` ${Math.round(progress * 100)}%` : ""}` : "등록"}</button>
    </form>
  </section>;
}

// What decides whether the document's content may be read now: shown content is read again (and cleared first)
// whenever one of these changes, not on every progress event.
const contentAccessKey = (view: DocumentStatusView) =>
  [view.searchable, view.phase, view.approval_state ?? "", view.assessment_state ?? "", view.paused].join("|");

function DocumentRow({ item, seq, reload, session, approver, onChanged, onError }: {
  item: DocumentListItem; seq: number; reload: number; session: Session; approver: boolean; onChanged: () => void;
  onError: (reason: unknown) => void;
}) {
  const [view, setView] = useState(item.status);
  const applied = useRef(createLatest(seq)).current;  // request number of the view on screen
  // Applies a view only when it was requested after the one on screen; says whether it was applied.
  const apply = (request: number, value: DocumentStatusView): boolean => {
    if (!applied.accept(request)) return false;
    setView(value);
    return true;
  };
  const [tags, setTags] = useState((item.document?.tags ?? []).join(", "));
  const [accessTags, setAccessTags] = useState((item.document?.access_tags ?? []).join(", "));
  const [busy, setBusy] = useState(false);
  const [structure, setStructure] = useState(false);
  const lastEvent = useRef<StreamCursor>({ last: 0 });
  const id = view.document_id;
  const blocked = view.approval_state === "pending" || view.approval_state === "rejected";
  const live = isLive(view);
  const reprocessing = !!view.reprocess && REPROCESS_ACTIVE.has(view.reprocess.state);

  const appliedDocument = useRef(seq);
  useEffect(() => { apply(seq, item.status); }, [item.status, seq]);
  useEffect(() => {
    if (seq < appliedDocument.current) return;  // attributes read before the ones on screen
    appliedDocument.current = seq;
    setTags((item.document?.tags ?? []).join(", "));
    setAccessTags((item.document?.access_tags ?? []).join(", "));
  }, [item.document, seq]);

  // Live progress (10.3) while the document or a reprocess of it is processing; the status view is re-read after
  // each event (`document.phase`, `document.control`, `document.reprocess`, ...).
  useEffect(() => {
    if (!live) return;
    const controller = new AbortController();
    // Each read takes its request number when it starts; `apply` drops it if a later one is already shown.
    const refresh = async () => {
      const request = nextRequest();
      const value = await get<DocumentStatusView>(`/v1/documents/${id}/processing`, session);
      return { value, applied: !controller.signal.aborted && apply(request, value) };
    };
    void (async () => {
      for (let attempt = 0; !controller.signal.aborted;) {
        try {
          await streamEvents(`/v1/documents/${id}/events`, session, lastEvent.current,
            () => void refresh().catch(() => undefined), controller.signal);
          const fresh = await refresh();
          if (controller.signal.aborted) return;
          attempt = 0;
          // Only a view that was applied decides the end: a dropped (older) one says nothing about now, so the
          // stream is followed again and read once more.
          if (fresh.applied && !isLive(fresh.value)) return;
        } catch (reason) {
          if (controller.signal.aborted) return;
          // Deleted or no longer visible to the requester: stop following it and read the list again.
          if (reason instanceof ApiError && reason.status === 404) { onChanged(); return; }
          await backoff(attempt++, controller.signal);  // transient: reconnect after a pause
        }
      }
    })();
    return () => controller.abort();
  }, [id, live, session]);

  async function act(action: () => Promise<unknown>) {
    setBusy(true);
    try { await action(); onChanged(); } catch (reason) { onError(reason); } finally { setBusy(false); }
  }

  const control = (name: string) => act(async () => {
    const request = nextRequest();
    const result = await post<DocumentStatusView | { accepted: boolean }>(`/v1/documents/${id}/${name}`, session, {});
    if ("phase" in result) apply(request, result);
  });

  return <article className="hit">
    <div className="document-card-head">
      <div className="document-name"><strong>{view.file_name.normalize("NFC")}</strong>
        <small>{item.document ? `${item.document.collection_id} · ${item.document.format.toUpperCase()} · ${formatBytes(item.document.size_bytes)}` : "진행 상태만 볼 수 있습니다"}</small></div>
      <div className="actions">
        <span className={badgeClass(view)}>{statusLabel(view)}</span>
        {view.reprocess && <span className={reprocessBadge(view)}>{REPROCESS_LABELS[view.reprocess.state]}</span>}
      </div>
    </div>
    <div className="document-details">
      {view.warnings.map(warning => <div key={warning} className="settings-inline-notice" role="note">⚠ {WARNING_LABELS[warning] ?? warning}</div>)}
      {view.failure && <p className="settings-inline-notice">처리에 실패했습니다. {USER_ACTION_LABELS[view.failure.user_action] ?? ""}</p>}
      <p className="hint">현재 결과: {view.searchable ? "검색 가능" : "검색되지 않음"}
        {view.reprocess && ` · 재처리: ${REPROCESS_LABELS[view.reprocess.state]} (${new Date(view.reprocess.updated_at).toLocaleString("ko-KR")})`}</p>
      {view.reprocess && REPROCESS_RESULTS[view.reprocess.state] && <p className={view.reprocess.state === "failed"
        || view.reprocess.state === "rejected" ? "settings-inline-notice" : "hint"}>{REPROCESS_RESULTS[view.reprocess.state]}</p>}
      {view.approval_state && <p className="hint">보안: {APPROVAL_LABELS[view.approval_state]}
        {view.approval_state === "pending" && (approver ? " · 보안 승인 화면에서 검토할 수 있습니다." : " · 승인되기 전에는 검색되지 않습니다.")}</p>}
      <div className="actions">
        {PAUSABLE.has(view.phase) && !view.paused && !blocked && <button className="secondary" disabled={busy} onClick={() => void control("pause")}>일시 중단</button>}
        {view.paused && <button className="secondary" disabled={busy} onClick={() => void control("resume")}>재개</button>}
        {view.phase === "failed" && !blocked && <button className="secondary" disabled={busy} onClick={() => void control("retry")}>다시 시도</button>}
        {REPROCESSABLE.has(view.phase) && !blocked && !reprocessing && <button className="secondary" disabled={busy}
          onClick={() => void act(() => post(`/v1/documents/${id}/reprocess`, session, { reason: "user_request" }))}>재처리</button>}
        {item.document && <button className="secondary" disabled={busy}
          onClick={() => void download(`/v1/ingest/${id}/source`, session, view.file_name).catch(onError)}>원본</button>}
        {view.phase !== "deleting" && view.phase !== "deleted" && <button className="secondary" disabled={busy}
          onClick={() => { if (confirm("문서를 삭제할까요? 되돌릴 수 없습니다.")) void control("cancel"); }}>삭제</button>}
      </div>
      {item.document && <form className="search-bar" onSubmit={event => {
        event.preventDefault();
        void act(() => put(`/v1/documents/${id}/tags`, session, { tags: parseTags(tags) }));
      }}><label className="sr-only" htmlFor={`tags-${id}`}>태그</label>
        <input id={`tags-${id}`} value={tags} onChange={event => setTags(event.target.value)} placeholder="태그 (쉼표로 구분)"/>
        <button className="secondary" disabled={busy}>태그 저장</button></form>}
      {item.document && <form className="search-bar" onSubmit={event => {
        event.preventDefault();
        if (!confirm("접근 태그를 바꾸면 이 문서를 볼 수 있는 사용자가 바로 달라집니다. 저장할까요?")) return;
        void act(() => put(`/v1/documents/${id}/access-tags`, session, { access_tags: parseTags(accessTags) }));
      }}><label className="sr-only" htmlFor={`access-tags-${id}`}>접근 태그</label>
        <input id={`access-tags-${id}`} value={accessTags} onChange={event => setAccessTags(event.target.value)} placeholder="접근 태그 (쉼표로 구분)"/>
        <button className="secondary" disabled={busy || live}>접근 태그 저장</button></form>}
      {item.document && live && <p className="hint">처리 중에는 접근 태그를 바꿀 수 없습니다.</p>}
      {item.document && <details onToggle={event => setStructure((event.target as HTMLDetailsElement).open)}>
        <summary>원본 구조</summary>
        {structure && <SourceUnits key={`${contentAccessKey(view)}|${reload}`} id={id} session={session} onError={onError}/>}
      </details>}
    </div>
  </article>;
}

// Who the list was read for: the same user and scope across token renewals, another one after a change of user.
const identityOf = (requester: RequesterView) =>
  JSON.stringify([requester.actor.user_id, requester.actor.role, requester.collection_ids ?? null]);

export function Documents({ session, requester, confirmed, onError }: {
  session: Session; requester: RequesterView; confirmed: boolean; onError: (reason: unknown) => void;
}) {
  // Each listed item keeps the number of the request that read it (see `nextRequest`) and who it was read for.
  const [items, setItems] = useState<{ item: DocumentListItem; seq: number; identity: string }[]>([]);
  const identity = identityOf(requester);
  const [cursor, setCursor] = useState<string | null>(null);
  const listLoad = useRef(0);  // the latest full reload; an older reload or a page appended to an older list is dropped
  const [reload, setReload] = useState(0);  // completed full reloads: open source structures are checked again
  // Decided while rendering: only items read for the current requester are drawn, and none while the session's
  // context is not confirmed yet (a token renewal hides the rows, keeping their state; another user drops them).
  const shown = items.filter(entry => entry.identity === identity);
  const canUpload = requester.permissions.includes("document_upload");
  const approver = requester.permissions.includes("document_approval");

  async function load(next?: string) {
    if (!confirmed) return;  // the requester is confirmed for this session first
    const list = next ? listLoad.current : ++listLoad.current;
    const seq = nextRequest();
    const readFor = identity;
    const page = await get<Page<DocumentListItem>>("/v1/documents" + (next ? `?cursor=${encodeURIComponent(next)}` : ""), session);
    if (list !== listLoad.current) return;
    if (!next) setReload(value => value + 1);
    const read = page.items.map(item => ({ item, seq, identity: readFor }));
    setItems(current => next ? [...current.filter(entry => !read.some(item => item.item.status.document_id === entry.item.status.document_id)), ...read] : read);
    setCursor(page.continuation.has_more ? page.continuation.next_cursor : null);
  }

  const listedFor = useRef(identity);
  useEffect(() => {
    if (listedFor.current !== identity) { listedFor.current = identity; setCursor(null); }  // another user's cursor
    void load().catch(onError);
  }, [session, identity, confirmed]);

  return <div className="grid">
    {canUpload ? <UploadCard session={session} requester={requester} onUploaded={() => void load().catch(onError)} onError={onError}/>
      : <section className="card"><p className="hint">문서 등록 권한이 없습니다.</p></section>}
    <section className="card documents-card" aria-labelledby="documents-title">
      <div className="section-heading"><div><span className="section-kicker">DOCUMENTS</span>
        <h2 id="documents-title">문서 <span className="count-pill">{confirmed ? shown.length : "…"}</span></h2></div>
        <button className="text-button" onClick={() => void load().catch(onError)}>새로 고침</button></div>
      {!confirmed && <p className="hint" role="status">요청 문맥을 다시 확인하는 중입니다.</p>}
      {confirmed && !shown.length && <div className="empty-state"><strong>등록된 문서가 없습니다</strong><p>문서를 등록하면 처리 상태가 여기에 표시됩니다.</p></div>}
      {/* Hidden, not unmounted, until the context is confirmed: a renewal of the same user's token keeps the rows. */}
      <div hidden={!confirmed}>
        {shown.map(({ item, seq }) => <DocumentRow key={`${identity}:${item.status.document_id}`} item={item} seq={seq}
          reload={reload} session={session} approver={approver}
          onChanged={() => void load().catch(onError)} onError={onError}/>)}
      </div>
      {confirmed && cursor && <button className="secondary" onClick={() => void load(cursor).catch(onError)}>더 보기</button>}
    </section>
  </div>;
}
