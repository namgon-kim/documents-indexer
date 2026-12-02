import { useEffect, useState } from "react";
import type { FormEvent } from "react";
import { get, put, remove } from "../api";
import type { SecurityAssessmentSettings, Session } from "../api";
import { CAPABILITY_LABELS, TASKS, compatible, moveFallback, serviceName, statusLabel } from "./configuration";
import type { Page, ScreenProps, TaskSpec } from "./configuration";

function TaskModelSelector({ task, data, session, busy, perform, navigate, openModel }: ScreenProps & { task: TaskSpec }) {
  const meta = TASKS[task.task_type];
  const stored = data.defaults.find(item => item.task_type === task.task_type);
  const [draft, setDraft] = useState<{ model: string; fallbacks: string[]; revision: string | null }>();
  const model = draft?.model ?? stored?.model_id ?? "";
  const fallbacks = draft?.fallbacks ?? stored?.fallback_model_ids ?? [];
  const revision = draft ? draft.revision : stored?.updated_at ?? null;
  const conflict = !!draft && revision !== (stored?.updated_at ?? null);
  const candidates = data.models.filter(item => compatible(item, task));
  const valid = (id: string) => candidates.some(item => item.model_id === id);
  const ready = (id: string) => candidates.some(item => item.model_id === id && item.availability.state === "ready");
  const optionName = (id: string) => {
    const item = data.models.find(value => value.model_id === id);
    return item ? item.display_name + " · " + serviceName(data, item.provider_id) + " · " + statusLabel(item) : id + " (등록 정보 없음)";
  };
  function edit(next: string, ordered: string[]) {
    setDraft({ model: next, fallbacks: ordered, revision });
  }
  async function save(event: FormEvent) {
    event.preventDefault();
    if (!draft || conflict || busy) return;
    if (model && (!valid(model) || (task.fallback_supported && fallbacks.some(id => !valid(id))))) return;
    if (await perform(async () => {
      if (!model) {
        if (revision) await remove("/v1/task-model-defaults/" + encodeURIComponent(task.task_type) +
          "?expected_updated_at=" + encodeURIComponent(revision), session);
      } else {
        const item = { task_type: task.task_type, model_id: model, fallback_model_ids: task.fallback_supported ? fallbacks : [],
          expected_updated_at: revision };
        await put("/v1/task-model-defaults", session, { defaults: [item] });
      }
    })) setDraft(undefined);
  }
  return <form className="settings-resource" data-dirty={!!draft} onSubmit={save}>
    <h3>{meta.label}</h3><p className="hint">{meta.description}</p>
    <p className="hint">필요한 지원 기능: {task.capabilities.map(cap => CAPABILITY_LABELS[cap] ?? cap).join(", ")}</p>
    <div className="settings-grid"><label>기본 모델<select value={model} disabled={busy}
      onChange={event => edit(event.target.value, event.target.value ? fallbacks.filter(id => id !== event.target.value) : [])}>
      <option value="">지정 안 함</option>
      {model && !valid(model) && <option value={model}>{optionName(model)} · 작업 요건 불충족</option>}
      {candidates.map(item => <option key={item.model_id} value={item.model_id}>{optionName(item.model_id)}</option>)}
    </select></label></div>
    {model && !ready(model) && <p className="settings-inline-notice">현재 기본 모델을 실행에 사용할 수 없습니다. 모델 설정과 연결 상태를 확인하세요.</p>}
    <div className="hint">{!candidates.length ? "호환 모델이 없습니다. " : ""}
      <button type="button" className="text-button" disabled={busy} onClick={() => navigate("models")}>모델 목록</button>
      <button type="button" className="text-button" disabled={busy || !data.providers.length} onClick={() => openModel({ modelType: task.model_types.length === 1 ? task.model_types[0] : undefined })}> · 모델 추가</button>
      {data.models.some(item => item.model_id === model) && <button type="button" className="text-button"
        onClick={() => navigate("models", undefined, model)}> · 기본 모델 상세</button>}
    </div>
    {task.fallback_supported && model && <div className="settings-fallbacks">
      <strong>대체 모델</strong><p className="hint">기본 모델을 선택할 수 없을 때 위에서부터 순서대로 검토합니다.</p>
      {fallbacks.map((id, index) => <div className="settings-fallback" key={id}>
        <span>{index + 1}. {optionName(id)}{!valid(id) ? " · 작업 요건 불충족" : ""}
          {data.models.some(item => item.model_id === id) && <button type="button" className="text-button"
            onClick={() => navigate("models", undefined, id)}>상세</button>}</span>
        <div className="actions">
          <button type="button" className="secondary" disabled={busy || index === 0} aria-label={optionName(id) + " 우선순위 올리기"}
            onClick={() => edit(model, moveFallback(fallbacks, index, -1))}>↑</button>
          <button type="button" className="secondary" disabled={busy || index === fallbacks.length - 1} aria-label={optionName(id) + " 우선순위 내리기"}
            onClick={() => edit(model, moveFallback(fallbacks, index, 1))}>↓</button>
          <button type="button" className="secondary" disabled={busy} onClick={() => edit(model, fallbacks.filter(item => item !== id))}>제거</button>
        </div>
      </div>)}
      <label className="stacked-label">대체 모델 추가<select disabled={busy || fallbacks.length >= 10} value=""
        onChange={event => { if (event.target.value) edit(model, [...fallbacks, event.target.value]); }}>
        <option value="">선택</option>
        {candidates.filter(item => item.model_id !== model && !fallbacks.includes(item.model_id)).map(item =>
          <option key={item.model_id} value={item.model_id}>{optionName(item.model_id)}</option>)}
      </select></label>
    </div>}
    {!task.fallback_supported && !!stored?.fallback_model_ids.length && <p className="hint">이전에 저장된 대체 모델은 임베딩 실행에 사용되지 않습니다.
      설정을 다시 저장하면 이 작업의 대체 모델 목록을 비웁니다.</p>}
    {stored?.updated_at && <p className="hint">마지막 저장: {new Date(stored.updated_at).toLocaleString("ko-KR")}</p>}
    {conflict && <p className="settings-inline-notice">다른 변경이 반영되었습니다. 취소 후 최신 설정에서 다시 편집하세요.</p>}
    {draft && <div className="actions"><button className="primary" disabled={busy || conflict ||
      (!!model && (!valid(model) || (task.fallback_supported && fallbacks.some(id => !valid(id)))))}>저장</button>
      <button type="button" className="secondary" disabled={busy} onClick={() => setDraft(undefined)}>취소</button></div>}
  </form>;
}

function AssessmentSettings({ session, busy, perform, onError, refresh }: Pick<ScreenProps, "session" | "busy" | "perform"> & {
  onError: (reason: unknown) => void; refresh: number;
}) {
  const [held, setHeld] = useState<{ session: Session; refresh: number; attempt: number; value: SecurityAssessmentSettings }>();
  const [draft, setDraft] = useState<{ text: string; revision: string | null }>();
  const [notice, setNotice] = useState("");
  const [attempt, setAttempt] = useState(0);
  const [failed, setFailed] = useState(false);
  const settings = held?.session === session && held.refresh === refresh && held.attempt === attempt ? held.value : undefined;
  const text = draft?.text ?? settings?.additional_instructions ?? "";
  const conflict = !!draft && !!settings && draft.revision !== settings.updated_at;
  useEffect(() => {
    let alive = true;
    setFailed(false);
    void get<SecurityAssessmentSettings>("/v1/security-assessment-settings", session).then(value => {
      if (alive) setHeld({ session, refresh, attempt, value });
    }).catch(reason => { if (alive) { setFailed(true); onError(reason); } });
    return () => { alive = false; };
  }, [session, refresh, attempt]);
  // Never keep an edit across a change of session.
  useEffect(() => { setDraft(undefined); setNotice(""); }, [session]);
  async function save(event: FormEvent) {
    event.preventDefault();
    if (!draft || !settings || busy || conflict) return;
    const saved = await perform(async () => {
      await put<SecurityAssessmentSettings>("/v1/security-assessment-settings", session, {
        additional_instructions: draft.text.trim() || null, expected_updated_at: draft.revision,
      });
    });
    if (saved) { setDraft(undefined); setNotice("판별 지침을 저장했습니다."); }
  }
  return <form className="settings-resource" data-dirty={!!draft} onSubmit={save}>
    <h3>판별 지침</h3><p className="hint">기본 지침에 추가 기준을 덧붙입니다. 승인 필요 여부의 시스템 정책은 변경하지 않습니다.</p>
    {settings ? <><p className="hint">기본 지침 버전: {settings.base_instructions_version} (시스템 관리)</p>
      <label className="stacked-label">추가 판별 지침<textarea rows={7} maxLength={20000} disabled={busy} value={text}
        onChange={event => { setDraft({ text: event.target.value, revision: draft ? draft.revision : settings.updated_at }); setNotice(""); }}/></label>
      <p className="hint">추가 지침 버전: {settings.additional_instructions_version ?? "없음"}{settings.updated_at ?
        " · " + (settings.updated_by?.user_id ?? "") + " · " + new Date(settings.updated_at).toLocaleString("ko-KR") : ""}</p>
      <p className="hint">기존 문서는 자동으로 다시 판별하지 않습니다.</p>
      {notice && <p role="status" className="hint">{notice}</p>}
      {conflict && <p className="settings-inline-notice" role="alert">다른 변경이 반영되었습니다. 취소 후 최신 지침에서 다시 편집하세요.</p>}
      {draft && <div className="actions"><button className="primary" disabled={busy || conflict}>저장</button>
        <button type="button" className="secondary" disabled={busy} onClick={() => setDraft(undefined)}>취소</button></div>}
    </> : failed ? <div role="alert"><p className="hint">판별 지침 조회에 실패했습니다.</p>
      <button type="button" className="secondary" disabled={busy} onClick={() => { setFailed(false); setAttempt(value => value + 1); }}>다시 시도</button></div> :
      <p className="hint">판별 지침을 불러오는 중입니다.</p>}
  </form>;
}

const TITLES: Partial<Record<Page, string>> = {
  ingestion: "문서 분석 및 텍스트 추출", embedding: "임베딩 및 색인",
  search: "검색 및 재순위", agent: "Agent 및 답변 생성", security: "보안 판별",
};
export function FunctionSettings(props: ScreenProps & { page: Page; onError: (reason: unknown) => void; refresh: number }) {
  const tasks = props.data.tasks.filter(item => item.active && TASKS[item.task_type]?.page === props.page);
  return <section className="card settings-screen">
    <div className="section-heading"><div><h2>{TITLES[props.page]}</h2><p className="hint">등록한 모델을 실제 실행 기능에 지정합니다.</p></div></div>
    {props.page === "embedding" && <div className="settings-notice"><p>모델 변경은 기존 문서를 자동으로 재색인하지 않습니다. 업로드 및 질문에서 지원되는 경우 복수 모델을 명시적으로 선택할 수 있습니다.</p></div>}
    {props.page === "agent" && <p className="hint">검색어 생성은 Agent 목표 분석에 포함되어 별도의 모델을 지정하지 않습니다.</p>}
    {tasks.map(task => <TaskModelSelector key={task.task_type} {...props} task={task}/>)}
    {props.page === "security" && <AssessmentSettings session={props.session} busy={props.busy} perform={props.perform} onError={props.onError} refresh={props.refresh}/>}
  </section>;
}
