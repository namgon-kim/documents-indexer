import { useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";
import { createRoot } from "react-dom/client";
import { AccessGate, forSession, identityOf } from "./AccessGate";
import { ApiError, allPages, get, post, route } from "./api";
import type { DocumentListItem, RequesterView, Session } from "./api";
import { Chat } from "./Chat";
import { Documents } from "./Documents";
import { SecurityReviews } from "./SecurityReviews";
import { Settings } from "./Settings";
import "./style.css";

const embed = route === "embed";
const page = route === "chat" ? "chat" : route === "reviews" ? "reviews" : route === "settings" ? "settings" : "documents";
const framed = window.parent !== window;

const INTRO = {
  documents: ["DOCUMENT WORKSPACE", "문서 관리", "문서를 등록하고 처리·승인 상태를 확인하세요."],
  chat: ["DOCUMENT CHAT", "문서와 대화하기", "문서를 바탕으로 질문하고, 답변의 근거까지 확인하세요."],
  reviews: ["SECURITY REVIEW", "보안 승인", "승인이 필요한 문서의 판별 결과를 확인하고 결정하세요."],
} as const;

function App() {
  const [session, setSession] = useState<Session>();
  const [requester, setRequester] = useState<RequesterView>();
  const [contextFor, setContextFor] = useState<Session>();  // the session `requester` was read with
  const latestSession = useRef<Session | undefined>(undefined);
  latestSession.current = session;
  const [authStatus, setAuthStatus] = useState("확인 중");
  const [accessKey, setAccessKey] = useState("");
  const [error, setError] = useState("");
  // The question scope's choices, kept with the session they were read for (`forSession`).
  const [heldDocuments, setDocuments] = useState<{ session: Session; value: DocumentListItem[] }>();
  const documents = forSession(heldDocuments, session, [] as DocumentListItem[]);

  function showError(reason: unknown) {
    if (reason instanceof ApiError && reason.status === 401) {
      setSession(undefined);
      setAuthStatus("로그인");
      setError("접근이 만료되었습니다. 다시 인증해 주세요.");
      return;
    }
    setError(reason instanceof Error ? reason.message : "요청을 처리할 수 없습니다.");
  }

  useEffect(() => {
    let disposed = false;
    let pendingNonce = "";
    let trusted: string[] = [];
    let timer: number | undefined;
    const requestCode = () => {
      pendingNonce = crypto.randomUUID();
      for (const origin of trusted) window.parent.postMessage({ type: "document-indexer:ready", nonce: pendingNonce }, origin);
    };
    const receive = async (event: MessageEvent) => {
      if (event.source !== window.parent || !trusted.includes(event.origin) || event.data?.type !== "document-indexer:code"
          || typeof event.data.code !== "string" || event.data.nonce !== pendingNonce || !pendingNonce) return;
      const nonce = pendingNonce;
      pendingNonce = "";
      try {
        const grant = await post<{ access_token: string; expires_in: number }>("/v1/auth/embed/exchange", undefined,
          { code: event.data.code, nonce, parent_origin: event.origin });
        if (!disposed) setSession({ token: grant.access_token });
        timer = window.setTimeout(requestCode, Math.max(1, grant.expires_in - 30) * 1000);
      } catch (reason) { if (!disposed) showError(reason); }
    };
    if (embed && framed) window.addEventListener("message", receive);
    async function connect() {
      try {
        const current = await get<{ csrf_token: string }>("/v1/auth/session");
        if (!disposed) setSession({ csrf: current.csrf_token });
      } catch {
        const config = await get<{ dev_login: boolean; frame_origins: string[] }>("/v1/auth/config");
        if (disposed) return;
        if (embed && framed && config.frame_origins.length) {
          trusted = config.frame_origins;
          setAuthStatus("호스트에 연결하는 중");
          requestCode();
        } else if (config.dev_login) {
          const current = await post<{ csrf_token: string }>("/v1/auth/login", undefined, {});
          if (!disposed) setSession({ csrf: current.csrf_token });
        } else setAuthStatus("로그인");
      }
    }
    void connect().catch(showError);
    return () => { disposed = true; window.removeEventListener("message", receive); window.clearTimeout(timer); };
  }, []);

  // The requester as the API received it (front proxy or development context) decides which menus are shown.
  useEffect(() => {
    if (!session) return;
    // The context belongs to the session it was read with (`contextFor`): screens show data only for that pairing.
    void get<RequesterView>("/v1/context", session).then(view => {
      if (latestSession.current !== session) return;  // read for an earlier session
      setRequester(view);
      setContextFor(session);
    }).catch(showError);
    // Every page of the list: the question scope may name any document, collection or tag the requester can see.
    if (page === "chat") void allPages<DocumentListItem>("/v1/documents", session)
      .then(value => { if (latestSession.current === session) setDocuments({ session, value }); }).catch(showError);
  }, [session]);

  async function login(event: FormEvent) {
    event.preventDefault();
    setError("");
    try {
      const current = await post<{ csrf_token: string }>("/v1/auth/login", undefined, { access_key: accessKey });
      setSession({ csrf: current.csrf_token });
      setAccessKey("");
    } catch (reason) { showError(reason); }
  }

  // Menus and notes about the requester follow only the requester confirmed for this session.
  const current = contextFor === session ? requester : undefined;
  const approver = current?.permissions.includes("document_approval") ?? false;
  // Inside the gate the screens follow the requester they were mounted for (hidden while a renewal is confirmed),
  // so a token renewal does not unmount the review screen and lose what it holds.
  const reviewer = requester?.permissions.includes("document_approval") ?? false;
  const settingsAllowed = !session || !("token" in session);  // the settings access check refuses embed tokens
  const intro = page === "settings" ? undefined : INTRO[page];

  return <main className={embed ? "shell embedded" : "shell"}>
    <header className="brand">
      <a className="brand-home" href="./" aria-label="문서 마트 홈">
        <span className="brand-mark" aria-hidden="true"/>
        <span className="brand-title"><strong>문서 마트</strong><small>DOCUMENT MART</small></span>
      </a>
      <nav className="navigation" aria-label="주 메뉴">
        <a href="./" aria-current={page === "documents" ? "page" : undefined}>문서 관리</a>
        <a href="chat" aria-current={page === "chat" ? "page" : undefined}>문서 대화</a>
        {approver && <a href="reviews" aria-current={page === "reviews" ? "page" : undefined}>보안 승인</a>}
        {settingsAllowed && <a href="settings" aria-current={page === "settings" ? "page" : undefined}>설정</a>}
      </nav>
    </header>
    {session && intro && <div className="page-intro">
      <div><span className="eyebrow">{intro[0]}</span><h1>{intro[1]}</h1><p>{intro[2]}</p></div>
      <div className="intro-accent" aria-hidden="true"><span/><span/><span/></div>
    </div>}
    {current?.development && <p className="hint" role="note">개발용 요청 문맥으로 동작 중 · {current.actor.user_id} ({current.actor.role})</p>}
    {error && <div className="alert" role="alert">{error}<button onClick={() => setError("")} aria-label="닫기">×</button></div>}
    {!session ? <section className="card login">
      <h2>{authStatus}</h2>
      {authStatus === "로그인" && <form onSubmit={login}>
        <label htmlFor="key">서버 접근 키</label>
        <input id="key" type="password" value={accessKey} onChange={event => setAccessKey(event.target.value)} autoComplete="current-password"/>
        <button className="primary">로그인</button>
      </form>}
    </section> : !requester ? <section className="card"><p className="hint">요청 문맥을 확인하는 중입니다. 앞단이 요청 문맥을 전달하지 않으면 문서 기능을 쓸 수 없습니다.</p></section> : <AccessGate
      confirmed={contextFor === session} identity={identityOf(requester)}>
      {page === "documents" && <Documents session={session} requester={requester} onError={showError}/>}
      {page === "chat" && <Chat session={session} documents={documents} onError={showError}
        collections={requester.collection_ids ?? [...new Set(documents.flatMap(item => item.document ? [item.document.collection_id] : []))].sort()}/>}
      {page === "reviews" && (reviewer ? <SecurityReviews session={session} onError={showError}/>
        : <section className="card"><p className="hint">보안 승인 권한이 없습니다.</p></section>)}
      {page === "settings" && <Settings session={session} onError={showError}/>}
    </AccessGate>}
  </main>;
}

createRoot(document.getElementById("root")!).render(<App />);
