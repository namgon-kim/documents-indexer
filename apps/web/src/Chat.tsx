import { useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";
import {
  ANSWER_STATUS_LABELS, ApiError, CHECK_TYPE_LABELS, COMPLETENESS_LABELS, COVERAGE_GAP_LABELS, QUESTION_TASKS, RUN_STATUS_LABELS,
  STOP_REASON_LABELS, TASK_LABELS, allPages, backoff, get, locationLabel, post, streamEvents,
} from "./api";
import type {
  Answer, CheckedRange, Citation, Completeness, CoverageReport, DocumentListItem, ModelOptions, RequirementCoverage, RunResult,
  RunStatus, RunView, Session, StreamCursor,
} from "./api";
import { ElementView, ModelChoice, selectedModels } from "./Documents";
import { createGeneration, createTargetOrder } from "./ordering";
import { Pending } from "./Pending";

interface Turn {
  question: string; runId?: string; status?: RunStatus; actions: string[]; answer?: Answer | null; error?: string;
  coverage: Record<string, RequirementCoverage>;  // run.coverage events while the run is going
  stopReason?: string | null; reconnecting?: boolean;
}
interface OpenedCitation { id: string; citation?: Citation; text: string; element?: boolean; gone?: boolean }
interface PendingRun { runId: string; question: string }
interface HistoryItem { turn: { run_id: string; question: string }; answer: Answer | null }

const CONVERSATION_KEY = "indexer.conversation";
const PENDING_KEY = "indexer.pending-run.";
const FINISHED = new Set<RunStatus>(["completed", "cancelled", "failed"]);
const QUESTION_LABELS: Record<string, string> = { embedding: "질의 임베딩" };

const QUEUED_NOTICE_MS = 15_000;

/** A run that nothing has started yet: only a question worker starts it, so after a while say what to check. */
function QueuedTooLong() {
  const [late, setLate] = useState(false);
  useEffect(() => {
    const timer = setTimeout(() => setLate(true), QUEUED_NOTICE_MS);
    return () => clearTimeout(timer);
  }, []);
  return late ? <p className="hint" role="status">아직 질문 처리를 시작하지 않았습니다. 질문 처리 작업자(run-worker)가 실행 중인지
    운영자에게 확인해 주세요. 작업자가 시작되면 이 질문부터 처리합니다.</p> : null;
}

function conversationId() {
  try {
    const saved = sessionStorage.getItem(CONVERSATION_KEY);
    if (saved) return saved;
    const created = crypto.randomUUID();
    sessionStorage.setItem(CONVERSATION_KEY, created);
    return created;
  } catch { return crypto.randomUUID(); }
}

// The run of a conversation that is still going, kept across reloads and page changes so it can be followed again.
function loadPending(conversation: string): PendingRun | undefined {
  try {
    const saved = localStorage.getItem(PENDING_KEY + conversation);
    return saved ? JSON.parse(saved) as PendingRun : undefined;
  } catch { return undefined; }
}
function savePending(conversation: string, pending: PendingRun) {
  try { localStorage.setItem(PENDING_KEY + conversation, JSON.stringify(pending)); } catch { /* storage may be unavailable */ }
}
function forgetPending(conversation: string, runId: string) {
  try { if (loadPending(conversation)?.runId === runId) localStorage.removeItem(PENDING_KEY + conversation); } catch { /* storage may be unavailable */ }
}

function gaps(value: Completeness) {
  return value.reasons.map(reason => COVERAGE_GAP_LABELS[reason] ?? reason).join(", ");
}

function completeness(name: string, value: Completeness) {
  return `${name} ${COMPLETENESS_LABELS[value.state]}${value.reasons.length ? `(${gaps(value)})` : ""}`;
}

function coverageLine(coverage: RequirementCoverage) {
  return [completeness("범위", coverage.scope), completeness("원본 처리", coverage.source_processing), completeness("실행", coverage.execution)].join(" · ");
}

function Coverage({ reports, names }: { reports: CoverageReport[]; names: Map<string, string> }) {
  if (!reports.length) return <p className="hint">확인 범위 정보가 없습니다. 답변이 모든 범위를 확인했는지 알 수 없습니다.</p>;
  const range = (value: CheckedRange) => {
    const name = names.get(value.document_id) ?? "문서";
    if ("element_id" in value) return `${name} · 요소 ${value.element_type}`;
    const locations = value.source_locations?.map(locationLabel) ?? [];
    return `${name}${locations.length ? ` · ${locations.join(", ")}` : value.source_unit_ids?.length ? ` · 원본 단위 ${value.source_unit_ids.length}개` : ""}`;
  };
  const incomplete = reports.some(report => report.unconfirmed.length || Object.values(report.coverage).some(item => item.state !== "complete"));
  const checkedDocuments = new Set(reports.flatMap(report => report.checked_ranges.map(item => item.document_id)));
  const unconfirmed = reports.reduce((sum, report) => sum + report.unconfirmed.length, 0);
  return <details className="chat-coverage" open={incomplete}>
    <summary>확인 범위 · 문서 {checkedDocuments.size}개 확인{unconfirmed ? ` · 확인하지 못한 곳 ${unconfirmed}곳` : ""}{incomplete ? " · 일부만 확인됨" : ""}</summary>
    {reports.map(report => <div key={report.requirement_id} className="evidence">
      <p className="hint">{coverageLine(report.coverage)}</p>
      {report.checks.length > 0 && <p className="hint">확인 방법: {report.checks.map(check =>
        `${CHECK_TYPE_LABELS[check.check_type] ?? check.check_type}${check.terms.length ? `(${check.terms.join(", ")})` : ""}`).join(" · ")}</p>}
      {report.checked_ranges.length > 0 && <p className="hint">확인한 범위: {report.checked_ranges.map(range).join(" / ")}</p>}
      {report.unconfirmed.map((item, index) => <p key={index} className="hint">확인하지 못함: {range(item.range)} — {COVERAGE_GAP_LABELS[item.reason] ?? item.reason}</p>)}
      {(["scope", "source_processing", "execution"] as const).flatMap(name => report.coverage[name].unconfirmed_ranges ?? []).map((item, index) =>
        <p key={`r${index}`} className="hint">확인하지 못함: {range(item)}</p>)}
      {report.not_found_in_checked_range && <p className="hint">확인한 범위 안에서는 찾지 못했습니다.</p>}
    </div>)}
  </details>;
}

function Steps({ answer }: { answer: Answer }) {
  if (!answer.steps?.length) return null;
  const goals = new Map(answer.goals.map(goal => [goal.goal_id, goal]));
  const claims = new Map(answer.claims.map(claim => [claim.claim_id, claim]));
  return <details className="chat-coverage"><summary>계산·판단 단계 {answer.steps.length}개</summary>
    <ol className="chat-steps">{answer.steps.map(step => <li key={step.goal_id}>
      <strong>{goals.get(step.goal_id)?.statement ?? step.goal_id}</strong>
      {step.claim_ids.map(id => claims.get(id)).filter(Boolean).map(claim => <p key={claim!.claim_id} className="hint">
        {claim!.text}{claim!.citation_numbers.length ? ` [${claim!.citation_numbers.join(", ")}]` : ""}{claim!.derived_from ? " · 계산 결과" : ""}</p>)}
    </li>)}</ol>
  </details>;
}

// `begin(runId?)` marks the start of a request and returns whether its response may still be written: the
// session/restore it started in is still the current one, and — for a request about a run — no request about
// that run started after it has written already (a later permission check is never undone by an earlier one).
type Begin = (runId?: string) => () => boolean;

function Sources({ turn, session, begin, onAnswer, onError }: {
  turn: Turn; session: Session; begin: Begin; onAnswer: (answer: Answer | null) => void; onError: (reason: unknown) => void;
}) {
  const [opened, setOpened] = useState<OpenedCitation>();
  // The answer as it is now (a fetch may finish after the answer was refreshed).
  const latest = useRef(turn.answer);
  latest.current = turn.answer;
  if (!turn.answer?.citations.length || !turn.runId) return null;
  const runId = turn.runId;
  const present = (id: string) => !!latest.current?.citations.some(item => item.citation_id === id);

  async function fetchCitation(number: number) {
    return (await get<{ citation: Citation }>(`/v1/citations/${runId}/${number}`, session)).citation;
  }

  // Citation numbers change when access changes (an earlier citation dropped): the opened one must be the one shown.
  async function open(citation: Citation) {
    if (opened?.id === citation.citation_id) return setOpened(undefined);
    const gone = { id: citation.citation_id, text: "이 근거는 더 이상 제공되지 않습니다.", gone: true };
    const alive = begin(runId);
    const show = (value: OpenedCitation) => { if (alive()) setOpened(value); };
    try {
      let found: Citation | undefined;
      try {
        const result = await fetchCitation(citation.number);
        if (result.citation_id === citation.citation_id) found = result;
      } catch (reason) {
        if (!(reason instanceof ApiError && (reason.status === 404 || reason.code === "EVIDENCE_NOT_FOUND"))) throw reason;
      }
      if (!found) {
        let view: RunResult;
        try { view = await get<RunResult>(`/v1/runs/${runId}`, session); } catch (reason) {
          // The run is gone: no answer left to show.
          if (reason instanceof ApiError && reason.status === 404 && alive()) onAnswer(null);
          throw reason;
        }
        if (!alive()) return;
        onAnswer(view.answer);
        const renumbered = view.answer?.citations.find(item => item.citation_id === citation.citation_id);
        if (!renumbered) return show(gone);
        const result = await fetchCitation(renumbered.number);
        if (result.citation_id !== citation.citation_id) return show(gone);
        found = result;
      }
      if (!present(citation.citation_id)) return show(gone);
      show({ id: citation.citation_id, citation: found, text: found.evidence_ref.excerpt || "표시할 원문 발췌가 없습니다." });
    } catch (reason) {
      if (!alive()) return;
      if (reason instanceof ApiError && (reason.status === 404 || reason.code === "EVIDENCE_NOT_FOUND")) setOpened(gone);
      else onError(reason);
    }
  }

  // An excerpt is shown only while its citation is still in the current answer.
  const shown = opened && (opened.gone || present(opened.id)) ? opened : undefined;
  const ref = shown?.citation?.evidence_ref;
  return <div className="chat-sources"><div className="chat-source-strip">
    {turn.answer.citations.map(citation => <button key={citation.citation_id} className="chat-source-chip" onClick={() => void open(citation)}>
      <b>{citation.number}</b><span>{citation.display.document_title || "문서"} · {citation.display.location_label}</span></button>)}
  </div>{shown && <div className="evidence">
    <p className="result-text">{shown.text}</p>
    {ref?.values?.length ? <p className="hint">값: {ref.values.map(value => `${value.normalized_text ?? value.raw ?? String(value.value ?? "")}${value.unit ? ` ${value.unit}` : ""}${value.formula ? ` (식 ${value.formula})` : ""}`).join(" · ")}</p> : null}
    {ref?.inputs?.length ? <p className="hint">계산에 쓴 근거: {ref.inputs.map(input => input.source_locations.map(locationLabel).join(", ") || input.kind).join(" / ")}</p> : null}
    {ref && ref.quality_status !== "accepted" && <p className="hint">근거 품질: {ref.quality_status}</p>}
    {ref?.element_ref && <button className="link-button" onClick={() => setOpened({ ...shown, element: !shown.element })}>
      {shown.element ? "요소 구조 닫기" : "요소 구조 보기"}</button>}
    {ref?.element_ref && shown.element && <ElementView reference={ref.element_ref} session={session}/>}
  </div>}</div>;
}

// One document to ask about, found by typing part of its name; "모든 문서" asks about every document in the scope.
function DocumentPicker({ documents, value, onChange }: {
  documents: { id: string; name: string; detail: string }[]; value: string; onChange: (id: string) => void;
}) {
  const box = useRef<HTMLDetailsElement>(null);
  const [filter, setFilter] = useState("");
  const chosen = documents.find(item => item.id === value);
  const shown = documents.filter(item => item.name.toLowerCase().includes(filter.trim().toLowerCase()));
  const choose = (id: string) => { onChange(id); setFilter(""); if (box.current) box.current.open = false; };
  return <div className={"doc-picker" + (value ? " has-value" : "")}><details ref={box}>
    <summary aria-label="검색할 문서 고르기">
      <svg viewBox="0 0 20 20" aria-hidden="true"><path d="M6 3h6l3 3v11H6z"/><path d="M12 3v3h3"/></svg>
      <span>{chosen ? chosen.name : value ? "선택한 문서" : "모든 문서"}</span>
    </summary>
    <div className="doc-picker-panel">
      <input type="search" value={filter} onChange={event => setFilter(event.target.value)} placeholder="문서 이름으로 찾기" aria-label="문서 이름으로 찾기"/>
      <ul>
        <li><button type="button" aria-pressed={!value} onClick={() => choose("")}><strong>모든 문서</strong><small>범위 안의 모든 검색 가능 문서</small></button></li>
        {shown.map(item => <li key={item.id}><button type="button" aria-pressed={item.id === value} onClick={() => choose(item.id)}>
          <strong>{item.name}</strong>{item.detail && <small>{item.detail}</small>}</button></li>)}
        {!shown.length && <li className="doc-picker-empty">{documents.length ? "이름이 맞는 문서가 없습니다." : "검색할 수 있는 문서가 없습니다."}</li>}
      </ul>
    </div>
  </details>
    {value && <button type="button" className="doc-picker-clear" aria-label="문서 선택 해제" onClick={() => onChange("")}>×</button>}
  </div>;
}

export function Chat({ session, documents, collections, onError }: {
  session: Session; documents: DocumentListItem[]; collections: string[]; onError: (reason: unknown) => void;
}) {
  const [conversation, setConversation] = useState(conversationId);
  const [turns, setTurns] = useState<Turn[]>([]);
  const [question, setQuestion] = useState("");
  const [scope, setScope] = useState("");
  const [collection, setCollection] = useState("");
  const [tags, setTags] = useState<string[]>([]);
  const [options, setOptions] = useState<Record<string, ModelOptions>>({});
  const [selection, setSelection] = useState<Record<string, string[]>>({});
  const [creating, setCreating] = useState(false);
  const [restoring, setRestoring] = useState(true);  // no question until the history (and a run still going) is back
  const [historyFailed, setHistoryFailed] = useState(false);
  const [historyLoad, setHistoryLoad] = useState(0);  // bumped to read the history again
  // The restore whose result is on screen. Answers are drawn only for the current one, decided while rendering:
  // a new session or conversation hides the earlier answers in the very render that brings it, not one frame
  // later when the restore effect runs.
  const [confirmed, setConfirmed] = useState<{ conversation: string | undefined; session: Session; load: number }>();
  const answersConfirmed = !restoring && !!confirmed && confirmed.conversation === conversation
    && confirmed.session === session && confirmed.load === historyLoad;
  const running = creating || restoring || turns.some(turn => turn.runId && turn.status && !FINISHED.has(turn.status));
  const abort = useRef<AbortController | undefined>(undefined);
  // One generation per session/restore: every async request that writes a turn captures it when it starts.
  const generation = useRef(createGeneration()).current;
  // Per run: requests that write its status or answer, in the order they started. A response is written only
  // when no request about the same run that started after it has written already.
  const ticket = useRef(createTargetOrder()).current;
  const begin: Begin = runId => {
    const started = generation.begin();
    const fresh = runId ? ticket(runId) : () => true;
    return () => started() && fresh();
  };
  const shownConversation = useRef<string | undefined>(undefined);  // the conversation whose turns are on screen
  const conversationNow = useRef(conversation);
  conversationNow.current = conversation;
  const sameConversation = (target: string) => conversationNow.current === target;
  const thread = useRef<HTMLDivElement>(null);
  const names = new Map(documents.map(item => [item.status.document_id, (item.document?.title || item.status.file_name).normalize("NFC")]));
  const knownTags = [...new Set(documents.flatMap(item => item.document?.tags ?? []))].sort();

  useEffect(() => {
    let current = true;
    setOptions({});
    void get<Record<string, ModelOptions>>("/v1/model-options/catalog?purpose=question", session)
      .then(value => { if (current) setOptions(value); })
      .catch(reason => { if (current) onError(reason); });
    return () => { current = false; };
  }, [session]);

  const both = (first: () => boolean, second: () => boolean) => () => first() && second();

  // Writes a turn only while the request's generation (`alive`) is still the current one.
  function update(alive: () => boolean, runId: string, change: (turn: Turn) => Turn) {
    if (alive()) setTurns(current => current.map(turn => turn.runId === runId ? change(turn) : turn));
  }

  function settle(alive: () => boolean, runId: string, view: RunView, answer: Answer | null) {
    // The server's final view as it is: an answer withdrawn after `answer.completed` (access changed) is not kept.
    update(alive, runId, turn => ({ ...turn, status: view.status, stopReason: view.stop_reason, answer, reconnecting: false }));
  }

  function lost(alive: () => boolean, target: string, runId: string) {
    // The run view is gone (404): no status or answer of it stays.
    if (!alive()) return;
    update(alive, runId, turn => ({ ...turn, status: "failed", reconnecting: false, answer: undefined, error: "질문 실행을 찾을 수 없습니다." }));
    forgetPending(target, runId);
  }

  // Follows a run until the server's run view is finished: the event stream is reopened after each end or
  // disconnection (from the last handled event), and the run view is read in between.
  async function track(target: string, runId: string, signal: AbortSignal) {
    const started = begin();
    const alive = () => started() && !signal.aborted;
    const cursor: StreamCursor = { last: 0 };
    for (let attempt = 0; !signal.aborted;) {
      let failed = false;
      try {
        await streamEvents(`/v1/runs/${runId}/events`, session, cursor, event => {
          const data = event.data as Record<string, unknown>;
          if (event.event === "run.status" && !FINISHED.has(data.status as RunStatus))
            update(both(alive, ticket(runId)), runId, turn => ({ ...turn, status: data.status as RunStatus, reconnecting: false }));
          if (event.event === "run.action") update(alive, runId, turn => ({ ...turn, actions: [...turn.actions, String(data.summary ?? data.tool)].slice(-4) }));
          if (event.event === "run.coverage") update(alive, runId, turn => ({ ...turn,
            coverage: { ...turn.coverage, [String(data.requirement_id)]: data.coverage as RequirementCoverage } }));
          // `answer.completed` only says the answer is ready: its body was made with the access of that moment and
          // may arrive late. The answer shown is always the run view read after it (the current access judgment).
        }, signal);
      } catch { failed = true; }
      if (!alive()) return;
      const fresh = ticket(runId);  // this run-view read, ordered against the other writers of the run
      try {
        const result = await get<RunResult>(`/v1/runs/${runId}`, session);
        if (!alive()) return;
        if (!fresh()) continue;  // a later write of this run came first: read the run view again, never stop here
        if (FINISHED.has(result.run.status)) {
          settle(alive, runId, result.run, result.answer);
          forgetPending(target, runId);
          return;
        }
        update(alive, runId, turn => ({ ...turn, status: result.run.status, reconnecting: failed }));
      } catch (reason) {
        if (!alive()) return;
        if (reason instanceof ApiError && reason.status === 404) {
          if (!fresh()) continue;
          return lost(alive, target, runId);
        }
        failed = true;
        update(alive, runId, turn => ({ ...turn, reconnecting: true }));
      }
      if (failed) await backoff(attempt++, signal);
      else attempt = 0;
    }
  }

  // History comes from the server (plan X-07): re-shown answers get the current access judgment (9.5). Pages run
  // from the oldest turn, so every page is read to reach the latest turns. A run still going is followed again.
  useEffect(() => {
    const controller = new AbortController();
    abort.current?.abort();
    abort.current = controller;
    generation.next();  // earlier requests' responses are ignored from here on
    const current = generation.begin();
    const alive = () => current() && !controller.signal.aborted;
    const pending = loadPending(conversation);
    setRestoring(true);
    // Nothing shown before the server re-confirms it in this restore: only unfinished runs of this same
    // conversation stay (for tracking), without any answer they showed; another conversation starts empty.
    const sameAsShown = shownConversation.current === conversation;
    setTurns(current => sameAsShown ? current.filter(turn => turn.runId && turn.status && !FINISHED.has(turn.status))
      .map(turn => ({ ...turn, answer: undefined })) : []);
    setHistoryFailed(false);
    void (async () => {
      let restored: Turn[] = [];
      let failed = false;
      try {
        const items = await allPages<HistoryItem, { turns: { items: HistoryItem[]; continuation: { has_more: boolean; next_cursor: string | null }; total_count: number | null } }>(
          `/v1/conversations/${conversation}`, session, value => value.turns);
        restored = items.map(item => ({ question: item.turn.question, runId: item.turn.run_id, status: "completed" as RunStatus,
          actions: [], coverage: {}, answer: item.answer, stopReason: item.answer?.stop_reason }));
      } catch (reason) {
        failed = !(reason instanceof ApiError && reason.status === 404);  // 404: nothing asked in it yet
      }
      if (!alive()) return;
      const follow = pending && !restored.some(turn => turn.runId === pending.runId);
      if (pending && !follow) forgetPending(conversation, pending.runId);
      // Finished answers come only from the server's current history (or a run view): of the turns on screen only
      // runs still going that the history does not hold yet are kept, without any answer they showed.
      setTurns(current => {
        const known = new Set(restored.map(turn => turn.runId));
        const kept = current.filter(turn => turn.runId && !known.has(turn.runId) && turn.status && !FINISHED.has(turn.status))
          .map(turn => ({ ...turn, answer: undefined }));
        const queued: Turn[] = follow && !kept.some(turn => turn.runId === pending.runId)
          ? [{ question: pending.question, runId: pending.runId, status: "queued", actions: [], coverage: {} }] : [];
        return [...restored, ...kept, ...queued];
      });
      setHistoryFailed(failed);
      setConfirmed({ conversation, session, load: historyLoad });
      shownConversation.current = conversation;
      setRestoring(false);
      if (follow) void track(conversation, pending.runId, controller.signal);
    })();
    return () => controller.abort();
  }, [conversation, session, historyLoad]);

  useEffect(() => { thread.current?.scrollTo({ top: thread.current.scrollHeight }); }, [turns]);

  async function ask(event: FormEvent) {
    event.preventDefault();
    const text = question.trim();
    if (!text || running) return;
    setCreating(true);
    const alive = begin();
    const target = conversation;
    const selected = selectedModels(selection);
    const requested = {
      ...(scope ? { document_ids: [scope] } : {}), ...(collection ? { collection_ids: [collection] } : {}), ...(tags.length ? { tags } : {}),
    };
    let runId: string;
    try {
      const created = await post<{ run_id: string }>("/v1/runs", session, {
        question: text, conversation_id: conversation, wait: false,
        ...(Object.keys(requested).length ? { requested_scope: requested } : {}),
        ...(Object.keys(selected).length ? { model_options: { model_selection: selected } } : {}),
      });
      runId = created.run_id;
    } catch (reason) {
      if (alive()) setTurns(current => [...current, { question: text, actions: [], coverage: {}, error: reason instanceof Error ? reason.message : "질문하지 못했습니다." }]);
      return;
    } finally { setCreating(false); }
    // Kept for its conversation even when the session/restore changed meanwhile: that restore (or the next one)
    // follows it from the server; this response writes nothing then.
    savePending(target, { runId, question: text });
    if (!alive()) { if (sameConversation(target)) setHistoryLoad(value => value + 1); return; }
    setQuestion("");
    setTurns(current => [...current, { question: text, runId, status: "queued", actions: [], coverage: {} }]);
    if (abort.current) void track(target, runId, abort.current.signal);
  }

  async function cancel(runId: string) {
    const alive = begin(runId);
    const target = conversation;
    try {
      const result = await post<RunResult>(`/v1/runs/${runId}/cancel`, session, {});
      if (!alive()) return;
      if (FINISHED.has(result.run.status)) { settle(alive, runId, result.run, result.answer); forgetPending(target, runId); }
      else update(alive, runId, turn => ({ ...turn, status: result.run.status }));
    } catch (reason) {
      if (!alive()) return;
      if (reason instanceof ApiError && reason.status === 404) lost(alive, target, runId);
      else onError(reason);
    }
  }

  // Documents that can be asked about, in the chosen collection; a document outside it is let go with the change.
  const pickable = documents.filter(item => item.status.searchable && (!collection || item.document?.collection_id === collection))
    .map(item => ({ id: item.status.document_id, name: names.get(item.status.document_id) ?? item.status.file_name,
      detail: item.document ? `${item.document.collection_id} · ${item.document.format.toUpperCase()}` : "" }));
  function chooseCollection(next: string) {
    setCollection(next);
    if (scope && next && documents.find(item => item.status.document_id === scope)?.document?.collection_id !== next) setScope("");
  }
  const chosenModels = Object.values(selectedModels(selection)).length;

  return <section className="chat" aria-label="문서 대화">
    <div className="chat-top"><div className="chat-title"><h2>문서와 대화하기</h2></div>
      <button className="text-button" disabled={running} onClick={() => {
        const next = crypto.randomUUID();
        try { sessionStorage.setItem(CONVERSATION_KEY, next); } catch { /* storage may be unavailable */ }
        setConversation(next); setTurns([]);
      }}>새 대화</button>
    </div>
    <div className="chat-thread" ref={thread}>
      {restoring && <Pending compact title="대화 기록을 불러오는 중"/>}
      {historyFailed && <div className="settings-notice" role="alert"><p>대화 기록을 불러오지 못했습니다. 이전 답변은 다시 불러온 뒤에 표시됩니다.</p>
        <button type="button" className="secondary" onClick={() => setHistoryLoad(value => value + 1)}>다시 불러오기</button></div>}
      {!turns.length && !restoring && !historyFailed && <div className="chat-empty"><strong>무엇을 확인할까요?</strong><p>답변은 근거를 확인한 내용만 담고, 확인하지 못한 범위를 함께 알려 줍니다.</p></div>}
      {turns.map((turn, index) => <div key={turn.runId ?? index}>
        <div className="chat-row user"><div className="chat-stack"><div className="chat-bubble">{turn.question}</div></div></div>
        <div className="chat-row assistant"><div className="chat-stack">
          {turn.error && <div className="chat-bubble">{turn.error}</div>}
          {turn.status && !FINISHED.has(turn.status) && <div className="chat-typing"><span className="chat-dots"><i/><i/><i/></span>
            <span className="chat-typing-text">{turn.reconnecting ? "연결이 끊겨 다시 연결하는 중" : RUN_STATUS_LABELS[turn.status]}
              {turn.actions.length ? ` · ${turn.actions[turn.actions.length - 1]}` : ""}</span>
            {turn.runId && <button className="link-button" onClick={() => void cancel(turn.runId!)}>검색 중단</button>}</div>}
          {turn.status === "queued" && !turn.reconnecting && <QueuedTooLong key={turn.runId} />}
          {turn.status && !FINISHED.has(turn.status) && Object.keys(turn.coverage).length > 0 &&
            Object.entries(turn.coverage).map(([id, coverage]) => <p key={id} className="hint">확인 중인 범위: {coverageLine(coverage)}</p>)}
          {turn.answer && answersConfirmed && <>
            <span className="pill">{ANSWER_STATUS_LABELS[turn.answer.answer_status]}</span>
            <div className="chat-bubble">{turn.answer.body || "표시할 답변이 없습니다."}</div>
            {turn.answer.clarifications.map(item => <p key={item.goal_id} className="hint">확인 필요: {item.question} {item.candidates.map(candidate => candidate.label).join(" · ")}</p>)}
            {turn.answer.goals.filter(goal => goal.missing.length).map(goal => <p key={goal.goal_id} className="hint">확인하지 못한 내용: {goal.missing.join(", ")}</p>)}
            <Coverage reports={turn.answer.coverage ?? []} names={names}/>
            <Steps answer={turn.answer}/>
            <p className="hint">멈춘 이유: {STOP_REASON_LABELS[turn.answer.stop_reason] ?? turn.answer.stop_reason}</p>
            <Sources turn={turn} session={session} begin={begin} onError={onError}
              onAnswer={answer => update(() => true, turn.runId!, current => ({ ...current, answer }))}/>
          </>}
          {turn.status && FINISHED.has(turn.status) && !turn.answer && !turn.error && <>
            <div className="chat-bubble">{turn.status === "cancelled" ? "검색을 중단했습니다. 확인된 답변이 없습니다." : turn.status === "failed" ? "답변을 만들지 못했습니다." : "표시할 수 있는 답변이 없습니다."}</div>
            {turn.stopReason && <p className="hint">멈춘 이유: {STOP_REASON_LABELS[turn.stopReason] ?? turn.stopReason}</p>}
          </>}
        </div></div>
      </div>)}
    </div>
    <form className="chat-composer" onSubmit={event => void ask(event)}>
      <div className="chat-target" role="group" aria-label="검색 대상">
        <span className="chat-target-label">검색 대상</span>
        <div className="chat-collections">
          {["", ...collections].map(item => <button key={item || "all"} type="button" className="scope-pill" aria-pressed={collection === item}
            onClick={() => chooseCollection(item)}>{item || "모든 컬렉션"}</button>)}
        </div>
        <DocumentPicker documents={pickable} value={scope} onChange={setScope}/>
      </div>
      <details className="chat-scope"><summary>
        <svg viewBox="0 0 20 20" aria-hidden="true"><path d="M4 6h8M15 6h1M4 14h3M10 14h6"/><circle cx="13.5" cy="6" r="1.7"/><circle cx="8.5" cy="14" r="1.7"/></svg>
        태그 · 모델 <b>{[tags.length ? tags.map(tag => `#${tag}`).join(" ") : "", chosenModels ? `모델 ${chosenModels}개 지정` : ""].filter(Boolean).join(" · ") || "기본값"}</b></summary>
        <div className="chat-scope-panel">
          <p className="hint wide">고르지 않은 기능은 설정의 기본 모델과 대체 모델을 따릅니다(임베딩은 대체 모델 없이 기본 모델만). 직접 고른 모델은 그 모델만 씁니다.</p>
          {knownTags.length > 0 && <fieldset className="model-multi wide"><legend>태그 <small>{tags.length ? `${tags.length}개 선택` : "제한 없음"}</small></legend>
            {knownTags.map(tag => <label key={tag} className="check"><input type="checkbox" checked={tags.includes(tag)}
              onChange={event => setTags(current => event.target.checked ? [...current, tag] : current.filter(item => item !== tag))}/> {tag}</label>)}
          </fieldset>}
          {QUESTION_TASKS.filter(task => options[task] || selection[task]?.length).map(task => <ModelChoice key={task} task={task} label={QUESTION_LABELS[task] ?? TASK_LABELS[task]} options={options[task]}
            value={selection[task] ?? []} onChange={value => setSelection(current => ({ ...current, [task]: value }))}/>)}
        </div>
      </details>
      <div className="chat-box"><label className="sr-only" htmlFor="question">질문</label>
        <textarea id="question" rows={1} value={question} maxLength={2000} placeholder="문서에 대해 질문하세요"
          onChange={event => setQuestion(event.target.value)}
          onKeyDown={event => { if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) void ask(event); }}/>
        <button className="chat-send" disabled={!question.trim() || running} aria-label="보내기">
          <svg viewBox="0 0 24 24"><path d="M5 12h14M13 6l6 6-6 6"/></svg></button></div>
    </form>
  </section>;
}
