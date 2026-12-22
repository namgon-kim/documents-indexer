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

### F-07·F-08·F-10, 그룹 1 I-01·I-02 식별·스냅샷·보안 판별
- 계약 타입: `contract/source_units.py`에 `SourceUnitKind`(3.2)·`EvidenceKind`(3.4) 열거형. `placeholders`는 재노출만 한다(계약 밖 값은 거부).
- F-07 `element_types/identity.py`(유일한 식별 함수): 기존 작업 → 세대(문서별 작업 생성 순서, `DocumentStore.assign_legacy_generations`로 영속, 삭제·재시도에도 재번호 없음, 새 작업은 최대값 다음), `source_unit_id(document_id, 종류, 순번)`, `legacy_element_ids`(2.6: 원본 단위 + 요소 유형·글 역할 + 위치 키[XLSX 범위·셀 → 정규화 좌표 → HWP 문단·DOCX 블록 → PPTX 도형 → 이미지 해시 → 글 해시], 절은 상위 경로·제목, 같은 키는 등장 순서). 기존 `e{n}`·목록 위치를 쓰지 않아 다른 요소의 삽입·삭제에도 유지. 기존 DOCX 블록·위치 없는 요소는 물리 단위 기록이 없어 `whole_file`.
- F-08 `legacy/snapshot.py` + `store/publication`(메모리·PostgreSQL): 실행 시작 시 활성 기존 색인 버전·접근 가능 대상 상한(`access.narrow_requested_scope`)·임베딩 공간을 고정해 `snapshot_id`로 저장. 읽을 때마다 `readable_document_ids`·`can_read`가 삭제·보안 상태를 현재 값으로 다시 판정(실행 중 제외 문서는 재추가 안 함). `cleanup_orphans`는 활성 이력 밖 새 형식 빌드만 지우므로 고정 버전은 남는다(테스트로 확인). 저장소는 접근을 판정하지 않으므로 상한 계산은 `legacy/`가 한다.
- F-10·I-01·I-02 `security/`: `rules.py`(승인 필요 표, 결합·하향 금지, 최초 판별 정산, 승인 유지·재승인, 거부 근거 유지), `items.py`(근거 종류별 해시 입력), `service.py`(`assess`: 처리 단위별 묶음·판별 임대 공유·CAS 재계산 기록, `ensure_assessed`: 제공 전 판별 결과 `provisionable`/`withheld`/`incomplete`, `decide`·`save_settings`·`review_history`). 모델 호출은 주입한 `Assessor`(F-06 게이트웨이 연결 전)이며 형식 위반 출력은 `SECURITY_OUTPUT_INVALID`(구현 오류 코드, `internal`)로 실패 기록. 요청에만 붙은 외부 전송 금지는 기록 없이 미완료.
- 결정하지 않은 것: 소유자 미확정 문서의 `general` 결과(그룹 4 D-04)는 `ApprovalRuleUndecided`로 기록 없이 중단. 기본 판별 지침 내용·`SecurityFinding.category` 목록은 확인 필요라 `BaseInstructions`로 호출자가 넘긴다. 승인 후 재개 신호는 `on_approved` 훅만 두고 I-03에서 연결.
- 저장소 변경: `SecurityStore.list_decisions`, `DocumentStore.assign_legacy_generations`·`max_generation`, 마이그레이션 `0005_legacy_identity_snapshots.sql`(`documents.legacy_generations`, `security.assessments.recorded_seq`로 기록 순서, `publication.legacy_snapshots`; 병행 작업과 번호 충돌을 피하려 0007). `store.base.new_uuid7`.
- 의존 테스트: `security`·`element_types` 허용 목록, `record_assessment`·`record_decision`·`is_assessed` 호출 위치를 AST로 검사(`security`·`store` 밖 금지, `apps` 포함).
- 테스트: `test_element_identity`, `test_security_rules`, `test_security_service`(부록 A 1–5·7, 늦은 기록·삭제 후 기록 거부, 동시 판별 1회 호출), `test_legacy_snapshot`. 호출 지점(검색·API·도구)의 연결은 I-03·I-04·P-01·X-03에서.

### F-06 모델 등록·게이트웨이, F-11 관측(최소)
- `model_registry/`: 비밀값 공급자(`env:`/`file:` 참조, 값 비노출), 어댑터 선언 카탈로그, 등록·버전·사용 중지·연결 검증·`MODEL_IN_USE`, X-06 설정→등록 모델 이전 함수(건조 실행 지원, 실제 데이터 미실행).
- `model_gateway/`: 1.10 결정 규칙 1–5, 요청·원본 문서 `DataPolicy` 결합(정책 미확인 문서는 denied), 차단기·공급자별 고정 동시성 상한·429/시간 초과 백오프, `embedding_contract` 해시와 기존 색인 호환 판정, 버전 고정 호출, 공간별 임베딩(대체 없음), `ModelUsage`. 어댑터는 기존 파서·임베딩·재순위 클라이언트와 LLM 호출 형태를 감쌈. 기존 호출 지점 전환은 그룹 작업에서.
- `observability/structured_log.py`: request_id·run_id·document_id·job_id 문맥, 비밀 키·긴 원문 가림. API 미들웨어가 `X-Request-ID`를 문맥에 묶음.
- 대기 항목: `agent_reasoning`(D-06)·`security_assessment` 기본 모델 지정, 처리 이력·게시 참조 기반 `MODEL_IN_USE`(참조 저장소 생기면 연결).
- 마이그레이션 번호: 미배포 상태라 `0007_legacy_identity_snapshots`를 `0005`로 바꿔 순번 빈칸 제거.
- 검증: DB 없이 1282 통과·107 건너뜀, PostgreSQL 17 포함 1387 통과·2 건너뜀. 계약 대조 차이 0.

### 정정: 소유자 미확정 문서의 승인 필요 판정
- 이전 구현은 소유자 미확정 문서의 `general` 결과를 "미정"으로 보고 오류를 냈으나 잘못된 해석이었다. 계약 3.13 승인 필요 표에서 업로더 역할이 결과를 바꾸는 행은 `sensitive`뿐이고, 미확정 소유자는 승인 권한 역할과 일치하지 않으므로 표만으로 모든 행이 정해진다: `general` → `not_required`, `sensitive`·`undetermined`·실패 → `pending`. 별도 규칙 없음. 이런 문서는 승인 여부와 관계없이 판정 4로 Admin·팀장만 검색한다.
- 구현계획 그룹 4 D-04의 "판별 성공·일반인 미확정 문서에 별도 승인 절차를 더할지" 문구는 계약 표와 맞지 않는 미결 표기이므로, 문서 정리 시 D-04를 "이행 일정"만 남기도록 고칠 대상.

### 정리: 이전 데이터 이전·기존 경로 병행 코드 제거
- 결정(사용자): 새 시스템은 새로 구축한다. 기존 문서·작업·색인·설정을 이전하지 않고 기존 PoC 경로와 병행하지 않는다. 모든 문서의 소유자는 업로드 요청 행위자이며 비어 있을 수 없다.
- 소유자 필수: `Document.owner`·`DocumentMeta.owner`는 사용자 `Actor`(필수). `documents.documents.owner_user_id`·`owner_role`은 `NOT NULL`(미배포라 `0001`을 직접 수정). `create_document`는 소유자 없는 메타(`model_copy`로 검증을 건너뛴 경우 포함)를 `INVALID_REQUEST`로 거부. 접근 판정·보안 규칙에서 소유자 미확정 분기와 설명 제거(위 "정정" 절의 미확정 소유자 해석은 더 이상 해당 없음). 계약 본문은 아직 `owner` `Y?`이므로 계약 대조에서 이 차이 1건만 허용(`ACCEPTED_DIFFERENCES`).
- 삭제: `legacy/`(기존 색인 읽기 스냅샷)·`store/publication/`(기존 스냅샷만 보관)·`0005_legacy_identity_snapshots.sql`·`publication` 스키마 토큰, `DocumentStore.assign_legacy_generations`·`max_generation`과 기존 작업 세대 번호, `security.items.legacy_element_item`, `model_registry/migration.py`, `model_gateway.embedding.legacy_compatibility`, `scripts/scrub_parser_secrets.py`와 각 테스트. `security.assessments.recorded_seq`(3.13 기록 순서)는 `0002_security.sql`로 옮김. F-00의 저장 차단 코드(`parsing/contracts.py`·`ingestion_service.py`·`apps/api/main.py`)는 유지.
- F-07 `element_types/identity.py`: 기존 작업 JSON 해석(`office_location`·`xlsx_region`·`kind` 등)을 없애고 2.6 입력만 받는다. `source_unit_id` 유지, `ElementKey`(영역 키·요소 유형·글 역할·위치 키)·`SectionKey`(상위 경로·번호·제목) → `element_ids`·`element_refs`, 위치 키 도우미 `bbox_position`(1/1000 반올림)·`text_position`(글 해시). 식별 버전 상수는 `IDENTITY_VERSION`.
- 검증: DB 없이 1262 통과·101 건너뜀, PostgreSQL 17 포함 1361 통과·2 건너뜀. 계약 대조 차이 1(`Document.owner` `Y?≠Y`, 의도).

### 정리: 구버전 중심 모듈 테스트 삭제
- 삭제(24개 파일): 구버전 API·수집·색인 게시·채팅·진단·평가·이슈 재현 테스트(`test_chat`, `test_index_publication`, `test_ingestion_search_flow`, `test_ingestion_graph`, `test_page_quality`, `test_xlsx_structure`, `test_parser_profiles`, `test_server_settings`, `test_shutdown` 등). 새 구조는 이 경로를 쓰지 않으며, 필요한 동작은 해당 기능을 새로 만들 때 새 테스트로 작성.
- 유지: 새 코드 테스트, 재사용 대상 말단 로직 회귀(`test_native_documents`, `test_office_inspection`, `test_chunking_regressions`, `test_xlsx_accuracy`, `test_xlsx_ranking_policy`, `test_search_engine`, `test_new_adapters`, `test_parser_contract`, `test_paddle_vl`, `test_answer_audit`, `test_visual_relations`, `test_table_expansion`, `test_pdf_page_expansion`, `test_embedding_quality`).
- 결과: 846 통과, 101 건너뜀(PostgreSQL 미설정), 약 11초(이전 약 30초).

### 리뷰 반영: R06–R15 (게이트웨이·등록·보안 판별·실행 이벤트)
- R06 `model_gateway/gateway.py` `_verify_call`: 실제 호출 직전 입력의 원본 문서 정책을 다시 읽어 결합하고, 결정의 작업 유형과 연결 `data_location`을 확인한다. 외부 연결인데 현재 정책 또는 결정 당시 정책이 `denied`면 `EXTERNAL_PROCESSING_DISABLED`(`details.reason = call_policy_mismatch`). `store_document_policies`는 삭제 문서를 빼서 `denied`로 다룬다.
- R07 `embed_with`: 공간별 `ValueError`(입력 한도·잘못된 벡터 응답)·`HTTPStatusError`(4xx)·기타 `httpx.HTTPError`를 계약 오류로 바꿔 그 공간만 미완료로 두고 다른 공간은 계속 호출한다.
- R08 `security/service.py` `_reviewable`: 결정 경로는 삭제 문서를 저장소 쓰기 경계로 넘겨 `SECURITY_DECISION_STALE`, 판별 이력 조회는 삭제 문서를 `DOCUMENT_NOT_FOUND`로 막는다.
- R09 `limits.CircuitBreaker.acquire`: 호출 허가를 잠금 안에서 한 번에 얻는다(`call`·`trial`·`refused`). 반개방 시험 호출은 하나뿐이고, 공급자와 무관한 예외로 끝나도 `finally`에서 `release`해 차단기가 계속 열려 있지 않는다(실패로 세지 않음).
- R10 `store/runs`: 실행 중 이벤트의 호출자 `dedupe_key`가 저장소 예약 접두사 `final:`이면 `INVALID_REQUEST`.
- R11 `SecurityService.assess(..., reassessment_id=)`: `from_step = assess_security` 재처리는 이미 판별한 내용도 현재 지침으로 다시 판별한다. 기록 ID를 (재판별 ID, 문서, 대상 키)에서 만들어 같은 재판별의 재개는 기록된 단위를 다시 호출하지 않는다.
- R12 `ModelRegistryStore.record_validation`(메모리·PostgreSQL): 검증 결과는 읽었던 모델 버전·`enabled`와 연결 버전·`enabled`가 그대로일 때만 `availability`·확인된 `capabilities`만 갱신한다. 아니면 버린다(비활성화·삭제·설정 변경을 되돌리지 않음).
- R13 결정 규칙 4 오류에 `details.causes`(후보별 실패 조건, `NO_TASK_DEFAULT`). `ModelGateway.request_only_restriction`은 요청 정책을 빼면 모델이 결정될 때만 참. `AssessorReply.request_only`가 참이고 요청 정책이 `denied`일 때만 미완료, 그 밖(미등록·전부 비활성·능력 부족·문서 정책)은 게이트웨이 오류로 실패 기록.
- R14 모델 자체 설정 검증 실패는 `details.scope = model`. 연결 검증(`validate_provider`)은 이런 모델의 상태를 설정하거나 지우지 않는다.
- R15 `assessment_target_key`: 항목을 (원본 범위 키, 근거 종류, 내용 해시)로 정렬해 해시한다. 순서만 다른 같은 항목은 임대·모델 호출 하나를 공유하고, 모델에 보내는 순서는 그대로다(미배포라 저장 키 이전 없음).
- 테스트: `test_model_gateway`(R06·R07·R09·R13), `test_model_registry`·`test_store_registry`(R12·R14, 메모리·PostgreSQL), `test_security_service`(R08·R11·R13·R15), `test_store_runs`(R10).
- 검증: DB 없이 868 통과·118 건너뜀, PostgreSQL 17 포함 984 통과·2 건너뜀. 계약 대조 차이 1(`Document.owner`, 의도).

### 리뷰 반영: R07-1, R12-1, R14-1 (어댑터 설정·연결 변경·동시 검증)
- R07-1 `model_registry/catalog.py` `Setting`·`AdapterSpec.settings`(유형별 키 → 허용 값 형식·필수 여부, `bool`은 숫자로 보지 않음)·`settings_problem`: 등록(`put_model`)이 모르는 키·빠진 필수 키·형식이 다른 값을 `INVALID_REQUEST`(`details.keys`)로 거부. `openai_compatible` 임베딩은 `document_model`·`query_model`(문자열)·`dimension_count`(정수) 필수. `ModelGateway.run`은 어댑터 생성 오류(`CONSTRUCTION_ERRORS`: `ValueError`·`KeyError`·`TypeError`·`IndexerError`)를 그 모델의 `MODEL_UNAVAILABLE`(`reason = adapter_settings_rejected`)로 바꾸고 차단기에 세지 않는다. `embed_with`에서는 그 공간만 오류, 다른 공간은 계속.
- R12-1 `ModelRegistryService._refresh_provider_models`: 연결 변경 후 모델 전체를 다시 저장하지 않고 `record_validation`(읽은 모델 버전·`enabled`, 연결 버전·`enabled` 비교)으로 `availability`만 쓴다. 그사이 바뀐 모델은 건드리지 않는다.
- R14-1 `record_validation(..., connection_scoped=True)`(메모리·PostgreSQL `FOR UPDATE` 행에서 판단, `interface.keeps_current`): 현재 상태가 모델 범위 설정 오류(`misconfigured`·`details.scope = model`)이면 연결 범위 결과(연결 검증·연결 변경 갱신)는 `disabled`가 아닌 한 쓰지 않는다. 연결 검증이 읽은 뒤 기록된 모델 검증 실패가 `ready`로 덮이지 않는다.
- 테스트: `test_model_registry`(등록 필수 키·형식, 연결 변경 중 설정 변경, 연결 검증 중 모델 검증), `test_store_registry`(연결 범위 결과), `test_model_gateway`(저장소에서 바뀐 설정의 공간만 오류) — 저장소 관련은 메모리·PostgreSQL.
- 검증: DB 없이 877 통과·122 건너뜀, PostgreSQL 17 포함 997 통과·2 건너뜀. 계약 대조 차이 1(`Document.owner`, 의도).

## feat/ingestion-core

### 문서 모델 계층 — 계약 타입·유형 묶음·변환기·모델 저장소 (P-02·P-03·P-05·P-17 저장 측)
- 기준(사용자): 새로 구축. 기존 코드·데이터 호환과 이전 없음. "변환기"는 새 업로드의 파서 출력 → 문서 모델이다. 기존 모듈은 다음 단계에서 지우므로 이번에는 건드리지 않고, 필요한 순수 로직만 새 모듈로 옮겼다.
- 계약 타입
  - `contract/enums.py`(말단 모듈): 2.3 `ElementType`·`TextRole`, 2.9 `RelationType`·`RelationLayer`, 3.3 `DocumentCategory`, 3.4 `SourceLayer`·`ContentType`·`TableKind`·`TableTrait`(+등급·`table_complexity`)·`FigureClass`, 3.5 `RegionStatus`(+허용 전이 `can_transition`), 3.6 `RouteId`. `placeholders`의 `ElementType`·`RegionStatus`·`RouteId` 문자열 대체를 교체(재노출만 유지, `CategorySegment`·`CheckType`은 대체 유지).
  - `contract/model.py`: 2.2 `ModelVersion`, 2.5 `Element`(공통 골격)·`ElementExtension`·`TextStyle`, 2.5.1–2.5.8 확장 타입 전부(`Cell`·`AxisNode`·`SumCheck`·`TableFragment`, 도식·양식·수식·차트, `Dataset`·`DatasetColumn`·`DatasetRow`), 2.8 `Entity`·`Mention`, 2.9 `Relation`·`SemanticRelation`(`semantic_label`)·`RelationEndpoint`, 2.10 `DocumentOverview`. 확장 `data`는 JSON 객체로 두고 유형 묶음만 해석한다(`EXTENSION_TYPES`).
  - `contract/regions.py`: 3.2 `SourceUnit`, 3.4 `EvidenceCoverage`(기본 게시 전 `not_published` 강제), 3.5 `Region`·`REGION_QUALITY`, 3.7 `Candidate`(필드 이름 `schema`는 별칭). `contract/capabilities.py`: 3.10 `DocumentCapabilities`·`ElementCapabilities`·`Operation`·`CapabilityState`, 5.1 `RepresentationKind`, 5.2 `SearchChannel`·`SearchChannelState`. `contract/publication.py`: 4.1 `DocumentGenerationState`, 4.3 `ElementLineage`·`LineageMapping`·`LatestResolution`. `common.py`: `EntityId`·`RelationId`·`DatasetId`·`ReviewItemId`.
  - 읽기 대체값(0.4): 모르는 `ElementType`은 공통 골격만(확장 버림), 모르는 `RelationType`은 `read_relation`이 근거 불가 `semantic`으로, 모르는 `CapabilityState`는 `read_capability_state`가 `unsupported`로.
  - `scripts/check_contract_types.py`: 필드 별칭을 계약 이름으로 대조. 계약 대조 대상 41→77개 타입, 차이 1(`Document.owner`, 의도).
- 유형 묶음(`element_types/`, 의존은 `contract`뿐)
  - `bundle.py`: `TypeBundle`(`identify`·`build_elements`·`properties`·`evidence_kinds`·`capabilities`, `evidence_properties`), `BundleRegistry`(등록 검사 실패 시 `TYPE_BUNDLE_INVALID`, 이전 등록 유지), `BuildContext`. `identify`는 2.6 키(`ElementKey`/`SectionKey`)를 돌려주고 `identity.element_ids`가 문서 전체에서 한 번에 `ElementId`로 바꾼다(같은 키의 등장 순서 번호가 문서 단위이므로). `represent`·`read_view`·`classify`·`validate`·`cross_check`는 해당 계약 타입·경로와 함께.
  - 기본 묶음: `text`(역할만), `section`(상위 경로·번호·제목 식별, 쪽 범위), `table`(HTML 격자·병합, `<th>` 표기에서만 축, 표 종류·특성은 규칙 판단으로 미검증 속성, 값은 숫자·퍼센트만 보수적으로 해석하고 숫자 단위는 `unconfirmed`, 합계 검사 없음, 격자가 없으면 확장 없음), `figure`(분류·영역 이미지 키가 둘 다 있을 때만 확장 — 1차 파서 출력은 계약상 허용 분류를 모르므로 공통 골격만), `form`(최소: 항목 ID, `unknown` 체크 상태 유지). 지원하지 않는 연산은 `unsupported`, 격자 표의 구조화 질의는 실행기(P-17) 전이라 `unavailable`, 열거는 검증 전 `limited`.
  - 옮긴 순수 로직: `html_content.py` ← `parsing.normalization`(`readable`·`list_items_from`·`cells_from`·`parse_table_html`), `table_continuity`(`column_headers`·`header_signature`), `figure_text.figure_search_text`(단순화), `chunking.normalize_elements`의 내용 읽기 규칙. `headings.py` ← `heading_hierarchy`(`heading_marker`·`apply_flat_hierarchy`·`promote_chapter_headers`)와 `normalize_elements`의 제목 스택, 번호 표기 추출 추가.
- 변환기(`ingestion/`, 의존은 `contract`·`element_types`)
  - `parser_output.py`: 기존 파서 어댑터 출력(Upstage 상대 좌표, PaddleOCR-VL 픽셀 좌표+쪽 크기, 원본 추출의 `xlsx_cell`·`xlsx_range`·`pptx_slide`·`hwpx_section`·`hwp_paragraph`·`docx_block`)을 원본 단위에 놓은 블록으로 읽는다. 사전 검사 단위 목록이 오면 그것을 쓰고(목록 밖 단위는 오류), 없으면 쪽 수·실패·미가용 쪽·블록에서 만든다. 단위 없는 블록(시트 제목 등)은 다음 블록의 단위에 둔다.
  - `model_build.py`: 블록마다 영역 하나(`region_key` = 원본 단위 + 정규화 좌표/구조 위치/이미지 해시/글 해시), 후보 하나 → 묶음으로 요소. 섹션 계층·캡션(`caption_of`)·표 이어짐(`continues`, `page_split` 특성)은 PoC `structure_relations` 규칙 그대로. `EvidenceCoverage`(단위 × 근거 종류), `DocumentOverview`(제목·목차·능력, 요약 없음), `ModelVersion`. `lineage_between`은 같은 ID는 `same`, 나머지는 `removed`/`added`.
  - **구현 결정 — 1차 영역 결과:** 이 단계는 검증기를 돌리지 않는다. 원본 추출(`source`)은 원본 구조 자체라 `accepted`(추론한 축·표 종류·제목 수준은 미검증), 레이아웃 파서·VLM 출력은 대체 경로 없이 최선 결과를 채택한 것이므로 `degraded`(모든 속성 미검증), 이미지 정책으로 숨긴 블록은 `excluded`. 검증 경로가 생기면 재처리로 `accepted`로 옮긴다. PDF의 텍스트 계층은 사전 검사 결과로만 인정하고 기본은 `image`.
  - **근거 범위 규칙:** 실패 쪽은 `failed`, 미가용 쪽은 `unprocessed`로 미확인. 검출된 영역이 있으면 `may_contain = yes`, 필요한 속성(본문 `text`, 표 값 `cell_values`, 표 구조 `grid`, 이미지 글자 `ocr_text`, 이미지 내용 `description`, 양식 `fields`)이 만들어졌으면 추출 완료, 검증된 경우만 검증 완료(아니면 `degraded_property`). 검출되지 않은 종류는 `no`로 두지 않고 `unknown`이며, 경로가 단위 전체에서 찾는 종류(본문·표·이미지 글자)만 추출 완료, 나머지는 `not_classified`. 차트·수식 표시는 영역 근거 종류에 넣고 값은 `deferred`. `indexed`는 비워 두고 게시 단계가 채운다.
- 저장소(`store/model/`, 스키마 `model`, `0005_model.sql`)
  - `ModelStore`: `issue_generation`(문서별 카운터 행 `INSERT … ON CONFLICT DO UPDATE … RETURNING`, 1부터 단조 — P-05 구현 결정, 게시 저장소가 생기면 `DocumentGenerationState`와 함께 옮김), `generation_state`, 세대 임대(`generation_leases`, `store.lease` 재사용)의 차단 토큰과 문서 `deleted_at`을 쓰기 경계에서 확인, `write_generation`(분할 적재, 키별 같은 내용 멱등·다른 내용 거부, 원본 단위와 근거 범위 분리 저장, 개요·모델 버전·대응은 세대당 하나), `seal_generation`(이후 쓰기 `GENERATION_NOT_PREPARING`), `get_element`·`list_elements`(부모·유형·원본 단위 필터, (부모, 순서, ID) 커서), `list_source_units`·`get_evidence_coverage`·`get_overview`·`list_relations`·`get_lineage`. 읽는 쪽이 모르는 확장 버전은 공통 골격만(`readable_extension`). 물리 표는 공통 골격 열 + 확장 `type`·`version`·`data`(JSONB).
  - `DatasetStore`: `prepare_dataset`, `append_rows`(`batch_key` + 행 내용 해시로 1회 반영, 같은 키 다른 내용·다른 묶음이 이미 적재한 행 번호는 `DATASET_BATCH_CONFLICT`), `mark_dataset_ready`(전체 행 확인 후 잠금, 이후 쓰기 `DATASET_NOT_PREPARING`, 부족하면 `DATASET_INCOMPLETE`), `get_dataset`·`list_rows`. 내부 오류 코드 4개는 API 비노출(계약 4.5가 규칙만 정함).
- 테스트: `test_contract_model`(15, 절별 왕복·검사·대체값), `test_element_bundles`(12), `test_model_build`(12, 결정성·삽입 후 ID 유지·단위·품질·계층·캡션·이어짐·근거 범위·DOCX·XLSX·PaddleOCR 좌표), `test_store_model`(10 × 메모리·PostgreSQL: 세대 발급, 왕복, 분할 적재·충돌, 차단 토큰·만료·삭제·봉인, 목록·커서, 대응, 확장 버전, 데이터셋 멱등·충돌·준비 잠금). 의존 허용 목록에 `ingestion` 추가.
- 검증: DB 없이 926 통과·132 건너뜀, PostgreSQL 17 포함 1056 통과·2 건너뜀. 계약 대조 차이 1(`Document.owner`, 의도).
- 남은 일: 스냅샷 기준 읽기·`AccessFilter`·`LatestResolution`(P-07·P-09), 개체·등장 저장(P-16), `DatasetStore.execute`(6.5), `represent`·`read_view`(P-06·6.4), 영역 저장(수집 그룹 1), 표 값의 머리글·캡션 단위 연결과 합계 검사, 그림 분류·차트·도식·수식 묶음, 영역 검증기에 따른 `accepted` 전환.

### 수집 핵심 — 작업 큐·업로드 등록·작업자·수집 제어·기본 게시 (F-03·F-04·F-05·F-06·F-10, I-03·I-05·I-06·I-09 최소·I-10 기본 게시·I-11)
- 기준(사용자): 새로 구축, 기존 경로와 병행·이전 없음. 기존 모듈은 말단 로직 조각으로만 재사용(`inspection.inspect`, `office_inspection.inspect_office`, `parsing.native_documents.NativeExtractor`(`native_text`), `parsing.contracts.ParseRequest`, `documents.py`·`apps/api/main.py`의 형식 서명·압축 상한 규칙).
- 계약 타입: `contract/jobs.py`(3.12 `Job`·`JobKind`·`JobStatus`·전이표, `ReprocessRequest`, 3.14 `DocumentChangeEvent`), `contract/publication.py`(4.2 `PublicationManifest`·`ChannelPublication`·`PublicationStatus`·구성 요소, 기본 게시 필수 구성 요소 검사). 계약 대조 대상 77→82개, 차이 1(`Document.owner`, 의도).
- 마이그레이션: `0006_jobs.sql`(`jobs.jobs`: 멱등 키 유일, 임대 열, `payload`·`result`, 상태 검사·임대 일치 검사, 선점·재시도·임대 만료·부모 인덱스), `0007_ingestion_state.sql`(`documents.processing`·`source_units`·`change_events`, `publication.manifests`(문서×세대 유일, 문서당 `active` 하나)·`publication.document_state`). 스키마 토큰 `jobs`·`publication` 추가.
- 저장소
  - `store/jobs`(메모리·PostgreSQL): `enqueue`(같은 키 같은 작업은 기존 반환, 다른 작업은 `INVALID_REQUEST`, 일시 중단 문서면 `paused`로 등록), `claim`(재시도 대기 만료→`queued`, 임대 만료 회수·차단 토큰 증가 후 우선순위 → 문서별 실행 중 작업 수 → 생성 순; 삭제 외 작업은 삭제·일시 중단·승인 `pending`/`rejected` 문서에서 임대 안 함; PostgreSQL은 `FOR UPDATE OF j SKIP LOCKED`, 문서 행 잠금 없음), `renew`·`complete`·`fail`(`store.lease` 백오프, 소진·재시도 불가면 `failed`)·`park`(`paused`·`cancelled`·`queued`), `pause_document`·`resume_document`·`cancel_document`(`parent_job_id` 재귀 전파, 실행 중 작업 취소 시 토큰 즉시 무효화). 다른 저장소용 쓰기 경계 확인 `verify_fence`(같은 트랜잭션, PostgreSQL `FOR SHARE`).
  - `DocumentStore`: 처리 상태(등록 시 `uploaded`, 기대 단계 CAS·작업 차단 토큰·삭제 문서 거부, 일시 중단은 별도 필드), 사전 검사 원본 단위, 변경 이력, 원본 해시 후보 조회와 해시별 직렬화(`pg_advisory_xact_lock`). 잠금 순서: 문서 행 → 처리 행 → 작업 행.
  - `store/publication`(메모리·PostgreSQL): `prepare`(세대당 하나, `base_generation` = 당시 활성 세대), `mark_ready`(세대 봉인·원본 단위별 근거 범위 실재 확인, 필수 채널), `commit`(멱등, 삭제·일시 중단·승인 상태·기대 활성 세대 확인 후 이전 활성 `superseded`), `abort`, `generation_state`. `ModelStore.generation_state`도 같은 활성 포인터를 읽는다.
  - `ObjectStore.list_keys(prefix)`(문서 단위 정리, 4.7), 내부 오류 신호 `PHASE_MISMATCH`·`DOCUMENT_PAUSED`, 계약 코드 `SECURITY_APPROVAL_REQUIRED`·`PUBLICATION_NOT_READY`.
- 수집(`ingestion/`)
  - `upload.UploadService.register`: 진입점 공통 함수. `document_upload` 권한·컬렉션 범위·모델 선택 검사 → 임시 파일로 스트리밍(SHA-256, 상한 200MB `UPLOAD_LIMIT`) → `formats.detect_format`(확장자·서명·패키지 표식·압축 상한·암호, 처리하지 않는 형식은 `INVALID_FORMAT`로 저장 전 거부) → 진행 상태 확인으로 보이는 삭제 전 문서만 중복 후보(`DUPLICATE_DOCUMENT`에 허용 후보 ID·파일명만) → 불변 키 `documents/<id>/source/<sha256>` 저장 → 해시 직렬화 트랜잭션에서 중복 재확인·문서 메타(업로더 소유자, 결합한 문서 정책)·처리 상태·보안 상태 등록·`inspect` 작업 등록. 트랜잭션 실패 시 저장 객체 삭제.
  - 작업 사슬(`scheduler/pipeline.py`): `inspect → assess_security → extract → publish`, 후속 작업은 부모 완료와 같은 트랜잭션에서 부모 작업 ID 기반 멱등 키로 등록. 승인 판정 전에는 `extract`를 만들지 않는다.
  - 작업자(`workers/`): `inspect`(완전한 원본 단위 목록: PDF 쪽(텍스트 계층/스캔 후보), XLSX 시트, PPTX 슬라이드, HWP·HWPX 구역, DOCX·TXT·MD 전체 파일; 쪽 상한 없음; 암호·HWP 배포용(새로 작성)·손상·압축 상한을 `FailureReason`·`UserAction`으로), `assess_security`(`routes.local`로 원본 구조·텍스트 계층만 읽어 저장 후 블록별 항목·단위별 처리 단위로 `SecurityService.assess(trigger=upload)`; 읽을 수 없는 단위는 `assessment_coverage = partial`; 아무것도 읽지 못하면 빈 항목 하나 → 판별 실패 → 승인 필요; `not_required`/`approved`면 `extract` 등록, `pending`/`rejected`면 대기), `extract`(원본 추출 형식은 판별 때 읽은 내용 재사용, 쪽 형식은 `routes.layout`이 게이트웨이 `layout_analysis`로 파서 호출·원시 결과를 작업 키로 저장해 재시도 시 재사용 → 새 세대 발급·세대 임대·`build_model`·적재·봉인 → 품질 게이트), `publish`(준비·준비 완료·체크포인트 후 한 트랜잭션에서 `basic_published` 전이와 확정; 승인 대기면 작업을 `queued`로 돌려 결정 대기, 확정 후 중단된 작업은 재실행 시 자기 게시가 `active`면 성공 정리), `delete_document`(준비 중 게시 중단, 법적 보존이 아니면 문서 객체 전부 삭제 후 `deleted`, 보존이면 `deleting` 유지).
  - `workers/context.JobContext`: `checkpoint()`(임대 갱신, 삭제→`cancelled`, 일시 중단→`paused`, 승인 대기·거부→`queued`), `finish()`(단계 전이·후속 등록·완료를 한 트랜잭션). `scheduler/runner.IngestWorker`: 처리기 결과를 작업·문서 상태로 기록(재시도 소진 시 1차 게시 전 문서는 `failed`; 공급자 오류는 `provider_unavailable`, 그 외 `internal`; 늦은 결과 `STALE_WORKER`는 기록 없음).
  - `scheduler/control.IngestionControl`: 3.14 판정 순서(`access.check_change_request` → 받는 상태 표, `CONTROL_NOT_ALLOWED`), 거부 포함 `DocumentChangeEvent` 기록, `cancel`(= 삭제: `deleted_at`·`deleting`·작업 취소 전파·삭제 작업), `pause`·`resume`·`retry`, 진행 상태 조회(`DocumentStatusView`), `on_approved`(`SecurityService.on_approved`: `assessing_security`에 멈춘 문서를 판별 작업 키와 같은 `extract` 키로 재개 — 판별 종료와 승인이 겹쳐도 작업 하나).
  - 품질 게이트(`quality.py`, I-09 최소): 누락 원본 단위 비율·실패 영역 비율, 원천 텍스트 회수율은 측정 불가 `None`. 기준값과 미달 동작(`publish_with_warnings`/`hold_for_review`)은 운영자 정책이며 제품 기본값을 두지 않는다(확인 필요 유지).
  - 진입점: `ingest-worker`(`indexer.ingestion.cli`, `[project.scripts]`): `INDEXER_DATABASE_URL`로 마이그레이션 후 큐 처리, `--queues`·`--once`, 품질 정책·기본 판별 지침 파일 필수. 조립은 `ingestion/assembly.py`(메모리·PostgreSQL 저장소 집합).
- 보안·게이트웨이: `security/gateway_assessor.py` `GatewayAssessor`(`TaskType.security_assessment` 결정 실패는 `no_model` + `request_only_restriction`, 호출 실패는 최종 `failed`, 고정 JSON 형식 지시, 빈 내용은 모델 호출 없이 실패 `SECURITY_CONTENT_UNAVAILABLE`; `require_content` 래퍼), `model_gateway/factory.py` `build_gateway`(비밀값은 참조로만: 환경 변수·마운트 파일).
- 의존 규칙: `ingestion` 허용 목록에 `store`·`security`·`access`·`model_gateway`와 재사용 말단 모듈 추가, `store`는 `ingestion`·`security` 금지 추가.
- 테스트: `test_store_jobs`(7 × 메모리·PostgreSQL: 멱등 키, 우선순위·문서 간 공정, 임대 만료·늦은 쓰기, 백오프·영구 실패, 부모 전파·일시 중단 중 등록, 임대 제한, 정지), `test_ingestion_flow`(15 × 메모리·PostgreSQL: 일반 문서 게시, 사례 1 User 보안 → 대기·`extract` 없음 → 승인 재개, Admin 보안 → 게시, 거부 → 처리 없음·사례 7 `cancel`만, PDF 레이아웃 경로·판별 범위 `partial`, 읽을 내용 없음 → 판별 실패 대기, 품질 게이트 보류, 사례 37 일시 중단·재개, 체크포인트 정지, 사례 38 취소 후 늦은 결과 거부·객체 정리, 게시 후 취소, 실패·재시도, 중복 비노출, 권한·범위·형식 거부, Markdown), `test_ingestion_publication`(8 × 메모리·PostgreSQL: 확정의 승인·CAS·멱등·토큰, 사례 36 확정 후 복구와 승인 대기 중 미임대, 2세대 `superseded`, 봉인 전 준비 완료 거부·중단, 공급자 오류 백오프 후 실패, 문서 정책으로 파서 없음, 임대 만료 인계, 승인·판별 종료 경합 시 `extract` 하나), `test_ingestion_inputs`(5: 형식 판별, 압축 상한, XLSX·PPTX 원본 단위, 게이트웨이 판별기의 모델 호출·실패·요청 정책 제한·빈 내용).
- 검증: ruff 통과, 계약 대조 차이 1(`Document.owner`, 의도), `import apps.api.main` 통과. DB 없이 961 통과·162 건너뜀, PostgreSQL 17 포함 1121 통과·2 건너뜀.
- 지우지 않은 기존 코드(삭제 후보): `apps/api/main.py`가 `ingestion_service`(→ `ingestion_graph` → `parse_workflow`), `documents`(`CHUNK_DEFAULTS`·`select_profile`), `artifact_store`를 import한다. 업로드·삭제·문서 목록 엔드포인트를 새 경로로 바꾸는 api-web 단계에서 함께 지운다: `ingestion_service.py`, `ingestion_graph.py`, `parse_workflow.py`, `documents.py`, `review_status.py`(`artifact_store`·`parsing/hwp_structure`·`parsing/image_actions`도 사용), `artifact_store.py`(`index_publication`·`parser_profiles`·`embedding_profiles`도 사용), 테스트의 해당 부분(`test_native_documents`의 `IngestionService`·`make_graph` 사용 테스트, `test_office_inspection`의 `IngestionService` 테스트, `test_embedding_quality`의 `parse_workflow.extractable_text`).
- 남은 일(다음 단계): 검색 색인·표현·채널 반영과 게시 채널(`represent`·`embed`, P-06·P-07), 영역 저장·라우팅 정책·대체 경로·검증기(I-07·I-08·I-09 전체), 판별 임대를 `assess_security` 작업 임대로 통합(I-05 step 5), 스캔 쪽·이미지의 판별용 기본 OCR(I-03 구현 결정), 외부 전송 금지 문서의 영역 `deferred`(현재는 문서 실패 `provider_unavailable`), 재처리 창구(`ReprocessRequest` 접수·병합)와 `held_for_review` 검토 후 게시, 하위 문서(첨부), 품질 게이트 기본값 결정, 실패 시도의 준비 중 세대 정리와 삭제 후 늦은 객체 쓰기 정리, 파서 프로세스 격리(I-06 step 4), API·화면 연결(api-web 단계).

### 파서 없음 — 텍스트·표만 추출하고 경고 (계약 1.10 규칙 4, 3.5 `deferred`)
- 결정(사용자): 파서가 설정되지 않았으면 경고하고 텍스트와 표만 추출하며, 진행 상태에도 보인다.
- `extract`: 게이트웨이가 없거나 `layout_analysis` 결정이 실패하면(`MODEL_UNAVAILABLE`·`MODEL_NOT_FOUND`·`MODEL_TYPE_MISMATCH`·`EXTERNAL_PROCESSING_DISABLED`: 미등록·기본 모델 없음·비활성·부적합·외부 전송 금지 문서와 외부 파서뿐 등) 문서를 실패시키지 않는다. 판별 때 읽은 원본 구조·PDF 텍스트 계층(`pdf_text_layer`, 원본 추출로 취급)으로 모델을 만들고, 텍스트 계층이 없는 쪽(전체 쪽)과 텍스트 쪽의 이미지 객체(`routes.local.pdf_image_pages`)는 요소 없는 `deferred` 영역으로 두어 근거 범위에 `deferred`로 남긴다. 기본 게시는 그대로(품질 게이트도 그대로 적용). 작업 결과에 `parser_unavailable`(원인 코드). 공급자 장애·시간 초과(`DEPENDENCY_UNAVAILABLE`·`DEADLINE_EXCEEDED`)는 기존 재시도·백오프, `INVALID_REQUEST`만 문서 실패 유지. 원본 추출 형식(DOCX 등)은 파서를 쓰지 않으므로 변화 없음.
- 경고: `DocumentProcessingState.quality_warnings`에 `parser_unavailable_text_and_tables_only`(품질 게이트 경고 앞). 읽을 내용이 전혀 없는 스캔·이미지 문서는 3.13대로 판별 실패 → 승인 대기이고, 문서에 쓸 파서가 없으면(`routes.layout.parser_available`, 호출 없이 결정만) 같은 경고를 `assessing_security`에서 설정한다. 이를 위해 처리 상태 전이는 같은 단계에서 다른 경고가 오면 경고만 바꾼다.
- 계약 변경(0.4.0 → 0.5.0): `DocumentStatusView.warnings: string[]`(필수, 없으면 빈 목록) = `quality_warnings`. 계약 본문은 아직 반영 전이라 계약 대조 차이 2(`Document.owner`, `DocumentStatusView: extra warnings`, 둘 다 의도; `test_contract_types.ACCEPTED_DIFFERENCES`).
- 테스트: `test_ingestion_parser_fallback`(7 × 메모리·PostgreSQL: 등록 파서 없음 → 텍스트 계층 추출·스캔 쪽 `deferred`·게시·경고(상태·진행 상태), 외부 파서뿐 + 문서 정책 금지 → 같은 대체·외부 호출 없음, 정책 금지 오류 → 재시도 없이 대체, 일시 오류는 재시도 후 게시·경고 없음, 스캔 전용 → 승인 대기 + 경고 → 승인 후 보류(경고 유지), 파서가 있으면 스캔 전용에도 경고 없음, 텍스트 쪽 이미지 `deferred`). 기존 `test_document_policy_without_a_usable_parser_fails_without_retry`는 새 동작으로 대체.
- 검증: DB 없이 967 통과·168 건너뜀, PostgreSQL 17 포함 1133 통과·2 건너뜀.

### 기존 PoC 수집 경로 삭제 · 최소 API를 새 서비스에 연결 (10.1·10.2·10.5)
- 기준(사용자): 새로 구축, 기존 코드·데이터 호환 없음. 새 경로가 대신하는 코드와 기존 산출물만 읽는 코드를 지우고, 깨끗한 말단 로직만 남긴다.
- 삭제한 모듈(`packages/indexer/src/indexer/`): `ingestion_service`, `ingestion_graph`, `parse_workflow`(새 수집 경로가 쓰는 순수 함수 없음), `documents`(→ `ingestion/formats.py`), `review_status`(HWP 중첩 표 문구 두 개는 `parsing/hwp_structure.py`로), `artifact_store`, `index_publication`, `published_retrieval`, `chat`, `xlsx_access`, `xlsx_review`, `content_comparison`, `representation_audit`, `parser_profiles`, `embedding_profiles`, `embedding_cache`, `settings`(서버 설정 편집은 기존 프로필 전용), `chunking`(새 코드가 import하지 않음). 스크립트 `scripts/evaluate.py`·`scripts/benchmark_pdf_page_search.py`(기존 `/v1/retrieve`·진단·게시 산출물 전용).
- 줄인 모듈: `diagnostics`(검색 순위 추적 `capture_trace`·`record`·`ranking`만; 산출물 요약·답변 문장 추적은 삭제), `contracts`(`IndexerError`만; `SearchRequest`·`ChatRequest`·`ProcessingSettings`·`ParseResult` 삭제), `config`(API 운영자 설정만: 인증·공개 경로·웹·`INDEXER_DATABASE_URL`·`INDEXER_OBJECTS_DIR`·`INDEXER_BASE_INSTRUCTIONS_FILE`·`INDEXER_SECRETS_DIR`; 파서·임베딩·LLM·Qdrant·청크 기본값 환경 변수는 더 읽지 않음 — 공급자 자격 증명은 모델 등록의 `credential_ref`로 참조). `.env.example`·`docker-compose.prod.yml`(`QDRANT_URL` 필수 제거)도 맞춤.
- 남긴 말단 모듈: `parsing/*`, `inspection`, `office_inspection`, `office_locations`, `bm25_index`, `dense_index`, `search_engine`, `reranker`, `embedding_input`, `embedding_adaptation`, `xlsx_query`, `xlsx_structure`, `heading_hierarchy`, `table_continuity`, `structure_relations`, `element_scope`, `figure_text`, `visual_relations`, `citations`, `answer_audit`, `query_rewrite`, `table_evidence`, `representation`, `pdf_pages`, `auth_store`. 이 중 `embedding_adaptation`·`figure_text`·`heading_hierarchy`·`structure_relations`·`query_rewrite`·`pdf_pages`는 현재 호출자가 없다(검색·Agent 단계 재사용 후보).
- `IngestionSettings.quality`는 선택값(`None`)이 되고 `Ingestion.worker()`가 없으면 시작을 거부한다. 작업을 실행하지 않는 API는 품질 정책 없이 조립한다(`ingest-worker`는 여전히 필수 옵션).
- 새 `ingestion/source.py` `open_source`: 4.9 원본 제공 판정(`access.can_provide_source`: 존재·범위·소유자 또는 `other_document_download`, 승인·게시와 무관, 하위 문서는 상위도 확인) 후 객체 스트림. 미존재·거부·객체 없음은 같은 `DOCUMENT_NOT_FOUND`. 문서 저장소에 상위 → 하위 색인이 없고 업로드는 하위 문서를 만들지 않으므로 포함 원본 판정은 아직 비어 있다.
- `apps/api/main.py` 재작성(`create_app(config, *, ingestion=None)`, 진입점 `uvicorn apps.api.main:create_app --factory` 그대로): `auth.py`(로그인 세션·CSRF·삽입 토큰, `require_settings` 유지), 공개 경로, `/health`(`{"status", "stores"}`), 요청 ID 미들웨어·`X-Request-ID`, 웹 빌드 제공 유지. 저장소는 `INDEXER_DATABASE_URL`이 있으면 마이그레이션 후 PostgreSQL, 없으면 메모리(개발용 경고). 객체 저장소는 `INDEXER_OBJECTS_DIR`(기본 `DATA_DIR/objects`). 게이트웨이는 `build_gateway`(등록 저장소 + 마운트 비밀 디렉터리). 백그라운드 작업 스레드 없음 — 작업은 `ingest-worker`가 같은 DB에서 처리. 기존 엔드포인트(문서 목록·작업·재처리·이미지·XLSX·검색·답변·진단·설정·파서/임베딩 프로필·색인)는 모두 삭제.
- 새 엔드포인트(모두 로그인 세션 필요, 문맥은 `apps/api/request_context.py`):
  - `POST /v1/ingest`(멀티파트 `file`·`context`·`collection_id`, 선택 `tags`(JSON 배열)·`model_selection`(JSON)·`document_policy`(`{"external_transfer":"denied"}`)·`conversation_id`·`allow_duplicate`) → `UploadService.register`, `202 { document_id, job_id, format, size_bytes, sha256, processing: DocumentStatusView }`. 본문 전 `Content-Length` 필수(`LENGTH_REQUIRED` 411)·상한 초과 `UPLOAD_LIMIT` 413·로그인 확인.
  - `GET /v1/documents/{id}/processing` → `DocumentStatusView`(진행 상태 확인).
  - `POST /v1/documents/{id}/cancel|pause|resume|retry`(`{ context, reason? }`) → `IngestionControl`. `cancel`은 `202 { document_id, accepted: true }`, 나머지는 `DocumentStatusView`. `reason`은 받지만 `DocumentChangeEvent`에 필드가 없어 기록하지 않는다.
  - `DELETE /v1/ingest/{id}` → `cancel`과 같음(`202`).
  - `GET /v1/ingest/{id}/source` → 원본 스트림(`Content-Disposition` RFC 5987 파일명, `Cache-Control: no-store`).
  - 오류 본문 10.5 `{ error: { code, message, request_id, category, retryable, retry_after_ms?, details? } }`; 상태는 `http_status`(`DUPLICATE_DOCUMENT` 409, `UPLOAD_LIMIT` 413). 인증·문맥의 `IndexerError`는 기존 상태 유지(범주는 상태에서). 저장소 `not_found`는 그대로, 그 밖의 저장소 오류·처리되지 않은 예외는 `INTERNAL_ERROR` 500(요청 ID 포함).
- 테스트: 기존 경로만 검증하던 `test_pdf_page_expansion`·`test_table_expansion`·`test_embedding_quality` 삭제, `chunking`·`IngestionService`·`make_graph`·`PublishedRetrieval`·서버 설정·기존 `create_app`에 기대던 사례 삭제(`test_native_documents` 30, `test_chunking_regressions` 41 → `test_split_and_parser_regressions`, `test_visual_relations` 4, `test_xlsx_ranking_policy` 2 → `test_search_limits`, `test_parser_contract` 3, `test_paddle_vl` 3, `test_office_inspection` 2). `test_xlsx_accuracy`는 `NativeExtractor`를 직접 호출하도록 바꾸고 청크 단언·청크 전용 사례 2개를 뺐다. `test_observability_log`의 비밀 필드 목록은 테스트 안에 둔다. 새 `test_api_ingestion`(11 × 메모리·PostgreSQL: 문맥 포함 업로드 → 진행 상태 → 게시, 문맥 없음·잘못된 JSON·`actor` 없음·쿼리 문맥·잘못된 `tags` 422, 세션 없음 401, 상한 413, 접근 불가와 미존재의 동일 404(진행 상태·제어·원본), 일시 중단·재개·재시도 받는 상태, 승인 대기는 `cancel`만(변경 이력 포함), 원본 제공 소유자·Manager 허용·타 사용자 404(승인 대기 중), 삭제 = 취소·삭제 후 404·재업로드 허용, 중복 409·`allow_duplicate`, 주입 없는 앱의 메모리 저장소 `/health`).
- 화면(`apps/web`): 이번에 고치지 않는다. `npm run build`(TypeScript 검사 + Vite)는 통과하지만 api-web 단계까지 다음 화면은 동작하지 않는다(엔드포인트 404 또는 문맥 없음 422): 문서 업로드·목록·작업 진행(`IngestionDocuments`·`ProcessProgress`, `/v1/ingest`는 `context`·`collection_id` 필요, `/v1/ingestion-documents`·`/v1/ingest/{d}/jobs/*`·`/v1/processing-options` 삭제), 원본 열기·문서 삭제(`X-Request-Context` 필요), 이미지 검토(`VisualAssets`), XLSX 구조·조인·질의(`XlsxStructure`·`XlsxJoin`·`TableRelations`), 검색·답변(`DocumentChat`, `/v1/retrieve`·`/v1/ingest-chat`·`/v1/chat/options`·`/v1/ingest-index-versions`), 서버 설정·파서/임베딩 모델(`ServerSettings`·`ParserModels`·`EmbeddingModels`, `/v1/settings`·`/v1/parser-profiles`·`/v1/embedding-profiles`·`/v1/ingest-index-*`). 로그인·삽입 토큰 교환은 동작한다.
- 검증: ruff 통과, `import apps.api.main` 통과, 계약 대조 차이 2(`Document.owner`, `DocumentStatusView: extra warnings`, 의도). DB 없이 853 통과·177 건너뜀, PostgreSQL 17 포함 1029 통과·1 건너뜀. `npm run build` 통과.
- 남은 일: 화면 연결과 문서 목록·승인 검토·재처리 API(api-web 단계), `DocumentChangeEvent`의 `reason`, 상위 → 하위 문서 색인과 포함 원본 판정, 운영 compose의 PostgreSQL·`ingest-worker` 서비스, 쓰이지 않게 된 의존성(`langgraph`·`langgraph-checkpoint-sqlite`·`langchain-core`·`langchain-qdrant`·`langsmith`) 정리, 기존 구조 문서(`docs/implementation/01-architecture-pipeline.md`·`02-contracts-api-web.md`)의 삭제 모듈 설명 갱신.

### 리뷰 반영: R01–R07 (승인 재개·판별 재시도·판별 범위·일시 중단 경합·게시 확정·파서 결과·제어 이력)
- 모두 재현 테스트(`tests/test_ingestion_recovery.py`, 메모리·PostgreSQL)로 실패를 확인한 뒤 고쳤다.
- R01 승인 재개 신호: `SecurityService(transaction=...)`(조립 시 `stores.db.transaction`). `decide`가 승인 기록과 `on_approved`(`extracting` 전환·`extract` 등록)를 한 트랜잭션에 쓴다. 재개 신호 실패 시 승인도 남지 않아 같은 요청을 다시 받을 수 있다.
- R02 판별의 일시 오류: `AssessmentRequest.defer_transient`·`SecurityService.assess(defer_transient=)`. 업로드 판별 작업이 마지막 시도가 아니면(`RetryPolicy.next_available_at`이 남음) `GatewayAssessor`가 재시도 가능한 오류(모델 결정·호출)를 기록하지 않고 작업에 올려 작업 재시도(3.12)로 다시 실행한다. 마지막 시도만 최종 판별 실패를 기록해 승인 대기가 된다. 이미 기록한 단위는 재사용한다. 질문·직접 열람 판별은 그대로 게이트웨이 재시도 후 최종 실패.
- R03 판별 범위: PDF 텍스트 계층 읽기가 이미지 객체를 그리는 쪽을 `notes.image_pages`로 남기고, 그 쪽과 그림 블록이 있는 단위는 `unconfirmed_ranges`(이미지 자체는 판별하지 않음). `extract`가 추출한 내용으로 미확인 단위를 더한다(R03-1·R08에서 바뀜, 아래). `partial`은 기본 게시를 막지 않는다.
- R04 일시 중단·재개 경합: 작업자가 `paused`/`queued`로 작업을 내려놓을 때 처리 상태 행을 잠그고(`get_processing_state(lock=True)`) 그때의 일시 중단 여부로 상태를 정한다. `set_pause`는 같은 행을 잠그므로 재개와 직렬화된다.
- R05 게시 확정: `PostgresPublicationStore.commit`이 보안 상태 행을 `FOR SHARE`로 잠가 확정이 끝날 때까지 판별·결정 기록이 기다린다. 최초 게시는 활성 포인터 `INSERT ... ON CONFLICT DO NOTHING`이 비교 후 교체 역할을 하며, 동시에 확정한 쪽은 `GENERATION_MISMATCH`.
- R06 파서 결과: 시도별 불변 키(`raw/{job}/attempt-{fencing_token}/layout.json`)에 저장하고 임대 확인과 함께 작업의 `progress`(새 열, `JobStore.save_progress`)에 참조를 확정한다. 다음 시도는 확정된 참조만 재사용한다. 파서 호출 중에는 `JobContext.keep_alive()`가 임대를 갱신한다.
- R07 제어 이력: 받아들인 제어 요청의 `DocumentChangeEvent`를 상태 변경과 같은 트랜잭션에 기록한다. 거부된 요청은 기존처럼 따로 기록한다.
- 검증: ruff 통과. PostgreSQL 17 포함 1047 통과·1 건너뜀.
- 남은 점: 최초 게시 동시 확정은 전용 동시성 테스트가 없다(코드 경로만 확인). 보안 결정(`states` → `processing` 잠금)과 게시 확정(`processing` → `states`)의 잠금 순서가 반대지만, 결정의 처리 상태 잠금은 `assessing_security`일 때만 생기고 그때는 게시 작업이 돌지 않는다.

### 리뷰 반영: R03-1, R08–R11과 작업자 동시성 재점검
- 재현 테스트(`tests/test_ingestion_recovery.py`)로 모두 실패를 확인한 뒤 고쳤다. PostgreSQL 동시성 사례는 두 연결(스레드)로 실제 잠금 대기를 만든다.
- R03-1·R08 판별 범위 갱신: `SecurityStore.set_coverage`를 `widen_coverage(document_id, ranges, fence)`로 바꿨다. 같은 트랜잭션에서 보안 상태를 잠그고 작업 차단 토큰을 확인한 뒤(`STALE_WORKER`) 미확인 범위를 **더하기만** 한다. 최초 판별의 미확인 범위는 파서가 아무것도 찾지 못해도 해제하지 않는다. 판별되지 않은 항목·그림 단위에 더해 파서의 `failed_pages`·`unavailable_pages`도 미확인으로 넣는다. 미확인 범위 해제는 실제 판별이 그 범위를 덮는 경로에서만 한다(이 브랜치에는 없음).
- R09 세대 쓰기 경계: `_preparing`이 세대 임대 행을 먼저 잠그고 그 뒤에 세대 상태를 `FOR UPDATE`로 읽는다. 봉인을 기다린 쓰기는 `GENERATION_NOT_PREPARING`. `DatasetStore`도 같은 경계를 쓴다.
- R10 D-10: `UploadRequest.collection_id`는 선택값. `upload_collection`이 명시값은 허용 범위 검증(범위 밖 `INVALID_REQUEST`), 생략은 서로 다른 허용 컬렉션이 정확히 하나일 때만 그 컬렉션, 그 외(복수·빈 목록·목록 없음)는 `INVALID_REQUEST`. API `collection_id` 파트도 선택. 기본 컬렉션 설정은 두지 않는다.
- R11 제어 요청 직렬화: `DocumentStore.lock_for_change`(문서 행 `FOR UPDATE` → 처리 상태 행 `FOR UPDATE`)를 제어 요청 트랜잭션의 처음에 잡고 그 상태로 판정한다. 사용자 요청의 전이는 `transition(..., exact=True)`로, 이미 목표 상태여도 기대 상태가 아니면 `PHASE_MISMATCH`(작업자의 멱등 재시도와 구분). 승인 재개(`on_approved`)도 처리 상태를 잠근 뒤 판정한다.
- 재점검에서 추가로 고친 것:
  - 삭제 후 객체 잔존: 객체 저장소에는 차단 토큰이 없으므로 `JobContext.put_object`가 쓰기 뒤에 문서 삭제 여부를 다시 보고, 삭제됐으면 방금 쓴 객체를 지우고 작업을 `cancelled`로 멈춘다(삭제 작업이 이미 키 목록을 지난 경우). 파서 결과의 `progress` 확정이 실패하면 그 시도 전용 키를 지운다.
  - 임대 갱신: 파서 호출에만 있던 `keep_alive`를 작업자 루프가 모든 처리기에 적용한다(보안 판별의 단위별 모델 호출, 모델 적재 포함). 임대는 프로세스가 멈췄을 때만 만료된다. `extract`는 세대 봉인 전에 작업 임대를 확인한다.
  - 일시 중단 중 작업 등록: `enqueue`가 처리 상태 행을 `FOR SHARE`로 읽어 진행 중인 일시 중단·재개를 기다린 뒤 `paused`/`queued`를 정한다.
  - 정리 작업 교착: `claim`의 만료 임대 회수·재시도 대기 해제가 행을 `job_id` 순서로 `FOR UPDATE SKIP LOCKED` 잡는다. 문서 작업 트리를 바꾸는 취소·일시 중단과 잠금 순환을 만들지 않는다.
- 잠금 순서(PostgreSQL): 문서 행 → 처리 상태 행 → (보안 상태) → 작업 행. 제어 요청은 문서 행 `FOR UPDATE`, 작업자 쓰기는 `FOR SHARE`로 같은 순서를 따른다.
- 한계: 메모리 저장소는 전역 잠금으로 모든 트랜잭션이 직렬이어서 경합을 드러내지 못한다. 경합 검증은 PostgreSQL 사례가 맡는다. 모델 저장소 쓰기는 작업 차단 토큰이 아니라 세대 임대로 보호된다(작업 임대를 잃은 시도는 봉인 전 확인에서 멈추며, 남은 `preparing` 세대는 게시되지 않는다).
- 검증: ruff 통과. PostgreSQL 17 포함 1066 통과·1 건너뜀. 동시성 관련 테스트 3회 반복 통과.

### 리뷰 반영: R12, R13, R11-1
- 재현 테스트로 셋 다 확인 후 수정. R13·R11-1은 직전 수정에서 생긴 문제, R12는 그 전부터 있던 문제.
- R12: `delete_document` 작업은 문서의 일시 중단과 관계없이 `queued`로 등록한다(메모리·PostgreSQL). 일시 중단 문서의 취소도 삭제까지 진행된다.
- R13: `enqueue`가 문서 행을 `FOR SHARE`로 먼저 잠근 뒤 처리 상태 행(`FOR SHARE`)을 읽고 작업을 넣는다. 외래 키 검사가 처리 상태 행 뒤에 문서 행을 잡던 역순이 없어져 문서 행 → 처리 상태 행 → 작업 행 순서를 지킨다.
- R11-1: `transition(exact=True)`가 공통 판정 `next_processing`까지 전달된다(메모리·PostgreSQL).
- 검증: ruff 통과, PostgreSQL 17 포함 1071 통과·1 건너뜀, 동시성 테스트 2회 반복 통과.

## feat/search-index

검색 색인·게시 채널·검색 서비스·데이터셋 질의(그룹 2 P-06–P-12, P-13 기본, P-14, P-15, P-17 저장 측, P-18 색인 측). 기준(사용자): 새로 구축, 기존 코드·데이터 호환과 이전 없음(1-A `LegacySnapshot`·P-01·P-02 변환기·기존 산출물 이전은 해당 없음).

### 계약 타입
- `contract/search.py`: 5.1 `Representation`·`RepresentationMembership`·`EmbeddingRecord`, 5.2 `ChannelExecution`, 5.3 `SearchRequest`(순위 검색 `limit` ≤ 20, 모드별 필수 필드)·`SearchFilter`·`ExactMatchCondition`·`Normalization`, 5.4 `SearchResponse`(순위 검색은 이어 받기·총수 없음)·`SearchHit`·`Occurrence`·`SearchCounts`·`ExactMatchCoverage`. `contract/query.py`: 6.5 `QueryPlan`·`ColumnRef`·`TableFilter`·`FilterOperator`·조인 타입·`QueryResult`·`QueryWarning`. `contract/publication.py`: 4.4 `DocumentVisibility`.
- `TypedValue`: 숫자 값 유형(`integer`·`decimal`·`percent`·`currency`·`duration`)의 문자열 값(JSON 직렬화된 decimal)을 읽을 때 `Decimal`로 되돌린다(저장 왕복 일치).
- 계약 대조: 95개 타입, 차이 2(`Document.owner`, `DocumentStatusView: extra warnings`, 기존 의도). 새 차이 없음. `QueryPlan`·`QueryResult`는 계약 표 머리 형식이 달라 스크립트가 대조하지 않으므로 필드·필수 표시를 수동 대조했다.

### 결정 (측정·근거)
측정 환경: 로컬 Docker `qdrant/qdrant:v1.19.1`, `postgres:17`, 합성 데이터(문서 내용 없음). 목표 수치 없이 가능 여부와 경향만 본다.

- **P-11 벡터 저장 방식 → 임베딩 공간별 컬렉션.** 실측(v1.19.1): 생성 후 이름 있는 벡터 추가는 `update_collection`·`update_vectors` 모두 `400 Not existing vector name`으로 거부된다. 이름 있는 벡터로는 신규 공간 추가 때 컬렉션 재생성(전 점 재기록)이 필요하므로 구조 5.1 "신규 모델 추가"(기존 점 재기록 없음)를 만족하지 못한다. 일부 이름 벡터만 가진 점은 해당 이름 검색에서만 빠지는 것은 확인했으나 위 조건으로 제외. 공간별 컬렉션(`<prefix><embedding_contract 앞 40자>`)은 새 공간이 새 컬렉션이고, 그 공간으로 색인되지 않은 문서는 그 컬렉션에 없어 그 공간 검색에서만 빠지며, 공간 간 벡터가 섞이지 않는다. 대가: 접근 속성을 점에 복사했다면 공간 수만큼 갱신해야 하지만, 아래 결정으로 점에 접근 속성을 두지 않아 해당 없음.
- **P-08 게시 스냅샷 필터 → 후보 A(세대 소속 표식).** 점(표현 하나)마다 `publication_ids`(소속 게시 목록)를 두고, 스냅샷은 문서별 보이는 게시 ID를 PostgreSQL에 고정한다. 검색은 접근 판정을 통과한 문서의 보이는 게시 ID 집합으로 `MatchAny` 사전 필터를 건다.
  - 실측(5,000문서 × 10점, 64차원): A `MatchAny` k=10/100/1,000/5,000 게시 → 중앙값 1.8/1.8/3.4/11.3ms(필터 크기 ~0/4/35/176KiB). B(전역 순번 구간 `seq_from ≤ S < seq_to`) S=10/1,000/5,000 → 2.1/2.8/4.8ms, B + 접근 문서 집합 k=1,000 → 5.1ms. A의 재사용 표현 소속 추가(`set_payload`) 100건 224ms.
  - 결정 근거: (1) 비노출 준비가 구조적으로 성립 — 확정되지 않은 게시 ID가 붙은 점은 어떤 스냅샷에도 매칭되지 않으므로, 중단·늦은 쓰기가 활성 스냅샷을 오염시키지 않는다(P-08 항목 2·7). B는 순번 발급 후 외부 색인 반영·연속 확정 경계(`committing`)와 복구 절차가 필요하다. (2) 접근 사전 필터를 문서 집합으로 걸어야 하는 이상(아래) B도 결국 문서·게시 집합 필터가 붙어 필터 크기 이점이 줄어든다(B+집합 5.1ms ≈ A 3.4ms). (3) 스냅샷의 실행 시작 상한(항목 9)이 문서별 고정 행으로 자연스럽게 표현된다. 대가: 필터 크기가 접근 가능 게시 문서 수에 비례(5,000개 176KiB), 재사용 표현 소속 추가에 점 쓰기가 생긴다. 채택하지 않은 B는 구현하지 않았다(측정 스크립트만).
- **P-10 어휘 색인 제품 → PostgreSQL.** SQLite FTS5(`bm25_index`)는 프로세스 로컬 파일이라 여러 무상태 작업자·API가 같은 색인을 쓰는 조건(구조 1.1-3)과 PostgreSQL 사전 필터 조인을 만족하지 못한다. PostgreSQL `{search}.lexical`: `tsvector`(`simple` 구성, NFKC·소문자) — 실측: 한국어 어절이 단어 토큰으로 분리됨(`'교육혁신'`, `'대학'`); 식별자 `ABC-123`은 `'abc'`,`'-123'`로 분리되어 구문 질의가 약하므로 식별자는 접힌 원문(`folded`)의 부분 문자열 채널과 `identifiers` 배열로 찾는다. 질의는 게시 소속·표현 속성과 같은 SQL에서 조인해 후보 생성 전에 범위를 적용한다. 순위 규칙은 PoC `bm25_index`를 엔진 독립 모듈 `search/lexical_rules.py`로 옮겼다(어절·식별자 구문·식별자/긴 어절 부분 문자열·짧은 어절 접두·한국어 부분 일치 trigram → RRF → 질의 포함 정도 재채점 → 식별자 우선). 메모리 저장소는 같은 규칙을 SQLite FTS5(인메모리, 범위 표 조인)로 실행한다(테스트·개발). 실측(5만 항목): 어절 질의 문서 범위 10/1,000/5,000 → 9/140/396ms, 부분 문자열 17–24ms(성능 목표 없음; 넓은 범위에서 `ts_rank` 정렬 비용이 커짐 — 기록만).
- **P-12 접근 사전 필터·즉시 차단 → 색인에 접근 속성을 복사하지 않음.** 매 검색 호출에서 스냅샷 문서를 현재 값으로 `access.filter_allows`(새 함수, `AccessFilter` 적용: 삭제·앞단 범위·승인·소유자/타 문서 권한·상위 문서·제외 ID는 현재 값, 질문 범위 태그·컬렉션은 스냅샷 값)로 거른 뒤 남은 문서의 보이는 게시 ID 집합이 모든 채널의 후보 생성 조건이 된다. 근거: 반영 지연이 없으므로 삭제·승인 대기 전환·접근 태그 변경이 다음 호출부터 즉시 차단되고(색인 쓰기 없음), "반영 버전" 관리와 `excluded_document_ids`의 색인 지연분이 필요 없다(실행 중 제외분만 남음). 대가: 호출마다 스냅샷 문서 수에 비례하는 PostgreSQL 읽기와 필터 크기.
- **C-4 기본 게시:** 어휘 채널은 필수(`required = true`), 임베딩 공간별 Dense 채널은 선택. 임베딩 모델이 결정되지 않으면(기본 모델 없음 등) BM25만으로 게시한다.
- **기본 유효본 필터:** 계약 5.1대로 `include_validity` 생략 시 `effective`만. 새 업로드는 개정 관계·시행일이 없으므로 `effective`로 등록한다(아래 리뷰 반영 참고).

### 표현(P-06)
- `element_types/represent.py`: `TypeBundle.represent`(필수 메서드로 등록 검사에 추가)와 문서 단위 `represent_elements`(섹션 경로·캡션 해석). `RepresentationId` = 5.1 불변 필드의 `canonical_hash`, `content_hash` = 본문·종류·규칙 버전. 규칙(`rep-1`): 본문은 제목 경로 접두(입력 예산의 1/3) + 1,000자·100자 겹침 분할(`split_text_ranges`, `MAX_INPUT_BYTES` 이내), 머리글·바닥글·쪽 번호는 표현하지 않고 목차는 `excluded_from_fact_search`, 섹션은 제목, 격자 표는 `table_summary`(캡션·열 라벨·크기) + `table_row`(행을 `라벨: 값`으로, 1,000자 단위 묶음), 데이터셋 표는 `table_summary` + `dataset_schema`, 그림은 캡션+그림 글자. 요소 하나당 표현(문단 병합 없음). 모델 생성 종류는 만들지 않는다.
- 임베딩 입력(`search/embedding.py`): 표현 텍스트(NFC)를 공간의 `max_input_bytes`로 양끝 보존 절단, `embedding_input_hash` = 규칙(`EMBEDDING_INPUT_RULE`) + 입력의 해시. 규칙 버전은 `model_gateway.embedding_contract`에 들어간다(어댑터 이름도 이동한 클래스로 갱신 → 새 계약 해시).

### 게시(P-07, P-12, P-18 색인 측)
- 마이그레이션 `0008_search.sql`: `{model}.representations`(불변), `{model}.embedding_records`(표현 × 공간), `{publication}.memberships`(게시 × 표현, 품질·유효본), `{publication}.snapshots`·`snapshot_documents`(문서별 보이는 게시 ID와 `DocumentVisibility`), 스키마 토큰 `search`와 `{search}.lexical`.
- `PublicationStore` 확장(메모리·PostgreSQL): `record_representations`(멱등, `preparing`에서만 — 내부 신호 `PUBLICATION_NOT_PREPARING`, `representation_count` = 실제 구성원 수), `record_embedding_space`, `record_channel`(채널·공간 키로 교체), `record_embeddings`, `embedding_records`, `list_memberships`·`memberships_of`·`get_representations`, `verify_components`(봉인·근거 범위·구성원 수·필수 채널을 저장 결과로 확인, `mark_ready`가 같은 검사), 스냅샷(`capture_snapshot`·`get_snapshot`(`SNAPSHOT_EXPIRED`)·`snapshot_documents`·`visible_generation`), 보존(`retire_unreferenced`: 살아 있는 스냅샷이 보지 않는 `superseded` → `retired`; `release_publication`: 구성원 삭제 후 아무 구성원도 쓰지 않는 표현 삭제·ID 반환; `remove_document`).
- `search/indexing.py` `IndexWriter`(publish 작업이 호출): 표현·구성원 기록 → 어휘 채널(저장 항목 수 검증 후 `ready`) → 문서에 결정된 임베딩 공간마다(1.10 규칙 5: 문서의 선택 모델, 없으면 기본 모델) 기존 기록·점 재사용 → 같은 입력 해시의 벡터 복사 → 나머지만 게이트웨이 `embed_documents`(어댑터 배치 크기)로 임베딩 → 점 쓰기(게시 ID 추가) → 게시 ID별 점 수 검증. 공간 실패는 그 공간만 `failed`(오류 포함)로 기록하고 게시는 계속. 모든 쓰기가 멱등이라 재시도·재개에서 임베딩을 다시 호출하지 않는다.
- 게이트웨이: `embedding_space(decision)`(공간 계약·모델 참조·연결 버전·차원·입력 한도 — 공급자 정보는 내보내지 않음), `embed_documents`, `ModelError` 재노출.
- `delete_document` 작업: 법적 보존이 아니면 문서의 어휘·벡터 항목, 표현·구성원 삭제 후 객체 정리.
- 조립: `IngestionStores.indexes`(`SearchIndexes`: 어휘 + 선택 벡터), `datasets`; `vector_index(url)`(서버 또는 Qdrant 로컬 메모리 모드). 운영 설정 `INDEXER_QDRANT_URL`(API `Config.qdrant_url`, `ingest-worker --qdrant-url`) — 없고 PostgreSQL이면 어휘 채널만.

### 검색(P-09, P-14, P-15)
- `search/service.py` `SearchService`(내부 서비스, `Ingestion.search`; 10.2에 별도 엔드포인트가 없어 API를 추가하지 않음 — 다음 단계 `search` 도구가 사용).
  - `capture_snapshot(context, embedding_model_ids?)`: `document_search` 권한, 접근 가능 문서 전체(`access.can_access`)를 상한으로 저장소가 한 트랜잭션에서 활성 게시·스냅샷 시점 값을 고정, 질문 모델(또는 기본 모델)의 공간과 질의 인코더 버전.
  - 순위 검색: 위 사전 필터 → 어휘 1회 + 서로 다른 `embedding_contract`마다 스냅샷의 질의 인코더(`gateway.pinned`, 버전 고정)로 1회 → RRF(k=60) → 요소 단위 묶음 → 식별자 우선 → 선택적 재순위(후보 내용을 `security.ensure_assessed`(`query`, `run_id` 필요)로 판별해 제공 가능한 것만 `TaskType.reranking` 모델로; 모델이 없거나 정책상 불가, `run_id` 없음이면 건너뛰고 `reranked_count = null`). 기본값 25/5, 단일 XLSX 문서 범위 50/10. 공간 장애는 해당 `ChannelExecution.error`, 다른 채널 결과 유지. `SearchCounts`는 사전 필터 이후 후보만 센다. 섹션 필터는 같은 문서·세대의 하위 섹션까지.
  - 정확 일치: 범위 안 표현 중 글자·숫자 골격에 값이 포함된 것(식별자 `exact`는 정규 식별자 일치까지)을 순위 없이 전부 후보로 → 요소 텍스트(격자 표는 셀, 직렬화 텍스트와 중복 집계 없음)에서 정규화별 문자 대응으로 발생 위치·횟수 → `document`/`element`/`occurrence` 결과 단위, 스냅샷·조건·단위·요청자에 묶인 커서로 끝까지(`exhausted`). `expansion_values`는 세지 않는다.

### 데이터셋(P-17 저장 측)
- `ingestion/datasets.py`: 확정된 XLSX 표 영역(Excel 표 또는 사용자 확인, 머리글 있음) → `Dataset`(열 = 영역 열, 이름 = 머리글, 머리글 끝의 `(원)`·`[천원]` 등 알려진 단위만 `unit`·`scale`·`unit_source = column_header`, 아니면 숫자는 `unconfirmed`), 행 = 머리글 띠 다음(선언된 합계 행 `total`, 선언 없는 수는 `uncertain_total`, 숨김 행 표시). `extract`가 세대 임대 토큰으로 500행 묶음(`rows:<첫>-<끝>`) 적재 → `ready`, 표 요소는 `representation = dataset`(격자 셀 없음, 텍스트 = 열 구성 요약)로 바뀌고 능력 정보 재계산. 원본 추출(`native_documents`)의 영역 셀 조각에 타입 값·수식 상태와 영역 숨김 행을 추가했다.
- `DatasetStore.execute(snapshot_id, plan)`: `store/model/query.py`(계획 검사·열 해석 `QUERY_AMBIGUOUS`·결과 구성, 메모리 평가기 = 기준 의미), `store/model/query_sql.py`(PostgreSQL: 필터·집계·그룹·분포·날짜 범위·정렬·페이지를 매개변수 SQL로, 서수는 데이터셋 열 정수만). 의미: 확정 합계 제외, 숨김 행 선택, `uncertain_total` 경고, 빈 값은 `blanks`로, 숫자는 `value × scale` 1회, 단위 미확정 숫자 집계는 `QUERY_AMBIGUOUS`, 단위 혼합 `UNIT_MISMATCH`, 빈 집합은 값 없음(`count`만 0), 계산값 없는 수식은 누락 + 경고, `target_unit` 같은 단위 배율 환산, 커서(계획 해시·스냅샷에 묶임, offset 상한 없음). 스냅샷이 대상 세대를 보이지 않으면 `DOCUMENT_NOT_FOUND`, 만료 `SNAPSHOT_EXPIRED`.

- 대용량 시트(구조 방안 T4·4.3): 직접 추출 한도(`office_inspection.SheetLimits`)를 넘는 시트는 `NativeExtractor`에 넘기지 않는다.
  - 경로 선택: `routes.local`이 시트를 스트리밍으로 재서(XML 32MB 초과는 크기로 판단) 넘는 시트를 고른다. 나머지 시트는 그 시트를 뺀 패키지 사본(`xlsx_stream.write_without_sheets`)으로 직접 추출한다.
  - 균일 데이터 시트 판정: `parsing/xlsx_stream.py`가 첫 행을 모든 열에 글자가 있는 한 줄 머리글로 보고, 병합 셀과 머리글 밖 열의 값이 없는지 행 단위로 확인한다. 1차 통과에서 열별 `typed` 값 통계(`datasets.ColumnProfile`), 행 수, 표본 20행을 모은다. 영역은 `origin = uniform`(`uniform_verified`, 확정)이다.
  - 적재: `extract`가 원본을 다시 스트리밍으로 읽어 500행 묶음으로 적재한다(`stream_rows`). 빈 행은 건너뛰고 시트 행 번호는 유지한다. 지역 내용 JSON에는 머리글·표본·통계만 남는다.
  - 균일하지 않은 대용량 시트: `extraction_limit_exceeded`로 실패하고 사유를 남긴다. 분할 처리는 미구현이다.
  - 보안 판별: 업로드 판별은 머리글과 표본 행만 읽고, 그 시트는 미확인 범위(`assessment_coverage = partial`, `notes.partial_sheets`)로 남긴다.
  - 남은 일: 질의 도구의 제공 전 판별이 `checked_ranges`의 셀 전체를 한 항목으로 판별하므로, 대용량 데이터셋 집계의 판별 방식은 정하지 않았다.
  - 실측(시트 1개, 111,858행 × 31열, 시트 XML 161MB): 판별 23초, 행 변환 30초, 최대 메모리 134MiB. PostgreSQL 적재까지 끝까지 134초.

- 단위 없는 숫자(사용자 결정, 2026-12-03): 머리글에 단위가 없는 숫자(`unit_state = unconfirmed`)는 열 이름으로 단위 유무를 짐작하지 않는다.
  - 필터·그룹·정렬·집계는 원본에 적힌 숫자 그대로 계산한다.
  - 확인된 단위가 있는 값과 섞이거나 `target_unit`으로 환산할 때만 `QUERY_AMBIGUOUS`이다.
  - 집계 결과나 반환 행이 그런 숫자를 내면 결과 단위는 `unconfirmed`이고 `unconfirmed_unit` 경고가 붙는다(답에 단위를 붙이지 않음). 개수와 필터·그룹 키에는 경고가 없다.
- 질의 결과의 제공 전 판별(사용자 결정, 2026-12-03): 질의가 읽은 모든 셀(`checked_ranges`)이 아니라 결과가 제공하는 것만 판별한다(`tools.query.provided_items`).
  - 판별 대상은 대상 요소, 쓰인 열의 머리글 셀, 답이 받는 결과 보기(값·그룹·구간·반환 행)이다.
  - 집계 뒤의 행은 판별을 위해 읽지 않는다. 실측(111,858행 시트, 소득분위별 개수): 판별 입력이 셀 115,591개(읽기 116초)에서 항목 3개(4,295자)로 줄었고, 질의 도구 전체는 7.2초다.
  - 정확 일치 검색과 `read` scan의 데이터셋 셀 읽기는 그대로다.
- 목표 분석의 되묻기(사용자 결정, 2026-12-03): 문서를 읽기 전에 붙인 `ambiguity`는 가설로 다룬다(`judgment.ambiguity_holds`).
  - 목표 탐색이 끝나기 전에는 유지한다.
  - 탐색이 끝난 뒤에는 그 목표의 접근 가능한 근거가 후보를 둘 이상 언급할 때만 되묻는다.
  - 그 밖에는(예: 구절 전체가 표의 열 이름 하나) 근거로 판정한다.
  - 요구 사항의 범위 완전성과 목표 판정이 같은 규칙을 쓴다. 되묻기 후보의 근거 판정도 같은 언급 규칙(`judgment.mentions`)이다.

### 삭제·이동한 기존 모듈
- 삭제: `bm25_index`(→ `search/lexical_rules.py`·`lexical_index.py`), `search_engine`(→ `search/fusion.py`), `dense_index`(`EmbeddingClient` → `model_gateway/adapters/clients.py`, `DenseIndex` → `search/vector_index.py`), `reranker`(→ `adapters/clients.CohereReranker`, 재순위 어댑터는 `(후보 순번, 점수)`를 돌려줌), `diagnostics`(호출자 없음), `embedding_adaptation`·`representation`·`table_evidence`(기존 청크 사전 전용, 새 표현이 대체). `embedding_input`은 말단 규칙 모듈로 유지(`render_embedding` 삭제, `EMBEDDING_INPUT_RULE` 추가).
- 테스트: `test_search_engine`·`test_search_limits` 삭제(새 `test_representation`·`test_search`가 대체), `test_new_adapters`의 Dense 색인 사례 삭제·이동 클래스로 갱신, `test_split_and_parser_regressions`의 `split_cell_source` 사례 삭제. 의존 허용 목록에 `search`(contract·element_types·embedding_input·store·access·security·model_gateway), `ingestion → search·xlsx_structure`, `element_types → embedding_input` 추가, `model_gateway`에서 삭제 모듈 제거.

### 테스트
- `test_representation`(5): ID 결정성·다른 문서·내용 변경, 목차·쪽 장식, 긴 본문 분할·겹침·예산, 격자 표 요약·행 묶음, 임베딩 입력 절단·해시, 식별자·RRF·어휘 순위(전각 식별자, 한국어 부분 일치, 범위 밖 제외).
- `test_search`(12 × 메모리·PostgreSQL, 실제 게이트웨이 + 결정적 가짜 임베딩/재순위 공급자 + Qdrant 로컬 모드 또는 `INDEXER_TEST_QDRANT_URL` 서버): 게시 → 채널·기록·검색, 같은 입력 벡터 재사용(임베딩 호출 0), 승인 대기·타 사용자 문서 비노출과 건수, Manager 열람, 스냅샷 요청자 고정, 삭제·승인 변경 즉시 차단(색인 그대로) 후 삭제 작업 정리, 스냅샷 세대·상한 고정(재처리 세대 2), 보존 정리, 정확 일치(문서 1·요소 1·발생 2, 커서·`CURSOR_INVALID`, 문서 단위), 식별자 우선, 공간 격리·공간 장애 `error` + 어휘 유지, 게시 중 공간 실패 기록, 재순위 전 판별·모델 없음 생략, 요청 검증.
- `test_dataset_query`(4 × 메모리·PostgreSQL, 실제 XLSX 업로드): 적재·타입 값·합계/숨김 행·`ready` 이후 쓰기 거부·표현 종류, count/sum/filter/blanks/average/group/단위 미확정 `QUERY_AMBIGUOUS`/단위 환산/plan_hash 재현, distribution·date_range·rows 정렬·커서, 열 모호성·스냅샷 밖 세대·조인 미지원.
- 검증: ruff 통과, 계약 대조 차이 2(기존 의도), `import apps.api.main` 통과. DB 없이 864 통과·193 건너뜀, PostgreSQL 17 포함 1056 통과·1 건너뜀, `test_search` 실제 Qdrant v1.19.1 서버 + PostgreSQL 24 통과.

### 남은 일
- 조인 질의(`ApprovedJoin`·`MappedJoin`)와 격자 표 대상 질의(`CAPABILITY_UNAVAILABLE`), 질의 입력의 제공 전 판별(실행기, 그룹 3), 열 머리글 외 단위 출처(캡션·주석), `is_identifier` 판정.
- 문서 개요의 능력 정보(`search_channels`)는 추출 때 봉인되어 `index_pending`으로 남는다 — 채널 상태의 원천은 게시 목록이며, 능력 정보를 게시 시점 값으로 읽는 경로는 도구 단계에서 정한다.
- 개체(`entity`) 채널·L1 개체 색인(P-16), 일반 태그의 색인 측 갱신은 색인에 속성을 두지 않으므로 해당 없음(스냅샷 값 사용).
- 판별 항목 일치: 질문 중 재순위 판별 항목(요소 단위)이 업로드 판별 항목(블록 단위, 위치 필드 차이)과 키가 달라 이미 판별된 내용도 질문 때 다시 판별된다(정확하지만 모델 호출 증가). 항목 키 규칙 통일은 보안 판별 쪽 후속.
- 보존 작업의 주기 실행(재시도 작업 종류)과 스냅샷 보존 기간 값(C-5 확인 필요; `expires_at` 없는 스냅샷은 계속 참조로 남음), 컬렉션 접두어별 Qdrant 운영 배포(compose).
- 넓은 문서 범위에서 PostgreSQL 어절 순위 질의 비용(측정 기록만), 공간별 컬렉션의 payload 색인 외 튜닝.

### 리뷰 반영: 검색 R01–R10
- 재현 테스트(`tests/test_search_review.py`, `tests/test_query_review.py`, 메모리·PostgreSQL)로 열 건 모두 실패를 확인한 뒤 고쳤다.
- R01 정확 일치: 검색 표현 색인 대신 범위 안 문서 세대의 원본 내용을 모두 읽는다(요소 본문, 격자 표 셀, 데이터셋의 열 이름과 모든 행). 데이터셋 요소의 본문(생성된 열 요약)은 발생으로 세지 않는다. 데이터셋이 준비되지 않았거나, 검색 값이 들어 있을 수 있는 근거 종류(`TEXT_EVIDENCE`: 본문·표 값·차트 값·이미지 속 글자·양식 값·수식·데이터셋 행·첨부)가 완전히 추출되지 않은 단위(`may_contain ≠ no`)는 `unconfirmed_ranges`로 두고 범위 완전성 `partial`, 채널 결과 `partial`. 이미지 속 글자를 읽지 않은 현재 문서는 대부분 `partial`이 된다(계약 3.5: 검출되지 않았다고 `no`로 두지 않음). 표현 종류 조건은 원본 검사에 적용하지 않는다.
- R02 정규화·발생: 정규 결합 단위(시작 문자 + 결합 부호·한글 중성/종성 자모)마다 정규화해 분해된 한글도 문자열 전체처럼 합쳐지고, 출력 문자마다 원본 범위 `[start, end)`를 유지한다. 같은 원본 위치는 값·조건이 여러 개 맞아도 한 번만 센다.
- R03 게시 소속: Qdrant `publication_ids` 읽기-수정-쓰기를 공간별 소속 잠금 아래에서 한다. 같은 프로세스는 같은 클라이언트의 색인 객체끼리 잠금을 공유하고, PostgreSQL 저장소 조합은 별도 연결의 advisory lock(`Database.advisory_lock`, `postgres_membership_lock`)을 설치해 작업자 프로세스 사이도 직렬화한다. 보존 정리도 같은 잠금을 쓴다.
- R04 재순위 입력: 재순위 모델에는 검색 표현이 아니라 제공 전 판별을 받은 요소 내용(`rerank_text`: 판별 항목의 값 — 격자 표는 셀 값, 그 밖은 요소 본문)만 보낸다.
- R05 채널 상태: 게시 목록의 채널 상태로 대상을 나눈다. 해당 채널·공간이 없는 게시는 대상이 아니며(모두 없으면 `not_applicable`), `ready` 게시만 검색하고, `failed`·`pending` 게시가 있으면 `partial`(오류 포함), `ready`가 없으면 `error`. 공간 컬렉션이 없으면 빈 결과가 아니라 오류(`SpaceMissing`).
- R06 커서: 마지막으로 반환한 행의 정렬 키(문서·첫 쪽·요소)를 커서에 담는다. 접근 변경으로 앞 결과가 빠져도 뒤 결과를 건너뛰지 않는다.
- R07 구조 질의 단위(위임 작업): 숫자 필터·그룹·분포·정렬도 6.5 단위 검증을 적용한다. 서로 다른 확정 단위 `UNIT_MISMATCH`, 미확정과 다른 것의 혼합 `QUERY_AMBIGUOUS`, 열 전체가 미확정이면 `unconfirmed_unit` 경고와 함께 비교(헤더에 단위 없는 연도·코드·수량 열을 막지 않기 위한 구현 결정). 필터 피연산자에 단위가 없으면 열 단위를 따른다. PostgreSQL 그룹·분포를 숫자 값으로 묶어 메모리와 같게 하고(1과 1.0은 한 그룹), 정렬 동률은 행 순서로.
- R08 식별자 보호: 순위 결합은 자르지 않고, 요소 단위로 묶고 식별자 우선을 적용한 뒤 `retrieval_top_n`으로 자른다.
- R09 구조 질의 입력 범위(위임 작업): `QueryResult.checked_ranges`(조건·연산이 읽은 범위 안의 모든 행, 일치하지 않은 행 포함)를 추가했다. `source_ranges`는 결과가 쓰는 일치 행 그대로. 6.5 표에 없는 필드.
- R10 재순위 실패: 재순위 모델 오류·잘못된 응답에도 판별을 통과한 후보를 검색 순서대로 돌려주고 `reranked_count = null`, `SearchResponse.rerank_error`에 오류를 담는다(계약 5.5에 없는 구현 필드, 계약 대조 허용 차이에 추가). 반환 수는 재순위를 실제로 했을 때만 `rerank_top_n`으로 제한.
- 계약 대조 허용 차이: `SearchResponse: extra rerank_error` 추가.
- 검증: ruff 통과, PostgreSQL 17 포함 1127 통과·1 건너뜀.
- 사용자 확인 필요로 남긴 것(리뷰 4절): 기본 유효 상태에 `unknown` 포함(계약은 `effective`), 임베딩 입력 잘림 범위 기록 미구현, 게시 전략 후보 B는 측정 스크립트만.

### 리뷰 4절 결정 반영
- **유효 상태 `unknown` 제거(이행 잔재):** `unknown`은 유효 상태를 알 수 없는 문서(구버전 문서 이행) 용도인데, 이행을 하지 않기로 하면서 지웠어야 할 업로드 기본값(`upload.py`)과 모델 기본값(`BuildOptions.validity`)에 남아 있었다. 새 업로드는 `effective`, 모델의 `revision`은 문서 값을 그대로 쓴다. 기본 검색은 계약대로 `effective`만. `Validity.UNKNOWN` 열거값은 계약 타입이라 남기지만 만드는 경로는 없다.
- **임베딩 입력 처리(사용자 결정):**
  - 공통 검색 표현은 임베딩 모델과 무관하게 문서 구조·의미 단위로만 만든다. 공통 바이트 한도(`MAX_INPUT_BYTES` 3,800)를 없앴다. 본문은 제목 경로(잘림 없음) + `CHUNK_CHARS` 의미 단위·겹침, 표 행은 `ROW_GROUP_CHARS` 묶음, 표 요약도 자르지 않는다. 표현 규칙 `rep-2`.
  - 공간별로 모델 설정의 실제 입력 한도(`max_input_bytes`, UTF-8 바이트; 설정이 없으면 제한 없음 — 어댑터의 3,800 기본값도 없앰)를 적용한다. 한도를 넘는 표현은 그 공간에서만 낱말 경계로 겹침 없이 이어지는 부분으로 나누고(내용 절단 없음, `search.embedding.embedding_parts`), 부분마다 벡터 하나를 배치로 임베딩한다. 입력 규칙 `representation-parts-v2`(공간의 `embedding_contract`에 포함).
  - 표현과 공간별 벡터는 1:N. 점마다 부분 번호·부분 수·표현 NFC 본문의 문자 범위(`char_start`, `char_end`)와 부분 입력 해시를 둔다. `EmbeddingRecord`는 공간마다 표현당 하나이며 `embedding_input_hash`는 부분 해시 목록의 해시. 표현은 모든 부분이 있을 때만 그 공간에 있는 것으로 보고(`stored`/`existing`/`count`), 채널은 모든 표현이 모든 부분을 가질 때만 `ready`. 벡터 재사용은 부분 입력 해시 단위.
  - 검색: 같은 공간의 부분 벡터는 Qdrant `representation_id` 그룹(가장 높은 부분)으로 표현당 하나로 합친 뒤 RRF에 넣는다. 질의가 공간 한도를 넘으면 같은 방식으로 나눠 각 부분으로 검색하고 표현별 최고 점수로 합친다.
- **게시 전략(사용자 결정):** 후보 A(게시 ID 소속) 확정, 후보 B는 구현하지 않는다. 문서별 세대를 고정하는 스냅샷 검색과 기존 벡터 재사용을 유지한다. 동시성: 소속 갱신·정리는 공간별 소속 잠금(위 R03), 늦은 쓰기는 소속 잠금 안에서 게시 상태를 다시 확인해 중단·은퇴(`aborted`·`retired`, 정리 대상) 게시면 쓰지 않는다(`upsert(accepts=...)`); 색인 삭제(`remove`)도 같은 잠금 아래. 주기적 보존 정리 실행은 아직 없다.
- 검증: ruff 통과, PostgreSQL 17 포함 1132 통과·1 건너뜀.

### 리뷰 반영: 검색 2차(R01-1, R02-1, R03-1, R07-1, R08-1, R09-1, R11–R15)
- 재현 테스트(`tests/test_search_review2.py`, `tests/test_query_review.py`, 메모리·PostgreSQL)로 모두 실패를 확인한 뒤 고쳤다. R07-1·R09-1은 위임 작업.
- R01-1 데이터셋 정확 일치: 데이터셋 표 요소가 원본 머리글 셀을 `cells`에 유지한다(계약 2.5 "`cells`는 머리글만"; 표 크기는 원래 표 그대로, 0행 = 표 첫 시트 행). 정확 일치는 이 머리글 셀과 행 값만 읽고, 머리글을 합친 열 이름·요소 본문은 읽지 않는다. 위치는 표 좌표(데이터 행 = `source_row` − 표 첫 행)와 발생마다 시트 셀(`source_location.a1_range`, 예 `A5`).
- R02-1 정확 식별자: 명시한 식별자는 형식과 무관하게(ABC123, 20260001 포함) 요청한 정규화만 적용한 문자열로 비교하고, 더 긴 식별자 안(앞뒤 글자·숫자, 또는 글자·숫자가 이어지는 `-._/`)이 아닌 온전한 토큰만 센다. 순위 검색의 식별자 추정 규칙(`lexical_rules`)과 분리.
- R03-1 문서 삭제와 늦은 쓰기: `remove_document`도 공간별 소속 잠금 아래. 늦은 쓰기 확인은 `PublicationStore.writable(publication_id, fence)` — 문서 삭제 여부, 게시 정리(`aborted`·`retired`), 작업 임대를 잠금 안에서 확인.
- R07-1 단위(위임): 로더가 머리글로 뜻이 분명한 단위 없는 숫자 열만 `unit_state = not_applicable`로 둔다 — 머리글 끝이 번호·코드·순번·연번·ID·No·Code·Number이고 모두 정수(식별자 열, `is_identifier = true`), 또는 연도·년도·Year이고 모두 1000–9999 정수(연도). 그 밖의 단위 없는 숫자는 `unconfirmed`로 남고, 단위에 의존하는 연산(숫자 필터·그룹·분포·정렬)은 열 전체가 미확정이어도 `QUERY_AMBIGUOUS`(집계와 같은 오류). 이전의 `unconfirmed_unit` 경고 경로는 없앴다.
- R08-1 식별자 보호: 요소로 묶을 때 그 요소의 모든 표현 본문으로 질의 식별자 포함을 판정한다. 재순위 뒤에도 판별을 통과한 식별자 후보가 앞에 온다(재순위가 자르거나 뒤로 보내도).
- R09-1 입력 범위(위임): `checked_ranges`·`source_ranges`를 사용한 열로 제한한 셀 범위(`ElementRef` + `CellRange`, 연속 행·열 구간; 모든 열이면 `row_range`)로 기록한다. 필터 열은 범위 안 행 전체, 연산 열(집계·그룹·정렬 키)은 일치 행, `rows`는 반환 페이지의 나머지 열까지.
- R11 공급자 길이 초과: 게이트웨이가 길이 초과 응답(400/413/422 + 길이 관련 메시지)을 `INVALID_REQUEST`(`details.reason = input_too_long`)로 구분한다. 색인·질의는 보낸 입력 중 가장 긴 것의 절반을 새 한도로 배워 공간별로 저장하고(`model.space_input_limits`, 낮추기만, `lower_space_input_limit`) 그 한도로 다시 나눈다(64바이트 미만은 실패). 이후 색인·재시도는 저장한 한도를 처음부터 적용해 같은 부분을 만든다. 공급자의 무통보 절단은 감지할 방법이 없어, 등록된 모델 한도로만 막는다(OpenAI 호환 API는 초과 입력을 거부한다).
- R12 질의 배치: 게이트웨이 `embed_texts(..., query=)` 하나의 배치 규칙으로 문서·질의 모두 어댑터 `batch_size`만큼 나눠 호출(인코더 구분 유지).
- R13 공간 생성: `ensure_space`를 소속 잠금 아래에서 하고, 생성이 "이미 있음"으로 실패하면 다시 확인해 차원을 검증한 뒤 재사용.
- R14 재순위 직전 접근 재판정: 판별을 마친 뒤 모델 호출 직전에 입력 문서마다 현재 값으로 사전 필터(`filter_allows`)를 다시 적용해 통과한 문서만 보낸다.
- R15 같은 공간의 모델: 스냅샷은 선택한 모델 ID를 모두 유지하고(같은 `embedding_contract`여도), 검색만 공간별로 한 번 실행.
- 검증: ruff 통과, PostgreSQL 17 포함 1151 통과·1 건너뜀.

### 리뷰 반영: 검색 3차(R11-1, R09-2, R16, R17)
- 재현 테스트로 모두 실패를 확인한 뒤 고쳤다(R09-2는 위임 작업).
- R11-1 분할 계획 고정: 표현·공간별 분할 계획을 기록과 함께 고정한다(`model.embedding_records.split_bytes`, `PublicationStore.embedding_splits`; 기록한 한도로 다시 나눠 `embedding_input_hash`가 재현되지 않으면 `INTERNAL_ERROR`). 재시도·이후 게시는 기록한 계획을 그대로 쓰고, 학습해 낮춘 한도는 새 계획에만 적용한다(고정된 계획의 길이 오류는 다시 나누지 않고 공간 실패). 완전한 색인은 조각 수·입력 해시·문자 범위가 계획과 모두 같을 때만(`StoredRepresentation.matches`); 다른 계획의 조각은 덮어쓰고, 계획보다 많은 조각은 지운다.
- R17 실행별 질의 분할: 학습한 한도를 학습 시각과 함께 남기고(`model.space_input_limits.learned_at`) 질의는 스냅샷 생성 시각까지 학습된 한도만 쓴다. 실행 중 길이 오류는 그 스냅샷의 한도로 기록하고(`model.snapshot_input_limits`) 공간 한도도 낮춰 이후 스냅샷·새 계획에 반영한다.
- R09-2 구조 질의 좌표(위임): 공통 변환 모듈 `store/model/coordinates.py`(`table_origin`, `table_row`, `table_column`, `sheet_cell`)를 정확 일치(`dataset_occurrences`)와 구조 질의가 함께 쓴다. `source_ranges`·`checked_ranges`는 표 좌표(머리글 포함 0행 = 표 첫 시트 행)의 행·열 구간이며, 행은 `source_row`에서, 열은 원본 열 문자에서 계산한다. 숨김·합계 행 제외로 구간이 나뉠 수 있다.
- R16 어휘 색인 늦은 쓰기: 어휘 항목 쓰기를 게시의 쓰기 보호 트랜잭션(`PublicationStore.write_guard`: 문서 행 공유 잠금·삭제 확인, 게시 `preparing`, 작업 임대)에서 한다. 어휘 테이블은 표현에 외래 키(삭제 시 연쇄)를 둔다. 메모리 어휘 색인도 공유 메모리 트랜잭션 안에서 쓰고 지운다.
- 검증: ruff 통과, PostgreSQL 17 포함 1160 통과·1 건너뜀.

### 리뷰 반영: 검색 4차(R11-2, T01, R18–R21)
- 재현 테스트로 확인 후 수정(T01은 결함이 아니라 빠진 회귀 테스트 — 작업자 중단·임대 만료·재시도로 분할 계획·입력 해시·게시 소속 유지를 검증하도록 보강).
- 확인 중 알게 된 점: 공간 색인의 일반 예외는 그 공간의 실패로 기록되고 게시는 계속된다(1.10 규칙 5). 재시도 복구 경로는 작업자 중단(임대 만료 후 재선점)에서 생긴다.
- R11-2 복구 시 소속: 계획과 다른 조각을 다시 쓸 때 `PublicationStore.member_publications`(정리되지 않은 게시의 구성원)로 기존 소속을 복원한다. 중단·은퇴한 게시는 복원하지 않는다.
- R18 정리와 신규 게시 경합: 색인 정리는 삭제하는 경계에서 다시 미사용 여부를 확인한다(`SearchIndexes.remove(ids, unused)`; 벡터는 공간별 소속 잠금 안에서 `unused_representations`, PostgreSQL 어휘는 삭제 문장 자체의 `NOT EXISTS` 구성원 조건). 새 게시가 다시 쓴 표현은 남는다. 어휘 테이블은 표현 외래 키로 표현 삭제와 같은 트랜잭션에 지워진다.
- R19 결과 경계 재판정: 순위 검색·정확 일치 모두 결과를 만들기 직전에 문서를 현재 값으로 다시 판정하고, 빠진 문서는 결과·건수(검색·재순위·일치·검사 문서 수)·채널 범위에서 함께 뺀다.
- R20 스냅샷 상한: 스냅샷 생성 트랜잭션 안에서 문서·보안 상태 행을 공유 잠금으로 묶고 각 문서의 접근을 다시 판정한다(`capture_snapshot(..., accessible)`). 목록 수집 뒤 접근을 잃은 문서는 들어가지 않는다.
- R21 연결 풀: 공간별 소속 잠금은 프로세스 내부 잠금을 먼저 잡고(대기자는 DB 연결을 쓰지 않음) 그다음 DB advisory lock을 잡는다. advisory lock은 풀 밖의 전용 연결(`Database(lock_connect=...)`, `from_url`은 직접 연결)에서 기다린다.
- 검증: ruff 통과, PostgreSQL 17 포함 1169 통과·1 건너뜀.

### 리뷰 반영: 구조 질의 R22–R24 (위임 작업, 결과 검증)
- R22 타당: 두 저장소가 같은 텍스트 비교 규칙을 쓴다 — NFKC → `str.isspace` 공백 29자 목록으로 양끝 제거 → 소문자(PostgreSQL은 `lower(... COLLATE pg_c_utf8)`, 서버 로케일과 무관한 코드 포인트 비교; Python은 문자별 `lower`, U+0130만 `i`로 맞춤. PostgreSQL 17 전 코드 포인트 대조). PostgreSQL에 완전한 대소문자 접기가 없어 `casefold`는 쓰지 않는다(`ß`와 `ss`는 다른 키). 빈 값 판정도 같은 공백 목록. 문자열 정렬은 코드 포인트 순.
- R23 부분 타당: 커밋된 코드에서 PostgreSQL 빈 값 그룹은 하나뿐이었고(중복 빈 값 그룹은 재현되지 않음), 실패 원인은 탭·NBSP를 텍스트로 본 R22의 공백 규칙이었다. 빈 값의 그룹 키를 `''` 하나로 두는 정리는 함께 반영.
- R24 타당: 계약 6.5대로 단위와 무관한 연산(`rows`, `count`, 문자열 분포 등)은 수행하고, 필터가 범위 안 단위 미확정 값을 읽거나 반환 행에 그런 값이 있으면 `unconfirmed_unit` 경고를 붙인다(두 저장소, `Summary.unconfirmed_read`). 단위 의존 연산은 계속 `QUERY_AMBIGUOUS`.
- 날짜·기타 타입 비교(사용자 결정): 날짜 필터, 날짜 최소·최대, 숫자·텍스트 외 값의 정렬과 타입 순서 키(`kind`)에도 `COLLATE pg_c_utf8`을 적용해 문자열을 코드 포인트 순으로 비교한다(메모리와 같음; 테스트 서버 기본 정렬은 `en_US.utf8`). 날짜를 `date`·`timestamp` 타입으로 바꾸는 것은 비교 의미 재정의가 필요해 하지 않는다. 현재 값(ISO 날짜, 불리언, 대문자 오류값)은 두 정렬 규칙에서 순서가 같아 차이를 드러내는 전용 테스트는 없다.
- 검증: ruff 통과, PostgreSQL 17 포함 1175 통과·1 건너뜀.

### 리뷰 반영: R19-1, R23-1
- 재현 테스트로 확인 후 수정(R23-1은 PostgreSQL에서만 빈 값 행 순서가 [1, 3, 2]로 재현).
- R19-1 후보 재선정: 순위 검색의 결과 경계에서 접근이 바뀐 문서가 있으면, 남은 문서로 범위를 다시 만들어 검색 전체(채널·결합·재순위)를 다시 실행한다. 이전 범위에서 자른 후보를 걸러내기만 하면 남은 문서의 후보가 빠지기 때문이다(재실행은 남은 문서가 줄어드는 동안만 반복). 정확 일치는 범위 전체를 자르지 않고 검사하므로 걸러내기로 충분하다.
- R23-1 빈 값 정렬: PostgreSQL `rows` 정렬에서 빈 값은 타입·숫자·텍스트·기타 키를 모두 NULL로 두어 동률로 만들고 `row_index`로 정한다(메모리와 같음).
- 검증: ruff 통과, PostgreSQL 17 포함 1179 통과·1 건너뜀(정리 후 검색 테스트 85 재확인).

## feat/agent-tools

도구 6개·공통 실행기·Agent 런타임·답변·재노출·최소 실행 API(그룹 3 A-01–A-12의 새 저장소 위 구현, A-14 도구 구현체, A-15 L0 범위). 기준(사용자): 새로 구축, 호환·이전 없음 — 1-A `legacy/` 어댑터는 만들지 않고 도구가 처음부터 검색 서비스·모델 저장소·데이터셋 저장소 위에서 동작한다. 성능 목표 없음, 새 역할·정책 없음.

### 계약 타입
- `contract/tools.py`(6.1–6.8: `ToolCall`·`ToolResult`(결과 상태별 `output`·`error`·`performed` 규칙을 검증)·`PerformedScope`·`ModelView`·도구별 입출력), `contract/agent.py`(7.2–7.7, 8.3–8.4: 목표·조건·근거 요구·확인 방법(7.4 전이표)·근거 항목·장부·작업·보완 요청/응답), `contract/answer.py`(9.1–9.4, 7.8 `ConversationTurn`). `CheckType`은 자리표시자에서 `enums`의 열거로 바뀌었고, 실행 내부 ID(`GoalId` 등)를 공통 식별자에 추가했다.
- 계약 대조: 124개 타입, 차이 2(`Document.owner`, `DocumentStatusView: extra warnings`, 기존 의도). 대조 스크립트가 "**출력 — `view`**: **`ReadView`**" 같은 표 제목도 읽도록 고쳤다(이전에는 `ReadView` 표가 바로 위 `ValueCondition`으로 잘못 붙었다).

### 도구 (`indexer/tools`)
- 실행기 순서(A-01 구현 결정 그대로): 도구 이름·입력 계약(`TOOL_INPUT_INVALID`) → 실행의 스냅샷·요청 문맥과 같은지(다르면 실행기 불변식 위반 `INTERNAL_ERROR`) → 스냅샷 보존(`SNAPSHOT_EXPIRED`) → 입력이 직접 지정한 요소·문서의 현재 `can_access`(미존재와 같은 `EVIDENCE_NOT_FOUND`/`DOCUMENT_NOT_FOUND`) → 능력(`unsupported`) → 한도 예약 → 실행 → 반환 항목마다 접근 재판정과 `security.ensure_assessed(query)` → 빠진 항목이 있으면 현재 유효한 범위로 한 번 재실행, 그래도 빠지면 `partial`(빠진 문서의 흔적 없음) → 6.1 표로 결과 상태 → `save_tool_result`. 데이터 정책(단계 5): 도구 중 내용을 모델로 보내는 것은 검색 서비스의 재순위뿐이며 결합 정책으로 모델을 고르는 것은 검색 서비스가 한다.
- `search`(검색 서비스: 순위는 항상 `exhaustive = false`, 채널 오류는 `partial`/`error`; 정확 일치는 마지막 페이지에서만 `exhaustive`), `read`(view: 스냅샷 세대 요소 + 유형 묶음 능력 정보, 앞뒤 문맥은 별도 항목; scan: 저장 원문의 정확 조건(검색 서비스의 발생 규칙 재사용)·데이터셋 값 조건(데이터셋 질의의 필터 의미 재사용)만, 다른 요소의 값 조건은 `unsupported`), `query`(`DatasetStore.execute`; `offset`·생략 그룹·남은 페이지가 있으면 `exhaustive = false`), `lookup_entity`(개체 색인이 없으므로 항상 `unsupported`·`CAPABILITY_UNAVAILABLE`, 완전성을 흉내 내지 않음), `get_relations`(모델 구성의 L0 구조 관계만, 양 끝·관계 문서 모두 접근 가능할 때만; `entity` 층만 요청하면 `unsupported`), `calculate`.
- **구현 결정(구조 질의 입력의 제공 전 판별, A-01):** 결과는 대상 데이터셋의 모든 행에서 나오므로 판별 항목은 대상 요소와 데이터셋 행 전체(원본 단위의 표 값 항목 하나)다. 결과 값 하나만 판별해 집계를 내보내지 않는다.
- **구현 결정(calculate, A-03):** `Decimal`, `value × scale` 1회, 퍼센트는 비율. 같은 단위의 배율 환산만(환산표 없음). 더하기 계열은 확정 단위 하나여야 하고 다르면 `UNIT_MISMATCH`; `unconfirmed` 단위·미계산 수식 값이 섞이면 결과 `unit_state = unconfirmed` + 경고(확정 결과가 아님). 곱·나눗셈은 무차원 인수 또는 같은 단위 나눗셈일 때만 단위를 정한다. `difference = |a − b|`, `percent_change = (b − a)/a`(비율). 피연산자는 장부 근거 값·같은 실행의 저장 질의 결과·질문에 실제 쓰인 상수뿐이며 함께 받은 값이 다르면 `OPERAND_SOURCE_INVALID`. 본문 속 수치는 원문 표기를 보존한 `unconfirmed` 값으로 근거에 담는다.
- `ModelView`: 공통 정보 + 도구별 내용, 경로·공급자·원본 형식 없음. 바이트 예산(운영 설정 기본 24KB, 측정 후 결정)을 넘으면 넘치는 항목의 글을 이진 탐색으로 줄이고 나머지는 빼며 `truncated = true`. `item_ref`는 장부 근거 ID(`E12`).
- 저장된 결과에서 항목 재구성(`ToolExecutor.rehydrate`): 장애 후 재개·결과 공유 때 도구를 다시 실행하지 않고 저장 출력과 저장 요소로 근거를 다시 만들고 제공 전 판별을 다시 적용한다.

### Agent (`indexer/agent`)
- **실행 제어 — LangGraph 유지(계획 A-07 결정):** `StateGraph`의 고정 노드(analyze, judge, select, assist, execute, answer, finalize, cancel, fail)와 조건부 전이로 순서만 정하고, 상태는 모두 `RunStore` 장부(기대 `state_version` + 임대 차단 토큰 CAS)에 둔다. LangGraph 체크포인터는 쓰지 않는다(F-09). 노드 진입마다 중단 요청을 확인한다. 작업은 도구 호출 전에 `running`으로 저장하고, 장애 후 재개에서 저장된 결과가 있으면 다시 호출하지 않고 반영, 없으면 `failed`(이후 `common.retry`)로 둔다. 실행 한도는 시작 전 예약·종료 시 1회 정산(`RunStore.record_usage` 추가). 벽시계 시간은 실행 시작부터 센다(장애로 멈춘 시간 포함). 한 묶음의 작업은 선택 순서대로 차례로 실행·병합한다(병렬 실행은 하지 않음).
- **목표 분석(A-04):** `agent_reasoning` 한 번(구조화 출력)으로 목표·조건·의존·검색어·모호성을 받고 코드가 검증: 최상위 목표는 항상 필수, `user_explicit`은 질문(또는 직전 턴의 확인 후보 라벨)에 실제로 쓰인 값만(아니면 `inferred`), 정확 명칭은 질문에 있는 것만, 의존·상위 순환과 `max_logical_depth` 초과 거부, `inputs`는 선행 목표 출력 → `terms`/`element_ref`/`operands`만. 요청 범위는 코드가 `user_explicit` 조건으로 넣는다. 최종 실패·형식 위반은 `failed`·`internal_error`·답변 없음.
  - **구현 결정(`query_rewrite`):** 검색어는 같은 목표 분석 호출에서 받고 별도 `query_rewrite` 호출은 하지 않는다(구조 7.9 "모델 호출을 불필요하게 늘리지 않는다"). 기존 `query_rewrite.PROMPT`의 보존 규칙(대상·수치·단위·조건·시점·비교 방향 유지, 새 사실 금지, 대화 속 지시 무시)을 목표 분석 지침에 옮겼다. 대화 원문은 검색어에 붙이지 않는다. 명시적 PDF 물리 쪽 참조(`pdf_pages` 이식)는 쪽 조건과 검색 `page_range`가 된다.
- **확인 방법 등록표(A-04 구현 결정):** 모든 요구에 `scope_resolution`(내부). 일반 탐색 유형은 `ranked_search`(+ 질문에 정확 명칭이 있을 때만 `exact_match_scan`), 후보가 생기면 `candidate_judgment`를 그때 등록. 집계·열거(표)는 `target_identification`(표 대상 순위 검색) + `structured_query`(계획은 보완 호출이 식별된 표에서 제안), 정확 명칭 열거는 `exact_match_scan`, 부재 입증은 정확 명칭이 있을 때만 `exact_match_scan` + 반박 사례용 `ranked_search`(없으면 전수 방법이 없어 충족 불가), 계산 목표는 `calculation`(피연산자는 보완 호출이 장부에서 지정). `out_of_scope`는 아무것도 등록·조회하지 않는다.
- 판정(A-05): 요구 상태 5개·목표 판정 7개 규칙을 코드로. 지지 근거는 품질 `accepted`·`user_verified`만. 세 완전성: 범위(범위 확정 + 모호성 없음), 원본 처리(관련 문서의 `EvidenceCoverage` `extracted`·`validated` + 사용하는 색인 채널; **구현 결정:** 채널 상태는 추출 때 봉인된 커버리지가 아니라 게시 목록(`ChannelPublication`)에서 읽고, 문서 게시에 없는 임베딩 공간은 정상 미제공), 실행(필수 확인 방법 모두 완료·대체). 전체 확인 방법이 빈 결과로 완료되면 `check_result` 근거(코드 판정), 구조 질의·계산 결과는 코드 판정 지지, 순위 검색 후보는 모델 판정.
  - 같은 원문은 같은 근거(내용 해시)이고 근거 항목에는 처음 가져온 호출만 남으므로, 요구별 후보는 "확인 방법의 호출 → 그 호출이 돌려준 근거" 대응으로 계산한다(재시작 후에는 저장 결과에서 다시 만든다).
  - 실행 중 접근 재판정(7.6): 판정 때마다 장부가 쓰는 문서의 현재 접근을 다시 보고, 빠진 문서의 근거·범위를 현재 판정에서 빼며 그 문서를 범위에 포함했던 확인 방법은 `pending`으로 되돌린다(지문에 실행이 제외한 문서 집합을 넣어 같은 지문 반복으로 보지 않음). 접근 가능한 독립 근거는 유지한다.
  - **구현 결정(모호성):** 목표 분석이 정한 모호성은 `Goal.candidates`(선택지)와 `history`(`ambiguity`)로 장부에 남는다. 해당 목표의 확인 방법이 끝날 때까지 제한 탐색을 하고 `ambiguous`로 판정하며, 확인 사항의 후보는 그 목표의 근거 발췌에 라벨이 나오는 것만(근거 ID 포함). 실행 안에서 근거로 모호성을 해소하지는 않고 후속 질문(새 실행)이 조건을 `user_explicit`으로 만든다.
- 선택(A-06): 8.4 규칙 식별자·정렬 키·지문·결과 공유·`cycle_detected`(남은 후보가 모두 재시도 소진 지문)·`no_executable_action`. 보완 호출은 후보 판정, 구조 질의 계획·계산 피연산자, 규칙이 없는 미충족 요구(새 검색어)에서만. 응답 검증: 형식 위반·상태/근거/결과 지정은 응답 전체 폐기, 판정은 요청한 근거·요구만, 제안 작업은 요청의 열린 확인 방법·맞는 도구·장부에 있는 참조만(정확 일치 제안은 거부), 계획 조정은 기존 목표에 연결된 하위 목표만. 보완이 제안한 첫 호출은 `selected_by = model`.
  - **계약과의 차이(의도, 기록):** 보완 호출 작업(`internal`·`model_judgment`)의 `rule_id`를 `assist.<reason>`으로 기록한다. 8.4 규칙표는 공통·도구 선택 규칙만 정하고 보완 조건에는 식별자가 없으며, `selected_by = rule`이면 `rule_id`가 필수이기 때문이다.
  - **계획 A-07 완료 기준과의 차이(사례 18):** 단순 질문의 모델 호출은 목표 분석·후보 판정·답변 생성 3회다. 계약 7.4가 순위 검색 후보에 `candidate_judgment`를 필수로 등록하게 하고 그 판정은 모델이 하므로(7.5 판단 책임 표) 판정 없이 충족할 수 없다. 그 외 보완 호출은 0회다.
- 답변(A-08): 답변 모델은 텍스트만(구조화 출력 없음), 입력은 판정된(지지·반박) 유효 근거와 최상위 목표뿐. 코드가 문장·목록 항목·표 행·제목 단위로 나눠 모두 주장으로 두고(서식만 범위 밖) 검증: 인용 없음·형식 오류·미등록·무효 근거 → `unsupported`; 주장의 모든 수치는 인용 근거의 값(`value`, `value × scale`, 퍼센트, 발췌 수치)이어야 함 → 근거에 없는 계산값은 `unsupported`; 인용 근거가 요구에 지지·반박으로 판정되지 않았으면 `unsupported`, 문맥뿐이면 `unverifiable`; 같은 요구의 지지·반박 동시 인용은 `conflicting`; 단위 미확정 파생 값은 `unverifiable`. `unsupported`가 있으면 수정 1회 후 남은 `unsupported`·`unverifiable`·`unchecked`는 본문에서 뺀다. 인용은 등장 순서로 다시 번호를 매긴다. 함의 검증 모델 호출은 대상 기준이 측정 후 결정이라 하지 않는다. 필수 주장이 빠지면 목표를 다시 열고(`answering → running`) 한도 안에서 새 검색어 보완과 답변을 한 번 더 한다(`max_answer_attempts`). 말할 사실이 없으면 모델을 부르지 않고 상태 문구(찾지 못함·모호·충돌·확인 불가·범위 밖)만 코드가 쓴다. 출력 직전에 같은 접근 판정(9.5 함수)으로 의존 주장을 빼고 상태를 다시 정한다.
- 중단(8.5, A-09): 노드 진입·도구 호출 전후에 확인, 중단 뒤 도착한 결과는 반영하지 않는다. `allow_partial`이고 검증된 `supported` 주장이 있으면 모델 호출 없이 그 주장만(접근 재판정 후)으로 답변, 아니면 답변 없음. 완료와 경합하면 `finish_run`의 `RUN_CANCEL_REQUESTED`가 중단 규칙으로 보낸다. 아무도 실행을 잡고 있지 않으면(대기 중) API가 임대를 얻어 바로 중단으로 끝낸다.
- 재노출(9.5, A-11): `redaction.redact` 하나를 실행 조회·대화 조회·중단 응답·이벤트 재전송·다음 실행의 대화 문맥이 같이 쓴다. 분리 불가 조건 4종이면 `null`, 무엇이 빠졌는지 표시하지 않음, 저장 답변 불변. 인용 하나 열기는 재노출된 번호로 찾고 새 요청 문맥의 접근·제공 전 판별(`direct_read`)을 적용하며, 없음·만료·접근 불가가 같은 `EVIDENCE_NOT_FOUND`(`details` 없음). `latest`는 항상 `null`(최신 탐색 요청 없음).
- 대화(7.8, A-10): 끝난 실행에서 `build_turn`으로 멱등 추가. 이전 턴은 새 실행 문맥으로 재노출한 본문·확인 사항·과거 인용 요소만 목표 분석 입력으로 쓰고, 그 답변들이 의존한 문서를 목표 분석 호출의 원본 문서로 넘겨 외부 전송 정책을 적용한다. 대화 조회의 `focus.entity_ids`는 개체 접근을 판정할 수 없으므로 비운다.
- 이벤트(10.3, A-12): 실행 중 `run.status`·`run.action`(원문 없는 요약: 도구·상태와 함께 그 동작이 맡은 확인 유형 `check_types`, 질문에서 만든 검색어 `terms` 최대 3개 — 화면이 사용자 말로 바꿔 보인다)·`run.coverage`, 종료 후 `run.status`·`answer.completed`는 저장소의 종료 복구 경로로 멱등 추가. `answer.delta`는 보내지 않는다(조각 전송 없음).

### 진입점·API
- `run-worker`(`indexer.agent.cli`): `claim_next`로 새 실행과 장애로 남은 실행을 임대해 실행. 질문 중 보안 판별 때문에 `ingest-worker`와 같은 기본 판별 지침을 받는다.
- 엔드포인트: `POST /v1/runs`(`wait`이면 `{run, answer}`, 아니면 `202 {run_id}`), `GET /v1/runs/{id}`, `POST /v1/runs/{id}/cancel`, `GET /v1/runs/{id}/events`(SSE, `Last-Event-ID`), `GET /v1/conversations/{id}`, `GET /v1/citations/{run_id}/{number}`. 모두 요청 문맥 의존성과 계약 오류(`RUN_NOT_FOUND` 404, `RUN_ALREADY_FINISHED` 409, `EVIDENCE_NOT_FOUND` 404). 운영 설정: `INDEXER_INLINE_RUNS`(API가 직접 실행, 메모리 저장소면 항상), `INDEXER_RUN_WAIT_SECONDS`(`wait` 대기 상한).
- 의존 방향: `tools`·`agent` 허용 목록 추가. `agent → search`는 새 실행의 읽기 스냅샷 확보(4.4)에만, `agent → ingestion`은 `run-worker` 진입점의 조립만(테스트로 강제).

### 삭제·의존성
- 삭제: `citations`·`answer_audit`(→ `agent/citation_text.py`: 인용 표기 규칙과 문장 단위 분할), `query_rewrite`(→ 목표 분석 지침의 보존 규칙), `pdf_pages`(→ `goal_analysis.physical_pdf_pages`), `tests/test_answer_audit.py`(인용 규칙은 `test_agent_units`로).
- 의존성: `langgraph` 유지. 쓰지 않는 `langgraph-checkpoint-sqlite`·`langchain-qdrant`와 직접 쓰지 않는 `langchain-core`·`langsmith`(langgraph의 전이 의존으로만 남음)를 선언에서 뺐다(`uv lock`).
- `xlsx_query`는 남긴다: 조인 의미(`ApprovedJoin`·`MappedJoin`)가 아직 `DatasetStore`에 이식되지 않았고 `test_xlsx_accuracy`가 그 기준 동작을 검증한다.

### 테스트
- `test_tools`(11, 메모리·PostgreSQL 10): 도구 6개 열거(사례 40)·입력 계약, 6.1 결과 규칙, 순위 검색과 `ModelView`(내부 정보 없음·잘림), 정확 일치 페이지와 검증된 빈 집합, 직접 참조의 접근 불가 = 미존재, 실행 문맥 고정, read view·scan·값 조건 미지원, 개체 미지원·구조 관계, 데이터셋 질의(전체 확인·페이지·모호·조인 미지원), calculate(배율 1회·퍼센트·출처 불일치·질문에 없는 상수·단위 불일치·미확정 단위·문서 접근 불가 시 미반환, 사례 9·28·29·34), 제공 전 판별 실패의 흔적 없음.
- `test_agent_runs`(19, 메모리·PostgreSQL 17): 단순 질문(사례 18·22), 일반 미발견(사례 24), 모호성과 후속 질문(7.8), 집계 완료와 부분 조회 미완료(사례 22·23), 실행 중 접근 상실(사례 8), 검증 후·전 중단(사례 31), 장애 후 재개(저장 결과 반영·도구 재호출 없음, 결과 유실 시 실패 후 재시도), 재노출(사례 32), 필수 주장 제거(사례 30), 결과 공유(사례 27), 선행 값 사용(사례 21), 부재 입증·반박 사례(사례 25), 페이지 이어 받기(사례 26), 한도 소진, 목표 분석 실패, 범위 밖, 요청 범위의 접근 불가 문서.
- `test_agent_units`(12, 매개변수 포함 19): 인용 규칙 이식, 주장 분할·`body_spans`·코드 검증, 9.2 표, 7.2·7.3 판정표, 전이·필수 강등 금지, 선택 결정성, 보완 응답 검증(사례 20·22), 등록표, 목표 분석 검증, PDF 쪽 참조, 9.5 분리 규칙.
- `test_api_runs`(4 × 메모리·PostgreSQL), `test_store_runs`에 `record_usage` 1건.
- 검증: ruff 통과, 계약 대조 124개·차이 2(기존), `import apps.api.main` 통과. DB 없이 917 통과·225 건너뜀, PostgreSQL 17 포함 1141 통과·1 건너뜀.

### 남은 일
- 핵심 근거가 `degraded`·`unprocessed`일 때의 재처리 필요 기록(A-16, 단계 1-A~2는 기록만)과 실행·인용 참조에 따른 스냅샷 보존 연장·삭제 문서 이력 정리(A-17).
- `run-worker`의 주기적 종료 복구(누락된 완료 이벤트·대화 턴을 찾는 저장소 조회와 복구 진입점 필요; 호출되지 않던 `AgentService.recover`는 미사용 코드 정리에서 삭제), `answer.delta` 조각 전송.
- 조인 질의, 개체 색인(L1)과 `lookup_entity`, 의미 관계(L3), 개정 계보 확인(`revision_lineage`; 시점·버전 비교 목표는 지금 일반 탐색으로 등록), `LatestResolution`, 영역 이미지.
- 고위험 주장의 함의 검증 기준과 `ExecutionLimits`·`no_progress` 묶음 수·`ModelView`/답변 입력 예산 수치(측정 후 결정), 묶음 안 병렬 실행.
- 계획 조정은 기존 목표에 연결된 하위 목표·요구 추가만 반영한다(`plan_changes.checks`는 쓰지 않음).
- 이전 단계에서 남은 호출자 없는 말단 모듈(`structure_relations`·`element_scope`·`table_continuity`·`figure_text`·`heading_hierarchy`·`visual_relations`)은 이번 범위 밖이라 그대로 두었다.

### 리뷰 반영: Agent·도구 R01–R14 (두 위임 작업 + 검증)
- 각 항목을 재현 테스트(`tests/test_tools_review.py`, `tests/test_agent_review.py`)로 확인한 뒤 타당한 것만 고쳤다. R13 런타임 쪽은 재현되지 않았다(런타임은 이미 `rehydrate`가 돌려준 결과를 그대로 쓴다; 도구 쪽 `rehydrate` 재계산은 타당해 수정).
- 도구: R01 발췌문 = 판별한 요소 내용(`rerank_text`), 데이터셋 정확 일치는 읽은 머리글·행 셀까지 판별. R02 질의 도구는 `checked_ranges` 셀만 판별하고 `source_ranges`로 근거를 만들며 수행 범위 = `checked_ranges`. R08 `partial` 채널은 결과·완료 범위를 유지하고 `error`는 모든 채널 실패일 때만. R09 read(scan)은 요청 범위(문자 범위·셀·행 범위·원본 단위)만 검사하고, 지킬 수 없는 범위는 미처리(`partial`) 또는 `unsupported`. R10 값 조건은 질의 저장소(`DatasetStore.execute`)로 실행해 같은 단위 규칙을 적용. R11 계산 상수는 질문의 온전한 숫자 토큰(부호·단위 포함)만, 제시 값은 금액·단위·백분율 종류까지 일치. R13 `rehydrate`는 저장된 결과를 바꾸지 않고 지금 쓸 수 있는 결과(항목·범위·완전성)를 다시 계산. R14 `deadline_ms`를 실행 경계에서 강제(`DEADLINE_EXCEEDED`).
- 런타임: R03 질의·계산 결과의 그룹 키·분포 라벨·행을 불변 도구 결과(`Item.content`)에서 다시 만들어 답변 입력과 주장 검증에 쓴다. R04 `agent/binding.py`: 인용 근거를 절 단위로 읽어 값·단위·배율과 대상 단어를 묶고, 다른 대상·단위의 값이면 `unsupported`, 코드가 정할 수 없는 대상·부정은 `unverifiable`(추가 모델 호출 없음, 경험 규칙이라 운영 관찰 필요). R05 질의 결과는 실행 정상 + 계획의 필터가 목표의 기간·값 조건을 모두 덮을 때만 코드가 지지로 판정하고, 나머지는 모델 판정. R06 실행별 제외 문서 누적(`EvidenceLedger.excluded_document_ids`, 계약에 없는 구현 필드 — 계약 대조 허용 차이에 추가), 재개에도 유지, 모든 검색 필터와 직접 참조에 적용. R07 선행 목표 산출물에 의존한 호출과 그 판정을 연쇄 철회(`Ledger.withdraw`). R09 정확 일치 확인에 쪽 조건 유지, 대체 scan은 같은 조건·범위를 실제로 덮을 때만 인정. R12 재노출(이력·대화·이벤트·다음 실행 문맥·인용 열람) 경로에서 의존 근거와 파생 결과 입력에 공통 제공 전 판별. R14 모델 호출 전에 남은 토큰을 예약하고 `max_tokens`로 생성량을 제한, 소진 시 거부.
- 남은 점(에이전트 보고): 엄격한 집계 요구가 검색으로 찾은 표 요소 + 완료된 질의로 충족될 수 있다(모델이 그 요소를 지지로 판정하면).
- 정확 일치 완전성과 부재 증명(병합 충돌 정리): search R01은 확인하지 못한 내용이 있을 수 있으면 완료로 보지 않는다는 의도였는데, 근거 범위가 원본에 이미지·양식이 없어도 이미지 속 글자·양식 값을 항상 `unknown`으로 기록해 docx·xlsx 정확 일치가 늘 `partial`이었다(부재 증명·쪽 단위 정확 일치 테스트 실패). 원본 파일 구조로 그 내용을 담을 부분이 없다고 확인되는 종류는 `may_contain = no`로 기록한다(`routes.local.absent_kinds` → `ParserOutput.absent_kinds` → `model_build` 근거 범위): 텍스트·마크다운은 이미지·차트·도식·양식·첨부 없음, OOXML은 미디어·임베딩·차트·도식/드로잉·양식 컨트롤 부분이 없을 때 해당 종류 없음(PPTX의 도식은 판단하지 않음, 그 밖의 형식은 판단하지 않음). 그 결과 이미지 없는 문서는 정확 일치가 완료로, 이미지가 있는 문서는 `partial`로 판정된다. 잘못된 전제로 쓴 테스트 2개를 의도에 맞게 고쳤다.
- 검증: ruff 통과, PostgreSQL 17 포함 1297 통과·1 건너뜀.

### 리뷰 반영: Agent·도구 2차(R03-1, R04-1, R04-2, R05-1, R06-1, R12-1, R13-1, R14-1, R19, R20)
- 열 건 모두 재현 테스트로 타당성 확인 후 수정했고, 같은 원인이 남은 다른 경로도 함께 고쳤다.
- 도구: R13-1 복구 시 다시 만들지 못한 저장 결과 항목은 미처리(`partial`)로(원래 빈 결과와 구분). R20 도구가 읽은 입력 전체(`ToolRun.inputs`)를 일치 여부와 무관하게 제공 전 판별하고, 판별되지 않은 입력이 있으면 검증된 빈 결과로 확정하지 않음 — 같은 원인으로 빈 정확 일치 검색도 검사한 요소를 판별(`search.exact_inputs`). R14-1 도구 내부 반복·데이터셋 행 조회·제공 전 판별에 남은 시간 확인(`RunScope.check_deadline`). R12-1 저장된 질의 결과에서 첫 실행과 같은 판별 항목을 다시 만드는 `tools.query.query_check_items`.
- 런타임: R03-1 답변 모델 입력에서 빠진 질의 결과 부분을 `truncated`로 기록하고, 일부만 제공된 목표는 `answered`로 판정하지 않음(후보 판정 화면도 같음). R04-1 비교 물리량은 값 × 배율 하나(백분율은 비율 × 100). R04-2 숫자 없는 주장은 단어가 근거 문장에 순서대로 있을 때만 코드가 판정하고, 아니면 `unverifiable`. R05-1 코드가 지지로 확정하는 질의는 질문·목표가 요구한 연산, 질문·목표·조건에 나온 열·그룹 이름, 조건 값과 같은 `eq` 필터뿐이며 조인 없음(나머지는 모델 판정). R06-1 최초 범위 확정에서 접근 불가였던 문서도 제외 장부에. R12-1 질의 결과 재노출은 `query_check_items`로 첫 실행과 같은 셀을 판별(한 곳: `service._query_provisionable`); 같은 원인으로 답변 직전에도 모든 호출을 다시 제공 전 판별(`runtime._reprovide`). R14-1 전체 토큰 한도와 출력 상한 구분(입력을 추정·실측해 남은 양에서 빼고, 입력만으로 넘으면 거부), 모델 호출 시간 제한 = 남은 실행 시간. R19 계산이 필요한 요구는 계산 결과로만, 구조 질의가 필요한 요구는 질의 결과(또는 그 위의 계산)로만 충족 — 검색으로 찾은 표 요소는 대신할 수 없음.
- 알려진 한계·영향:
  - 범위가 있는 일반 요소 인용의 재노출 판별은 요소 전체로 한다(허용한 한계, 사용자 결정). 데이터셋 표는 아래 3차에서 실제 의존 셀로 판별한다.
- 검증: ruff 통과, PostgreSQL 17 포함 1320 통과·1 건너뜀.

### 리뷰 반영: Agent·도구 3차(사용자 결정 반영)
- 주장 검증(R04-2 재설계): 단어 순서·겹침을 승인 조건으로 쓰지 않는다(`binding.worded` 삭제). 코드 검증(수치·단위·계산·인용·의존성·확인 범위) 결과를 셋으로 나눈다 — 코드로 확정(인용 근거가 주장을 그대로 담음, `binding.restates`) → `supported`; 명백한 불일치(값·단위·대상, 인용·유효성 실패) → `unsupported`(1회 수정 후 제거, 모델 호출 없음); 의미 판단 필요 → 후보. 후보 중 답변 결론에 필요한 주장(필수 목표의 요구에 판정된 근거를 인용한 주장, `answer.key_claims`)만 답변 단계마다 한 번의 `answer_generation` 호출로 묶어 함의 판정(주장별 인용 근거와 요구 조건 전달; `entailed`→`supported`, `contradicted`→`unsupported`, 그 외 `unverifiable`). 같은 표현·같은 인용 근거의 이전 판정은 재사용(실행 내 메모리; 재개 시 다시 판정). 실행 한도의 모델 호출·토큰 예약을 따르며, 예약이 거절되면 `unverifiable`. 핵심이 아닌 후보는 모델 호출 없이 `unverifiable`. 판정은 목표의 장부 기록에 `judged by model`로 남긴다(공개 계약 변경 없음).
- 도구 실행 시간 제한(R14-1): 공통 시간 제한 전달자 `indexer.deadline`(컨텍스트 변수, 도구 호출 동안만)을 두고 PostgreSQL은 새 트랜잭션에 `SET LOCAL statement_timeout`, Qdrant 검색·스크롤은 요청 시간 제한(초 단위 올림, 1초 미만 초과 가능 — 늦은 결과는 실행기가 버림), 임베딩·재순위 요청은 `min(90초, 남은 시간)`, 게이트웨이 재시도는 남은 시간 안에서만. 시간 초과는 `DEADLINE_EXCEEDED`. 이미 외부에서 실행 중인 작업의 강제 종료는 보장하지 않는다(사용자 결정).
- 데이터셋 판별 범위: 데이터셋 표를 생성된 열 요약만으로 판별하던 경로를 모두 의존 셀로 바꿨다 — 재노출(`service._element_items`: 인용 범위의 셀, 없으면 머리글과 모든 행), 순위 검색 결과·read 화면(`tools.query.element_check_items`: 열 요약이 만들어진 머리글 셀), 재순위 직전 판별(`search.service.rerank_check_items`: 머리글 셀; 도구의 머리글 항목과 같은 내용 해시). 첫 제공·복구·재노출이 같은 판별 항목을 쓴다.
- 검증: ruff 통과, PostgreSQL 17 포함 1340 통과·1 건너뜀.

### 리뷰 반영: Agent·도구 4차(R04-1, R04-2, R20-1, R15–R18)
- 일곱 건 모두 재현 테스트로 타당성을 확인한 뒤 고쳤다(새 테스트는 수정 전 코드에서 실패).
- R04-1 파생 결과 요약: 질의 요약(`tools.query._summary`)과 계산 식(`calculate` 결과의 `expression`·근거 발췌)이 값 × 배율을 결과 단위로 적는다(`TypedValue.amount`/`amount_text` — 주장 검증의 비교 물리량과 같은 계산). 파생 결과의 발췌문은 그 결과에서 생성한 요약이므로 주장 검증에서 수치 근거로 읽지 않는다: 질의·계산 결과는 불변 결과 내용(없으면 값)만, `check_result`는 값이 없다. 결과의 일치 행 수(`matched_count`)는 결과 값으로 읽는다.
- R04-2 코드 확정 범위: 주장의 모든 문장이 인용한 요소 원문의 완결된 문장과 같을 때만 코드가 확정한다(`binding.restates`). 원문 문장은 문장 부호로 끝나야 하고(줄바꿈은 끝으로 보지 않음), 마지막 조각은 발췌가 잘릴 수 없는 길이일 때만 센다. 조건·전언 속 일부(`…됐다면 …한다`, `…됐다는 주장이 제기됐다`), 범위 인용, 파생 결과·확인 결과의 생성 문장은 코드가 확정하지 않고 모델 의미 판정으로 넘긴다. 자연어 규칙은 추가하지 않았다. 그 결과 쉼표로 이어진 절 하나를 그대로 옮긴 주장도 모델 판정으로 간다(테스트 전제 수정).
- R20-1 검증된 빈 결과: 재노출(`service._empty_provisionable`)과 답변 직전 재확인(`runtime._reprovide`)이 `check_result`의 도구 호출들을 저장 결과에서 다시 만들고 제공 전 판별을 다시 해(`ToolExecutor.still_empty` → `rehydrate`, 정확 일치 입력 포함), 확인 범위를 모두 여전히 완료하고 아무것도 돌려주지 않을 때만 유효로 본다. 검색을 다시 실행하지 않는다.
- R15 저장 출력: 제공되지 않은 관계는 저장 출력에서 빠지고(`relation_id` 기준), read 화면은 주 요소가 제공되지 않으면 아무것도, 제공되면 통과한 주변 요소만 남긴다. 비워진 출력의 복구는 빈 결과로 처리.
- R16 관계 근거: 관계는 양쪽 끝점에 의존한다 — 항목의 의존 문서는 양쪽 끝점과 관계 문서, 판별 항목은 양쪽 끝점 요소(`element_check_items`, 데이터셋 표는 셀). 근거는 반대쪽 끝점이고 시작 끝점을 `inputs`로 가져 재노출 판별도 양쪽을 본다. 끝점 요소가 없으면 제공하지 않는다. 증거가 없는 항목도 판별 항목의 문서로 접근을 확인한다(`Item.document_ids`).
- R17 논리 깊이: 깊이 = 중첩 수준(상위 목표마다 1)과 `depends_on` 사슬 중 큰 값(`goal_analysis.logical_depths`). 초기 계획과 계획 조정으로 추가하는 하위 목표 모두 같은 규칙으로 `max_logical_depth`를 넘으면 거부한다.
- R18 계산 경고: 구조 결과의 확인되지 않은 경고(질의의 기존 경고 + `unconfirmed_unit`)가 있으면 질의·계산 확인 모두 `exhausted`이고 코드가 지지로 확정하지 않는다. 질의·계산 결과로만 충족되는 요구는 완료된 확인의 결과로만 충족된다(`judgment._results`: 경고가 있는 결과는 부분 지지).
- 검증: ruff 통과, PostgreSQL 17 포함 1356 통과·1 건너뜀.

### 리뷰 반영: Agent·도구 5차(R21–R23)
- 세 건 모두 재현 테스트로 확인 후 수정(새 테스트는 수정 전 코드에서 실패).
- R21 백분율 집계: 백분율은 비율과 단위 `%`로 저장되므로, `%` 단위 값의 집계(합계·평균·최소·최대, 그룹 포함)는 `percent` 타입을 유지한다(`store.model.query._decimal_value`; 메모리·PostgreSQL 공통). `TypedValue.amount` 규칙은 그대로이며 평균 0.15는 15 %로 표시·비교된다. `%` 결과의 배율 변환(`target_unit`)은 `UNIT_MISMATCH`.
- R22 질의 조건 수치: 질의 결과의 필터 값은 결과 값과 분리된 조건 수치로 읽는다(`binding.result_statements`의 조건 진술). 주장에 적힌 조건 수치(`2025년 계약 건수는 30건`)는 결과에 묶지 않고 통과시키며(의미는 기존 모델 판정), 조건 수치만 있고 결과 값이 없는 주장(`계약 건수는 2025건`)은 `unsupported`.
- R23 미확정 파생값: 인용한 질의·계산 결과의 값이 미확정(단위 미확정 또는 확인되지 않은 경고 `tools.query.UNCONFIRMED_RESULT_WARNINGS`: 수식 미계산·합계 행 모호 등)이면 주장은 `unverifiable`로 남고 모델 함의 판정 대상이 아니다 — 의미 판정과 원본 값 확정을 분리. 결과 자체는 부분 지지 근거로 남는다(R18). 같은 원인으로, 미확정 질의·계산 결과를 피연산자로 쓴 계산은 그 경고를 이어받는다.
- 검증: ruff 통과, PostgreSQL 17 포함 1362 통과·1 건너뜀.

### 리뷰 반영: Agent·도구 6차(R21-1, R21-2)
- 두 건 모두 재현 확인 후 수정(새 테스트는 수정 전 코드에서 실패). 근본 원인은 백분율 내부 표현(비율, `percent`, 단위 `%`)을 단계마다 따로 정했던 것이라 규칙을 `contract.values.as_percent` 하나로 모았다: 단위가 `%`인 정수·소수는 값 ÷ 100의 `percent`로, 이미 `percent`인 값은 그대로(중복 변환 없음).
- R21-1 수집: 머리글에만 `%`가 있는 열(`목표율(%)`의 10)은 비율 0.1의 `percent`(단위 출처 `column_header`); 셀 자체가 백분율 형식인 값은 기존대로 한 번만 비율. 같은 규칙을 질의 조건 값(`compile_plan`의 필터: 단위 `%`인 30 → 0.3)과 계산 피연산자·제시 값(`calculate._number`)에도 적용.
- R21-2 계산: 결과 단위가 `%`이면 `percent` 타입을 유지한다(50 % × 2 = 100 %, 50 % ÷ 2 = 25 %, 백분율 합계·증감률). `%` 결과의 다른 배율 환산(`target_unit` 배율 ≠ 1)은 구조 질의와 같이 `UNIT_MISMATCH`.
- 검증: ruff 통과, PostgreSQL 17 포함 1364 통과·1 건너뜀.

## feat/api-web

계약 10장(10.1 문맥, 10.2 엔드포인트, 10.3 이벤트, 10.5 오류)과 4.9·1.10·3.13의 API·웹 연결, 배포 구성(그룹 4 X-02–X-07, X-11, X-12 API 일부, X-14). 기준(사용자): 새로 구축, 기존 PoC API·데이터 호환 없음(10.4·X-01·X-08–X-10·X-15·X-16·기능 플래그 전환은 하지 않음), 새 역할·권한 없음.

### HTTP 공통 경계 (X-02)
- 오류 등록표 `apps/api/errors.py` `ERROR_REGISTRY`: 공통·저장소·수집·모델·도구 코드표와 API·파서 코드를 한 곳에서 합치고(같은 코드의 범주가 다르면 시작 시 실패) 상태는 10.5 범주표로 정한다. 유지한 예외: `AUTH_REQUIRED` 401(구현 결정 그대로), `DUPLICATE_DOCUMENT` 409, `INGESTION_FAILED` 502, 크기 상한 413. `LENGTH_REQUIRED`는 계획 표대로 411 → 422. 코드베이스에서 오류 생성자에 쓰인 모든 코드가 등록표에 있는지 구문 트리로 검사한다(`test_api_contract_boundary`).
- 저장소 오류: 내부 신호(`STATE_VERSION_MISMATCH`, `PHASE_MISMATCH`, `STALE_WORKER` 등)와 `internal` 범주는 `INTERNAL_ERROR` 500, 그 밖의 계약 코드(`SECURITY_DECISION_STALE`, `CURSOR_INVALID`, 태그 검증 `INVALID_REQUEST` 등)는 그대로 돌려준다.
- `X-Contract-Version`: 모든 응답에 `0.5.0`, 요청 헤더의 major가 다르면 `UNSUPPORTED_CONTRACT_VERSION` 422, 헤더가 없으면 확인하지 않는다.
- **신뢰 경계(D-01 확인 필요, 개발용 구현):** 운영은 신뢰된 앞단이 10.1 위치에 문맥을 넣고 API는 그 앞단 뒤에서만 받는다(운영 compose는 API를 기본 loopback에 바인드). 개발용으로 `INDEXER_DEV_ACTOR`(한 줄 JSON `RequestContext`)를 두었다. `INDEXER_DEV_AUTH=1`이 아니면 앱 시작을 거부하고, loopback 요청(`Auth.local`) 중 문맥이 전혀 없는 요청에만 주입한다. 문맥을 보낸 요청은 항상 자기 문맥을 쓰므로 브라우저가 역할을 고르지 않는다. 본문 모델의 `context`는 이 주입 때문에 선택 필드가 되었고, 없으면 요청 문맥 의존성이 `INVALID_REQUEST`를 낸다.
- `GET /v1/context`(계약 밖 추가, 의도): 받은 요청 문맥의 `actor`·권한(1.7 `permissions_for`)·`access_scope.collection_ids`·개발 주입 여부. 웹이 메뉴(보안 승인은 `document_approval`)와 업로드 컬렉션 선택지를 정하는 데만 쓰며 각 엔드포인트는 따로 판정한다.

### 엔드포인트 (10.2)
- 문서: `GET /v1/documents`(4.9 문서 목록 — 진행 상태 확인이 허용된 문서의 `DocumentStatusView`, `can_access`이거나 소유자면 컬렉션·태그·형식·크기 속성 추가; 계약 표에 없는 목록 경로를 4.9 목록 규칙으로 추가), `GET .../events`(10.3 SSE), `GET .../source-units`(`Page<SourceUnit>`, 사전 검사 원본 단위), `GET .../regions`·`.../regions/{id}/image`(내용 접근 확인 후 `CAPABILITY_UNAVAILABLE` 422 — 영역 저장소가 없어 빈 페이지로 "영역 없음"을 주장하지 않음), `GET .../elements/{element_id}`(`generation?`, `range?`=JSON `ElementRange`; 일반 경로는 `can_access` + `ensure_assessed(direct_read)`, 기본 세대는 활성 세대; `document_approval`의 승인 검토 경로는 판별 확인 없이 활성 또는 최신 세대; 요소 없음·제공 불가는 `EVIDENCE_NOT_FOUND`), `POST .../reprocess`(202), `PUT .../tags`, `PUT .../access-tags`.
- 보안 승인: `GET /v1/security-reviews`(`approval_state` 기본 `pending`은 `SecurityStore.list_pending`, 그 밖은 문서 목록 + 같은 판정; 항목에 `file_name`을 더함 — 제목이 없는 문서가 대부분이라 의도한 추가), `GET .../security`(`SecurityService.review_history`), `POST .../security/decisions`(`SecurityService.decide`, 응답 `DocumentStatusView`; 기대 상태 버전·근거 불일치·대기 아님·삭제는 `SECURITY_DECISION_STALE`). `document_approval` 없으면 `PERMISSION_DENIED` 403, 범위 밖 문서는 미존재와 같은 404.
- 설정(`require_settings` = 삽입 토큰 거부): `GET`·`PUT /v1/security-assessment-settings`(저장할 때마다 추가 지침 버전 증가, 빈 지침은 `null`; 저장 이력이 없으면 기본 지침 버전과 `updated_by`·`updated_at = null`을 돌려준다 — 계약은 필수 필드지만 저장한 적이 없음을 그대로 표현; 기본 지침 파일 없이 뜬 API는 `PUT`을 `DEPENDENCY_UNAVAILABLE` 503으로 거부해 `not-loaded` 버전으로 저장하지 않음), `GET /v1/model-providers`(목록, 저장소에 `list_providers` 추가)·`GET`·`PUT`·`DELETE /v1/model-providers/{id}`·`POST .../validate`, `GET /v1/models`(`model_type`·`task_type` 필터)·`GET`·`PUT`·`DELETE /v1/models/{id}`·`POST .../validate`, `GET`·`PUT /v1/task-model-defaults`(나열한 작업 유형만 바꾸고 저장된 `updated_at`으로 CAS). 쓰기는 요청 문맥을 받는다(`updated_by`). 검증 응답은 `{provider|model, validation: {ok, error, capabilities}}`.
- `credential`은 쓰기 전용: `build_gateway`가 `--secrets-dir`/`INDEXER_SECRETS_DIR`이 있으면 같은 디렉터리를 쓰기 공급자로 넘기고, 등록에는 `credential_ref`만 남는다. 생략하면 유지. 응답·로그에 값이 없음을 테스트로 확인.
- `GET /v1/model-options?task_type=`: `document_upload` 또는 `document_search` 권한, 1.10 선택 표의 작업 유형만(그 밖 `INVALID_REQUEST`), 사용 가능한 모델과 기본 모델(선택지에 있을 때만).
- 기존 업로드·제어·실행 엔드포인트는 그대로(라우터 분리: `apps/api/routes/documents.py`·`security.py`·`models.py`, 공용 `deps.py`).

### 문서 이벤트 (10.3, X-11 구현 결정)
- `store/document_events.py` + 마이그레이션 `0009_document_events.sql`(`{documents}.events`): 상태 변경과 같은 트랜잭션에서 저장소가 이벤트를 추가한다. `document.phase`(`transition`에서 단계·정밀 처리 진행률이 바뀔 때), `document.control`(`record_change`의 제어·재처리 요청, `accepted`·`paused`), `document.security`(`record_assessment`·`record_decision`에서 승인·판별 상태가 바뀔 때, 분류·판별 상세·원문 없음). 문서 안 `id` 단조 증가(PostgreSQL은 생산자마다 잠그는 행이 달라 문서별 advisory lock으로 직렬화). `document.region`은 영역 저장소가 없어 만들지 않는다.
- SSE: 연결 전 진행 상태 확인(404), `Last-Event-ID` 이후만, 묶음마다 현재 값으로 받는 사람 필터(진행 상태 확인이 더는 허용되지 않으면 종료, `document.security`는 소유자·`document_approval`만). 문서가 처리 중이 아니면 남은 이벤트를 보내고 닫고, 아니면 `INDEXER_RUN_WAIT_SECONDS` 안에서 기다리며 15초마다 SSE 주석을 보낸다(클라이언트가 이어 받음). 깨우기 신호(LISTEN/NOTIFY)는 쓰지 않고 0.5초 조회.

### 재처리·태그 (3.12, 4.9)
- `IngestionControl.reprocess`: 지원 범위는 문서 전체를 `extract`부터(기본 단계) 새 세대로 다시 만들고 `publish`가 게시하는 것뿐이다(활성 세대는 그동안 계속 검색). 같은 대상·사유·경로·모델·단계의 대기 요청은 합친다(`{accepted, job_ids, merged_into}`). 영역 지정·경로 지정·다른 `from_step`·재처리 전용 모델 선택은 `CAPABILITY_UNAVAILABLE`(영역 저장소와 단계별 재실행이 없음, 아무것도 등록하지 않음). 승인 대기·거부는 `SECURITY_APPROVAL_REQUIRED`, 첫 처리 중이거나 미완료 작업이 있으면 `CONTROL_NOT_ALLOWED`. 재처리 결과가 품질 게이트를 통과하지 못하면 게시하지 않고 문서를 검토 대기로 되돌리지 않는다(작업 결과에 기록).
- `set_tags`(재임베딩 없음, 보안·접근 상태 불변), `set_access_tags`(처리 중이면 `CONTROL_NOT_ALLOWED`, 색인에 접근 속성이 없으므로 다음 요청부터 반영; 하위 문서 색인이 없어 전파 대상 없음). 제어·재처리·태그 요청은 모두 `DocumentChangeEvent`(거부 포함; 존재하는 문서에만).
- `tools/read.py`의 `element_view`를 `read` 도구와 요소 열람 엔드포인트가 함께 쓴다.

### 웹 (`apps/web/src`)
- `api.ts` 재작성: 계약 응답 타입(문서 상태·목록, 보안 판별·결정·설정, 모델 등록, 실행·답변·인용), JSON 호출, 업로드(컬렉션·태그·모델 선택·외부 전송 금지·중복 재등록), 원본 다운로드, `fetch` 기반 SSE 리더(`Last-Event-ID` 이어 받기 — `EventSource`는 헤더를 못 보냄), 상태·경고·작업 유형 라벨.
- 화면: 문서 관리(`Documents.tsx`: 업로드 카드, 문서 목록과 문서 이벤트로 실시간 갱신, `parser_unavailable_text_and_tables_only` 등 경고 배너, 실패 원인과 `UserAction`, 소유자·승인권자에게만 보이는 승인 상태, 일시 중단·재개·다시 시도·재처리·삭제(승인 대기·거부는 삭제만), 원본, 태그 편집), 문서 대화(`Chat.tsx`: `wait=false` 실행 + 실행 이벤트 진행 표시, 검색 중단, 질문 모델 선택, 문서 범위, 인용 열기, 확인 필요·미확인 범위 표시, 대화 이력은 `GET /v1/conversations/{id}`에서 — 브라우저에는 대화 ID만), 보안 승인(`SecurityReviews.tsx`: `document_approval`일 때만 메뉴, 상태별 목록, 판별 결과·보안 요소·지침 버전, 원본 열기, 사유 입력 승인·거부, `SECURITY_DECISION_STALE`이면 최신 상태 다시 표시), 설정(`Settings.tsx`: 공급자 연결(인증 정보 쓰기 전용 입력, 설정 여부만 표시), 등록 모델, 작업 유형별 기본·대체 모델, 보안 판별 추가 지침과 버전).
- 디자인: 기존 토큰(`#3B8649` 강조는 주 동작·초점·활성 상태에만) 유지, 새 클래스는 `.list-row` 정도.
- **삭제한 화면:** `XlsxJoin`, `XlsxStructure`, `VisualAssets`, `TableRelations`, `EmbeddingModels`, `ParserModels`, `ServerSettings`, `IngestionDocuments`, `ProcessProgress`, `DocumentChat`(새 화면으로 대체)과 그 전용 스타일(진행 그림 `pp-*`, 이미지 검토 `image-*`, XLSX 격자 `xlsx-*`). 검색 페이지(`/search`)도 없앴다(구조 12장에 별도 화면 없음, `/v1/retrieve` 삭제됨).

### 배포 (X-14)
- `docker-compose.dev.yml`: PostgreSQL 17(헬스체크), Qdrant는 `qdrant` 프로필(선택). API·작업자는 호스트에서 `make dev-db`·`run`·`ingest-worker`·`run-worker`·`web-dev`.
- `docker-compose.prod.yml`: `postgres`, `pipeline`(API, 서비스 이름·상태 디렉터리 유지), `ingest-worker`, `run-worker`(같은 이미지, compose `command`). 공유: `INDEXER_DATABASE_URL`, `/data/objects`, `/secrets`(설정 화면에서 넣은 인증 정보), 읽기 전용 기본 판별 지침 파일(`INDEXER_BASE_INSTRUCTIONS`), 선택 `INDEXER_QDRANT_URL`. 품질 게이트 값은 필수 변수(제품 기본값 없음). API 기본 바인드 `127.0.0.1`, `INDEXER_DEV_AUTH=0`·`INDEXER_DEV_ACTOR` 비움. `docker compose config -q` 통과(두 파일).
- `.env.example`·`.env.production.example`: 새 키만(PoC 파서·임베딩·LLM 변수 제거, 비밀값 없음). `Dockerfile` 기본 명령은 API(작업자 명령은 주석으로 안내).

### 테스트
- 새 모듈(메모리·PostgreSQL): `test_api_documents` 9(목록의 진행 상태 경로·속성 노출, SSE 순서·`Last-Event-ID` 이어 받기·접근 불가 404, 제어 이벤트, 원본 단위·요소 열람(범위 `char_span`)·접근 불가와 미존재의 동일 응답·`EVIDENCE_NOT_FOUND`, 승인 대기 문서는 승인 검토 경로만, 영역 미지원, 재처리 수락·병합·거부·새 세대 게시·변경 이력, 승인 대기·처리 중 재처리 거부, 태그·처리 중 접근 태그 거부), `test_api_security` 4(검토 목록·상세는 승인권자만, User 403, stale 결정·사유 없음·User 결정 거부, 승인 후 재개·게시와 다른 User 비공개, 앞단 범위 밖 404, 지침 저장 버전·비우기·삽입 토큰 403), `test_api_models` 3(인증 정보 쓰기 전용 — 응답·로그에 없음·생략 시 유지, 모델·기본 모델·`MODEL_TYPE_MISMATCH`·옵션·`MODEL_IN_USE`, 설정 접근 확인 403/401). `test_api_contract_boundary` 7(등록표 누락 코드 없음, 범주별 상태, 계약 버전 헤더, `/v1/context`, `LENGTH_REQUIRED` 422, 개발 문맥 주입(loopback·문맥 없음만, 보낸 문맥 우선)과 개발 외 거부).
- 검증: ruff 통과, `import apps.api.main` 통과, 계약 대조 124개·차이 2(기존 `Document.owner`, `DocumentStatusView: extra warnings`), DB 없이 940 통과·241 건너뜀, PostgreSQL 17 포함 1180 통과·1 건너뜀, `npm run build`(tsc + Vite) 통과. 메모리 저장소 + 개발 문맥으로 API를 띄워 `/v1/context`·업로드·문서 목록·설정·검토·모델 옵션·실행 생성과 웹 경로(`/`, `/chat`, `/reviews`, `/settings`)를 확인했다(등록 모델이 없어 실행은 `internal_error`로 끝나는 것이 정상).

### 남은 일
- D-01: 실제 앞단의 문맥 구성·검증과 우회 차단 시험(운영 전). 웹은 앞단이 문맥을 넣는다고 가정하며 개발에서만 `INDEXER_DEV_ACTOR`로 동작한다.
- 영역 저장소가 없어 `regions`·영역 이미지·`document.region` 이벤트·영역 단위 재처리가 `CAPABILITY_UNAVAILABLE`/미생성. 재처리의 `from_step`(판별·모델 구성·표현·임베딩)·경로 지정·재처리 전용 모델 선택도 같다.
- 계약 10.2 중 이번에 열지 않은 것: `overrides`, `review-items`·`resolve`(품질 검토 대기열), `revision-candidates`·`revision`, `persist`(임시 문서 영구 전환) — 해당 저장소·기능이 아직 없다.
- 문서 SSE는 0.5초 조회(LISTEN/NOTIFY 깨우기 없음), 실행 SSE는 기존 방식 그대로. 문서 목록은 문서마다 사실을 따로 읽는다(N회 조회).
- 상위 → 하위 문서 색인이 없어 접근 태그 전파·포함 원본 판정이 비어 있다.
- 모델 설정 화면은 어댑터가 허용한 설정 키를 입력 칸으로 보여 주지 않고 JSON으로 받는다(어댑터 선언을 돌려주는 엔드포인트 없음).
- 기존 구조 문서(`docs/implementation/01-architecture-pipeline.md`·`02-contracts-api-web.md`)와 사용자 안내(`docs/user-guide`)의 PoC 화면·설정 설명 갱신.

### 리뷰 반영: API·웹 1차(R01–R18, 화면 누락)
- 각 항목을 코드로 재현해 확인한 뒤 고쳤다(새 백엔드 테스트 11개는 수정 전 코드에서 실패). R06은 공급자 수정만 타당(모델 수정은 이미 쓰기 가능한 필드만 보냄).
- 재처리(3.12·3.13): 요청자의 `data_policy`를 작업에 싣고(병합 시 더 제한적인 정책으로 결합, 대기 작업 `update_waiting_payload`), 추출·판별·임베딩이 문서 정책과 결합한 정책을 쓴다(`JobContext.processing_document`) — R01. 재처리는 원본을 현재 판독기로 다시 읽고 작업 시도별 키 + 펜스 진행 기록으로만 재사용(R13). 이전에 판별한 범위에서 내용 해시가 바뀐 항목만 `trigger = reprocess`로 판별한 뒤 게시하고, 승인이 필요하면 게시 작업이 결정을 기다린다(R02, `SecurityService.unassessed`). 후속 작업은 상위 작업의 우선순위를 이어받는다(R17). 재처리 상태를 검색 가능 상태와 분리해 `DocumentStatusView.reprocess`(구현 필드, 계약 대조 허용 차이 추가)와 `document.reprocess` 이벤트로 제공(R10).
- 요소 열람 API: 도구와 같은 판별 항목(`element_check_items`, 데이터셋 표는 머리글 셀) + 응답 직전 접근 재확인(R03). `element_view`는 문자 범위(텍스트)·셀/행 범위(그리드 표)만 적용하고 나머지는 `CAPABILITY_UNAVAILABLE`(R09). 원본 단위 조회는 원본에서 온 라벨(시트명 등)만 제공 전 판별, 실패 시 `label = null`(R18).
- 승인 상세는 상태 버전 전후 확인으로 상태·이력을 한 시점으로 읽는다(`review_snapshot`, R11). 기본 모델 일괄 저장은 전부 검증 후 한 트랜잭션(R14). 같은 실행 조건의 모델 수정은 검증된 능력을 유지(좁히기만 허용, R15). 공급자 연결·인증 정보 변경 시 모델 검증 결과를 무효화(R16).
- 웹: 최종 실행 조회를 그대로 반영(R04), 실행 생성·추적 분리와 같은 `run_id` 재연결·복구(R05), 공급자 쓰기 필드만 전송(R06), 승인 목록·대화 이력·문서 선택 페이지 처리(R07), SSE 커서를 이벤트마다 갱신·중복 제거(R08), 재처리 상태 표시(R10), 승인 근거 전부 로드 후 결정 버튼 활성(R11), 인용 `citation_id` 대조 후 재조회(R12), 모델 수정 시 능력 유지(R15). 화면 누락: 업로드 다중 임베딩·질문 임베딩·재순위 모델 선택, 컬렉션·태그 질문 범위, 답변 확인 범위·미확인 사유(`run.coverage`, 답변 coverage), 멈춘 이유·계산 단계, 접근 태그 변경, 원본 구조·요소 구조 보기, 전체 작업 유형 기본 모델.
- 남은 점: 문서의 요소 목록 API가 없어 요소 구조는 인용에서만 연다. 재처리 모델 선택은 백엔드가 아직 `CAPABILITY_UNAVAILABLE`. 웹은 빌드만 확인했고 브라우저 실행 확인은 하지 않았다.
- 검증: ruff 통과, `npm run build` 통과, PostgreSQL 17 포함 1422 통과·1 건너뜀.

### 리뷰 반영: API·웹 2차(R01-1, R02-1, R04-1, R05-1, R10-1, R16-1, R18-1, R19–R22) + CI
- CI 실패: 새 테스트 파일의 fixture import가 ruff F811에 걸렸다(지난번 ruff를 `apps`·`packages`에만 돌림). 모듈 별칭으로 fixture를 가져오고 저장소 전체 `ruff check`로 확인.
- 모두 재현해 타당성 확인 후 수정(새 백엔드 테스트 8개는 이전 코드에서 실패).
- R01-1 병합 대상이 확인과 갱신 사이에 임대되면 새 작업을 등록하지 않고 `CONTROL_NOT_ALLOWED`(실행 중 재처리 거부 규칙 유지). R02-1 변경 판정은 페이지·시트 완전성이 아니라 판별 기록의 범위·종류·해시 단위(`SecurityService.changed`). R10-1 승인 거부 시 그 결정의 트랜잭션에서 재처리의 미완료 작업을 취소하고 상태 `rejected`(이벤트 포함, `on_rejected`, `JobStore.cancel_jobs`). R18-1 원본 단위 조회도 라벨 판별 후 접근 재확인.
- 모델 등록: R16-1 연결이 바뀌면 이전 검증 실패를 새 상태의 입력으로 쓰지 않음(구조적 설정만 반영). R19 새 연결에서 실제로 쓰는 `settings_hash`를 새 모델 버전으로 기록(이전 버전 불변, `ModelUsage.settings_hash` 일치). R20 인증 정보 교체는 참조가 같아도 새 `connection_version`(`put_provider(reconnect=True)`)이라 이전 인증 정보의 늦은 검증 결과는 버려진다.
- 웹: R04-1 현재 답변에 없는 인용 발췌는 표시하지 않음(비동기 조회 완료 시에도 확인). R05-1 대화 복구 중 질문 차단 + 복구 결과를 `run_id` 기준 병합. R10-1 `rejected` 표시, 검색 가능 여부는 서버 `searchable`로만 안내. R21 실행 조건(유형·공급자·모델 이름·설정)이 같을 때만 기존 능력 전송. R22 문서 이벤트 404면 추적 종료 후 목록 재조회.
- 검증: 저장소 전체 ruff 통과, `npm run build` 통과, PostgreSQL 17 포함 1433 통과·1 건너뜀. 웹은 브라우저 실행 확인 안 함.

### 리뷰 반영: API·웹 3차(R05-2, R16-2, R19-1, R20-1, R21-1, R23, R24)
- 모두 재현해 타당성 확인 후 수정(새 테스트 6개는 이전 코드에서 실패).
- R19-1 공급자 변경과 소속 모델의 가용성·설정 해시·능력 갱신을 한 저장소 트랜잭션으로(`ModelRegistryStore.transaction`); 동시 변경으로 비교 갱신이 실패하면 다시 읽어 맞추고, 끝내 못 맞추면 전체를 되돌린다.
- R20-1 인증 정보는 저장할 때마다 고유 참조(`SecretWriter.store`)로 쓰고, 연결 버전과 함께 확정된 뒤에야 이전 인증 정보를 폐기(`discard`); 저장 실패 시 새 인증 정보를 폐기. 이전 연결 버전으로 고정된 호출은 `MODEL_UNAVAILABLE`로 실패하고 다른 인증 정보로 실행되지 않는다. 강제 버전 증가 플래그는 필요 없어져 삭제.
- R21-1 연결의 종류·주소가 바뀌면(해시 변경) 모델 능력을 새 어댑터의 선언으로 되돌린다(이후 검증이 좁힘). R16-2 검증 결과는 해시·모델 유형·공급자가 같을 때만 유지(연결 변경은 같은 트랜잭션의 갱신이 무효화).
- R24 승인 거부로 취소한 재처리 작업에 `cancel_reason`을 기록(`JobStore.cancel_jobs(result)`)하고, `rejected`는 그 기록으로만 판정(현재 승인 상태로 추론하지 않음).
- 웹: R05-2 대화 복구 시 서버 기록에 아직 없는 진행 중 실행만 답변 없이 유지하고, 완료된 답변은 서버 기록·실행 조회에서만 표시; 기록 조회 실패는 안내와 다시 불러오기. R23 모델 설정 JSON은 객체만 허용.
- 검증: 저장소 전체 ruff 통과, `npm run build` 통과, PostgreSQL 17 포함 1440 통과·1 건너뜀. 웹은 브라우저 실행 확인 안 함.

### 리뷰 반영: API·웹 4차(R05-3, R19-2, R20-2, R21-2, R25–R27) + 자체 검토
- 지적 7건을 재현 테스트로 확인 후 수정. 경합 지적은 독립된 두 DB 연결(스레드)로 PostgreSQL에서 재현(R25 수정 전 실제 데드락).
- 모델 등록 잠금 순서 통일: 공급자 → 모델. `lock_provider`(변경은 배타, 모델 쓰기는 공유)와 `lock_model`을 트랜잭션 안에서 잡고, 쓰는 값은 그 잠금 아래에서 읽는다. `record_validation`도 공급자 → 모델(R25). 모델 등록·수정·사용 설정이 공급자 공유 잠금 안에서 해시를 계산·저장(R19-2). 공급자 수정은 잠금 이후 현재 인증 정보 참조를 읽는다(R20-2). 연결이 바뀌면(인증 정보 포함) 능력을 어댑터 선언으로 초기화(R21-2).
- 인증 정보: 이 등록 기능이 해당 공급자용으로 만든 참조이고 다른 공급자가 쓰지 않을 때만 폐기(R26, `system_credential`); 고유 접미사까지 고려한 이름 길이(R27); 파일 삭제 실패는 기록만 하고 확정된 변경을 실패로 만들지 않음.
- 자체 검토(독립 검토 포함)에서 추가로 찾은 것: 모델 쓰기가 잠금 없이 읽은 값으로 동시 수정을 덮어쓰는 문제(PostgreSQL 재현, `lock_model`로 수정), 같은 공급자 ID 동시 최초 등록 시 인증 정보 누수(롤백 후 잠긴 행으로 재실행), 기본 모델 저장의 모델 잠금을 `model_id` 순서·작업 유형 순서로 고정(실행 계획에 따른 잠금 순서 의존 제거; 이 경우 데드락은 재현되지 않았으나 순서를 명시), 능력 비교를 집합으로(순서만 다른 새 모델 버전 방지).
- 웹: R05-3 복구 시작 시 확인 전 답변 제거, 실행 조회 404면 답변 제거(취소·인용 경로 포함); 답변 표시를 현재 대화·세션·복구에 대해 확인된 경우로 렌더 단계에서 제한(세션 변경 직후 한 프레임 노출 방지).
- 검증: 저장소 전체 ruff, `npm run build`, PostgreSQL 17 포함 1455 통과·1 건너뜀. 웹은 브라우저 실행 확인 안 함.

### 리뷰 반영: API·웹 5차(R19-3, R05-4, R26-1) + 자체 검토
- R19-3 PostgreSQL에서 재현(잠금 대기 중 상대가 새 현재 버전을 커밋하면 JOIN 재평가로 존재하는 모델·공급자가 `NOT_FOUND`). 잠금 조회를 "기준 행만 잠금 → 잠금 후 현재 버전 JOIN 조회"로 바꿨다(`_current_provider`/`_current_model` 한 곳, 레지스트리의 모든 잠금 경로가 이를 거침). 다른 저장소의 잠금 조회는 단일 테이블이거나 대기 없는 `SKIP LOCKED`라 해당 없음. 반대 방향(모델 잠금 보유 중 버전 변경, 공급자 잠금 보유 중 연결 변경) 경합 테스트 추가.
- R26-1 이 등록 기능이 저장한 인증 정보 참조(`file:provider-…-<16 hex>`)는 다른 공급자가 직접 지정할 수 없다(`INVALID_REQUEST`). 그래서 교체 후 폐기가 다른 공급자에게 영향을 줄 수 없고, 참조 확인과 삭제 사이의 경합이 없다(공유 여부 확인은 필요 없어 삭제).
- R05-4 웹: 세션·복구 세대 식별자를 모든 비동기 답변·상태 갱신(추적, 실행 조회, 취소, 질문 생성, 인용 열람, 복구)에 적용해 이전 세대에서 시작한 응답은 무시.
- 자체 검토에서 추가로 찾은 것: 복구 시작 시 진행 중 실행을 대화 구분 없이 남겨, 다른 대화로 바꾸면 이전 대화의 실행이 새 화면에 남고 추적되지 않음 → 같은 대화를 다시 불러올 때만 유지.
- 덮어쓰기 관련 설명 정정: 앞선 보고의 "덮어쓰기"는 Git·파일 실패가 아니라 모델 동시 쓰기의 갱신 유실이며, 회귀 테스트가 `450173f` 코드에서는 멈춤 지점이 달라 경합을 만들지 못했다는 뜻이었다.
- 검증: 저장소 전체 ruff, `npm run build`, PostgreSQL 17 포함 1460 통과·1 건너뜀. 웹은 브라우저 실행 확인 안 함.

### 리뷰 반영: API·웹 6차(R05-5) + 자체 검토
- R05-5 같은 세션 안에서도 같은 실행(run_id)의 상태·답변을 쓰는 요청은 시작 순서로 정렬한다: 실행마다 요청 순번을 두고, 나중에 시작한 요청이 이미 쓴 뒤에는 먼저 시작한 요청의 응답을 쓰지 않는다(`Chat.tsx` `ticket`/`begin(runId)`: 실행 조회, 상태·답변 이벤트, 취소, 인용 열람의 답변 갱신). 세대(세션·복구) 검사는 그대로 함께 적용.
- 자체 검토에서 찾은 것: 추적 루프의 실행 조회 응답이 더 최신 쓰기에 밀려 버려질 때 루프가 끝나 실행이 진행 중으로 남을 수 있었다 → 버려진 경우 실행 조회를 다시 한다.
- 검증: `npm run build` 통과(웹만 변경). 브라우저 실행 확인 안 함.

### 리뷰 반영: API·웹 7차(R28–R32)
- R28 PostgreSQL 두 연결로 재현(승인: 보안 상태 → 처리 상태, 게시: 처리 상태 → 보안 상태 → 데드락). 승인 결정이 트랜잭션 처음에 문서·처리 행을 잠근다(`lock_for_change`) — 저장소 공통 순서(문서 → 처리 → 보안 상태 → 작업). 보안 상태를 먼저 잠그고 처리 상태를 잠그는 다른 경로는 없었다.
- R29 재현(첫 검사 뒤 접근 태그 변경 시 범위 밖 승인권자의 승인이 확정됨). 승인 권한·접근 범위를 잠긴 문서로 다시 판정한 뒤 같은 트랜잭션에서 결정을 저장. 접근 태그 변경도 같은 문서 잠금을 잡으므로 둘은 직렬화된다.
- R30 게이트웨이 결정 경로로 재현(모델과 공급자를 따로 읽어 다른 시점의 해시·연결이 섞임). 모델과 현재 연결을 한 문장(한 스냅숏)으로 읽는 `get_model_with_provider`로 결정의 두 경로를 바꿨다. 공급자 변경은 소속 모델과 한 트랜잭션이라 이 쌍은 항상 맞는다. 버전 고정 호출(`pinned`)은 불변 버전을 읽어 해당 없음.
- 웹: R31 원본 구조·요소 화면은 접근 여부를 가르는 값(검색 가능·단계·승인·판별·일시정지)이 바뀌거나 재조회가 거부되면 지우고 다시 읽는다(진행 이벤트마다가 아니라). R32 문서 상태·목록 쓰기는 요청 순번으로 최신 요청의 응답만 반영.
- 검증: 저장소 전체 ruff, `npm run build`, PostgreSQL 17 포함 1465 통과·2 건너뜀(하나는 메모리 DB에서 의미 없는 경합 테스트). 웹은 브라우저 실행 확인 안 함.

### 리뷰 반영: API·웹 8차(R05-6, R31-1, R32-1, 테스트 검증) + 재검토
- R05-6 실행 이벤트 `answer.completed`는 답변 본문을 쓰지 않고 완료 신호로만 쓴다. 표시하는 답변은 항상 그 뒤의 실행 조회(현재 접근 판정)로 확정(서버 이벤트 스트림은 실행이 끝나면 닫히고 곧바로 실행 조회).
- R32-1 문서 상태 반영 여부를 돌려주고(`apply` → bool), 버려진(오래된) 응답으로는 진행 추적 종료를 판단하지 않는다.
- R31-1 원본 구조는 접근 관련 값이 바뀔 때와 목록을 새로 고칠 때마다 다시 확인한다. 세션 처리는 재검토에서 고쳤다(아래).
- 순서 규칙을 `apps/web/src/ordering.ts`로 모으고(`createCounter`·`createLatest`·`createTargetOrder`·`createGeneration`), 응답 순서가 뒤바뀌는 경우를 재현하는 웹 테스트(`ordering.test.ts`, `npm test`, Node 테스트 러너)를 추가해 CI에서 실행.
- 경합 테스트 보강: `_race`와 승인·게시 데드락 테스트가 두 스레드의 종료, 두 결과의 기록, 양쪽 성공(공급자 변경 성공 포함)까지 확인. CI에 PostgreSQL 서비스를 추가해 PostgreSQL 전용 테스트(잠금 순서·경합 포함)가 CI에서도 실행된다(이전에는 항상 건너뜀).
- 재검토(독립 검토 포함)에서 찾아 고친 것: 세션 객체로 행을 다시 만들던 방식은 (1) 세션이 바뀐 렌더 한 번 동안 이전 사용자의 목록을 그릴 수 있었고 (2) 임베드 토큰 갱신마다 목록을 비우고 입력 중인 태그를 잃었다. 이제 목록 항목에 읽은 요청자(사용자·역할·범위)를 붙이고, 현재 요청자의 것만 렌더 단계에서 그리며, 세션의 요청 문맥이 확인되기 전에는 행을 숨긴다(같은 사용자의 토큰 갱신은 행 상태 유지, 다른 사용자는 이전 항목을 그리지 않음; 다른 사용자의 목록 커서는 버림). 남은 경미한 점: 목록 새로 고침으로 접근 값이 바뀌면 열린 원본 구조를 두 번 읽는다(앞 응답은 버려짐).
- 남은 점: 대화 화면은 세션 객체가 바뀌면(토큰 갱신 포함) 답변을 숨기고 대화를 다시 불러온다(안전하지만 갱신 때마다 잠깐 다시 불러옴). 웹 테스트는 순서 규칙 자체를 검사하며, 화면 컴포넌트의 연결은 검사하지 않는다.
- 검증: 저장소 전체 ruff, `npm run build`·`npm test`, PostgreSQL 17 포함 1465 통과·2 건너뜀. 웹은 브라우저 실행 확인 안 함.

### 리뷰 반영: API·웹 9차(R33, 화면 테스트)
- R33 세션·요청 문맥 검증을 화면마다 두지 않고 App 한 곳에서 공통으로 처리(`AccessGate`): 요청자가 현재 세션으로 확인되기 전에는 권한에 의존하는 모든 화면(문서 관리·대화·보안 승인·설정)을 숨기고(마운트는 유지해 같은 사용자의 토큰 갱신은 화면 상태를 지킴), 요청자(사용자·역할·범위·권한)가 바뀌면 같은 렌더에서 화면 전체를 새로 마운트한다. App이 보관하는 대화 검색 범위 선택지(문서 목록)는 읽은 세션과 함께 보관해 그 세션에서만 보인다(`forSession`). 메뉴·개발용 안내는 확인된 요청자만 따른다. 문서 관리의 개별 처리(8차)는 이 공통 장치로 대체해 삭제.
- 보안 승인 상세는 세션마다 다시 읽고, 목록·상세 모두 가장 나중에 시작한 조회만 반영(이전 세션·문서의 느린 응답 무시).
- 재검토에서 고친 것: 승인 화면의 권한 판정을 확인된 요청자 기준으로만 하면 토큰 갱신 중 화면이 "권한 없음"으로 바뀌어 상태를 잃음 → 게이트 안 화면은 마운트된 요청자 기준(숨김 상태), 메뉴만 확인된 요청자 기준.
- 웹 테스트: 테스트를 esbuild(Vite에 포함)로 묶어 Node 테스트 러너로 실행(`npm test`, `scripts/test.mjs`)해 실제 TSX 컴포넌트를 React 렌더러로 검사(게이트의 숨김·표시, 요청자 식별, 세션별 보관 데이터) + 순서 규칙 테스트. 새 패키지는 설치하지 않았다. 브라우저 DOM에서의 상호작용(세션 전환 중 상태 변화) 테스트는 DOM 테스트 도구가 없어 아직 없다.
- 검증: 저장소 전체 ruff, `npm run build`·`npm test`(7). 파이썬 코드는 변경 없음.

## chore/operator-docs-cleanup

- 운영 문서 재작성: README, 사용자 안내 01(구성·요구 사항·개발 1–6단계·운영 1–7단계·요청 문맥과 앞단 프록시·운영·품질 게이트·워커 옵션·환경 변수 표)·02·03(엔드포인트 표를 실제 라우트와 대조), 구현 문서 03·05·08·02, `external_tools.md`. 보안 판별 기본 지침 예시 `deploy/security-base-instructions.example.md`를 추가.
- 실행 경로 정리: `make ingest-worker`/`make run-worker`가 `.env`의 객체·인증 정보 경로, 기본 지침, 품질 게이트 값을 그대로 쓰고, API의 모델 게이트웨이도 `INDEXER_SECRETS_DIR`(`config.secrets_root`)를 따른다. `.env.example`은 `make dev-db`의 DB 주소와 작은따옴표로 감싼 `INDEXER_DEV_ACTOR`를 담는다(따옴표 없으면 `uv --env-file`이 JSON 따옴표를 지워 API가 시작하지 못함).
- 운영 이미지 결함 수정: 휠 설치(`--no-editable`)에 마이그레이션 SQL이 빠져 `migrate()`가 0건을 적용하고 성공해, 워커가 `jobs.jobs`/`runs.runs` 없음으로 반복 실패했다. `package-data`로 SQL을 포함하고, 마이그레이션 파일이 없으면 시작을 거부한다.
- 진단 로그: 모델 호출 실패(`agent` 런타임)와 보안 판별 모델 없음·호출 실패를 WARNING으로 남긴다(이전에는 운영자가 원인을 볼 수 없었음).
- 미사용 코드 삭제(vulture, 진입점 기준 import 도달성, `tsc --noUnusedLocals`): 도달하지 않는 모듈 9개와 그 테스트, 쓰이지 않는 함수·상수, 웹 `Chat.tsx`의 순서 처리를 `ordering.createGeneration`으로 통일.
- 검증: 문서 절차를 격리 환경에서 실제로 따라 함. 개발(DB·API·워커·로그인·업로드·모델 등록·게시), 운영 compose(`config -q`, `up --build --wait`, 접근 키 로그인과 요청 문맥으로 업로드 → 모델 없음 승인 대기 → 설정 API로 모델 등록 → 게시·검색 가능, 백업 후 빈 상태에서 복원 → 문서 3건 유지). 저장소 전체 ruff, pytest(PostgreSQL 17) 1451 통과·2 건너뜀, `npm test`(7)·`npm run build`, tsc 미사용 검사.

## feat/document-datasets

- 설계: `docs/implementation/rag-v2/table-datasets-design.md`(v0.2, 독립 검토 반영, §18 구현 중 결정, §19 계약 대조).
- 모든 형식의 표 → `TableGrid`(공통 격자) → 구조 해석(머리글·행 머리·합계 검증·모양·단위) → cells·records 두 층 Parquet + PostgreSQL `dataset` 카탈로그(마이그레이션 0010, 이전 `model.dataset_*` 삭제). 큰 XLSX 시트는 원본을 두 번 스트리밍(프로파일 → 쓰기).
- 질의: 모델이 SQL을 쓰고 AST 허용 목록 검증 → spawn 하위 프로세스의 잠긴 인메모리 DuckDB(2.0.1 고정)에서 실행. 표별 뷰(기준 단위, `_row` = 원본 행), 계보(행·그룹·표), 경고, 빈 결과·0행 집계의 리터럴 확인과 비슷한 저장값 제시(교정 라운드). QueryPlan DSL과 JSONB 데이터셋 저장소 삭제.
- 에이전트: 표 카드(열·단위·대표값·질문 일치 값, 제공 전 판별), 질의 결과는 모델이 판정(코드 확정 제거), 답변 대조는 결과 행과 SQL 조건 리터럴을 구분.
- 단위: 파서는 사실을 보존하고 에이전트가 의미를 판단한다. 확정은 셀 자체 단위와 열의 최하위 머리글 행에서 그 열만 덮는 칸의 단위만(뷰가 기준 단위로 환산). 상위 머리글·행 이름·표 제목·단위 열의 단위는 원문 그대로 근거로 남긴다(행 이름 단위는 교차표 판정에만 쓴다). 표 카드가 SQL 작성 전에 근거를 준다: 제목, 열 `header_path`, `context.linked`(`caption_of`·`footnote_of`로 연결된 요소), `context.nearby`(앞뒤 글 요소 2개씩과 같은 원본 단위의 각주 최대 5개, 관계 미확정 참고 문맥, 각각 제공 전 판별), `cell_notes`(값에 붙은 각주 표시 `*`·`주1)`, 빌드 때 데이터셋 `note_marks`에 저장해 표시 없는 표는 셀을 읽지 않는다). 쪽을 넘는 표는 모든 부분의 각주와 쪽 각주를 모은다. 판단한 단위와 출처는 질의 해석에 적고, 판단 단위는 환산하지 않는다. 미확정 숫자의 질의 결과에는 읽은 행의 행 머리(`row_headers`)와 읽은 표의 제목·SQL이 쓴 열의 상위 머리글(`headers`)·연결 요소·주변 글·각주 표시(`table_context`; 계보가 행을 지목하면 읽은 행·열 값의 표시 `values_read`, 아니면 표 전체 표시 `table`; 각주 표시가 있으면 단위가 확정돼도 붙인다)를 원문으로 담아 사후 확인과 답변의 단위 근거로 쓴다(결과 화면과 함께 제공 전 판별). 답변은 해석문만으로 단위를 쓰지 않는다. 각주 연결(`footnote_of`, 구조 규칙만): 표 바로 뒤에 이어지는 파서 각주 블록은 그 표의 각주, 같은 단위의 다른 각주는 여는 표시(`*`, `주1)`, `1)`)가 단위 안 한 표의 셀 끝에만 있을 때 그 표의 각주. 나머지는 연결하지 않는다(참고 문맥). 각주 블록은 쪽 파서 경로에서만 생긴다.
- 형식: DOCX 병합(gridSpan·vMerge·gridBefore)·머리글 행, PPTX 머리글 행, Markdown 표, 쪽 넘김 표 병합.
- 정리: 버려진 추출 시도의 데이터셋을 작업자가 주기적으로 삭제, 문서 삭제 시 카탈로그 삭제.
- 실데이터 확인(2026-12-03 엑셀, 111,858행 × 31열): 생성 82초, 필터 집계 약 0.04초, `= '토목공학과'` → 0행 + 비슷한 저장값 1개(교정 대상), 수정 질의 23명.

## feat/document-overview

요약 질문이 검색 상위 조각 몇 개만 요약하던 문제(예: "무슨 내용이야?"에 한 절만 요약)를 고친다. 계약 5.1의 모델 생성 표현(`section_summary`·`document_overview`)과 구조 방안 4장 검색 단위(섹션 요약 = 넓은 질문의 진입점, 문서 카드 = 문서 선택)를 구현하고, 기존 Agent가 목표 유형에 따라 개요 → 구역 → 원본 요소를 탐색하게 한다. 별도 요약 Agent, 질문 키워드 분기, 문서 유형별 분기는 두지 않는다.

- 생성(`search/overview.py`, 게시의 `IndexWriter.represent`에서 호출): 작업 유형 `document_summarization`(계약 1.10 표 밖 추가, `llm`·`text_generation`, 운영자 지정·사용자 선택 없음, 설정 화면 **임베딩 및 색인**). 구역은 저장된 구조와 내용 분량으로만 고른다 — 내용 300자 이상, 4,000자 이하 부모가 통째로 요약되면 자식은 제외, 4,000자를 넘고 자기 본문이 300자 미만인 부모는 자식과 개요에 맡김, 문서당 20개(넘으면 큰 구역). 입력은 제목 경로 + 구역 내용 8,000자(넘으면 자르고 프롬프트에 알림). 개요는 제목·최상위 목차·구역 요약(구역이 없으면 본문 앞부분)으로 만든다. 문서 자신의 요소만 쓴다(2.10).
- 표현: 구역 요약은 그 구역 요소, 개요는 최상위 구역(없으면 첫 내용 요소)을 가리키고, 텍스트에 제목 경로를 둔다. 모두 `excluded_from_fact_search` — 기본(사실 근거용) 검색은 돌려주지 않고, 생성 종류만 지정한 검색(`representation_kinds`)과 읽기 도구의 `overview` 방식만 꺼낸다. 검색 결과의 `generated`가 참이 된다.
- 비용·실패: `representation_version` = `summary-1+<프롬프트·모델 버전·입력의 해시>`. 같은 게시의 재시도 작업이나 그 문서의 이전 게시에 같은 값이 있으면 모델을 다시 부르지 않고 그 텍스트를 쓴다. 모델 미지정·정책상 허용 모델 없음이면 만들지 않고(능력 선택 사항), 호출 하나가 실패하면 그 요약만 건너뛴다(게시는 진행). 호출마다 작업 임대를 갱신한다. `DocumentOverview.summary`는 추출 단계에서 만드는 값이라 그대로 `null`이다 — 개요는 검색 표현으로만 둔다.
- 조회(`read` 도구 `overview` 방식, 계약 6.4 밖 추가): 입력 `document_ids`(1–5). 스냅샷에 보이는 게시의 문서 개요와 구역 요약을 읽기 순서로, 생성된 것이 없으면 최상위 목차를 준다. 항목은 모두 `context_only`(장부가 CONTEXT로만 판정, 근거 불가)이고 생성 문장은 `origin = model_generated`, 다른 내용처럼 제공 전 판별을 거친다. 확인 방법 `overview_read`(7.4 밖 추가, 완전 범위 방법 아님).
- Agent: `summary`·`comparison`·`version_comparison` 목표(페이지 조건 없음)는 검색 전에 `overview_read`를 등록한다(`check_registry`). 끝난 뒤의 원본 탐색은 아래 리뷰 반영 2차(R02·R03)대로 요약이 가리키는 원본 요소를 직접 읽는다. 이 검색들이 열려 있는 동안 표준 요구사항은 첫 지지 근거로 충족되지 않는다(`judgment.exploring_document`). 근거는 이 검색이 찾은 원본 요소이고, 후보 판단·주장 검증·답변 생성은 그대로다.
- 화면: 답변 근거 카드가 개요 단계를 문장으로 보이고 "개요와 구역별 원문 확인"으로 표시한다.
- 테스트: `test_document_overview`(구역 선택, 사실 검색 제외, 재사용, 모델 없음, 호출 실패), `test_agent_overview`(개요 조회 항목, 목차 대체, 요약 목표의 구역 검색과 원문 인용, 조회 목표는 영향 없음), 웹 `answerBasis`. PostgreSQL 구현은 이 환경에 테스트 DB가 없어 건너뜀.
- 남은 점: 기존 문서는 모델을 지정한 뒤 재처리해야 개요가 생긴다. 실제 문서에서의 품질은 모델 지정 후 확인이 필요하다.

### 독립 리뷰 반영

검토 10건 중 9건을 재현·확인해 고쳤다. 7번(생성 요약이 주장 검증에 섞임)은 해당 없음 — 답변이 인용하는 근거는 지지·반박 판정분뿐이고(`answer_evidence`), 개요 항목은 검색 후보가 아니어서 코드가 CONTEXT로만 판정한다.

- 개요 대상 문서: 범위가 5개 이하면 전부, 넘으면 그 요구사항의 검색이 찾은 문서를 순위대로 5개(검색이 끝난 뒤, `selector.overview_targets`). 문서 ID 순 임의 선택을 없앴다. 읽을 문서가 없거나 끝내 실패한 개요 조회는 `not_applicable`로 돌려(`_settle_overview_checks`) 목표를 막지 않고 실행 범위를 일부로 만들지도 않는다. 같은 동작이 이미 끝내 실패한 구역 검색도 같은 처리.
- 모델이 제안한 새 검색어: 구역 검색은 요구사항당 검색 3개 상한에서 빼서, 개요 경로가 답하지 못해도 기존 Agent가 새 검색어로 찾는다.
- 생성 중단·장애: 생성 표현을 만들 때마다 바로 기록해(멱등) 작업이 멈춰도 만든 것은 남고 재시도가 재사용한다. 연속 3회 실패하면 그 문서의 나머지는 시도하지 않는다.
- 재사용: 제목 경로를 한 줄로 만들고(제목 속 줄바꿈 제거) 재사용 때 정확한 제목 접두만 떼어, 게시를 거듭해도 요약이 늘어나지 않는다. 개요 입력의 "제목"은 문서 개요의 제목(2.10)이다.
- `run.action` 검색어: 목표 분석이 질문에서 쓴 검색어(요구사항별 방법마다 첫 확인의 검색어)만 보낸다. 증거를 읽은 뒤 모델이 제안한 검색어는 보내지 않는다. 구역 검색은 계획 검색의 검색어·확장 검색어·조건·입력을 그대로 쓴다.
- 제공 전 판별에서 빠진 개요 항목은 저장 결과에서도 지우고(`_filtered_output`), 그 때문에 결과가 일부여도 개요 조회는 끝난 것으로 본다.
- 성능: 게시의 생성 표현만 종류로 읽는다(`PublicationStore.representations_of_kinds`, 기존 `kind` 열, 마이그레이션 없음). 스냅샷 문서 목록은 조회당 한 번 읽는다.
- 화면: 구역 검색이 이어졌고 인용이 있을 때만 "개요와 구역별 원문 확인"으로 표시하고, 대체된 확인을 "마치지 못했어요"로 말하지 않는다.
- 테스트: 큰 범위의 개요 대상, 모델 검색어 여지와 이벤트 검색어, 중단 후 재사용, 연속 실패 중단, 줄바꿈 제목 재사용, 빠진 항목의 저장 결과, 웹 표시. PostgreSQL(`test_document_overview`)도 실행.

### 리뷰 반영 2차(R01–R05)

다섯 건 모두 코드로 확인했고 고쳤다.

- R01 내용 누락: 고정 길이로 자르지 않는다. 내용 전체를 빈틈·겹침 없는 단위로 나눈다 — 고른 구역과, 그 밖의 연속 요소 구간(구역 없는 문서, 첫 제목 앞 본문, 큰 부모 아래 짧은 구역). 한 호출에 넘치는 단위는 요소 경계에서 조각으로 나눠 조각마다 요약하고(그 요소를 가리키는 `section_summary`로 기록) 합친다. 아주 긴 요소 하나도 나눠 요약한다. 개요는 모든 단위 요약을 받고, 한 호출에 넘치면 여러 차례 합친다. 구역 수 상한은 없애고 문서당 호출 예산(`MAX_CALLS`)만 둔다. 개요의 쪽 범위는 실제로 반영된 내용의 쪽이다(예산을 넘겨 빠진 부분은 범위에 넣지 않고 경고 로그). 긴 목차는 앞부분과 개수만, 긴 응답은 문장 끝에서 자른다. 프롬프트 버전 `summary-2`.
- R02 개요를 검색어로만 쓰지 않음: 구역마다 같은 검색어로 검색하던 것을 없앴다. 개요 조회 결과의 각 항목이 자기 요약이 만들어진 내용 가운데 요약과 낱말이 가장 많이 겹치는 원본 요소(항목당 3개, 앞 항목과 중복 없음, 목차 항목은 앞쪽 요소)를 `sources`로 준다. 런타임이 그 요소를 읽기 도구의 `elements` 방식(6.4 밖 추가, 한 번에 40개까지, 각 요소가 근거)으로 직접 읽는다. 읽은 요소는 검색 후보와 같이 모델이 판정하고, 판정된 근거만 답에 쓴다. 구역 구조가 없는 문서도 구간 요약이 원본 요소를 가리키므로 같은 경로를 탄다.
- R03 6개 상한: 모든 항목의 원본을 읽는다(문서를 번갈아, 실행 한도 안에서). 이 읽기가 열려 있는 동안 요구사항은 첫 지지 근거로 충족되지 않고, 한도 때문에 못 읽으면 확인이 열린 채 남아 실행 범위가 완전하지 않게 표시되며 멈춘 이유는 한도 소진이다.
- R04 문서 선택에 개요 미사용: 범위 문서가 5개를 넘으면 먼저 `document_overview`만 찾는 문서 발견 검색을 등록한다(사실 근거 검색과 별도, 재순위 없음). 그 결과의 문서를 저장된 순위 그대로 개요 조회 입력으로 쓰고, 개요로 찾은 문서가 없으면 계획 검색이 찾은 문서를 쓴다. 생성 표현을 가리키는 검색 결과는 문맥으로만 표시해 근거 후보가 되지 않는다. 문서 순위는 장부가 아니라 저장된 검색 결과에서 읽는다(장부는 요소를 처음 가져온 호출 아래에 두므로 나중 검색의 순서를 알 수 없음).
- R05 게시 재시도 정합성: 색인 대상은 게시의 멤버십 전체다. 중단된 시도가 기록한 요약은 재시도가 다시 만들지 않아도 멤버로 남아 함께 색인되고, 어휘 채널은 모든 멤버를 담았을 때만 준비 완료다(재현 테스트는 수정 전 코드에서 실패함).
- 테스트: 구역 없는 문서의 구간 요약과 개요 입력, 큰 구역의 조각 요약·종합, 중단 후 재시도 색인(PostgreSQL 포함), 원본 직접 읽기와 원문 인용, 한도로 못 읽은 원본의 범위 표시, 개요로 문서 찾기, 웹 표시.

### 리뷰 반영 3차(R06–R12)

일곱 건 모두 코드로 재현했다. 재현 테스트(`tests/test_overview_completeness.py`, 10개)는 수정 전 코드에서 8개가 실패하고(R10은 개요 조회 실패 경로) 수정 후 모두 통과한다.

- R06 병합 무한 반복: 중간 병합에는 제목·목차를 넣지 않고 요약만 묶는다. 매 회차 요약 수가 줄어야 하며, 둘씩도 묶이지 않거나 모든 호출이 실패하면 병합을 끝낸다(`None`). 각 요약은 `OUTPUT_CHARS` 이하라 둘은 한 호출에 들어간다.
- R07 거부 요약 잔존: 도구 결과 항목에 고유 식별자(`Item.key`: 개요 항목은 표현 ID, 원본 읽기는 요소와 문자 구간)를 두고 저장 결과를 그 식별자로 거른다.
- R08 실패를 포함으로 기록: 요약은 자기가 다룬 요소를 함께 들고 다니고(조각 하나가 실패한 긴 요소는 미포함), 문서 개요 표현의 `element_ids`가 실제로 담은 내용 요소 전체다(쪽 범위도 그 요소들의 쪽). 개요 조회는 어떤 요약에도 담기지 않은 요소를 `uncovered` 항목으로 내고, 에이전트는 그것도 직접 읽는다. 단위 병합이 실패하면 조각 요약을 그대로 개요에 넘긴다.
- R09 원본 재절단: 원본 참조는 근거가 다 보이는 크기(`SPAN_CHARS` = 근거 발췌 크기, 판단 단계 표시 한도 1,500자 이하)의 문자 구간이다. 긴 텍스트 요소는 구간으로 나눠 요약과 겹치는 구간을 가리키고, `elements` 읽기는 참조의 구간을 그대로 읽어 근거에 구간을 남긴다. 문서 개요 항목은 요약 없이 그대로 담긴 짧은 내용을 가리켜, 구역 없는 짧은 문서도 개요에서 원본으로 간다.
- R10 실패를 검증 제외: 끝내 실패한 개요 조회·원본 읽기는 `failed`로 남겨 실행 범위가 완전하지 않게 표시한다. `not_applicable`은 읽을 문서가 없을 때만 쓴다.
- R11 개요 단서가 근거 채택 방해: 같은 내용이 문맥(코드 판정)으로만 있던 근거를 이후 직접 읽으면(문맥 항목이 아닌 결과로 다시 나오면) 코드의 문맥 판정을 거두고 모델이 후보로 판정한다.
- R12 지정 문서 5개 제한: 사용자가 문서를 지정했으면(`requested_scope.document_ids`) 지정한 순서대로 모두 읽는다(조회 한 번에 5개씩, 개요 조회 확인을 여러 개 등록). 문서 발견 검색은 지정하지 않은 넓은 범위에서만 쓴다. 한도로 못 한 조회는 열린 확인으로 남는다.

### 리뷰 반영 4차(R08-1, R09-1, R10-1, R13, R14)

다섯 건 모두 재현 테스트(`tests/test_overview_completeness.py`에 7개 추가)로 확인했다. 수정 전 코드에서 6개가 실패하고(나머지 1개는 원래 맞던 제공 거부 경우) 수정 후 모두 통과한다.

- R08-1 같은 구역 안의 일부 실패: 구역 요약·조각 요약의 `element_ids`는 그 요약이 실제로 다룬 내용 요소이고, 구역은 `section_element_id`로만 둔다(이전에는 구역 전체를 가리켜 조회 쪽이 실패한 조각까지 요약된 것으로 셌다). 조각 하나라도 실패한 긴 요소의 조각 요약은 기록하지 않는다. 조회 쪽 미포함 판정은 요약이 다룬 요소를 기준으로 한다.
- R09-1 요약이 없으면 원본 경로가 사라짐: 생성된 것이 없어도(모델 없음, 전부 실패) 개요 조회는 목차(있으면)와 함께 문서의 모든 내용을 "요약 안 됨" 항목의 원본으로 준다. 목차 없는 공지·메모도 원본을 직접 읽는다.
- R10-1 미확정 제공 판정: 개요 조회가 부분 결과일 때, 제공 거부만으로 빠진 경우(미처리 범위 없음)만 끝난 것으로 본다. 제공 판정을 내리지 못한 항목이 있으면 미처리 범위가 남고 확인은 끝나지 않으며 실행 범위도 완전하지 않다.
- R13 입력 크기 초과: 조각·부분 나누기를 제목과 조각 표시를 뺀 가용 크기로 계산하고, 제목 경로는 300자로 줄인다. 모든 호출 입력이 `INPUT_CHARS` 이하다(이전 테스트의 여유 허용치 8,100자를 없앰).
- R14 하위 구역 제목 누락: 한 단위로 요약하는 구역 안의 하위 구역 제목을 `## 제목` 줄로 제자리에 넣어, 제목과 그 아래 내용의 순서·관계를 모델 입력에 유지한다(제목은 포함 범위 계산에는 넣지 않는다).

### 리뷰 반영 5차(R08-2, R08-3, R14-1)와 요약 생성 정리

세 건을 재현 테스트로 확인했다(수정 전 코드에서 실패, 수정 후 통과). 원인은 리뷰마다 덧댄 처리(긴 요소 조각의 성공 표시, 단위 전체 텍스트 기준의 재사용 지름길, 두 갈래의 나누기 경로)가 서로 어긋난 것이어서, 요약 생성 부분을 세 규칙으로 다시 짰다.

- 모든 요약(`Summary`)은 근거로 삼은 부분 집합(요소 ID, 긴 요소면 `id#i/n` 조각)을 들고 다니고, 병합 결과는 실제로 병합에 들어간 입력들의 합집합이다. 중간 병합에서 빠진 입력의 내용은 포함 범위에서도 빠진다(R08-2). 요소는 자신이나 모든 조각이 들어 있을 때만 포함이다.
- 재사용 키는 그 요약을 만든 정확한 모델 입력 하나뿐이다. 단위 전체 텍스트로 찾던 지름길을 없애, 일부만으로 만든 요약이 재시도에서 전체로 재사용되지 않는다(R08-3). 기록된 표현의 `representation_version`이 곧 그 입력의 해시다.
- 나누기는 한 경로다. 긴 요소의 조각도 같은 단위로 묶고, 하위 구역 안에서 시작하는 조각은 그 하위 구역 경로를 첫 줄로 받는다(모든 조각에 반복하지 않음, R14-1).
- 정리: 문서 구조(읽기 순서·구역 사슬·구역 목록)를 쓰기 한 번에 한 번만 계산한다. 옛 함수(`_group`, `_pieces`, `_reused`, `_generate`)를 지웠고, 판정 모듈의 문서 발견·원본 읽기 판별은 선택기의 함수를 쓴다.

### 리뷰 반영 6차(R14-2, R13-1)

두 건 모두 나누기에서 제목 줄만 따로 다루던 예외 하나에서 나왔다. 처리를 덧붙이지 않고 그 예외를 없앴다: 제목도 본문과 같은 규칙으로 크기를 넘으면 나누고(제목은 내용 부분이 아니라 포함 범위에는 들지 않음), 조각은 첫 줄이 제목이든 본문이든 그 위 하위 구역 경로로 시작한다. 문서 제목도 구역 제목처럼 길이 상한을 거친다. 모든 모델 호출이 지나는 한 곳에 입력 크기 불변 조건을 두어, 넘는 입력은 보내지 않고 오류로 기록한다(그 내용은 "요약 안 됨"으로 남음) — 나누기가 맞으면 일어나지 않으며, 재현 테스트는 이 검사가 작동하지 않았고 내용이 모두 포함됐음까지 확인한다. 재현 테스트 2개는 수정 전 코드에서 실패하고 수정 후 통과한다.

## fix/pdf-parsing-control (이슈 #50)

PDF를 통째로 한 번에 외부 파서에 보내던 경로를 실행 단위로 나눴다. 페이지는 기존처럼 파서가 읽되(제목·표·위치) 최대 10쪽 범위로 보내고, 쪽이 그리는 그림은 업로드 판별 때 읽은 위치와 함께 떼어 따로 OCR 요청한다(`routes.pdf_pages`, `routes.layout`, `workers.layout_run`). 파서가 찾은 그림의 글자는 따로 읽은 OCR로 대신하고, 파서가 찾지 못한 그림은 OCR과 함께 더한다. main(PoC)의 Office 그림 분석 규칙을 그대로 옮겼다: 그림 결과의 문서 요소 변환은 `parsing.visual.figure_reading`으로 공유하고, 완료를 확인하지 못한 요청은 다시 보내지 않으며, 그림 제한 시간·개수·크기 한도와 재요청 쪽 한도를 둔다. JPEG 2000 그림도 변환한다. 자세한 경로는 [파서 설정](../05-processing-settings.md#pdf-처리-경로).

- 제어: `JobContext.await_call`이 외부 호출을 기다리며 삭제·리스 상실이면 바로 끝내고, 일시정지·승인 대기·워커 종료는 진행 중인 호출을 마친 뒤 멈춘다. 호출 기한은 실제로 보낸 순간부터 재고, 차례를 기다리다 기한을 넘긴 요청은 보내지 않고 거둬들인다. 리스는 생존만 뜻하고 실행 제한은 호출 기한, 진척은 작업 진행 정보가 맡는다. 워커는 `--workers`(기본 2)개 루프로 돈다.
- 상태: `DocumentStatusView.extraction`(단위 수·완료·실패·대기, 응답 대기 시작, 마지막 오류)과 `pause_state`(`stopping`/`stopped`), 이벤트 `document.extraction`. 웹 처리 진행 표시가 이를 보여 준다.
- 어댑터: Upstage가 PNG·JPEG를 받는다. 두 어댑터 모두 연결(10초)과 읽기 제한을 나누고, 요청 제한 시간은 파서 설정을 넘지 않는다. PaddleOCR-VL은 연결 실패를 `PARSER_CONNECTION_FAILED`로 구분한다.
- 모델: 끝내 읽지 못한 그림은 `failed` 영역(`Block.failed`)으로 남는다. 로컬 내용 버전 2(저장 키에 버전 포함).
- 함께 고친 결함: (1) 진행 이벤트를 따로 쓰는 작업과 문서 행을 잠근 제어 요청 사이의 PostgreSQL 교착 — 이벤트 추가가 외래 키 잠금을 advisory 잠금보다 먼저 잡는다. (2) 같은 시도 안에서 진행 정보를 저장할 때 앞서 저장한 키를 덮어쓰던 문제 — `JobContext.update_progress`로 합쳐 저장한다.
- 검증: `tests/test_layout_units.py`(보내는 범위와 그림 OCR 배치, 부분 실패와 재시도, 범위 나누기, 일시정지·정지 직후 재개·삭제·워커 종료·호출 기한·차례 대기, 상태 표시, main 규칙), 교착 재현 테스트(수정 전 실패, 수정 후 통과), 메모리·PostgreSQL. 실제 파서로 확인하지는 않았다.
- 남은 일: PaddleOCR 내부 정체 원인은 범위 밖. 일시정지·재개도 작업 시도 횟수를 하나 쓴다(기존 동작). 분할 크기·호출 기한·전체 쪽 그림 기준값은 측정 전 기본값이다.

### 리뷰 반영(R01–R07)

각 항목을 테스트로 먼저 재현했다(7건 모두 수정 전 실패). 덧붙이지 않고 함수가 맡는 일을 다시 정했다.

- R01 응답에서 빠진 쪽: 확인되지 않은 쪽이 있는 답은 받아들이지 않고 다시 읽은 뒤 나눈다(아래 R01-1에서 판정 기준을 어댑터로 옮김).
- R02 레이아웃 실패와 텍스트 층: 파서가 끝내 읽지 못한 쪽에 텍스트 층이 있으면 그 글자는 쓰되, `failed` 쪽 영역(`_failed: page`)으로 표·그림 글자·구조를 읽지 못했다고 남긴다. `Block.failed`는 `deferred`처럼 범위(`page`/`image`)를 갖는다.
- R03 빈 OCR: 파서의 그림 글자는 OCR이 무언가 읽었을 때만 OCR로 대신한다(`_parsed_page`).
- R04·R05 호출 수명주기: `ExternalCall`이 차례 대기와 전송을 나눈다. 차례를 기다리는 동안에는 모든 정지 신호(삭제·일시정지·승인·리스·워커 종료)에서 거둬들이고, 보낸 뒤에만 그 호출을 끝까지 기다린다. 재요청 쪽 수와 그림 합계는 실제로 보낸 때만 센다(`_within_limits`는 확인만, `_sent`가 기록). 호출 중 끝난 시도는 보낸 것으로 기록된 호출만 다시 보내지 않는다.
- R06 전송 오류: `parsing.contracts.sync_transport_error` 하나로 두 어댑터가 요청이 파서에 닿았는지 판정한다. 연결·연결 대기·프록시 오류는 보내지 않은 것(`PARSER_CONNECTION_FAILED`), 응답 시간 초과와 보낸 뒤 연결 끊김은 접수 불명(`PARSER_SYNC_TIMEOUT`, `REMOTE_SUBMISSION_UNKNOWN`)이다.
- R07 그림 동일성: `image_identity`가 저장 바이트와 디코딩에 영향을 주는 항목(크기·색 공간·비트 수·디코딩 설정·필터·마스크)으로 판단한다. 참조는 따라가서 값으로 비교하므로, 같은 파일을 다시 읽어도 같은 값이 나온다.

### 리뷰 반영(R01-1, R04-1, R05-1, R08–R10)

모두 테스트로 먼저 재현했다(6건 모두 수정 전 실패).

- R01-1 빈 쪽의 판정: 로컬에서 찾은 내용으로 빈 쪽을 추측하던 검사(`content_pages`)를 지웠다. 어느 쪽을 읽었는지는 어댑터가 `ParseResult.unavailable`로 말한다. Upstage 동기 답은 요소가 없는 쪽을 `usage.pages`가 모든 쪽을 셀 때만 빈 쪽으로 확인하고, 그렇지 않으면 확인되지 않은 쪽으로 돌려준다. PaddleOCR-VL은 쪽마다 결과가 있어 이미 확인된다.
- R05-1·R08 전송 직전 확인: `ExternalCall.send`는 요청이 나가기 직전에 기다리는 작업의 결정을 기다린다. 작업은 체크포인트를 다시 확인하고 `running.sent`("접수됐을 수 있음")를 저장한 뒤에만 내보낸다(`on_sending`). 정지 직후의 전송이 없고, 보낸 직후 장애가 나도 기록이 남아 다시 보내지 않는다.
- R04-1 한도 집계: 재요청 쪽 수와 그림 합계는 호출이 끝난 뒤, 파서에 닿았을 수 있는 요청만 센다(`_count`). 연결 실패(`PARSER_CONNECTION_FAILED`)는 세지 않는다.
- R09 그림 결과: 그림마다 OCR의 결과(읽음·실패·미처리·따로 보내지 않음)를 `_Drawn` 하나로 다룬다. 파서가 보고하지 않은 그림도 그 결과대로 남는다(실패면 실패 영역). 개수 한도를 넘는 그림은 계획 때 실패 단위로 기록해 같은 길로 남는다.
- R10 마지막 시도: 공급자 장애도 마지막 시도에서는 재시도하지 않고, 남은 단위를 실패로 기록한 뒤 읽은 결과로 모델을 만든다.

### 리뷰 반영(R01-2, R09-1, R11–R13)

모두 테스트로 먼저 재현했다(6건 모두 수정 전 실패).

- R01-2 `usage` 교차 검증: Upstage 동기 답의 `usage`가 모드별 쪽 목록(`standard`, `enhanced`)을 주면 그 목록과 쪽 수가 맞을 때만 목록의 쪽을 확인하고, 쪽 수만 주면 쪽 수로 확인한다. 모순되면 아무 쪽도 확인하지 않는다. 로컬 텍스트 층은 반증에만 쓴다: 빈 쪽으로 확인된 쪽에 글자가 있으면 답을 거른다(`unit_result(text=...)`).
- R09-1 그림의 존재와 내용: 파서가 찾은 그림에 글자가 없고 OCR도 실패하면 그림 요소는 두고 실패 그림 영역을 함께 남긴다.
- R11 스캔 쪽 OCR: 범위는 스캔 쪽끼리, 아닌 쪽끼리 묶고 스캔 범위는 `ocr=force`로 보낸다(`LayoutUnit.ocr`, `scanned_pages`).
- R12 한도 예약: 재요청 쪽 수와 그림 합계는 요청이 나갈 때 `running.sent`와 함께 예약해 저장하고, 파서에 닿지 않은 연결 실패일 때만 되돌린다.
- R13 범위 한도: `layout_range_pages`는 1–100(`parsing.contracts.SYNC_PAGE_LIMIT`, Upstage 동기 한도)이다. 그보다 긴 범위는 요청 ID를 보관하지 않는 비동기 경로로 가므로 설정에서 막는다.

### 리뷰 반영(R14–R16, R11-1)과 원칙

지적마다 조건을 더하지 않고 다섯 원칙으로 구조를 다시 잡았다. (1) 요청 단위와 결과 저장 단위를 분리한다. (2) 정상적으로 얻은 정보를 다른 분석 결과 때문에 버리지 않는다. (3) 휴리스틱으로 콘텐츠가 같다고 판단하지 않는다. (4) 처리 성공과 정보 추출의 완전성을 구분한다. (5) 공급자별 응답 처리는 어댑터 안에서 해결한다. 각 항목은 테스트로 먼저 재현했다.

- R15 쪽 단위 결과: `unit_result`가 답을 쪽마다 확인됨·실패·미확인으로 나누고, 확인된 쪽만 요소를 남긴다. 미확인 쪽은 그 답 바로 뒤에 한 쪽짜리 단위로 추가돼 따로 다시 읽힌다(`LayoutRun._read_again`). 확인된 쪽은 다른 쪽의 결과와 상관없이 남는다. 어느 쪽을 답했는지는 어댑터가 정한다(PaddleOCR-VL은 쪽 수가 다르면 전부 미확인, Upstage는 `usage`).
- R16 내용과 요소: 텍스트 층에 글자가 있는 쪽은 답에 그 쪽 글자가 있어야 확인된 쪽이다. 요소가 있는지만 세던 검사를 이 정의로 바꿨다. 끝내 확인되지 않은 쪽은 텍스트 층을 남기고 레이아웃 실패 영역을 함께 남긴다.
- R14 OCR은 보충: 영역 겹침으로 파서의 그림 글자를 OCR로 바꾸던 규칙을 지웠다. 파서 요소는 모두 남기고, 그림과 그 OCR 결과를 겹치는 파서 요소 바로 뒤(없으면 쪽 끝)에 더한다. 겹침은 놓을 자리만 정한다.
- R11-1 실행 항목: Upstage 요청에서 모델·모드·`ocr`·출력 형식·좌표가 운영자 옵션보다 나중에 들어가, 옵션이 덮어쓰지 못한다.
- 남은 일: 파서가 쪽의 글자를 일부만 돌려준 경우는 판단하지 않는다(글자 양을 비교하는 휴리스틱이 필요하다). 품질 보고의 `source_text_recall`로 다룰 수 있다.

### 리뷰 반영: 논리 요소, 쪽의 결과, 실패한 쪽이 지닌 것

세 건 모두 테스트로 먼저 재현했다(수정 전 실패).

- 분석 결과의 보존과 문서 요소의 식별을 나눴다. 파서가 처리한 쪽은 파서의 답이 쪽의 문서 요소를 정하고, 그림의 OCR은 그 그림의 내용(그림 하나)으로 남는다(`_Drawn.elements`). OCR이 찾은 표가 표 요소로 하나 더 생기지 않으므로 같은 표가 두 데이터셋이 되지 않는다. 원래 OCR 결과는 단위 결과 객체에 그대로 남는다. 파서가 처리하지 못한 쪽에서는 OCR의 요소가 그림의 요소가 된다.
- 쪽마다 처리 여부, 내용, 완전성을 따로 본다. 처리 여부는 어댑터의 확인만으로 정한다(`unit_result`에서 text 검사 제거). 내용은 모든 블록과 같은 정규화로 본다(`parser_output.has_content`, `readable_text`: HTML만 있는 표도 내용이다). 처리된 쪽에 내용이 하나도 없으면 텍스트 층을 함께 남긴다. 완전성은 텍스트 층 낱말 중 파서 결과에 있는 비율로 측정해 `ParserOutput.source_text_recall` → 품질 보고에 남기고, 성공 여부를 가르지 않는다.
- 처리되지 못한 쪽도 얻은 것은 모두 남긴다(다른 쪽에서 읽은 같은 그림의 OCR 포함). 읽을 수 있는 것을 하나도 얻지 못한 쪽만 실패 쪽이고, 그 밖에는 실패 쪽 영역을 함께 남긴다. 쪽 요소는 어느 경우에도 버리지 않는다.

### 리뷰 반영: OCR 구조 보존, 원본 줄 보존, 근거 완전성

세 건 모두 테스트로 먼저 재현했다(수정 전 실패). 앞선 수정(OCR을 그림 하나로 접기, 내용이 전혀 없을 때만 원본 보존)은 문제 하나를 막으려 일반 처리 능력을 줄인 것이었다. 이번에는 각 결정이 데이터셋·근거 범위까지 이어지는지 확인했다.

- OCR 요소는 모습 그대로 남긴다(표는 표). 그 쪽의 파서 결과가 정확히 같은 내용을 가진 요소만 뺀다(`_same_content`: 종류와 공백을 정리한 글자의 일치. 위치는 쓰지 않음). 같은 표 1개, 파서가 놓친 표 1개, 서로 다른 표 2개가 된다.
- 원본 텍스트 층을 줄 단위로 파서 결과와 대조한다(`_source_lines`: 공백을 빼고 결과에 그대로 있는지. 띄어쓰기가 다른 같은 글자는 같은 줄). 결과에 없는 줄은 원본 그대로 남긴다. 완전성 지표도 같은 대조로 계산한다(글자 기준).
- 결과에 없는 원본 줄이 있는 쪽은 `ParserOutput.incomplete_pages`로 넘기고, 모델 빌드가 그 쪽의 근거 범위를 완료로 두지 않는다(`method_incomplete`, `_read_incompletely`). 실패 영역으로 하지 않은 까닭은 품질 게이트의 실패 비율을 올려 OCR 표기 차이만으로 문서가 검토 대기에 빠지지 않게 하려는 것이다. 처리 결과에 내용이 없는 쪽도 같은 길을 탄다.

### 독립 리뷰 반영(브랜치 전체)

브랜치 전체를 독립 리뷰로 다시 봤다. 다섯 건 모두 테스트로 먼저 재현했다(수정 전 실패).

- 텍스트 층의 권위: 계획은 스캔 쪽의 텍스트 층을 믿지 않아 OCR을 강제하는데, 조립은 그 층을 원본이라며 다시 붙이고 있었다(모순). 스캔 쪽의 텍스트 층은 남기지도, 완전성의 기준으로 쓰지도 않는다. 디지털 쪽의 줄 대조는 유니코드 호환 정규화(합자, 원문자), 소프트 하이픈·공백 제거, 줄 끝 하이픈 제거 뒤에 한다(`_compact`).
- 쪽 종류의 한 정의: 그림을 따로 읽을 쪽(`ocr_pages`)을 계획과 조립이 함께 쓰고, 조립은 `specs`를 직접 받는다. 다른 쪽에서 읽은 같은 그림의 OCR은 그림 상자를 아는 쪽에만 붙인다. 회전된 쪽에는 붙이지 않고, 스캔 쪽에는 그 쪽 읽기가 실패했을 때만 붙인다.
- 범위 PDF의 크기: 범위의 각 쪽에 그 쪽이 그리는 XObject만 남긴다(`pdf_pages._drawn_only`). 리소스를 함께 쓰는 PDF에서 범위마다 문서 전체 그림을 보내던 문제다. 자체 리소스가 없는 폼이 있으면 쪽의 리소스를 그대로 둔다.
- 응답 대기 시각: `running.sent_at`(실제로 보낸 때)으로 잰다. 차례를 기다리는 동안에는 응답 대기로 보이지 않는다.
- 남은 코드: 더 이상 채워지지 않는 `ParserOutput.unavailable_pages`와 `from_result`, 그것만 읽던 분기를 지웠다. `quality.py`와 파서 설정 문서의 설명을 지금 동작에 맞췄다.

### 리뷰 반영: 요소의 동일성, 텍스트의 권위, 하이픈

- 같은 원본 요소: 내용만 같다고 지우던 판단을 고쳤다. OCR 요소는 파서 요소와 원본에서 같은 자리(두 상자가 서로의 중심을 포함)이고, 표 구조까지 같은 내용(셀의 위치·병합·머리글·글자, `grid_cells`)일 때만 빠진다(`_same_element`). 상자가 없거나 표를 격자에 놓을 수 없으면 같다고 보지 않는다.
- 텍스트의 권위: 그림 면적(60%)으로 디지털 텍스트를 버리던 판단을 고쳤다. 로컬 읽기가 보이지 않게 그린 글자(렌더링 모드 3)를 OCR 층으로 따로 표시하고(`_ocr_layer`, 로컬 내용 버전 3), 조립은 보이는 글자만 쪽의 디지털 텍스트로 대조·보존한다. 그림 면적은 OCR 강제 여부만 정한다.
- 하이픈: 줄 끝 하이픈을 무조건 지우던 것을 고쳤다. 줄은 먼저 그대로 대조하고, 파서 결과에 띄어쓰기 없는 한 단어로 그 단어가 있을 때만 줄바꿈으로 나뉜 단어로 본다(`_broken_word`). 그때 줄바꿈 하이픈은 글자 수에 넣지 않는다.

### 리뷰 반영: 대체한 상자, 표가 지닌 모든 정보

- OCR이 상자를 주지 않은 요소는 그림 전체에 표시하되 `_box_of: image`로 표시해, 같은 자리 판단(`_covers_same_area`)에 쓰지 않는다. 읽힌 자리와 보여 줄 자리를 구분한다.
- 같은 내용 판단(`_content_key`)이 모델이 요소에서 읽는 것 전부를 비교한다: 표는 캡션과 셀의 모든 항목(위치·병합·머리글·머리글 방향·글자), 그 밖의 요소는 종류와 글자. OCR 요소가 하나라도 더 가지면 남는다.
- 세 경우 모두 테스트가 수정 전 코드에서 실패하고 수정 후 통과한다.

## Stacked branches summary

검토 순서대로 쌓인 브랜치(각각 앞 브랜치 위):

- `feat/ingestion-core` — 문서 모델 계층(계약 타입·유형 묶음·변환기·모델 저장소), 작업 큐·업로드 등록·`ingest-worker`·수집 제어·보안 판별 게이트·기본 게시, PoC 수집 경로 삭제와 최소 수집 API.
- `feat/search-index` — 검색 표현·게시 목록·읽기 스냅샷, PostgreSQL 어휘 색인과 임베딩 공간별 Qdrant 채널, 접근 사전 필터, XLSX 데이터셋 적재·SQL 질의, PoC 검색 모듈 삭제.
- `feat/agent-tools` — 도구 6개와 공통 실행기, LangGraph 고정 노드 위 Agent 런타임(목표·장부·선택·답변·재노출), 실행·대화·인용 API와 `run-worker`.
- `feat/api-web` — 10장 나머지 API(문서 목록·이벤트·원본 단위·요소·재처리·태그, 보안 승인·판별 설정, 모델 설정·옵션, 오류 등록표·계약 버전·개발용 문맥 주입), 새 웹 화면(문서·대화·보안 승인·설정)과 PoC 화면 삭제, PostgreSQL·작업자 compose.

### 보안 판별 재사용과 수집 단계 판별 (#61, 2026-12-08)

작업서: `docs/implementation/rag-v2/security-assessment-reuse.md`.

- 결정(사용자): 게시 내용은 수집 단계(extract 끝·publish 전)에서 판별한다. 큰 데이터셋 표의 행은 수집 때 행 묶음으로 판별하고, 질의 결과·표 카드·셀 일부는 표의 항목(원본 의존 내용)으로 확인한다(2026-12-03 "질의 결과 보기 판별" 결정을 대체). 질문 시점 판별은 문서 승인 상태를 바꾸지 않는다.
- 항목 규칙 하나(`security/elements.py`): 요소 항목(본문 텍스트, 표 행 묶음), 데이터셋 표는 `TableExtension.check_items`, 생성 요약, 원본 단위 이름. `source_range_key`는 값이 없는 필드를 뺀다. 업로드 판별은 로컬 내용으로 만든 문서 모델의 요소에서 항목을 만든다.
- 저장소: `is_assessed` → `assessed_items`(묶음 조회), `widen_coverage` → `set_coverage`(publish 확정과 같은 트랜잭션). 기존 판별 기록은 이전하지 않는다.
- 판별 실행: 처리 단위 안을 `ASSESS_BATCH_CHARS`로 나눠 판별. 질문 시점 결과는 승인 상태·결합 분류가 그대로일 때만 기록하고, 호출 실패·모델 없음은 기록하지 않고 `incomplete`. LLM 호출과 임대 대기는 도구 호출의 남은 시간을 따른다.
- 실행: 한 묶음의 도구 호출은 남은 탐색 시간을 나눠 받는다. 제공 전 판별이 끝나지 않은 `partial`은 `SECURITY_CHECK_INCOMPLETE`이고 검사는 `exhausted`(재시도 없음).
- 테스트: `tests/test_assessment_reuse.py` 추가, 관련 테스트 갱신. 메모리·PostgreSQL 통과.

### #61 리뷰 R01–R10 반영 (2026-12-09)

작업서 §8: `docs/implementation/rag-v2/security-assessment-reuse.md`.

- 판별 대상(범위 + 표 블록 행 범위)·내용 해시·모델 호출 묶음·판별 결과·승인·제공 판단을 나눴다. 최초 판별 완료는 항목 키 기준, 표는 고정 50행 블록, 저장소는 `item_states` 한 번 조회.
- 질문 시점: `general`만 승인 유지로 기록·제공, 거부(`withheld`)·문서 불가(`unavailable`)·`incomplete`·`timeout`·`failed` 구분, 거부는 실행 안에서 재사용하고 재실행하지 않는다. 질문 실행 절대 기한이 모델 호출·슬롯 대기·재시도·임대 대기를 묶는다.
- 수집: 데이터셋 cells 층을 쓰는 패스에서 블록을 만들어 바로 판별(표시값 + 저장값), 업로드도 같은 격자로 판별, 판별 모델 입력 한도에 맞춰 나눠 호출. 미확인 범위는 원인별로 계산.
- 전환: 이 변경 전 색인된 문서는 재처리(표 확장 1.1.0 미만 세대, `check_items` 없는 데이터셋 표는 제공하지 않음).
- 테스트: `tests/test_assessment_review.py` 추가, 관련 테스트 갱신. 메모리 통과. PostgreSQL 변형은 이 세션에서 테스트 DB 접속을 쓰지 못해 미실행.

### #61 2차 리뷰 반영 (2026-12-09)

작업서 §9. 판별 대상을 `AssessmentSubject`로 분리(요소·생성 텍스트·단위 이름, 표는 한 가지 읽기, 생성 요약은 원본 요소에 의존), 재순위 단계의 판별 미완료를 검색 결과의 `partial`·미처리 범위로 전달, 재시도 가능 여부를 원래 오류에서 유지, 유효 판별 계산을 한 번 순회로, 표 블록에 머리글 문맥 포함(분할 때도 유지), 빈 `check_items` 비제공. 표 확장 1.2.0. 테스트 `tests/test_assessment_review2.py`. PostgreSQL 변형은 미실행.

### #61 3차 리뷰 반영 (2026-12-09)

작업서 §10. 응답 검증 일원화(`parse_output`), 항목별 판별 결과와 분류별 기록(`items`, `result_groups`; 결합 민감성은 함께 제한), 생성 텍스트 대상은 표현의 원본 의존 범위(`element_ids`), 표 블록 모델 입력은 표 구조로 분할(적용되는 머리글 띠·행 머리글, 열 묶음, 전체 크기 기준), 길이 거부 재시도는 항상 작아지고 끝난다. 테스트 `tests/test_assessment_review3.py`. PostgreSQL 변형은 미실행.

### #61 4차 리뷰 반영 (2026-12-09)

작업서 §11. 분류별 기록도 호출의 배치 임대로 검증(새 임대 없음), 결합 finding 분류와 `effective_results`로 병합 전 의미 확정·모순 응답 거부, 머리글 저장값까지 모델 입력에 포함, 최종 분할도 머리글 유지·입력 한도 준수(문맥 초과 시 판별 불가 실패). 테스트 `tests/test_assessment_review4.py`. PostgreSQL 변형은 미실행.

### #61 5차 리뷰 반영 (2026-12-09)

작업서 §12. 판별 대상(기록 단위)·판별 단위(한 호출에서 통째로 판별할 내용)·모델 호출(단위 묶음)·판별 완료(모든 단위 판별)를 나눴다. 표는 행 단위로 병합 범위 기준 문맥을 받고, 호출은 단위를 자르지 않으며(입력 한도를 넘는 단위는 `SECURITY_INPUT_TOO_LARGE` 실패), finding은 한 항목만 가리키고 그 항목 결과보다 제한적일 수 없다. 임대는 항목마다, 기록은 항목별 토큰으로 검증한다. 실행 자신의 거부가 다른 실행의 나중 기록보다 앞선다. 테스트 `tests/test_assessment_review5.py`. PostgreSQL 변형은 미실행.


### #61 6차 리뷰 반영 (2026-12-10)

작업서 §13. 결합 민감성의 판별 범위를 판별 대상으로 정했다(사용자 결정). 대상은 통째로 한 번호 항목으로 판별하고, 한 호출보다 큰 대상은 조각으로 판별해 `sensitive` 조각이 있을 때만 확정한다. 그 밖에는 `SECURITY_COMBINATION_UNCONFIRMED`로 실패한다. 호출 크기는 묶음 계획일 뿐이다. 길이 거부는 거부된 호출만 나누고, 단위 하나만 담은 호출이 거부될 때만 판별 불가다. 완료·실패·작업 재시도(`AssessmentDeferred`)는 대상마다 하고, 항목 임대는 호출마다 갱신하며 잃으면 멈춘다. 병합 값이 채운 행은 값 행으로 본다. 테스트 `tests/test_assessment_review6.py`. PostgreSQL 변형 73개 통과(사용자 실행).

### #61 7차 리뷰 반영 (2026-12-10)

작업서 §14. 입력 크기 추정치는 대상을 묶는 데만 쓰고, 대상은 공급자가 거부했을 때만 나눈다. 제공 전 판별은 판별 뒤 문서의 최종 상태를 검사의 모든 항목에 적용한다. 판별 권한은 공급자 요청 시도마다(슬롯 대기·재시도 뒤) 갱신·확인한다. 테스트 `tests/test_assessment_review7.py`.

### #51 보안 판별 방식과 문서 단위 판별 (2026-12-10)

계약 `reports/02` 3.13·3.1·3.12·4.9·2.10을 먼저 고쳤다(판별 목적, 외부 전송 정책과 분리, 미판별 범위는 승인 대기 사유가 아님, 수동 승인은 같은 원본 파일 전체, 판별 방식 `disabled`·`document`·`content`).
- `SecurityAssessmentSettings.mode`(기본 `document`), `SecurityAssessment.mode`·`target.source_sha256`, `execution_status`·`assessment_state`의 `skipped`, `AssessmentSubject.kind = content_unit`. `content`는 예정이며 설정 저장을 `INVALID_REQUEST`로 거부한다.
- `document` 방식: 1차 처리는 `inspect → extract → publish`. 추출이 세대를 봉인한 뒤 문서 개요와 같은 단위(`search.overview.content_units`)와 그 밖의 요소 텍스트, 원본 단위 이름을 한 번에 판별한다(`SecurityService.assess_document`, 문서 단위 임대 하나). 단위 결과는 가장 제한적인 값으로 합치고, `sensitive` 없이 결과 없는 단위가 있으면 실패다. 같은 원본 파일의 확정 판별은 재처리에서도 재사용하며 `from_step = assess_security`만 다시 판별한다. 승인이 필요하면 `assessing_security`에서 기다리고 게시 작업은 승인 뒤 임대된다. 제공 전 확인은 승인 상태만 본다.
- `disabled` 방식: 판별 기록이 없는 문서는 생략 기록(`skipped`, `not_required`, 범위 `unknown`)을 남기고 처리한다. 판별된 문서는 유지한다. 설정을 `document`로 되돌리면 생략 문서를 시스템 재처리(`from_step = assess_security`)로 재판별한다(처리 중인 문서는 빠진다).
- #61의 요소 단위 판별 코드는 `content` 방식으로 남기고, 그 테스트는 저장소에 `content`를 직접 넣어 계속 실행한다(`tests.support.ingestion.use_mode`, `content_world`).
- 설정 화면에 판별 방식 선택을 추가했다(`content`는 "예정"으로 비활성).
- 테스트 `tests/test_document_assessment.py`. PostgreSQL 변형은 미실행.

### #51 리뷰 반영 (2026-12-10)

계약 `reports/02` 3.13·2.10을 먼저 고쳤다(3750ac1). 리뷰 5건을 재현한 뒤 구현했다.
- 판별 범위: `assess_document`가 판별 결과를 받은 뒤 범위를 계산한다(`coverage(judged)`). 기록의 대상은 결과가 있는 단위만이다. 판별을 재사용하면 같은 내용 해시의 단위만 판별한 범위이고, 같은 원본을 다시 읽어 새로 나온 내용은 판별하지 않은 범위로 남는다(재판별·재승인 없음). 생략 기록만 있는 문서는 다시 처리해도 `unknown`이다.
- 표: 개요와 판별이 표를 머리줄과 앞 50행 실제 셀 값, 그 뒤 `… (N행 생략)`으로 읽는다(`ingestion.table_preview`; 큰 데이터셋 표는 셀 저장 층에서 `DatasetAccess.leading_cells`로 읽는다. 표현은 아래 2차 리뷰에서 바꿨다). 검색용 표 요약은 쓰지 않는다. 생략한 행은 표의 행 범위(`ElementRef` + `row_range`)로 판별하지 않은 범위에 기록한다. 앞 행을 읽지 못한 데이터셋 표는 표 전체를 판별하지 않은 범위로 둔다.
- 재판별 등록: 설정 저장과 재판별 작업 등록을 한 트랜잭션으로 묶었다. 처리 중이던 문서는 게시 확정·품질 보류 시점에 등록한다(`scheduler.reassess`). 둘 다 설정을 잠금과 함께 먼저 읽어(PostgreSQL `SHARE`, 저장은 `SHARE ROW EXCLUSIVE`) 서로 엇갈리지 않는다.
- 같은 문서 버전의 판별은 임대를 얻은 뒤 재사용할 판별을 다시 확인한다.
- 테스트 `tests/test_document_assessment_review.py`. PostgreSQL 변형은 미실행.

### #51 2차 리뷰 반영 (2026-12-10)

세 건을 재현한 뒤 고쳤다. 계약 변경은 없다(계약 문구대로 구현을 맞춤).
- 표의 앞 행 읽기: 셀 상한(`MAX_CELLS`)에 걸려 잘린 행은 읽은 행으로 세지 않는다. 다 읽은 마지막 행까지만 보여 주고, 판별하지 않은 행 범위는 잘린 행부터 기록한다. 상한 확인을 위해 상한보다 한 행 더 읽는다(내부 조회 전용 결과 상한).
- 표 표현: `|`로 이어 붙인 별도 표현을 없애고(`tables/preview.py` 삭제), 보안 판별의 표 구조 표현(`security.elements.judgment_units`: 셀 위치, 열 머리글·병합 셀 문맥, 표시값과 다르면 저장값)을 개요와 판별에 같이 쓴다. 큰 데이터셋 표의 병합 범위와 저장값은 시스템 조회 전용 뷰 `t__cell_layout`(`QueryService.read_cells`)으로 읽는다. 모델 SQL에 쓰는 뷰(`t__cells`, 계약)는 바꾸지 않았다.
- 재판별 등록: 워커 분기마다 넣었던 등록을 없애고, 작업이 끝나는 공통 지점(`JobContext.ending`: `finish`, 게시 확정, 작업 실행기의 최종 실패)에서 등록한다. 재판별 작업 자신이 실패로 끝나면 다시 등록하지 않는다(문서는 `skipped`로 남고 재처리로 판별한다). 재처리 가능 단계·미완료 작업 상태는 `scheduler.pipeline`에 하나로 모았다.
- 정리: 쓰이지 않게 된 `security.service.NOT_ASSESSED`, 테스트의 `set_mode` 감싸기를 지웠다.
- 테스트 `tests/test_document_assessment_review.py`(4개 추가, 이전 형식을 보던 2개 수정). PostgreSQL 변형은 미실행.

### #51 3차 리뷰 반영 (2026-12-10)

세 건을 재현한 뒤(교차표 300행이 "850행 생략", 작은 데이터셋 표의 저장값 누락, 재판별 실행 중 방식 재전환 시 등록 누락) 계약(2.10 표 내용, 3.13 표·방식 전환)을 먼저 고치고 구현했다.
- 표: 데이터셋 표는 크기와 관계없이 원본 셀 층(`cells`)에서 읽고, 앞 50행과 생략한 행 수도 원본 격자의 데이터 행으로 센다(`DatasetAccess.leading_cells`의 `data_rows`). SQL용 `records` 층의 행 수(`TableDataset.row_count`)와 `keeps_all_cells` 판단을 미리보기에서 쓰지 않는다. 데이터셋이 없는 표는 요소의 셀을 쓴다.
- 재판별 등록: 새 상태 필드 없이 판별 기록과 끝난 작업의 종료 결과로 정한다. 판별 기록이 있으면 등록하지 않고, 판별 단계가 `disabled`로 실행돼 생략 기록이 남았으면 그 처리의 어느 작업(추출·후속 게시)이 어떻게 끝나든 등록하며, 일반 처리가 판별 전에 실패해도 등록한다. 자동 재판별의 추출 작업(판별 단계를 담은 작업)이 실패로 끝난 경우만 반복을 막기 위해 등록하지 않는다(`JobContext.ending(failed=)`).
- 테스트 `tests/test_document_assessment_review.py` 5개 추가. PostgreSQL 변형은 미실행.
- 후속 확인 필요(이 브랜치 이전부터 있음): `datasets.access.keeps_all_cells`가 `TableDataset.row_count == 0`이면 요소가 모든 셀을 가진 것으로 보므로, 구조를 해석하지 못한 큰 표의 정확 일치 후보(`candidates`) 등에서 원본 셀을 놓칠 수 있다.

### #51 4차 리뷰 반영 (2026-12-10)

두 건을 코드에서 확인한 뒤 고쳤다. 계약 변경은 없다(2.10의 "원본 셀 층에서 읽고 센다"를 구현이 지키지 않던 것).
- 원본 셀 읽기(`QueryService.read_cells`)는 `_needed`로 셀 층 파일과 뷰만 올린다. SQL용 `records` 층 파일을 받지 않으므로 그 파일의 장애가 원본 셀 읽기를 실패시키지 않는다.
- 생략 범위: 셀 위치(마지막 머리글 행 등)로 추정하지 않고 원본 셀 조회 결과로 정한다. `DatasetAccess.leading_cells`가 원본의 데이터 행 수, 읽지 않은 첫 데이터 행(요청한 행 다음 행 또는 상한에 잘린 행), 마지막 행을 함께 돌려주고, `TablePreview`는 행을 생략했는데 시작 행이 없으면 만들어지지 않는다. 판별 범위 기록(`_table_ranges`)에서 범위를 말없이 빠뜨리던 조건도 없앴다.
- 테스트 `tests/test_document_assessment_review.py` 3개 추가.

### #51 5차 리뷰 반영 (2026-12-10)

- `disabled` 방식에서 같은 원본의 `document` 판별 기록이 없는 문서(요소 단위 `content` 기록(#61)만 있거나 생략 기록만 있는 문서)는 재처리해도 상태의 판별 범위를 그대로 둔다. 전에는 `unknown`(`not_classified`)으로 덮어썼다. 계약 3.13 `disabled` 방식에 기준을 적었다.
- 원본 셀 층이 없는 데이터셋 읽기는 모델 질의 오류(6.9 코드)가 아니라 계약 위반(`ValueError`)으로 실패하고, 표는 판별하지 않은 표로 남는다. 전에는 오류 코드 없이 `DatasetQueryError`를 만들어 `TypeError`가 났다.
- 테스트 2개 추가.

## #56 텍스트 인코딩 감지와 CSV·TSV·TIFF 처리

- 처리 형식 10종 → 13종(`PROCESSABLE`: CSV, TSV, TIFF 추가). 계약(`DocumentFormat`, 3.2 `whole_file`)은 이미 이 형식들을 정의해 바꾸지 않았다.
- `parsing/text_encoding.py`: 인코딩의 **사실·지정·감지**를 나눈다. 사실은 파일 전체 바이트에서 스트림으로 모은다(BOM, ASCII 여부, 지원 인코딩이 전체를 엄격하게 디코딩하는지). 감지는 검증된 라이브러리(`charset-normalizer`)가 ASCII가 끝나는 지점부터 뜬 표본으로 후보와 깨끗한 정도를 내는 것이며 근거일 뿐 확정이 아니다. 근거(`basis`): `declared`(사람이 지정, 전체가 디코딩될 때) · `signature`(BOM) · `ascii` · `valid_utf8`은 확정 또는 강한 사실이고, `detected`(깨끗하게 읽히는 인코딩이 **정확히 하나**이고 지원하며 전체가 디코딩됨)는 감지로 기록하고 `limitations`에 "자동 감지"라고 적는다. 후보가 여럿(짧은 한글 CP949는 Big5·GBK 등과 똑같이 읽힘)이거나 읽히는 인코딩이 지원 밖(GBK·Shift_JIS)이거나 전체가 디코딩되지 않으면 **읽지 않고** 후보와 조치(UTF-8로 저장)를 알려 업로드를 `INVALID_FORMAT`으로 거부한다. BOM 없는 UTF-16은 NUL 위치로 바이트 순서를 정하지 않는다(가 = `00 AC`). 인코딩과 근거는 `extract` 작업 결과의 `source_encoding`·`source_encoding_basis`에 남고 원본은 바뀌지 않는다. 모호한 경우의 인코딩 지정은 `detect_*(declared=...)`로 판정 구조만 마련했고, 업로드·재처리 입력으로의 연결은 계약 합의 뒤에 한다.
- `parsing/delimited.py`(CSV·TSV): 구분자는 확장자의 구분자로 레코드가 일정한 열 수로 나뉘면 그것이고, 나뉘지 않을 때만 정확히 하나의 다른 후보를 구조 근거로 택한다(`structure`, `limitations`에 기록). 확장자의 구분자로 나뉘지 않고 다른 후보가 여럿이면(`undetermined`) 잘못된 열 구조로 게시하지 않고 문서를 `unsupported_format`으로 실패시켜 조치를 알린다. 머리글은 값으로 판정하지 않는다(`서울,미정`/`부산,100`은 어느 쪽으로도 읽힌다): 리더는 머리글 셀을 표시하지 않고, 직접 추출 한도 안의 표는 표 분석이 머리글을 추정하며(`structure_state = inferred`) 큰 표는 머리글 없이 적재한다(열 이름 `열1`·`열2`…, 모든 레코드가 데이터 행, `structure_state = unresolved`, `header_source = none`). 첫 행이 사라지거나 추정한 이름이 만들어지지 않는다. 큰 표는 XLSX 스트림 시트와 같은 경로(`_xlsx_region.stream.format = csv`, `header_row = 0`)로 표본만 요소에 담고 행은 `extract`가 원본에서 읽는다. 값은 표시 텍스트에서 `parse_text`로 읽는다(`SOURCE_TEXT`). 위치는 `csv_range`(`whole_file` 단위의 A1 범위: 파일의 행·열)다.
- TIFF: 쪽마다 원본 단위(`page`)를 만든다(`parsing/tiff_pages.py`). 쪽 목록은 이미지 디렉터리(IFD) 연결을 직접 읽어 센다(고전·BigTIFF, 어떤 쪽도 디코딩하지 않음). 한 쪽을 읽을 때는 헤더의 첫 디렉터리 포인터만 그 쪽의 디렉터리로 바꾼 읽기 전용 보기를 Pillow에 주어, 그 쪽이 첫 이미지로 열린다. 그래서 첫 쪽을 포함해 어느 쪽이 손상되어도 나머지는 읽히고 원본은 바뀌지 않는다. 디코더가 내는 어떤 오류도 그 쪽의 오류로 격리한다. 쪽 수 상한은 두지 않는다(PDF와 같음). 4천만 화소를 넘는 쪽은 그 쪽만 읽지 못한 상태가 된다.
- 기존 10종 형식은 처리 결과가 바뀌지 않는다(관련 회귀 테스트 통과, 로컬 내용 버전만 6으로 올림).

### #56 후속: 평가 사례의 위치를 문서 메타정보에서 해석 (2026-12-14)

- 평가 사례(`scripts/evaluate.py`, #54)가 위치를 직접 적던 방식을 문서가 업로드 때 저장한 원본 단위(`list_source_units`, 읽기 스냅샷이 고정한 세대 기준)에서 해석하도록 바꿨다(`evaluation/documents.py`). 파일 전체가 한 단위인 문서(CSV·TSV·TXT·MD·DOCX)는 위치를 쓰지 않고, 그 외 문서는 있는 쪽·시트·슬라이드·구역을 써야 한다. 문서에 없는 위치는 검색 전에 모아서 알리고 종료한다. 해석한 원본 단위 ID로 결과의 위치(`SourceLocation.source_unit_id`)를 판정하므로 쪽·슬라이드·시트 이름 비교 코드가 사라졌고 HWPX 구역도 판정된다.
- 읽을 수 없거나 없는 문서는 기술하지 않고(존재 여부 비노출) 그 근거는 찾지 못한 것으로 두며 결과의 `unresolved_cases`에 남긴다.

### #56 후속: 읽는 방식의 지정(`source_reading`)과 판별 정책 (2026-12-14)

- 계약 2.4에 `Document.source_reading`(`SourceReading`: `text_encoding`·`delimiter`·`header`)을 추가했다. 지정값은 문서에 저장하고(마이그레이션 0011), 실제로 **적용한** 값과 근거는 `extract` 결과 `source_reading`에 세대별로 남는다. 지정은 자동 판별보다 앞서며, BOM과 어긋나거나 전체가 해독되지 않으면 대체 판별 없이 오류다. `declared`는 "사용자 지정을 적용했다"는 뜻이다.
- 입력 경로: 업로드 폼 `source_reading`(JSON) · `ReprocessRequest.source_reading` · `retry`(실패 문서) 본문. 재처리의 변경은 생략=유지, `"auto"`=취소이며 작업 `payload.source_reading`으로 모든 읽기(보안 판별·추출·스트림 적재)에 같이 쓰이고, 그 재처리가 게시될 때만 문서의 지정값이 바뀐다(실패하면 기존 세대와 지정값 유지). 보안 판별 재사용 키(`source_sha256`)에는 지정값의 지문을 붙여 다르게 읽은 내용에 재사용하지 않는다.
- 판별 정책: 라이브러리 점수를 증명으로 쓰지 않는다. CP949는 파일 전체가 KS X 1001 영역(EUC-KR로 엄격 해독)일 때만 `ks_x_1001` 근거로 받고(Shift_JIS `業務報告書`가 CP949로 읽히던 문제), BOM 없는 UTF-16은 자동 판별하지 않는다(지정 필요).
- 머리글: 표 분석기도 지정이 없으면 머리글을 추정하지 않는다(`GridSignals.header_rows = 0`). 작은 표·큰 표 모두 첫 행이 데이터다(`서울,강남`/`부산,해운대` 2/2, `서울,미정`/`부산,100`/`대구,200` 3/3). `header=first_row`일 때만 첫 행을 `<th>`로 표시한다.
- 구분자: 확장자의 구분자만이 자동 판별의 값이다. 다른 구분자로 나뉜다는 사실은 근거가 아니다. 확장자의 구분자가 모든 레코드를 나누면 확정하고, 다른 후보가 하나도 나누지 않으면(단일 열) 그대로 두며, 그 외에는 `undetermined`로 문서를 실패시키고 `source_reading.delimiter` 지정을 요구한다. 행별 열 수는 따로 검사한다(`id;부서;금액` / `1;영업` / `2;개발;200`는 `;`, 불균일 행은 한계로 기록). 닫히지 않은 따옴표는 뒤 레코드를 삼키지 않고 문서를 실패시킨다(`strict` csv).
- `ingestion/routes/local.py`의 중복 정의(`_csv_html`, `_delimited`)를 제거했다.
- TIFF 회귀 테스트: 첫 쪽·둘째 쪽이 손상된 파일에서 압축(LZW·PackBits·Deflate·G4·무압축)된 나머지 쪽이 원본 화소와 일치함을 확인한다.
- 확인하지 못한 것: PostgreSQL 저장소(마이그레이션 0011, 24개 INSERT 값, `set_source_reading`)는 로컬에서 실행하지 못했다. CI에서 확인한다.
- 재검토 반영: CSV·TSV는 레코드 형식이므로 표 분석기가 제목 행·반복 머리글·합계 행을 추정하지 않는다(`GridSignals.records`). 판독 설정을 A→B→A로 되돌리면 최신 `document` 판별 기록이 B이므로 A의 옛 기록을 재사용하지 않고 다시 판별한다(상태의 근거가 되는 기록만 재사용). 품질 보류로 게시하지 않을 재처리는 세대를 판별하기 전에 끝낸다. BigTIFF 시그니처를 업로드에서 허용한다. `content` 방식에서 요소를 만들며 판별하는 경로는 이 순서 변경 대상이 아니다.
- 2차 재검토 반영: 재처리 세대의 `document` 판별은 기록과 승인 판정을 판별 시점에 하되, 서빙 중인 세대가 놓인 `classification`은 아직 게시되지 않은 판별로 완화하지 않는다(더 엄격해지는 것만 반영). 그 판별의 분류와 `assessment_coverage`는 세대가 게시될 때 상태가 된다(`SecurityService.set_coverage(..., assessment_id)`, 게시 작업 페이로드의 `assessment_id`). 승인 대기 정책은 그대로다. CSV·TSV에도 일반 표의 구조 추론을 그대로 적용하고(머리글 지정이 없다는 사실만 `header_rows = 0`으로 전달), 머리글 지정이 없는 CSV의 값이 모두 빈 열도 원본의 열로 유지한다. 직접 추출과 스트리밍의 구조 해석 통합은 이번 브랜치 범위가 아니다.

## #58 원본 메타데이터와 문서 분석 결과 정리 (2026-12-14)

- 범위: 이슈가 두 번 바뀌어(제목·날짜 추출 제외) 첫 시도는 되돌렸다. 원본 파일 메타데이터(파일 이름·형식·MIME·크기·해시·원본 단위)는 이미 업로드·원본 검사가 정확히 기록하고 있어 코드를 바꾸지 않고 형식별 표본 시험(`tests/test_source_metadata.py`)으로 유지를 고정했다. 파일 속성(내장 제목·생성일·작성자)과 본문 날짜·제목은 수집하지 않는다.
- 주 언어와 의미 유형: 기존 문서 개요 호출(`search/overview.py`, 세대마다 문서 하나당 한 번)이 요약·`language`·`type`을 JSON 객체 하나로 답하게 했다. 추가 호출은 없고 개요 호출의 프롬프트 버전만 `overview-2`로 올렸다. 언어와 유형은 모델이 본문을 읽고 판단하며 정하지 못하면 `null`이다. 코드는 BCP 47 태그 형식인지만 확인한다. 받은 값은 구조 그대로, 모델 입력의 재사용 키가 아니라 그 개요 표현 자체의 구성원(`RepresentationMembership.semantic_type`·`language`)에 표현과 함께 기록한다(새 테이블 없음). 개요가 다시 만들어지면 그 개요의 값이 따라오고, 게시·문서 삭제 때 구성원과 같이 정리되며, 재사용한 개요는 이전 게시의 구성원에서 값을 가져온다. 요약 본문에는 섞지 않는다. `summary`가 없는 객체는 실패한 답이고, 일부 요약이 실패해 내용을 다 덮지 못한 개요는 값을 저장하지 않으며, 개요가 둘이면 모두 같게 말한 값만 쓴다. 게시 작업이 한 트랜잭션에서 `Document.language`와 그 세대 개요의 `semantic_type`(`ModelStore.complete_overview`, 이미 게시된 세대에는 쓰지 않음)을 반영한다. 게시되지 않은 재처리는 둘 다 바꾸지 않는다.
- 표·도식·이미지: 새 필드 없이 기존 근거 범위(`may_contain`)로 판단한다. 요소가 있으면 포함이고, 요소 수에 없다는 것은 없다는 뜻이 아니며(`unknown`), 파일 구조가 담을 수 없는 종류(텍스트 파일의 이미지)만 `no`다. 읽지 못한 쪽은 모든 종류가 `unknown`이다(시험으로 고정).
- 확인하지 못한 것: PostgreSQL 저장소의 `set_language`·`complete_overview`는 로컬에서 실행하지 못했다(CI). 실제 모델이 두 줄을 형식대로 답하는 비율은 검증하지 못했고, 형식이 어긋나면 값을 비운다.

## #71 답변의 종합 품질

- 범위: 답변 생성(`agent/answer.py`)의 지시문과 모델 입력만 바꿨다. 새 Agent, 별도 요약 모델 호출, 색인·검색 구조 변경, 재처리는 없고 응답 계약 9.1~9.5, 주장 검증·인용·접근 판정은 그대로다. Markdown 생성·렌더링은 #72의 범위다.
- 지시문(`RULES`): 질문에 직접 답하고 핵심을 먼저 말한다. 길이와 구성은 질문에 맞추고 고정 틀을 강제하지 않는다. 여러 문서의 근거는 주제·의미로 통합하고 공통 내용은 한 번만(해당 문서를 모두 인용) 쓰며 중요한 차이와 상충은 출처를 밝혀 구분한다. 전체 요약 요청에는 문서별 개요의 나열이 아닌 하나의 종합 요약을 쓰고, 문서별 답변은 질문이 요구하거나 출처별 차이가 요점일 때만 쓴다. 개요·절 요약은 답변의 재료이지 나열할 글이 아니다. 근거가 덮는 범위만 말하고 근거가 없는 문서·부분을 다룬 것처럼 쓰지 않는다.
- 답변 수정 호출(`REVISE`)은 이전 대화를 이어받지 않는 별도 호출이므로 같은 `RULES` 본문을 지시문에 넣는다(예전에는 "같은 규칙"이라고만 적고 규칙이 없었다).
- 입력: 근거 항목마다 어느 문서의 것인지를 알파벳 글자(`document`: A, B, … 처음 나온 순서)로 준다. 한 문서의 근거를 묶어 보고 문서별 답변을 짜는 데 필요하다. 이름은 주지 않는다: 이름은 식별자가 아니라서(같은 이름의 문서, 이름 없는 문서, 이름 속 숫자가 수치로 읽힘) 이름 매칭으로 출처를 검증할 수 없다. 출처는 인용 번호로 구분하고 답변에는 파일 이름도 글자도 쓰지 않게 했다. 여러 문서에 걸친 확인 결과에는 글자를 붙이지 않는다.
- 확인하지 못한 것: 실제 모델로 개선 전후 답변 품질을 비교하지 못했다(모델이 필요하다). 지시문이 의도대로 따라지는지는 테스트가 아니라 실제 복수 문서 질의로만 알 수 있다.
- 출처 이름(리뷰 반영, 합의): 1차·2차 리뷰가 연속으로 이름 매칭의 허점을 냈다(숫자가 든 이름, 같은 이름의 문서 둘, 이름 없는 문서). 원칙을 "출처는 이름이 아니라 인용으로 밝힌다"로 정해 문서 이름을 모델 입력에서 빼고 이름 매칭·수치 제외 코드를 두지 않았다. 한 문장에 여러 근거를 인용하는 것은 공통 사실이면 각각이 말하는 근거, 결론이면 그 결론이 합쳐 따라 나오는 근거로 지시문에 적었다(예: 한 문서가 규칙을, 다른 문서가 예외를 정한 두 근거를 합친 비교 결론). 근거가 덮는 범위는 인용할 수 없는 문장으로 쓰지 않게 했다(범위는 답변의 확인 범위 표시가 보인다).
- 3차 리뷰 반영: 출처를 문장 속 숫자("근거 1", "3개 문서")로 쓰면 수치 검증이 주장의 수치로 읽어 문장이 떨어지므로, 출처는 문장 뒤의 `[n]` 표지로만 밝히고 숫자로 쓰지 말라고 지시문에 적었다. 같은 리뷰가 "여러 근거를 인용한 문장은 한 근거만 말해도 통과하니 고쳐야 한다"고 했으나 틀린 판단이었다: 여러 근거를 합쳐야 성립하는 종합 결론이 이 기능의 목적이고, 수치 검증과 함의 판정이 인용 근거 전체를 합쳐 보는 것이 그 결론에 맞는 검증이다. 그래서 "각각이 말할 때만 인용" 제한은 철회했다.
- 질문 대상과 근거의 연결: 근거 항목마다 그것이 어느 요구(`for`: 목표 분석이 정한 질문의 대상·조건)에 지지·반박으로 판정됐는지를 준다. 이름 매칭 없이 이미 확인된 연결을 쓴다. 복수 근거 종합·문서별 답변이 검증을 통과해 반환되는 경로는 `tests/test_answer_synthesis.py`가 확인한다. 남은 것: 문서별 답변은 이름·제목 없이 인용 표지로 구분되는 문단이다.
- 4차 리뷰 반영(생성과 검증의 같은 기준): 함의 판정도 답변 생성과 같은 함수로 근거를 읽는다(본문·값·잘림 표시·질의 결과, 문서 글자, 요구와 대상·조건). 판정 지시문은 인용 근거를 합쳐 따라 나오는 결론을 인정하고, 주장이 출처에 대해 말하는 것(공통·차이)은 문서 글자로 대조하게 했다. `for`에는 요구 설명과 함께 목표의 대상·조건을 담아, 설명이 같은 요구도 구분된다. 모의 판정이 항상 `entailed`라 인용이 뒤바뀌어도 통과하던 테스트는 인용 근거를 읽고 판정하도록 바꾸고 주장별 인용 문서를 확인한다. 실제 모델의 판정 품질은 확인하지 못했다.
- 5차 리뷰 반영: 근거별 `for`가 생성에만 있었다. 근거 항목을 두 호출이 각자 조립하던 것을 `read_evidence` 하나로 합쳐, 번호 외의 내용(본문·값·잘림·질의 결과·문서 글자·`for`)이 같게 했다. 질의 결과의 크기 한도는 호출마다 다르며(판정은 결과당 16,000바이트) 줄어든 부분은 `truncated`에 남는다.

## #72 Markdown 응답 구조 보존과 렌더링

- 범위: `Answer.body`(계약 9.1, Markdown)를 생성·검증·재조립·재노출·화면까지 같은 구조로 다룬다. 응답 계약 9.1~9.5, API·DB 스키마, 검색·색인, 모델 호출 수는 그대로다.
- 구조: 본문을 문자열로 고치지 않는다. 파서(`markdown-it-py`, CommonMark+GFM 표)가 본문을 트리로 읽고, 코드가 남는 것만 다시 쓴다(`agent/markdown.py`). 빠지는 주장은 트리에서 빼고, 들여쓰기·빈 줄·마커·이스케이프·인용 번호·`body_spans`는 쓰는 쪽이 정한다. 그래서 무엇을 빼도 남는 글이 다르게 읽히지 않는다. 답변 조립(`build_body`)과 9.5 재노출(`redaction`)이 같은 쓰기를 쓴다. 지금 방식을 택하기 전에 문자열 자르기로 세 차례 고쳤고(정의 줄·들여쓰기·펜스 코드·들여쓴 이어지는 줄·`---`), 같은 종류의 결함이 되풀이돼 원칙을 바꿨다.
- 지원하는 서식(그 밖은 보이는 글자로 쓰고 같이 검증한다): 문단과 줄바꿈, `#` 제목, 순서·글머리·글머리 목록(중첩), 인용문, GFM 표(정렬), 코드(항상 펜스), 구분선, 강조·굵게·인라인 코드, 인용 `[n]`. 링크는 "글 (주소)", 이미지는 설명, HTML과 참조 정의는 쓰인 글자 그대로, 취소선과 체크박스는 지원하지 않는다(`~`와 `[x]`는 글자라 상태도 주장에 포함돼 검증된다). 쓴 본문이 다시 읽어 같지 않으면(빠진 인용으로 비거나 깨진 강조) 강조 표지를 빼고 글자로 쓴다. 코드 안의 대괄호는 인용이 아니다.
- 주장 단위: 문장(목록·인용문 안 포함), 제목, 표의 행, 코드 블록 전체. 마커는 주장 밖의 서식이다. 제목도 인용이 있어야 남고(함의 판정에 `kind: heading`·`code`), 아래 내용이 모두 빠진 제목은 함께 뺀다. 인용만 있거나 기호뿐인 조각은 앞 문장에 붙고, 주장이 갖지 않은 인용은 쓰지 않는다. 표 행 밖의 인용은 마지막 칸으로 옮겨 쓴다.
- 재노출: 저장된 본문이 쓰는 쪽이 쓰는 그대로가 아니면(예전 형식) 안전하게 가를 수 없으므로 `answer = null`(9.5 5항)로 처리한다. 답변 뒤에 붙는 확인 질문도 같은 쓰기를 거친다.
- 웹: `react-markdown` + `remark-gfm`(한 개 `~`는 취소선 아님) + `remark-breaks`(기존 평문 답변의 줄 유지). 원문 HTML은 글자로 보이고 링크·이미지는 열거나 불러오지 않는다.
- 확인: 무작위 Markdown 2만 개에서 "주장을 빼고 다시 읽어도 남는 단위의 종류·내용·인용이 같다"(테스트 고정, 일회성 확인은 30만 개), 블록 20종과 그 쌍의 모든 주장 부분집합 제거, 서버 파서와 화면 렌더러의 블록 구조(2673개)·보이는 글자 대조(체크박스 제외, 불일치 0, 일회성 확인). 실제 모델이 새 지시문대로 쓰고 판정하는 품질, 실제 브라우저 화면, PostgreSQL 변형(CI)은 확인하지 못했다.
- 3차 리뷰(마지막 라운드) 반영: 위 체크박스·강조 처리.
- 코드 검증: 파서가 가른 주장(`Unit.claim`)을 그대로 검증한다. 인용 표지를 정규식으로 다시 지우지 않으므로 코드 안의 `items[999]`의 숫자가 숫자로 대조된다. 코드는 쓰인 그대로만 확인한다(`binding.holds_verbatim`: 인용한 요소의 글에 들여쓰기·대소문자까지 그대로 있어야 코드가 `supported`, 아니면 모델 판정). 인라인 코드가 든 문장도 코드 조각이 그대로 있어야 코드가 확인한다. 함의 판정의 캐시 키는 코드의 글자를 정규화하지 않는다(`Unit.key`).
- 맥락을 주는 주장의 제거: 제목이 빠지면 그 절(같은 수준 이하 다음 제목 전까지)이, 목록 항목이 자기 글을 모두 잃으면 그 아래 중첩 목록이 함께 빠진다(`Document.dependents`, 쓰기와 9.5 재노출이 같이 쓴다). 하위 내용이 홀로 의미가 있는지는 코드가 판정하지 않는다. 대신 답변 지시문이 문장·항목·행마다 무엇에 대한 말인지 스스로 쓰게 한다. 문단 앞의 도입 문장("다음과 같다:")과 그 뒤 목록 같은 구조 밖의 관계는 다루지 않는다.
- 예전에 저장된 답변의 재노출: 본문이 쓰는 쪽의 출력과 다르면 단위가 본문의 어디에 있는지를 단위가 읽는 글자로 순서대로 찾고(`Document.locate`), 못 찾거나 링크·이미지로 바뀐 글이 있으면 가르지 않는다. 가른 결과는 쓰는 쪽의 형태로 쓴다.
- 제목의 범위는 그 제목이 속한 컨테이너(본문·인용문·목록 항목)의 블록 순서로만 정한다(`Document.dependents`, `Document.orphaned`). 인용문 안의 제목은 바깥 주장에 닿지 않고, 바깥 제목의 절은 안쪽 같은 수준의 제목에서 끝나지 않는다.
- 코드를 코드가 확정할 때는 근거 발췌의 잘린 끝 줄과, 범위 인용의 처음·끝 줄(줄 중간에서 시작·끝날 수 있다)을 완전한 줄로 보지 않는다(`binding._whole_lines`, 일반 문장 검증과 같은 기준). 원본이 알려지지 않은 발췌는 어느 줄도 믿지 않고 모델 판정으로 간다.
- 표의 머리글도 데이터 셀과 같은 조각(코드 표시 포함)으로 주장의 문구·함의 판정의 캐시 키·코드 조각 확인에 쓴다(`Unit.label_atoms`). 코드 블록이나 제목 바로 뒤 문단의 첫 줄이 인용뿐이면 그 줄은 앞 블록의 인용이고, 같은 문단의 나머지 줄은 따로 읽는다.

### #59: 문서 페이지 전체 OCR 모드와 Upstage OCR API 분리 (2026-12-21)
- 계약 2.4에 `PageOcr`(`ocr`: `auto`|`force`, `dpi`)와 `Document.page_ocr`, `TaskModelDefault.page_ocr`(운영자 기본값, `layout_analysis`만), `ReprocessRequest.page_ocr`를 추가했다(마이그레이션 0012). 값은 필드마다 요청 → 문서 지정 → 운영자 기본값 → 제품 기본값(`auto`, DPI 없음) 순으로 정하고 `ingestion/page_ocr.py`(`resolve`·`effective`)가 단일 정의다. 업로드(폼 `page_ocr`)·재처리·재시도·추출 계획이 모두 같은 함수로 유효 설정을 얻는다. 어댑터 선언(`PageOcrSupport`: 강제 OCR 지원, DPI 범위)을 넘는 값은 요청·저장·계획 시점에 같은 규칙으로 거부한다(`CAPABILITY_UNAVAILABLE`/`INVALID_REQUEST`, 외부 전송 금지 문서의 `force`는 `EXTERNAL_PROCESSING_DISABLED`). 계획 시점에 파서가 바뀌어 맞지 않으면 `auto`로 바꾸지 않고 추출이 `CAPABILITY_UNAVAILABLE`로 실패한다.
- `force`: 모든 쪽 단위를 `ocr=force`(+DPI)로 보내고 스캔 판정과 쪽 안 그림의 개별 OCR을 하지 않는다(`plan_units`, `assemble(force_all)`). `auto`: 스캔 쪽 요청에만 DPI를 싣는다. 적용값은 추출 계획(`layout` 진행 상태 `page_ocr`)과 추출 결과 `page_ocr`(출처 `basis`와 읽은 파서)·`image_ocr`에, 쪽 읽기 시도 단위(`units[].ocr/dpi`)에 남고 문서 상태 `reading.page_ocr`로 보인다. `ProcessingAttempt`(3.8)는 아직 만들어지지 않아 시도의 `parameters`는 단위 기록이 대신한다.
- 이미지 OCR: `ocr` 작업(`TaskType.OCR`)은 `ocr` 모델 유형만 받는다. Upstage OCR API(`model=ocr`, `/document-digitization`)를 `UpstageOcrReader`로 추가해 같은 `upstage` 연결의 `ocr` 모델로 등록한다(Document Parse와 따로 등록·검증). 응답(`pages[].words[].boundingBox`, 픽셀)은 이미지 기준 상대 좌표의 글자 요소로 바꾼다. PDF 그림과 Office·HWP 그림 단위는 `ocr_call`로만 호출하고, `native_visual`의 PaddleOCR-VL 고정 검사는 걷어 냈다. OCR 모델이 없거나 외부 전송이 막히면 그 읽는 쪽만 건너뛰어(`LayoutRun`의 `no_model`) 그림이 `deferred`로 남고 상태 `reading.image_ocr`가 개수와 이유를 보인다. 쪽 읽기는 계속된다. 미처리 범위 재처리의 가능 여부는 남은 단위의 읽는 쪽(파서/OCR 모델)마다 따로 판단하고(`unread_readers`), 이어받은 결과의 모델은 저장된 응답에서 복원한다.
- 웹: 기능별 설정에서 "문서 페이지 전체 OCR 파서"(OCR 기본값 포함)와 "이미지 OCR 모델"을 따로 두고, 모델 분류도 Upstage Document Parse / Upstage OCR API로 나눈다. 업로드의 "문서 읽기 방식"과 재처리의 OCR·DPI 선택, 상태의 읽는 방식·미처리 그림 안내를 추가했다.
- 확인: `tests/test_page_ocr.py`(우선순위 전수 행렬, 형식별 허용, 어댑터 선언 행렬, 계획·재처리·병합), `tests/test_page_ocr_models.py`(OCR 어댑터 응답 형태, 등록 규칙, 실제 게이트웨이 위 요청 본문·그림 경로·외부 전송 금지), 웹 단위 테스트. PostgreSQL 저장소(마이그레이션 0012, `page_ocr` 열의 INSERT·UPDATE)는 로컬에서 실행하지 못했다. CI에서 확인한다.
- 이미지 OCR 어댑터 추가: OpenAI 호환 API의 비전 모델을 `ocr` 모델 유형으로 등록한다(`parsing/openai_ocr_adapter.py`, `/chat/completions`에 이미지를 data URL로 보냄). 좌표 없이 그림 전체 위치에 글자를 놓고, `finish_reason = length`로 잘린 응답은 미완료(`incomplete`)로 다시 읽거나 실패로 기록한다. 계약 변경 없음(1.10의 `ocr` 유형·`text_recognition` 능력 그대로).

### #59 변경: 문서 전체 파서는 지정할 때만, VLM은 두 파서 모두 (2026-12-21)
- 요구 정리: 설정은 "문서 전체 파서"(Upstage Document Parse, VLM)와 "이미지 파서"(Upstage OCR, VLM)로 나눈다. 문서 전체 파서는 복잡한 문서용이라 사용자가 업로드·재처리에서 지정한 때만 쓰고(비용 경고), 기본은 PDF의 글자를 원본에서 읽고 그림·스캔된 쪽(쪽 전체가 사진인 쪽)·이미지 파일을 이미지 파서로 읽는다. 계약 2.4 `PageOcr`에 `whole_document`를 추가하고 `ocr`·`dpi`는 그때만 뜻이 있다. 1.10: `layout_analysis`는 `document_parser`·`vlm`, `ocr`은 `ocr`·`vlm`을 받는다.
- 기본 읽기: `plan_units`가 쪽 단위를 만들지 않고 모든 쪽(회전한 쪽 제외)의 그림을 이미지 단위로 만든다. 이미지 파일은 `reader="ocr"` 쪽 단위 하나다(`LayoutUnit.reader_kind`). 어느 쪽 읽기든 `assemble`의 "처리되지 않은 쪽" 경로(원본 글자 + 그림 OCR)를 그대로 쓴다. `ocr`을 쓸 수 없으면 그 단위만 `deferred`이고 상태 `reading.image_ocr`가 이유를 보인다.
- VLM: `openai_compatible`의 `vlm` 유형(`parsing/openai_vision_adapter.py`). 이미지 파서일 때 `ocr_prompt`로 글자만, 문서 전체 파서일 때 `pypdfium2`로 쪽을 렌더링(`dpi`, 기본 150)해 `layout_prompt`로 JSON `{elements:[{category,text,html?,level?}]}`를 받아 검증한다(형식이 틀리면 그 쪽은 실패, 잘리면 미확정). 쪽 렌더링용으로 `pypdfium2` 의존성을 추가했다. 앞서 `ocr` 유형으로 넣었던 OpenAI 호환 어댑터는 `vlm`으로 옮겼다.
- 확인하지 못한 것: 실제 VLM·Upstage 호출(가짜 HTTP로만 검증), PostgreSQL 저장소(마이그레이션 0012), 브라우저 화면.
- 독립 리뷰 반영: 운영자 기본값은 `whole_document`를 정하지 못한다(저장 시 `INVALID_REQUEST`, 해석에서도 제외). `dpi`는 문서 전체 파서의 모든 쪽 요청에 싣고 Upstage 어댑터가 `ocr=force`일 때만 보낸다. 기본 읽기에서 사진을 이미지 파서가 읽은 쪽의 보이지 않는 OCR 글자층은 쓰지 않는다(이중 색인 방지). `PUT /v1/task-model-defaults`는 `page_ocr`를 생략하면 저장된 값을 유지한다. VLM이 거부·필터링한 응답은 읽은 결과로 쓰지 않는다.
- 이미지 파서(VLM)의 기본 `ocr_prompt`를 한 문장("Transcribe the text that appears in this image. Output only the text, nothing else. If there is no text, output nothing.")으로 줄였다. 읽는 순서·상자·줄 합치기를 지정한 긴 프롬프트는 서로 충돌하는 규칙을 풀려고 추론 모델이 추론 토큰 8,649개(출력 8,902개)를 썼고, 한 문장은 35개(출력 288개)였다. 구성도 한 장으로만 확인했고 스캔 문서·표·사진은 확인이 필요하다.
