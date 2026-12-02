# iframe·API 연동

[빠른 시작](../../README.md) · [설정·실행·운영](01-setup-build.md) · [웹 사용법](02-web-usage.md)

모든 업무 요청에는 앞단이 넣는 요청 문맥이 필요하다. iframe과 API 연동도 같은 앞단 프록시를 거친다. [요청 문맥과 앞단 프록시](01-setup-build.md#요청-문맥과-앞단-프록시)

## 호스트에 삽입

같은 origin의 호스트는 세션으로 인증한 뒤 아래 경로를 삽입한다.

```html
<iframe src="/embed" title="문서 마트" width="100%" height="720"></iframe>
```

`PUBLIC_BASE_PATH`를 쓰는 배포라면 `src`에 접두사를 붙인다(예: `/ai/labs/project/app/embed`).

다른 origin에 삽입할 때는 HTTPS로 배포하고 `PUBLIC_ORIGIN`, `INDEXER_ACCESS_KEY`, `ALLOWED_FRAME_ANCESTORS`(공백으로 구분한 정확한 HTTPS 출처)와 `EMBED_SIGNING_SECRET`(32바이트 이상)을 설정한다. 화면의 `frame-ancestors`는 `'self'`와 이 출처들로 제한된다. 호스트의 백엔드는 로그인한 사용자에게 iframe 사용 권한이 있는지 확인한 뒤 `scripts/issue_embed_code.py`의 `issue_code()`와 같은 방식으로 60초 수명의 일회성 코드를 발급한다. 서명 비밀은 브라우저에 전달하지 않는다.

호스트 화면은 iframe이 보낸 nonce를 받아 발급 코드를 전달한다. 예시의 `/api/indexer/embed-code`는 호스트가 구현하는 인증된 발급 경로다.

```js
const indexerOrigin = "https://indexer.example";
const frame = document.querySelector("iframe");

window.addEventListener("message", async (event) => {
  if (event.origin !== indexerOrigin || event.source !== frame.contentWindow) return;
  if (event.data?.type !== "document-indexer:ready" || typeof event.data.nonce !== "string") return;

  const nonce = event.data.nonce;
  const response = await fetch("/api/indexer/embed-code", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ nonce }),
  });
  if (!response.ok) return;
  const { code } = await response.json();
  frame.contentWindow.postMessage({ type: "document-indexer:code", nonce, code }, indexerOrigin);
});
```

iframe은 코드를 `POST /v1/auth/embed/exchange`로 15분짜리 토큰과 교환하고 만료 전에 다시 요청한다. 코드는 한 번만 쓸 수 있다. 삽입 화면에서는 설정을 사용할 수 없다.

## 인증

- 세션: `POST /v1/auth/login`에 `{"access_key": "..."}`를 보내면 `indexer_session` 쿠키와 `csrf_token`을 받는다. GET 외 요청에는 공개 출처(`PUBLIC_ORIGIN`)를 `Origin`으로, `csrf_token`을 `X-CSRF-Token`으로 보낸다.
- iframe 토큰: `Authorization: Bearer <access_token>`. 설정 API에는 사용할 수 없다.
- 요청 문맥: 앞단이 JSON 본문의 `context`, multipart의 `context` 파트, 또는 본문 없는 요청의 `X-Request-Context`(Base64 JSON) 중 한 곳에 넣는다.

서명 키는 API 프로세스마다 새로 만들므로 API를 다시 시작하면 세션과 토큰이 모두 무효가 된다.

## API

입력과 응답 형식은 실행 중인 서버의 `/docs`를 기준으로 한다.

| 메서드 | 경로 | 용도 |
|---|---|---|
| GET | `/health` | API 프로세스 상태와 저장소 종류 |
| GET | `/v1/auth/config`, `/v1/auth/session` | 로그인 방식, 세션 확인 |
| POST | `/v1/auth/login`, `/v1/auth/embed/exchange` | 로그인, iframe 코드 교환 |
| GET | `/v1/context` | 받은 요청 문맥과 그 역할의 권한 |
| POST | `/v1/ingest` | 업로드. multipart `file`, `context`, 선택 `collection_id`, `tags`(JSON 배열), `model_selection`, `document_policy`, `conversation_id`, `allow_duplicate` |
| GET | `/v1/documents` | 문서 목록과 처리 상태 |
| GET | `/v1/documents/{id}/processing` | 처리 상태 |
| GET | `/v1/documents/{id}/events` | 처리 이벤트(SSE, `Last-Event-ID`) |
| POST | `/v1/documents/{id}/pause`, `/resume`, `/retry` | 처리 제어 |
| POST | `/v1/documents/{id}/reprocess` | 재처리 |
| POST | `/v1/documents/{id}/cancel`, DELETE `/v1/ingest/{id}` | 문서 삭제 |
| GET | `/v1/ingest/{id}/source` | 원본 다운로드 |
| GET | `/v1/documents/{id}/source-units`, `/regions`, `/regions/{region_id}/image`, `/elements/{element_id}` | 원본 단위, 영역, 영역 이미지, 요소 |
| PUT | `/v1/documents/{id}/tags`, `/access-tags` | 태그, 접근 태그 |
| POST | `/v1/runs` | 질문 실행. `wait=true`면 결과를 기다린다(최대 `INDEXER_RUN_WAIT_SECONDS`). |
| GET | `/v1/runs/{run_id}`, `/v1/runs/{run_id}/events` | 실행 결과, 진행 이벤트(SSE) |
| POST | `/v1/runs/{run_id}/cancel` | 실행 중단 |
| GET | `/v1/conversations/{conversation_id}` | 대화 기록 |
| GET | `/v1/citations/{run_id}/{number}` | 답변 근거 열기 |
| GET | `/v1/security-reviews` | 승인 검토 목록(`document_approval` 권한) |
| GET | `/v1/documents/{id}/security` | 보안 상태, 판별 결과, 결정 |
| POST | `/v1/documents/{id}/security/decisions` | 승인 또는 거부 |
| GET / PUT | `/v1/security-assessment-settings` | 추가 판별 지침(설정 API) |
| GET / PUT / DELETE | `/v1/model-providers/{provider_id}`, POST `/validate` | 공급자 연결(설정 API). 목록은 GET `/v1/model-providers` |
| GET / PUT / DELETE | `/v1/models/{model_id}`, POST `/validate` | 등록 모델(설정 API). 목록은 GET `/v1/models` |
| GET / PUT | `/v1/task-model-defaults` | 작업 유형별 기본 모델(설정 API) |
| GET | `/v1/model-options?task_type=...` | 사용자가 고를 수 있는 모델 |

별도의 검색 API와 검색 평가 스크립트는 없다. 웹의 `/search` 경로는 문서 관리 화면을 보여 준다. 검색은 질문 실행(`/v1/runs`) 안에서 이루어진다.
