import { useEffect, useRef, useState } from "react";
import { ApiError, get, post } from "./api";
import type { Session } from "./api";
import { STAGE_HINTS, STAGE_LABELS, UNIT_NAMES, excerpt, stageLabel } from "./refinementView";
import type { RefinementView, Stage, SuggestionUnit, Suggestions } from "./refinementView";

const POLL_MS = 3000;

export function Refinement({ id, session, canChange, onError }: {
  id: string; session: Session; canChange: boolean; onError: (reason: unknown) => void;
}) {
  const [view, setView] = useState<RefinementView>();
  const [units, setUnits] = useState<SuggestionUnit[]>([]);
  const [chosen, setChosen] = useState<Set<string>>(new Set());
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState("");
  // Only the latest read is shown: an older one arriving late would bring back what a request has since changed.
  const latest = useRef(0);
  const timer = useRef<number>(undefined);
  const mounted = useRef(true);
  const [pending, setPending] = useState(0);

  async function load() {
    if (!mounted.current) return;  // a request that ended after the panel closed starts no new polling
    const request = ++latest.current;
    window.clearTimeout(timer.current);
    try {
      const state = await get<RefinementView>(`/v1/documents/${id}/refinement`, session);
      const found = await get<Suggestions>(`/v1/documents/${id}/typo-suggestions`, session);
      if (request !== latest.current) return;
      setView(state);
      setUnits(found.units);
      setPending(found.pending);
      setFailure("");
      const offered = new Set(found.units.flatMap(unit => unit.suggestions.map(item => item.suggestion_id)));
      setChosen(current => new Set([...current].filter(item => offered.has(item))));
      if (state.waiting) timer.current = window.setTimeout(() => void load(), POLL_MS);
    } catch (reason) {
      if (request !== latest.current) return;
      // Nothing read before stays on screen: the access it was read with may be gone.
      setView(undefined); setUnits([]); setChosen(new Set());
      setFailure(reason instanceof ApiError ? reason.message : "보조 판정 상태를 불러오지 못했습니다.");
    }
  }
  useEffect(() => {
    mounted.current = true;
    void load();
    return () => { mounted.current = false; latest.current++; window.clearTimeout(timer.current); };
  }, [id, session]);

  async function act(action: () => Promise<unknown>) {
    setBusy(true);
    try { await action(); } catch (reason) { onError(reason); } finally { await load(); setBusy(false); }
  }

  function run(stage: Stage) {
    const done = (name: Stage) => view?.stages.some(item => item.stage === name && (item.state === "completed" || item.state === "partial"));
    const rerun = stage === "a" && done("b") && !done("a");
    if (rerun && !window.confirm("품질 개선만 한 문서입니다. 자동 교정을 하면 글이 바뀌어 품질 개선을 다시 판정합니다. 계속할까요?")) return;
    void act(() => post(`/v1/documents/${id}/refinement`, session, { stages: [stage], confirm_rerun_b: rerun }));
  }

  function decide(kind: "accept" | "reject") {
    const items = [...chosen];
    void act(async () => {
      await post(`/v1/documents/${id}/typo-suggestions/decisions`, session, { [kind]: items });
      setChosen(new Set());
    });
  }

  const toggle = (items: string[], on: boolean) => setChosen(current => {
    const next = new Set(current);
    items.forEach(item => on ? next.add(item) : next.delete(item));
    return next;
  });

  if (failure) return <p className="hint">{failure}</p>;
  if (!view) return <p className="hint">보조 판정 상태를 불러오는 중…</p>;
  if (view.generation === null) return <p className="hint">처리가 끝난 뒤에 실행할 수 있습니다.</p>;
  const total = units.reduce((count, unit) => count + unit.suggestions.length, 0);
  return <div className="refinement">
    {view.waiting && <p className="hint" role="status">보조 판정을 반영하는 중입니다.</p>}
    <ul className="refinement-stages">
      {view.stages.map(state => <li key={state.stage}>
        <strong>{STAGE_LABELS[state.stage]}</strong> <span>{stageLabel(state)}</span>
        <small className="hint">{STAGE_HINTS[state.stage]}</small>
        {canChange && state.state !== "not_applicable" &&
          <button className="secondary" disabled={busy || view.waiting} onClick={() => run(state.stage)}>
            {state.state === "not_run" || state.state === "none" ? "실행" : "다시 실행"}</button>}
      </li>)}
    </ul>
    {pending > 0 && !view.waiting && <p className="hint">고른 수정 {pending}건이 아직 문서에 반영되지 않았습니다. 보조 판정을 다시 실행하면 반영합니다.</p>}
    {total > 0 && <section aria-label="오탈자 추천">
      <h4>오탈자 추천 {total}건</h4>
      <p className="hint">작성자가 쓴 글은 자동으로 바꾸지 않습니다. 바꿀 것만 골라 주세요.</p>
      {units.map(unit => {
        const ids = unit.suggestions.map(item => item.suggestion_id);
        return <fieldset key={unit.source_unit_id} className="suggestion-unit">
          <legend><label><input type="checkbox" checked={ids.every(item => chosen.has(item))} disabled={busy}
            onChange={event => toggle(ids, event.target.checked)}/> {unit.unit_kind === "whole_file" ? "문서 전체"
              : `${unit.ordinal}${UNIT_NAMES[unit.unit_kind] ?? ""}`} · {ids.length}건</label></legend>
          {unit.suggestions.map(item => {
            const around = excerpt(item);
            return <label key={item.suggestion_id} className="suggestion">
              <input type="checkbox" checked={chosen.has(item.suggestion_id)} disabled={busy}
                onChange={event => toggle([item.suggestion_id], event.target.checked)}/>
              <span>{around.before}<del>{item.before}</del> <ins>{item.after}</ins>{around.after}</span>
            </label>;
          })}
        </fieldset>;
      })}
      {canChange && <div className="actions">
        <button className="primary" disabled={busy || !chosen.size} onClick={() => decide("accept")}>선택한 {chosen.size}건 적용</button>
        <button className="secondary" disabled={busy || !chosen.size} onClick={() => decide("reject")}>선택한 것 버리기</button>
      </div>}
    </section>}
  </div>;
}
