import { useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";
import { get, put, remove } from "../api";
import { Pending } from "../Pending";
import type { PageOcr, SecurityAssessmentMode, SecurityAssessmentSettings, Session, TaskModelDefault } from "../api";
import { CAPABILITY_LABELS, TASKS, categories, compatible, isUnconfirmed, moveFallback, pageOcrProblem, pageOcrSupport, serviceName, servicesFor, statusLabel } from "./configuration";
import type { Page, ScreenProps, TaskSpec } from "./configuration";

function TaskModelSelector({ task, data, session, busy, perform, patch, navigate, openModel }: ScreenProps & { task: TaskSpec }) {
  const meta = TASKS[task.task_type];
  const stored = data.defaults.find(item => item.task_type === task.task_type);
  const [draft, setDraft] = useState<{ model: string; fallbacks: string[]; revision: string | null; pageOcr: PageOcr }>();
  const model = draft?.model ?? stored?.model_id ?? "";
  const fallbacks = draft?.fallbacks ?? stored?.fallback_model_ids ?? [];
  // The operator default of the page reading belongs to the layout parser alone; saved with it, so it is read from
  // the same stored default and never overwritten by a stale one (the save is compare-and-set on `updated_at`).
  const hasPageOcr = task.task_type === "layout_analysis";
  const pageOcr: PageOcr = draft?.pageOcr ?? stored?.page_ocr ?? {};
  const pageOcrIssue = hasPageOcr && model ? pageOcrProblem(pageOcr, pageOcrSupport(data, model)) : "";
  const revision = draft ? draft.revision : stored?.updated_at ?? null;
  const conflict = !!draft && revision !== (stored?.updated_at ?? null);
  const candidates = data.models.filter(item => compatible(item, task));
  const valid = (id: string) => candidates.some(item => item.model_id === id);
  const ready = (id: string) => candidates.some(item => item.model_id === id && item.availability.state === "ready");
  const optionName = (id: string) => {
    const item = data.models.find(value => value.model_id === id);
    return item ? item.display_name + " · " + serviceName(data, item.provider_id) + " · " + statusLabel(data, item) : id + " (등록 정보 없음)";
  };
  function edit(next: string, ordered: string[]) {
    setDraft({ model: next, fallbacks: ordered, revision, pageOcr });
  }
  function editPageOcr(next: PageOcr) {
    setDraft({ model, fallbacks, revision, pageOcr: next });
  }
  async function save(event: FormEvent) {
    event.preventDefault();
    if (!draft || conflict || busy) return;
    if (model && (!valid(model) || (task.fallback_supported && fallbacks.some(id => !valid(id))) || pageOcrIssue)) return;
    if (await perform(async () => {
      if (!model) {
        if (revision) await remove("/v1/task-model-defaults/" + encodeURIComponent(task.task_type) +
          "?expected_updated_at=" + encodeURIComponent(revision), session);
        patch(current => ({ ...current, defaults: current.defaults.filter(item => item.task_type !== task.task_type) }));
      } else {
        const page = Object.fromEntries(Object.entries(pageOcr).filter(([, value]) => value !== undefined)) as PageOcr;
        const item = { task_type: task.task_type, model_id: model, fallback_model_ids: task.fallback_supported ? fallbacks : [],
          ...(hasPageOcr ? { page_ocr: Object.keys(page).length ? page : null } : {}), expected_updated_at: revision };
        const defaults = await put<TaskModelDefault[]>("/v1/task-model-defaults", session, { defaults: [item] });
        // Shown at once; kept even if the full read that follows fails (R03).
        if (Array.isArray(defaults)) patch(current => ({ ...current, defaults }));
      }
    })) setDraft(undefined);
  }
  const addable = categories(data).filter(category => task.model_types.includes(category.modelType));
  const current = data.models.find(item => item.model_id === stored?.model_id);
  return <form className="settings-panel" data-dirty={!!draft} onSubmit={save}>
    <header className="settings-panel-head">
      <div><h3>{meta.label}</h3><p>{meta.description}</p></div>
      <span className={"badge " + (stored ? "completed" : "")}>{stored ? current?.display_name ?? stored.model_id : "미지정"}</span>
    </header>
    <div className="settings-panel-body">
      <label className="field">기본 모델<select value={model} disabled={busy}
        onChange={event => edit(event.target.value, event.target.value ? fallbacks.filter(id => id !== event.target.value) : [])}>
        <option value="">지정 안 함</option>
        {model && !valid(model) && <option value={model}>{optionName(model)} · 작업 요건 불충족</option>}
        {candidates.map(item => <option key={item.model_id} value={item.model_id}>{optionName(item.model_id)}</option>)}
      </select><small>필요한 지원 기능: {task.capabilities.map(cap => CAPABILITY_LABELS[cap] ?? cap).join(", ")}</small></label>
      {model && data.models.some(item => item.model_id === model && isUnconfirmed(data, item)) ?
        <p className="settings-alert">기본 모델의 API 연결을 바꾼 뒤 최신 상태를 불러오지 못했습니다. 새로 고침으로 사용 가능 여부를 확인하세요.</p> :
        model && !ready(model) && <p className="settings-alert">현재 기본 모델을 실행에 사용할 수 없습니다. 모델 설정과 연결 상태를 확인하세요.</p>}
      {!candidates.length && <p className="settings-alert">이 기능에 지정할 수 있는 모델이 없습니다. 먼저 모델을 등록하세요.</p>}
      {hasPageOcr && <fieldset className="settings-fallbacks" disabled={busy || !model}>
        <span className="field-label">읽는 방식 기본값 <small>업로드와 재처리에서 문서가 따로 고르지 않을 때 쓰는 값입니다.</small></span>
        <label className="switch-row"><input type="checkbox" role="switch" className="switch" checked={!!pageOcr.whole_document}
          onChange={event => editPageOcr(event.target.checked ? { ...pageOcr, whole_document: true } : { whole_document: false })}/>
          <span><strong>문서 전체 파서를 기본으로 사용</strong><small>끄면 글자는 원본에서 읽고 이미지만 이미지 파서로 읽습니다(비용이 적음).
            켜면 모든 문서의 모든 쪽을 이 파서로 읽어 비용이 많이 듭니다.</small></span></label>
        {pageOcr.whole_document && <>
        <label className="field">OCR 방식<select value={pageOcr.ocr ?? ""}
          onChange={event => editPageOcr({ ...pageOcr, ocr: event.target.value ? event.target.value as "force" : undefined })}>
          <option value="">자동 — 스캔으로 판정한 쪽만 강제 OCR</option>
          <option value="force">모든 쪽 강제 OCR (문서 페이지 전체 OCR)</option>
        </select><small>모든 쪽을 강제 OCR로 읽으면 쪽 안의 그림도 쪽 읽기가 함께 읽으므로 그림을 따로 읽지 않습니다. 문서 전체를 외부 파서로 보내므로
          외부 전송을 금지한 문서에는 쓸 수 없습니다.</small></label>
        <label className="field">DPI (PDF만)<input type="number" inputMode="numeric" min={1} value={pageOcr.dpi ?? ""} placeholder="지정 안 함"
          onChange={event => editPageOcr({ ...pageOcr, dpi: event.target.value === "" ? undefined : Number(event.target.value) })}/>
          <small>{(() => { const range = pageOcrSupport(data, model)?.dpi_range;
            return range ? `이 파서는 ${range[0]}–${range[1]}를 받습니다. 강제 OCR로 읽는 쪽에만 적용합니다.` : "이 파서는 DPI 지정을 받지 않습니다."; })()}</small></label>
        </>}
        {pageOcrIssue && <p className="settings-alert" role="alert">{pageOcrIssue}</p>}
      </fieldset>}
      {task.task_type === "ocr" && !model && <p className="hint">지정하지 않으면 그림은 문서 전체 파서로 읽지 않고 미처리로 남습니다. 문서 상태에서 개수와 이유를 볼 수 있습니다.</p>}
      {task.fallback_supported && model && <div className="settings-fallbacks">
        <span className="field-label">대체 모델 <small>기본 모델을 쓸 수 없을 때 위에서부터 순서대로 검토합니다.</small></span>
        {fallbacks.length > 0 && <ol>{fallbacks.map((id, index) => <li className="settings-fallback" key={id}>
          <span>{optionName(id)}{!valid(id) ? " · 작업 요건 불충족" : ""}</span>
          <span className="fallback-actions">
            <button type="button" className="icon-button" disabled={busy || index === 0} aria-label={optionName(id) + " 우선순위 올리기"}
              onClick={() => edit(model, moveFallback(fallbacks, index, -1))}><svg viewBox="0 0 20 20" aria-hidden="true"><path d="m6 12 4-4 4 4"/></svg></button>
            <button type="button" className="icon-button" disabled={busy || index === fallbacks.length - 1} aria-label={optionName(id) + " 우선순위 내리기"}
              onClick={() => edit(model, moveFallback(fallbacks, index, 1))}><svg viewBox="0 0 20 20" aria-hidden="true"><path d="m6 8 4 4 4-4"/></svg></button>
            <button type="button" className="icon-button" disabled={busy} aria-label={optionName(id) + " 제거"}
              onClick={() => edit(model, fallbacks.filter(item => item !== id))}><svg viewBox="0 0 20 20" aria-hidden="true"><path d="m6 6 8 8M14 6l-8 8"/></svg></button>
          </span>
        </li>)}</ol>}
        <select aria-label="대체 모델 추가" disabled={busy || fallbacks.length >= 10} value=""
          onChange={event => { if (event.target.value) edit(model, [...fallbacks, event.target.value]); }}>
          <option value="">+ 대체 모델 추가</option>
          {candidates.filter(item => item.model_id !== model && !fallbacks.includes(item.model_id)).map(item =>
            <option key={item.model_id} value={item.model_id}>{optionName(item.model_id)}</option>)}
        </select>
      </div>}
      {!task.fallback_supported && !!stored?.fallback_model_ids.length && <p className="hint">이전에 저장된 대체 모델은 임베딩 실행에 사용되지 않습니다.
        설정을 다시 저장하면 이 작업의 대체 모델 목록을 비웁니다.</p>}
      {conflict && <p className="settings-alert">다른 변경이 반영되었습니다. 취소 후 최신 설정에서 다시 편집하세요.</p>}
      <div className="panel-links">
        {data.models.some(item => item.model_id === model) && <button type="button" className="text-button"
          onClick={() => navigate("models", undefined, model)}>기본 모델 상세</button>}
        {addable.map(category => <button key={category.key} type="button" className="text-button"
          disabled={busy || !servicesFor(data, category).length} onClick={() => openModel({ category: category.key })}>+ {category.label} 등록</button>)}
        {stored?.updated_at && <span className="hint">마지막 저장 {new Date(stored.updated_at).toLocaleString("ko-KR")}</span>}
      </div>
    </div>
    {draft && <footer className="settings-panel-foot"><button type="button" className="secondary" disabled={busy} onClick={() => setDraft(undefined)}>취소</button>
      <button className="primary" disabled={busy || conflict || !!pageOcrIssue ||
        (!!model && (!valid(model) || (task.fallback_supported && fallbacks.some(id => !valid(id)))))}>저장</button></footer>}
  </form>;
}

function AssessmentSettings({ session, busy, perform, onError, refresh }: Pick<ScreenProps, "session" | "busy" | "perform"> & {
  onError: (reason: unknown) => void; refresh: number;
}) {
  const [held, setHeld] = useState<{ session: Session; value: SecurityAssessmentSettings }>();
  const [draft, setDraft] = useState<{ text: string; mode: SecurityAssessmentMode; revision: string | null }>();
  const [notice, setNotice] = useState("");
  const [attempt, setAttempt] = useState(0);
  const [failed, setFailed] = useState(false);
  // The last instructions this session read or saved stay shown when a later read fails (R03-2); another session's never do.
  const settings = held?.session === session ? held.value : undefined;
  // A save supersedes reads started before it, so a slower earlier read never replaces the saved value.
  const generation = useRef(0);
  const latestSession = useRef(session);
  latestSession.current = session;
  const text = draft?.text ?? settings?.additional_instructions ?? "";
  const mode = draft?.mode ?? settings?.mode ?? "document";
  const conflict = !!draft && !!settings && draft.revision !== settings.updated_at;
  useEffect(() => {
    let alive = true;
    const started = generation.current;
    setFailed(false);
    void get<SecurityAssessmentSettings>("/v1/security-assessment-settings", session).then(value => {
      if (alive && started === generation.current) setHeld({ session, value });
    }).catch(reason => { if (alive && started === generation.current) { setFailed(true); onError(reason); } });
    return () => { alive = false; };
  }, [session, refresh, attempt]);
  // Never keep an edit across a change of session.
  useEffect(() => { setDraft(undefined); setNotice(""); }, [session]);
  function retry() { setFailed(false); setAttempt(value => value + 1); }
  async function save(event: FormEvent) {
    event.preventDefault();
    if (!draft || !settings || busy || conflict) return;
    const saved = await perform(async () => {
      const value = await put<SecurityAssessmentSettings>("/v1/security-assessment-settings", session, {
        additional_instructions: draft.text.trim() || null, expected_updated_at: draft.revision, mode: draft.mode,
      });
      // Shown at once; a successful full read afterwards reads the instructions again (R03).
      generation.current++;
      if (value && latestSession.current === session) setHeld({ session, value });
    });
    if (saved) {
      const resumed = settings.mode === "disabled" && draft.mode === "document";
      setDraft(undefined);
      setNotice(resumed ? "판별 설정을 저장했습니다. 판별을 생략했던 문서를 다시 판별합니다." : "판별 설정을 저장했습니다.");
    }
  }
  return <form className="settings-panel" data-dirty={!!draft} onSubmit={save}>
    <header className="settings-panel-head"><div><h3>판별 방식과 지침</h3>
      <p>기본 지침에 기관의 추가 기준을 덧붙입니다. 승인 필요 여부를 정하는 시스템 정책은 바뀌지 않습니다.</p></div></header>
    <div className="settings-panel-body">
    {settings ? <>
      <dl className="facts">
        <div><dt>기본 지침</dt><dd className="mono">{settings.base_instructions_version} (시스템 관리)</dd></div>
        <div><dt>추가 지침</dt><dd>{settings.additional_instructions_version ?? "없음"}{settings.updated_at ?
          " · " + (settings.updated_by?.user_id ?? "") + " · " + new Date(settings.updated_at).toLocaleString("ko-KR") : ""}</dd></div>
      </dl>
      <label className="field">판별 방식<select disabled={busy} value={mode}
        onChange={event => { setDraft({ text, mode: event.target.value as SecurityAssessmentMode, revision: draft ? draft.revision : settings.updated_at }); setNotice(""); }}>
        <option value="document">문서 단위 판별 (기본)</option>
        <option value="disabled">사용 안 함</option>
        <option value="content" disabled>내용 단위 판별 (예정)</option>
      </select>
        <small>{mode === "disabled" ? "새 문서는 판별 없이 처리되며 판별하지 않은 문서로 표시됩니다. 기존 승인·반려와 접근 제한은 유지됩니다."
          : "문서를 추출한 뒤 게시 전에 문서 전체를 한 번 판별합니다. 질문할 때는 판별하지 않습니다."}</small></label>
      <label className="field">추가 판별 지침<textarea rows={7} maxLength={20000} disabled={busy} value={text}
        onChange={event => { setDraft({ text: event.target.value, mode, revision: draft ? draft.revision : settings.updated_at }); setNotice(""); }}/>
        <small>저장해도 기존 문서를 다시 판별하지 않습니다.</small></label>
      {notice && <p role="status" className="settings-ok">{notice}</p>}
      {failed && <div className="settings-alert" role="alert">최신 판별 지침을 다시 불러오지 못했습니다. 마지막으로 받은 내용을 표시합니다.
        <button type="button" className="text-button" disabled={busy} onClick={retry}>다시 시도</button></div>}
      {conflict && <p className="settings-alert" role="alert">다른 변경이 반영되었습니다. 취소 후 최신 지침에서 다시 편집하세요.</p>}
    </> : failed ? <div role="alert"><p className="hint">판별 지침 조회에 실패했습니다.</p>
      <button type="button" className="secondary" disabled={busy} onClick={retry}>다시 시도</button></div> :
      <Pending compact title="판별 지침을 불러오는 중"/>}
    </div>
    {settings && draft && <footer className="settings-panel-foot"><button type="button" className="secondary" disabled={busy} onClick={() => setDraft(undefined)}>취소</button>
      <button className="primary" disabled={busy || conflict}>저장</button></footer>}
  </form>;
}

const TITLES: Partial<Record<Page, string>> = {
  ingestion: "문서 분석 및 텍스트 추출", embedding: "임베딩 및 색인",
  search: "검색 및 재순위", agent: "Agent 및 답변 생성", security: "판별 모델 및 지침",
};
const DESCRIPTIONS: Partial<Record<Page, string>> = {
  ingestion: "문서 전체를 읽는 문서 전체 파서와, 이미지 한 장씩 읽는 이미지 파서를 따로 지정합니다. 둘 다 비전 모델(VLM)을 쓸 수 있습니다.",
  embedding: "문서 색인과 질문 검색에 함께 쓰는 기본 임베딩 모델을 지정합니다.",
  search: "검색 후보의 순위를 다시 매기는 모델을 지정합니다.",
  agent: "질문을 분석해 근거를 찾고 답변을 작성하는 모델을 지정합니다.",
  security: "문서와 검색 근거의 보안 등급을 판별하는 모델과 기준을 관리합니다.",
};
export function FunctionSettings(props: ScreenProps & { page: Page; onError: (reason: unknown) => void; refresh: number }) {
  const tasks = props.data.tasks.filter(item => item.active && TASKS[item.task_type]?.page === props.page);
  return <section className="settings-page">
    <header className="settings-page-head"><div><h2>{TITLES[props.page]}</h2><p>{DESCRIPTIONS[props.page]}</p></div></header>
    {props.page === "embedding" && <p className="settings-note">모델을 바꿔도 기존 문서는 자동으로 다시 색인하지 않습니다. 업로드와 질문에서 지원되는 경우 여러 모델을 직접 고를 수 있습니다.</p>}
    {props.page === "agent" && <p className="settings-note">검색어 생성은 Agent 목표 분석에 포함되어 별도 모델을 지정하지 않습니다.</p>}
    {tasks.map(task => <TaskModelSelector key={task.task_type} {...props} task={task}/>)}
    {props.page === "security" && <AssessmentSettings session={props.session} busy={props.busy} perform={props.perform} onError={props.onError} refresh={props.refresh}/>}
  </section>;
}
