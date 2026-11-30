import { useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";
import { ANSWER_STATUS_LABELS, QUESTION_TASKS, RUN_STATUS_LABELS, TASK_LABELS, get, post, streamEvents } from "./api";
import type { Answer, Citation, DocumentListItem, ModelOptions, Page, RunResult, RunStatus, Session } from "./api";

interface Turn { question: string; runId?: string; status?: RunStatus; actions: string[]; answer?: Answer | null; error?: string }
interface OpenedCitation { key: string; text: string }

const CONVERSATION_KEY = "indexer.conversation";
const FINISHED = new Set<RunStatus>(["completed", "cancelled", "failed"]);

function conversationId() {
  try {
    const saved = sessionStorage.getItem(CONVERSATION_KEY);
    if (saved) return saved;
    const created = crypto.randomUUID();
    sessionStorage.setItem(CONVERSATION_KEY, created);
    return created;
  } catch { return crypto.randomUUID(); }
}

function Sources({ turn, session, onError }: { turn: Turn; session: Session; onError: (reason: unknown) => void }) {
  const [opened, setOpened] = useState<OpenedCitation>();
  if (!turn.answer?.citations.length || !turn.runId) return null;
  async function open(citation: Citation) {
    const key = `${turn.runId}:${citation.number}`;
    if (opened?.key === key) return setOpened(undefined);
    try {
      const result = await get<{ citation: Citation }>(`/v1/citations/${turn.runId}/${citation.number}`, session);
      setOpened({ key, text: result.citation.evidence_ref.excerpt || "표시할 원문 발췌가 없습니다." });
    } catch (reason) { onError(reason); }
  }
  return <div className="chat-sources"><div className="chat-source-strip">
    {turn.answer.citations.map(citation => <button key={citation.number} className="chat-source-chip" onClick={() => void open(citation)}>
      <b>{citation.number}</b><span>{citation.display.document_title || "문서"} · {citation.display.location_label}</span></button>)}
  </div>{opened && <div className="evidence"><p className="result-text">{opened.text}</p></div>}</div>;
}

export function Chat({ session, documents, onError }: { session: Session; documents: DocumentListItem[]; onError: (reason: unknown) => void }) {
  const [conversation, setConversation] = useState(conversationId);
  const [turns, setTurns] = useState<Turn[]>([]);
  const [question, setQuestion] = useState("");
  const [scope, setScope] = useState("");
  const [options, setOptions] = useState<Record<string, ModelOptions>>({});
  const [selection, setSelection] = useState<Record<string, string>>({});
  const running = turns.some(turn => turn.runId && turn.status && !FINISHED.has(turn.status));
  const abort = useRef<AbortController | undefined>(undefined);
  const thread = useRef<HTMLDivElement>(null);

  useEffect(() => {
    for (const task of QUESTION_TASKS) {
      void get<ModelOptions>(`/v1/model-options?task_type=${task}`, session)
        .then(value => setOptions(current => ({ ...current, [task]: value }))).catch(onError);
    }
  }, [session]);

  // History comes from the server (plan X-07): re-shown answers get the current access judgment (9.5).
  useEffect(() => {
    void get<{ turns: Page<{ turn: { run_id: string; question: string }; answer: Answer | null }> }>(
      `/v1/conversations/${conversation}`, session)
      .then(value => setTurns(value.turns.items.map(item => ({ question: item.turn.question, runId: item.turn.run_id,
        status: "completed", actions: [], answer: item.answer }))))
      .catch(() => setTurns([]));
  }, [conversation, session]);

  useEffect(() => { thread.current?.scrollTo({ top: thread.current.scrollHeight }); }, [turns]);
  useEffect(() => () => abort.current?.abort(), []);

  function update(runId: string, change: (turn: Turn) => Turn) {
    setTurns(current => current.map(turn => turn.runId === runId ? change(turn) : turn));
  }

  async function follow(runId: string) {
    const controller = new AbortController();
    abort.current = controller;
    let last = 0;
    for (let attempt = 0; attempt < 20; attempt++) {
      try {
        last = await streamEvents(`/v1/runs/${runId}/events`, session, last, event => {
          const data = event.data as Record<string, unknown>;
          if (event.event === "run.status") update(runId, turn => ({ ...turn, status: data.status as RunStatus }));
          if (event.event === "run.action") update(runId, turn => ({ ...turn, actions: [...turn.actions, String(data.summary ?? data.tool)].slice(-4) }));
          if (event.event === "answer.completed") update(runId, turn => ({ ...turn, answer: data as unknown as Answer }));
        }, controller.signal);
      } catch (reason) { if (controller.signal.aborted) return; }
      const result = await get<RunResult>(`/v1/runs/${runId}`, session);
      update(runId, turn => ({ ...turn, status: result.run.status, answer: result.answer ?? turn.answer }));
      if (FINISHED.has(result.run.status)) return;
    }
  }

  async function ask(event: FormEvent) {
    event.preventDefault();
    const text = question.trim();
    if (!text || running) return;
    setQuestion("");
    const selected = Object.fromEntries(Object.entries(selection).filter(([, id]) => id).map(([task, id]) => [task, [id]]));
    try {
      const created = await post<{ run_id: string }>("/v1/runs", session, {
        question: text, conversation_id: conversation, wait: false,
        ...(scope ? { requested_scope: { document_ids: [scope] } } : {}),
        ...(Object.keys(selected).length ? { model_options: { model_selection: selected } } : {}),
      });
      setTurns(current => [...current, { question: text, runId: created.run_id, status: "queued", actions: [] }]);
      await follow(created.run_id);
    } catch (reason) {
      setTurns(current => [...current, { question: text, actions: [], error: reason instanceof Error ? reason.message : "질문하지 못했습니다." }]);
    }
  }

  async function cancel(runId: string) {
    try {
      const result = await post<RunResult>(`/v1/runs/${runId}/cancel`, session, {});
      update(runId, turn => ({ ...turn, status: result.run.status, answer: result.answer }));
    } catch (reason) { onError(reason); }
  }

  return <section className="chat" aria-label="문서 대화">
    <div className="chat-top"><div className="chat-title"><h2>문서와 대화하기</h2>
      <div className="chat-meta chat-model-controls">
        {QUESTION_TASKS.map(task => <label key={task}>{TASK_LABELS[task]}
          <select value={selection[task] ?? ""} onChange={event => setSelection(current => ({ ...current, [task]: event.target.value }))}>
            <option value="">기본</option>
            {options[task]?.models.map(item => <option key={item.model_id} value={item.model_id}>{item.display_name}</option>)}
          </select></label>)}
        <label>문서<select value={scope} onChange={event => setScope(event.target.value)}>
          <option value="">모든 문서</option>
          {documents.filter(item => item.status.searchable).map(item =>
            <option key={item.status.document_id} value={item.status.document_id}>{item.status.file_name.normalize("NFC")}</option>)}
        </select></label>
      </div></div>
      <button className="text-button" disabled={running} onClick={() => {
        const next = crypto.randomUUID();
        try { sessionStorage.setItem(CONVERSATION_KEY, next); } catch { /* storage may be unavailable */ }
        setConversation(next); setTurns([]);
      }}>새 대화</button>
    </div>
    <div className="chat-thread" ref={thread}>
      {!turns.length && <div className="chat-empty"><strong>무엇을 확인할까요?</strong><p>답변은 근거를 확인한 내용만 담고, 확인하지 못한 범위를 함께 알려 줍니다.</p></div>}
      {turns.map((turn, index) => <div key={turn.runId ?? index}>
        <div className="chat-row user"><div className="chat-stack"><div className="chat-bubble">{turn.question}</div></div></div>
        <div className="chat-row assistant"><div className="chat-stack">
          {turn.error && <div className="chat-bubble">{turn.error}</div>}
          {turn.status && !FINISHED.has(turn.status) && <div className="chat-typing"><span className="chat-dots"><i/><i/><i/></span>
            {RUN_STATUS_LABELS[turn.status]}{turn.actions.length ? ` · ${turn.actions[turn.actions.length - 1]}` : ""}
            {turn.runId && <button className="link-button" onClick={() => void cancel(turn.runId!)}>검색 중단</button>}</div>}
          {turn.answer && <>
            <span className="pill">{ANSWER_STATUS_LABELS[turn.answer.answer_status]}</span>
            <div className="chat-bubble">{turn.answer.body || "표시할 답변이 없습니다."}</div>
            {turn.answer.clarifications.map(item => <p key={item.goal_id} className="hint">확인 필요: {item.question} {item.candidates.map(candidate => candidate.label).join(" · ")}</p>)}
            {turn.answer.goals.filter(goal => goal.missing.length).map(goal => <p key={goal.goal_id} className="hint">확인하지 못한 범위: {goal.missing.join(", ")}</p>)}
            <Sources turn={turn} session={session} onError={onError}/>
          </>}
          {turn.status && FINISHED.has(turn.status) && !turn.answer && !turn.error &&
            <div className="chat-bubble">{turn.status === "cancelled" ? "검색을 중단했습니다. 확인된 답변이 없습니다." : turn.status === "failed" ? "답변을 만들지 못했습니다." : "표시할 수 있는 답변이 없습니다."}</div>}
        </div></div>
      </div>)}
    </div>
    <form className="chat-composer" onSubmit={event => void ask(event)}>
      <div className="chat-box"><label className="sr-only" htmlFor="question">질문</label>
        <textarea id="question" rows={1} value={question} maxLength={2000} placeholder="문서에 대해 질문하세요"
          onChange={event => setQuestion(event.target.value)}
          onKeyDown={event => { if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) void ask(event); }}/>
        <button className="chat-send" disabled={!question.trim() || running} aria-label="보내기">
          <svg viewBox="0 0 24 24"><path d="M5 12h14M13 6l6 6-6 6"/></svg></button></div>
    </form>
  </section>;
}
