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
