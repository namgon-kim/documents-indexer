# 저장·인덱스·운영

실행·백업 절차는 [설정·실행·운영](../user-guide/01-setup-build.md#운영)에 있다. 이 문서는 무엇이 어디에 저장되는지 다룬다.

## 저장 위치

| 위치 | 내용 |
|---|---|
| PostgreSQL (`INDEXER_DATABASE_URL`) | 스키마 `documents`, `security`, `runs`, `registry`, `model`, `jobs`, `publication`, `search`와 마이그레이션 기록 `meta.schema_migrations`. 문서·처리 상태, 보안 판별과 결정, 질문 실행과 대화, 모델 등록, 작업 대기열, 추출 모델, 게시본, 키워드 색인(`search.lexical`) |
| 객체 디렉터리 (`INDEXER_OBJECTS_DIR`, 기본 `DATA_DIR/objects`) | 문서별 `documents/<document_id>/` 아래 원본(`source/<sha256>`), 문서 분석 원 응답(`raw/<job_id>/attempt-<n>/layout.json`), 로컬 추출 내용(`extract/...`), 추출 이미지 |
| secrets 디렉터리 (`INDEXER_SECRETS_DIR`, 기본 `DATA_DIR/secrets`) | 설정 화면에서 입력한 인증 정보. 값마다 새 파일(권한 600)이며 연결에는 `file:<이름>` 참조만 저장한다. |
| `DATA_DIR` | `auth.sqlite3`(사용한 iframe 코드 기록), `staging/` |
| Qdrant (`INDEXER_QDRANT_URL`, 선택) | 임베딩 공간마다 컬렉션 하나(`rep_` + 임베딩 계약 해시 앞 40자). 점마다 게시본 소속(`publication_ids`)을 기록한다. |

운영 Compose에서는 `INDEXER_STATE_DIR`의 `pipeline/`이 `DATA_DIR`(`/data`), `secrets/`가 `/secrets`, `postgres/`가 PostgreSQL 데이터다. 이전 PoC의 `server-settings.json`, `pipeline/*.json`, `ingestion/` 디렉터리와 SQLite BM25 파일은 사용하지 않는다.

## 스키마와 마이그레이션

`store/migrations`의 `NNNN_name.sql` 파일을 번호 순서로 적용하고 `meta.schema_migrations`에 체크섬과 함께 기록한다. API, `ingest-worker`, `run-worker`가 시작할 때마다 실행하며 PostgreSQL advisory lock으로 직렬화한다. 이미 적용된 파일이 바뀌면 시작을 거부한다. 되돌리는 마이그레이션은 없다.

첫 릴리즈 전에는 기준 스키마 `0001_baseline.sql` 하나만 두고 직접 고친다. 이미 배포한 DB에는 1회성 변경 스크립트를 저장소 밖에서 제공한다. 스크립트는 `ALTER`와 기록된 체크섬 갱신을 한 트랜잭션에 담고, 직전 체크섬이 기록된 DB에만 적용한다. 릴리즈 사이의 마이그레이션(`0002_*.sql` 이후)과 그 테스트는 릴리즈 시점에 작성한다.

## 색인과 검색

게시할 때 키워드 색인은 PostgreSQL에, 벡터는 Qdrant의 임베딩 공간별 컬렉션에 쓴다. 검색은 게시본 소속으로 범위를 제한하므로 완료되지 않은 게시의 점은 보이지 않는다. 여러 워커의 소속 변경은 PostgreSQL advisory lock으로 직렬화한다. 새 임베딩 모델은 새 공간(컬렉션)을 만들며 기존 점을 바꾸지 않는다.

Qdrant 주소가 없으면 임베딩 모델을 호출하지 않고 키워드 검색만 사용한다. 기본 임베딩 모델이 없을 때도 같다. 있어야 할 컬렉션이 없으면 빈 결과가 아니라 오류로 처리한다.

## 삭제

삭제 요청은 문서를 즉시 읽기에서 제외하고 처리 중인 작업을 취소한 뒤 `delete_document` 작업을 넣는다. `ingest-worker`가 준비 중인 게시를 중단하고 키워드·벡터 항목, 표현과 게시 소속, 객체(원본, 로컬 추출 내용, 원 응답)를 지운 뒤 `deleted`로 끝낸다. 보존 정책을 위해 세대 기록과 활성 게시 정보는 남긴다. 법적 보존(legal hold) 문서는 객체를 지우지 않고 `deleting`에 머문다. 백업, Qdrant 스냅샷과 외부 공급자에 남은 데이터는 별도로 관리한다.

## 작업 실행과 중단

문서 작업은 PostgreSQL 대기열에서 임대(기본 10분)로 가져간다. 워커가 중단되면 임대가 만료된 뒤 다시 실행된다. 질문 실행은 `run-worker`가 가져가며 실행 프로세스가 멈춘 실행도 다시 가져간다. 다른 곳에서 살아 있는 임대를 가진 실행은 건드리지 않는다.

백업은 PostgreSQL, 객체 디렉터리, secrets 디렉터리, Qdrant를 같은 시점으로 보존해야 한다. 어느 하나만으로는 검색을 복원할 수 없다.
