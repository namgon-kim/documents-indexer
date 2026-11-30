import { useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";
import {
  APPROVAL_LABELS, ApiError, PHASE_LABELS, TASK_LABELS, UPLOAD_TASKS, USER_ACTION_LABELS, WARNING_LABELS,
  download, formatBytes, get, post, put, streamEvents, upload,
} from "./api";
import type { DocumentListItem, DocumentStatusView, ModelOptions, Page, RequesterView, Session } from "./api";

const ACTIVE = new Set(["uploaded", "inspecting", "assessing_security", "extracting", "refining", "deleting"]);
const PAUSABLE = new Set(["uploaded", "inspecting", "assessing_security", "extracting", "refining"]);
const REPROCESSABLE = new Set(["basic_published", "completed", "held_for_review"]);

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
  const [selection, setSelection] = useState<Record<string, string>>({});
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
    const modelSelection = Object.fromEntries(Object.entries(selection).filter(([, id]) => id).map(([task, id]) => [task, [id]]));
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
        {UPLOAD_TASKS.map(task => <label key={task}>{TASK_LABELS[task]}
          <select value={selection[task] ?? ""} onChange={event => setSelection(current => ({ ...current, [task]: event.target.value }))}>
            <option value="">기본 모델{options[task]?.default_model_id ? ` (${options[task]!.default_model_id})` : ""}</option>
            {options[task]?.models.map(item => <option key={item.model_id} value={item.model_id}>{item.display_name}</option>)}
          </select></label>)}
        <label><input type="checkbox" checked={deny} onChange={event => setDeny(event.target.checked)}/> 이 문서의 내용을 외부 모델로 보내지 않음</label>
      </details>
      {duplicate && <div className="settings-notice" role="status"><p>같은 파일이 이미 등록되어 있습니다.</p>
        <button type="button" className="secondary" onClick={event => void submit(event as unknown as FormEvent, true)}>그래도 새 문서로 등록</button></div>}
      <button className="primary" disabled={!file || !collection || progress !== undefined}>
        {progress !== undefined ? `업로드 중${progress !== null ? ` ${Math.round(progress * 100)}%` : ""}` : "등록"}</button>
    </form>
  </section>;
}

function DocumentRow({ item, session, approver, onChanged, onError }: {
  item: DocumentListItem; session: Session; approver: boolean; onChanged: () => void; onError: (reason: unknown) => void;
}) {
  const [view, setView] = useState(item.status);
  const [tags, setTags] = useState((item.document?.tags ?? []).join(", "));
  const [busy, setBusy] = useState(false);
  const lastEvent = useRef(0);
  const id = view.document_id;
  const blocked = view.approval_state === "pending" || view.approval_state === "rejected";

  useEffect(() => setView(item.status), [item.status]);

  // Live progress (10.3) while the document is processing; the status view is re-read after each event batch.
  useEffect(() => {
    if (!ACTIVE.has(view.phase) || view.paused) return;
    const controller = new AbortController();
    let stopped = false;
    void (async () => {
      while (!stopped) {
        try {
          lastEvent.current = await streamEvents(`/v1/documents/${id}/events`, session, lastEvent.current,
            () => void get<DocumentStatusView>(`/v1/documents/${id}/processing`, session).then(setView).catch(() => undefined),
            controller.signal);
          const fresh = await get<DocumentStatusView>(`/v1/documents/${id}/processing`, session);
          setView(fresh);
          if (!ACTIVE.has(fresh.phase)) return;
        } catch { if (!stopped) await new Promise(resolve => setTimeout(resolve, 3000)); }
      }
    })();
    return () => { stopped = true; controller.abort(); };
  }, [id, view.phase, view.paused, session]);

  async function act(action: () => Promise<unknown>) {
    setBusy(true);
    try { await action(); onChanged(); } catch (reason) { onError(reason); } finally { setBusy(false); }
  }

  const control = (name: string) => act(async () => {
    const result = await post<DocumentStatusView | { accepted: boolean }>(`/v1/documents/${id}/${name}`, session, {});
    if ("phase" in result) setView(result);
  });

  return <article className="hit">
    <div className="document-card-head">
      <div className="document-name"><strong>{view.file_name.normalize("NFC")}</strong>
        <small>{item.document ? `${item.document.collection_id} · ${item.document.format.toUpperCase()} · ${formatBytes(item.document.size_bytes)}` : "진행 상태만 볼 수 있습니다"}</small></div>
      <span className={badgeClass(view)}>{statusLabel(view)}</span>
    </div>
    <div className="document-details">
      {view.warnings.map(warning => <div key={warning} className="settings-inline-notice" role="note">⚠ {WARNING_LABELS[warning] ?? warning}</div>)}
      {view.failure && <p className="settings-inline-notice">처리에 실패했습니다. {USER_ACTION_LABELS[view.failure.user_action] ?? ""}</p>}
      {view.approval_state && <p className="hint">보안: {APPROVAL_LABELS[view.approval_state]}
        {view.approval_state === "pending" && (approver ? " · 보안 승인 화면에서 검토할 수 있습니다." : " · 승인되기 전에는 검색되지 않습니다.")}</p>}
      <div className="actions">
        {PAUSABLE.has(view.phase) && !view.paused && !blocked && <button className="secondary" disabled={busy} onClick={() => void control("pause")}>일시 중단</button>}
        {view.paused && <button className="secondary" disabled={busy} onClick={() => void control("resume")}>재개</button>}
        {view.phase === "failed" && !blocked && <button className="secondary" disabled={busy} onClick={() => void control("retry")}>다시 시도</button>}
        {REPROCESSABLE.has(view.phase) && !blocked && <button className="secondary" disabled={busy}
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
    </div>
  </article>;
}

export function Documents({ session, requester, onError }: {
  session: Session; requester: RequesterView; onError: (reason: unknown) => void;
}) {
  const [items, setItems] = useState<DocumentListItem[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const canUpload = requester.permissions.includes("document_upload");
  const approver = requester.permissions.includes("document_approval");

  async function load(next?: string) {
    const page = await get<Page<DocumentListItem>>("/v1/documents" + (next ? `?cursor=${encodeURIComponent(next)}` : ""), session);
    setItems(current => next ? [...current, ...page.items] : page.items);
    setCursor(page.continuation.next_cursor);
  }

  useEffect(() => { void load().catch(onError); }, [session]);

  return <div className="grid">
    {canUpload ? <UploadCard session={session} requester={requester} onUploaded={() => void load().catch(onError)} onError={onError}/>
      : <section className="card"><p className="hint">문서 등록 권한이 없습니다.</p></section>}
    <section className="card documents-card" aria-labelledby="documents-title">
      <div className="section-heading"><div><span className="section-kicker">DOCUMENTS</span>
        <h2 id="documents-title">문서 <span className="count-pill">{items.length}</span></h2></div>
        <button className="text-button" onClick={() => void load().catch(onError)}>새로 고침</button></div>
      {!items.length && <div className="empty-state"><strong>등록된 문서가 없습니다</strong><p>문서를 등록하면 처리 상태가 여기에 표시됩니다.</p></div>}
      {items.map(item => <DocumentRow key={item.status.document_id} item={item} session={session} approver={approver}
        onChanged={() => void load().catch(onError)} onError={onError}/>)}
      {cursor && <button className="secondary" onClick={() => void load(cursor).catch(onError)}>더 보기</button>}
    </section>
  </div>;
}
