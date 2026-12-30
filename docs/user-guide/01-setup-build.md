# 설정·실행·운영

[빠른 시작](../../README.md) · [웹 사용법](02-web-usage.md) · [연동](03-integration.md) · [저장 구조](../implementation/03-storage-operations.md)

## 구성

한 이미지에서 세 프로세스를 실행하고 PostgreSQL을 함께 사용한다.

| 프로세스 | 시작 시 동작 | 역할 |
|---|---|---|
| API (`pipeline` 서비스, `make run`) | 마이그레이션 적용 | 웹 화면과 API 제공. 업로드는 등록만 하고 처리하지 않는다. |
| `ingest-worker` | 마이그레이션 적용 | `inspect`, `extract`, `publish`, `delete_document` 작업 실행 |
| `run-worker` | 마이그레이션 적용 | 질문 실행(run) 처리 |

운영 Compose에는 [문서 변환기](#문서-변환기) 서비스가 하나 더 있으며 데이터베이스와 객체 디렉터리를 쓰지 않는다.

문서, 작업, 질문 실행, 보안 판별과 모델 등록은 PostgreSQL에 저장한다. 업로드 원본과 처리 산출물은 객체 디렉터리에, 설정 화면에서 입력한 인증 정보는 secrets 디렉터리에 파일로 저장한다. Qdrant는 선택 사항이며 없으면 키워드(lexical) 검색만 사용한다. 세 프로세스는 같은 데이터베이스, 객체 디렉터리, secrets 디렉터리, 보안 판별 기본 지침을 사용해야 한다.

모델 공급자·모델·인증 정보는 환경 변수가 아니라 실행 후 **설정** 화면(모델 등록)에서 관리한다. 이전 PoC의 `PARSER_*`, `EMBEDDING_*`, `LLM_*`, `RERANKER_PROVIDER`, `ALLOW_EXTERNAL_PROCESSING`, `LLM_CONTEXT_TOKENS`, `QDRANT_URL`, `QDRANT_API_KEY`는 읽지 않는다.

## 요구 사항

- 개발: Python 3.12, uv, Node.js 22.12 이상과 npm, Docker Compose v2(개발용 PostgreSQL)
- 운영: Docker Engine과 Docker Compose v2, HTTPS를 종료하고 요청 문맥을 넣는 앞단 프록시([요청 문맥과 앞단 프록시](#요청-문맥과-앞단-프록시))
- DOC·XLS·PPT 업로드에는 [문서 변환기](#문서-변환기)가 필요하다.

## 문서 변환기

구형 Office 파일(DOC·XLS·PPT)은 LibreOffice로 DOCX·XLSX·PPTX로 바꿔 읽는다. 업로드 파일을 LibreOffice로 여는 곳은 변환기(`converter` 서비스, 이미지 타깃 `converter`) 하나이며, 워커와 API 프로세스에서는 실행하지 않는다.

- 운영: `docker compose -f docker-compose.prod.yml up`에 함께 올라온다. 네트워크·데이터 볼륨·비밀값이 없고 파일 시스템은 읽기 전용이며, 공유 볼륨의 Unix 소켓(`INDEXER_CONVERTER_URL`)으로만 요청을 받는다. 변환기와 다른 서비스는 같은 사용자(`INDEXER_UID`/`INDEXER_GID`)로 실행한다.
- 개발: `make dev-converter`로 `127.0.0.1:8787`에 띄우고 `.env`에 `INDEXER_CONVERTER_URL=http://127.0.0.1:8787`를 넣는다. 운영처럼 변환기에는 네트워크가 없고, 호스트의 워커는 포트를 소켓으로 넘기기만 하는 중계 컨테이너를 거친다. Ctrl-C로 둘 다 종료한다. 변환기를 네트워크가 있는 상태로 실행하지 않는다(LibreOffice는 설정과 무관하게 문서의 링크 그림을 요청한다).
- 라이선스와 크기: 이미지는 `python:3.12-slim-bookworm`에 Debian의 LibreOffice(writer·calc·impress, MPL-2.0)와 Noto CJK 글꼴(SIL OFL 1.1)을 설치한 것이며 약 1.0GB(arm64 빌드 기준)다. 별도 프로세스로만 호출하고 코드에 링크하지 않는다.
- 버전: 이미지를 다시 빌드해 LibreOffice 버전이나 변환 옵션이 바뀌면 `parsing/office_converter.py`의 `CONVERSION_REVISION`을 올린다. 이미 게시한 문서의 근거 그림은 게시할 때 읽은 변환본을 그대로 사용한다.
- 설정: `CONVERTER_TIMEOUT_SECONDS`(파일 하나의 변환 시간, 기본 180), `CONVERTER_MEMORY_LIMIT`(기본 2g), `CONVERTER_TMP_SIZE`(임시 공간, 기본 1g). 변환은 한 번에 하나씩 실행한다. 워커가 순서를 기다리는 시간은 `INDEXER_CONVERTER_WAIT_SECONDS`(기본 900)다.
- 실패: 손상된 파일은 `INVALID_DOCUMENT`, 시간 초과는 `CONVERSION_TIMEOUT`, 변환기에 연결할 수 없으면 재시도 후 `CONVERTER_UNAVAILABLE`로 그 문서만 실패한다. 원인을 해결한 뒤 문서에서 다시 시도한다. 암호가 걸린 파일은 업로드에서 거절한다.

## 개발 환경

1. 의존성을 설치하고 `.env`를 만든다. `.env`는 없을 때만 `.env.example`에서 복사된다.

   ```sh
   make setup
   ```

2. 개발용 PostgreSQL을 시작한다. `127.0.0.1:5432`에서 `postgresql://indexer:indexer-dev@127.0.0.1:5432/indexer`로 접속한다(`POSTGRES_PASSWORD`, `POSTGRES_PORT`로 변경 가능). Qdrant가 필요하면 `docker compose -f docker-compose.dev.yml --profile qdrant up -d`로 함께 시작한다(`127.0.0.1:6333`).

   ```sh
   make dev-db
   ```

3. `.env`는 예제 값 그대로 개발 DB와 함께 동작한다. 확인할 값:

   - `INDEXER_DATABASE_URL`: 개발 DB 주소(`postgresql://indexer:indexer-dev@127.0.0.1:5432/indexer`). `POSTGRES_PASSWORD`나 `POSTGRES_PORT`를 바꿨으면 맞춘다.
   - `INDEXER_DEV_ACTOR`: 앞단 프록시가 없는 개발 환경에서 요청 문맥을 대신하는 JSON. env 파일이 큰따옴표를 지우지 않도록 **작은따옴표로 감싼다**(예제 값 참고). 비우면 웹이 "요청 문맥을 확인하는 중"에서 멈추고, 따옴표 없이 넣으면 API가 시작하지 않는다.
   - `INDEXER_DEV_AUTH=1`, `INDEXER_BASE_INSTRUCTIONS_FILE`, `INGEST_*`는 예제 값을 그대로 쓸 수 있다.
   - Qdrant를 쓰면 `INDEXER_QDRANT_URL=http://127.0.0.1:6333`. 개발용 Compose의 `QDRANT__SERVICE__API_KEY`는 설정하지 않는다(인증 Qdrant는 지원하지 않는다).

4. 웹을 빌드하고 API를 실행한다. 기본 주소는 `127.0.0.1:8000`이며 `make run HOST=... PORT=...`로 바꾼다. 다른 env 파일은 `ENV_FILE=...`로 지정한다(모든 make 대상 공통).

   ```sh
   make build
   make run
   ```

5. 다른 터미널에서 워커를 실행한다. 워커는 `.env`의 같은 값(`INDEXER_DATABASE_URL`, `INDEXER_OBJECTS_DIR`, `INDEXER_SECRETS_DIR`, `INDEXER_QDRANT_URL`)을 사용하고, `ingest-worker`는 `INDEXER_BASE_INSTRUCTIONS_FILE`도 읽는다.

   ```sh
   make ingest-worker
   make run-worker
   ```

6. 웹 화면을 수정할 때는 `make web-dev`로 Vite 개발 서버(`127.0.0.1:5173`)를 실행한다. `/v1`과 `/health`를 `127.0.0.1:8000`으로 전달한다.

[웹 화면](http://127.0.0.1:8000/)을 열면 `INDEXER_ACCESS_KEY`가 비어 있을 때 loopback 접속은 자동으로 로그인한다. 처음에는 **설정**에서 모델을 등록한다([첫 모델 설정](#7-첫-모델-설정)). 검사는 `make check`로 실행한다.

로컬 로그는 각 프로세스를 실행한 터미널의 표준 오류에 나온다. API, `ingest-worker`, `run-worker` 모두 한 줄에 JSON 하나를 쓴다. `time`, `level`, `logger`, 고정 문구인 `message`, 상관 식별자(`request_id`, `run_id`, `document_id`, `job_id`), 값이 담긴 `fields`로 이루어진다. 처리 중 예외가 난 기록에는 `exception`(타입), 예외가 오류 코드를 가진 경우의 `error_code`, `stack`(파일:줄 함수), 원인이 된 예외의 `causes`가 붙고, 예외 메시지는 남기지 않는다. 문서 처리 기록은 `make ingest-worker` 터미널에서 본다. 작업(`inspect`, `extract`, `publish`)마다 `job started`와 결과 요약(`fields.result`: 원본 단위 수, 승인 상태, 요소 수, 세대 등)이 붙은 `job finished`가 찍힌다. 큰 엑셀 시트의 스트리밍 판별과 데이터셋 적재 진행도 함께 찍힌다. 실패·재시도는 `WARNING` 줄의 `fields`에 `reason`·`error_code`·`error_message`가 찍힌다. 질문 실행은 `make run-worker` 터미널에 `run started`·`run ended`(`fields.status`)로 찍힌다. API 터미널에는 `run queued`가 찍힌다. 질문이 계속 '대기 중'이면 `run-worker`가 실행 중인지 확인한다. 화면도 15초가 지나면 같은 안내를 보여 준다. 문서 본문, 질문, 답변은 로그에 남기지 않는다. 파일로 남기려면 `make ingest-worker 2>&1 | tee -a data/ingest-worker.log`처럼 실행한다. 지난 실패는 데이터베이스에서도 확인한다.

```sh
docker compose -f docker-compose.dev.yml exec postgres psql -U indexer -d indexer \
  -c "select job_kind, status, error->>'code', error->>'message', updated_at from jobs.jobs where status in ('failed','retry_wait') order by updated_at desc limit 20"
```

`INDEXER_DATABASE_URL`을 비우면 API가 메모리 저장소로 실행된다. 재시작하면 모두 사라지고, 워커는 시작을 거부하므로 업로드한 문서는 처리되지 않는다. 질문 실행은 API가 직접 처리한다. 화면 개발용으로만 사용한다.

## 운영 배포

`docker-compose.prod.yml`은 `postgres`, `pipeline`(API), `ingest-worker`, `run-worker`를 실행한다. Qdrant와 앞단 프록시는 포함하지 않는다.

### 1. 상태 디렉터리

`INDEXER_STATE_DIR`(기본 `./data/production`)에 `pipeline/`, `postgres/`, `secrets/`를 미리 만든다. Compose는 이 경로를 만들지 않으며(`create_host_path: false`) 없으면 시작하지 않는다. `pipeline/`과 `secrets/`는 `INDEXER_UID:INDEXER_GID`(기본 1000:1000)가 소유하고 쓸 수 있어야 한다. `postgres/`는 PostgreSQL 컨테이너가 사용한다.

```sh
STATE=/srv/document-indexer   # .env.production의 INDEXER_STATE_DIR와 같은 값
sudo install -d -m 700 -o 1000 -g 1000 "$STATE/pipeline" "$STATE/secrets"
sudo install -d -m 700 "$STATE/postgres"
```

| 호스트 경로 | 컨테이너 경로 | 내용 |
|---|---|---|
| `pipeline/` | `/data` (`DATA_DIR`) | `objects/`(원본·처리 산출물), `auth.sqlite3`(사용한 iframe 코드), `staging/` |
| `secrets/` | `/secrets` | 설정 화면에서 입력한 인증 정보 파일 |
| `postgres/` | PostgreSQL 데이터 | 문서, 작업, 질문 실행, 보안 판별, 모델 등록, 키워드 색인 |

### 2. `.env.production`

```sh
cp .env.production.example .env.production
chmod 600 .env.production
```

| 변수 | 의미 |
|---|---|
| `PUBLIC_ORIGIN` | 필수. 브라우저가 접속하는 HTTPS 출처(스킴과 호스트, 경로 제외). 상태를 바꾸는 요청의 `Origin`과 비교한다. |
| `PUBLIC_BASE_PATH` | 하위 경로로 제공할 때 브라우저 기준 경로. 예: `https://host/ai/labs/project/app/` → `PUBLIC_ORIGIN=https://host`, `PUBLIC_BASE_PATH=/ai/labs/project/app`. 앱은 이 경로, 프록시가 앞부분을 떼어 낸 경로(`/project/app/...`), 접두사 없는 경로를 모두 받는다. |
| `INDEXER_ACCESS_KEY` | 필수. 웹 로그인에 쓰는 공유 접근 키. 예: `openssl rand -base64 32` |
| `POSTGRES_PASSWORD` | 필수. 데이터베이스 비밀번호. 접속 URL에 그대로 들어가므로 `@ : / ? #` 등이 없는 값을 쓴다(예: `openssl rand -hex 32`). `postgres/`가 비어 있을 때 처음 한 번 적용되며 이후 바꿔도 DB 비밀번호는 바뀌지 않는다. |
| `INDEXER_BASE_INSTRUCTIONS` | 필수. 보안 판별 기본 지침 파일의 호스트 경로(기본 예시 `./config/security-base-instructions.md`) |
| `INGEST_QUALITY_FAILURE`, `INGEST_MAX_MISSING_UNIT_RATIO`, `INGEST_MAX_FAILED_REGION_RATIO` | 필수. 품질 기준([품질 기준](#품질-기준)). 제품 기본값이 없으므로 비워 두면 `config -q`가 실패한다. |
| `INDEXER_QDRANT_URL` | 선택. Qdrant 주소. 비우면 키워드 검색만 사용한다. 같은 호스트의 Qdrant는 `http://host.docker.internal:6333`. API 키 인증은 지원하지 않는다. |
| `INDEXER_RUN_WAIT_SECONDS` | `POST /v1/runs`의 `wait=true` 대기와 SSE 연결 한 번의 최대 초(기본 120) |
| `ALLOWED_FRAME_ANCESTORS`, `EMBED_SIGNING_SECRET` | 다른 출처의 iframe 삽입에만 사용([연동](03-integration.md)) |
| `INDEXER_UID`, `INDEXER_GID` | 앱 컨테이너 사용자. 상태 디렉터리 소유자와 맞춘다. |
| `INDEXER_STATE_DIR` | 상태 디렉터리(기본 `./data/production`) |
| `APP_BIND_ADDRESS`, `APP_PORT` | API 공개 주소(기본 `127.0.0.1:8000`). 앞단 프록시만 접근할 수 있는 주소로 둔다. |
| `INDEXER_ENV_FILE` | 컨테이너에 넣을 env 파일(기본 `.env.production`). 다른 파일 이름을 쓰면 `--env-file`과 이 값을 같게 한다. |
| `PIPELINE_STOP_GRACE_PERIOD`, `INGEST_STOP_GRACE_PERIOD`, `RUN_STOP_GRACE_PERIOD` | 종료 시 대기 시간(기본 `1m`, `16m`, `2m`). 이 시간 뒤에는 강제 종료된다. |

`env:` 인증 정보 참조([첫 모델 설정](#7-첫-모델-설정))에 쓸 환경 변수도 이 파일에 넣으면 세 프로세스에 전달된다. Compose는 `pipeline`에 `INDEXER_DEV_AUTH=0`과 빈 `INDEXER_DEV_ACTOR`를 강제하고, 컨테이너 안의 `DATA_DIR`, `INDEXER_DATABASE_URL`, `INDEXER_OBJECTS_DIR`, `INDEXER_SECRETS_DIR`, `INDEXER_BASE_INSTRUCTIONS_FILE`, `WEB_DIR`은 직접 지정한다.

### 3. 보안 판별 기본 지침

예시에서 시작해 기관의 보안 정책에 맞게 고친다. 파일은 `pipeline`과 `ingest-worker`에 읽기 전용으로 연결되므로(`run-worker`는 판별하지 않아 읽지 않는다) `INDEXER_UID`가 읽을 수 있어야 한다.

```sh
install -d config
cp deploy/security-base-instructions.example.md config/security-base-instructions.md
chmod 644 config/security-base-instructions.md
```

지침에는 분류 기준만 쓴다. 응답 JSON 형식은 코드가 덧붙인다. 파일 내용의 해시가 판별 기준의 버전이며 각 판별 결과에 기록된다. 내용을 바꾸면 새 기준 버전이 되고 이후 판별에 적용된다. 기존 판별은 다시 실행하지 않으므로 필요하면 문서를 재처리한다. 파일은 시작할 때 읽으므로 바꾼 뒤에는 두 서비스를 다시 시작한다. 설정 화면의 **추가 판별 지침**은 이 기본 지침 뒤에 덧붙는다.

### 4. 앞단 프록시

API는 모든 요청의 요청 문맥을 앞단이 넣는다고 가정하고 그 값을 그대로 신뢰한다. 현재 배포에는 이 프록시가 포함되어 있지 않다(계획 D-01 미결). 운영 전에 [요청 문맥과 앞단 프록시](#요청-문맥과-앞단-프록시)를 충족하는 프록시를 준비한다. 프록시 없이 API를 사용자에게 공개하지 않는다.

### 5. 검증과 시작

```sh
docker compose --env-file .env.production -f docker-compose.prod.yml config -q
docker compose --env-file .env.production -f docker-compose.prod.yml up -d --build --wait
```

`config -q`는 필수 값이 비어 있으면 실패한다. `--wait`는 PostgreSQL과 API의 healthcheck가 통과할 때까지 기다린다. 워커에는 healthcheck가 없다.

### 6. 확인

```sh
docker compose --env-file .env.production -f docker-compose.prod.yml ps
docker compose --env-file .env.production -f docker-compose.prod.yml logs --tail=100 pipeline ingest-worker run-worker
curl -fsS http://127.0.0.1:8000/health
```

네 서비스가 모두 실행 중이어야 한다. `/health`는 `{"status":"ok","stores":"postgres"}`를 반환해야 한다. 워커가 재시작을 반복하면 로그에서 데이터베이스 연결, 기본 지침 경로, 품질 기준 값을 확인한다. 이후 앞단 프록시의 공개 주소로 접속해 접근 키로 로그인한다.

### 7. 첫 모델 설정

시작 직후에는 등록된 모델이 없다. **설정** 화면에서 다음 순서로 등록한다. 설정 화면은 로그인 세션에서만 열린다(iframe 토큰 불가). 저장·검증 요청도 다른 요청처럼 앞단이 넣은 요청 문맥이 있어야 하며, 변경자는 그 문맥의 요청자로 기록된다.

1. **모델 관리 → API 연결**: 모델을 호출할 API의 주소와 인증 정보를 등록한다. **+ 연결 추가**로 연결 이름(예: 사내 AI Hub, Upstage), API 유형, API 주소, 데이터 처리 위치(기본값 외부, 필요 시 내부), 인증 정보를 입력하고 등록한다. 연결 ID는 연결 이름(한글이면 API 주소의 호스트)에서 자동으로 만들어지며 **고급 설정**에서 바꿀 수 있고, 등록 후에는 고정된다. 목록에서 연결을 펼치면 연결 정보, 분류별 등록 모델, 연결 수정·비활성화·삭제가 나온다. 접속 확인은 연결이 아니라 모델마다 **모델 검증**으로 한다.
2. **모델 관리 → 모델 목록**: 언어 모델(LLM), 임베딩, 문서 분석(Upstage Document Parse, PaddleOCR-VL), 재순위 분류마다 있는 **추가** 버튼으로 등록한다. 등록 창은 그 분류를 지원하는 API 연결만 보여 주고, 분류에 맞는 입력 항목만 받는다. API 연결을 펼친 화면의 분류별 **+ 추가**도 같은 창을 그 연결이 선택된 상태로 연다. 창에서는 API 연결과 API 모델 이름(임베딩은 벡터 차원도)만 입력하면 된다. 임베딩은 기본적으로 문서 색인과 질문 검색에 같은 모델을 쓰고, 질의용 모델이 따로 있는 경우(예: Upstage Solar의 `solar-embedding-1-large-passage`/`solar-embedding-1-large-query`, OpenAI 호환 API 유형으로 `https://api.upstage.ai/v1`에 연결)에만 **고급 설정**의 질의용 모델 이름을 채운다. 표시 이름과 모델 ID는 비워 두면 API 모델 이름에서 만들어지고, 선택 설정(배치 크기, 문서 분석 모드·옵션·제한 시간 등)과 모델 ID는 **고급 설정**에 있다. 등록한 뒤 모델 행을 펼쳐 **모델 검증**을 실행한다. OpenAI 호환 API는 설정과 함께 API 접속(`GET /models`)까지 확인해 "연결 확인됨"이 되고, Upstage·PaddleOCR-VL·Cohere는 문서나 질의를 보내지 않고는 시험할 수 없어 설정만 확인한 "설정 확인됨"이 된다(실제 접속은 첫 호출 때 확인된다).
3. **문서 처리 / 검색 및 답변 / 보안 판별**: 기능별 기본 모델과 대체 모델을 지정한 뒤 저장한다. 대체 모델은 우선순위 변경 및 개별 제거가 가능하다. 임베딩은 대체 모델을 사용하지 않는다. 기본 모델을 해제하려면 '지정 안 함'을 선택하고 저장한다. 기본 모델이 없는 작업은 사용자가 명시적으로 모델을 고르지 않는 한 모델을 쓰지 않는다.

| 공급자 종류 | 모델 유형 | 모델 설정 키 | 호출 |
|---|---|---|---|
| `openai_compatible` | `llm` | `context_tokens`(정수, 모델의 컨텍스트 길이. 보안 판별이 호출 크기를 나눌 때 씀), `reasoning_effort`(추론 수준 문자열), `temperature`(숫자), `max_output_tokens`(정수) | `{주소}/chat/completions` |
| `openai_compatible` | `embedding` | `document_model`, `query_model`, `dimension_count`(필수), `max_input_bytes`, `batch_size` | `{주소}/embeddings` |
| `upstage`, `paddle_vl` | `document_parser` | `mode`, `options`, `sync_timeout` ([문서 분석 모델 설정](../implementation/05-processing-settings.md)) | 각 모델 API |
| `cohere` | `reranker` | 없음 | `{주소}/rerank` |

LLM의 `reasoning_effort`와 `temperature`는 값을 넣은 경우에만 요청에 실린다. 추론 모델(예: GPT 추론 계열)은 `temperature`를 1만 받는 경우가 많다. 추론 수준이 `none`이 아니면 0을 넣지 않는다. `max_output_tokens`를 비워 두면, 모델이 더 큰 `max_tokens`를 거부하면서 알려 준 상한으로 한 번 다시 보내고, 그 상한을 프로세스가 기억한다. 공급자가 호출을 거부하면 실행 작업자 로그에 오류 코드와 HTTP 상태가 찍힌다. 공급자의 사유 문구는 질문이나 문서 내용을 인용할 수 있어 오류와 로그 어디에도 남기지 않는다. 오류에는 HTTP 상태와 시스템이 분류한 원인(`details.reason`)만 담기며, 자세한 사유는 공급자나 모델 프록시의 로그에서 확인한다. 요청의 입력이나 파라미터를 거부한 경우(HTTP 400·413·422)는 `INVALID_REQUEST`, 인증 정보·접속 주소·모델 이름 같은 연결·모델 설정 때문인 경우(401·403·404 등)는 `MODEL_UNAVAILABLE`, 일시적인 공급자 장애(408·409·429·5xx, 읽을 수 없는 응답)는 `DEPENDENCY_UNAVAILABLE`이다.

`upstage`와 `cohere`는 인증 정보가 필요하고 `openai_compatible`과 `paddle_vl`은 선택이다. 연결 검증은 `openai_compatible`만 `{주소}/models`를 실제로 호출하고 나머지는 설정 형식만 확인한다.

설정 화면에 입력한 인증 정보는 secrets 디렉터리에 파일로 저장되고 연결에는 `file:<이름>` 참조만 남는다. 화면과 응답에 다시 표시하지 않는다. 환경 변수를 쓰려면 연결을 처음 만들 때 API(`PUT /v1/model-providers/{provider_id}`)에 `credential_ref: "env:<변수 이름>"`을 넣는다. 이 변수는 세 프로세스 모두에 있어야 한다.

| 작업 유형 | 모델 유형 | 없을 때 |
|---|---|---|
| `security_assessment` | `llm` | 모든 보안 판별이 실패하고 문서는 **승인 대기**로 남는다. 승인 권한자가 보안 승인 화면에서 결정하기 전에는 검색되지 않는다. |
| `layout_analysis` | `document_parser` | PDF 텍스트 층의 글자만 사용한다. 그림·스캔 쪽은 읽지 않은 범위로 남기고 경고를 표시한다. |
| `embedding` | `embedding` | 키워드 검색만 사용한다. Qdrant(`INDEXER_QDRANT_URL`)가 있어야 사용된다. |
| `reranking` | `reranker` | 재순위를 생략한다. |
| `agent_reasoning` | `llm` | 질문 실행이 실패한다. |
| `answer_generation` | `llm` | 답변을 만들지 못한다. |
| `document_summarization` | `llm` | 문서 개요·구역 요약을 만들지 않는다. 요약·비교 질문은 문서의 최상위 목차를 진입점으로 쓴다. 설정 화면의 **임베딩 및 색인**에 있다. |

다른 작업 유형(`query_rewrite`, `ocr`, `table_recognition` 등)은 계약에 남아 있지만 현재 처리 경로에서 독립 호출하지 않으므로 Web 설정 및 사용자 모델 선택에 표시하지 않는다. 기존에 저장한 설정값은 자동 삭제하지 않는다. `external_transfer: denied`인 문서나 요청에는 데이터 위치가 `local`인 모델만 사용된다.

## 요청 문맥과 앞단 프록시

API의 업무 요청은 모두 요청 문맥(`RequestContext`)을 받는다. 웹은 문맥을 만들지 않는다. 운영에서는 사용자를 인증한 신뢰된 앞단이 문맥을 넣는다.

```json
{
  "actor": {"actor_type": "user", "user_id": "u-123", "role": "user"},
  "access_scope": {"collection_ids": ["default"], "scope_version": "v1"},
  "data_policy": {"external_transfer": "allowed", "policy_version": "v1"}
}
```

- `actor.role`: `admin`, `manager`, `user`. `admin`과 `manager`는 승인과 다른 사용자 문서 접근 권한을 갖고, `user`는 업로드와 검색만 한다.
- `access_scope`: 접근할 수 있는 `collection_ids`(또는 `document_ids`, `access_tags`)와 `scope_version`. 하나 이상의 조건이 필요하다.
- `data_policy.external_transfer`: `allowed` 또는 `denied`. `denied`면 데이터 위치가 `external`인 모델로 내용을 보내지 않는다.

프록시가 지켜야 할 것:

1. 요청 형식에 맞는 한 곳에만 문맥을 넣는다. JSON 본문 요청은 본문의 `context` 필드, multipart 요청(업로드)은 `context` 파트(JSON 텍스트), 본문 없는 요청(GET, SSE, DELETE)은 JSON을 Base64로 인코딩한 `X-Request-Context` 헤더. 본문과 헤더를 함께 보내거나 쿼리 문자열로 보내면 거부된다.
2. 클라이언트가 보낸 `context` 필드·파트와 `X-Request-Context` 헤더는 제거하거나 덮어쓴다. 문맥이 역할을 정하므로 클라이언트 값을 통과시키면 누구나 `admin`이 될 수 있다.
3. 본문을 바꾸면 `Content-Length`를 다시 계산한다. 업로드는 `Content-Length`가 있어야 하며 200 MiB까지 받는다.
4. 브라우저의 `Origin`과 쿠키, `X-CSRF-Token`, `Authorization` 헤더를 그대로 전달하고, SSE(`/events`) 응답을 버퍼링하지 않는다.
5. HTTPS를 종료하고 API(`APP_BIND_ADDRESS:APP_PORT`)에는 프록시만 접근하게 한다.

문맥과 별개로 API는 로그인 세션 또는 iframe 토큰을 요구한다. 로그인은 `INDEXER_ACCESS_KEY` 하나를 공유하며 사용자 신원과 역할은 문맥에서 온다. 운영 Compose는 개발용 문맥(`INDEXER_DEV_ACTOR`)을 쓰지 않으며, `INDEXER_DEV_AUTH`가 꺼진 상태에서 `INDEXER_DEV_ACTOR`가 있으면 API가 시작하지 않는다.

## 운영

### 시작과 종료

세 프로세스는 시작할 때마다 대기 중인 마이그레이션을 적용한다. 마이그레이션은 앞으로만 적용되고 PostgreSQL advisory lock으로 한 번에 하나씩 실행된다. 이미 적용된 마이그레이션 파일이 바뀌면 시작에 실패한다. 되돌리는 마이그레이션은 없다. 첫 릴리즈 전에는 기준 스키마를 직접 고치므로, 이미 배포한 DB에는 저장소 밖에서 제공하는 1회성 변경 스크립트를 적용한 뒤 시작한다.

워커는 SIGTERM을 받으면 진행 중인 처리를 마친 뒤 종료한다. 대기 시간(`*_STOP_GRACE_PERIOD`)을 넘겨 강제 종료된 문서 작업은 임대(10분)가 만료된 뒤 다시 실행되고, 중단된 질문 실행은 다음 `run-worker`가 이어받는다.

### 상태와 로그

`/health`는 API 프로세스가 응답하는지와 저장소 종류(`postgres` 또는 `memory`)만 알려 준다. 데이터베이스 연결, 워커, 모델 연결은 확인하지 않는다. `docker compose ... ps`로 네 서비스의 상태를, `docker compose ... logs -f pipeline ingest-worker run-worker`로 로그를 확인한다. API 응답의 `X-Request-ID`는 같은 요청의 로그 `request_id`와 같다.

### 업그레이드

```sh
git pull
docker compose --env-file .env.production -f docker-compose.prod.yml config -q
docker compose --env-file .env.production -f docker-compose.prod.yml up -d --build --wait
```

마이그레이션은 재시작하면서 자동으로 적용된다. 되돌릴 수 없으므로 업그레이드 전에 백업한다. 이전 버전으로 돌아가려면 업그레이드 전 백업으로 복원한다.

첫 릴리즈 전에는 기준 스키마를 직접 고치므로, 스키마가 바뀐 업그레이드는 마이그레이션이 자동으로 적용되지 않아 새 버전이 시작하지 않는다. 이미 배포한 DB에는 저장소 밖에서 1회성 변경 스크립트를 제공받아, `up` 전에 앱 서비스를 멈추고 백업한 뒤 적용한다.

```sh
git pull
docker compose --env-file .env.production -f docker-compose.prod.yml stop pipeline ingest-worker run-worker
# 여기서 백업한다(아래 "백업"). postgres 서비스는 계속 실행한다.
docker compose --env-file .env.production -f docker-compose.prod.yml exec -T postgres psql -U indexer -d indexer < <제공받은 스크립트.sql>
docker compose --env-file .env.production -f docker-compose.prod.yml up -d --build --wait
```

스크립트는 직전 체크섬이 기록된 DB에만 적용하며, 그 밖에는 아무것도 바꾸지 않고 실패한다.

### 백업

PostgreSQL, `pipeline/`(특히 `objects/`), `secrets/`, Qdrant를 같은 시점으로 보존한다. 앱 서비스를 멈춘 상태에서 백업하면 서로 일치한다. `.env.production`과 기본 지침 파일도 별도로 보관한다. Compose의 `down -v`나 컨테이너 재생성은 백업이 아니다.

```sh
C="docker compose --env-file .env.production -f docker-compose.prod.yml"
$C stop pipeline ingest-worker run-worker
$C exec -T postgres pg_dump -U indexer -d indexer -Fc > indexer-$(date +%Y%m%d).dump
sudo tar -C "$STATE" -czf indexer-files-$(date +%Y%m%d).tgz pipeline secrets
$C start pipeline ingest-worker run-worker
```

Qdrant를 쓰면 같은 시점에 `rep_`로 시작하는 컬렉션의 스냅샷을 만든다. [Qdrant 스냅샷](https://qdrant.tech/documentation/concepts/snapshots/) 벡터는 PostgreSQL과 객체 없이 복원할 수 없다. 백업 파일에는 인증 정보와 문서 원본이 들어 있으므로 접근을 제한한다.

### 복원

1. `$C down`으로 멈추고 현재 상태 디렉터리를 다른 곳에 보존한다.
2. `pipeline/`, `secrets/`를 백업에서 풀고 소유자를 `INDEXER_UID:INDEXER_GID`로 맞춘다. 빈 `postgres/`를 만든다.
3. PostgreSQL만 시작해 덤프를 넣는다.

   ```sh
   $C up -d --wait postgres
   $C exec -T postgres pg_restore -U indexer -d indexer --no-owner < indexer-YYYYMMDD.dump
   ```

4. Qdrant를 쓰면 같은 시점의 스냅샷을 복원한다.
5. `$C up -d --wait`로 전체를 시작한다.

### 알려진 제한

- 앞단 프록시가 포함되어 있지 않다(D-01). 운영 전에 직접 준비해야 한다.
- 세션과 iframe 토큰의 서명 키는 API 프로세스마다 새로 만든다. API를 다시 시작하면 모든 사용자가 다시 로그인해야 하고, API를 여러 개 실행하면 세션을 공유하지 못한다.
- 설정 API는 로그인 세션과 요청 문맥만 확인하고 역할은 확인하지 않는다. 접근 키를 가진 사용자는 모델 설정을 바꿀 수 있다.
- 인증이 필요한 Qdrant는 지원하지 않는다.
- `/health`는 데이터베이스와 워커를 확인하지 않는다.
- 보안 판별 기본 지침과 환경 변수는 시작할 때 읽는다. 모델 등록 변경은 재시작 없이 적용된다.

## 품질 기준

`ingest-worker`는 첫 처리 결과를 게시하기 전에 품질 기준을 적용한다. 제품 기본값은 없으며 세 값을 모두 지정해야 한다.

| 값 | 의미 |
|---|---|
| `INGEST_MAX_MISSING_UNIT_RATIO` (0~1) | 원본 단위(쪽, 시트, 슬라이드 등) 중 내용을 하나도 추출하지 못한 단위의 비율 상한 |
| `INGEST_MAX_FAILED_REGION_RATIO` (0~1) | 제외되지 않은 영역 중 처리에 실패했거나 미뤄진 영역의 비율 상한 |
| `INGEST_QUALITY_FAILURE` | 기준을 넘었을 때 동작. `hold_for_review`: 게시하지 않고 **품질 검토 대기**로 둔다(재처리 가능). `publish_with_warnings`: 경고와 함께 게시한다. |

비율이 상한을 넘거나 추출한 내용이 전혀 없으면 기준을 통과하지 못한다. 재처리 결과가 통과하지 못하면 `hold_for_review`에서도 기존 게시본을 유지하고 새 결과는 게시하지 않는다. 개발 예제 값은 `hold_for_review`, 0.5, 0.5다.

## 워커 옵션

`make ingest-worker`, `make run-worker`와 운영 Compose가 옵션을 넣어 준다. 직접 실행할 때 사용한다.

| 옵션 | 대상 | 의미 |
|---|---|---|
| `--objects-root DIR` | 둘 다, 필수 | 객체 디렉터리. API의 `INDEXER_OBJECTS_DIR`(기본 `DATA_DIR/objects`)와 같아야 한다. |
| `--base-instructions FILE` | `ingest-worker`, 필수 | 보안 판별 기본 지침 |
| `--secrets-dir DIR` | 둘 다 | 인증 정보 파일 디렉터리. API의 `INDEXER_SECRETS_DIR`(기본 `DATA_DIR/secrets`)와 같아야 한다. 없으면 `file:` 참조를 읽지 못한다. |
| `--qdrant-url URL` | 둘 다 | 기본값 `INDEXER_QDRANT_URL`. 비우면 키워드 검색만 사용 |
| `--idle-seconds N` | 둘 다 | 할 일이 없을 때 대기 초(기본 1) |
| `--once` | 둘 다 | 대기열이 빌 때까지 실행하고 종료 |
| `--quality-failure`, `--max-missing-unit-ratio`, `--max-failed-region-ratio` | `ingest-worker`, 필수 | [품질 기준](#품질-기준) |
| `--queues` | `ingest-worker` | 실행할 작업 종류(기본 `inspect,extract,publish,delete_document`) |
| `--workers N` | `ingest-worker` | 한 프로세스에서 도는 작업 루프 수(기본 2). 모델 응답을 기다리는 추출이 다른 문서의 삭제·게시를 막지 않는다. |
| `--parser-timeout-seconds N` | `ingest-worker` | 모델 호출 한 번의 읽기 제한(기본: 모델의 `sync_timeout`) |
| `--layout-call-deadline-seconds N` | `ingest-worker` | 작업이 모델 호출 한 번을 기다리는 최대 시간(기본 600) |
| `--layout-range-pages N` | `ingest-worker` | 통째로 읽는 연속 쪽을 한 번에 보내는 최대 쪽 수(기본 10) |

두 워커 모두 환경 변수 `INDEXER_DATABASE_URL`이 필요하며 없으면 시작하지 않는다.

## 환경 변수

| 변수 | 읽는 곳 | 의미 |
|---|---|---|
| `DATA_DIR` | API | 데이터 디렉터리(기본 `data`). `auth.sqlite3`, `staging/`과 기본 `objects/`, `secrets/` |
| `INDEXER_DATABASE_URL` | API, 워커 | PostgreSQL 접속 URL. API는 비우면 메모리 저장소, 워커는 필수 |
| `INDEXER_OBJECTS_DIR` | API, `make` 워커 | 객체 디렉터리(기본 `DATA_DIR/objects`) |
| `INDEXER_SECRETS_DIR` | API, `make` 워커 | 인증 정보 파일 디렉터리(기본 `DATA_DIR/secrets`) |
| `INDEXER_BASE_INSTRUCTIONS_FILE` | API, `make ingest-worker` | 보안 판별 기본 지침. API에서는 선택이지만 없으면 추가 판별 지침을 저장할 수 없다. |
| `INDEXER_QDRANT_URL` | API, 워커 | Qdrant 주소. 메모리 저장소의 API는 이 값 대신 프로세스 내 Qdrant를 쓴다. |
| `INDEXER_INLINE_RUNS` | API | `1`이면 API가 질문 실행을 직접 처리한다. 메모리 저장소에서는 항상 켜진다. |
| `INDEXER_RUN_WAIT_SECONDS` | API | `wait=true` 대기와 SSE 연결 한 번의 최대 초(기본 120) |
| `INDEXER_DEV_AUTH` | API | `1`이면 loopback 요청에 개발용 로그인을 허용한다(접근 키가 없으면 자동 로그인). 운영 Compose는 `0` |
| `INDEXER_DEV_ACTOR` | API | 개발용 요청 문맥 JSON. `INDEXER_DEV_AUTH=1`일 때만 허용되며 문맥이 없는 loopback 요청에만 적용 |
| `INDEXER_ACCESS_KEY` | API | 로그인 접근 키 |
| `PUBLIC_ORIGIN`, `PUBLIC_BASE_PATH` | API | 공개 출처와 경로 접두사 |
| `ALLOWED_FRAME_ANCESTORS`, `EMBED_SIGNING_SECRET` | API | iframe 허용 출처(공백 구분)와 코드 서명 비밀 |
| `WEB_DIR` | API | 웹 빌드 경로(기본 `apps/web/dist`) |
| `INGEST_QUALITY_FAILURE`, `INGEST_MAX_MISSING_UNIT_RATIO`, `INGEST_MAX_FAILED_REGION_RATIO` | Makefile, 운영 Compose | `ingest-worker` 품질 옵션으로 전달 |
| `ENV_FILE`, `HOST`, `PORT` | Makefile | env 파일(기본 `.env`), `make run` 주소(기본 `127.0.0.1:8000`) |
| `POSTGRES_PASSWORD`, `POSTGRES_PORT`, `QDRANT_BIND_ADDRESS`, `QDRANT_HTTP_PORT` | 개발 Compose | 개발용 PostgreSQL 비밀번호(기본 `indexer-dev`)·포트(5432), Qdrant 주소(`127.0.0.1`)·포트(6333) |

운영 Compose 변수는 [`.env.production`](#2-envproduction) 표를 참고한다. [운영 Compose](../../docker-compose.prod.yml) · [개발 Compose](../../docker-compose.dev.yml) · [환경 변수 예제](../../.env.production.example)
