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

별도의 검색 API는 없다. 웹의 `/search` 경로는 문서 관리 화면을 보여 준다. 검색은 질문 실행(`/v1/runs`) 안에서 이루어지며, 검색 단계의 품질은 아래 평가 스크립트로 잰다.

## 검색 품질 평가

수집·검색을 바꾸었을 때 정답 근거를 얼마나 찾는지 숫자로 확인한다. 평가할 문서를 먼저 적재(게시)하고, 정답 근거를 사람이 확인한 질의를 `cases.json`으로 저장한다. `document_id`는 문서 목록에서 확인한다.

```json
[
  {
    "id": "table-001",
    "group": "table",
    "query": "2026년 설비비는 얼마인가요?",
    "evidence": [
      {"document_id": "실제 문서 UUID로 교체", "page": 5, "row": 2, "column": 4,
       "contains_line": ["설비비", "2026년", "15.25"]}
    ]
  }
]
```

근거에 쓰는 위치는 문서가 업로드 때 저장한 원본 단위(쪽·시트·슬라이드·구역·파일 전체)에서 정해집니다. 평가는 시작할 때 사례에 나온 문서의 저장된 원본 단위 목록을 읽어(파일을 다시 열지 않습니다), 사례가 적은 위치가 그 문서에 있는지 확인합니다. 모든 번호는 1부터 센다.

| 문서 | 위치 | 일치 조건 |
|---|---|---|
| 쪽 단위(PDF·이미지·TIFF) | `page` | 결과 요소의 위치에 그 쪽이 있다 |
| XLSX | `sheet`(시트 이름), 선택 `a1_range`(`B3`, `A1:E7`) | 그 시트의 결과 범위가 지정한 셀·범위를 포함한다 |
| PPTX | `slide` | 결과 요소가 그 슬라이드에 있다 |
| HWP | `section`, 선택 `paragraph` | 결과 요소가 그 구역(과 문단)에 있다 |
| HWPX | `section` | 결과 요소가 그 구역에 있다(문단 위치는 없어 `paragraph`는 쓸 수 없다) |
| 파일 전체가 한 단위(CSV·TSV·TXT·MD·DOCX) | **위치를 쓰지 않는다** | 결과 요소가 그 파일에 있다. CSV·TSV의 행·열은 `row`·`column` 또는 `a1_range`(파일의 행·열)로 좁힌다 |

- 위치가 문서에 없으면 검색을 시작하기 전에 모든 사례를 한꺼번에 알리고 종료 코드 2로 끝난다. 예: 파일 전체가 한 단위인 문서에 `page`를 쓴 경우, 없는 쪽 번호나 시트 이름, 여러 단위로 된 문서에 위치를 쓰지 않은 경우. 시트 이름은 정규화·대소문자가 달라도 같은 이름으로 본다.
- 이 대조는 읽기 스냅샷이 고정한 세대의 원본 단위로 한다. 요청자가 읽을 수 없거나 없는 문서는 기술하지 않는다(존재 여부를 알려 주지 않기 위해). 그런 문서의 근거는 찾을 수 없는 것으로 두고, 그 사례를 결과의 `unresolved_cases`에 남긴다.
- 파일 전체가 한 단위인 문서(DOCX·TXT·MD)는 위치로 좁힐 수 없어서 `contains_line`이 사실상 판정을 정하고, 위치 지표(`located_*`)는 "그 문서의 요소를 찾았다"가 된다.
- 판정 기준은 하나다. 근거는 **원본 범위**(위치에 `row`·`column`·`a1_range`를 더해 좁힌 범위) 하나이고, `contains_line`은 그 범위 안에서 찾는다. 위치와 내용을 따로 판정하지 않는다. 다른 쪽의 셀이나 A1 범위 밖의 텍스트는 일치하지 않는다. 위치만 적으면 요소가 그곳에 있는 것으로 충족한다.
- 범위 안의 내용은 저장 형태와 무관하게 같은 기준이다. 표는 항상 **원본 셀**(일반 표는 요소의 셀, 대용량 표는 데이터셋의 셀 계층)을 읽고 표 요약 텍스트는 쓰지 않는다. 한 셀은 그 셀을 이름 짓는 것과 함께 읽는다. 위쪽의 열 머리글(표의 머리글 띠: 구조 분석이 첫 데이터 행 위에서 머리글로 표시한 셀, 교차표의 열 머리글 포함)과 왼쪽의 행 이름(머리글로 표시된 셀, 그리고 구조 분석이 행 머리글을 담은 것으로 본 열의 셀)이며, 병합은 원본의 범위를 따라 여러 행·열에 걸친 머리글이 그 범위의 모든 셀에 붙는다. 이 정보는 표의 셀 계층(전체)에서 읽고, 데이터셋 생성 중에 늘지 않는 요소의 `axes`나 레코드 계층의 열 정의에는 의존하지 않는다. 구조를 풀지 못한 표는 머리글 표시가 없는 만큼 셀 텍스트만 읽는다. 그래서 `["설비비", "2026년", "15.25"]`처럼 행 이름·열 머리글·셀 값을 함께 적을 수 있다. 표가 아닌 요소는 본문의 줄이며, `row`·`column`을 적은 근거는 셀이 있는 요소(표)에서만 일치한다. 결과의 발췌는 보기일 뿐 판정에 쓰지 않는다.
- `row`·`column`은 그 위치에서 시작하는 셀(표의 첫 행·열이 1), `a1_range`는 표의 시작 셀을 기준으로 환산한 시트 셀이다. 여러 쪽에 걸친 표는 조각(fragment)이 맡은 행이 그 쪽에 있는 셀만 일치한다. 큰 표는 셀 계층의 조회 한도 아래로 나누어 읽고, 저장소가 건수 한도로 자른 범위나 결과 크기·셀 길이 한도로 거부한 범위는 쪼개어 모든 부분을 온전히 읽을 때까지 반복하므로 크기가 판정을 바꾸거나 평가를 멈추게 하지 않는다. 가장 작은 단위(셀 하나)조차 저장소가 돌려주지 못하면 그 근거는 판정하지 않고(적중도 미적중도 아님) 해당 사례를 `unreadable_cases`에 판정하지 못한 근거 수와 함께 남긴다. 그 사례의 `overall` 점수는 하한으로 유지하고, 평가기의 조회 실패가 검색 방식의 차이로 보이지 않도록 `comparison`에서는 어느 방식에서든 판정하지 못한 사례를 뺀다.
- 위치만 맞은 것(`located_hit_rate`, `located_mrr`: "표를 찾았다")과 근거까지 맞은 것(`hit_rate`, `mrr`)을 따로 센다.
- 이전 평가 스크립트의 사례 파일(`page`, `row`, `column`, `contains_line`)은 고치지 않고 그대로 쓴다.

```sh
uv run --locked --env-file .env python -m scripts.evaluate cases.json \
  --context context.json --objects-root ./data/objects --base-instructions ./base-instructions.md \
  --top-k 5 --channels all --rerank off --output result.json
```

- 저장소는 운영과 같은 조립(`INDEXER_DATABASE_URL`, 선택 `INDEXER_QDRANT_URL`)을 쓰고, 검색은 질문 실행과 같은 `search` 도구 실행기를 거친다. 접근 검사와 제공 전 판별을 통과해 사용자가 받는 결과만 채점하므로, 접근할 수 없는 문서나 판별 전 내용은 결과에도 지표에도 나오지 않는다. 평가는 질문·실행 기록을 DB에 남기지 않는다.
- `--context`는 요청자의 `RequestContext` JSON이다(웹이 보내는 것과 같은 형식). 이 요청자가 읽을 수 있는 문서가 평가 대상이다.
- 시작할 때 읽기 스냅샷을 한 번 만들고(문서별 게시 세대 고정) 모든 질의·비교가 그 스냅샷을 쓴다. 평가 중 스냅샷이나, 요청자가 읽을 수 있는 스냅샷 문서(삭제·승인·범위 변경)가 바뀌면 중단한다. 접근 권한을 고정하지는 않고 변경을 감지한다.
- 비교: `--channels lexical|hybrid|all`(어휘만 / 어휘+벡터 / 둘 다)과 `--rerank off|on|both`. 임베딩 모델은 `--embedding-model`(반복 가능)로 고른다. 결과에는 두 가지 지표를 구분해 남긴다. `variants[].overall`은 **전체 사례** 기준으로 각 방식이 실제로 낸 결과(약한 검색으로 되돌아간 사례 포함)의 운영 성능이고, `comparison`은 모든 방식이 요청대로 실행된 **같은 사례 집합**에서 방식별 지표를 나란히 둔 것이다. 방식 간 우열은 `comparison`으로만 판단한다.
- 사례마다 요청한 방식과 실제 완료된 채널·재순위를 대조해 `execution`을 `completed`(모두 실행) / `not_applicable`(적용할 대상 없음: 벡터 공간에 색인된 문서 없음, 재순위할 후보 없음) / `partial`(일부 대상만 실행: 한 벡터 공간만 성공, 채널 일부 실패) / `failed`(요청한 채널·공간·재순위가 실행되지 않음)로 분류한다. `completed`·`not_applicable`이면서 판정하지 못한 근거가 없는 사례만 `comparison`에 들어가고 나머지는 `comparison.excluded`에 방식별 상태·판정 불가 수와 함께 남는다. 호출 하나가 시간 초과나 의존 서비스 장애로 실패한 사례는 `failed`로 남고 평가는 계속된다. 어떤 사례도 `completed`가 아닌 방식은 중단한다.
- 판별이 끝나지 않은 문서가 있어 일부만 제공된 질의(`partial`)는 받은 그대로 채점하고, 결과의 `outcomes`에 센다. 판별되지 않은 내용의 판별 요청이 발생할 수 있어 모델 호출 비용이 든다. 벡터·재순위 비교는 선택한 모델 서비스에 질의를 보낸다.

결과 JSON에는 비교에 필요한 것만 남긴다: 스냅샷과 문서별 게시 세대, 요청 문맥, 임베딩 공간, 비교별 사용 채널과 실제 호출된 모델(이름·버전), 사례 목록 파일의 지문. 질의·발췌·셀 텍스트는 넣지 않고 반환한 문서·요소 ID와 순위만 있다.

Hit@k(`hit_rate`)는 상위 k개 중 정답 근거를 하나라도 찾은 질의의 비율, `recall`은 지정한 근거 중 찾아낸 비율, `located_hit_rate`·`located_mrr`은 같은 지표를 위치 기준으로 센 것, `mrr`은 첫 정답 근거 순위의 역수 평균, `p50_ms`·`p95_ms`는 검색 호출(접근·판별 포함) 응답 시간이다. `group`별 집계는 `by_group`에 있다. 두 실행을 비교할 때는 `snapshot.documents`(문서별 게시 세대), 요청 문맥과 `cases_fingerprint`가 같은지 먼저 확인한다. 같은 스냅샷에서 두 번 실행하면 응답 시간을 뺀 지표가 같다.
