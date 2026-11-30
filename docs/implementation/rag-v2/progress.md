# 실무 문서 RAG 개발 진행 기록

기준 문서: `reports/01`·`02`(구조 방안·계약 정의), `reports/03-구현계획-*`(docs/rag-implementation-plan 브랜치). 작업 브랜치: `feat/stage0-foundation`(develop 기준).

## 단계 0

### F-00 즉시 수정 — 공급자 비밀값 저장 차단 (완료)
- 변경
  - `parsing/contracts.py`: `parser_config_snapshot`(저장용, `api_key` 제외), `restore_parser_config`(현재 설정에서 인증 정보 해석) 추가.
  - `ingestion_service._save_parser`: `parser_config.json`에 `api_key`를 저장하지 않음.
  - `apps/api/main.py`: `recreate_parser`가 현재 설정 → 파서 프로필 순으로 같은 공급자·주소의 키를 찾음. 예전 스냅샷의 키는 무시.
  - `scripts/scrub_parser_secrets.py`: 저장된 `parser_config.json`의 `api_key` 제거(기본은 건수 확인만, `--apply`로 적용, 권한 유지, 값 미출력).
- 테스트: `test_parser_profiles`(스냅샷에 키 없음·재처리 동작 유지), `test_parser_secret_scrub` 추가. 전체 629 통과, 1 건너뜀.
- 로컬 `data/` 확인 결과: 키가 남은 스냅샷 6건(미적용).
- 남은 일(운영): 로컬·운영 데이터에 `--apply` 실행, 노출된 공급자 키 교체 여부 결정.

### F-01 공통 계약 타입 — 1차 (공통 기반)
- 추가: `indexer/contract/`
  - `base.py`: `ContractModel`(Y·Y?·N 직렬화, 모르는 필드 무시), `CONTRACT_VERSION = 0.4.0`, 단일 해시 함수 `canonical_hash`(정규 JSON·NFC·정규화 버전 접두, `sha256:<hex>`).
  - `common.py`: 1.1 식별자 타입, 1.7 `Role`·`Permission`·역할→권한 단일 매핑, `Actor`·`AccessScope`·`DataPolicy`(제한 결합)·`RequestContext`·`access_fingerprint`.
  - `errors.py`: 1.8 `Error`·`ErrorCategory`·공통 코드, 10.5 범주별 HTTP 상태(413·409·502 예외 포함).
- 테스트: `test_contract_common`(권한 표, 검증, 직렬화, 해시·지문 안정성, 오류 상태), `test_module_dependencies`(계약 11.2 의존 방향; `contract`는 다른 모듈에 의존하지 않음). 전체 635 통과, 1 건너뜀.
- 다음: 계약 타입 대조 스크립트, 2·3·4장(문서 모델·수집·게시) 중 1-A·1-B에 필요한 타입, F-12 테스트 골격(PostgreSQL 고정 장치).

### F-01 공통 계약 타입 — 2차 (1-A·1-B 필요 타입)
- 추가: `contract/values.py`(1.2 참조·`EvidenceRef`, 1.3 원본 위치, 1.4 출처, 1.5 품질·완전성, 1.6 `TypedValue`, 1.9 페이지), `documents.py`(2.4), `ingestion.py`(3.1 처리 상태, 3.13 보안 판별·승인, 3.14 제어), `publication.py`(4.4 `ReadSnapshot`), `access.py`(4.9 `AccessFilter`·`DocumentStatusView`, 판정 로직 없음), `model_refs.py`(1.10 일부: `TaskType`·`ModelSelection`·`ModelRef`·`ModelUsage`), `placeholders.py`(범위 밖 참조: `ElementType`·`SourceUnitKind`·`EvidenceKind`·`RegionStatus`·`RouteId`·`CheckType`은 `str`, `CategorySegment`는 dict — 해당 절 구현 시 교체).
- 검증 규칙은 계약 본문에 명시된 것만 둠(예: `failed`면 `failure`/`error` 필수, 업로드 판별 `generation = null`, `complete`면 `reasons` 비움).
- `scripts/check_contract_types.py`: 계약 표와 코드 모델의 필드·필수 표기 대조. 33개 타입 차이 0건.
- 테스트: `test_contract_types` 12개 추가. 전체 647 통과, 1 건너뜀.
- 이후 처리할 점: 저장 기록 읽기용 열거 대체값(0.4, 예: `CoverageGapReason → unknown`) 미구현. `TypedValue.value`는 JSON에서 `value_type`으로 해석해야 함(구현 시 처리). 태그 정규화·업로드 `owner` 필수·`ModelSelection` 수신 범위는 요청 경계(F-05·X-03)에서 검사.

### F-12 테스트 골격
- `tests/conftest.py`: `pg_dsn`·`pg_conn` 고정 장치. `INDEXER_TEST_DATABASE_URL`(설정값)로 연결하고 테스트마다 임시 스키마를 만든 뒤 지움. 설정값이나 `psycopg`가 없으면 건너뜀. `postgres` 마커 등록. 드라이버 의존성 추가는 F-02.
- `tests/support/faults.py`: `FaultPlan`(지정 지점에서 지정 횟수 실패 → 작업자 중단·늦은 쓰기·게시 재시도 시험), `FakeClock`(임대 만료·백오프).
- `tests/support/contract_suite.py`: `implementations(...)`로 같은 계약 테스트를 메모리·PostgreSQL 구현에 모두 실행(F-03).
- 기존 자산: 의존 방향 테스트(`test_module_dependencies`), 계약 대조(`scripts/check_contract_types.py`).
- 테스트: `test_test_support`(도우미 자체 검증, PostgreSQL 시험은 설정 시 실행). 전체 650 통과, 3 건너뜀.
- 다음: 1-A 착수 — F-02 PostgreSQL 클라이언트·마이그레이션(설정값 연결), F-03 저장소 인터페이스.

## 단계 1-A — 공통 기반

### F-05 요청 문맥·권한·접근 판정
- `indexer/access/judgment.py`(순수 로직, 저장소 없음): `can_access`(4.9 판정 1–5, 미확정 소유자 불일치, 상위 문서는 요청 범위 미적용), `can_provide_source`(개별 원본 제공, 승인·게시와 무관), `can_view_status`·`can_review_approval`·`build_status_view`(관리 경로), `check_change_request`(비노출 → 승인 대기·거부는 `cancel`만 → 처리 중 접근 권한 변경 거부, 상속 태그 전체 거부), `is_processing`(F-05 구현 결정), `build_access_filter`·`compute_excluded_document_ids`, `narrow_requested_scope`, `can_access_all`(파생 결과), 동일 미발견 오류, `visible_duplicate_candidates`(중복 업로드 비노출).
- `apps/api/request_context.py`: 계약 10.1 문맥 수신 의존성(JSON `context`·멀티파트 `context`·`X-Request-Context`, 쿼리·이중 전달·actor 누락 거부). 기존 엔드포인트 연결은 X-03.
- 테스트: `test_access`(구조 1.3 표 행렬 360개, 원본 제공, 변경 요청, 부록 A 1·3·6·8·9, 동일 미발견), `test_request_context`. 438개.
- 남은 점: `SECURITY_APPROVAL_REQUIRED`·`CONTROL_NOT_ALLOWED` 등 코드→범주 등록표는 X-02. 기존 작업 상태는 호출자가 계약 `JobStatus` 값으로 변환해 넘김.

### F-02·F-03·F-04 저장·실행 기반
- 의존성: `psycopg[binary]`, `psycopg-pool`. 설정: `Config.database_url` ← `INDEXER_DATABASE_URL`(환경 변수만, 서버 설정 화면에 노출 안 함).
- `indexer/store/db.py`: 연결 풀, 저장소 간 하나의 트랜잭션 전달, 스키마 토큰, 자체 SQL 마이그레이션 실행기(Alembic 미사용 — 사용자 결정 "클라이언트 + 설정값 연결"; 체크섬·advisory lock·재적용 멱등). `migrations/0001–0004`(documents·security·runs·registry).
- 저장소(각 interface·memory·postgres): `DocumentStore`(메타, 생성, 삭제 표시), `SecurityStore`(추가 전용 기록, 상태 CAS, 승인 결정 STALE 규칙, `is_assessed`, 설정 버전), `RunStore`·`ConversationStore`(장부 CAS, 불변 도구 결과, 원자적 종료·중단 경합, 단조 이벤트 id, 대화 턴 1회), `ModelRegistryStore`(`credential_ref`만), 파일 시스템 `ObjectStore`(불변 키). `registration.py`: 문서 메타와 초기 보안 상태를 한 트랜잭션으로 등록.
- `store/lease.py`(F-04): 임대·차단 토큰·만료 회수·재시도 간격·멱등 반영. 1-A 사용처는 Run 임대와 보안 판별 임대. Job 큐 표는 단계 3.
- 계약 타입 추가: `contract/runs.py`(Run·RunRequest·실행 한도 등), `contract/model_registry.py`(1.10), `Lease`(3.12).
- 보안 상태의 다음 값(분류 결합·승인 필요)은 저장소가 아니라 `security` 모듈이 계산해 넘김(계약 11.2). 장부·도구 결과·답변은 해당 타입 구현 전까지 JSON 객체로 저장.
- 내부 오류 코드 추가(API 비노출): `STATE_VERSION_MISMATCH`, `RUN_CANCEL_REQUESTED`.
- 테스트: `test_store_*` 60 통과. **PostgreSQL 구현 47개는 미실행**(Docker 데몬 꺼짐) — Docker 켠 뒤 `INDEXER_TEST_DATABASE_URL=... uv run pytest -q -m postgres`로 확인 필요.
- 전체: 1148 통과, 50 건너뜀. 계약 대조 차이 0.

### 1-A 검토 반영 (R01–R05)
- 종료 후 복구(8.6): 끝난 실행의 이벤트는 토큰 없이 `run.status`·`answer.completed`만, 확정값(`{status, state_version}`·저장 답변)과 정확히 같을 때 받는다. 멱등 키는 저장소가 `final:<event>`로 정하고 호출자 `dedupe_key`는 진행 중 이벤트에만 쓴다. `append_turn(conversation_id, run_id, token?)`은 저장된 실행·답변·확정 장부로 턴을 만든다(질문, 답변 상태, 해소 질문, 인용 ID, 장부 목표의 조건·확정 출력의 개체·요소 → `focus`).
- PostgreSQL 최초 생성·CAS 경합: 생성은 `INSERT … ON CONFLICT DO NOTHING` 후 다시 읽어 같은 내용이면 멱등 성공, 다르면 충돌(문서 등록, 초기 보안 상태, 실행, 대화, 도구 결과, 공급자·모델 최초 등록). 작업 기본 모델은 생성(`ON CONFLICT DO NOTHING`)과 교체(`UPDATE … WHERE updated_at = 기대값`)를 나누고 교체마다 `updated_at`을 앞으로 옮긴다. 실행 재생성은 생성 필드만 비교해 시작 후 재시도도 멱등.
- 판별 임대: 대상 임대 기록이 있으면 `query`·`direct_read` 판별도 토큰이 필요하다(생략·만료 → `STALE_WORKER`). 임대 없는 질문 중 판별만 토큰 생략 가능.
- 목록 커서(1.9): 커서에 연산과 호출자 조건(접근 지문·필터·스냅샷)의 지문을 넣고, 다르거나 형식이 깨지면 `CURSOR_INVALID`(6.9, 저장소 코드표). `list_documents`·`list_pending`은 `conditions` 키워드 인자를 받는다.
- 파서 재처리 인증: 작업 스냅샷에 파서 연결 ID(`ParserConfig.profile_id`, 비밀 아님)를 저장하고 그 ID로 키를 찾는다. ID 없는 이전 스냅샷은 같은 제공자·주소의 키가 하나일 때만 쓰고 여럿이면 `ValueError`로 재사용을 거부한다.
- PostgreSQL 실행에서 찾은 결함: 보안 상태 갱신이 `model_copy`로 만든 상태의 문자열 열거값에 `.value`를 호출해 실패 → 상태를 검증된 모델로 만들고 JSON 직렬화 값으로 기록.
- 테스트: `test_store_races`(두 연결·barrier 경합 19개), 실행 종료 후 복구·턴 생성, 질문 중 판별 임대, 커서 조건 결합, 파서 연결 ID. 전체 1177 통과·77 건너뜀, PostgreSQL 포함 1252 통과·2 건너뜀(`-m postgres` 75개).

### 대화 턴 추가 기준 정리
- 기준: 계약 4.5 `append_turn(conversation_id, turn, fencing_token?)` 그대로 따른다. 계약 8.6 "대화 턴은 확정된 `run_id`의 결과에서 멱등하게 반영·복구"는 저장소가 확정 실행(질문·답변·장부)에서 기대 턴을 다시 만들어 받은 `turn`과 정확히 같을 때만 기록하는 방식으로 지킨다. 다르면 `INVALID_REQUEST`, 같은 턴 재요청은 멱등 성공. 호출자는 같은 생성 함수(`build_turn`)로 턴을 만든다. 계약 변경 없음.
- `focus` 추출은 임시 해석(장부 목표의 조건·확정 출력). 7.2 목표 타입 구현 시 재확인.
- 테스트: 확정 결과와 다른 턴 거부 추가. PostgreSQL 포함 1252 통과·2 건너뜀, DB 없이 1177 통과·77 건너뜀.
