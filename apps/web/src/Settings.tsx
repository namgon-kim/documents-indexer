import { useEffect, useRef, useState } from "react";
import { get } from "./api";
import { Pending } from "./Pending";
import type { Session } from "./api";
import { FunctionSettings } from "./settings/FunctionSettings";
import { ModelEditor } from "./settings/ModelEditor";
import { ModelList, ModelServices } from "./settings/ModelManagement";
import { GROUPS, TASKS } from "./settings/configuration";
import type { Configuration, ModelEditorRequest, Page, ScreenProps } from "./settings/configuration";

export function Settings({ session, onError }: { session: Session; onError: (reason: unknown) => void }) {
  const [page, setPage] = useState<Page>("services");
  const [service, setService] = useState<string>();
  const [model, setModel] = useState<string>();
  const [refresh, setRefresh] = useState(0);
  const [navigation, setNavigation] = useState(0);
  const [editor, setEditor] = useState<ModelEditorRequest>();
  const [savedModel, setSavedModel] = useState<string>();
  const mounted = useRef(true);
  const root = useRef<HTMLDivElement>(null);
  const [held, setHeld] = useState<{ session: Session; data: Configuration }>();
  const [loading, setLoading] = useState(true);
  const [failure, setFailure] = useState(false);
  const [stale, setStale] = useState(false);
  const [busy, setBusy] = useState(false);
  const pending = useRef(false);
  const reads = useRef(0);
  const latestSession = useRef(session);
  latestSession.current = session;
  const data = held?.session === session ? held.data : undefined;

  /** "skipped": an earlier read, another session or an unmounted screen; neither a success nor a failure. */
  async function reload(): Promise<"ok" | "failed" | "skipped"> {
    const id = ++reads.current;
    setLoading(true); setFailure(false);
    try {
      const result = await get<Configuration>("/v1/model-configuration", session);
      if (!mounted.current || id !== reads.current || latestSession.current !== session) return "skipped";
      setHeld({ session, data: result });
      setStale(false);
      setRefresh(value => value + 1);
      return "ok";
    } catch (reason) {
      if (id !== reads.current || latestSession.current !== session) return "skipped";
      setFailure(true); onError(reason);
      return "failed";
    } finally {
      if (id === reads.current && latestSession.current === session) setLoading(false);
    }
  }
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  useEffect(() => { setEditor(undefined); setSavedModel(undefined); setStale(false); void reload(); return () => { reads.current++; }; }, [session]);

  async function perform(action: () => Promise<void>): Promise<boolean> {
    if (!mounted.current || pending.current || loading || failure || !data) return false;
    pending.current = true; setBusy(true);
    try {
      await action();
      if (!mounted.current || latestSession.current !== session) return false;
      // The change is saved even if the full read that follows fails: say so (the screen shows what the save
      // returned, R03) and keep further writes disabled until a read succeeds.
      // Every write applies its own response to the screen (`patch`), so the banner's claim holds for all of them.
      if (await reload() === "failed") setStale(true);
      return true;
    } catch (reason) {
      if (mounted.current && latestSession.current === session) { onError(reason); await reload(); }
      return false;
    } finally { pending.current = false; setBusy(false); }
  }
  function navigate(next: Page, selectedService?: string, selectedModel?: string) {
    if (busy) return;
    if (root.current?.querySelector("form[data-dirty=true]") && !window.confirm("저장하지 않은 변경사항을 버리고 이동할까요?")) return;
    setEditor(undefined); setSavedModel(undefined); setService(selectedService); setModel(selectedModel); setPage(next);
    setNavigation(value => value + 1);
  }
  const visible = (next: Page) => next === "services" || next === "models" ||
    !!data?.tasks.some(item => item.active && TASKS[item.task_type]?.page === next);
  function patch(update: (current: Configuration) => Configuration) {
    if (!mounted.current || latestSession.current !== session) return;
    setHeld(current => current && current.session === session ? { session, data: update(current.data) } : current);
  }
  function openModel(request: ModelEditorRequest) {
    if (busy || loading || failure || !data || editor) return;
    setSavedModel(undefined); setEditor(request);
  }
  const props: ScreenProps | undefined = data && { data, session, busy: busy || loading || failure, perform, patch, navigate, openModel };
  const counts: Partial<Record<Page, number>> = data ? { services: data.providers.length, models: data.models.length } : {};
  const saved = savedModel && data?.models.find(item => item.model_id === savedModel);
  return <div className="server-settings" ref={root}>
    <header className="settings-heading">
      <div><h1>설정</h1><p>모델을 등록하고 문서 처리, 검색 및 답변, 보안 판별 기능에 연결합니다.</p></div>
      <button type="button" className="secondary compact" disabled={busy || loading} onClick={() => void reload()}>새로 고침</button>
    </header>
    {failure && <div className="settings-alert" role="alert">{stale ?
      <><strong>변경은 저장했지만 최신 설정을 다시 불러오지 못했습니다.</strong> 화면에는 저장 응답을 반영했으나 다른 항목은 최신이 아닐 수 있습니다. 새로 고침으로 다시 불러온 뒤 편집할 수 있습니다.</> :
      <><strong>설정을 불러오지 못했습니다.</strong> 새로 고침으로 최신 설정을 다시 불러온 뒤 편집할 수 있습니다.</>}</div>}
    {!data ? <section className="settings-page">{failure ? <p className="hint">새로 고침을 눌러 다시 시도하세요.</p> : <Pending title="설정을 불러오는 중" detail="등록된 모델과 기능별 연결을 읽고 있어요."/>}</section> :
      <div className="settings-layout">
        <nav className="settings-navigation" aria-label="설정 메뉴">
          {GROUPS.map(group => {
            const pages = group.pages.filter(item => visible(item.page));
            return pages.length > 0 && <div className="settings-nav-group" key={group.label}>
              <h2>{group.label}</h2>
              {pages.map(item => <button type="button" key={item.page} className="settings-nav-item"
                aria-current={page === item.page ? "page" : undefined} disabled={busy}
                onClick={() => navigate(item.page)}><span>{item.label}</span>
                {counts[item.page] !== undefined && <span className="nav-count">{counts[item.page]}</span>}</button>)}
            </div>;
          })}
        </nav>
        <div className="settings-content">
          {saved && <p className="settings-ok" role="status">{saved.display_name} 모델을 저장했습니다.
            {page !== "models" && <button type="button" className="text-button" onClick={() => navigate("models", undefined, saved.model_id)}>모델 목록에서 보기</button>}</p>}
          {props && (page === "services" ? <ModelServices key={navigation} {...props} initialService={service} saved={savedModel}/> :
            page === "models" ? <ModelList key={navigation} {...props} initialService={service} initialModel={model} saved={savedModel}/> :
              <FunctionSettings key={navigation} {...props} page={page} onError={onError} refresh={refresh}/>)}
        </div>
        {props && editor && <ModelEditor {...props} request={editor} saving={busy} onClose={() => setEditor(undefined)}
          onSaved={id => { setEditor(undefined); setSavedModel(id); }}/>}
      </div>}
  </div>;
}
