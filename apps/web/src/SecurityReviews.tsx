import { useEffect, useRef, useState } from "react";
import { createCounter, createLatest } from "./ordering";

const nextRead = createCounter();
import { APPROVAL_LABELS, ApiError, download, get, post } from "./api";
import { Pending } from "./Pending";
import type {
  ApprovalState, DocumentSecurityState, Page, SecurityAssessment, SecurityDecision, SecurityReviewItem, Session,
} from "./api";

interface Detail { state: DocumentSecurityState; assessments: SecurityAssessment[]; decisions: SecurityDecision[] }

const CLASSIFICATION = { general: "일반", sensitive: "보안", undetermined: "미확정" } as const;

const basisOf = (detail: Detail) => new Set(detail.state.approval_basis_assessment_ids);

function ReviewDetail({ item, session, onDecided, onError }: {
  item: SecurityReviewItem; session: Session; onDecided: () => void; onError: (reason: unknown) => void;
}) {
  const [detail, setDetail] = useState<Detail>();
  const [reason, setReason] = useState("");
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);

  // Only the latest started read is shown (`createLatest`): a slower read for an earlier session or document
  // never replaces it.
  const reads = useRef(createLatest()).current;
  async function load() {
    const request = nextRead();
    const value = await get<Detail>(`/v1/documents/${item.document_id}/security`, session);
    if (reads.accept(request)) setDetail(value);
  }
  // Read again for every session (the app's `AccessGate` also mounts the screen afresh for another requester).
  useEffect(() => { setDetail(undefined); void load().catch(onError); }, [item.document_id, session]);

  // The decision is made on what is shown: every basis assessment must be loaded in this view.
  const loaded = new Set(detail?.assessments.map(assessment => assessment.assessment_id) ?? []);
  const missing = detail ? detail.state.approval_basis_assessment_ids.filter(id => !loaded.has(id)) : [];
  const complete = !!detail && detail.state.approval_basis_assessment_ids.length > 0 && !missing.length;

  async function decide(decision: "approved" | "rejected") {
    if (!detail || !reason.trim() || !complete) return;
    setBusy(true); setNotice("");
    try {
      await post(`/v1/documents/${item.document_id}/security/decisions`, session, {
        assessment_ids: detail.assessments.filter(assessment => basisOf(detail).has(assessment.assessment_id)).map(assessment => assessment.assessment_id),
        expected_state_version: detail.state.state_version,
        decision, reason: reason.trim(),
      });
      setReason("");
      onDecided();
    } catch (error) {
      if (error instanceof ApiError && error.code === "SECURITY_DECISION_STALE") {
        // The state changed since it was read (a new assessment, another decision): show the latest one.
        setNotice("검토하는 동안 판별 결과나 승인 상태가 바뀌었습니다. 최신 상태를 다시 확인해 주세요.");
        await load().catch(onError);
      } else onError(error);
    } finally { setBusy(false); }
  }

  if (!detail) return <Pending compact title="판별 결과를 불러오는 중"/>;
  const basis = basisOf(detail);
  return <div className="document-details">
    {notice && <p className="settings-inline-notice" role="status">{notice}</p>}
    <p className="hint">분류 {detail.state.classification ? CLASSIFICATION[detail.state.classification] : "판별 전"} · 상태 버전 {detail.state.state_version}</p>
    {detail.assessments.filter(assessment => basis.has(assessment.assessment_id)).map(assessment => <div key={assessment.assessment_id} className="evidence">
      <p><strong>{assessment.execution_status === "failed" ? "판별 실패" : CLASSIFICATION[assessment.classification ?? "undetermined"]}</strong>
        <span className="hint"> · {new Date(assessment.assessed_at).toLocaleString("ko-KR")} · 지침 {assessment.criteria.base_version}
          {assessment.criteria.additional_instructions_version ? ` + 추가 ${assessment.criteria.additional_instructions_version}` : ""}</span></p>
      {assessment.error && <p className="hint">{assessment.error.message}</p>}
      {assessment.findings.map((finding, index) => <p key={index} className="hint">• {finding.category}: {finding.reason}
        {finding.source_locations.length ? ` (위치 ${finding.source_locations.map(location => location.page_number ? `${location.page_number}쪽` : location.sheet_name ?? (location.slide_number ? `슬라이드 ${location.slide_number}` : "원본 단위")).join(", ")})` : ""}</p>)}
      {!assessment.findings.length && assessment.execution_status === "succeeded" && <p className="hint">보안 요소가 발견되지 않았습니다(판별한 범위 기준).</p>}
    </div>)}
    {detail.decisions.map(decision => <p key={decision.decision_id} className="hint">{decision.decision === "approved" ? "승인" : "거부"} · {decision.decided_by.user_id} · {decision.reason}</p>)}
    <div className="actions">
      <button className="secondary" onClick={() => void download(`/v1/ingest/${item.document_id}/source`, session, item.file_name).catch(onError)}>원본 열기</button>
    </div>
    {(["pending", "approved", "rejected"] as ApprovalState[]).includes(detail.state.approval_state) && <>
      {!complete && <div className="settings-notice" role="status"><p>{detail.state.approval_basis_assessment_ids.length
        ? `승인 근거 판별 결과 ${missing.length}건을 불러오지 못했습니다. 모두 확인한 뒤에 결정할 수 있습니다.`
        : "승인 근거가 되는 판별 결과가 없습니다."}</p>
        <button type="button" className="secondary" disabled={busy} onClick={() => void load().catch(onError)}>다시 불러오기</button></div>}
      <label>결정 사유<textarea value={reason} maxLength={2000} onChange={event => setReason(event.target.value)} placeholder="승인 또는 거부 사유"/></label>
      <div className="actions">
        {detail.state.approval_state !== "approved" && <button className="primary" disabled={busy || !complete || !reason.trim()} onClick={() => void decide("approved")}>승인</button>}
        {detail.state.approval_state !== "rejected" && <button className="secondary" disabled={busy || !complete || !reason.trim()} onClick={() => void decide("rejected")}>거부</button>}
      </div></>}
  </div>;
}

export function SecurityReviews({ session, onError }: { session: Session; onError: (reason: unknown) => void }) {
  const [state, setState] = useState<ApprovalState>("pending");
  const [items, setItems] = useState<SecurityReviewItem[]>([]);
  const [open, setOpen] = useState<string>();
  const [cursor, setCursor] = useState<string | null>(null);

  // A full read starts a new list; a page of an older list, or a slower older full read, is dropped.
  const lists = useRef(0);
  async function load(next?: string) {
    const list = next ? lists.current : ++lists.current;
    const page = await get<Page<SecurityReviewItem>>(`/v1/security-reviews?approval_state=${state}`
      + (next ? `&cursor=${encodeURIComponent(next)}` : ""), session);
    if (list !== lists.current) return;
    setItems(current => next ? [...current, ...page.items] : page.items);
    setCursor(page.continuation.has_more ? page.continuation.next_cursor : null);
  }
  useEffect(() => { void load().catch(onError); }, [state, session]);

  return <section className="card" aria-labelledby="reviews-title">
    <div className="section-heading"><div>
      <h2 id="reviews-title">검토 목록 <span className="count-pill">{items.length}</span></h2></div>
      <label className="sr-only" htmlFor="approval-filter">승인 상태</label>
      <select id="approval-filter" className="select-inline" value={state} onChange={event => setState(event.target.value as ApprovalState)}>
        {(["pending", "approved", "rejected"] as const).map(value => <option key={value} value={value}>{APPROVAL_LABELS[value]}</option>)}
      </select></div>
    <p className="hint">승인은 검색 허용 조건을 채울 뿐이며 다른 사용자에게 공개하지 않습니다. 판별 결과는 검색·답변에 쓰이지 않습니다.</p>
    {!items.length && <div className="empty-state"><strong>검토할 문서가 없습니다</strong></div>}
    {items.map(item => <article className="hit" key={item.document_id}>
      <div className="document-card-head">
        <div className="document-name"><strong>{(item.title || item.file_name).normalize("NFC")}</strong>
          <small>소유자 {item.owner.user_id} · 최근 판별 {item.latest_assessment ? (item.latest_assessment.execution_status === "failed" ? "실패" : CLASSIFICATION[item.latest_assessment.classification ?? "undetermined"]) : "없음"}</small></div>
        <span className={item.security.approval_state === "pending" ? "badge partial" : item.security.approval_state === "rejected" ? "badge failed" : "badge completed"}>
          {APPROVAL_LABELS[item.security.approval_state]}</span>
      </div>
      <button className="text-button" onClick={() => setOpen(open === item.document_id ? undefined : item.document_id)}>
        {open === item.document_id ? "닫기" : "판별 결과 보기"}</button>
      {open === item.document_id && <ReviewDetail item={item} session={session} onError={onError}
        onDecided={() => { setOpen(undefined); void load().catch(onError); }}/>}
    </article>)}
    {cursor && <button className="secondary" onClick={() => void load(cursor).catch(onError)}>더 보기</button>}
  </section>;
}
