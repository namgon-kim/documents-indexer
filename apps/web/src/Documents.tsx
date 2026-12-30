import { useEffect, useRef, useState } from "react";
import { Refinement } from "./Refinement";
import { STAGE_HINTS, STAGE_LABELS } from "./refinementView";
import { createCounter, createLatest } from "./ordering";
import type { FormEvent } from "react";
import { Pending } from "./Pending";
import { COSTLY, COST_WARNING, formatOf, hasDpi, hasPageReading, imageOcrLabel, pageOcrLabel, pageOcrOf, unplacedLabel } from "./pageOcr";
import type { ReadChoice } from "./pageOcr";
import { ProcessProgress, readingLabel } from "./ProcessProgress";
import {
  APPROVAL_LABELS, ApiError, COMPLETENESS_LABELS, MULTI_MODEL_TASKS, REPROCESS_ACTIVE,
  TASK_LABELS, UPLOAD_TASKS, WARNING_LABELS, FAILURE_REASON_LABELS, failureActionLabel, backoff, blob, download, formatBytes, get, locationLabel, post, put,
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

// What happened to a finished reprocess (an unfinished one is told by the progress line); searchability is shown
// separately from `searchable` (never inferred from here).
const REPROCESS_RESULTS: Partial<Record<string, string>> = {
  completed: "재처리 결과가 반영되었습니다.",
  failed: "재처리에 실패했습니다. 다시 재처리할 수 있습니다.",
  held_for_review: "재처리 결과가 품질 검토를 기다립니다.",
  cancelled: "재처리가 취소되었습니다.",
  rejected: "재처리 결과의 보안 승인이 거부되어 남은 재처리 작업이 취소되었습니다.",
};

// Model choice per task type: one model, or several for the task types that take several (embedding). "기본 설정 사용"
// sends nothing, so the operator's default and its fallbacks apply then; a model chosen by name, the default model
// included, is the only one used and is not replaced by a fallback. Both stay offered, told apart by their names.
export function ModelChoice({ task, label, options, value, onChange }: {
  task: string; label: string; options?: ModelOptions; value: string[]; onChange: (value: string[]) => void;
}) {
  const defaultModel = options?.models.find(item => item.model_id === options.default_model_id);
  const fallback = defaultModel ? `기본 설정 사용 (지금 ${defaultModel.display_name})` : "기본 설정 사용";
  const named = (item: { model_id: string; display_name: string }) =>
    item.model_id === options?.default_model_id ? `${item.display_name} · 직접 지정` : item.display_name;
  const missing = value.filter(id => !options?.models.some(item => item.model_id === id));
  if (!MULTI_MODEL_TASKS.has(task)) return <label>{label}
    <select value={value[0] ?? ""} onChange={event => onChange(event.target.value ? [event.target.value] : [])}>
      <option value="">{fallback}</option>
      {missing.map(id => <option key={id} value={id}>{id} (현재 선택 불가)</option>)}
      {options?.models.map(item => <option key={item.model_id} value={item.model_id}>{named(item)}</option>)}
    </select></label>;
  return <fieldset className="model-multi"><legend>{label} <small>{value.length ? `${value.length}개 선택` : fallback}</small></legend>
    {options?.models.map(item => <label key={item.model_id} className="check"><input type="checkbox" checked={value.includes(item.model_id)}
      onChange={event => onChange(event.target.checked ? [...value, item.model_id] : value.filter(id => id !== item.model_id))}/> {item.display_name}
      {item.model_id === options.default_model_id && <span className="tag-chip">기본 모델 · 직접 지정</span>}</label>)}
    {missing.map(id => <label key={id} className="check"><input type="checkbox" checked onChange={() => onChange(value.filter(item => item !== id))}/> {id} (현재 선택 불가 · 해제 가능)</label>)}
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

// Where the unit's content was read from, in words the user can act on (3.2 SourceLayer).
const SOURCE_LAYERS: Record<string, { label: string; detail: string; warn?: boolean }> = {
  native_structure: { label: "원본 구조", detail: "문서 형식이 가진 구조(문단·표·셀)를 그대로 읽었습니다." },
  text_layer: { label: "텍스트 층", detail: "PDF 등에 들어 있는 글자 층을 읽었습니다." },
  broken_text_layer: { label: "깨진 텍스트 층", detail: "글자 층이 깨져 있어 이미지처럼 다시 읽어야 할 수 있습니다.", warn: true },
  image: { label: "이미지", detail: "스캔·사진처럼 이미지로만 된 내용이라 OCR과 이미지 인식으로 읽습니다." },
  embedded_object: { label: "포함 개체", detail: "문서 안에 넣은 다른 파일이나 개체입니다." },
  converted: { label: "변환 결과", detail: "다른 형식으로 바꾼 뒤 읽었습니다." },
  markup: { label: "마크업", detail: "HTML·메일·텍스트 같은 표시 언어에서 글자와 구조를 바로 읽었습니다." },
  container: { label: "묶음", detail: "여러 파일을 담은 묶음입니다. 안의 파일은 하위 문서로 처리됩니다." },
};

const EVIDENCE_KINDS: Record<string, string> = {
  body_text: "본문 글자", table_value: "표 값", table_structure: "표 구조", chart_value: "차트 값", diagram_connection: "도식 연결",
  image_text: "이미지 속 글자", image_content: "이미지 내용", form_value: "서식 값", formula: "수식", dataset_row: "데이터 행",
  attachment_content: "첨부 내용",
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

  // One "더 보기" at a time: a second press while the page is read would ask for the same cursor again.
  const paging = useRef(false);
  const [more, setMore] = useState(false);
  async function load(next?: string) {
    if (next) {
      if (paging.current) return;
      paging.current = true; setMore(true);
    }
    try {
      const page = await get<Page<SourceUnit>>(`/v1/documents/${id}/source-units` + (next ? `?cursor=${encodeURIComponent(next)}` : ""), session);
      if (!mounted.current) return;
      // A unit already shown is not added twice, so the counts below stay right.
      setUnits(current => {
        if (!next) return page.items;
        const shown = new Set((current ?? []).map(unit => unit.source_unit_id));
        return [...(current ?? []), ...page.items.filter(unit => !shown.has(unit.source_unit_id))];
      });
      setCursor(page.continuation.has_more ? page.continuation.next_cursor : null);
      setTotal(page.total_count);
    } catch (reason) {
      if (!mounted.current) return;
      // Never keep what was shown once the server refuses it; a transient error on "더 보기" keeps the read pages.
      if (notAccessible(reason) || !next) { setUnits(undefined); setCursor(null); setFailure(notAccessible(reason) ? NOT_ACCESSIBLE : "원본 구조를 불러오지 못했습니다."); }
      if (!notAccessible(reason)) onError(reason);
    } finally {
      if (next) { paging.current = false; if (mounted.current) setMore(false); }
    }
  }
  useEffect(() => { void load(); }, [id, session]);

  if (failure) return <p className="hint">{failure}</p>;
  if (!units) return <Pending compact title="원본 구조를 불러오는 중"/>;
  if (!units.length) return <p className="hint">원본 단위 정보가 없습니다.</p>;
  const coverages = units.flatMap(unit => unit.evidence_coverage.filter(item => item.may_contain !== "no"));
  const kinds = Object.entries(units.reduce<Record<string, number>>((counts, unit) =>
    ({ ...counts, [unit.unit_kind]: (counts[unit.unit_kind] ?? 0) + 1 }), {}));
  return <div className="units">
    <div className="units-summary">
      <div><strong>{total ?? units.length}</strong><span>원본 단위</span>
        <small>{kinds.map(([kind, count]) => `${UNIT_KINDS[kind] ?? kind} ${count}`).join(" · ")}{total && total > units.length ? ` · ${units.length}개 표시` : ""}</small></div>
      {coverages.length ? <>
        <CoverageMeter label="추출" values={coverages.map(item => item.extracted)}/>
        <CoverageMeter label="검증" values={coverages.map(item => item.validated)}/>
      </> : <p className="unit-note units-none">단위별 추출·검증 기록이 아직 없습니다. 기록이 생기면 내용 종류별 진행이 여기에 나옵니다.</p>}
      {/* Counted from the pages read so far only; the server gives no total of the coverage. */}
      {/* Partial whenever more units exist: by the total, or by a next page when the server gives no total. */}
      {((total !== null && total > units.length) || cursor) && <p className="unit-note units-scope">추출·검증은 불러온 {units.length}개 단위만 센 값입니다.
        {cursor ? " 아래 더 보기로 나머지를 불러오면 함께 셉니다." : ""}</p>}
    </div>
    <ol className="unit-list">
      {units.map(unit => {
        const layer = SOURCE_LAYERS[unit.source_layer];
        const evidence = unit.evidence_coverage.filter(item => item.may_contain !== "no");
        return <li key={unit.source_unit_id} className="unit-card">
          <span className="unit-badge" aria-hidden="true"><small>{UNIT_KINDS[unit.unit_kind] ?? unit.unit_kind}</small>
            <b>{unit.unit_kind === "whole_file" ? "전체" : unit.ordinal}</b></span>
          <div className="unit-body">
            <div className="unit-head">
              <strong>{unit.label || `${UNIT_KINDS[unit.unit_kind] ?? unit.unit_kind} ${unit.ordinal}`}</strong>
              <span className={"unit-chip" + (layer?.warn ? " is-warn" : "")} title={layer?.detail}>{layer?.label ?? unit.source_layer}</span>
              {unit.category && <span className="unit-chip">유형 {unit.category}</span>}
              {unit.classification_state !== "classified" && <span className="unit-chip is-muted"
                title="쪽 유형 분류 결과입니다. 분류되지 않아도 내용 추출에는 영향이 없습니다.">
                {unit.classification_state === "skipped_by_category" ? "분류 생략" : "유형 분류 전"}</span>}
              {unit.child_document_id && <span className="unit-chip is-go">하위 문서 있음</span>}
            </div>
            {layer && <p className="unit-note">{layer.detail}</p>}
            {evidence.length ? <ul className="evidence-list">{evidence.map((item, index) => <li key={index}>
              <span className="evidence-kind">{EVIDENCE_KINDS[item.evidence_kind] ?? item.evidence_kind}
                {item.may_contain === "unknown" && <small> · 포함 여부 모름</small>}</span>
              <span className={"state-dot is-" + item.extracted.state} title={completeness(item.extracted)}>추출 {COMPLETENESS_LABELS[item.extracted.state]}</span>
              <span className={"state-dot is-" + item.validated.state} title={completeness(item.validated)}>검증 {COMPLETENESS_LABELS[item.validated.state]}</span>
              {item.generation ? <small className="evidence-gen">세대 {item.generation}</small> : null}
              {[...item.extracted.reasons, ...item.validated.reasons].length > 0 && <small className="evidence-reason">
                {[...new Set([...item.extracted.reasons, ...item.validated.reasons])].join(", ")}</small>}
            </li>)}</ul> : <p className="unit-note">이 단위에서 추출 범위를 기록한 내용이 아직 없습니다.</p>}
          </div>
        </li>;
      })}
    </ol>
    {cursor && <button className="secondary" disabled={more} onClick={() => void load(cursor)}>{more ? "불러오는 중…" : "더 보기"}</button>}
  </div>;
}

// How many of the evidence kinds expected in the shown units are complete, partly done or unknown.
function CoverageMeter({ label, values }: { label: string; values: Completeness[] }) {
  const count = (state: Completeness["state"]) => values.filter(value => value.state === state).length;
  const complete = count("complete"), partial = count("partial");
  const share = (value: number) => values.length ? `${(value / values.length) * 100}%` : "0%";
  return <div className="coverage-meter">
    <span>{label} <b>{values.length ? `${complete}/${values.length}` : "기록 없음"}</b></span>
    <span className="coverage-bar" role="img" aria-label={`${label} 완전 ${complete}, 일부 ${partial}, 알 수 없음 ${values.length - complete - partial}`}>
      <i className="is-complete" style={{ width: share(complete) }}/><i className="is-partial" style={{ width: share(partial) }}/></span>
  </div>;
}

interface ElementData {
  element_id: string; generation: number; element_type: string; text_role?: string | null; parent_element_id: string | null; order: number;
  text: string; source_locations: SourceLocation[]; quality_status: string; provenance: { origin: string; confidence: number | null };
  region_ids: string[];
  extension?: Record<string, unknown> | null;
}
interface ReadView { element: ElementData; context_elements?: ElementData[] | null; region_image_available: boolean }

const QUALITY: Record<string, string> = { accepted: "검증됨", degraded: "문서 분석·OCR이 읽음", unprocessed: "처리 안 됨", user_verified: "사용자 확인" };

// The original picture of a region (1.5), loaded when asked for.
function OriginalImage({ documentId, regionId, generation, session }: {
  documentId: string; regionId: string; generation: number; session: Session;
}) {
  const [source, setSource] = useState("");
  const [failure, setFailure] = useState("");
  const [asked, setAsked] = useState(false);
  useEffect(() => {
    if (!asked) return;
    let current = true, url = "";
    setFailure("");
    void blob(`/v1/documents/${documentId}/regions/${encodeURIComponent(regionId)}/image?generation=${generation}`, session)
      .then(value => { if (current) { url = URL.createObjectURL(value); setSource(url); } })
      .catch(reason => { if (current) setFailure(reason instanceof Error ? reason.message : "원본 그림을 열 수 없습니다."); });
    return () => { current = false; setSource(""); if (url) URL.revokeObjectURL(url); };
  }, [asked, documentId, regionId, generation, session]);
  return <div>
    <button className="link-button" onClick={() => setAsked(!asked)}>{asked ? "원본 그림 닫기" : "원본 그림 보기"}</button>
    {asked && failure && <p className="hint">{failure}</p>}
    {asked && !failure && !source && <Pending compact title="원본 그림을 불러오는 중"/>}
    {asked && source && <img src={source} alt="원본 그림" style={{ display: "block", maxWidth: "100%", marginTop: 8 }}/>}
  </div>;
}

// The original picture of the region an element was read from, when the server can show one (1.5).
export function SourcePicture({ reference, session }: { reference: ElementRef; session: Session }) {
  const [regionId, setRegionId] = useState("");
  useEffect(() => {
    let current = true;
    setRegionId("");
    void get<ReadView>(`/v1/documents/${reference.document_id}/elements/${encodeURIComponent(reference.element_id)}?generation=${reference.generation}`, session)
      .then(view => { if (current && view.region_image_available) setRegionId(view.element.region_ids[0] ?? ""); })
      .catch(() => undefined);  // no picture is offered for what cannot be read
    return () => { current = false; };
  }, [reference.document_id, reference.element_id, reference.generation, session]);
  if (!regionId) return null;
  return <OriginalImage key={`${reference.document_id}:${reference.generation}:${regionId}`}
    documentId={reference.document_id} regionId={regionId} generation={reference.generation} session={session}/>;
}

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
  if (!view) return <Pending compact title="요소를 불러오는 중"/>;
  const element = view.element;
  return <div className="evidence element-view">
    <p className="hint">{element.element_type}{element.text_role ? ` (${element.text_role})` : ""} · 세대 {element.generation} · {QUALITY[element.quality_status] ?? element.quality_status}
      · 출처 {element.provenance.origin}{element.provenance.confidence !== null ? ` ${Math.round(element.provenance.confidence * 100)}%` : ""}
      · 위치 {element.source_locations.map(locationLabel).join(", ")}</p>
    <p className="result-text">{element.text || "텍스트가 없는 요소입니다."}</p>
    {view.region_image_available && element.region_ids.length > 0 && <OriginalImage key={`${reference.document_id}:${element.generation}:${element.region_ids[0]}`}
      documentId={reference.document_id} regionId={element.region_ids[0]} generation={element.generation} session={session}/>}
    {element.extension && <details><summary className="link-button">구조 정보</summary>
      <pre className="result-text">{JSON.stringify(element.extension, null, 2)}</pre></details>}
    {view.context_elements?.length ? <details><summary className="link-button">주변 요소 {view.context_elements.length}개</summary>
      {view.context_elements.map(item => <p key={item.element_id} className="hint">{item.element_type} · {item.text.slice(0, 160)}</p>)}</details> : null}
  </div>;
}

// Request order across the screen: a document's view is replaced only by the response of a request started after
// the one whose response is shown (a slower, older response never reverts a newer status).
const nextRequest = createCounter();

function parseTags(text: string) {
  return [...new Set(text.split(",").map(item => item.trim()).filter(Boolean))];
}

// Model choices of the upload, grouped by what they do to the document. Every upload task type is in one group.
const MODEL_GROUPS: { label: string; hint: string; tasks: readonly (typeof UPLOAD_TASKS)[number][] }[] = [
  { label: "읽기 모델", hint: "문서를 읽는 데 쓸 모델입니다", tasks: ["layout_analysis", "ocr"] },
  { label: "요소 인식", hint: "표·차트·도식·수식·서식과 이미지를 이해합니다",
    tasks: ["table_recognition", "chart_recognition", "diagram_recognition", "formula_recognition", "form_recognition", "image_description"] },
  { label: "검색 준비", hint: "검색에 쓸 임베딩을 만듭니다", tasks: ["embedding"] },
];

// The upload's applied values in words: what the server will use when nothing is chosen is its default model.
export function uploadSummary(selection: Record<string, string[]>, denyExternalTransfer: boolean) {
  const chosen = Object.keys(selectedModels(selection)).length;
  return { models: chosen ? `${chosen}개 기능 모델 지정 · 나머지 기본 모델` : "기본 모델 사용",
    transfer: denyExternalTransfer ? "외부 전송 금지" : "외부 전송 허용" };
}

function UploadCard({ session, requester, onUploaded, onError }: {
  session: Session; requester: RequesterView; onUploaded: () => void; onError: (reason: unknown) => void;
}) {
  const collections = requester.collection_ids ?? [];
  const [file, setFile] = useState<File>();
  const [collection, setCollection] = useState(collections[0] ?? "");
  const [tags, setTags] = useState("");
  const [deny, setDeny] = useState(false);
  const [options, setOptions] = useState<Record<string, ModelOptions>>();
  const [selection, setSelection] = useState<Record<string, string[]>>({});
  const [progress, setProgress] = useState<number | null>();
  const [duplicate, setDuplicate] = useState(false);
  const [review, setReview] = useState({ a: false, b: false });
  const [ocrChoice, setOcrChoice] = useState<ReadChoice>("");
  const [dpi, setDpi] = useState("");
  const format = file ? formatOf(file.name) : undefined;
  const pageOcr = pageOcrOf(format, ocrChoice, dpi);

  useEffect(() => {
    let current = true;
    setOptions(undefined);
    void get<Record<string, ModelOptions>>("/v1/model-options/catalog?purpose=upload", session)
      .then(value => { if (current) setOptions(value); })
      .catch(reason => { if (current) { setOptions({}); onError(reason); } });
    return () => { current = false; };
  }, [session]);

  async function submit(event: FormEvent, allowDuplicate = false) {
    event.preventDefault();
    if (!file || !collection || pageOcr.error) return;
    setDuplicate(false);
    const modelSelection = selectedModels(selection);
    try {
      setProgress(0);
      await upload(file, { collectionId: collection, tags: parseTags(tags), modelSelection, denyExternalTransfer: deny, allowDuplicate,
        pageOcr: pageOcr.value, refinement: review.a || review.b ? review : undefined }, session, setProgress);
      setFile(undefined); setTags(""); setDeny(false); setOcrChoice(""); setDpi(""); setReview({ a: false, b: false });
      onUploaded();
    } catch (reason) {
      if (reason instanceof ApiError && reason.code === "DUPLICATE_DOCUMENT") setDuplicate(true);
      else onError(reason);
    } finally { setProgress(undefined); }
  }

  const summary = uploadSummary(selection, deny);
  const tagList = parseTags(tags);
  const groups = MODEL_GROUPS.map(group => ({ ...group, tasks: group.tasks.filter(task => options?.[task] || selection[task]?.length) }))
    .filter(group => group.tasks.length);
  const chosen = Object.keys(selectedModels(selection)).length;
  return <section className="card upload-card" aria-labelledby="upload-title">
    <div className="section-heading"><div><h2 id="upload-title">문서 등록</h2></div></div>
    <form onSubmit={event => void submit(event)}>
      <label className={"file-drop" + (file ? " has-file" : "")}>
        <input type="file" onChange={event => setFile(event.target.files?.[0])} aria-label="업로드할 파일"/>
        <span className="upload-symbol" aria-hidden="true"><svg viewBox="0 0 24 24"><path d="M6 3h8l4 4v14H6z"/><path className="open" d="M14 3v4h4M12 17v-6M9.5 13.5 12 11l2.5 2.5"/></svg></span>
        <strong>{file ? file.name : "파일을 선택하거나 끌어다 놓으세요"}</strong>
        <span>{file ? formatBytes(file.size) : "PDF · DOC(X) · HWP(X) · XLS(X) · PPT(X) · 이미지 · 텍스트, 200MB 이하"}</span>
      </label>
      <fieldset className="form-section">
        <legend>문서 정보</legend>
        <div className="field-pair">
          <label className="field">컬렉션
            {collections.length ? <select value={collection} onChange={event => setCollection(event.target.value)}>
              {collections.map(item => <option key={item} value={item}>{item}</option>)}
            </select> : <input value={collection} onChange={event => setCollection(event.target.value)} placeholder="컬렉션 ID"/>}
          </label>
          <label className="field">태그 <input value={tags} onChange={event => setTags(event.target.value)} placeholder="쉼표로 구분 (예: 계약, 2024)"/></label>
        </div>
      </fieldset>
      <details className="form-section is-collapsible">
        <summary><span className="form-section-title">처리 모델</span><span className="form-section-value">{summary.models}</span></summary>
        <p className="form-section-hint">고르지 않은 기능은 설정의 기본 모델로 처리하고, 쓸 수 없으면 설정한 대체 모델로 넘어갑니다.
          임베딩은 검색 공간이 달라지지 않도록 대체 모델로 넘어가지 않습니다. 모델을 직접 고르면 그 모델만 쓰고 다른 모델로 바꾸지 않습니다.</p>
        {groups.map(group => <div key={group.label} className="model-group">
          <h4>{group.label}<small>{group.hint}</small></h4>
          <div className="model-group-fields">
            {group.tasks.map(task => <ModelChoice key={task} task={task} label={TASK_LABELS[task]} options={options?.[task]}
              value={selection[task] ?? []} onChange={value => setSelection(current => ({ ...current, [task]: value }))}/>)}
          </div>
        </div>)}
        {!options ? <p className="hint">고를 수 있는 모델을 불러오고 있어요.</p>
          : !groups.length && <p className="hint">고를 수 있는 모델이 없습니다. 기본 모델로 처리합니다.</p>}
        {chosen > 0 && <button type="button" className="text-button" onClick={() => setSelection({})}>모두 기본 모델로 되돌리기</button>}
      </details>
      <details className="form-section is-collapsible">
        <summary><span className="form-section-title">문서 읽기 방식</span>
          <span className="form-section-value">{ocrChoice === "force" ? "정밀 분석 · 모든 쪽 강제 OCR" : ocrChoice === "whole" ? "정밀 분석"
            : ocrChoice === "default" ? "원본 + 이미지 분석" : "설정의 기본값"}</span></summary>
        <p className="form-section-hint">PDF·이미지 문서에만 적용됩니다. 기본은 글자를 원본에서 읽고 그림·스캔된 쪽만 이미지 분석으로 읽습니다.
          문서가 복잡하거나 여러 요소가 섞여 있을 때만 정밀 분석을 고르세요. 모든 쪽을 모델로 읽어 비용이 많이 들고, 외부 전송을 금지한 문서는
          외부 모델로 읽지 않습니다.</p>
        <div className="field-pair">
          <label className="field">읽는 방식<select value={ocrChoice} disabled={!!file && !hasPageReading(format)}
            onChange={event => { const next = event.target.value as ReadChoice;
              if (COSTLY(next) && !window.confirm(COST_WARNING)) return; setOcrChoice(next); }}>
            <option value="">설정의 기본값 사용</option>
            <option value="default">원본에서 읽고 그림만 이미지 분석으로</option>
            <option value="whole">정밀 분석 (비용 많음)</option>
            <option value="force">정밀 분석 + 모든 쪽 강제 OCR (비용 많음)</option>
          </select></label>
          <label className="field">DPI<input inputMode="numeric" value={dpi} placeholder="기본값"
            disabled={!COSTLY(ocrChoice) || (!!file && !hasDpi(format))} onChange={event => setDpi(event.target.value)}/></label>
        </div>
        {pageOcr.error && <p className="settings-alert" role="alert">{pageOcr.error}</p>}
        {!!file && !hasPageReading(format) && <p className="hint">이 파일 형식에는 적용되지 않습니다.</p>}
      </details>
      <fieldset className="form-section">
        <legend>보조 판정</legend>
        {(["a", "b"] as const).map(stage => <label key={stage} className="switch-row">
          <input type="checkbox" role="switch" className="switch" checked={review[stage]}
            onChange={event => setReview(current => ({ ...current, [stage]: event.target.checked }))}/>
          <span><strong>{STAGE_LABELS[stage]}</strong><small>{STAGE_HINTS[stage]} 모델 호출 비용이 듭니다.</small></span></label>)}
      </fieldset>
      <fieldset className="form-section">
        <legend>보안</legend>
        <label className="switch-row"><input type="checkbox" role="switch" className="switch" checked={deny} onChange={event => setDeny(event.target.checked)}/>
          <span><strong>외부 모델 전송 금지</strong><small>켜면 내부 처리 연결의 모델만 사용합니다.</small></span></label>
      </fieldset>
      <p className="apply-summary" aria-live="polite"><span className="apply-label">적용값</span>
        <span>{collection || "컬렉션 미지정"}</span><span>{tagList.length ? `태그 ${tagList.length}개` : "태그 없음"}</span>
        <span>{summary.models}</span><span className={deny ? "is-guarded" : undefined}>{summary.transfer}</span></p>
      {duplicate && <div className="settings-notice" role="status"><p>같은 파일이 이미 등록되어 있습니다.</p>
        <button type="button" className="secondary" onClick={event => void submit(event as unknown as FormEvent, true)}>그래도 새 문서로 등록</button></div>}
      <button className="primary" disabled={!file || !collection || !!pageOcr.error || progress !== undefined}>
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
  const [reviewing, setReviewing] = useState(false);
  const [ocrChoice, setOcrChoice] = useState<ReadChoice>("");
  const [dpi, setDpi] = useState("");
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

  const attributes = item.document;
  return <article className="doc-row">
    <div className="document-card-head">
      <span className="document-format" aria-hidden="true">{(view.file_name.includes(".") ? view.file_name.split(".").pop()! : attributes?.format ?? "").slice(0, 4).toUpperCase()}</span>
      <div className="document-name"><strong>{view.file_name.normalize("NFC")}</strong>
        <small>{attributes ? `${attributes.collection_id} · ${formatBytes(attributes.size_bytes)}` : "진행 상태만 볼 수 있습니다"}
          {attributes?.tags.map(tag => <span key={tag} className="tag-chip">#{tag}</span>)}</small></div>
      <span className={"search-state" + (view.searchable ? " is-on" : "")}>{view.searchable ? "검색 가능" : "검색 안 됨"}</span>
    </div>
    <ProcessProgress status={view}/>
    <div className="document-details">
      {view.warnings.map(warning => <div key={warning} className="settings-inline-notice" role="note">⚠ {WARNING_LABELS[warning] ?? warning}</div>)}
      {view.reading && view.reading.unprocessed > 0 && <p className="hint">읽지 못한 범위 {view.reading.unprocessed}곳{" "}
        {view.reading.reprocess_unavailable ? `· 지금은 다시 읽을 수 없어요: ${view.reading.reprocess_unavailable}`
          : "· 읽지 못한 곳만 다시 읽을 수 있어요."}
        {!view.reading.reprocess_unavailable && REPROCESSABLE.has(view.phase) && !blocked && !reprocessing &&
          <button className="secondary" disabled={busy} onClick={() => void act(() => post(`/v1/documents/${id}/reprocess`, session,
            { reason: "user_request", scope: "unprocessed" }))}>읽지 못한 범위만 다시 읽기</button>}</p>}
      {view.reading?.page_ocr && <p className="hint">{pageOcrLabel(view.reading.page_ocr)}</p>}
      {view.reading && unplacedLabel(view.reading.unplaced_pages) && <p className="settings-inline-notice">{unplacedLabel(view.reading.unplaced_pages)}</p>}
      {view.reading && imageOcrLabel(view.reading.image_ocr) && <p className="settings-inline-notice">{imageOcrLabel(view.reading.image_ocr)}</p>}
      {view.reading && view.reading.images.units > 0 && <p className={view.reading.images.failed || view.reading.images.waiting ? "settings-inline-notice" : "hint"}>{readingLabel(view.reading.images)}</p>}
      {view.failure && <p className="settings-inline-notice">처리에 실패했습니다. {FAILURE_REASON_LABELS[view.failure.reason] ?? ""} {failureActionLabel(view.failure)}</p>}
      {view.reprocess && REPROCESS_RESULTS[view.reprocess.state] && <p className={view.reprocess.state === "failed"
        || view.reprocess.state === "rejected" ? "settings-inline-notice" : "hint"}>{REPROCESS_RESULTS[view.reprocess.state]}
        <span className="hint-time"> {new Date(view.reprocess.updated_at).toLocaleString("ko-KR")}</span></p>}
      {view.approval_state && view.approval_state !== "not_evaluated" && <p className="hint">보안: {APPROVAL_LABELS[view.approval_state]}
        {view.approval_state === "pending" && (approver ? " · 보안 승인 화면에서 검토할 수 있습니다." : " · 승인되기 전에는 검색되지 않습니다.")}</p>}
      <div className="actions">
        {PAUSABLE.has(view.phase) && !view.paused && !blocked && <button className="secondary" disabled={busy} onClick={() => void control("pause")}>일시 중단</button>}
        {view.paused && <button className="secondary" disabled={busy} onClick={() => void control("resume")}>재개</button>}
        {view.phase === "failed" && !blocked && <button className="secondary" disabled={busy} onClick={() => void control("retry")}>다시 시도</button>}
        {REPROCESSABLE.has(view.phase) && !blocked && !reprocessing && hasPageReading(attributes?.format) && <>
          <select aria-label="재처리의 읽는 방식" value={ocrChoice} disabled={busy}
            onChange={event => { const next = event.target.value as ReadChoice;
              if (COSTLY(next) && !window.confirm(COST_WARNING)) return; setOcrChoice(next); }}>
            <option value="">현재 방식 유지</option>
            <option value="revert">문서 지정 취소 (설정의 기본값으로)</option>
            <option value="default">원본에서 읽고 그림만 이미지 분석으로</option>
            <option value="whole">정밀 분석 (비용 많음)</option>
            <option value="force">정밀 분석 + 모든 쪽 강제 OCR (비용 많음)</option>
          </select>
          {hasDpi(attributes?.format) && COSTLY(ocrChoice) && <input aria-label="재처리의 DPI" inputMode="numeric"
            value={dpi} placeholder="DPI" disabled={busy} onChange={event => setDpi(event.target.value)}/>}
        </>}
        {REPROCESSABLE.has(view.phase) && !blocked && !reprocessing && <button className="secondary" disabled={busy || !!pageOcrOf(attributes?.format, ocrChoice, dpi).error}
          onClick={() => {
            const change = ocrChoice === "revert" ? "auto" : pageOcrOf(attributes?.format, ocrChoice, dpi).value;
            // the reprocess asked for is sent as chosen; what was chosen for it is not kept for the next one
            void act(async () => { await post(`/v1/documents/${id}/reprocess`, session, { reason: "user_request", ...(change ? { page_ocr: change } : {}) });
              setOcrChoice(""); setDpi(""); });
          }}>재처리</button>}
        {attributes && <button className="secondary" disabled={busy}
          onClick={() => void download(`/v1/ingest/${id}/source`, session, view.file_name).catch(onError)}>원본</button>}
        {view.phase !== "deleting" && view.phase !== "deleted" && <button className="secondary danger" disabled={busy}
          onClick={() => { if (confirm("문서를 삭제할까요? 되돌릴 수 없습니다.")) void control("cancel"); }}>삭제</button>}
      </div>
      {attributes && <details className="row-more">
        <summary>태그 · 접근 태그</summary>
        <form className="inline-form" onSubmit={event => {
          event.preventDefault();
          void act(() => put(`/v1/documents/${id}/tags`, session, { tags: parseTags(tags) }));
        }}><label htmlFor={`tags-${id}`}>태그</label>
          <input id={`tags-${id}`} value={tags} onChange={event => setTags(event.target.value)} placeholder="쉼표로 구분"/>
          <button className="secondary" disabled={busy}>저장</button></form>
        <form className="inline-form" onSubmit={event => {
          event.preventDefault();
          if (!confirm("접근 태그를 바꾸면 이 문서를 볼 수 있는 사용자가 바로 달라집니다. 저장할까요?")) return;
          void act(() => put(`/v1/documents/${id}/access-tags`, session, { access_tags: parseTags(accessTags) }));
        }}><label htmlFor={`access-tags-${id}`}>접근 태그</label>
          <input id={`access-tags-${id}`} value={accessTags} onChange={event => setAccessTags(event.target.value)} placeholder="쉼표로 구분"/>
          <button className="secondary" disabled={busy || live}>저장</button></form>
        {live && <p className="hint">처리 중에는 접근 태그를 바꿀 수 없습니다.</p>}
      </details>}
      {attributes && <details className="row-more" onToggle={event => setReviewing((event.target as HTMLDetailsElement).open)}>
        <summary>보조 판정 · 오탈자 추천</summary>
        {reviewing && <Refinement key={`${contentAccessKey(view)}|${reload}`} id={id} session={session}
          canChange={!blocked} onError={onError}/>}
      </details>}
      {attributes && <details className="row-more" onToggle={event => setStructure((event.target as HTMLDetailsElement).open)}>
        <summary>문서 정보 · 원본 구조</summary>
        <dl className="facts doc-facts">
          <div><dt>형식</dt><dd>{attributes.format.toUpperCase()} · {formatBytes(attributes.size_bytes)}</dd></div>
          <div><dt>등록</dt><dd>{new Date(attributes.created_at).toLocaleString("ko-KR")}</dd></div>
          <div><dt>제목</dt><dd>{attributes.title || "추출된 제목 없음"}</dd></div>
          <div><dt>컬렉션</dt><dd>{attributes.collection_id}</dd></div>
          <div><dt>접근 태그</dt><dd>{attributes.access_tags.length ? attributes.access_tags.join(", ") : "없음 (컬렉션 권한만 적용)"}</dd></div>
          <div><dt>마지막 상태 변경</dt><dd>{new Date(view.updated_at).toLocaleString("ko-KR")}</dd></div>
          <div className="wide"><dt>문서 ID</dt><dd className="mono">{id}</dd></div>
        </dl>
        {structure && <SourceUnits key={`${contentAccessKey(view)}|${reload}`} id={id} session={session} onError={onError}/>}
      </details>}
    </div>
  </article>;
}

// Rendered inside the app's `AccessGate`: hidden until the session's requester is confirmed, mounted afresh for
// another requester.
export function Documents({ session, requester, onError }: {
  session: Session; requester: RequesterView; onError: (reason: unknown) => void;
}) {
  // Each listed item keeps the number of the request that read it (see `nextRequest`).
  const [items, setItems] = useState<{ item: DocumentListItem; seq: number }[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const listLoad = useRef(0);  // the latest full reload; an older reload or a page appended to an older list is dropped
  const [reload, setReload] = useState(0);  // completed full reloads: open source structures are checked again
  const canUpload = requester.permissions.includes("document_upload");
  const approver = requester.permissions.includes("document_approval");

  async function load(next?: string) {
    const list = next ? listLoad.current : ++listLoad.current;
    const seq = nextRequest();
    const page = await get<Page<DocumentListItem>>("/v1/documents" + (next ? `?cursor=${encodeURIComponent(next)}` : ""), session);
    if (list !== listLoad.current) return;
    if (!next) setReload(value => value + 1);
    const read = page.items.map(item => ({ item, seq }));
    setItems(current => next ? [...current.filter(entry => !read.some(item => item.item.status.document_id === entry.item.status.document_id)), ...read] : read);
    setCursor(page.continuation.has_more ? page.continuation.next_cursor : null);
  }

  useEffect(() => { void load().catch(onError); }, [session]);

  return <div className="grid">
    {canUpload ? <UploadCard session={session} requester={requester} onUploaded={() => void load().catch(onError)} onError={onError}/>
      : <section className="card"><p className="hint">문서 등록 권한이 없습니다.</p></section>}
    <section className="card documents-card" aria-labelledby="documents-title">
      <div className="section-heading"><div>
        <h2 id="documents-title">문서 <span className="count-pill">{items.length}</span></h2></div>
        <button className="text-button" onClick={() => void load().catch(onError)}>새로 고침</button></div>
      {!items.length && <div className="empty-state"><strong>등록된 문서가 없습니다</strong><p>문서를 등록하면 처리 상태가 여기에 표시됩니다.</p></div>}
      {items.map(({ item, seq }) => <DocumentRow key={item.status.document_id} item={item} seq={seq} reload={reload}
        session={session} approver={approver} onChanged={() => void load().catch(onError)} onError={onError}/>)}
      {cursor && <button className="secondary" onClick={() => void load(cursor).catch(onError)}>더 보기</button>}
    </section>
  </div>;
}
