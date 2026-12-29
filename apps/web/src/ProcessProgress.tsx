// How far a document's processing has come, from the status view the server gives (`DocumentStatusView`). The view
// is re-read after each event of the document's stream (see `DocumentRow`); nothing here calls the server. Only the
// time spent in the current state moves with a local timer.
import { useEffect, useState } from "react";
import type { CSSProperties, ReactNode } from "react";
import { FAILURE_REASON_LABELS, REPROCESS_ACTIVE, REPROCESS_LABELS } from "./api";
import type { DocumentStatusView, Phase } from "./api";

export type StepState = "upcoming" | "waiting" | "active" | "done" | "paused" | "failed";
// run: moving or about to; done: finished; warn: waits for a person; danger: stopped by a failure or a refusal.
export type Tone = "run" | "done" | "warn" | "danger" | "neutral";
export interface ProgressView {
  layout: "steps" | "compact";
  steps: { state: StepState; detail: string }[];
  // Measured progress from the server (refinement); null where the server reports none, which is every other phase.
  percent: number | null;
  stage: number | null;    // the step in progress, 1-based; null when no step is current (compact views)
  tone: Tone;
  running: boolean;        // work is being done right now (not waiting, paused or finished)
  label: string;           // the state in a few words
  activity: string;        // what is happening now, or what happens next, in one sentence
  waitingSince?: string;   // a parser call in flight since then (its wait is told with a local timer)
}

export const STEPS = [
  { label: "파일 수신" }, { label: "구조 검사" }, { label: "보안 판별" }, { label: "내용 추출" }, { label: "검색 반영" },
] as const;

// The step a phase is in. held_for_review, basic_published, refining and completed are all about publishing.
const STEP_OF: Partial<Record<Phase, number>> = {
  uploaded: 1, inspecting: 1, assessing_security: 2, extracting: 3, held_for_review: 4, basic_published: 4, refining: 4,
  completed: 4,
};
const RUNNING: Partial<Record<Phase, [string, string]>> = {
  inspecting: ["구조 검사 중", "쪽·시트·첨부 구성을 살펴보고 처리 방법을 정하고 있어요."],
  assessing_security: ["보안 판별 중", "외부 모델에 보내도 되는 내용인지 민감 정보를 확인하고 있어요."],
  extracting: ["내용 추출 중", "글자·표·그림을 읽어 검색할 수 있는 내용으로 정리하고 있어요."],
};
const REPROCESS_ACTIVITY: Record<string, string> = {
  waiting: "재처리 작업이 순서를 기다리고 있어요.", running: "문서를 다시 읽어 새 결과를 만들고 있어요.",
  publishing: "새 결과를 검색에 반영하고 있어요.", approval_required: "새 결과가 보안 승인을 기다리고 있어요.",
  paused: "재처리를 멈췄어요. 재개하면 이어서 처리합니다.",
};

// Why a parser call of the extraction last failed, in a few words (codes from the server).
const CALL_ERRORS: Record<string, string> = {
  DEADLINE_EXCEEDED: "응답이 제한 시간을 넘어", PARSER_SYNC_TIMEOUT: "응답이 제한 시간을 넘어",
  PARSER_CONNECTION_FAILED: "모델 API에 연결하지 못해", DEPENDENCY_UNAVAILABLE: "모델 API가 응답하지 않아",
};

// What the extraction tells of its parser calls (page ranges, and images read alone for OCR), counted as they
// finish (no share of one call is made up).
function extractionActivity(status: DocumentStatusView): { detail: string; activity: string } | null {
  const progress = status.extraction;
  if (!progress || progress.units === 0) return null;
  const parts = [`페이지와 그림을 나눠 읽고 있어요. ${progress.units}건 중 ${progress.done}건을 읽었어요.`];
  if (progress.failed) parts.push(`${progress.failed}건은 읽지 못해 결과에 빠진 부분으로 남겨요.`);
  if (progress.last_error && progress.waiting && !progress.calling_since)
    parts.push(`${CALL_ERRORS[progress.last_error] ?? "모델 API 오류로"} 남은 곳을 잠시 후 다시 읽어요.`);
  else if (progress.calling_since) parts.push("모델 API의 응답을 기다리고 있어요.");
  return { detail: `읽기 ${progress.done}/${progress.units}`, activity: parts.join(" ") };
}

// How many pictures of the document were read for their text, and how many were not (failed, or left unread
// because no parser could be used): the document's searchable text leaves out what was not read.
export function readingLabel(images: { units: number; done: number; failed: number; waiting: number }): string {
  const parts = [`그림 ${images.units}개 중 ${images.done}개의 글자를 읽었어요.`];
  if (images.failed) parts.push(`${images.failed}개는 읽지 못했어요.`);
  if (images.waiting) parts.push(`${images.waiting}개는 쓸 수 있는 이미지 분석 모델이 없어 읽지 않았어요.`);
  return parts.join(" ");
}

export function describeProgress(status: DocumentStatusView): ProgressView {
  const steps: ProgressView["steps"] = STEPS.map(() => ({ state: "upcoming", detail: "" }));
  const doneBefore = (end: number) => { for (let index = 0; index < end; index++) steps[index] = { state: "done", detail: "완료" }; };
  const compact = (view: Omit<ProgressView, "layout" | "steps" | "running" | "stage"> & { running?: boolean }): ProgressView =>
    ({ layout: "compact", steps, running: false, stage: null, ...view });
  const { phase } = status;

  if (phase === "deleting" || phase === "deleted") return compact({ percent: null, tone: "neutral", running: phase === "deleting",
    label: phase === "deleting" ? "삭제 중" : "삭제됨",
    activity: phase === "deleting" ? "문서와 처리 결과를 지우고 있어요." : "문서와 처리 결과를 지웠습니다." });
  if (phase === "failed") return compact({ percent: null, tone: "danger", label: "처리 실패",
    activity: (status.failure && FAILURE_REASON_LABELS[status.failure.reason]) || "처리를 마치지 못했습니다." });

  // A reprocess runs apart from the result being searched: what it does is told, without steps of its own.
  const reprocess = status.reprocess && REPROCESS_ACTIVE.has(status.reprocess.state) ? status.reprocess.state : undefined;
  if (reprocess && (STEP_OF[phase] ?? 0) >= 4) {
    doneBefore(STEPS.length);
    return compact({ percent: null, tone: reprocess === "approval_required" ? "warn" : reprocess === "paused" ? "neutral" : "run",
      running: reprocess === "running" || reprocess === "publishing", label: REPROCESS_LABELS[reprocess],
      activity: [REPROCESS_ACTIVITY[reprocess], status.searchable ? "지금 결과는 계속 검색됩니다." : ""].filter(Boolean).join(" ") });
  }

  const current = STEP_OF[phase] ?? 0;
  doneBefore(current);

  if (status.approval_state === "rejected") {
    doneBefore(2);
    steps[2] = { state: "failed", detail: "승인 거부" };
    for (let index = 3; index < STEPS.length; index++) steps[index] = { state: "upcoming", detail: "" };
    return { layout: "steps", steps, percent: null, stage: 3, tone: "danger", running: false, label: "보안 승인 거부",
      activity: "보안 승인이 거부되어 검색에 반영하지 않습니다." };
  }

  if ((phase === "basic_published" || phase === "completed") && status.searchable && status.approval_state !== "pending") {
    doneBefore(STEPS.length);
    const warned = status.warnings.length > 0;
    return compact({ percent: null, tone: warned ? "warn" : "done",
      label: warned ? "일부 처리 완료" : phase === "completed" ? "처리 완료" : "검색 가능",
      activity: warned ? "처리하지 못한 부분이 있어요. 아래 안내를 확인해 주세요." : `${STEPS.length}단계를 모두 마쳤습니다.` });
  }

  const working = phase === "inspecting" || phase === "assessing_security" || phase === "extracting" || phase === "refining";
  // The server reports no page-level progress while extracting: the steps tell where it is, not a made-up percent.
  let view: ProgressView = { layout: "steps", steps, percent: null, stage: Math.min(current, STEPS.length - 1) + 1, tone: "run",
    running: working, label: "", activity: "" };
  if (phase === "uploaded") {
    steps[1] = { state: "waiting", detail: "대기" };
    view = { ...view, label: "처리 대기 중", activity: "파일을 보관했어요. 처리 작업자가 이어받기를 기다리고 있어요." };
  } else if (phase === "refining") {
    const ratio = status.refinement_progress;
    const percent = ratio === null ? null : Math.round(Math.min(1, Math.max(0, ratio)) * 100);
    steps[4] = { state: "active", detail: percent === null ? "정밀 처리" : `정밀 처리 ${percent}%` };
    view = { ...view, percent, label: "정밀 처리 중",
      activity: status.searchable ? "기본 결과는 검색할 수 있어요. 결과를 더 정밀하게 다듬고 있어요." : "결과를 더 정밀하게 다듬고 있어요." };
  } else if (phase === "held_for_review") {
    steps[4] = { state: "waiting", detail: "품질 검토" };
    view = { ...view, tone: "warn", label: "품질 검토 대기", activity: "추출 결과가 검토를 기다리고 있어요. 검토가 끝나면 검색에 반영됩니다." };
  } else if (phase === "basic_published" || phase === "completed") {
    // Published but not searchable: the approval below decides, or the server says so.
    steps[4] = { state: "waiting", detail: "반영 대기" };
    view = { ...view, label: "검색 반영 대기", activity: "처리를 마쳤어요. 아직 검색되지 않습니다." };
  } else {
    const [label, activity] = RUNNING[phase] ?? [phase, ""];
    const parser = phase === "extracting" ? extractionActivity(status) : null;
    steps[current] = { state: "active", detail: parser?.detail ?? "진행 중" };
    view = { ...view, label, activity: parser?.activity ?? activity,
      waitingSince: parser && status.extraction?.calling_since ? status.extraction.calling_since : undefined };
  }

  // Extraction goes on while the approval is pending; only the publishing waits for the decision.
  if (status.approval_state === "pending") {
    steps[2] = { state: "waiting", detail: "승인 대기" };
    if (current >= 4) steps[4] = { state: "waiting", detail: "승인 후 반영" };
    view = { ...view, tone: "warn", label: "보안 승인 대기",
      activity: working ? "처리는 계속하고 있어요. 보안 승인을 받기 전에는 검색되지 않습니다."
        : "보안 담당자의 승인을 기다리고 있어요. 승인되기 전에는 검색되지 않습니다." };
  }
  if (status.paused && status.pause_state === "stopping") {
    // The request is in, the running step has not parked yet: a parser call is no longer waited for.
    steps[current] = { state: "paused", detail: "멈추는 중" };
    view = { ...view, tone: "neutral", running: false, waitingSince: undefined, label: "멈추는 중",
      activity: "진행 중인 단계를 멈추고 있어요. 이미 읽은 부분은 남기고, 재개하면 남은 부분부터 읽습니다." };
  } else if (status.paused) {
    steps[current] = { state: "paused", detail: "일시 중단" };
    view = { ...view, tone: "neutral", running: false, waitingSince: undefined, label: "일시 중단",
      activity: "처리를 멈췄어요. 재개하면 멈춘 단계부터 이어서 처리합니다." };
  }
  return view;
}

// Time since `since` as "12초", "3분 4초", "1시간 2분"; empty when the time cannot be read.
export function elapsedLabel(since: string, now: number): string {
  const start = Date.parse(since);
  if (Number.isNaN(start)) return "";
  const seconds = Math.max(0, Math.floor((now - start) / 1000));
  if (seconds < 60) return `${seconds}초`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}분 ${seconds % 60}초`;
  return `${Math.floor(minutes / 60)}시간 ${minutes % 60}분`;
}

// Time since the view last changed, kept by a local timer only while the work moves.
function useElapsed(since: string, moving: boolean) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    setNow(Date.now());
    if (!moving) return;
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [since, moving]);
  return elapsedLabel(since, now);
}

const MARKS: Partial<Record<StepState, ReactNode>> = {
  done: <path d="M2.5 6.2l2.3 2.3 4.7-5"/>,
  paused: <path d="M4.5 3.5v5M7.5 3.5v5"/>,
  failed: <path d="M3.4 3.4l5.2 5.2M8.6 3.4l-5.2 5.2"/>,
  waiting: <path d="M6 3.3V6l1.9 1.3"/>,
};

const ART: ReactNode[] = [
  <svg viewBox="0 0 72 56"><g className="pp-in"><path className="pp-f" d="M26 4h15l6 6v22H26z"/><path className="pp-s" d="M41 4v6h6"/>
    <path className="pp-t" d="M30 16h12M30 21h12M30 26h8"/></g>
    <path className="pp-f" d="M12 31h12l4 7h16l4-7h12v14a4 4 0 0 1-4 4H16a4 4 0 0 1-4-4z"/></svg>,
  <svg viewBox="0 0 72 56"><rect className="pp-f" x="20" y="4" width="32" height="46" rx="3"/>
    <g><path className="pp-s pp-ln" d="M26 13h20"/><path className="pp-s pp-ln" d="M26 19h15"/><path className="pp-s pp-ln" d="M26 25h20"/>
      <path className="pp-s pp-ln" d="M26 31h12"/><path className="pp-s pp-ln" d="M26 37h18"/><path className="pp-s pp-ln" d="M26 43h9"/></g>
    <g className="pp-beam"><rect className="pp-beam-glow" x="17" y="3" width="38" height="7"/><rect className="pp-beam-bar" x="15" y="8.5" width="42" height="2.5" rx="1.25"/></g></svg>,
  <svg viewBox="0 0 72 56"><circle className="pp-wave" cx="36" cy="26" r="21"/>
    <path className="pp-f" d="M36 5l15 5.5v12.5c0 10.5-6.4 18.4-15 22-8.6-3.6-15-11.5-15-22V10.5z"/>
    <path className="pp-s pp-seal" d="M29.5 25.5l4.5 4.5 8.5-9"/></svg>,
  <svg viewBox="0 0 72 56"><rect className="pp-f" x="5" y="5" width="27" height="44" rx="3"/>
    <rect className="pp-solid pp-src" x="9" y="10" width="14" height="4" rx="1"/><path className="pp-t pp-src pp-src2" d="M9 19.5h19M9 24.5h15"/>
    <g className="pp-src pp-src3"><rect className="pp-s" x="9" y="30" width="19" height="13" rx="1"/><path className="pp-t" d="M9 36.5h19M15.5 30v13M21.8 30v13"/></g>
    <g className="pp-chunk"><rect className="pp-f" x="39" y="6" width="28" height="11" rx="2"/><rect className="pp-solid" x="42.5" y="10" width="10" height="3" rx="1"/></g>
    <g className="pp-chunk pp-k2"><rect className="pp-f" x="39" y="21" width="28" height="11" rx="2"/><path className="pp-t" d="M42.5 25h20M42.5 28.5h13"/></g>
    <g className="pp-chunk pp-k3"><rect className="pp-f" x="39" y="36" width="28" height="11" rx="2"/><path className="pp-t" d="M42.5 41.5h21M50 38.5v6M57 38.5v6"/></g></svg>,
  <svg viewBox="0 0 72 56"><rect className="pp-solid pp-drop" x="27" y="2" width="6" height="4" rx="1"/><rect className="pp-solid pp-drop pp-d2" x="36" y="0" width="6" height="4" rx="1"/>
    <rect className="pp-solid pp-drop pp-d3" x="31.5" y="3" width="6" height="4" rx="1"/>
    <path className="pp-f" d="M19 26v16c0 3 7.6 5.5 17 5.5s17-2.5 17-5.5V26"/><path className="pp-t pp-band" d="M19 34c0 3 7.6 5.5 17 5.5s17-2.5 17-5.5"/>
    <ellipse className="pp-f" cx="36" cy="26" rx="17" ry="5.5"/></svg>,
];

const CIRCUMFERENCE = 2 * Math.PI * 15.5;

// A ring filled by the measured percent, or else by the steps done; it turns while the work moves. The text in it is
// the percent when measured, or the step in progress ("3/5").
export function ProgressDial({ fraction, text, running, done = false, size = "md" }: {
  fraction: number | null; text?: ReactNode; running: boolean; done?: boolean; size?: "sm" | "md";
}) {
  return <span className={`pp-dial is-${size}` + (running ? " is-running" : "")} aria-hidden="true">
    <svg viewBox="0 0 36 36"><circle className="pp-dial-track" cx="18" cy="18" r="15.5"/>
      {fraction !== null && <circle className="pp-dial-value" cx="18" cy="18" r="15.5" strokeDasharray={CIRCUMFERENCE}
        strokeDashoffset={CIRCUMFERENCE * (1 - fraction)}/>}
      {running && <circle className="pp-dial-spin" cx="18" cy="18" r="15.5" strokeDasharray={`${CIRCUMFERENCE * .2} ${CIRCUMFERENCE}`}/>}
    </svg>
    {size === "md" && text !== undefined && <b>{text}</b>}
    {size === "sm" && done && <svg className="pp-dial-check" viewBox="0 0 12 12"><path d="M3 6.2l2 2 4-4.4"/></svg>}
  </span>;
}

export function ProcessProgress({ status, children }: { status: DocumentStatusView; children?: ReactNode }) {
  const view = describeProgress(status);
  const moving = view.running || view.tone === "run";
  const elapsed = useElapsed(status.updated_at, moving);
  const waited = useElapsed(view.waitingSince ?? "", Boolean(view.waitingSince));
  if (view.layout === "compact") return <div className="pp is-compact" data-tone={view.tone}>
    <ProgressDial fraction={view.tone === "done" ? 1 : null} running={view.running} done={view.tone === "done"} size="sm"/>
    <div className="pp-say"><span className="pp-stage" role="status">{view.label}</span><span className="pp-activity">{view.activity}</span></div>
    {children}
  </div>;
  const reached = view.steps.reduce((last, step, index) => step.state === "upcoming" ? last : index, 0);
  const doneShare = view.steps.filter(step => step.state === "done").length / STEPS.length;
  const fraction = view.percent !== null ? view.percent / 100 : doneShare;
  const stageText = view.stage !== null ? `${STEPS.length}단계 중 ${view.stage}단계` : "";
  return <div className={"pp" + (view.running ? " is-running" : "")} data-tone={view.tone}>
    <div className="pp-head">
      <ProgressDial fraction={fraction} running={view.running}
        text={view.percent !== null ? <>{view.percent}<small>%</small></> : view.stage !== null ? <>{view.stage}<small>/{STEPS.length}</small></> : undefined}/>
      <div className="pp-say"><span className="pp-stage" role="status">{view.label}</span><span className="pp-activity">{view.activity}</span></div>
      {waited ? <span className="pp-elapsed" title="모델 API에 보낸 요청의 응답을 기다린 시간">응답 대기 {waited}째</span>
        : elapsed && moving && <span className="pp-elapsed" title="지금 상태가 된 뒤 지난 시간">{elapsed}째</span>}
    </div>
    <div className="pp-track"><span className="pp-line" aria-hidden="true" style={{ "--f": reached / (STEPS.length - 1) } as CSSProperties}/>
      <ol className="pp-steps" aria-label="처리 단계">
        {view.steps.map((step, index) => <li key={index} className={"pp-step is-" + step.state} aria-current={step.state === "active" ? "step" : undefined}>
          <div className="pp-art" aria-hidden="true">{ART[index]}
            {MARKS[step.state] && <span className="pp-mark"><svg viewBox="0 0 12 12">{MARKS[step.state]}</svg></span>}</div>
          <span className="pp-label">{STEPS[index].label}</span><span className="pp-state">{step.detail}</span>
        </li>)}
      </ol></div>
    {/* With a measured percent the bar is that amount; without one it is the share of the steps done, said in words. */}
    <div className="pp-meter" role="progressbar" aria-label={view.percent !== null ? "처리 진행률" : "처리 단계"} aria-valuemin={0}
      aria-valuemax={100} aria-valuenow={view.percent ?? undefined}
      aria-valuetext={`${view.label}, ${view.percent !== null ? `${view.percent}%` : stageText}`}>
      <div className="pp-fill" style={{ width: `${fraction * 100}%` }}/>
    </div>
    {children}
  </div>;
}
