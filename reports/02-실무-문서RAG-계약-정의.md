# 실무 문서 RAG 계약 정의

2026-11-26 · 초안 v0.4 (독립 재검토 및 의도 정합성 보완: 보안 판별, 실행 범위·의존성, 스냅샷, 복수 임베딩·게시 계약) · 2026-12 표 데이터셋·구조 질의 부분을 `develop` 구현에 맞춤(표 데이터셋 재설계: `docs/implementation/rag-v2/table-datasets-design.md`) · 상위 기준: [01-실무-문서RAG-구조-방안-Agent-규칙.md](01-실무-문서RAG-구조-방안-Agent-규칙.md) (이하 "구조 방안")

> 이 문서는 구조 방안을 구현하기 위한 **논리 계약**을 정한다. 데이터 구조, 상태와 전이, 도구·모듈 인터페이스가 대상이다. 물리 저장 구조(PostgreSQL 테이블·인덱스, 색인 제품의 필드 매핑)는 저장소 구현 설계에서 정한다. 물리 구조가 이 계약의 입출력을 결정하지 않는다. 구조 방안의 동작 원칙은 여기서 다시 서술하지 않고 절 번호로 참조한다.

## 0. 문서 규칙

### 0.1 계약 목록과 의존

| 순서 | 계약 | 장 | 의존 |
|---|---|---|---|
| 1 | 공통 계약 | 1 | — (행위자·권한, 모델 등록 포함) |
| 2 | 문서 모델 계약 | 2 | 1 |
| 3 | 수집 계약 | 3 | 1, 2 (보안 판별·승인, 수집 제어 포함) |
| 4 | 게시·저장 계약 | 4 | 1, 2, 3 (접근 판정 포함) |
| 5 | 검색 계약 | 5 | 1, 2, 4 |
| 6 | 도구 계약 | 6 | 1–5 |
| 7 | Agent 상태 계약 | 7 | 1, 6 |
| 8 | Agent 실행 계약 | 8 | 1, 6, 7 |
| 9 | 응답 계약 | 9 | 1, 7, 8 |
| 10 | 외부 인터페이스 계약 | 10 | 1, 3, 4, 9 |

위 "의존"은 계약이 다른 계약의 타입을 참조하는 관계이며 모듈 호출 방향이 아니다. 모듈 책임과 호출 의존 방향은 11장, 현재 코드와의 대응은 12장, 이 문서에서 정하지 않는 항목은 13장에 둔다.

### 0.2 단일 정의 원칙

- 하나의 개념·상태·열거값·전이 규칙은 한 절에서만 정의한다. 다른 절은 타입 이름이나 절 번호로 참조한다.
- 같은 개념은 모든 계약과 구현에서 같은 이름을 쓴다. 14장 용어 대응표가 구조 방안의 작업용 이름과 이 계약의 이름을 연결한다.
- 구조 방안에 없는 기능을 이 계약에서 추가하지 않는다. 계약을 정하다 구조 방안에 빈틈이 발견되면 계약에 임의로 채우지 않고 13장에 쟁점으로 기록한다. 결정된 쟁점은 13.2에 결정과 반영 위치를 남긴다.

### 0.3 표기

| 항목 | 규칙 |
|---|---|
| 타입 이름 | `PascalCase` (예: `ElementRef`) |
| 필드 이름 | `snake_case`. 식별자는 `_id`, 참조 객체는 `_ref`, 시각은 `_at`, 개수는 `_count`, 바이트 크기는 `_bytes`, 밀리초는 `_ms`로 끝난다 |
| 열거값 | 소문자 `snake_case` 문자열 |
| 기본 타입 | `string`, `integer`(64비트 정수), `number`(10진 수치, 부동소수점 오차가 허용되지 않는 값은 `decimal`), `decimal`(문자열로 직렬화하는 정확한 10진수), `boolean`, `timestamp`(RFC 3339, UTC), `date`(ISO 8601 날짜), `uri`, `bytes`(Base64) |
| 복합 타입 | `T[]`(순서 있는 목록), `map<K, V>`, `T \| null` |
| 필수 | **Y**: 항상 존재한다. **N**: 해당하지 않으면 생략한다. **Y?**: 항상 존재하지만 값이 `null`일 수 있다. `null`은 "알 수 없음 또는 아직 정해지지 않음"을 뜻하고, 생략은 "해당 없음"을 뜻한다. 두 의미를 섞지 않는다 |
| 직렬화 | 외부 경계(API, 도구 입출력, 저장된 실행 기록)는 JSON(UTF-8)으로 직렬화한다. 내부 구현의 언어별 타입은 이 계약과 필드가 일치해야 한다 |

### 0.4 계약 버전

- 계약 전체에 `contract_version`(유의적 버전 `major.minor.patch`)을 둔다. 필드 추가·선택 열거값 추가는 minor, 필드 삭제·의미 변경·필수화는 major다.
- **전달 경계:** 외부 HTTP API는 응답 헤더 `X-Contract-Version`으로 현재 버전을 알리고, 요청이 같은 헤더로 보낸 major 버전을 지원하지 않으면 `UNSUPPORTED_CONTRACT_VERSION`으로 거부한다. 저장되는 실행 기록에는 만들 때의 `contract_version`을 `Run.contract_version`(8.1)으로 기록하며, 그 실행의 도구 결과·답변은 이 값을 따른다. 같은 배포 안의 모듈 호출에는 따로 싣지 않는다.
- 수신자는 모르는 필드를 무시한다. 요청 입력의 모르는 열거값은 `INVALID_REQUEST`로 거부한다. 저장된 기록이나 응답을 읽을 때 모르는 열거값은 다음 타입만 대체값으로 해석하고, 그 외에는 오류로 처리한다: `ElementType`(공통 골격만 해석), `RelationType`(`semantic`처럼 근거로 쓰지 않음), `CoverageGapReason`(`unknown`), 질의 결과의 경고(`TableQueryResult.warnings`, 6.5: 표시 후 무시), `CapabilityState`(`unsupported`로 취급).
- 문서 모델의 버전(2.2)과 정책 버전(3.9)은 계약 버전과 별개로 관리한다.

---

## 1. 공통 계약

### 1.1 식별자

세대 번호(`Generation`)를 제외한 모든 식별자는 불투명 문자열이다. 수신자는 식별자의 내부 구조를 해석하지 않는다. 형식 열의 규칙은 생성자에게만 적용된다.

| 타입 | 대상 | 생성 | 형식 | 수명 |
|---|---|---|---|---|
| `DocumentId` | 문서(하위 문서 포함, 개정본은 별도 문서) | 서버 | UUIDv7(기존 UUIDv4 값도 유효) | 문서 삭제까지 |
| `CollectionId` | 컬렉션 | 서버 또는 앞단 | 1–128자 `[A-Za-z0-9._-]` | 컬렉션 삭제까지 |
| `UserId` | 사용자 | 앞단 | 1–256자 불투명 문자열 | 앞단 계정과 같음 |
| `Generation` | 문서 처리 세대 | 게시 저장소(4.1) | `integer`, 문서마다 1부터 단조 증가 | 보존 기간(4.6)까지 |
| `ElementId` | 논리 요소 | 수집(유형 묶음의 식별 규칙, 2.6) | 문서 안에서 유일한 문자열 | 세대 간 대응(4.3)으로 이어짐 |
| `RegionId` | 영역 | 수집 | 문서 안에서 유일한 문자열 | 원본 단위 재판별 전까지. 재판별에도 유지해야 하는 연결은 `Region.region_key`(3.5)를 쓴다 |
| `SourceUnitId` | 원본 단위(쪽·시트·슬라이드·구역·첨부) | 수집 | 문서 안에서 유일, 원본 순서 기반 결정적 값 | 원본 파일과 같음 |
| `RelationId` | 관계 | 수집 | 세대 안에서 유일 | 세대와 같음 |
| `RepresentationId` | 검색 표현 | 수집(표현 생성) | 내용 해시 기반 결정적 값 | 보존 기간까지 불변 |
| `DatasetId` | 표 데이터셋(2.5.8) | 수집(추출) | `ds_` + `(document_id, generation, element_id)`의 정규 해시 16진 32자. 같은 세대 안에서 결정적이다(같은 표를 다시 기록하면 같은 ID) | 세대와 같음 |
| `AttemptId` | 처리 시도 | 수집 | UUIDv7 | 처리 이력 보존 기간 |
| `JobId` | 작업 큐 항목 | 스케줄러 | UUIDv7 | 작업 기록 보존 기간 |
| `PublicationId` | 게시 목록 | 게시 저장소 | UUIDv7 | 보존 기간까지 |
| `SnapshotId` | 읽기 스냅샷 | 게시 저장소 | 불투명 문자열 | 참조하는 실행·인용의 보존 기간 |
| `OverrideId` | 사용자 수정(덧씌움) | 서버 | UUIDv7 | 삭제 요청까지 |
| `ReviewItemId` | 검토 대기열 항목 | 서버 | UUIDv7 | 처리 완료 후 보존 기간 |
| `RunId` | Agent 실행(질문 하나) | Agent 런타임 | UUIDv7 | 실행 기록 보존 기간 |
| `ConversationId` | 대화 | API | UUIDv7 | 대화 삭제까지 |
| `SecurityAssessmentId` | 보안 판별 결과 | 수집·Agent 런타임 | UUIDv7 | 판별 이력 보존 기간 |
| `SecurityDecisionId` | 승인·거부 결정 | API | UUIDv7 | 판별 이력 보존 기간 |
| `ProviderId`, `ModelId` | 공급자 연결, 등록 모델 | 운영자 설정 | 1–64자 `[a-z0-9._-]` | 삭제까지. 참조가 남은 동안 삭제할 수 없음(1.10) |
| `GoalId`, `RequirementId`, `CheckId`, `EvidenceId`, `ActionId`, `ClaimId`, `CitationId` | Agent 실행 내부 객체 | Agent 런타임 | 실행 안에서 유일 | 실행과 같음 |
| `ToolCallId` | 도구 호출 | 도구 실행기 | 실행 안에서 유일 | 실행과 같음 |

- 서버가 만드는 UUIDv7은 시간 순 정렬을 위한 것이며 순서를 의미로 쓰지 않는다.
- `Generation`은 예외로 불투명 문자열이 아니라 문서 안에서 단조 증가하는 정수이며, 비교(기대 세대 확인)에 쓴다.
- 식별 범위가 문서나 실행 안으로 한정된 식별자(`ElementId`, `RegionId`, `SourceUnitId`, `RelationId`, 실행 내부 ID, `ToolCallId`)는 항상 범위를 정하는 식별자(`DocumentId`·`Generation` 또는 `RunId`)와 함께 쓴다. 단독으로 문서·실행 사이의 참조에 쓰지 않는다.
- 처리 순서로 매긴 일련번호를 `ElementId`로 쓰지 않는다(구조 방안 2.3). `ElementId`의 생성 규칙은 2.6에서 정한다.

### 1.2 요소 참조

구조 방안 2.4의 세 가지 참조를 다음 타입으로 정한다.

**`LogicalElementRef`** — 세대와 무관한 논리 요소. 최신 탐색에서만 쓰며, 세대 간 대응(4.3)을 명시적으로 따라가 해석한다.

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `document_id` | `DocumentId` | Y | |
| `element_id` | `ElementId` | Y | |

**`ElementRef`** — 특정 세대의 요소. 도구 입출력과 근거 장부는 항상 이 타입을 쓴다. 자동으로 최신 세대로 바뀌지 않는다.

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `document_id` | `DocumentId` | Y | |
| `generation` | `Generation` | Y | |
| `element_id` | `ElementId` | Y | |
| `element_type` | `ElementType` (2.3) | Y | 수신자가 열람 형태를 고르기 위한 값 |
| `range` | `ElementRange` | N | 요소의 일부를 가리킬 때. 생략하면 요소 전체 |

**`ElementRange`** — 요소 안의 부분 범위. `kind`에 따라 한 필드만 채운다.

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `kind` | `cell_range` \| `row_range` \| `char_span` \| `nodes` \| `fields` | Y | |
| `cell_range` | `CellRange` (2.5.2) | N | 표 셀 범위 |
| `row_range` | `{ start_row: integer, end_row: integer }` | N | 표 행 범위. 원본 격자 행(0부터, 머리글 행 포함, 끝 포함). 데이터셋 표도 같은 격자 좌표를 쓰며 데이터셋 내부 행 번호를 내보내지 않는다 |
| `char_span` | `CharSpan` | N | 요소 텍스트의 문자 범위 |
| `node_ids` | `ElementId[]` | N | `nodes`: 도식 노드·간선 집합 |
| `field_ids` | `ElementId[]` | N | `fields`: 양식 항목 집합 |

**`CharSpan`**: `{ start: integer, end: integer }`. 유니코드 코드 포인트 기준, 시작 포함·끝 미포함. 문자 범위는 모두 이 타입을 쓴다.

**`EvidenceRef`** — 답변 시점의 근거를 불변으로 보존하는 참조. 원문 발췌나 값을 함께 저장하거나, 보존 기간 동안 불변인 저장 위치를 가리킨다(9.3 인용이 사용).

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `kind` | `element` \| `query_result` \| `calculation` \| `check_result` | Y | 원문 요소, `query` 결과, `calculate` 결과, 코드로 완료한 확인 결과(빈 집합·전수 대조 등) |
| `document_ids` | `DocumentId[]` | Y | 이 근거가 의존하는 모든 원본 문서. `element`는 1개, 파생 결과는 실제 입력 근거와 결론에 영향을 준 확인 범위의 문서 합집합. 코드가 산출하며 모델이 지정하지 않는다. `check_result`는 확인 조건에 실제 포함된 대상 문서(확정 빈 대상 집합이면 빈 목록). 접근 판정(4.9)과 외부 전송 정책 결합(1.7)에 쓴다 |
| `run_id` | `RunId` | N | `query_result`·`calculation`·`check_result`일 때 필수. 실행 내부 ID의 식별 범위 |
| `element_ref` | `ElementRef` | N | `kind = element`일 때 필수. 당시 세대의 요소 |
| `query_plan_hash` | `string` | N | `kind = query_result`일 때 필수. 값은 `TableQueryResult.query_hash`(6.5)다(필드 이름은 유지) |
| `tool_call_id` | `ToolCallId` | N | `query_result`·`calculation`일 때 필수. 결과를 만든 호출. 결과 전체는 `RunStore`(4.5)에 불변으로 보존되어 `(run_id, tool_call_id)`로 다시 연다 |
| `check_result` | `{ check_id: CheckId, method: CheckType, conditions: string[], checked_ranges: CheckedRange[], exhaustive: boolean, tool_call_ids: ToolCallId[] }` | N | `kind = check_result`일 때 필수. 코드가 확인 완료 시점의 조건·범위·호출 참조를 불변 근거로 기록한다. 범위 확정으로 빈 집합을 증명한 경우 호출 목록은 비어 있을 수 있으며, 일반 순위 검색은 전수 확인 근거가 될 수 없다 |
| `inputs` | `EvidenceRef[]` | N | 파생 결과가 사용한 근거. `query_result`는 결과가 의존하는 당시 세대 표 요소의 범위(`TableQueryResult.source_ranges`, 6.5: 계보의 원본 격자 행, 행을 지목하지 못한 표는 표 전체), `calculation`은 피연산자 근거. 대용량 집계의 모든 행·셀을 펼치지 않고 범위(`ElementRange`)로 둔다 |
| `snapshot_id` | `SnapshotId` | Y | 근거를 읽은 스냅샷 |
| `source_locations` | `SourceLocation[]` | Y | 원본 위치(1.3). `element`는 1개 이상, `query_result`는 사용한 셀·행의 위치 또는 그 범위를 나타내는 불변 참조, `calculation`은 피연산자 근거의 위치, `check_result`는 실제 확인 범위에서 확인 가능한 원본 위치. 특정 일치 원본이 없는 확인 결과는 위치를 억지로 만들지 않고 `check_result.checked_ranges`와 불변 실행 참조를 근거로 쓴다. 문서에 의존하지 않는 계산·확정 빈 대상 집합도 빈 목록 가능 |
| `excerpt` | `string` | N | 근거 원문 발췌 |
| `values` | `TypedValue[]` | N | 근거가 값일 때 해당 값(1.6) |
| `provenance` | `Provenance` | Y | 1.4 |
| `quality_status` | `QualityStatus` (1.5) | Y | 근거를 읽은 시점의 품질 상태 |
| `content_hash` | `string` | Y | 종류·스냅샷·대상/결과 참조·발췌·값·위치와 `check_result`의 조건·확인 범위를 포함한 정규화 해시. 형식 `sha256:<hex>` |

- 보존·삭제 정책으로 근거 데이터가 사라지면 `EvidenceRef`를 해석하는 쪽은 `EVIDENCE_NOT_FOUND` 오류(1.8)를 돌려준다. 최신 세대의 값으로 대체하지 않는다(구조 방안 2.4).

### 1.3 원본 위치

**`SourceLocation`** — 요소가 원본 파일의 어디에서 왔는지 나타낸다. 형식별 위치 필드 중 해당하는 것만 채운다.

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `document_id` | `DocumentId` | Y | 위치가 속한 문서 |
| `source_unit_id` | `SourceUnitId` | Y | 3.2의 원본 단위 |
| `unit_kind` | `SourceUnitKind` (3.2) | Y | |
| `page_number` | `integer` | N | 물리 쪽 번호(1부터). PDF·렌더링된 쪽 |
| `printed_page_label` | `string` | N | 인쇄 쪽 번호(예: "iii", "12"). 매핑을 모르면 생략 |
| `bbox` | `BoundingBox` | N | 쪽 좌표 |
| `sheet_name` | `string` | N | XLSX 시트 이름 |
| `a1_range` | `string` | N | 시트 셀 범위, A1 표기(예: `B3:D10`) |
| `slide_number` | `integer` | N | 슬라이드 번호(1부터) |
| `paragraph_path` | `integer[]` | N | HWP·DOCX 문단 경로(구역, 문단, 하위 문단 순) |
| `attachment_path` | `string[]` | N | 컨테이너 안 포함 위치(첨부 이름 순서) |
| `char_span` | `CharSpan` (1.2) | N | 원본 텍스트 안 문자 범위 |

**`BoundingBox`**

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `x0`, `y0`, `x1`, `y1` | `number` | Y | 쪽의 왼쪽 위를 원점으로 한 정규화 좌표(0–1) |
| `rotation` | `0` \| `90` \| `180` \| `270` | N | 쪽 회전. 생략 시 0 |

### 1.4 출처와 확실성

구조 방안 설계 원칙 5의 출처 구분을 `Origin`으로 정한다. 관계·값·요소·판정 결과에 공통으로 붙는다.

**`Origin`** 열거값

| 값 | 뜻 |
|---|---|
| `source` | 원본 형식의 구조나 값에서 직접 얻음 |
| `parser` | 문서 분석·이미지 분석 등 인식 처리의 출력 |
| `inferred` | 규칙·기하 계산으로 추정 |
| `model_generated` | 생성 모델(VLM·LLM)의 출력 |
| `user_verified` | 사용자가 확인하거나 수정함 |

**`Provenance`**

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `origin` | `Origin` | Y | |
| `route` | `RouteId` (3.6) | N | 결과를 만든 처리 경로 |
| `attempt_id` | `AttemptId` | N | 처리 이력(3.8) |
| `converted` | `boolean` | N | 구형 형식 변환을 거쳤으면 `true` |
| `override_id` | `OverrideId` | N | 사용자 수정(3.11)에서 왔을 때 |
| `confidence` | `number \| null` | Y? | 0–1. 측정하지 않았거나 측정할 수 없으면 `null`. 서로 다른 경로의 값끼리 직접 비교하지 않는다 |

- 형식·경로·공급자 정보는 Agent에게 노출하지 않는다(구조 방안 설계 원칙 6). 도구 결과가 LLM에 전달될 때는 `origin`, `confidence`만 남긴다(6.2).

### 1.5 품질 상태와 완전성

**`QualityStatus`** — 요소·값이 근거로 쓰일 때의 품질. 영역 상태(3.5)에서 파생되며 요소에 복사된다.

| 값 | 뜻 | 근거 사용 |
|---|---|---|
| `accepted` | 해당 속성의 검증을 통과함 | 일반 근거 |
| `degraded` | 대체 경로를 소진하고 최선의 결과를 채택함 | 일반 근거와 같이 판정에 쓰고 신뢰 표시와 원본 영역 이미지를 함께 제공 |
| `unprocessed` | 실패·보류로 확정되지 않았으며 원천 텍스트만 있음 | 원천 텍스트로 검색은 되나 확정 근거로 쓰지 않음 |
| `user_verified` | 사용자가 확인함 | 일반 근거 |

- **추출된 내용은 맞게 읽은 것으로 본다(#77).** `degraded` 근거는 `accepted`·`user_verified`와 같이 근거 요구·목표 판정(7.2·7.3), 인용, 계산·질의 결과의 확정(6.5), 원본 처리 완전성(7.6)에 쓴다. 품질 표시는 읽은 방식을 알리는 것이며 판정을 낮추지 않는다. `unprocessed`만 확정 근거로 쓰지 않는다. 계산·질의 결과의 품질은 입력 중 가장 낮은 것을 따른다(`unprocessed` > `degraded` > `accepted`).
- `QualityStatus`는 검증한 속성에만 적용된다. 요소의 모든 근거 종류가 확정되었다는 뜻이 아니다. 근거 종류별 범위는 `EvidenceCoverage`(3.4)가 나타낸다.

**`Completeness`** — 확인 범위의 완전성. 수집의 근거 종류별 범위(3.4)와 Agent의 세 완전성(7.6)이 같이 쓴다.

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `state` | `complete` \| `partial` \| `unknown` | Y | 구조 방안 7.5의 확정/부분/불명 |
| `reasons` | `CoverageGapReason[]` | Y | `complete`이면 빈 목록 |
| `unconfirmed_ranges` | `CheckedRange[]` | N | 확인하지 못한 범위. 원본 처리 범위는 `SourceRange`, 실행의 구조 범위는 아래 `CheckedRange`를 사용 |

**`CoverageGapReason`** 열거값: `unprocessed`(미처리), `deferred`(보류), `failed`(실패), `degraded_property`(요구 속성이 저하됨), `not_classified`(미판별), `not_published`(기본 게시 전), `attachment_pending`(미처리 첨부), `index_pending`(색인 미반영), `method_incomplete`(확인 방법 미완료), `method_failed`(확인 방법 실패), `capability_missing`(필요한 능력 없음), `limit_exhausted`(실행 한도 소진), `ambiguous_scope`(대상 범위 미확정), `unknown`(알 수 없음, 모르는 값의 대체값).

**`SourceRange`** — 원본의 연속 범위.

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `document_id` | `DocumentId` | Y | |
| `source_unit_ids` | `SourceUnitId[]` | N | 생략 시 문서 전체 |
| `region_ids` | `RegionId[]` | N | 원본 단위 안의 일부 영역 |
| `source_locations` | `SourceLocation[]` | N | 원본 단위·영역보다 좁은 실제 위치(셀·행 묶음·좌표·문자 범위 등). 각 위치는 같은 문서에 속해야 하며 다른 범위 조건과 교집합으로 적용한다 |

**`CheckedRange`**: `SourceRange | ElementRef` (1.2). `ElementRef`는 특정 세대의 요소와 필요하면 `ElementRange`(행·셀·문자 등)를 가리킨다. 원본 단위·영역의 처리 완전성은 `SourceRange`로, 구조화 데이터에서 실제 수행한 확인 범위는 `ElementRef`로 나타낸다. 범위 연산은 같은 스냅샷·대상·조건·단위에서 수행하며 원본 범위와 구조 범위를 비교할 때는 확인된 대응을 사용한다. 대응을 확정할 수 없으면 전체 완료로 처리하지 않는다.

### 1.6 값 표현

표 셀, 양식 항목, 데이터셋 값, 계산 결과는 모두 `TypedValue`로 값을 나타낸다. 원래 값과 해석한 값을 함께 둔다(구조 방안 5.3).

**`TypedValue`**

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `raw` | `string \| null` | Y? | 원본에 표시된 문자열. 원본 표시가 없으면 `null` |
| `value` | `string \| decimal \| boolean \| null` | Y? | 해석한 값. 해석 실패·빈 값이면 `null` |
| `value_type` | `ValueType` | Y | |
| `unit` | `string` | N | 기준 단위(예: "원", "%", "명"). UCUM을 강제하지 않는다 |
| `scale` | `decimal` | N | 양수 배율(예: 천원 단위면 `1000`). 생략 시 1. 실제 계산값은 `value × scale`이며 따로 저장하지 않는다 |
| `unit_state` | `confirmed` \| `unconfirmed` \| `not_applicable` | N | 단위 확정 여부. `unconfirmed`인 값은 단위에 영향을 받는 확정 계산에 쓰지 않는다(구조 방안 2장). 생략은 `not_applicable`. 단위가 의미 있는 값은 `confirmed` 또는 `unconfirmed`로 기록하고 생략으로 불명확한 단위를 숨기지 않는다 |
| `unit_source` | `{ scope: cell \| row_header \| column_header \| axis \| caption \| note \| section \| document, element_ref?: ElementRef, provenance: Provenance }` | N | 단위·배율의 출처와 적용 범위. 좁은 범위의 명시가 넓은 범위보다 우선한다 |
| `formula` | `string` | N | 원본 수식 |
| `formula_value_state` | `cached` \| `recalculated` \| `not_calculated` | N | 수식이 있을 때 값의 상태. `cached`는 원본(Excel)이 저장한 수식 결과이며 재계산 수단이 없으므로 값으로 쓰되, 그 값을 쓴 질의 결과에 `formula_cached` 정보 경고(6.5)로 표시한다. `not_calculated`(저장된 결과 없음)는 값이 없으며 확정 값으로 쓰지 않는다(구조 방안 5.3) |
| `display_format` | `string` | N | 원본 표시 형식(예: `#,##0`, `0.0%`) |
| `normalized_text` | `string` | N | 검색용 정규화 문자열 |

**`ValueType`** 열거값: `text`, `integer`, `decimal`, `percent`, `currency`, `date`, `datetime`, `time`, `duration`, `boolean`, `empty`(빈 값), `error`(원본 오류값, 예: `#DIV/0!`), `unknown`(원본 표시는 있으나 해석 실패).

- `percent`의 `value`는 기존 XLSX 처리(`percent_fraction`)와 같이 비율이다(12.5% → `0.125`). 화면 표시는 `display_format`을 따른다. 머리글에 "(%)"로만 단위가 표기된 수치도 `percent`의 비율 표현으로 정규화한다(표시값 12.5 → `0.125`). 퍼센트 값을 이미 비율로 해석했으면 `scale`은 생략하거나 `1`이며 다시 100으로 나누지 않는다. 기존 `decimal`과 `%` 단위로 저장한 값은 이전 시 비율로 한 번만 변환한다.
- 배율은 수집 때 `scale`에만 기록하고 `value`에 미리 곱하지 않는다. 질의·계산은 `value × scale`로 한 번만 적용한다. 표 데이터셋은 저장값을 적힌 그대로 두고 질의 뷰가 확정 단위의 배율을 한 번 곱해 기준 단위로 보인다(6.5).
- **표 데이터셋의 단위 확정:** 코드가 `confirmed`로 두는 단위는 수치를 직접 가리키는 것뿐이다. 셀 자체의 단위(`1,200원`, `12.5%`)와, 열의 가장 아래 머리글 행에서 그 열만 덮는 칸에 적힌 단위(`금액(천원)`)다. 상위 머리글(`매출액(억원)` 아래의 `비중` 열), 행 이름, 캡션·주석(`단위: 천원`), 단위 열에 적힌 단위는 그것이 덮는 것처럼 보이는 수치 중 일부에만 해당할 수 있으므로 확정하지 않는다. 그 수치는 `unconfirmed`로 두고 원문은 근거로 남기며, 질문에 필요할 때 모델이 질의 결과의 문맥(6.5 `row_headers`·`table_context`)으로 판단한다. 행 이름의 단위는 표 모양(교차표) 판정에만 쓴다. 따라서 표 데이터셋에서는 `unit_source`의 범위 우선 규칙으로 상위 머리글·행 이름·캡션·주석의 단위를 수치의 확정 단위로 끌어오지 않는다.

### 1.7 행위자와 앞단 전달 정보

구조 방안 1.2·1.3에 따라 앞단이 요청마다 사용자 식별 정보·역할·허용 범위·정책을 전달한다. 이 시스템은 값의 진위를 판단하지 않고 적용만 한다. 문서 접근 판정은 4.9에서 정한다.

**`Actor`** — 요청이나 작업을 수행한 주체. 요청자, 문서 소유자, 승인자, 수정자는 모두 이 타입으로 기록하되 서로 다른 필드에 둔다.

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `actor_type` | `user` \| `system` | Y | 자동 수집·정책 변경 재처리 등은 `system` |
| `user_id` | `UserId` | N | `user`일 때 필수 |
| `role` | `Role` | N | `user`일 때 필수. 기록 시점의 역할 |
| `system_component` | `string` | N | `system`일 때 필수(예: `scheduler`, `policy_change`, `migration`) |

**`Role`** 열거값: `admin`(Admin), `manager`(팀장), `user`(User). 모르는 값은 `INVALID_REQUEST`로 거부한다.

**`Permission`** 열거값 — 이 시스템이 기능 허용을 판정하는 단위. 코드는 역할이 아니라 권한으로 판정한다(구조 방안 1.3).

| 값 | 허용하는 기능 |
|---|---|
| `document_upload` | 문서 업로드 |
| `document_search` | 질문·검색·근거 열람 |
| `document_approval` | 승인 대상 문서의 판별 결과·원본 열람, 승인·거부(3.13) |
| `other_document_access` | 다른 사용자가 올린 일반·보안 문서를 검색·근거 열람(승인·게시 조건은 별도, 4.9 판정 4). 승인 검토(`document_approval`)와 다른 기능이다 |
| `other_document_download` | 다른 사용자가 올린 개별 원본 파일 자체의 열람·다운로드(4.9). 검색·근거 열람 및 승인 상태와 구분한다 |

**역할별 권한** — 현재는 앞단이 전달한 역할에서 권한을 정한다. Admin과 팀장의 차이인 계정 관리는 앞단이 맡으므로 이 시스템 안에서는 같다(구조 방안 1.3).

| `Role` | 권한 |
|---|---|
| `admin` | `document_upload`, `document_search`, `document_approval`, `other_document_access`, `other_document_download` |
| `manager` | `document_upload`, `document_search`, `document_approval`, `other_document_access`, `other_document_download` |
| `user` | `document_upload`, `document_search` |

- 이 표는 요구사항 표(구조 방안 1.3)의 업로드·검색·승인·다른 사용자 문서 검색·근거 열람·다른 사용자 원본 열람·다운로드를 담는다. 변경 기능의 권한은 이 표에 두지 않는다(4.9 변경 요청).
- 이 표는 `access` 모듈(11.1)의 권한 판정 하나에서만 쓴다. 향후 앞단이 세부 권한을 부여·회수하게 되면 이 판정의 입력만 바뀌고 기능별 판정 규칙은 바뀌지 않는다(13.3).
- 업로드·검색·승인 요청의 행위자는 `actor_type = user`다. `system` 행위자는 요청 경계를 거치지 않는 내부 작업(정책·모델 변경 재처리 등)을 기록할 때 쓴다.

**`AccessScope`** — 앞단이 정한 요청의 허용 범위. 세 조건은 AND로 결합한다. 목록 필드를 생략하면 그 조건으로 제한하지 않는다는 뜻이다. 셋 다 생략할 수 없다.

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `collection_ids` | `CollectionId[]` | N | 허용 컬렉션 |
| `document_ids` | `DocumentId[]` | N | 허용 문서 |
| `access_tags` | `string[]` | N | 허용 접근 태그. 문서의 태그 중 하나 이상과 일치하면 허용 |
| `scope_version` | `string` | Y | 앞단이 부여한 범위 식별 정보. 캐시 키와 재검증에 쓴다 |

**`DataPolicy`** — 요청·문서별 데이터 정책.

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `external_transfer` | `allowed` \| `denied` | Y | 외부 공급자 모델로 내용을 보낼 수 있는지 |
| `policy_version` | `string` | Y | 캐시 키와 처리 이력 기록용 |

- 문서별 `DataPolicy`는 업로드 때 정해 문서에 저장한다(2.4). 값은 업로드 요청의 `context.data_policy`, 운영자 기본 정책, 사용자가 업로드에서 지정한 `document_policy.external_transfer`(10.2, `denied`로 강화만 가능)를 결합한 것이다. 정책끼리 결합할 때는 더 제한적인 쪽을 적용한다: 하나라도 `denied`면 `denied`다. 요청별 정책과 문서별 정책, 하위 문서와 상위 문서의 정책, 한 번의 모델 호출에 함께 보내는 여러 문서의 정책에 모두 이 규칙을 쓴다. 원문만이 아니라 문서에서 만든 요약·근거 발췌·구조화 결과·계산 결과·관계·과거 답변도 원본 문서들(`EvidenceRef.document_ids`, 1.2)의 정책을 따른다. `model_gateway`(11.1)는 호출 입력에 실린 내용의 원본 문서 목록으로 정책을 결합하며, 재순위·의미 판단·보안 판별·답변 생성·대화 문맥 전달이 모두 이 한 곳을 거친다. 호출 경로마다 따로 구현하지 않는다.
- 보안 분류(3.13)는 `external_transfer`를 바꾸지 않는다. 역할과 무관하게 우회하지 않는다.

**`RequestContext`** — 앞단이 요청마다 전달하는 값의 묶음. 전달 방식은 10.1에서 정한다.

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `actor` | `Actor` | Y | 요청자의 사용자 식별 정보와 역할. `actor_type = user`여야 한다 |
| `access_scope` | `AccessScope` | Y | |
| `data_policy` | `DataPolicy` | Y | 요청별 정책 |

**`access_fingerprint`** — `actor.user_id`, `actor.role`, 실제 `access_scope`의 조건과 `scope_version`, 실제 `data_policy`의 값과 `policy_version`의 정규화 해시(`sha256:<hex>`). 도구·검색 결과 캐시의 키에 넣으며, 값이 다른 요청끼리 캐시를 공유하지 않는다(구조 방안 2.3).

### 1.8 오류

모든 계약의 실패는 `Error`로 표현한다. 예외 메시지 문자열로 분기하지 않는다.

**`Error`**

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `code` | `string` | Y | 등록된 오류 코드(아래 표) |
| `category` | `ErrorCategory` | Y | |
| `message` | `string` | Y | 사람이 읽는 설명. 원문·비밀값을 넣지 않는다 |
| `retryable` | `boolean` | Y | 같은 입력으로 다시 시도해 성공할 수 있는지 |
| `retry_after_ms` | `integer` | N | 재시도 권장 대기 시간 |
| `details` | `map<string, string \| integer \| boolean>` | N | 진단용 구조화 정보 |

**`ErrorCategory`** 열거값

| 값 | 뜻 | 기본 `retryable` |
|---|---|---|
| `invalid_request` | 입력이 계약을 위반함 | false |
| `not_found` | 대상이 없거나 접근 판정(4.9)을 통과하지 못함. 둘을 구분하지 않는다 | false |
| `unsupported` | 대상이나 능력이 지원되지 않음 | false |
| `conflict` | 전제 조건 불일치(예: 기대 세대가 현재 세대와 다름) | false |
| `policy_denied` | 데이터 정책이나 기능 권한이 처리를 막음 | false |
| `limit_exceeded` | 크기·시간·실행 한도 초과 | false |
| `unavailable` | 저장소·공급자 일시 장애 | true |
| `timeout` | 처리 시간 초과 | true |
| `internal` | 예상하지 못한 내부 오류 | false |

오류 코드는 기존 `IndexerError`의 대문자 `UPPER_SNAKE_CASE` 체계를 유지한다. 기존 코드 중 의미가 같은 것은 그대로 쓰고(예: `DOCUMENT_NOT_FOUND`, `JOB_NOT_FOUND`, `ENCRYPTED_FILE`, `UPLOAD_LIMIT`, `INVALID_FORMAT`, `QUERY_TOO_LONG`, `LLM_UNAVAILABLE`), 범주는 코드마다 하나로 고정한다. 계약별 코드는 해당 장에 둔다.

| 공통 오류 코드 | 범주 | 뜻 |
|---|---|---|
| `INVALID_REQUEST` | `invalid_request` | 필드 값이 계약을 위반함(기존 코드 유지) |
| `UNSUPPORTED_CONTRACT_VERSION` | `invalid_request` | 지원하지 않는 계약 major 버전 |
| `DOCUMENT_NOT_FOUND`, `RESOURCE_NOT_FOUND` | `not_found` | 대상 없음. 접근 판정(4.9)을 통과하지 못한 대상도 같은 코드·메시지를 쓴다(존재 여부를 드러내지 않음, 구조 방안 5.4) |
| `EVIDENCE_NOT_FOUND` | `not_found` | 근거 데이터가 없거나, 보존·삭제 정책으로 사라졌거나, 접근 판정(4.9)을 통과하지 못함(기존 코드 유지). 응답에서는 세 경우를 구분하지 않고 `details`에 사유를 넣지 않는다. 사유는 실행 기록에만 남긴다 |
| `SNAPSHOT_EXPIRED` | `conflict` | 스냅샷의 보존 기간이 끝남 |
| `GENERATION_MISMATCH` | `conflict` | 기대 세대와 현재 세대가 다름 |
| `CAPABILITY_UNAVAILABLE` | `unsupported` | 요청한 능력이 대상에 없음 |
| `EXTERNAL_PROCESSING_DISABLED` | `policy_denied` | 외부 전송 금지로 처리 불가(기존 코드 유지) |
| `PERMISSION_DENIED` | `policy_denied` | 요청자의 권한(1.7)에 해당 기능이 없음. 특정 문서에 대한 접근 판정 실패에는 쓰지 않고 `DOCUMENT_NOT_FOUND`를 쓴다 |
| `SIZE_LIMIT_EXCEEDED` | `limit_exceeded` | 크기 상한 초과. 업로드는 기존 `UPLOAD_LIMIT` 유지 |
| `EXECUTION_LIMIT_EXHAUSTED` | `limit_exceeded` | Agent 실행 한도 소진 |
| `DEPENDENCY_UNAVAILABLE` | `unavailable` | 저장소·공급자 장애. 기존 세부 코드(`VECTOR_DB_UNAVAILABLE`, `SEARCH_PROVIDER_UNAVAILABLE` 등)는 유지하고 범주만 부여 |
| `DEADLINE_EXCEEDED` | `timeout` | 시간 초과 |
| `INTERNAL_ERROR` | `internal` | 예상하지 못한 내부 오류 |

- 기존 `IndexerError(code, message, status, retryable)`는 이 타입의 구현으로 확장한다. `status`(HTTP 상태)는 외부 인터페이스에서 범주로 결정한다(10.5).

### 1.9 목록과 페이지

**`Continuation`** — 이어 받을 결과가 있는지를 나타낸다. 이어 받기가 있는 모든 응답은 이 타입을 쓴다.

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `has_more` | `boolean` | Y | |
| `next_cursor` | `string \| null` | Y? | 다음 범위 커서. 마지막이면 `null` |

**`Page<T>`** — 결과가 여러 개인 응답.

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `items` | `T[]` | Y | |
| `continuation` | `Continuation` | Y | |
| `total_count` | `integer \| null` | Y? | 전체 개수. 모르면 `null`. 순위 검색에서는 항상 `null` |

- 커서는 발급한 요청의 스냅샷과 조건에 묶인다. 다른 스냅샷·조건으로 쓰면 `CURSOR_INVALID`(6.9)다.
- 실행 중 접근 대상이 축소되면 이전 커서의 건수·순서·완료 상태를 그대로 사용하지 않는다. 남은 유효 범위에 대해 안전하게 이어 받을 수 없는 커서는 내부적으로 무효화하고 필요한 확인을 재시작한다(7.4·7.6). 제외 사유나 문서 존재는 외부에 반환하지 않는다.
- `total_count`와 모든 건수는 접근 판정(4.9)을 통과한 대상만 센다. 제외된 대상의 수를 따로 돌려주지 않는다.

### 1.10 모델 등록과 참조

구조 방안 11.1의 모델 등록을 정한다. 수집·검색·Agent·보안 판별의 모든 모델 호출은 등록 모델을 `model_gateway`(11.1 모듈)로 호출한다. 등록 정보는 설정 계층(구조 방안 3.8)의 운영자 설정이다. 설정 API의 접근은 기존 설정 접근 확인을 유지한다(10.1).

**`ModelProvider`** — 공급자 연결.

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `provider_id` | `ProviderId` | Y | |
| `provider_kind` | `string` | Y | 등록된 공급자 어댑터 이름(예: `openai_compatible`, `upstage`, `paddle_vl`, `cohere`). 어댑터가 없는 값은 등록할 수 없다 |
| `display_name` | `string` | Y | |
| `base_url` | `uri` | Y | |
| `credential_ref` | `string \| null` | Y? | 비밀 저장소의 인증 정보 참조. 인증이 없으면 `null`. 인증 정보 자체는 이 타입·API 응답·처리 이력·로그 어디에도 넣지 않는다 |
| `data_location` | `external` \| `local` | Y | `external`이면 `external_transfer = denied`인 내용을 보낼 수 없다 |
| `enabled` | `boolean` | Y | |
| `connection_version` | `integer` | Y | 연결 설정이 바뀔 때마다 1 증가 |
| `updated_at` | `timestamp` | Y | |

**연결과 모델:** 등록 모델은 언제나 그 연결의 어댑터가 제공할 수 있어야 한다(모델 유형, `settings` 키와 값 형식, 선언 범위 안의 `capabilities`). 등록과 연결 설정 변경(`provider_kind` 변경 포함)에 같은 검사를 적용한다. 등록 모델 중 하나라도 통과하지 못하는 연결 변경은 그 `model_id`들을 알려 거부하며(`MODEL_TYPE_MISMATCH` 또는 `INVALID_REQUEST`), 새로 받은 인증 정보를 포함해 아무것도 바꾸지 않는다. 연결이 바뀌면 `capabilities`는 어댑터 선언으로 다시 정한다.

**`ModelType`** 열거값: `llm`, `embedding`, `reranker`, `document_parser`, `ocr`, `vlm`.

**`RegisteredModel`** — 등록 모델. 설정이 바뀌면 `model_version`이 증가하고 이전 버전은 이력으로 보존한다.

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `model_id` | `ModelId` | Y | |
| `model_version` | `integer` | Y | 설정 버전. 1부터, 바뀔 때마다 1 증가 |
| `provider_id` | `ProviderId` | Y | |
| `model_type` | `ModelType` | Y | |
| `provider_model_name` | `string` | Y | 공급자가 쓰는 모델 이름 |
| `display_name` | `string` | Y | 선택 화면에 보일 이름 |
| `settings` | `map<string, string \| number \| boolean>` | Y | 비밀이 아닌 모델별 설정(예: 임베딩 `document_model`·`query_model`·`dimension_count`·`max_input_bytes`·`batch_size`, LLM `context_tokens`, 문서 분석·OCR 모델 `mode`·`options`). 허용 키는 어댑터가 정한다 |
| `capabilities` | `ModelCapability[]` | Y | 어댑터 선언과 연결 검증으로 확인한 능력 |
| `enabled` | `boolean` | Y | |
| `availability` | `ModelAvailability` | Y | |
| `settings_hash` | `string` | Y | `provider_kind`·`base_url`·`provider_model_name`·`settings`의 정규화 해시. 비밀값을 포함하지 않는다 |

**`ModelCapability`** 열거값: `text_generation`, `structured_output`, `image_input`, `document_embedding`, `query_embedding`, `reranking`, `layout_analysis`, `table_recognition`, `text_recognition`, `chart_recognition`, `diagram_recognition`, `formula_recognition`, `image_description`.

**`ModelAvailability`**: `{ state: ready | disabled | misconfigured, checked_at: timestamp | null, error?: Error }`. `disabled`는 모델 또는 연결의 `enabled = false`, `misconfigured`는 연결 검증 실패·인증 정보 누락·어댑터 미등록이다. 일시적인 공급자 장애는 이 값이 아니라 호출 오류(`DEPENDENCY_UNAVAILABLE`)와 차단기로 다룬다(3.10과 같은 원칙).

**`ModelRef`**: `{ model_id: ModelId, model_version: integer }`. 처리 이력처럼 실제 사용한 설정을 가리킬 때는 항상 버전을 포함한다.

**`TaskType`** 열거값 — 모델을 쓰는 작업 유형과 필요한 모델 유형·능력.

| 값 | 쓰는 곳 | `ModelType` | 필요 능력 |
|---|---|---|---|
| `agent_reasoning` | 목표 분석, LLM 보완(8.4) | `llm` | `text_generation`, `structured_output` |
| `answer_generation` | 답변 조립, 주장 검증 | `llm` | `text_generation` |
| `query_rewrite` | 질의 재작성 | `llm` | `text_generation` |
| `security_assessment` | 보안 판별(3.13) | `llm` | `text_generation`, `structured_output` |
| `layout_analysis` | `layout_analysis` 경로(정밀 분석, 사용자가 지정한 문서만. 2.4 `PageOcr.whole_document`) | `document_parser`, `vlm` | `layout_analysis` |
| `ocr` | 이미지 분석(PDF에 그려진 그림·사진 쪽, 이미지 파일, Office·HWP 그림, `high_res_ocr` 경로) | `ocr`, `vlm` | `text_recognition` |
| `table_recognition` | `table_vlm` 경로 | `vlm` | `table_recognition` |
| `chart_recognition` | `chart_vlm` 경로 | `vlm` | `chart_recognition` |
| `diagram_recognition` | `diagram_vlm` 경로 | `vlm` | `diagram_recognition` |
| `formula_recognition` | `formula_extraction` 경로(수식 이미지) | `ocr`, `vlm` | `formula_recognition` |
| `image_description` | `image_description` 경로 | `vlm` | `image_description` |
| `form_recognition` | `form_extraction` 경로(VLM) | `vlm` | `image_input`, `structured_output` |
| `semantic_relation_extraction` | `semantic_relation_extraction` 경로 | `llm` | `text_generation`, `structured_output` |
| `table_structure_inference` | 표 구조 추론(기존 XLSX 구조 분석) | `llm` | `structured_output` |
| `image_review` | 보조 판정 `a`: 구조 판정·글자 교정(3.16) | `vlm` | `image_input`, `structured_output` |
| `text_review` | 보조 판정 `b`와 오탈자 추천(3.16) | `llm` | `text_generation`, `structured_output` |
| `embedding` | 표현 임베딩 | `embedding` | `document_embedding`, `query_embedding` |
| `reranking` | 검색 재순위 | `reranker` | `reranking` |

**`TaskModelDefault`** — 작업 유형별 기본 모델: `{ task_type: TaskType, model_id: ModelId, fallback_model_ids: ModelId[], page_ocr?: PageOcr, updated_by: Actor, updated_at: timestamp }`. 대체 목록은 순서대로 쓴다(구조 방안 3.6 공급자·모델 축). `embedding`은 임베딩 공간이 서로 대체되지 않으므로 대체 목록을 둘 수 없으며, 비어 있지 않은 `fallback_model_ids`는 `INVALID_REQUEST`다. `page_ocr`는 `layout_analysis`에만 둘 수 있는 운영자 기본값이며(2.4 `PageOcr`), 다른 작업 유형에 넣으면 `INVALID_REQUEST`다. 운영자 기본값은 `ocr`·`dpi`만 정한다. 정밀 분석을 쓸지(`whole_document`)는 문서마다 사용자가 정하므로 넣으면 `INVALID_REQUEST`다. `PUT`에서 `page_ocr`를 생략하면 저장된 값을 그대로 두고 `null`이면 지운다. 저장할 때 기본 모델의 어댑터 선언으로 검사한다(2.4).

**정밀 분석과 이미지 분석의 분리:** 쪽을 통째로 읽는 **정밀 분석**(`layout_analysis`)과 이미지 한 장을 읽는 **이미지 분석**(`ocr`)은 다른 작업이다. 정밀 분석은 문서가 복잡하거나 요소가 섞여 있을 때 쓰며 비용이 크므로 사용자가 문서마다 지정한 때만 호출한다(2.4 `PageOcr.whole_document`). 정밀 분석에 지정할 수 있는 모델은 `document_parser`(Upstage Document Parse, PaddleOCR-VL)와 `vlm`, 이미지 분석에 지정할 수 있는 모델은 `ocr`(Upstage OCR API)와 `vlm`이다. `vlm` 하나를 두 작업에 모두 고를 수 있으나 작업마다 읽는 방식(아래)과 지시문(설정 `layout_prompt`·`ocr_prompt`)이 따로다. 같은 연결(예: 같은 Upstage 인증 정보)을 쓸 수는 있으나 모델은 따로 등록하고 따로 검증하며, 작업이 받지 않는 유형의 모델은 고를 수 없다(`MODEL_TYPE_MISMATCH`). 이미지 분석은 이미지 하나를 한 번 호출하고(같은 이미지는 한 번만) 결과를 글자 요소로 바꿔 `figure_reading`으로 이미지에 묶는다. 같은 이미지의 결과 저장·재사용, 호출 임대·차단 토큰, 동시 실행 제한은 문서 분석 쪽 단위와 같은 규칙을 따른다. `ocr` 작업에 쓸 수 있는 모델이 없으면(기본값 미지정 포함, 결정 규칙 2 통과 모델 없음) 정밀 분석으로 대신 읽지 않는다. 그 이미지는 `deferred`(3.5, 규칙 4)인 미처리 빈틈으로 남고, 문서 상태가 그 이유(쓸 수 있는 이미지 분석 모델 없음·외부 전송 거부)와 개수를 보인다. 미처리 범위 재처리(3.12 `scope = unprocessed`)로 나중에 읽을 수 있다.

**`vlm`이 읽는 방식:** 모델은 비전 언어 모델이고 좌표를 정확히 주지 못한다. (1) 이미지 분석(`ocr`)일 때: 이미지 한 장을 보내 글자만 받는다(`ocr_prompt`). 글자가 없으면 빈 읽기이고, 길이 제한으로 잘린 응답은 읽은 결과가 아니다(미완료: 다시 읽거나 실패로 기록). 글자는 이미지 전체 위치에 놓는다. (2) 정밀 분석(`layout_analysis`)일 때: 쪽을 이미지로 렌더링해(`dpi` 적용) 한 쪽씩 보내고(`layout_prompt`), 응답은 JSON `{ elements: [{ category, text, html? }] }`여야 한다. `category`는 `heading`·`paragraph`·`list`·`table`·`figure`·`caption`·`footnote`·`header`·`footer` 중 하나이고 `table`은 `html`이 필요하다. 형식이 틀리거나 `category`가 이 목록에 없으면 그 쪽은 읽지 못한 쪽이다. 글자를 추측해 채우지 않는다. 요소의 위치는 쪽 전체이며 좌표 근거는 없다(`source_text_recall`·근거 표시의 정밀도가 문서 분석 모델(`document_parser`)보다 낮다). 이미지 파일은 그 한 장이 한 쪽이다. 렌더링은 쪽 한 장이 화소 수·바이트 상한을 넘지 않게 해상도를 낮춘다. 한 단위의 호출은 정한 시간 안에 끝나야 한다. 어댑터가 선언하는 `PageOcrSupport`: `forced_ocr`는 없음(쪽을 항상 이미지로 읽으므로 `ocr`은 뜻이 없다), `dpi`는 모든 쪽의 렌더링 해상도다.

**`ModelSelection`**: `map<TaskType, ModelId[]>`. 업로드·재처리·질문 요청에서 사용자가 고른 모델이다. `embedding`만 여러 개를 받고 나머지는 1개다. 업로드 때 받은 값은 문서에 저장한다(2.4). 화면과 API가 받는 작업 유형은 같다.

| 요청 | 받는 `TaskType` |
|---|---|
| 업로드·재처리 | `layout_analysis`, `ocr`, `table_recognition`, `chart_recognition`, `diagram_recognition`, `formula_recognition`, `form_recognition`, `image_description`, `embedding` |
| 질문(7.1) | `agent_reasoning`, `answer_generation`, `query_rewrite`, `reranking`, `embedding` |

- `security_assessment`, `semantic_relation_extraction`, `table_structure_inference`, `image_review`, `text_review`는 사용자가 고르지 않는다. 이들의 모델과 보안 판별의 추가 지침(3.13)은 설정 관리에서 `TaskModelDefault`로 지정한다. 표에 없는 작업 유형을 요청에 넣으면 `INVALID_REQUEST`다.

**모델 결정 규칙** — `model_gateway`가 호출마다 적용한다. 아래 1–4는 하나의 모델을 고르는 규칙이다. 복수 임베딩의 각 공간은 5에 따라 별도로 결정·실행한다.

1. 후보 순서: 요청의 `ModelSelection` → 문서에 저장된 선택 → `TaskModelDefault.model_id` → `fallback_model_ids`. 사용자가 명시한 선택(앞의 둘)이 있으면 그 모델만 후보이며, 대체 모델은 기본 모델에만 적용한다.
2. 후보마다 `enabled`, `availability.state = ready`, 작업 유형의 `ModelType`·필요 능력, 결합한 `DataPolicy`(1.7)와 연결의 `data_location`을 검사해 처음 통과한 모델을 쓴다. 차단기가 열린 모델은 다음 후보로 넘어간다.
3. 명시한 모델이 2를 통과하지 못하면 다른 모델로 바꾸지 않는다. 요청 시점에는 요청을 거부하고(`MODEL_UNAVAILABLE`, `MODEL_TYPE_MISMATCH`, `EXTERNAL_PROCESSING_DISABLED`), 문서에 저장된 선택이 처리 중에 사용 불가가 되면 해당 처리를 4와 같이 보류하며 재처리에서 다시 고를 수 있다.
4. 통과한 모델이 없으면 수집은 영역을 `deferred`(3.5)로 두고, 보안 판별은 3.13의 판별 실행 규칙에 따라 실제 실패와 질문·직접 열람 요청에만 추가된 정책 제한을 구분하며, Agent 호출은 기존 `LLM_*` 오류 규칙(8.7)을 따른다.
5. `embedding`은 기존 동작(업로드의 `embedding_profile_id`, 질문의 `index_version`·`profile_id`)과 같이 업로드와 질문에서 고를 수 있으며 여러 개를 고를 수 있다. 업로드에서 고른 모델마다 같은 검색 표현을 그 모델의 임베딩 공간에 색인한다. 질문은 고른 모델들의 공간으로 스냅샷을 만든다(`ReadSnapshot.embedding_spaces`, 4.4). 고르지 않으면 `TaskModelDefault(embedding)`의 모델 하나다. 호환되지 않는 공간의 벡터를 섞지 않는다. 신규 모델 추가, 복수 모델 검색, 기본 모델 변경, 모델 교체의 구분은 구조 방안 5.1을 따른다. 기본 모델 변경은 `TaskModelDefault`만 바꾸며 기존 공간의 색인을 지우지 않는다.
   - 복수 선택은 대체 후보 목록이 아니다. 명시한 모델마다 2·3의 유형·가용성·정책 검사를 적용하고 요청 시점에 유효한 선택을 확정한다. 검색 실행 중에는 선택된 서로 다른 `embedding_contract`를 4.4·5.5에 따라 각각 호출한다. 정상 결과는 다른 공간 및 BM25 결과와 결합하고, 실제 장애가 난 공간은 채널별 오류와 함께 미완료로 기록한다. 다른 모델 또는 다른 공간으로 자동 대체하지 않는다. 수집 시 각 공간의 준비 상태는 4.2를 따르며 기본 BM25 게시의 원칙은 유지한다.

**`embedding_contract`** — 임베딩 공간의 호환 기준. 공급자 종류, 공급자 모델 이름, 문서·질의 인코더(`document_model`·`query_model`), `dimension_count`, 임베딩 입력 생성·전처리 규칙의 버전을 정규화한 해시(`sha256:<hex>`)다. 실제 모델의 배포·개정 식별 및 벡터 생성에 영향을 주는 설정도 포함한다. 인증 정보·`batch_size` 등 결과를 바꾸지 않는 설정은 넣지 않는다. 접속 주소·연결 버전 변경이 같은 실제 모델과 전처리를 유지한다고 확인되는 경우에만 같은 공간으로 취급하며, 모델 배포가 달라졌는지 확인할 수 없으면 기존 공간과 호환된다고 가정하지 않는다. 입력을 자르거나 변환하는 `max_input_bytes` 등의 조건은 실제 벡터 입력에 영향을 주면 호환 기준에 포함한다. 등록 모델 ID가 같아도 이 값이 다르면 다른 공간이며 새 색인이 필요하고, ID가 달라도 이 값이 같으면 같은 공간이다. 등록 모델의 설정을 바꿔 이 값이 달라지는 것은 모델 교체이며, 새 공간의 색인을 병행 구축해 평가한 뒤 전환하고 전환 전까지 그 모델의 질문은 기존 공간의 색인과 그 공간의 실제 질의 인코더 설정을 함께 쓴다(구조 방안 4.4 "모델 교체"). 새 공간의 게시와 질의 인코더 선택을 함께 전환한다. 등록 모델의 최신 설정을 읽어 이전 공간에 질의하지 않는다.

**`ModelUsage`** — 처리 이력·보안 판별·실행 기록에 남기는 실제 사용 정보.

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `model` | `ModelRef` | Y | |
| `provider_id` | `ProviderId` | Y | |
| `connection_version` | `integer` | Y | |
| `provider_model_name` | `string` | Y | |
| `settings_hash` | `string` | Y | |
| `selected_by` | `request` \| `document` \| `task_default` \| `fallback` | Y | 결정 규칙의 어느 단계에서 골랐는지 |

- 모델이나 연결을 지우는 요청은 `TaskModelDefault`, 처리 이력, 활성·보존 중인 게시 목록이 참조하면 `MODEL_IN_USE`로 거부한다. 이때는 `enabled = false`로 사용을 중지한다.
- 설정을 바꿔 `model_version`이 오르면 이전 버전으로 만든 결과는 처리 이력의 `ModelUsage`로 찾아 필요한 영역만 다시 처리할 수 있다(구조 방안 3.8).
- 모델 설정 버전과 실제 공급자 연결 버전을 참조 가능하게 보존한다. 임베딩 공간의 문서·질의 인코더 참조에는 필요한 연결 버전을 함께 고정한다(4.2·4.4). 인증 정보 자체는 비밀 저장소의 현재 허용된 인증 정보를 사용하며 이전 비밀값을 보존할 필요는 없다. 갱신된 연결 또는 인증 정보로 같은 실제 모델·전처리·정책을 유지한다고 확인되면 사용할 수 있다. 비활성화 또는 정책 금지를 우회하지 않으며, 기존 인코더·배포가 더는 호출 불가능하면 해당 공간의 실제 검색 장애로 기록한다. 전환 전에 기존 및 신규 공간의 호출 가능성을 검증한다.

| 오류 코드 | 범주 | 뜻 |
|---|---|---|
| `MODEL_NOT_FOUND`, `PROVIDER_NOT_FOUND` | `not_found` | 등록되지 않은 모델·연결 |
| `MODEL_TYPE_MISMATCH` | `invalid_request` | 작업 유형에 맞지 않는 모델 유형·능력 |
| `MODEL_UNAVAILABLE` | `unsupported` | `enabled = false` 또는 `availability.state ≠ ready`, 또는 호출한 공급자가 연결·모델 설정을 이유로 거부(인증 실패, 없는 모델 등)하거나 응답 내용이 약속한 형식이 아닌 경우 |
| `MODEL_IN_USE` | `conflict` | 참조가 남은 모델·연결의 삭제 |
| `PROVIDER_VALIDATION_FAILED` | `invalid_request` | 연결 검증 실패(인증 정보 내용은 메시지에 넣지 않음) |

---

## 2. 문서 모델 계약

구조 방안 2장의 문서 모델을 정한다. 모든 요소는 공통 골격(`Element`)을 가지고, 유형 고유 정보는 유형별 확장(`extension`)에 둔다.

### 2.1 논리 데이터 모델

```
Collection 1─N Document 1─N (Generation)       (문서는 컬렉션 하나에 속함)
Document 1─N SecurityAssessment 1─N SecurityDecision   (수집 계약 3.13)
Document 1─N SourceUnit 1─N Region            (수집 계약 3장)
Document@Generation 1─N Element               (section · text · table · figure · chart · diagram · form · formula · dataset)
  Element ─ parent ─> Element(section)
  Element ─ region_ids ─> Region
  table.extension 1─N Cell, AxisNode, SumCheck
  table.extension(representation = dataset) 1─1 TableDataset 1─N DatasetColumnInfo, 1─2 DatasetFile(cells · records)
  diagram.extension 1─N DiagramNode, DiagramEdge, DiagramGroup
  form.extension 1─N FormField
Document@Generation ─ DatasetGeneration         (그 세대 표 데이터셋 기록의 완료 요약)
Relation: (ElementRef | DocumentId) ─> (ElementRef | DocumentId)
Document@Generation 1─1 DocumentOverview (능력 정보 포함)
Document ─ parent_document_id ─> Document      (하위 문서)
Document ─ Relation(revises) ─> Document       (개정 관계)
```

- 문서 개정본은 별도 `Document`이고 `revises` 관계로 연결한다. 처리 세대(`Generation`)는 같은 원본을 다시 인식·구성한 버전이다. 둘을 섞지 않는다(구조 방안 2.4).
- `Cell`, `AxisNode`, `DiagramNode` 등 확장 안의 하위 객체는 독립 요소가 아니다. `ElementRef.range`(1.2)로 가리킨다. 단, 도식 노드·간선·양식 항목은 관계의 끝점이 될 수 있도록 확장 안에서 `ElementId` 형식의 식별자를 가진다.

### 2.2 문서 모델 버전

**`ModelVersion`**

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `core` | `string` | Y | 공통 골격 버전(유의적 버전) |
| `extensions` | `map<ElementType, string>` | Y | 유형별 확장 버전. 해당 문서에 없는 유형은 생략 |

- 문서 세대마다 `ModelVersion`을 기록한다. 버전이 다른 세대가 공존할 수 있으며, 검색·도구는 공통 골격만으로 동작해야 한다(구조 방안 2.1).
- 수신자가 모르는 확장 버전은 확장을 해석하지 않고 공통 골격만 사용한다. 이때 해당 요소의 능력(3.10)은 `unsupported`로 계산한다.

### 2.3 요소 유형

**`ElementType`** 열거값. 모르는 값은 공통 골격만 해석한다.

| 값 | 내용 | 확장 타입 |
|---|---|---|
| `section` | 문서 구조의 절 | `SectionExtension` |
| `text` | 본문·목록·캡션 등 글 블록 | 없음(공통 골격의 `text`, `text_role`) |
| `table` | 표 | `TableExtension` |
| `figure` | 사진·장식·텍스트 이미지 등 그림 | `FigureExtension` |
| `chart` | 차트 | `ChartExtension` |
| `diagram` | 도식 | `DiagramExtension` |
| `form` | 양식 | `FormExtension` |
| `formula` | 수식 | `FormulaExtension` |
| `dataset` | 데이터셋 진입 요소(열 구성·요약). 현재 수집은 만들지 않는다. 표 데이터셋은 `table` 요소(`representation = dataset`)가 가리킨다(2.5.8) | `DatasetExtension` |

**`TextRole`** 열거값(`element_type = text`일 때): `body`, `list_item`, `caption`, `footnote`, `endnote`, `header`, `footer`, `page_number`, `table_of_contents`, `code`, `marking`(등급 표시·서명·직인), `tracked_change`, `comment`, `other`.

### 2.4 문서

**`Document`**

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `document_id` | `DocumentId` | Y | |
| `collection_id` | `CollectionId` | Y | 소속 컬렉션 하나(컬렉션 1:N 문서). 하위 문서는 상위 문서와 같다 |
| `tags` | `string[]` | Y | 일반 문서 태그. 각 1–64자, 앞뒤 공백 제거·NFC 정규화, 중복 없음. 없으면 빈 목록. 사용자가 요청한 범위의 필터로만 쓰며 접근 권한을 주거나 빼지 않는다 |
| `title` | `string \| null` | Y? | 원본 메타데이터나 첫 제목에서 얻은 제목 |
| `file` | `SourceFile` | Y | |
| `format` | `DocumentFormat` | Y | |
| `parent` | `{ document_id: DocumentId, attachment_path: string[] }` | N | 하위 문서일 때 상위 문서와 포함 위치 |
| `category_segments` | `CategorySegment[]` | Y? | 사전 범주(3.3). 판단 전이면 `null`, 범주를 두지 않기로 했으면 빈 목록 |
| `validity` | `Validity` | Y | 유효 상태. 열거값: `effective`, `superseded`, `scheduled`, `unknown` |
| `effective_date` | `date \| null` | Y? | 시행일 |
| `language` | `string \| null` | Y? | 주 언어(BCP 47, 예: `ko`). 그 세대의 개요 생성 호출이 본문에서 판단해 알려 준 값이며, 확장자·일부 문자·키워드로 정하지 않는다. 알려 주지 않았거나 코드가 아니면 `null`이다. 세대를 게시할 때 그 세대의 값으로 바뀐다 |
| `access_tags` | `string[]` | Y | 앞단이 부여한 접근 태그. 하위 문서는 상위에서 상속 |
| `data_policy` | `DataPolicy` (1.7) | Y | 문서별 정책. 하위 문서는 상위 정책과 결합한 값(1.7)이며 상위보다 완화될 수 없다 |
| `owner` | `Actor` (1.7) | Y | 문서 소유자 = 업로드한 사용자와 업로드 당시 역할. 하위 문서는 상위와 같다. 바뀌지 않는다. 모든 문서에 있으며, 업로더가 없는 업로드는 `INVALID_REQUEST`다. 시스템 행위자나 임의 사용자로 대신하지 않는다 |
| `security` | `DocumentSecurityState` (3.13) | Y | 현재 보안 분류·판별·승인 상태 |
| `model_selection` | `ModelSelection` (1.10) | N | 업로드 때 사용자가 고른 모델. 재처리 요청의 선택이 이보다 우선한다 |
| `source_reading` | `SourceReading` | N | 텍스트 원본(`txt`·`md`·`csv`·`tsv`)을 어떻게 읽을지 사용자가 **지정한** 값. 없으면 파일에서 판별한 값으로 읽는다. 아래 "`SourceReading`" |
| `page_ocr` | `PageOcr` | N | 쪽 문서(`pdf`·`png`·`jpeg`)를 어떻게 읽을지 사용자가 **지정한** 값(정밀 분석을 쓸지, 쓰면 OCR 옵션). 없으면 운영자 기본값은 `whole_document`를 정하지 못하므로(`ocr`·`dpi`만) 지정이 없으면 정밀 분석을 쓰지 않는다. 아래 "`PageOcr`" |
| `refinement` | `RefinementSelection` | N | 이 문서에 요청한 보조 판정 단계(3.16) |
| `created_at` | `timestamp` | Y | 업로드 시각 |
| `retention` | `{ retention_expires_at: timestamp \| null, legal_hold: boolean }` | Y | 보존 정책(4.6) |
| `conversation_id` | `ConversationId` | N | 대화 중 올린 임시 문서일 때. 대화가 끝나면 삭제하거나 영구 문서로 전환한다(구조 방안 4.4) |

**`SourceReading`** — 텍스트 원본을 읽는 방식의 지정값. 모든 필드가 선택이며, 빠진 필드는 파일에서 판별한다.

| 필드 | 타입 | 설명 |
|---|---|---|
| `text_encoding` | `string` | 인코딩 이름(`utf-8`, `utf-16-le`, `utf-16-be`, `cp949`·`euc-kr` 등 별칭 허용). `txt`·`md`·`csv`·`tsv` |
| `delimiter` | `"," \| "\t" \| ";" \| "\|"` | 구분자. `csv`·`tsv`만 |
| `header` | `first_row` \| `none` | 첫 행이 열 이름인지. `csv`·`tsv`만. `first_row`일 때만 첫 행을 헤더로 표시하고, 지정이 없으면 값만 보고 헤더를 추정하지 않는다(첫 행은 데이터다) |

- **지정값과 적용값:** `Document.source_reading`은 사용자가 말한 값이다. 실제로 **적용한** 값과 그 근거(`declared`·`signature`·`ascii`·`valid_utf8`·`ks_x_1001`·`extension`·`structure`·`not_declared`)는 처리 세대의 `extract` 결과 `source_reading`에 `{ text_encoding, delimiter, header }` 각각 `{ value, basis }`로 남는다. `declared`는 "사용자가 지정한 값을 적용했다"는 뜻이며 그 값이 객관적으로 옳다는 뜻이 아니다.
- **우선순위:** 지정값이 자동 판별보다 앞선다. 다만 지정한 인코딩이 파일의 BOM과 다르거나 파일 전체를 해독할 수 없으면 대체 판별 없이 오류(`INVALID_FORMAT`)다. 자동 판별 값은 라이브러리의 점수만으로 정하지 않고 바이트가 뒷받침할 때만 받는다(CP949는 파일 전체가 KS X 1001 영역일 때). BOM 없는 UTF-16, 지원하지 않는 인코딩(GB18030·CP932 등)과 후보가 여럿인 짧은 텍스트는 판별하지 않고 지정을 요청한다.
- **같은 설정을 쓰는 곳:** 업로드 검증, 보안 판별, 추출, 대용량 스트림 적재는 모두 같은 유효 설정(`payload.source_reading` 또는 `Document.source_reading`)으로 원본을 읽는다.
- **재처리:** `ReprocessRequest.source_reading`(`SourceReadingChange`)은 필드를 생략하면 기존 지정을 유지하고 `"auto"`면 지정을 취소해 자동 판별로 돌아간다. 요청 시점에 합성해 작업 `payload.source_reading`에 싣고, 문서의 지정값은 그 재처리가 **게시된 때** 바뀐다. 재처리가 실패하면 기존 게시 세대와 지정값이 그대로 남는다.
- **보안 판별 재사용:** 읽는 방식을 바꿔 판별에 보내는 내용이 달라지면 다른 내용이며, 3.13의 재사용 규칙(`target.input_hash`)을 그대로 적용한다.

**`PageOcr`** — 쪽 문서를 어떻게 읽을지의 지정값. 모든 필드가 선택이며, 빠진 필드는 다음 순서로 정한다.

| 필드 | 타입 | 설명 |
|---|---|---|
| `whole_document` | `boolean` | `true`: 정밀 분석(`layout_analysis`)으로 모든 쪽을 읽는다. 복잡하거나 요소가 섞인 문서용이며 비용이 크다(화면은 지정할 때 경고한다). 기본 `false` |
| `ocr` | `auto` \| `force` | `whole_document`일 때만 뜻이 있다. `auto`(기본): 스캔으로 판정한 쪽(쪽 전체가 사진인 쪽)만 강제 OCR로 읽고 나머지는 문서 분석 모델이 원본 텍스트 계층과 함께 읽는다. `force`: 모든 쪽을 강제 OCR로 보낸다. 어휘는 `auto\|force` 하나다(`automatic`은 쓰지 않는다, 12.2) |
| `dpi` | `integer` | `whole_document`일 때만 뜻이 있다. 정밀 분석 모델이 쪽을 렌더링하는 해상도. `pdf`만. 모델(어댑터)이 선언한 범위(Upstage 50–600) 안이어야 한다 |

- **기본 읽기(`whole_document = false`):** 정밀 분석을 부르지 않는다. 쪽이 실제로 그리는 그림 중 원본에서 꺼낼 수 없는 것(Form XObject·타일 패턴·주석 모양을 거쳐 그린 그림, 인라인 이미지, 위치를 알 수 없는 그림, 사진을 꺼낼 수 없는 스캔 쪽. 리소스에만 있고 그리지 않는 것은 그림이 아니다)이 있는 쪽은 그 쪽에 다른 글자나 그림이 있어도 읽지 않은 범위(`deferred`)로 남고, 문서 상태가 그런 쪽의 수(`reading.unplaced_pages`)를 보인다(정밀 분석이 쪽을 렌더링해 읽을 수 있다). 글자로 저장된 쪽의 글자와 구조는 원본에서 직접 읽고(텍스트 계층), 그림으로 된 부분은 이미지 분석(`ocr` 작업)이 이미지 한 장씩 읽는다. 이미지 파일(`png`·`jpeg`)은 파일 한 장을 이미지 분석으로 읽는다. PDF에서 이미지 분석이 읽는 것은 (1) 글자가 저장된 쪽 안에 그려진 그림과 (2) 쪽 전체가 사진인 쪽(스캔 쪽: 글자가 문자 데이터로 저장되지 않고 쪽이 사진 한 장인 쪽)의 사진이다. 스캔 쪽은 제목·표 같은 구조 없이 글자만 읽힌다. 회전된 쪽의 그림은 위치를 몰라 읽지 않는다(미처리). 쪽 위에 보이지 않게 얹힌 OCR 글자층은 어느 그림의 어느 부분을 읽은 것인지 원본이 알려 주지 않는다. 호출이 성공했다는 사실도, 같은 글자가 새 결과에 들어 있다는 사실도 그 글자층이 대체됐다는 근거가 아니다. 쪽이 그리는 그림이 한 장이고 그 그림이 쪽을 덮으며(스캔 판정과 같은 비율) 이미지 분석이 그것을 읽었을 때만, 읽은 결과의 **한 줄 전체**와 같은 글자층 줄을 한 줄당 한 번 지운다(이중 색인 방지). 그 밖에는 모두 둔다: 더 긴 값의 일부(`100`과 `1000`), 다르게 읽은 줄, 의미를 바꿀 수 있는 문자 차이(`10²`와 `102`, `①`과 `1`: 같음은 유니코드 정준 조합·연결 하이픈·연속 공백 차이까지만 인정하고 호환 정규화는 쓰지 않는다), 띄어쓰기가 다른 줄, 그림이 둘 이상이거나 글자 쪽의 그림인 경우, 읽지 못한 경우. 이 때문에 같은 내용이 두 번 색인될 수 있다. 이 경로는 쪽 단위 호출이 없으므로 `ocr`·`dpi`는 쓰이지 않는다.
- **정밀 분석(`whole_document = true`):** 아래 `force`의 계획과 어댑터 선언 검사, 데이터 정책이 적용된다. 쪽 안의 그림은 `force`이면 쪽 읽기가 그림까지 읽으므로 따로 읽지 않고, `auto`이면 글자가 저장된 쪽에 그려진 그림을 이미지 분석이 따로 읽는다(쪽 읽기는 그림 안의 글자를 읽지 않기 때문). 스캔으로 판정한 쪽은 쪽 읽기가 읽는다.
- **적용 순서:** 필드마다 요청 선택(재처리·재시도의 `page_ocr`) → 문서의 지정값(`Document.page_ocr`, 업로드 선택) → 운영자 기본값(`TaskModelDefault(layout_analysis).page_ocr`, `whole_document` 제외) → 제품 기본값(`whole_document = false`, `ocr = auto`, `dpi` 없음) 중 먼저 값을 가진 쪽을 쓴다. 이 값을 합친 결과가 **유효 설정**이며 업로드·재처리·재시도의 검사와 추출이 모두 같은 유효 설정을 쓴다.
- **대상:** `pdf`·`png`·`jpeg`만 지정할 수 있다. 다른 형식에 지정하면 `INVALID_REQUEST`다(`tiff`는 이미지 파일처럼 쪽마다 이미지로 렌더링해 이미지 분석이 읽으며 정밀 분석 선택은 받지 않는다). `dpi`는 `pdf`에만 지정할 수 있다. `png`·`jpeg`는 `ocr = force`만 뜻이 있다(파일 자체가 한 쪽).
- **`force`의 계획:** 모든 쪽 단위를 `ocr = force`로 만들고 스캔 판정과 쪽 안 그림의 개별 OCR을 하지 않는다(문서 분석 모델이 쪽을 읽으며 그림까지 읽는다. 스캔 쪽 처리와 같은 규칙). `dpi`는 정밀 분석의 모든 쪽 요청에 싣는다. 쪽을 강제 OCR일 때만 렌더링하는 모델(Upstage Document Parse)은 `ocr = force`인 요청에서만 받는다.
- **어댑터 선언 검사(`whole_document`일 때만):** 정밀 분석 모델의 어댑터는 강제 OCR 지원 여부와 `dpi` 범위를 선언한다. 지정(또는 합친 유효 설정)이 결정 규칙(1.10)이 고른 모델의 선언을 넘으면 거부하고 이유를 밝힌다: 강제 OCR·DPI를 지원하지 않으면 `CAPABILITY_UNAVAILABLE`, 범위를 벗어난 `dpi`는 `INVALID_REQUEST`. 요청·저장 시점의 검사와 추출이 쪽을 계획할 때의 검사는 같은 규칙이며, 계획 시점에 모델이 바뀌어 맞지 않으면 `auto`로 조용히 바꾸지 않고 그 추출이 `CAPABILITY_UNAVAILABLE`로 실패한다.
- **데이터 정책:** `whole_document`는 모델이 외부(`data_location = external`)이면 문서의 모든 쪽을 밖으로 보낸다. 결합한 `DataPolicy`(1.7)가 외부 전송을 거부하면 외부 모델로는 쓸 수 없다. 거부하는 정책에서 쓸 수 있는 정밀 분석 모델이 없으면 요청에서 `EXTERNAL_PROCESSING_DISABLED`로 이유를 보이고 대체 모델이나 기본 읽기로 바꾸지 않는다. 기본 읽기의 이미지 분석도 같은 정책을 따르며, 막히면 그림은 `deferred`로 남는다.
- **지정값과 적용값:** `Document.page_ocr`와 운영자 기본값은 말한 값이고, 실제 **적용한** 값은 처리 세대의 `extract` 결과 `page_ocr`에 `{ whole_document: { value, basis }, ocr: { value, basis }, dpi: { value, basis }, parser: ModelUsage \| null }`로 남고, 이미지 분석 모델이 읽었으면 `image_ocr: { model: ModelUsage }`가 함께 남는다. 미처리 범위 재처리는 이어받은 결과의 모델도 그대로 남긴다. 결정 규칙이 대체 모델이나 문서의 모델 선택으로 다른 모델을 고르면, 그 모델의 어댑터 선언이 유효 설정을 받지 못하는 단위는 읽지 않고 그 이유로 실패한다(다른 방식으로 읽지 않는다). `basis`는 `request`·`document`·`operator_default`·`product_default`다. 같은 값을 쪽 읽기 시도 `ProcessingAttempt.parameters`(3.8)의 `ocr`·`dpi`에 남기고, 문서 상태(`DocumentStatusView.reading.page_ocr`, 4.9)가 활성 세대의 적용값을 보인다.
- **재처리·재시도:** `ReprocessRequest.page_ocr`(`PageOcr`, 필드를 생략하면 기존 유지, `"auto"`는 문서의 지정을 취소)는 기존 판독 결과에 영향을 주므로 `scope = all`로만 받으며 `from_step`은 생략하거나 `assess_security`·`extract`여야 한다(`scope = unprocessed`이거나 더 뒤 단계를 지정하면 `INVALID_REQUEST`). 요청 시점에 합성해 작업 `payload.page_ocr`에 싣고 문서의 지정값은 그 재처리가 **게시된 때** 바뀐다(`source_reading`과 같다). 실패한 재처리는 기존 세대와 지정값을 그대로 둔다. 다른 조건에서 읽은 결과는 재사용하지 않는다. `retry`도 같은 필드를 받으며, 실패 문서에는 게시된 세대가 없으므로 지정값이 바로 문서의 값이 된다.
- **보안 판별:** 업로드 판별은 원본 구조와 텍스트 계층(로컬 읽기)만 보므로 `page_ocr`는 판별 내용과 재사용 키를 바꾸지 않는다. 문서 분석 모델이 읽은 내용은 추출이 게시 전에 판별한다(3.13).

**`SourceFile`**

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `file_name` | `string` | Y | 원래 파일 이름 |
| `media_type` | `string` | Y | 판별한 미디어 유형 |
| `size_bytes` | `integer` | Y | |
| `sha256` | `string` | Y | 원본 해시(16진수) |
| `object_key` | `string` | Y | 객체 저장소 키(4.7) |

**`DocumentFormat`** 열거값: `pdf`, `docx`, `doc`, `hwp`, `hwpx`, `xlsx`, `xls`, `pptx`, `ppt`, `csv`, `tsv`, `jpeg`, `png`, `tiff`, `eml`, `msg`, `tnef`(`winmail.dat`), `html`, `markdown`, `txt`, `unknown`. 열거값은 판별 가능한 형식이며, 실제 처리 지원 여부는 기존 `GET /v1/processing-options`의 형식 목록으로 제공한다.

### 2.5 공통 골격과 유형별 확장

**`Element`** — 모든 요소의 공통 골격.

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `element_id` | `ElementId` | Y | 2.6 |
| `document_id` | `DocumentId` | Y | |
| `generation` | `Generation` | Y | |
| `element_type` | `ElementType` | Y | |
| `text_role` | `TextRole` | N | `text`일 때 필수 |
| `paragraph_bounds` | `stated` \| `unstated` | N | `text` 요소를 만드는 읽기가 채운다. 이 요소를 만든 읽기 결과가 원본 문단의 시작과 끝을 주었는지(`stated`), 확인할 수 없는지(`unstated`). 읽기가 선언하며 파일 형식이나 글 내용으로 추정하지 않는다. 없으면 경계 문맥의 대상이 아니다(5.4) |
| `parent_element_id` | `ElementId \| null` | Y? | 소속 섹션. 최상위면 `null` |
| `order` | `integer` | Y | 같은 부모 안의 읽기 순서(0부터). 식별에 쓰지 않는다 |
| `text` | `string` | Y | 검색·열람의 최소 단위가 되는 평문. 표는 행 단위 직렬화(큰 데이터셋 표는 요약, 2.5.2), 도식은 노드·연결 문장 등 유형 묶음이 정한 평문. 없으면 빈 문자열 |
| `style` | `TextStyle` | N | 의미 있는 서식(구조 방안 2장) |
| `source_locations` | `SourceLocation[]` | Y | 1개 이상 |
| `region_ids` | `RegionId[]` | Y | 요소를 만든 영역. 사용자 생성 요소는 빈 목록 |
| `provenance` | `Provenance` | Y | |
| `quality_status` | `QualityStatus` | Y | |
| `purpose` | `ElementPurpose` | N | `content`(기본, 원본 내용) \| `notice`(원본 내용이 아니라 시스템이 붙인 안내: 읽지 않은 것의 표시, 슬라이드 번호 라벨) |
| `corrections` | `{ item_id, kind, before, after, origin }[]` | N | 보조 판정이 바꾼 글과 원래 글(3.16). 바꾸지 않았으면 빈 목록. 사용자가 고른 오탈자 수정은 `kind = typo`, `origin = user`, `item_id`는 `override_id`다 |
| `extension` | `ElementExtension` | N | 유형별 확장 |

**안내 요소(`purpose = notice`)** — 원본 위치에 연결해 문서 열람과 상태 표시에 제공하고, 원본 내용이나 근거로 쓰지 않는다. 공통 골격 1.1.0에서 추가했다.

- 검색 표현(5.1)을 만들지 않고, 검색 범위의 요소 조건과 정확 일치 검색(5.4)에서 제외한다. 안내인 섹션(슬라이드 번호)은 아래 요소의 부모로 남지만, 그 글은 검색 표현의 섹션 경로와 요약 모델 입력(제목 경로, 소제목 줄, 목차)에 넣지 않는다.
- 직접 열람해도 도구는 근거(`EvidenceRef`)를 만들지 않는다. 모델에 보이는 항목에는 `content.purpose = notice`를 붙여 원본 내용과 구별한다.
- 문서 제목, 개요·요약의 본문, 캡션·각주 연결에 쓰지 않는다.
- 원본 추출 성공으로 집계하지 않는다(`EvidenceCoverage` 3.4의 근거 종류를 갖지 않는다). 원본의 미처리 여부는 기존 커버리지와 처리 상태에 따라 유지하며, 안내 요소나 영역별 사유로 따로 보존하지 않는다.
- 근거 여부는 `purpose`로만 판단하며 글자 내용으로 추정하지 않는다.

**`TextStyle`**: `{ bold?: boolean, italic?: boolean, underline?: boolean, strikethrough?: boolean, font_size_pt?: number, color?: string, fill?: string }`. 색은 `#RRGGBB`. 의미가 범례·주석에 정의되어 있으면 관계(`describes`, 2.9)로 연결한다.

**`ElementExtension`**

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `type` | `ElementType` | Y | `element_type`과 같다 |
| `version` | `string` | Y | 확장 버전 |
| `data` | 유형별 확장 타입 | Y | 아래 2.5.1–2.5.8 |

- 확장 `data`는 해당 유형 묶음(2.7)만 읽고 쓴다. 다른 모듈은 확장 내부를 직접 해석하지 않는다(구조 방안 2.1).

#### 2.5.1 `SectionExtension`

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `level` | `integer` | Y | 1부터 |
| `number_label` | `string` | N | 원본 번호(예: `1-1-1`, `제12조`, `가.`) |
| `title` | `string` | Y | |
| `page_range` | `{ start: integer, end: integer }` | N | 물리 쪽 범위 |

#### 2.5.2 `TableExtension`

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `table_kind` | `TableKind` (3.4) | Y | |
| `traits` | `TableTrait[]` (3.4) | Y | 없으면 빈 목록 |
| `table_complexity` | `0`–`4` | Y | 특성 중 가장 높은 등급(구조 방안 3.3 ③) |
| `row_count`, `column_count` | `integer` | Y | 병합 전개 후 격자 크기 |
| `caption_element_id` | `ElementId` | N | |
| `fragments` | `TableFragment[]` | Y | 쪽 분할이 아니면 1개 |
| `cells` | `Cell[]` | Y | 저장 시 분리할 수 있으나 논리적으로 표에 속한다. 데이터셋 표는 아래 작은 표·큰 표 규칙을 따른다 |
| `axes` | `AxisNode[]` | Y | |
| `sum_checks` | `SumCheck[]` | Y | 없으면 빈 목록. 데이터셋 표는 빈 목록이며 합계 검증 결과는 데이터셋의 행 구분(`total`·`uncertain_total`, 2.5.8)으로 나타낸다 |
| `representation` | `grid` \| `dataset` | Y | 데이터셋이 준비(`ready`)된 표는 모두 `dataset`이다. 데이터셋을 만들지 못한 표는 `grid`로 남는다(2.5.8) |
| `hidden_rows` | `integer[]` | N | 원본에서 숨겨진 원본 격자 행(XLSX 숨김 행, 0부터). 원본에 숨김 정보가 없는 형식은 생략 |
| `uncertain_total_rows` | `integer[]` | N | 합계 라벨이 있으나 산술 검증이 되지 않아 합계인지 확정하지 못한 원본 격자 행. 합계로 확정된 행은 데이터셋 표에서는 records 층의 `_kind = total`(2.5.8), 격자 표에서는 `AxisNode.is_total`로 나타낸다 |
| `dataset_id` | `DatasetId` | N | `representation = dataset`일 때 필수 |
| `dataset_structure` | `source` \| `inferred` \| `unresolved` | N | 데이터셋 표의 구조를 어떻게 읽었는지(`TableDataset.structure_state`, 2.5.8). 능력 판정(3.10)에 쓴다 |

- **데이터셋 표의 `cells`:** 작은 표(200행 이하이고 5,000셀 이하)는 모든 셀과 행 단위 `text`를 그대로 가지므로 열람·인용 재확인이 Parquet 파일 없이 동작한다. 큰 표는 머리글 셀만 가지고 `text`는 요약(캡션, 모양, 행·열 수, 열 이름·타입·단위, 고유값이 적은 글자 열의 값)이다. 큰 표의 행은 데이터셋에서 읽는다(6.4).
- 데이터셋 표의 `row_count`·`column_count`, `hidden_rows`·`uncertain_total_rows`, `ElementRange`(1.2)는 모두 원본 격자 좌표(0부터, 머리글 포함)다.
- 쪽을 넘는 표를 하나로 합친 데이터셋은 첫 부분의 표 요소에 둔다. 그 요소의 `fragments`가 부분마다의 원본 단위와 격자 행 구간을 가진다.

**`TableFragment`**: `{ source_unit_id: SourceUnitId, row_range: { start_row, end_row }, bbox?: BoundingBox, link_provenance?: Provenance }`. 두 번째 조각부터 `link_provenance`로 연결 판정의 출처와 확실성을 남긴다.

**`CellRange`**: `{ start_row: integer, start_col: integer, end_row: integer, end_col: integer }`. 격자 좌표, 0부터, 끝 포함.

**`Cell`**

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `row`, `col` | `integer` | Y | 왼쪽 위 기준 정규화 격자 좌표 |
| `source_cell` | `{ row: integer, col: integer }` | N | 원본의 셀 위치(XLSX는 시트 행·열 번호, 1부터). 원본에 셀 좌표가 있는 형식만 채운다. 셀의 원본 단위와 물리 위치는 `SourceLocation` 또는 해당 `TableFragment`의 원본 위치 및 행 대응으로 해석한다 |
| `row_span`, `col_span` | `integer` | Y | 병합 크기(1 이상) |
| `value` | `TypedValue` (1.6) | Y | |
| `style` | `TextStyle` | N | |
| `note` | `string` | N | 셀 메모 |
| `is_header` | `boolean` | Y | |
| `provenance` | `Provenance` | Y | |
| `quality_status` | `QualityStatus` | Y | 교차 확인 불일치 셀은 `degraded` |

**`AxisNode`** — 다단 머리글과 행 계층을 같은 구조로 표현한다.

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `axis_node_id` | `string` | Y | 표 안에서 유일 |
| `orientation` | `row` \| `column` | Y | |
| `level` | `integer` | Y | 0부터 |
| `label` | `string` | Y | |
| `parent_axis_node_id` | `string \| null` | Y? | |
| `header_cells` | `CellRange` | N | 라벨이 나온 셀 |
| `span` | `CellRange` | Y | 이 축 노드가 지배하는 데이터 범위 |
| `unit` | `string` | N | 이 축에 표기된 단위. 값 계산은 각 값의 `TypedValue.unit`·`scale`만 쓰며, 축에서 정한 단위는 값의 `unit_source`(`scope = axis`)로 연결한다(1.6) |
| `scale` | `decimal` | N | 이 축에 표기된 배율. 위와 같다 |
| `reference_date` | `date` | N | 기준일 |
| `is_total` | `boolean` | Y | 합계·소계 축 |
| `provenance` | `Provenance` | Y | 머리글·들여쓰기·계정 코드·병합 중 무엇에서 왔는지는 `route`와 처리 이력으로 추적 |

**`SumCheck`**: `{ total_cell: CellRange, component_cells: CellRange[], stated: decimal | null, computed: decimal | null, result: match | mismatch | not_computable }`.

#### 2.5.3 `FigureExtension`

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `figure_class` | `FigureClass` (3.4) | Y | `chart`·`diagram`으로 판별된 영역은 각각 `chart`·`diagram` 요소로 구성되므로 `figure` 요소에는 `decorative`·`photo`·`text_dense`만 온다 |
| `image_object_key` | `string` | Y | 영역 이미지(4.7) |
| `caption_element_id` | `ElementId` | N | |
| `description` | `{ text: string, provenance: Provenance }` | N | `image_description` 경로 결과. 항상 `model_generated` |
| `ocr_text` | `string` | N | 이미지 안 글자 |

#### 2.5.4 `ChartExtension`

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `chart_type` | `string` | Y | 예: `bar`, `line`, `pie`, `scatter`, `other` |
| `title` | `string` | N | |
| `category_axis_label`, `value_axis_label` | `string` | N | |
| `series` | `{ name: string, unit?: string, points: { category: string, value: TypedValue }[] }[]` | Y | |
| `source_range` | `SourceLocation` | N | 원본 차트의 데이터 범위(XLSX 등) |

#### 2.5.5 `DiagramExtension`

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `diagram_kind` | `hierarchy` \| `flow` \| `composition` \| `membership` | Y | 구조 방안 3.6 도식 하위 유형. 일정·로드맵은 표로 재라우팅하므로 없다 |
| `legend` | `{ key: string, meaning: string }[]` | Y | 없으면 빈 목록 |
| `nodes` | `DiagramNode[]` | Y | |
| `edges` | `DiagramEdge[]` | Y | `membership`은 빈 목록 |
| `groups` | `DiagramGroup[]` | Y | |

**`DiagramNode`**: `{ node_id: ElementId, label: string, bbox?: BoundingBox, group_id?: string, provenance: Provenance }`.

**`DiagramEdge`**: `{ edge_id: ElementId, source_node_id: ElementId, target_node_id: ElementId, directed: boolean, label?: string, edge_kind?: string, sequence?: integer, extraction_agreement: agreed | disagreed | single_pass | not_applicable, provenance: Provenance }`. `edge_kind`는 범례의 `key`다. `extraction_agreement`는 2회 추출 일치 여부이며 원본 도형에서 직접 얻었으면 `not_applicable`이다.

**`DiagramGroup`**: `{ group_id: string, label?: string, parent_group_id?: string, member_node_ids: ElementId[] }`.

#### 2.5.6 `FormExtension`

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `form_state` | `blank` \| `filled` \| `unknown` | Y | |
| `fields` | `FormField[]` | Y | |

**`FormField`**: `{ field_id: ElementId, label: string, field_kind: text_input | checkbox | radio | date | signature | other, value?: TypedValue, check_state?: checked | unchecked | unknown, provenance: Provenance }`. 체크 상태를 확인하지 못하면 `unknown`이며 `unchecked`로 바꾸지 않는다.

#### 2.5.7 `FormulaExtension`

`{ latex?: string, plain_text?: string, source_format: omml | hwp_equation | mathml | image | other }`. 수식 이미지에서 얻은 값은 `provenance.origin = parser`다.

#### 2.5.8 `DatasetExtension`과 표 데이터셋

**`DatasetExtension`**: `{ dataset_id: DatasetId }`. 데이터셋 진입 요소의 `text`는 열 구성과 요약이다. 이 요소 유형은 계약에 남아 있으나 현재 수집은 만들지 않는다. 표 데이터셋은 아래와 같이 `table` 요소가 가리킨다.

**표 데이터셋** — 형식(XLSX, DOCX, PPTX, HWP, HWPX, PDF 문서 분석, Markdown)과 관계없이 추출 단계에서 표로 인식한 요소마다 하나를 만든다. 형식별 추출기가 공통 격자를 내고, 구조 해석(머리글 띠, 행 머리 열, 모양, 합계 행·열 검증, 단위)과 값 해석(결측 토큰, 숫자 문법, 날짜)은 모델 호출 없이 결정적으로 한다. 결과는 객체 저장소의 Parquet 파일 두 층과 PostgreSQL 카탈로그(`TableDataset`)로 저장한다. 파일은 바뀌지 않으며 데이터셋은 한 세대에 속한다(재처리는 새 세대에 새 데이터셋을 만든다).

| 층 | 내용 | 용도 |
|---|---|---|
| `cells` | 원본 셀 하나가 한 행: 격자 위치(`r`, `c`)와 병합 크기, 표시 문자열(`text`)과 원래 값(`raw`), 해석한 값(`value_type`, `num`, `dt`, `flag`), 단위(`unit`, `scale`, `unit_state`), 수식 상태(`formula_state`), 머리글·숨김 표시, 품질(`quality`), 원본 위치(`src`), 값에 붙은 각주 표시(`note`, 예: `*`, `주1)`), 쪽 넘김 조각 번호(`fragment`), 정확 일치 후보용 정규화 키(`norm`: NFKC·소문자·글자와 숫자만) | 원본 손실 없는 보존과 재현, 범위 열람(6.4), 정확 일치(5.4), 각주 표시 조회 |
| `records` | 해석한 행. 시스템 열 `_row`(내부 순번), `_src_rows`(원본 격자 행), `_kind`(`data` \| `total` \| `uncertain_total`), `_hidden`, `_quality`(행의 가장 낮은 셀 품질)와 의미 열(물리 이름 `c0`…`cn`) | SQL 질의(6.5) |

- `records` 층의 모양(`layout`): `records`는 데이터 행 하나가 한 행이다. `long`(교차표)은 데이터 셀 하나가 한 행이며 행 머리 열, 열 머리(`열 머리` 또는 `열 머리 1`…), `값`, `단위`, `단위 배율`, `단위 상태`, `열 구분`(`data` \| `total` \| `uncertain_total`) 열과 원본 셀 위치(`_src_r`, `_src_c`)를 가진다. 열마다 단위가 다른 교차표를 한 열로 나타낸다. `key_value`는 `항목`·`값` 두 열이다. 구조를 해석하지 못한 표(`structure_state = unresolved`, `layout = none`)는 `records` 층 없이 `cells` 층만 둔다.
- 수치는 적힌 그대로 정확한 10진수(`DECIMAL(38, s)`, 부동소수점 금지)로 저장하고 단위 배율을 미리 곱하지 않는다(1.6). 퍼센트는 비율이다. 결측 토큰(빈 값, `-`, `N/A`, `해당없음` 등)은 값 없음이며 원문은 `cells` 층에 남는다. 결측을 뺀 값의 95% 이상이 숫자로 읽히는 열은 숫자 열이고 읽히지 않은 값은 `records`에서 `NULL`, 개수는 `unparsed_count`다. 자릿수가 한도를 넘는 열은 글자 열(`overflow = true`)이 된다. 수식은 저장된 결과를 값으로 쓰고(1.6 `cached`) 그런 셀 수를 `formula_cells`에 둔다.
- 각주 표시: 셀 값 끝의 각주 표시(`*`, `†`, `주1)`, `1)` 등)는 값에서 떼어 `cells` 층 `note`에 남기고, 데이터셋의 서로 다른 표시를 `note_marks`에 둔다. 표시 없는 표는 질의 결과의 표시 조회에서 셀 층을 읽지 않는다(6.5 `TableContext`).

**`TableDataset`** — 카탈로그 한 항목.

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `dataset_id` | `DatasetId` | Y | 1.1 |
| `document_id` | `DocumentId` | Y | |
| `generation` | `Generation` | Y | |
| `element_id` | `ElementId` | Y | 이 데이터셋을 가리키는 표 요소 |
| `status` | `preparing` \| `ready` \| `failed` | Y | 질의는 `ready`만 쓴다 |
| `failure` | `Error` | N | `failed`일 때 이유(값 범위 초과, 메모리, 구조 오류 등) |
| `shape` | `records` \| `cross_tab` \| `key_value` \| `irregular` | N | 구조 해석한 표 모양 |
| `layout` | `records` \| `long` \| `key_value` \| `none` | N | `records` 층의 모양(위) |
| `structure_state` | `source` \| `inferred` \| `unresolved` | N | `source`: 원본이 머리글을 표시하거나 선언함. `inferred`: 규칙으로 머리글을 추론했거나 머리글 없이 열 이름을 매김. `unresolved`: 비정형이거나 데이터 행이 없어 `cells` 층만 있음 |
| `header_source` | `source` \| `inferred` \| `none` | N | 머리글을 어디서 얻었는지 |
| `caption` | `string` | N | 캡션 또는 제목 행 |
| `row_count`, `column_count` | `integer` | N | `records` 층의 행·열 수 |
| `rules_version` | `string` | Y | 구조·값 해석 규칙 버전. 바뀌면 데이터셋을 다시 만든다 |
| `content_hash` | `string` | N | 논리 내용(열 정의와 행을 정해진 순서로 직렬화)의 해시. 멱등 기록과 충돌 판정의 기준. 파일 바이트의 확인은 `DatasetFile.sha256` |
| `source_location` | `SourceLocation` | Y | 표의 원본 위치 |
| `grid_rows`, `grid_cols` | `integer` | N | 원본 격자 크기 |
| `hidden_rows` | `integer[]` | N | 숨김 원본 격자 행 |
| `uncertain_total_rows` | `integer[]` | N | 합계인지 확정하지 못한 원본 격자 행 |
| `formula_cells` | `integer` | N | 값이 수식의 저장된 결과인 셀 수 |
| `note_marks` | `string[]` | N | 값에 붙은 서로 다른 각주 표시 |
| `files` | `DatasetFile[]` | N | 층별 파일. `ready`이면 `cells`는 항상 있고 `records`는 구조를 해석한 표만 |
| `columns` | `DatasetColumnInfo[]` | N | `records` 층의 열 |
| `created_at` | `timestamp` | N | |

**`DatasetColumnInfo`** — `records` 층의 열.

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `ordinal` | `integer` | Y | 0부터 |
| `physical_name` | `string` | Y | Parquet 열 이름(`c0`…). 대소문자·중복 문제를 피하는 이름이며 SQL에는 보이지 않는다 |
| `name` | `string` | Y | 사람과 SQL이 보는 표시 이름. NFC·대소문자 무시로 겹치면 `#2`처럼 구분한다 |
| `header_path` | `string[]` | N | 위에서부터의 머리글 문자열. 상위 머리글의 단위·조건은 이 열의 확정 단위가 아니다(1.6) |
| `src_cols` | `integer[]` | N | 원본 격자 열(긴 형식의 값·열 머리 열처럼 여러 열을 덮으면 비어 있음) |
| `sql_type` | `string` | Y | `DECIMAL(38,s)`, `VARCHAR`, `DATE`, `TIMESTAMP`, `TIME`, `BOOLEAN` 등 |
| `value_type` | `ValueType` | Y | 1.6 |
| `role` | `string` | Y | 열의 역할. 예: `row_header`, `attribute`, `key`, `value`, 긴 형식의 `header_level`·`unit`·`unit_scale`·`unit_state`·`col_kind` |
| `kind` | `data` \| `total` \| `uncertain_total` | N | 교차표의 합계 열 구분 |
| `unit` | `string` | N | 확정 단위의 기준 단위(예: 천원 열은 `원`) |
| `scale` | `decimal` | N | 확정 단위의 배율(천원이면 `1000`). 질의 뷰가 한 번 곱한다 |
| `unit_state` | `confirmed` \| `unconfirmed` \| `not_applicable` | N | 1.6의 확정 규칙 |
| `unit_scope` | `string` | N | 확정 단위의 출처(`cell`, `column_header`) |
| `mixed_units` | `boolean` | N | 셀마다 단위가 달라 열 단위를 정하지 못함 |
| `null_count`, `unparsed_count`, `distinct_count` | `integer` | N | 빈 값 수, 해석 실패 수, 고유값 수 |
| `top_values` | `string[]` | N | 자주 나온 값(고유값이 적은 글자 열은 모든 값). 표 카드와 큰 표의 요약에 쓴다 |
| `overflow` | `boolean` | N | 자릿수 한도를 넘어 글자 열로 둠 |
| `description` | `string` | N | |

**`DatasetFile`**

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `layer` | `cells` \| `records` | Y | |
| `object_key` | `string` | Y | `documents/<document_id>/datasets/<generation>/<dataset_id>/<layer>.parquet`(4.7) |
| `sha256` | `string` | Y | 파일 바이트의 해시. 무결성 확인용 |
| `bytes` | `integer` | Y | |
| `rows` | `integer` | Y | Parquet 푸터의 행 수 |

**`DatasetGeneration`** — 한 세대의 표 데이터셋 기록 완료 요약.

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `document_id` | `DocumentId` | Y | |
| `generation` | `Generation` | Y | |
| `table_count` | `integer` | Y | 그 세대의 표 요소 수 |
| `ready_count`, `failed_count` | `integer` | Y | `ready`·`failed` 데이터셋 수 |
| `verified_at` | `timestamp` | N | 모든 표를 처리한 뒤 기록. 값이 있고 `ready_count + failed_count = table_count`이면 완료다(4.2) |

- **기록 절차:** 추출 작업의 세대 임대 안에서 표마다 1차 통과로 열 타입·통계를 정하고 2차 통과로 Parquet를 쓴다(큰 XLSX 시트는 원본을 두 번 스트리밍한다). 파일을 객체 저장소에 올리고 존재·바이트 수·푸터의 행 수를 확인한 뒤, 펜싱을 확인하는 한 번의 쓰기로 카탈로그(데이터셋·파일·열)를 `ready`로 기록한다(4.5 `TableDatasetStore.register`). 같은 `content_hash`의 재기록은 아무것도 바꾸지 않고, 같은 `dataset_id`에 다른 내용이면 `DATASET_CONFLICT`(4.8)다. 모든 표를 처리하면 `DatasetGeneration`을 같은 펜싱으로 기록한다.
- **표 하나의 실패:** 표 하나의 데이터셋을 만들 수 없으면 그 데이터셋은 `failed`(실패 코드 `TABLE_DATASET_FAILED`)로 기록하고, 요소는 `representation = grid`로 남으며 문서 처리는 계속한다. 문서에는 품질 경고 `table_dataset_failed`(3.1 `quality_warnings`)를 남긴다. 셀 수가 상한(표당 5천만)을 넘는 표도 그 표만 실패한다.
- 게시된 세대의 데이터셋은 바뀌지 않는다. 정리와 삭제는 4.6을 따른다.

### 2.6 요소 식별 규칙

- `ElementId`는 **영역 + 영역 안 역할 + 영역 안 위치**로 만든다(구조 방안 2.3). 생성 함수는 유형 묶음의 `identify`(2.7)이며 같은 입력이면 같은 값을 돌려준다.
- 입력은 `Region.region_key`(3.5), 영역 안 역할, 영역 안 위치 키이며, 역할과 위치 키는 유형 묶음이 정한다(예: 표는 캡션·머리글 서명·쪽 범위). 문자열 형식(해시 함수·길이)은 구현에서 정하되 문서 안에서 충돌이 없어야 한다.
- 재처리로 같은 요소가 다시 만들어지면 같은 `ElementId`를 유지한다. 보조 판정(3.16)이 글을 고쳐도 식별 입력은 원래 읽기의 글이다. 나뉨·합쳐짐·소실은 새 `ElementId`를 만들고 세대 간 대응(4.3)으로 연결한다.
- 섹션의 `ElementId`는 상위 섹션 경로와 번호·제목에서 만든다.

### 2.7 요소 유형 묶음 인터페이스

구조 방안 2.2의 유형 묶음을 `TypeBundle` 인터페이스로 정한다. 메서드 이름은 역할을 나타내며 구현 언어의 관례에 맞게 바꿀 수 있으나 의미는 바꾸지 않는다.

| 메서드 | 입력 → 출력 | 요구 수준 | 쓰는 곳 |
|---|---|---|---|
| `build_elements` | 채택된 `Candidate`(3.7) → `Element[]` | 필수 | 모델 구성 |
| `identify` | `Candidate`, 영역, 요소의 영역 안 역할·위치 키 → `ElementId` | 필수 | 2.6. `build_elements`가 한 후보에서 여러 요소를 만들면 요소마다 역할·위치 키를 정해 따로 호출한다 |
| `represent` | `Element` → `Representation[]`(5.1) | 필수(기본 구현 제공) | 표현 생성 |
| `read_view` | `Element`, `ElementRange?` → `ReadView`(6.4) | 필수(기본 구현 제공) | `read` 도구 |
| `classify` | 영역 신호 → 유형·특성 판단 | 처리 경로가 있으면 필수 | 영역 판별 |
| `candidate_schema` | → 후보 데이터 스키마 이름·버전 | 처리 경로가 있으면 필수 | 처리 경로 어댑터 |
| `validate` | `Candidate` → `ValidationResult`(3.7) | 처리 경로가 있으면 필수 | 라우팅 |
| `cross_check` | `Candidate`, `Candidate` → `CrossCheckResult`(3.7) | 선택 | 교차 확인 |
| `capabilities` | `Element` → `ElementCapabilities`(3.10) | 필수(기본 구현 제공) | 능력 정보 |
| `evidence_kinds` | → `EvidenceKind[]`(3.4) | 필수 | 근거 종류별 범위 |
| `verify_claim` | 주장, 근거 → `ClaimSupport`(9.4) | 선택 | 답변 검증 |

- 기본 구현은 공통 골격의 `text`로 표현과 열람을 만든다. 미지원 연산을 가능한 것처럼 능력에 등록하지 않는다.
- 등록 시점에 필수 메서드와 `extension` 버전을 검사한다. 실패하면 이전 등록으로 동작한다(구조 방안 11장 "유형 묶음 등록").

### 2.9 관계

**`Relation`**

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `relation_id` | `RelationId` | Y | |
| `document_id` | `DocumentId` | Y | 관계를 소유하는 게시 문서. 끝점의 문서와 다를 수 있다 |
| `generation` | `Generation` | Y | 관계를 만든 소유 문서의 세대. `relation_id`의 식별 범위 |
| `relation_type` | `RelationType` | Y | |
| `layer` | `RelationLayer` | Y | 열거값 `structural`, `semantic`. 구조 방안 6.2의 L0·L3 |
| `source` | `RelationEndpoint` | Y | |
| `target` | `RelationEndpoint` | Y | |
| `provenance` | `Provenance` | Y | |
| `evidence_locations` | `SourceLocation[]` | Y | 관계의 근거 위치. `semantic`은 추출 근거 문장 위치. 각 위치의 `document_id`가 관계를 추출한 출처 문서다 |
| `usable_as_evidence` | `boolean` | Y | `semantic`은 항상 `false`(탐색 후보 전용) |

**`RelationEndpoint`**: `{ element_ref?: ElementRef, document_id?: DocumentId }`. 둘 중 하나만 채운다.

**`RelationType`** 열거값: `caption_of`, `continues`(이어짐), `references`(조항·별표 참조), `footnote_of`, `attachment_of`, `contains`, `revises`, `describes`(범례·주석 설명), `diagram_edge`, `semantic`(L3, `semantic_label`로 세부 종류). 모르는 값은 `semantic`과 같이 근거로 쓰지 않는다.

- `diagram_edge`는 `DiagramEdge`(2.5.5)를 관계 조회에서 보여 주는 파생 보기이며 따로 저장하지 않는다.
- 표의 `footnote_of`는 구조 규칙으로만 만든다. 같은 원본 단위에서 표 바로 뒤에 이어지는 문서 분석 각주 블록은 그 표의 각주다. 같은 단위의 다른 각주는 그것을 여는 표시(`*`, `주1)`, `1)` 등)가 그 단위의 표 하나의 셀 끝에만 있을 때 그 표의 각주다. 나머지 각주는 연결하지 않는다(표 주변의 참고 문맥, 6.5 `TableContext`). 각주 블록은 쪽 단위 문서 분석 경로에서만 생긴다.

- `semantic` 관계는 `semantic_label: string`을 추가로 가진다(문서 유형별로 고정된 관계 종류, 구조 방안 6.4).

### 2.10 문서 개요

구조 방안의 "문서 카드"다. 기존 코드의 `profile`(처리 프리셋·임베딩 프로필)과 섞이지 않도록 `DocumentOverview`로 이름을 정한다.

**`DocumentOverview`**

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `document_id` | `DocumentId` | Y | |
| `generation` | `Generation` | Y | |
| `title` | `string \| null` | Y? | |
| `issuer` | `string \| null` | Y? | 발행 주체 |
| `semantic_type` | `string \| null` | Y? | 검색 필터용 의미 유형(공문·규정 등). 처리 경로 선택에 쓰지 않는다. 그 세대의 개요 생성 호출(문서 개요 표현을 만드는 호출)이 요약과 함께 알려 준 한 단어·구이며, 호출을 더하지 않는다. 판단하기 어렵다고 하면 `null`이다. 세대를 봉인한 뒤에 알려지므로 그 세대를 게시하는 트랜잭션에서 한 번만 채우고(`ModelStore.complete_overview`, 이미 게시된 세대나 그 이전 세대에는 쓰지 않는다) 이후 바뀌지 않는다 |
| `document_date` | `date \| null` | Y? | |
| `outline` | `ElementId[]` | Y | 최상위 섹션 순서 |
| `summary` | `{ text: string, provenance: Provenance } \| null` | Y? | |
| `capabilities` | `DocumentCapabilities` (3.10) | Y | |

- 표는 개요·섹션 요약의 입력에 검색용 표 요약(행·열 수, 열 이름·자료형, 대표값)이 아니라 실제 표 내용으로 들어간다: 열 머리글과 앞 50행(`DOCUMENT_TABLE_ROWS`)의 실제 셀 값, 그 뒤에 행이 더 있으면 생략 표시(`…`와 생략한 행 수). 보안 판별(3.13 `document` 방식)도 같은 형태를 받는다.
  - 표 내용은 원본 표에서 읽는다. 데이터셋 표는 크기와 관계없이 데이터셋의 원본 셀 층(`cells`, 2.5.8)에서 읽고, 데이터셋이 없는 표는 요소의 셀(`TableExtension.cells`)에서 읽는다. 앞 50행과 생략한 행 수는 원본 격자의 데이터 행(머리글 행을 뺀 행)으로 센다.
  - SQL 질의용 해석 층(`records`)의 행과 행 수(`TableDataset.row_count`)는 쓰지 않는다. 교차표는 원본 행보다 레코드가 많고, 구조를 해석하지 못한 표는 셀이 있어도 레코드가 없기 때문이다.
  - 셀 수 상한(데이터셋 질의 상한)에 걸려 끝까지 읽지 못한 행은 보여 주지 않고 생략한 행으로 센다. 원본 셀 층을 읽지 못한 표는 내용 없이 두며 검색용 요약으로 대신하지 않는다.
- 보안 판별의 `document` 방식(3.13)은 문서 개요·섹션 요약과 같은 내용 단위 분할을 쓰지만, 개요 생성과 별개인 판별 호출이며 결과는 `SecurityAssessment`로 기록한다. 개요·요약 텍스트를 판별 대상으로 삼지 않고, 개요 생성의 실패·생략·호출 한도는 판별에 영향을 주지 않는다.
- 개요 생성 호출은 요약(`summary`)과 문서의 언어(`language`)·유형(`type`)을 구분된 JSON 객체 하나로 답한다. 어느 언어로 쓰였는지, 무슨 유형인지는 모델이 본문을 읽고 판단하며 코드·목록·키워드로 판별하지 않는다. 정하지 못하면 `null`로 답하게 하고, 코드는 BCP 47 태그 형식(언어 부분 뒤에 2–8자의 부분)인지만 확인한다. 형식이 아니면 그 값만 비운다. 객체가 아닌 답은 그 텍스트를 개요로 쓰고 값은 비우며, `summary`가 없는 객체는 실패한 답이라 개요를 만들지 않는다. 받은 값은 구조 그대로 그 개요 표현의 구성원(`RepresentationMembership.semantic_type`·`language`, 5.1)에 표현과 함께 기록해, 개요가 다시 만들어지면 그 개요의 값이 따라오고 게시·문서 삭제 때 표현의 구성원과 같이 정리되며 요약 본문에는 섞지 않는다. 같은 입력으로 재사용한 개요는 이전 게시의 구성원에서 그 값을 가져온다. 일부 요약이 실패해 내용을 다 덮지 못한 개요는 구성원에 값을 기록하지 않는다(부분 분석으로 문서 전체의 특성을 정하지 않는다). 한 게시에 개요가 둘이면 모두가 같게 말하는 값만 쓴다. 게시 작업이 이 값으로 `Document.language`와 개요의 `semantic_type`을 한 번에 반영하므로 게시되지 않은 재처리는 기존 세대의 값을 바꾸지 않는다.
- 표·도식·이미지의 포함 여부는 새 필드를 두지 않고 기존 값으로 판단한다. 요소가 있으면 포함이고, 요소 수(`element_counts`)에 없다는 사실은 없다는 뜻이 아니다. 없다고 확인한 것은 근거 종류별 범위(`may_contain = no`, 파일 구조가 그 종류를 담을 수 없을 때)뿐이며, 읽지 못한 쪽·미처리 영역은 `unknown`이다.
- `summary`, `outline`, 섹션 요약, 문서 개요 표현은 이 문서 자신의 요소로만 만든다. 하위 문서의 내용을 상위 문서의 개요·요약·표현에 넣지 않는다(구조 방안 2장 하위 문서 규칙). 하위 문서 목록은 접근 판정(4.9)을 통과한 하위 문서만 보인다.

---

## 3. 수집 계약

구조 방안 3·4장의 판별·라우팅·처리 결과를 정한다. 처리 경로·공급자·판별 신호는 수집 내부 정보이며 Agent에 전달하지 않는다. Agent에는 능력 정보(3.10)와 근거 종류별 범위(3.4)만 전달한다.

### 3.1 문서 처리 상태

**`DocumentProcessingState`** — 문서 하나의 처리 진행. 영역 상태(3.5)를 집계한 값이다.

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `document_id` | `DocumentId` | Y | |
| `phase` | `ProcessingPhase` | Y | |
| `refinement_progress` | `number \| null` | Y? | 정밀 처리 대상 영역 중 완료 비율(0–1). 대상이 없으면 `null` |
| `region_status_counts` | `map<RegionStatus, integer>` | Y | |
| `quality_warnings` | `string[]` | Y | 품질 게이트가 경고와 함께 게시한 경우의 경고(구조 방안 4.4)와 읽지 않은 것의 안내. 쓸 모델이 없어 읽지 않은 것이 있으면 `layout_analysis_unavailable`(정밀 분석에 쓸 문서 분석 모델 없음), `ocr_unavailable`(이미지 분석 모델 없음)을 각각 넣는다. 없으면 빈 목록 |
| `failure` | `DocumentFailure` | N | `phase = failed`일 때 필수 |
| `pause` | `{ requested_by: Actor, requested_at: timestamp } \| null` | Y? | 일시 중단 중이면 값이 있다(3.14). 단계(`phase`)와 독립이며 재개하면 `null` |
| `updated_at` | `timestamp` | Y | |

**`ProcessingPhase`** 열거값과 전이. 검색 가능 여부와 활성 세대는 `DocumentGenerationState`(4.1)가 정한다.

```
uploaded → inspecting → assessing_security ──(승인 불필요 또는 승인)──→ extracting ─┬→ basic_published → refining → completed
              │                │                                        │       └→ held_for_review ──(검토 후 게시)──→ basic_published
              └────────────────┴────────────────────────────────────────┴──→ failed
(보안 판별 document·disabled 방식, 3.13)
uploaded → inspecting → extracting ─┬──(판별·승인 불필요)──→ basic_published (위와 같음)
                                    └──(승인 필요)──→ assessing_security ──(승인)──→ basic_published
basic_published | completed ──(재처리·개정·정책 변경)──→ refining
failed ──(재시도)──→ inspecting
deleting·deleted를 제외한 모든 단계 ──(삭제 요청·수집 중단)──→ deleting → deleted
```

| 값 | 뜻 |
|---|---|
| `uploaded` | 원본 저장 완료, 처리 대기 |
| `inspecting` | 사전 검사·변환·분리 |
| `assessing_security` | 승인 결정 대기(3.13). 추출 단계의 문서 판별이 승인을 요구할 때 결정까지 머문다. 승인 대기·거부는 단계 값이 아니라 `DocumentSecurityState.approval_state`로 나타낸다. 검색되지 않음 |
| `extracting` | 1차 추출·모델 구성·품질 게이트. `document` 방식에서는 세대를 구성한 뒤의 문서 보안 판별(3.13)을 포함한다 |
| `held_for_review` | 품질 게이트 미달로 검토 후 게시 대기(운영자 정책). 추출 품질 검토이며 보안 승인과 무관하다. 검색되지 않음 |
| `basic_published` | 1차 게시 완료(검색 가능). 정밀 처리 대상 없음 또는 대기 |
| `refining` | 2차 정밀 처리 중. 검색은 이전 활성 세대로 계속됨 |
| `completed` | 대상 영역의 처리가 끝남(저하·보류 영역이 있을 수 있음) |
| `failed` | 1차 게시 전 문서 전체 실패(암호·손상·미지원 형식 등, `FailureReason`). 보안 판별의 실행 실패는 문서 실패가 아니며 승인 필요 판정(3.13)으로 처리한다. 게시 후의 실패는 영역 상태(3.5)로만 나타낸다 |
| `deleting`, `deleted` | 삭제 진행·완료 |

**품질 게이트의 영역 비율 (#55·#57):** 게이트는 처리하지 못한 영역(`failed`·`deferred`)의 비율로 `held_for_review`를 정한다. 문서나 쪽에 놓인 개별 이미지의 부가 판독(그 이미지 안 글자를 따로 읽는 것) 영역은 결과와 관계없이(정상 처리·실패·미처리 모두) 이 비율의 분자와 분모에서 모두 뺀다. 정상 처리된 이미지 수에 따라 본문의 실패율이 달라지지 않게 하고, 본문이 읽혔는데 그림의 부가 판독만으로 게시가 막히지 않게 하기 위함이다. 영역의 `failed`·`deferred` 상태, `assessment_coverage`, 추출 완전성인 `EvidenceCoverage`(3.4)와 처리 상태의 미처리 범위는 그대로 남는다. 개별 이미지의 부가 판독이 아닌 원본 단위 자체의 판독 실패(쪽 전체, 문서 자체가 이미지 파일인 경우의 그 이미지)와 유효한 추출 내용이 전혀 없는 경우(이미지로만 구성된 Office·HWP 문서 포함)는 기존 품질 게이트를 적용한다. 파일 형식별 예외는 두지 않는다.

**`DocumentFailure`**: `{ reason: FailureReason, error: Error, user_action: UserAction, retry_scheduled_at?: timestamp }`.

**`FailureReason`** 열거값(구조 방안 4.4): `encrypted`, `distribution_restricted`(HWP 배포용), `corrupted`, `unsupported_format`, `size_limit_exceeded`, `extraction_limit_exceeded`(압축 해제·항목 수·포함 깊이 상한), `provider_unavailable`, `internal`.

**`UserAction`** 열거값: `reupload_decrypted`, `convert_format`, `wait_for_retry`, `review_and_publish`, `wait_for_security_approval`, `resume`, `contact_operator`, `none`.

- 문서 처리 상태, 승인 상태(3.13), 일시 중단(`pause`)은 서로 다른 필드다. 이미 게시된 문서가 재처리 판별 등으로 승인 대기가 되어도 `phase`는 바뀌지 않는다. 검색 제외는 접근 판정(4.9)이, 새 작업 제한은 스케줄러(3.12)가 맡는다.

### 3.2 원본 단위

**`SourceUnit`** — 사전 검사에서 확인한 원본의 물리 단위. 검출되지 않은 영역이 있어도 원본 단위 목록은 완전해야 한다(구조 방안 3.7).

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `source_unit_id` | `SourceUnitId` | Y | |
| `document_id` | `DocumentId` | Y | |
| `unit_kind` | `SourceUnitKind` | Y | |
| `ordinal` | `integer` | Y | 원본 순서(1부터) |
| `label` | `string` | N | 시트 이름, 첨부 파일 이름, 인쇄 쪽 번호 등 |
| `source_layer` | `SourceLayer` (3.4) | Y | 단위 전체의 주 원천 계층 |
| `category` | `DocumentCategory` (3.3) | N | 단위가 속한 범주 구간 |
| `classification_state` | `classified` \| `skipped_by_category` \| `not_classified` | Y | 범주로 판별기를 생략했으면 `skipped_by_category`(감시 신호만 계산) |
| `child_document_id` | `DocumentId` | N | 첨부·포함 개체를 하위 문서로 분리했을 때. 요청자가 하위 문서에 `can_access`(4.9)가 아니면 이 원본 단위 자체를 목록·개수·완전성 계산에서 뺀다(구조 방안 5.4 비노출) |
| `evidence_coverage` | `EvidenceCoverage[]` | Y | 3.4 |

**`SourceUnitKind`** 열거값: `page`, `sheet`, `slide`, `section`(HWP·DOCX 구역), `attachment`, `embedded_object`, `mail_body`, `whole_file`(TXT·MD·CSV처럼 물리 단위가 없는 형식).

### 3.3 문서 범주

**`DocumentCategory`** 열거값(구조 방안 3.2): `text_centric`, `table_centric`, `visual_centric`, `scanned`, `form`, `data`, `markup_or_mail`.

**`CategorySegment`**: `{ category: DocumentCategory, source_unit_ids: SourceUnitId[], confidence: number | null }`. 혼합 문서는 구간마다 하나씩 둔다. 범주를 확신할 수 없으면 구간을 만들지 않고 모든 판별기를 실행한다.

- 범주는 판별기 실행 범위와 정책 기본값만 바꾼다. 의미 유형(`DocumentOverview.semantic_type`)과 별개다.

### 3.4 판별 축과 근거 종류

**`SourceLayer`** 열거값: `native_structure`, `text_layer`, `broken_text_layer`, `image`, `embedded_object`, `converted`, `markup`, `container`.

**`ContentType`** 열거값: `text`, `table`, `figure`, `formula`, `form`, `marking`, `embedded_object`, `dataset`. 세부 유형은 `content_subtype: string`으로 둔다(구조 방안 3.3 ②의 세부 유형 목록을 등록값으로 사용).

**`TableKind`** 열거값: `data`, `key_value`, `transposed`, `cross_tab`, `comparison`, `layout`.

**`TableTrait`** 열거값과 등급

| 값 | 등급 | 값 | 등급 |
|---|---|---|---|
| `merged_cells` | 1 | `borderless` | 2 |
| `multi_level_header` | 1 | `page_split` | 3 |
| `complex_merge` | 2 | `side_by_side` | 3 |
| `row_hierarchy` | 2 | `nested` | 3 |
| `multi_value_cell` | 2 | `rotated` | 3 |
| | | `large` | 4 |

**`text_complexity`**: `0`–`3` (구조 방안 3.3 ④의 X0–X3).

**`FigureClass`** 열거값(F0–F4를 하위 유형으로 정함): `decorative`(F0), `photo`(F1), `chart`(F2), `diagram`(F3), `text_dense`(F4: 인포그래픽·표 이미지·스크린샷).

**`EvidenceKind`** — 원본 단위·영역이 담을 수 있는 근거의 종류. 유형 묶음의 `evidence_kinds`(2.7)가 선언한다.

| 값 | 뜻 |
|---|---|
| `body_text` | 본문 글자 |
| `table_value` | 표 셀 값 |
| `table_structure` | 표 축·병합·연결 |
| `chart_value` | 차트 계열 값 |
| `diagram_connection` | 도식 노드·간선·그룹 |
| `image_text` | 이미지 안 글자 |
| `image_content` | 이미지 시각 내용(설명) |
| `form_value` | 양식 항목 값·체크 상태 |
| `formula` | 수식 |
| `dataset_row` | 데이터셋 행 |
| `attachment_content` | 하위 문서 내용 |

**`EvidenceCoverage`** — 원본 단위 하나(또는 그 안의 영역 하나)에서 근거 종류 하나의 확보 상태. 세대마다 기록하며, 질문은 스냅샷에서 보이는 세대의 값을 읽는다(7.6). 실행 중 새 게시가 생겨도 실행의 완전성은 바뀌지 않는다.

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `generation` | `Generation \| null` | Y? | 이 값이 속한 세대. 기본 게시 전이면 `null`이며 이때 모든 범위는 `unknown`(`not_published`) |
| `region_id` | `RegionId` | N | 영역 단위 값일 때. 생략하면 원본 단위 전체 값이다. 근거 요구의 대상이 영역으로 확정되면 그 영역의 값을 쓴다(7.6) |
| `source_range` | `SourceRange` | N | 원본 단위·영역 안에서 더 좁게 검증한 범위가 있을 때. 실제 검증된 행 묶음·셀·좌표·문자 위치를 보존한다 |
| `evidence_kind` | `EvidenceKind` | Y | |
| `may_contain` | `yes` \| `no` \| `unknown` | Y | 이 단위가 해당 근거를 담을 수 있는지. `no`는 장식 확정처럼 가능성이 배제된 경우에만 쓴다 |
| `extracted` | `Completeness` (1.5) | Y | 추출 범위 |
| `validated` | `Completeness` | Y | 검증 범위 |
| `unverified_properties` | `string[]` | Y | 이 세대에서 검증되지 않은 속성(예: `fill_color`, `edges`). 없으면 빈 목록. 근거 요구가 필요로 하는 속성과 대조한다(7.6) |
| `indexed` | `{ channel: SearchChannel, embedding_contract?: string, completeness: Completeness }[]` | Y | 채널별 색인 반영 범위(5.2). `dense`는 임베딩 공간(`embedding_contract`, 1.10)마다 하나씩 둔다 |

- `may_contain = unknown`인 미판별·미처리 범위는 Agent의 원본 처리 완전성(7.6)에서 미확인으로 남는다(구조 방안 7.5). 검출되지 않았다는 이유로 `no`로 두지 않는다.
- 찾아본 곳에서 나오지 않은 종류는 없는 것이 결과다(1.5, #77). 레이아웃을 인식하는 문서 분석 모델이 쪽 전체를 정상으로 읽은 단위와, 원본 구조에서 직접 읽는 형식의 단위에서는 그 경로가 검출하는 종류가 하나도 없어도 `extracted`·`validated`를 `complete`로 둔다(`may_contain`은 `unknown` 그대로). 글자층만 읽었거나 그림만 OCR했거나 글만 돌려주는 OCR이 읽은 쪽, 실패·보류 영역, 실패한 쪽, 일부만 읽은 쪽(`method_incomplete`), 그 경로가 검출하지 않는 종류(`not_classified`)는 빈틈으로 남는다. PDF 쪽의 그림만 OCR에 보냈으면 그 결과가 비었거나 실패·보류여도 그 쪽은 찾아본 곳이 아니다. 문서 분석 모델·OCR을 부르지 않고 글자층만으로 만든 PDF의 판정은 이 규칙이 바꾸지 않는다. 원본 구조에서 읽는 문서라도 그림 속 표는 구조에 없으므로, 읽지 못했거나(실패·보류) 글만 돌려주는 OCR로 읽은 그림은 그 단위의 `table_value`·`table_structure`를 빈틈으로 남긴다. 글만 돌려주는 판독기에는 OCR API와 비전 모델의 글 옮기기(`ocr_prompt`)가 있다.

### 3.5 영역과 영역 상태

**`Region`**

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `region_id` | `RegionId` | Y | |
| `document_id` | `DocumentId` | Y | |
| `source_unit_id` | `SourceUnitId` | Y | |
| `region_key` | `string` | Y | 원본 단위와 영역 위치(정규화 좌표·구조 위치)에서 만든 안정 키. 재판별로 `region_id`가 바뀌어도 같은 위치면 같다. 덧씌움과 요소 식별의 기준 |
| `bbox` | `BoundingBox` | N | 쪽 단위가 아닌 형식은 생략 |
| `source_layer` | `SourceLayer` | Y | |
| `content_type` | `ContentType` | Y | |
| `content_subtype` | `string` | N | |
| `table_kind` | `TableKind` | N | `content_type = table` |
| `table_traits` | `TableTrait[]` | N | `content_type = table` |
| `text_complexity` | `0`–`3` | N | `content_type = text` |
| `figure_class` | `FigureClass` | N | `content_type = figure` |
| `classification_confidence` | `number \| null` | Y? | |
| `status` | `RegionStatus` | Y | |
| `verified_properties` | `string[]` | Y | 검증을 통과한 속성(예: `text`, `cell_values`, `grid`, `axes`, `edges`) |
| `unverified_properties` | `string[]` | Y | 미확정 속성 |
| `evidence_kinds` | `EvidenceKind[]` | Y | 이 영역이 담을 수 있는 근거 종류 |
| `input_hash` | `string` | Y | 영역 입력(이미지·원본 범위)의 해시. 재사용·덧씌움 키 |
| `attempt_ids` | `AttemptId[]` | Y | 처리 이력(3.8) |
| `review_item_id` | `ReviewItemId` | N | |

**`RegionStatus`** 열거값과 전이(구조 방안 3.7)

```
detected → classified → processing → accepted
                     │            ↘ degraded ──(재처리·검토)──→ accepted | user_verified
                     │            ↘ failed   ──(검토)────────→ user_verified | excluded
                     │            ↘ deferred (공급자 대체 없음·한도)
                     ↘ deferred ──(질의 시점·운영자 요청)──→ processing
classified | processing ──(정책상 제외: 장식 확정, 사용자 제외)──→ excluded
accepted | degraded | failed | user_verified | excluded ──(정책 변경·재처리 요청)──→ processing
```

| 값 | 뜻 | 요소의 `QualityStatus`(1.5) |
|---|---|---|
| `detected` | 검출됨 | — |
| `classified` | 유형·등급 판별됨 | — |
| `processing` | 처리 중 | 이전 세대 값 유지 |
| `accepted` | 검증 통과 | `accepted` |
| `degraded` | 대체 경로 소진 후 최선 결과 채택 | `degraded` |
| `failed` | 처리 실패 | 원천 텍스트만 `unprocessed` |
| `deferred` | 보류(지연 처리·공급자 한도) | 원천 텍스트만 `unprocessed` |
| `user_verified` | 사용자 확인 | `user_verified` |
| `excluded` | 검색 제외(원본 보존) | 요소 없음 |

- 위에 없는 전이는 허용하지 않는다. 전이마다 처리 이력 또는 사용자 수정 기록이 남아야 한다.
- `excluded`는 해당 질문의 근거가 없음을 뜻하지 않는다. 장식으로 확정된 경우에만 `EvidenceCoverage.may_contain = no`로 둔다.

### 3.6 처리 경로

**`RouteId`** — 처리 경로의 등록 식별자. 정책은 등록된 값만 참조한다(3.9). 구조 방안의 `R_*` 이름과의 대응은 14장에 둔다.

| 값 | 처리 | 기본 `Origin` |
|---|---|---|
| `native_extraction` | 원본 구조 직접 추출(HTML·Markdown·TXT 포함) | `source` |
| `format_conversion` | 구형 형식 변환 후 원본 구조 추출 | `source` (`converted = true`) |
| `pdf_tag_extraction` | PDF 태그 구조 추출 | `source` |
| `container_extraction` | 첨부·포함 개체를 하위 문서로 분리 | — |
| `layout_analysis` | 문서 분석 (레이아웃) | `parser` |
| `table_geometry` | 글자 좌표·괘선으로 격자 재구성 | `inferred` |
| `table_vlm` | VLM 표 구조화 | `model_generated` |
| `high_res_ocr` | 고해상도 재렌더링·타일 OCR | `parser` |
| `chart_native` | 차트 객체 데이터 범위 참조 | `source` |
| `chart_vlm` | 차트 이미지 → 계열·값 | `model_generated` |
| `diagram_native` | 연결선·SmartArt 데이터에서 노드·간선 추출 | `source` |
| `diagram_geometry` | 도형 좌표·연결선 끝점으로 간선 추정 | `inferred` |
| `diagram_vlm` | VLM 도식 구조화 | `model_generated` |
| `semantic_relation_extraction` | 문서 단위 의미 관계 추출(L3) | `model_generated` |
| `form_extraction` | 양식 항목·체크 상태 추출 | `source` 또는 `model_generated` |
| `formula_extraction` | 수식 → LaTeX·텍스트 | `source` 또는 `parser` |
| `metadata_only` | 메타데이터로만 기록 | — |
| `image_description` | 이미지 설명 생성 | `model_generated` |
| `dataset_load` | 균일 데이터형 레코드 적재. 현재 쓰지 않는다. 표 데이터셋은 별도 경로가 아니라 추출 단계에서 모든 표 요소로부터 만든다(2.5.8) | `source` |
| `image_review` | 원본 이미지를 보고 미판별 항목 판정(3.16) | `model_generated` |
| `text_review` | 글만으로 미판별 항목 판정(3.16) | `model_generated` |
| `exclusion` | 검색 제외 | — |
| `manual_review` | 사용자 확인·수정 | `user_verified` |

**구형 Office 형식의 변환(`format_conversion`)** — `doc`·`xls`·`ppt`는 각각 `docx`·`xlsx`·`pptx`로 변환한 뒤 그 형식의 원본 직접 읽기로 처리한다.

- **형식 구분:** `Document.format`과 `Document.file`(해시·크기·원본 제공)은 업로드한 원본 그대로다. 변환 형식은 내용을 읽을 때만 쓴다. 이 계약에서 `docx`·`xlsx`·`pptx`의 읽기·표 데이터셋·구조 질의·그림 처리 규칙은 변환해 읽는 원본에도 같이 적용한다.
- **파생 파일:** 변환 결과는 그 문서의 내부 파생 파일이다. 별도 `Document`가 아니고, 목록·검색·원본 제공에 나타나지 않으며, 문서와 함께 삭제한다. 접근 권한·데이터 정책·보안 판별은 원본 문서의 것이다(3.13의 재사용 기준은 원본 파일 해시 그대로다). 같은 원본을 같은 변환기 버전으로 변환한 결과는 다시 만들지 않고 재사용하며, 변환기 버전이 바뀌면 다음에 원본을 읽는 작업이 다시 변환한다.
- **출처:** 변환해 읽은 결과의 `Provenance`는 `route = format_conversion`, `origin = source`, `converted = true`이고, 원본 단위의 `source_layer`는 `converted`다(그림을 이미지 분석이 읽은 결과의 `route`·`origin`은 그 읽기의 것이며 `converted = true`만 더한다).
- **원본 위치:** `xls`의 시트·셀과 `ppt`의 슬라이드 번호는 원본의 좌표다. `doc`의 본문 블록 번호는 원본에 없는 좌표이며 **변환본 기준**이다(`converted = true`로 구분한다).
- **그림:** 이미지 분석(`ocr`)으로만 읽고 정밀 분석에는 보내지 않는다. 이미지 분석이 받지 못하는 그림(EMF·WMF 등)과 읽지 못한 그림은 미처리로 남고 아래 "읽지 않은 것의 표시"를 따른다.
- **변환 품질:** 변환 전후를 대조하지 않고, 정밀 분석으로 대체하지 않는다. 원천 글자 회수율은 측정하지 않은 값(`null`)이다.
- **변환기의 격리:** 변환기는 외부 네트워크, 다른 문서, 저장소, 비밀값에 접근할 수 없어야 한다. 매크로를 실행하지 않고 문서 안 링크를 갱신하거나 따라가지 않으며, 원본을 바꾸지 않는다. 처리 시간과 메모리에 상한을 두고 임시 파일은 변환마다 지운다.
- **업로드 검사:** 서명(OLE)만으로는 형식을 구분할 수 없으므로 내부 구조가 확장자의 형식인지 확인하고(`INVALID_FORMAT`), 암호가 걸린 파일은 `ENCRYPTED_FILE`로 거부한다. 업로드 검사에서 드러나지 않고 변환에서 읽지 못한 파일은 문서 실패다(3.15).
- **차트:** 변환기는 원본을 읽는 데 필요한 변환(위 `format_conversion`)만 하며 응답이 없으면 재시도 후 실패한다. 차트 처리에는 관여하지 않는다.

**PDF 텍스트층의 읽기** — PDF의 보이는 글은 레이아웃 모델(Docling)이 나눈 블록 단위의 요소로 읽는다.

- **글과 구조의 출처:** 글자는 파일의 것을, 공백·줄 바꿈은 파일의 글자와 그 위치에서 얻은 것을 쓰며 모델이 다시 적은 글을 쓰지 않는다. 합자(`ﬁ`, `ﬂ`, `ﬀ` 등)는 풀어 쓴 글자(`fi`, `fl`, `ff`)로 읽는다 — 검색과 자연어 처리의 대상은 글이며 글자 모양이 아니다. 블록의 범위·종류·읽기 순서는 모델의 판단(추정)이다.
- **종류:** 본문 → `body`, 제목 → `section`(수준은 원본이 알려 주지 않으므로 추정), 목록 → `list_item`, 캡션 → `caption`, 각주 → `footnote`, 머리글·바닥글·쪽 번호 → `header`·`footer`·`page_number`, 목차 → `table_of_contents`, 표 → `table`. 그림 블록 안의 글은 자리를 알 수 없는 글이다.
- **표:** 셀의 위치·병합·머리글 여부는 모델이 읽고 셀의 글은 파일의 글자를 담는다. 빈 칸도 셀로 둔다. 구조가 추정이므로 `origin = inferred`, `route = table_geometry`다. 셀이 겹쳐 격자를 만들 수 없으면 글만 `other`로 남긴다. 어느 셀에도 들지 않는 표 안의 글은 자리를 알 수 없는 글이다.
- **머리글·바닥글·쪽 번호의 보완:** 모델이 본문으로 본 쪽의 첫 글·마지막 글이 한 줄이고 다음을 모두 만족할 때만 보완한다. ① 여러 쪽에 걸쳐 반복되는 줄(`refinedoc`)이다. ② 문서가 보여 주는 여백에 있다 — 어느 쪽의 본문도 닿지 않는 위·아래 영역이며, 쪽의 해당 가장자리에서 잰다. ③ 같은 줄이 있는 다른 쪽에서도 같은 높이(글자 높이 이내)에 있다. 글 전체가 쪽 번호 모양(숫자·로마 숫자와 구두점)이면 `page_number`, 숫자가 없고 **글이 똑같으면** `header`·`footer`로 본다. 그 밖의 줄은 모델의 종류를 바꾸지 않는다. 본문이 없어 여백을 알 수 없는 문서와 1쪽짜리 문서는 보완하지 않는다. **한계:** 모든 쪽의 여백 같은 자리에 있는 고정 문구(양식의 서명란 등)는 본문이어도 머리글·바닥글이 되어 검색에서 빠진다.
- **빠뜨리지 않는다:** 어느 블록에도 들지 않는 글은 자리를 알 수 없는 글 요소로 남긴다. 화면에 보이지 않는 글(OCR 층)은 블록에 넣지 않고 쪽마다 따로 둔다.
- **실패:** 모델이 어느 쪽만 처리하지 못하면 그 쪽의 글은 블록 없이 자리를 알 수 없는 글로 남긴다. 모델을 쓸 수 없으면(모델 파일 없음, 실행 실패) 다른 방식으로 읽어 대신하지 않고 작업을 실패로 끝낸다.

**읽지 않은 것의 표시** — 원본 직접 읽기(DOCX·PPTX·XLSX·HWP·HWPX와 변환해 읽는 DOC·PPT·XLS)는 원본에 있는 그림·차트·개체를 읽지 않으면 이유와 관계없이 내용과 문서 상태에 남긴다.

- **대상:** 읽지 못한 그림(받지 못하는 형식(EMF·WMF 등), 손상·크기 초과, 연결만 되고 자료가 없는 그림, 읽기 실패, 쓸 모델이 없거나 데이터 정책이 보내기를 막은 그림), 차트(원본 직접 읽기는 차트를 그리거나 값을 읽지 않는다), 개체(첨부·OLE 개체, SmartArt 도식, 동영상·오디오, 읽기 도구가 다루지 않는 도형·수식 개체).
- **내용:** 원본 위치에 `[미변환 …]` 줄을 안내 요소(`Element.purpose = notice`, 2.3)로 둔다. 종류와 위치·형식은 원본이 알려 주는 만큼만 적는다. 차트에 원본 제목이 있으면 제목만 담은 원본 내용 요소를 따로 둔다.
- **대상의 상태:** 읽지 않은 차트·개체는 안내와 별개로 해당 근거 종류의 `EvidenceCoverage`를 공백(`deferred`)으로 남긴다. 이 영역은 처리에 실패한 것이 아니므로 품질 게이트의 영역 비율(3.12)에서 분자와 분모 모두 뺀다.
- **문서 상태:** `quality_warnings`에 차트·그림·개체별 개수를 표시한다. 읽지 못한 그림의 미처리 영역은 그대로 두며, 다시 처리해 읽히면 표시와 경고가 없어진다.
- **적용 범위 밖:** PDF와 이미지 파일의 쪽 읽기, 머리글·바닥글처럼 직접 읽기가 다루지 않는다고 제한으로 밝힌 글자 영역은 이 규칙의 대상이 아니다.

### 3.7 후보와 검증 결과

**`Candidate`** — 처리 경로의 출력. 경로는 유형별 후보 형태로만 결과를 낸다(구조 방안 3.5).

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `candidate_id` | `string` | Y | 시도 안에서 유일 |
| `region_id` | `RegionId` | Y | |
| `attempt_id` | `AttemptId` | Y | |
| `element_type` | `ElementType` | Y | |
| `schema` | `{ name: string, version: string }` | Y | 유형 묶음의 `candidate_schema` |
| `data` | 유형 묶음이 정한 구조 | Y | 예: 표 격자 후보는 셀·병합 범위·좌표 |
| `source_text` | `string` | N | 같은 영역에서 확보한 원천 텍스트(검색 누락 방지용) |

**`ValidationResult`**

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `candidate_id` | `string` | Y | |
| `checks` | `ValidationCheck[]` | Y | |
| `passed` | `boolean` | Y | 정책이 요구한 검사를 모두 통과했는지 |
| `verified_properties` | `string[]` | Y | |
| `unverified_properties` | `string[]` | Y | |

**`ValidationCheck`**: `{ check_kind: structural_validity | source_recall | cross_check | semantic_accuracy | sum_check, name: string, score: number | null, threshold: number | null, passed: boolean | null, measurable: boolean }`. 원본 정답을 알 수 없어 측정하지 못하면 `measurable = false`, `score = null`이다(구조 방안 3.6 "검증의 범위").

**`CrossCheckResult`**: `{ candidates: [{ attempt_id: AttemptId, candidate_id: string }, { attempt_id: AttemptId, candidate_id: string }], agreed_count: integer, disagreed_count: integer, disagreed_ranges: ElementRange[] }`. 개수는 셀·간선 단위다. 불일치 범위의 셀·간선은 `degraded`가 된다.

### 3.8 처리 이력

**`ProcessingAttempt`** — 영역별 시도 하나(구조 방안 2장 "처리 이력").

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `attempt_id` | `AttemptId` | Y | |
| `region_id` | `RegionId` | Y | |
| `route` | `RouteId` | Y | |
| `model` | `ModelUsage \| null` (1.10) | Y? | 사용한 등록 모델과 설정 버전. 모델을 쓰지 않는 경로는 `null` |
| `parameters` | `map<string, string \| number \| boolean>` | Y | 해상도·자르기·지시 형식 등 이번 시도에서 바꾼 조건. 쪽 읽기는 `ocr`(`auto`·`force`)와 `dpi`를 남긴다(2.4 `PageOcr`) |
| `policy_version` | `string` | Y | 3.9 |
| `processor_contract` | `string` | Y | 경로 구현 버전과 `model.settings_hash`의 해시. 기존 `parser_contract`를 일반화한 값. 비밀값을 포함하지 않는다 |
| `input_hash` | `string` | Y | |
| `raw_output_key` | `string \| null` | Y? | 원시 산출물의 객체 저장소 키(4.7) |
| `candidate_ids` | `string[]` | Y | |
| `validations` | `ValidationResult[]` | Y | 시도 안의 `candidate_id`별 검증 결과. 후보가 없거나 검증 전이면 빈 목록 |
| `outcome` | `succeeded` \| `rejected` \| `failed` \| `skipped` | Y | `rejected`는 실행은 됐으나 검증 미통과 |
| `error` | `Error` | N | |
| `started_at`, `finished_at` | `timestamp` | Y | |

- 인식 품질 미달(`outcome = rejected`)을 개선하려고 같은 경로를 같은 `parameters`로 다시 시도하지 않는다(구조 방안 3.6 공통 실행 규칙 3). 스케줄러가 이력으로 확인한다. 실행 오류(`outcome = failed`이고 `error.retryable = true`)는 작업 재시도 한도(3.12) 안에서 같은 조건으로 다시 실행한다.

### 3.9 라우팅 정책

**`RoutingPolicy`** — 버전이 있는 설정 데이터(구조 방안 3.6·3.8). 표현 형식(YAML·JSON)은 구현에서 정하되 아래 구조를 따른다.

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `policy_version` | `string` | Y | |
| `layer` | `default` \| `operator` \| `document_override` | Y | 설정 층위 |
| `base_rules` | `BaseRule[]` | Y | 유형 × 원천 계층별 기본 처리 |
| `trait_rules` | `TraitRule[]` | Y | 특성별 보강 |
| `attempt_limits` | `{ max_attempts: integer, attempt_timeout_ms: integer }` | Y | 영역별 시도 한도 |
| `refinement_order` | `ContentType[] \| string[]` | Y | 2차 처리 우선순위 |
| `route_prerequisites` | `{ route: RouteId, requires_any: RouteId[] }[]` | Y | 경로 선행 조건. 없으면 빈 목록 |

**`BaseRule`**: `{ content_type: ContentType, content_subtype?: string, figure_class?: FigureClass, text_complexity?: integer, source_layers: SourceLayer[], primary_routes: RouteId[], fallback_routes: RouteId[][], review_conditions: string[] }`.
- `primary_routes`는 하나 이상의 기본 경로를 수행 순서로 나타낸다. 복합 기본 처리에서는 선행 경로의 검증된 산출물을 후속 경로에 전달하고 유형 묶음으로 결과를 결합한다. 대체 경로는 실패하거나 미확정된 속성의 필요한 선행 조건을 확인하여 선택한다. 기존 정책의 단일 기본 경로는 길이 1의 목록으로 해석한다. 순환·미등록 경로·선행 조건 불충족을 적재 및 실행 시 검사한다.
- `fallback_routes`는 우선순위대로 시도할 대체 경로 묶음이다. 각 묶음의 내부 목록은 필요한 순차 처리이며, 단일 경로는 길이 1의 묶음이다. 예를 들어 OCR 보강 후 설명 생성이 함께 필요한 대체와, 둘 중 하나를 우선 시도하는 대체를 구분한다. 기존 정책의 단일 경로 대체 목록은 각 경로를 길이 1의 묶음으로 이행한다.

**`TraitRule`**: `{ trait: TableTrait, additional_steps: string[], modifies: string[], depends_on_steps: string[], fallback_routes: RouteId[][], required_checks: string[], cross_check_required: boolean, review_conditions: string[], precedence: integer }`. `modifies`는 단계가 바꾸는 속성(예: `grid`, `axes`), `depends_on_steps`는 선행 단계다. 적재 검사는 이 두 값으로 충돌과 순환을 계산한다. 기본 추출과 보강 단계의 결과는 `modifies`가 정한 속성별로 결합하며, `cross_check_required`면 두 후보를 교차 확인한다(3.7). 후보마다의 검증 결과는 `ValidationResult.candidate_id`로 연결한다.

**경로 선행 조건** — `RoutingPolicy.route_prerequisites`의 항목 `{ route: RouteId, requires_any: RouteId[] }`. 경로가 다른 경로의 검증된 결과를 입력으로 쓰는 경우를 적으며, `requires_any` 중 하나의 결과가 있으면 된다(예: `table_geometry`는 검증된 OCR 글자·좌표가 필요하므로 `layout_analysis` 또는 `high_res_ocr`, 구조 방안 3.6). 선행 결과가 없으면 그 경로를 건너뛰고 다음 대체 경로로 간다.

- 검증 방법은 규칙에 쓰지 않고 유형 묶음에서 가져온다.
- 적재 검사(구조 방안 3.6 규칙 6): 지원하는 `content_type` × `source_layer` 조합마다 `BaseRule`이 있어야 하고, 같은 속성을 수정하는 `TraitRule`은 서로 다른 `precedence`를 가져야 하며, 참조한 `RouteId`·유형 묶음이 등록되어 있어야 한다. 실패하면 오류 코드 `POLICY_INVALID`로 거부하고 이전 정책을 유지한다.
- 층위 결합: `default`의 값을 `operator`가 덮어쓴다. `operator`가 정한 허용 경로·외부 전송·동시성·시도 한도는 제약이며, `document_override`는 그 제약 안에서만 경로·제외를 고른다. 외부 전송이 `denied`인 문서에서는 외부 공급자를 쓰는 경로를 건너뛴다(구조 방안 3.6 규칙 8).
- 경로가 모델을 쓰면 경로의 작업 유형(`TaskType`, 1.10)에 대해 모델 결정 규칙(1.10)으로 모델을 고른다. 정책은 경로만 정하고 모델을 직접 적지 않는다.

### 3.10 능력 정보

**`DocumentCapabilities`** — 문서 하나의 능력 요약(구조 방안 7.2). 유형 묶음의 선언과 실제 영역·요소 상태에서 자동 집계한다.

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `generation` | `Generation` | Y | |
| `phase` | `ProcessingPhase` | Y | |
| `search_channels` | `SearchChannelState[]` | Y | 5.2 |
| `representation_kinds` | `RepresentationKind[]` | Y | 5.1 |
| `exact_match_supported` | `boolean` | Y | 전체 일치 조회(5.4) 가능 여부 |
| `element_counts` | `map<ElementType, map<QualityStatus, integer>>` | Y | |
| `table_trait_counts` | `map<TableTrait, integer>` | Y | |
| `operations` | `map<Operation, { state: CapabilityState, limitations: string[] }>` | Y | `limited`이면 `limitations`에 제한 사항을 적고, 도구 결과의 경고(`TableQueryResult.warnings`, 6.5)·`PerformedScope`로도 실제 제한을 나타낸다 |
| `relation_layers` | `RelationLayer[]` | Y | 게시된 관계 층 |
| `revision` | `{ validity, effective_date, revises_document_id? }` | Y | 2.4의 값 |
| `source_units` | `{ unit_kind: SourceUnitKind, count: integer }[]` | Y | 원본 단위 수. 요청자가 접근할 수 없는 하위 문서의 원본 단위는 세지 않는다 |
| `child_documents` | `{ document_id: DocumentId, phase: ProcessingPhase }[]` | Y | 요청자가 접근할 수 있는 하위 문서만(4.9). 능력 정보는 요청마다 이 필드를 걸러서 돌려준다 |

**`Operation`** 열거값: `exact_lookup`, `filter`, `sort`, `aggregate`, `enumerate`, `compare`, `relation_traversal`, `range_scan`.

**`CapabilityState`** 열거값

| 값 | 뜻 |
|---|---|
| `available` | 사용 가능 |
| `limited` | 제한 사항이 있음. 해당 값과 함께 `limitations: string[]`를 둔다 |
| `unavailable` | 이 게시에서 제공되지 않음(예: 임베딩 미준비). 처리가 끝나면 제공될 수 있음 |
| `unsupported` | 요소 유형·구조상 지원할 수 없음 |

- 저장소·공급자 장애는 능력 값이 아니라 오류(`DEPENDENCY_UNAVAILABLE`)로 전달한다. 장애를 `unavailable`로 바꾸면 확인 방법이 미적용으로 처리될 수 있기 때문이다(구조 방안 7.5 규칙 1).

**`ElementCapabilities`** — 요소 하나의 연산 가능 여부. `read` 도구가 요소를 열 때 함께 반환한다. `{ element_ref: ElementRef, operations: map<Operation, { state: CapabilityState, limitations: string[] }> }`.

- **표 요소의 능력:** 데이터셋 표(`representation = dataset`)는 `exact_lookup`·`filter`·`sort`·`aggregate`·`enumerate`·`range_scan`이 `available`이며 구조 질의(6.5)의 대상이다. 다음이면 `limited`이고 이유를 `limitations`에 적는다: 구조를 규칙으로 추론함(`structure_inferred`), 구조를 해석하지 못해 `cells` 층만 질의할 수 있음(`structure_unresolved`), 요소 품질이 `unprocessed`임(`dataset_unverified`, 1.5). 데이터셋을 만들지 못한 표는 격자 표의 능력을 그대로 쓴다. 격자 표는 행 열거만 가능하고(품질이 `unprocessed`면 `limited`, `grid_unverified`), 구조 질의 연산은 `unavailable`이다.

- 근거 종류별 범위는 원본 단위의 `EvidenceCoverage`(3.2·3.4)로 제공하며, 능력 요약의 개수로 완전성을 판단하지 않는다.

### 3.11 사용자 수정과 검토

**`Override`** — 영역과 입력 해시에 붙는 사용자 수정(구조 방안 2.3).

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `override_id` | `OverrideId` | Y | |
| `document_id` | `DocumentId` | Y | 대상 문서. `region_key`·`element_id`는 이 문서 안에서 해석한다 |
| `region_key` | `string` | Y | 수정 당시 영역의 안정 키(3.5) |
| `input_hash` | `string` | Y | 수정 당시 영역 입력 해시 |
| `target` | `{ element_id?: ElementId, range?: ElementRange, relation_id?: RelationId, property: string }` | Y | 수정 대상 요소·범위 또는 관계·도식 간선과 속성. `element_id`·`relation_id` 중 하나 |
| `operation` | `set` \| `delete` \| `add` | Y | |
| `value` | 속성별 값 | N | `delete`이면 생략 |
| `created_by` | `Actor` (1.7) | Y | 수정자 |
| `created_at` | `timestamp` | Y | |
| `application_state` | `applied` \| `needs_reconfirmation` \| `withdrawn` | Y | 재처리 후 입력 변경·모호한 대응이면 `needs_reconfirmation` |

**`ReviewItem`**: `{ review_item_id, document_id, region_id, reason: string, priority: integer, status: open | in_review | resolved | dismissed, created_at, resolved_at?, resolved_by?: Actor }`. 우선순위는 숫자 표, 검증 실패 순으로 매긴다. 추출 품질 검토 항목이며 보안 승인(3.13)과 섞지 않는다.

### 3.12 작업과 재처리 요청

**`Job`** — 작업 큐 항목(구조 방안 11장 작업 복구 계약).

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `job_id` | `JobId` | Y | |
| `job_kind` | `JobKind` | Y | |
| `document_id` | `DocumentId` | Y | |
| `parent_job_id` | `JobId \| null` | Y? | 하위 작업일 때 상위 작업. 취소·삭제를 하위로 전파하는 데 쓴다 |
| `region_ids` | `RegionId[]` | N | 영역 단위 작업 |
| `priority` | `integer` | Y | 대기 업로드 > 재처리 > 일괄 재구축 |
| `status` | `JobStatus` | Y | |
| `attempt_count` | `integer` | Y | |
| `idempotency_key` | `string` | Y | 같은 키의 작업은 결과를 한 번만 반영 |
| `lease` | `{ owner: string, expires_at: timestamp, fencing_token: integer } \| null` | Y? | 임대 중일 때 |
| `expected_generation` | `Generation \| null` | Y? | 결과 반영 시 비교할 기대 세대 |
| `available_at` | `timestamp` | N | 재시도 대기가 끝나는 시각 |
| `error` | `Error` | N | |
| `created_at`, `updated_at` | `timestamp` | Y | |

**`JobKind`** 열거값: `inspect`, `extract`, `refine_region`, `build_model`, `represent`, `embed`, `publish`, `delete_document`, `rebuild_model`(모델 버전 변경), `semantic_relation_extraction`.

**`JobStatus`** 열거값과 전이

```
queued → leased → succeeded
           ├──→ retry_wait → queued
           ├──→ failed            (영구 실패)
           ├──→ paused            (일시 중단: 다음 체크포인트에서 멈춤)
           └──→ cancelled
queued | retry_wait ──(일시 중단 전파)──→ paused ──(재개)──→ queued
queued | retry_wait | paused ──(취소 전파)──→ cancelled
leased ──(임대 만료)──→ queued      (fencing_token 증가)
```

- **임대 조건:** `DocumentProcessingState.pause`가 있으면 `delete_document` 외의 작업을 임대하지 않고, 실행 중 작업은 다음 체크포인트에서 `paused`가 된다. 문서의 `approval_state`(3.13)가 `pending`·`rejected`이면 삭제 작업 외의 작업을 새로 임대하지 않는다. 이미 수행 중인 판별 결과가 뒤늦게 도착해도 유효한 기존 승인 대기·거부를 자동 해제하지 않는다(3.13). 승인되면 남은 작업을 다시 임대한다.

- 결과를 받는 저장소(4.5)가 쓰기마다 해당 작업의 유효한 임대·`fencing_token`을 확인하고 일치하지 않으면 거부한다(`STALE_WORKER`). 작업자 쪽 확인만으로 늦은 쓰기를 막았다고 보지 않는다. 외부 색인처럼 토큰을 강제할 수 없는 저장소의 늦은 쓰기는 게시 확정 전에 무효화한다. 무효화를 모든 필수 저장소에서 확인하기 전에는 그 게시를 확정하거나 `aborted`로 두지 않는다(4.2 `PublicationStatus`).
- 최종 반영(게시 확정·하위 문서 등록) 직전에 문서 삭제(수집 중단 포함)·일시 중단·승인 상태를 다시 확인한다. 취소·삭제·일시 중단은 `parent_job_id`를 따라 하위 작업에 전파한다.

**`ReprocessRequest`** — 재처리 요청 창구의 입력(구조 방안 11장).

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `document_id` | `DocumentId` | Y | |
| `region_ids` | `RegionId[]` | N | 생략 시 문서 전체 |
| `reason` | `query_time` \| `operator` \| `user_request` \| `policy_change` \| `model_version_change` \| `user_override` | Y | `user_request`는 파싱 결과 확인 후 사용자의 재파싱·재처리 요청 |
| `requested_by` | `{ actor: Actor, run_id?: RunId }` | Y | 질문 경로는 실행의 요청자와 `run_id`, 정책·모델 변경은 `system` |
| `data_policy` | `DataPolicy` (1.7) | N | 사용자 요청·질문에서 발생한 재처리는 요청의 정책을 전달하거나 `run_id`로 확인하여 문서 정책과 결합한다. 시스템 작업은 문서·운영 정책을 적용한다 |
| `requested_route` | `RouteId` | N | 사용자·운영자가 경로를 지정한 경우 |
| `from_step` | `assess_security` \| `extract` \| `build_model` \| `represent` \| `embed` | N | 다시 처리를 시작할 처리 단계. 생략하면 `extract`. 앞 단계의 유효한 결과는 재사용한다. `assess_security`는 내용이 같아도 현재 판별 지침으로 다시 판별하며, 결과는 "분류 결합과 승인 유지"를 따른다. 승인·거부 결정이 난 문서는 다시 판별하지 않고 결정 때의 판별을 쓴다(3.13) |
| `model_selection` | `ModelSelection` (1.10) | N | 이 재처리에 쓸 모델. `embedding`을 고르면 그 모델의 임베딩 공간 색인을 추가하며 기존 공간을 지우지 않는다(구조 방안 5.1 신규 모델 추가) |
| `page_ocr` | `PageOcr \| "auto"` | N | 쪽 읽기의 OCR 지정 변경(2.4 `PageOcr`). `scope = all`일 때만 |
| `source_reading` | `SourceReadingChange` | N | 텍스트 원본을 읽는 방식의 변경(2.4 `SourceReading`). 생략한 필드는 기존 지정을 유지하고 `"auto"`는 지정을 취소한다 |
| `scope` | `all` \| `unprocessed` | N | 생략하면 `all`(문서 전체). `unprocessed`는 활성 세대를 만든 추출의 파싱 계획에서 읽지 못했거나(`failed`) 읽지 않은(`deferred`) 쪽·이미지만 모델로 다시 읽는다(아래 "미처리 범위 재처리"). `region_ids`·`requested_route`·`model_selection`·`from_step`과 함께 쓸 수 없다 |

- 대기 중인 작업이 있을 때의 처리(대체·합침·유지)는 3.16 "대기 작업의 폐기"를 따른다. 응답은 `{ accepted: boolean, job_ids: JobId[], merged_into?: JobId }`다. 질문 경로는 결과를 기다리지 않는다.
- 재처리 요청을 하나의 작업으로 합쳐 새 모델 호출을 수행할 때는 결합 정책을 만족하고 실제 처리 조건이 같아야 한다. 이미 적법하게 생성된 불변 결과는 새 외부 전송이 발생하지 않고 현재 접근·보존·처리 조건을 만족하면 기존 재사용 규칙으로 활용할 수 있다. 재사용으로 새로운 외부 전송 금지를 우회하지 않는다.
- **미처리 범위 재처리 (`scope = unprocessed`, #57):** 모델 호출만 부분적으로 하고, 문서 모델 생성과 게시는 문서 전체 재처리와 같은 완전한 새 세대 방식이다. 임의의 영역 단위 재처리(`region_ids`)는 이 규칙에 들어 있지 않으며 계속 `CAPABILITY_UNAVAILABLE`이다.
  - **기준 세대:** 요청을 받을 때의 활성 세대와 그 세대를 만든 추출이 기록한 파싱 계획·단위 결과다. 마지막으로 실행한 작업이 아니다. 작업은 이 기준 세대를 고정해 쓰며, 그 사이 활성 세대가 바뀌면 새 활성 세대 기준으로 다시 판단한다.
  - **재사용:** 모델이 실제로 처리했다고 확인한 쪽·이미지의 결과만 재사용한다. 한 요청이 여러 쪽을 담았어도 확인된 쪽만 재사용하고 나머지는 다시 읽는다. 이전 작업의 실패 횟수·실패 확정 상태는 새 작업에 넘기지 않는다. 기존 성공 결과와 새로 성공한 결과는 이후 재처리에서도 함께 재사용된다. 같은 원본(`Document.file.sha256`)의 결과만 쓴다. 모델이 바뀐 것은 재사용을 막는 사유가 아니다. 전체 OCR 모드·DPI처럼 기존 판독 결과에 영향을 주는 조건을 바꾸는 요청은 `scope = all`로 받는다.
  - **재사용할 수 없을 때:** 요청을 받을 때는 기준 세대를 만든 추출의 작업 기록, 그 기록이 남긴 파싱 계획, 같은 원본인지만 확인하고, 없거나 다르면 `CAPABILITY_UNAVAILABLE`로 거부하며 사유를 오류 메시지에 밝힌다. 계획이 가리키는 저장된 판독 결과의 실제 존재는 요청 때 읽어 확인하지 않는다(결과마다 저장소를 읽는 일이 되고, 읽은 뒤에도 실행 전에 사라질 수 있다). 결과를 이어받는 실행 단계에서 없거나 읽을 수 없으면 그 작업이 같은 `CAPABILITY_UNAVAILABLE`로 실패하고, 활성 세대는 그대로 남는다. 어느 쪽이든 문서 전체 재처리로 바꿔 실행하지 않는다.
  - **대상 판정:** 미처리 범위가 남아 있고, 문서의 데이터 정책(1.7)을 만족하는 모델을 지금 쓸 수 있을 때만 대상이다. 외부 전송 거부 자체가 아니라 그 정책을 만족하는 모델의 유무로 정하며, 대상이 아니면 이유를 보인다.
  - **게시:** 일부만 성공해도 기존 성공 결과를 유지해 새 세대를 만들고 품질 게이트와 3.13의 보안 판별·승인을 그대로 따른다. 새로 확인된 범위가 하나도 없으면 새 세대를 게시하지 않고 기존 활성 세대를 유지한다. 재처리가 실패해도 기존 활성 세대가 계속 검색된다.
  - **병합·우선순위:** 기존 재처리와 같이 우선순위 100, 같은 요청 병합이며 병합 키에 `scope`가 들어간다.
  - **조회·일괄:** 미처리 범위와 수는 현재 활성 세대의 파싱 결과를 기준으로 문서 상태(`DocumentStatusView.reading`)와 문서 목록 필터로 보인다. 일괄 재처리는 운영자가 대상 문서를 고르면 문서별 `ReprocessRequest`(`reason = operator`, `scope = unprocessed`)를 등록하는 수동 동작이며, 자동 실행은 이 계약에 없다.
- 승인 상태가 `pending`·`rejected`인 문서의 재처리 요청은 `SECURITY_APPROVAL_REQUIRED`로 거부한다. 

### 3.13 보안 판별과 승인

구조 방안 3.9를 정한다. 판별 결과와 결정은 바꾸지 않는 기록이며, 문서의 현재 상태(`DocumentSecurityState`)는 기록에서 파생된다. 보안 분류, 판별 실행 상태, 승인 상태를 서로 다른 필드로 둔다.

**목적과 공통 원칙 (#51)**

- 보안 판별의 목적은 문서 분류에 따른 승인 필요 여부와 접근 결정이다. 정보 유출 방지를 목적으로 하지 않는다.
- 보안 판별과 외부 전송 정책(1.7 `DataPolicy`)은 별개다. 판별·승인 여부는 외부 전송 허용 여부를 바꾸지 않으며, 승인 전에도 문서·요청 정책이 허용하는 파싱·처리를 한다. 승인으로 외부 전송 금지를 풀지 않는다.
- 승인 단위는 문서다. 승인 필요 여부는 판별 결과(분류)와 업로더 역할로 정한다(아래 승인 필요 판정). 판별하지 않은 범위가 있다는 사실만으로 승인 대기로 전환하지 않는다. 판별하지 않은 범위는 `assessment_coverage`에 기록하고 보여 주는 정보다.
- 수동 승인의 효력은 같은 원본 파일(`Document.file.sha256`) 전체에 미친다. 같은 원본을 다시 파싱·추출·색인하여 생긴 내용을 이유로 다시 승인을 요구하지 않는다.
- 승인·거부 결정의 대상은 문서와 그 원본 파일이다. 문서의 원본 파일은 바뀌지 않으며, 다른 파일(개정본 포함)은 다른 `Document`(2.2)이므로 이전 결정을 물려받지 않고 새로 판별·승인한다. 결정(`approved`·`rejected`)이 난 문서는 다시 판별하지 않으며, 결정은 관리자만 바꾼다. 결정이 없는 문서는 판별에 보내는 내용이 달라지면 다시 판별한다(아래 `document` 방식의 재사용).
- 승인 대기·거부 문서는 신규 게시와 검색 제공을 하지 않는다(4.9 판정 3). 기존 접근 권한, 소유권, 원본 열람·다운로드 규칙(4.9)은 판별 방식과 관계없이 유지한다.

**`SecurityAssessmentMode`** 열거값 — 판별 방식. 운영 설정 `SecurityAssessmentSettings.mode`로 정한다.

| 값 | 판별 대상과 시점 | 질문·열람 시점 | 상태 |
|---|---|---|---|
| `disabled` | 자동 판별을 하지 않는다. 판별 기록이 없는 문서에는 생략 기록을 남긴다(아래 `disabled` 방식) | 판별하지 않는다 | 구현 |
| `document` | 문서 버전(원본 파일) 단위. 추출이 세대를 구성한 뒤, 게시 전에 문서 내용 전체를 판별한다(아래 `document` 방식) | 판별하지 않는다. 승인 상태와 접근 판정(4.9)만 확인한다 | 구현, 기본값 |

**`SecurityClassification`** 열거값: `general`(일반), `sensitive`(보안), `undetermined`(미확정). 등급을 더 나누지 않는다.

**`SecurityAssessment`** — 판별 실행 하나의 결과. 문서 전체를 나눠 보내더라도 기록은 문서 버전마다 하나다.

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `assessment_id` | `SecurityAssessmentId` | Y | |
| `document_id` | `DocumentId` | Y | |
| `trigger` | `upload` \| `reprocess` | Y | 업로드, 재처리 |
| `mode` | `SecurityAssessmentMode` | Y | 이 기록을 만든 판별 방식. 판별을 실행한 시점의 설정 |
| `target` | `{ generation: Generation \| null, source_sha256: string \| null, input_hash: string \| null, items: { source_range: SourceRange, evidence_kind: EvidenceKind, content_hash: string, subject?: AssessmentSubject }[] }` | Y | 판별한 세대, 원본 파일 해시, 판별에 보낸 내용의 해시(`document` 방식의 재사용. 생략 기록은 `null`)와 실제로 판별한 원본 범위·근거 종류·내용 해시와 내용 단위(`subject.kind = content_unit`). 기록 하나가 문서 버전 전체의 판별이다. 생략 기록은 `items`가 빈 목록이다 |
| `execution_status` | `succeeded` \| `failed` \| `skipped` | Y | 실행 결과. 분류와 별개. `skipped`는 `disabled` 방식의 생략 기록이다 |
| `classification` | `SecurityClassification \| null` | Y? | `target` 범위의 판별 결과. `failed`·`skipped`면 `null` |
| `provenance` | `Provenance` (1.4) | Y | 판별 출처(`model_generated`)와 결과 전체의 확실성(`confidence`) |
| `findings` | `SecurityFinding[]` | Y | 보안 요소. 없으면 빈 목록 |
| `criteria` | `{ base_version: string, additional_instructions_version: string \| null }` | Y | 적용한 기본 판별 지침 버전과 추가 판별 지침 버전. 추가 지침이 없으면 `null` |
| `model` | `ModelUsage \| null` (1.10) | Y? | `TaskType.security_assessment`로 고른 모델 |
| `error` | `Error` | N | `failed`일 때 필수 |
| `previous_assessment_id` | `SecurityAssessmentId` | N | 같은 문서의 직전 판별(재처리가 이어받은 기록) |
| `requested_by` | `Actor` | Y | 업로드 판별은 업로더, 재처리는 요청자 |
| `assessed_at` | `timestamp` | Y | |

**`AssessmentSubject`**: `{ kind: unit_label | content_unit, element_id?: ElementId, element_ids?: ElementId[] }`. 판별 항목이 어떤 대상인지(원본 범위·내용 해시와 구분). `unit_label`은 원본 단위의 이름, `content_unit`은 함께 판별한 내용 단위(섹션이면 `element_id`, 단위에 든 요소는 `element_ids`)다.

**`SecurityFinding`**: `{ category: string, reason: string, source_locations: SourceLocation[], confidence: number | null, provenance: Provenance }`. `category`는 판별 지침이 정한 값이다. 원문 발췌는 저장하지 않고 원본 위치로 연결한다. `provenance.origin`은 `model_generated`다.

**`ApprovalState`** 열거값: `not_evaluated`(판별 전), `not_required`, `pending`, `approved`, `rejected`.

**`DocumentSecurityState`** — 문서의 현재 보안 상태(`Document.security`).

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `classification` | `SecurityClassification \| null` | Y? | 판별 결과들의 결합(아래). 판별 전이면 `null` |
| `assessment_coverage` | `Completeness` (1.5) | Y | 현재 문서 내용 중 판별한 범위. 아직 판별하지 않은 내용(업로드 판별 뒤 확보한 내용, 아직 추출하지 않아 판별할 수 없는 이미지 속 글자, 표본만 남은 큰 표의 나머지 행 등)이 있으면 `partial`이며 `unconfirmed_ranges`에 그 범위를 둔다. 판별한 범위에서 보안 요소가 없다는 것을 문서 전체의 결과로 쓰지 않는다. `complete`가 아니어도 기본 게시를 막지 않으며 승인 대기 조건도 아니다(#51). `disabled` 방식의 생략 기록만 있는 문서는 `unknown`이다 |
| `assessment_state` | `pending` \| `running` \| `succeeded` \| `failed` \| `skipped` | Y | 가장 최근 판별 실행의 상태. `skipped`는 `disabled` 방식으로 판별을 생략했다는 뜻이며 판별 완료가 아니다 |
| `latest_assessment_id` | `SecurityAssessmentId \| null` | Y? | |
| `approval_state` | `ApprovalState` | Y | |
| `approval_basis_assessment_ids` | `SecurityAssessmentId[]` | Y | 현재 승인 상태를 판정할 때 근거로 삼은 판별 결과. 판별 전이면 빈 목록 |
| `state_version` | `integer` | Y | 바뀔 때마다 1 증가. 승인 결정의 기대값, 캐시 재검증, 색인 접근 속성 갱신 비교에 쓴다 |
| `updated_at` | `timestamp` | Y | |

**승인 필요 판정** — 코드가 판정한다(구조 방안 3.9). 업로더의 권한은 `Document.owner.role`(업로드 당시 역할, 2.4)로 정한다(1.7).

| 판별 결과 | 업로더 역할에 `document_approval` 있음 (Admin·팀장) | 없음 (User) |
|---|---|---|
| 성공, `general` | `not_required` | `not_required` |
| 성공, `sensitive` | `not_required` | `pending` |
| 성공, `undetermined` | `pending` | `pending` |
| 실패 | `pending` | `pending` |

- 위 표는 판별 방식과 관계없이 같다. 판별 결과가 아닌 사실(판별하지 않은 범위가 있음, 개요 생성 실패 등)로 승인 대기로 전환하지 않는다. `disabled` 방식의 생략은 판별 결과가 아니며 아래 `disabled` 방식 규칙을 따른다.

**분류 결합과 승인 유지** — 판별 결과를 기록할 때 다음 순서로 `DocumentSecurityState`를 갱신한다. `document` 방식의 분류는 아래 `document` 방식 규칙이 정하되, 아직 게시되지 않은 재처리 세대의 판별은 서빙 중인 세대의 `classification`을 더 엄격하게만 바꾸고 완화하지 않으며(승인 판정은 판별 시점에 그대로 적용) 그 분류는 세대가 게시될 때 상태가 된다. 판별 결과 기록과 상태 갱신은 한 번에 반영한다(`SecurityStore.record_assessment`, 4.5).

1. **결합:** `classification`은 성공한 판별 결과들 중 가장 제한적인 값이다(`general` < `undetermined` < `sensitive`). 재시도 후의 최종 실패는 결합에서 `undetermined`로 다룬다. 일부 범위의 결과로 분류를 낮추지 않는다.
2. **실패·미확정 우선:** 새 판별이 최종 실패이거나 `undetermined`면, 기존 분류에 관계없이 위 표의 해당 행을 적용해 `pending`으로 둔다. 분류가 이전과 같아도 생략하지 않는다.
3. **결정 전 승인 판정:** 승인·거부 결정이 없는 문서(`not_evaluated`, `not_required`, `pending`)는 새 판별의 결합한 분류에 위 표를 적용하고, 그 판별이 `approval_basis_assessment_ids`가 된다.
4. **결정 후:** `approval_state`가 `approved`·`rejected`인 문서는 다시 판별하지 않는다. 재처리(`from_step = assess_security` 포함)와 읽기 지정 변경은 결정 때의 판별을 그대로 쓰고(판별 범위는 `document` 방식의 재사용 규칙), 저장 경계는 결정 뒤에 도착한 판별 기록(결정 전에 시작해 늦게 끝난 것 포함)을 받지 않는다(`SECURITY_ALREADY_DECIDED`). `classification`·`approval_state`·`approval_basis_assessment_ids`는 결정 때의 근거 그대로다.

- 실패·미확정 후 승인된 문서의 `classification`은 결합 규칙에 따라 `undetermined` 또는 `sensitive`로 남으므로, 이전 분류가 `general`이었어도 4.9 판정 4의 제한을 받는다.
- 일시적인 모델 호출 실패는 기존 재시도 규칙(작업 재시도 3.12)으로 다시 실행한다. "최종 실패"는 재시도를 다 한 뒤의 실패다. 실패를 기록만 하고 다음 검색 때 다시 시도하는 방식으로 두지 않는다.
- `approved`·`rejected`는 관리자의 결정으로만 바뀐다. 대기 시간으로 상태를 바꾸지 않는다.

**`SecurityDecision`** — 승인·거부 결정. 바꾸지 않는 기록이다.

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `decision_id` | `SecurityDecisionId` | Y | |
| `document_id` | `DocumentId` | Y | |
| `assessment_ids` | `SecurityAssessmentId[]` | Y | 결정 대상 판별 결과와 그 판별 범위·내용. 결정 시점의 `approval_basis_assessment_ids`와 같아야 한다 |
| `expected_state_version` | `integer` | Y | 결정할 때 본 `DocumentSecurityState.state_version` |
| `decision` | `approved` \| `rejected` | Y | |
| `reason` | `string` | Y | 결정 사유 |
| `decided_by` | `Actor` | Y | 권한에 `document_approval`이 있는 사용자 |
| `decided_at` | `timestamp` | Y | |

- 결정은 문서가 삭제되지 않았고 `approval_state`가 `pending`·`approved`·`rejected`이며 `decision`이 현재 상태와 다르고 `assessment_ids`와 `expected_state_version`이 현재 값과 같을 때만 받는다. 관리자는 같은 근거에 대해 승인을 거부로, 거부를 승인으로 바꿀 수 있으며 결정마다 `SecurityDecision`이 남는다. 이 조건과 결정 기록·상태 변경은 같은 쓰기 경계에서 검사한다. 아니면 `SECURITY_DECISION_STALE`이다.
- `approved`면 `assessing_security` 단계의 문서는 멈춘 단계부터 재개하고(유효한 중간 산출물 재사용), 이미 게시된 세대가 있는 문서는 접근 판정(4.9)을 다시 통과한다. 승인은 게시 완료나 공개를 뜻하지 않는다.
- `rejected`면 다음 처리 단계로 진행하지 않고 검색되지 않는다. 승인을 거부로 바꾼 경우에도 같으며, 그때 끝나지 않은 재처리는 취소한다(거부를 승인으로 바꿔도 되살리지 않으며 필요하면 다시 요청한다). 문서 삭제는 3.14로 요청한다.

**`SecurityAssessmentSettings`** — 보안 판별 설정. 설정 API(10.1의 설정 접근 확인)로 바꾸며, 일반 요청의 `ModelSelection`으로 바꿀 수 없다(1.10).

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `base_instructions_version` | `string` | Y | 시스템 기본 판별 지침의 버전. 지침 내용은 제품이 정하며 설정으로 바꾸지 않는다 |
| `additional_instructions` | `string \| null` | Y? | 기업·업무별 판별 기준을 보완하는 추가 지침. 없으면 `null` |
| `additional_instructions_version` | `string \| null` | Y? | 추가 지침을 저장할 때마다 바뀐다 |
| `mode` | `SecurityAssessmentMode` | N | 판별 방식. 기본값 `document`. 저장한 설정이 없으면 `document`다 |
| `updated_by` | `Actor` | Y | |
| `updated_at` | `timestamp` | Y | |

- 판별 모델은 `TaskModelDefault(security_assessment)`(1.10)로 지정한다.
- 추가 지침은 기본 지침 뒤에 판단 기준으로만 덧붙인다. 판별 결과의 형식은 시스템이 정하며, 코드는 정해진 형식을 벗어난 출력을 판별 실패로 처리한다. 추가 지침으로 승인 필요 판정·접근 판정을 바꾸지 않는다.
- 지침이 바뀌어도 기존 문서를 자동으로 다시 판별하지 않는다. 기존 판별 기록은 그대로 두며, 필요하면 기존 재처리(3.12)를 쓴다.
- 설정 저장은 기존 설정 개정 기록에 남으며(변경자·시각), 판별 방식 변경도 같다. 판별은 판별을 시작하는 시점의 방식을 따르고 그 방식을 기록(`SecurityAssessment.mode`)에 남긴다. 실행 중인 판별은 시작할 때의 방식으로 끝낸다.

**`document` 방식** (#51)

- **시점과 순서:** 1차 처리는 `inspect → extract → publish`다. 추출 작업이 세대를 구성하고 봉인한 뒤, 게시 작업을 만들기 전에 문서를 판별한다. 승인이 필요하면 문서는 `assessing_security` 단계(3.1)에서 결정을 기다리며 게시 작업은 결정 전까지 실행되지 않는다(3.12 임대 조건). 승인이 불필요하거나 승인되면 게시한다. 품질 게이트(3.1 `held_for_review`)는 판별과 별개로 적용한다.
- **대상:** 판별 대상은 문서 버전(원본 파일) 하나다. 문서 모델 요소의 내용을 문서 개요·섹션 요약(2.10, 5.1)과 같은 단위 분할(섹션 또는 연속한 요소 묶음, 빈틈·겹침 없음)로 나누어 단위마다 판별 모델에 보낸다. 단위 안의 내용은 함께 판별하므로 단위 안에서 함께 드러나는 민감성도 판별한다. 개요·요약 텍스트는 판별 대상이 아니다.
- **표:** 표는 실제 표 내용으로 판별한다. 열 머리글(병합 셀 문맥 포함)과 앞 50행(`DOCUMENT_TABLE_ROWS`)의 실제 셀 값(표시값과, 다르면 저장값)을 보내고, 읽는 곳과 행을 세는 기준은 2.10과 같다(원본 셀 층, 원본 격자의 데이터 행; 작은 표와 큰 표에 같다). 그 뒤에 행이 더 있으면 생략 표시(`…`와 생략한 행 수)를 붙인다. 검색용 표 요약(행·열 수, 열 이름·자료형, 대표값)은 판별 입력으로 쓰지 않는다. 데이터셋 표와 일반 표(PDF·DOCX 등)에 같다. 생략한 행은 그 표의 행 범위(`ElementRef`와 `row_range`)로 `assessment_coverage`의 `unconfirmed_ranges`에 남긴다. 표 전체 행을 판별하지 않는다.
- **호출:** 판별은 `TaskType.security_assessment` 모델을 모델 결정 규칙(1.10)과 문서·요청 정책 결합으로 고르는 별도 호출이다. 개요 생성 모델·정책과 묶지 않는다. 판별 지침·출력 형식·형식 검증은 아래 판별 실행 규칙과 같다. 단위를 한 호출에 넣을 수 없어 공급자가 거부하면 그 단위를 판별 단위(문단·표 행)로 나누어 판별하며, 나눈 조각 중 하나라도 `sensitive`면 그 단위는 `sensitive`이고 아니면 그 단위의 판별은 실패다(조각 사이를 함께 판별하지 못했으므로).
- **결과 결합:** 문서의 분류는 단위 결과를 규칙으로 합친 값이다. 모델에게 문서 전체 분류를 다시 묻지 않는다. 가장 제한적인 값(`general` < `undetermined` < `sensitive`)이며, 단위 하나라도 `sensitive`면 `sensitive`다. `sensitive` 단위 없이 최종 실패한 단위가 있으면 판별은 `failed`이고, 판별할 내용이 없으면 `failed`(`SECURITY_CONTENT_UNAVAILABLE`)다. 둘 다 승인 대기다(위 표). 판별하지 않은 범위가 있는 것과 문서의 성격을 판단하지 못한 것(`undetermined`·실패)은 구분하며 후자만 승인 대기로 이끈다.
- **판별 범위:** `assessment_coverage`는 실제로 판별에 성공한 내용만 판별한 범위로 기록한다. 현재 세대가 추출한 범위와 판별에 성공한 범위를 구분한다. 결과가 없는 단위(호출 실패·입력 초과), 단위로 보내지 않은 내용, 표의 생략한 행, 읽지 못한 내용(그림 등)은 판별하지 않은 범위다. `sensitive`로 확정한 판별에서도 결과가 없는 단위는 판별하지 않은 범위다. 판별을 재사용한 세대에서는 현재 세대의 단위 가운데 재사용한 기록에 같은 내용 해시로 있는 단위만 판별한 범위다. 결정이 난 문서와 `disabled` 방식의 재처리에서 새로 나오거나 달라진 내용은 판별하지 않은 범위로 남는다(다시 판별하지 않고 승인도 유지한다). 생략 기록만 있는 문서는 다시 처리해도 `unknown`이다. 판별 범위는 기록의 정확성을 위한 것이며 승인 대기 조건이 아니다.
- **기록:** 문서 버전의 판별 하나를 `SecurityAssessment` 하나(`mode = document`)로 기록한다. 보안 요소(`findings`)는 모든 단위의 것을 원본 위치와 함께 담는다. 상태의 `classification`은 가장 최근의 유효한 `document` 판별의 분류다. 문서 전체의 판별이므로 이전 `document` 판별을 대체하며, 결합 1의 "일부 범위의 결과로 분류를 낮추지 않는다"는 적용하지 않는다. 승인 상태는 위 「분류 결합과 승인 유지」 3·4를 따른다.
- **재판별 시점:** 문서를 다시 판별하는 경우는 셋뿐이다. (1) 판별 방식 설정이 바뀌어 판별이 필요해진 경우(아래 방식 전환), (2) 이미 판별한 문서의 내용이 바뀐 경우: 승인·거부 결정이 없는 문서를 다시 처리(재파싱·재처리·읽기 지정 변경)하여 판별에 보내는 내용이 달라졌거나(아래 재사용. 원본 파일이 다르면 다른 `Document`의 최초 판별이다) 사용자가 직접 입력한 내용(`manual_review`, 예: OCR이 읽지 못한 그림의 설명)이 추가·변경된 경우 — 입력한 내용은 제공되기 전에 판별한다, (3) 사용자가 요청한 경우(재처리 `from_step = assess_security`, 3.12). 승인·거부 결정이 난 문서는 (1)·(3)에 해당해도 다시 판별하지 않는다(결합 4).
- **재사용:** 판별에 보내는 내용이 같으면 기존 판별을 다시 쓴다. *판별에 보내는 내용*은 그 세대에서 만든 모든 판별 항목(단위의 제목 경로와 본문, 그 밖의 텍스트, 원본 단위 이름; 표는 위의 행)의 `content_hash`(근거 종류와 보낼 텍스트)를 중복을 포함해 정렬한 목록이며, 그 해시를 판별 기록의 `target.input_hash`에 남긴다. 판별 결과를 얻지 못한 항목도 보낸 내용이다. 순서·원본 위치·요소 식별자만 다르면 같은 내용이고, 항목이 새로 나오거나 사라지거나 글자가 하나라도 달라지면 다른 내용이다(임계값이나 유사도로 판단하지 않는다). 승인·거부 결정이 없는 문서(`pending`, `not_required`)는 가장 최근 `document` 판별(성공 또는 최종 실패)의 `input_hash`가 현재와 같으면 그 판별과 승인 상태를 유지하고, 다르면 다시 판별한다(결합 3). 결정이 난 문서는 내용이 달라져도 다시 판별하지 않는다(결합 4). 지침이 바뀌어도 자동으로 다시 판별하지 않는다.
- **질문·열람 시점:** 판별 모델을 호출하지 않는다. 접근 판정(4.9 판정 1–5)을 통과한 게시 문서의 내용은 개별 판별 기록을 제공 조건으로 쓰지 않는다.
- **동시 실행과 재시도:** 같은 문서 버전의 판별은 문서 단위 임대 하나로 한 번만 실행한다. 임대를 얻은 뒤 재사용할 확정 판별이 생겼는지 다시 확인하며, 결과는 그 임대의 토큰으로 검증하여 기록한다. 일시 오류는 작업 재시도(3.12)로 다시 하며, 마지막 시도가 최종 실패를 기록한다.

**`disabled` 방식** (#51)

- 판별 기록이 없는 문서는 자동 판별을 하지 않고 생략 기록(`execution_status = skipped`, `mode = disabled`, `classification = null`, 빈 `findings`)을 남긴다. 상태는 `assessment_state = skipped`, `classification = null`, `assessment_coverage = unknown`, `approval_state = not_required`이며 승인 대기 없이 처리·게시한다. 판별하지 않은 문서를 `general`이나 판별 완료로 기록하지 않는다.
- 이미 판별 기록이 있는 문서(판별·승인·거부)는 그 상태와 기록을 유지한다. 재처리에서도 새로 판별하지 않는다. 같은 원본 파일의 `document` 판별 기록이 있으면 재처리한 세대의 판별 범위는 재사용 규칙(위 판별 범위)대로 정한다. 그런 기록이 없으면(생략 기록만 있는 문서) 상태의 판별 범위도 그대로 둔다. 판별 방식이 바뀌었다는 이유로 기존 판별 상태를 바꾸지 않는다.
- 질문·열람 시점에도 판별하지 않는다.

**방식 전환**

- `disabled` → `document`: 가장 최근 판별 기록이 생략 기록인 문서를 모두 재판별한다(시스템 재처리, `from_step = assess_security`, 사유 `policy_change`). 설정 저장과 같은 트랜잭션에서 지금 재처리할 수 있는 문서의 재판별 작업을 등록하므로, 설정만 바뀌고 등록이 빠지지 않는다. 그때 처리 중이던 문서(처리 작업이 남은 문서)는 그 처리가 끝나는 시점(작업이 완료되거나 최종 실패하여 문서에 남은 작업이 없게 된 때)에 같은 조건을 다시 확인하여 등록한다. 재판별이 끝나기 전까지 그 문서의 상태는 바뀌지 않으며 판별 완료로 보지 않는다(`assessment_state = skipped`). 재판별 결과는 `document` 방식 규칙을 따른다. 등록 여부는 판별 단계의 결과와 끝난 작업의 종료 결과로 정하며, 이미 있는 기록(판별 기록, 작업 기록)으로 확인한다.
  - 판별 기록(성공 또는 최종 실패)이 있으면 등록하지 않는다(재판별이 필요 없다).
  - 판별 단계를 거쳤지만 그때 방식이 `disabled`여서 판별하지 않았으면(생략 기록이 그대로면) 등록한다. 판별 단계는 추출 작업 안에 있으므로, 추출 작업이 완료된 뒤의 후속 게시 작업이 완료되거나 실패해도 같다.
  - 일반 처리 작업(최초 처리, 사용자 재처리)이 판별 전에 실패로 끝났으면 등록한다.
  - 자동 재판별 작업 자체(판별 단계를 담은 추출 작업)가 실패로 끝났으면 등록하지 않는다. 같은 실패가 반복 등록되는 것을 막기 위해서다. 그 문서는 `skipped`(판별하지 않은 문서)로 남고 재처리 상태는 실패로 보이며, 사용자가 재처리(`from_step = assess_security`, 3.12)로 다시 판별한다.
- `document` → `disabled`: 기존 문서의 판별·승인·거부 상태를 유지한다.

**판별 실행 규칙** (방식 공통)

- 모든 판별은 `TaskType.security_assessment` 모델을 모델 결정 규칙(1.10)으로 고르며, 문서·요청의 `DataPolicy`를 결합해 적용한다. 문서 자체의 정책과 설정으로 고를 모델이 없으면 `execution_status = failed`다. 실제 판별의 최종 실패·미확정은 기존 승인 규칙을 따른다. 판별 요청에는 현재 `SecurityAssessmentSettings`의 지침과 버전을 쓴다.
- **하위 문서:** 하위 문서마다 따로 판별·승인한다. 상위 문서의 승인 상태를 상속하지 않는다.

**판별 결과의 열람:** `SecurityAssessment`·`SecurityDecision`은 `document_approval` 권한 사용자만 관리 경로(4.9)로 본다. 문서 소유자는 보안 판별 정보 중 자기 문서의 `assessment_state`·`approval_state`만 본다. 원본 자체의 열람·다운로드는 4.9의 별도 원본 제공 규칙을 따른다. 일반 검색 경로는 이 정보를 쓰지 않는다.

### 3.14 수집 실행 제어

구조 방안 4.5를 정한다. 제어는 문서 단위다.

**`DocumentControlAction`** 열거값과 조건

| 값 | 받는 상태 | 결과 |
|---|---|---|
| `cancel` | `deleting`·`deleted`를 뺀 모든 단계 | 문서 삭제 절차(4.6)와 같다. `phase → deleting`. 되돌릴 수 없다 |
| `pause` | `uploaded`·`inspecting`·`assessing_security`·`extracting`·`refining`, 정밀 처리 작업이 대기 중인 `basic_published`. 승인 상태가 `pending`·`rejected`인 문서는 제외 | `pause` 설정, 대기 작업 `paused`, 실행 중 작업은 다음 체크포인트에서 `paused`(3.12). 보안 판별도 멈춘다 |
| `resume` | `pause`가 있음 | `pause` 해제, `paused` 작업을 `queued`로 |
| `retry` | `phase = failed` | `phase → inspecting`, 새 작업 등록. 유효한 체크포인트와 원시 산출물은 재사용(`page_ocr`를 바꾸면 다른 조건의 쪽 읽기 결과는 재사용하지 않는다). 본문에 `page_ocr`(`PageOcr`, 2.4)를 담으면 같은 방식으로 문서의 지정값을 바꾼다. 본문에 `source_reading`(`SourceReadingChange`)을 담으면 다시 읽기 전에 문서의 지정값을 바꾼다. 인코딩·구분자를 판별하지 못해 실패한 문서가 지정값으로 다시 처리되는 경로다. 실패 문서에는 게시된 세대가 없으므로 지정값이 바로 문서의 값이 된다 |

- 재처리는 `ReprocessRequest`(3.12)로 받는다.
- 판정 순서: (1) 승인 상태가 `pending`·`rejected`이고 요청이 `pause`·`resume`·`retry`·재처리이면 `SECURITY_APPROVAL_REQUIRED`. 승인 대기·거부 문서에서 받는 제어는 `cancel`뿐이며, 승인·거부는 3.13의 승인 결정으로 한다. (2) 그 외에 위 표의 받는 상태가 아니면 `CONTROL_NOT_ALLOWED`.
- **요청 허용:** 수집 제어는 변경 요청이며 4.9 "변경 요청"을 따른다.
- **기록:** **`DocumentChangeEvent`**: `{ event_id: string, document_id, action: DocumentControlAction | reprocess | set_tags | set_access_tags | set_revision | persist, requested_by: Actor, requested_at: timestamp, accepted: boolean, error?: Error }`. 수집 제어와 문서 속성 변경(10.2의 태그·접근 태그·개정·영구 전환)을 모두 기록하며 거부된 요청도 기록한다. 보안 결정은 `SecurityDecision`, 사용자 수정은 `Override`가 기록한다.
- **중단 후 재요청:** 같은 파일을 다시 올리면 새 `DocumentId`의 새 수집이다. 기존 중복 검사(`DUPLICATE_DOCUMENT`)는 `deleting`·`deleted` 문서를 비교 대상에서 뺀다. 중단된 수집을 재개하지 않는다.
- **늦은 결과:** 중단 이후 도착한 작업 결과는 `fencing_token`(3.12)과 `deleted_at`(4.1) 확인으로 거부되어 문서·게시를 다시 만들지 못한다.

### 3.15 수집 오류 코드

| 코드 | 범주 | 뜻 |
|---|---|---|
| `ENCRYPTED_FILE` | `unsupported` | 암호 문서(기존 코드) |
| `INVALID_FORMAT` | `invalid_request` | 형식 판별 실패·미지원 형식(기존 코드) |
| `UPLOAD_LIMIT`, `ARCHIVE_LIMIT` | `limit_exceeded` | 업로드·압축 해제 상한(기존 코드) |
| `DISTRIBUTION_RESTRICTED` | `unsupported` | HWP 배포용 문서 |
| `CONVERSION_TIMEOUT` | `timeout` | 구형 형식 변환이 시간 상한을 넘김(3.6). 문서 실패(`extraction_limit_exceeded`), 다시 시도할 수 있다 |
| `CONVERTER_UNAVAILABLE` | `unavailable` | 변환기에 연결할 수 없거나 변환기가 결과 없이 중단됨(3.6). 작업을 백오프로 재시도하고, 시도를 다 쓰면 문서 실패(`provider_unavailable`) |
| `POLICY_INVALID` | `invalid_request` | 라우팅 정책 적재 검사 실패 |
| `STALE_WORKER` | `conflict` | 임대가 회수된 작업자의 늦은 결과 |
| `TYPE_BUNDLE_INVALID` | `invalid_request` | 유형 묶음 등록 검사 실패 |
| `SECURITY_APPROVAL_REQUIRED` | `conflict` | 승인 대기·거부 문서를 다음 처리 단계로 진행시키거나 그 세대를 활성화하려 함 |
| `SECURITY_DECISION_STALE` | `conflict` | 3.13의 결정 조건에 맞지 않는 결정. 문서가 삭제됨, `approval_state`가 `pending`·`approved`·`rejected`가 아님, `decision`이 현재 상태와 같음, `assessment_ids`·`expected_state_version`이 현재 값과 다름 |
| `SECURITY_ALREADY_DECIDED` | `conflict` | 승인·거부 결정이 난 문서에 뒤에 도착한 판별 기록(3.13) |
| `CONTROL_NOT_ALLOWED` | `conflict` | 현재 단계에서 받을 수 없는 수집 제어, 또는 처리 중인 문서의 접근 권한 변경(4.9 처리 중 접근 권한 변경) |

- 변환기가 결과를 만들지 못한 파일은 기존 `INVALID_DOCUMENT`(`corrupted`)이다. 변환기는 암호와 손상을 구분하지 못한다. 암호는 업로드 검사에서 `ENCRYPTED_FILE`로 거부한다.
- 기존 공급자 오류 코드(`PARSER_*`, `VISUAL_*`, `EMBED_*`)는 유지하고, 구현의 오류 등록표에서 코드마다 범주를 하나씩 부여한다.

### 3.16 미판별 항목과 보조 판정 (#23)

파싱·분석이 끝난 뒤 판별하지 못했거나 판별할 수 없는 지점을 **미판별 항목**으로 남기고, LLM에 질의해 답을 반영한다. 2차 정밀 처리(3.12 `refine_region`, `ProcessingPhase.refining`)의 한 종류이며 별도 처리 체계를 두지 않는다.

**두 단계.** 각각 켜고 끈다. 순서는 A → B다.

| 단계 | 질의에 주는 것 | 하는 일 |
|---|---|---|
| `a` 자동 교정 | 항목의 영역 이미지와 글 | 구조 판정, 글자 교정, 오탈자 추천 |
| `b` 품질 개선 | 항목의 글 흐름(이미지 없음) | 줄 바꿈·띄어쓰기, 쪽 경계의 이어짐 |

**글의 출처** — 읽기가 선언하는 값이며 글 내용으로 추정하지 않는다. `TextSource`: `file`(파일의 글자를 직접 읽음. 원본 직접 읽기, PDF 텍스트층과 그 글자로 만든 표), `image_reading`(이미지를 보고 읽음. OCR·VLM·문서 분석). 한 문서에 둘이 섞일 수 있다. 파일에 이미 들어 있는 보이지 않는 OCR 층은 `embedded_ocr`이다. 작성자가 쓴 글이 아니라 그림을 미리 읽은 결과이므로 글자 교정 대상이며, 쪽 안의 자리는 믿을 수 없어 **쪽 전체 이미지**와 대조한다.

**`UnresolvedKind`**

| 값 | 단계 | 만드는 조건(읽기의 선언) | 답 |
|---|---|---|---|
| `table_structure` | a | 모델이 추정한 격자의 표, 격자를 만들지 못해 글로 남은 표 | 확인(`confirmed`) 또는 고친 셀 목록 |
| `heading_role` | a | 원본이 제목 여부·수준을 말하지 않은 제목 | `heading`(수준) \| `body` |
| `unplaced_text` | a | 읽기 흐름에서의 자리를 모르는 글(2.5 `paragraph_bounds` 없음) | 앞 요소 지정 \| 흐름 밖 |
| `unlinked_note` | a | 규칙(2.9)으로 연결하지 못한 캡션·각주 | 대상 요소 \| 대상 없음 |
| `reading_disagreement` | a | 정밀 분석 답이 텍스트층의 글을 다 담지 않은 쪽 | 어느 읽기가 원본과 같은지 |
| `transcription` | a | `image_reading` 글의 영역마다, `embedded_ocr` 글은 쪽마다 하나. 이미지 분석은 확신도를 주지 않으므로 오독 지점을 미리 가를 수 없다 | 고친 글 \| 그대로 |
| `line_break` | b | `unstated` 본문 글 안의 줄 바꿈 | 고친 글(아래 검사) |
| `page_boundary` | b | 5.4의 경계 문맥이 있는 본문 쌍 | `continues`(사이에 공백을 두는지 `space` \| `none`) \| `separate` |

모든 종류의 답에 `undetermined`가 있다. 답하지 못한 항목은 미판별로 남고 원래 결과가 유지된다.

**`UnresolvedItem`** — 세대를 만들 때 함께 저장한다. 단계가 꺼져 있어도 만든다.

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `item_id` | `string` | Y | `region_key`·`kind`·영역 안 위치에서 만든 안정 키 |
| `document_id` | `DocumentId` | Y | |
| `generation` | `Generation` | Y | |
| `stage` | `a` \| `b` | Y | |
| `kind` | `UnresolvedKind` | Y | |
| `source_unit_id` | `SourceUnitId` | Y | |
| `region_key` | `string` | Y | 3.5 |
| `input_hash` | `string` | Y | 질의에 쓰는 영역 입력의 해시 |
| `element_ids` | `ElementId[]` | Y | 대상 요소 |
| `source_location` | `SourceLocation` | Y | 1.3 |
| `text_source` | `TextSource` | Y | |
| `text` | `string` | Y | 질의 대상 문자열 |
| `detail` | 종류별 구조 | Y | 예: 표의 셀 목록, 경계 앞뒤의 글 |
| `state` | `open` \| `resolved` \| `undetermined` \| `failed` | Y | |

**질의와 답** — 항목을 하나씩 보내지 않고 **묶어서** 등록 모델을 `model_gateway`로 호출한다. `a`는 쪽(원본 단위)의 이미지와 그 쪽의 모든 항목을 한 요청에 담고, `b`는 글만이므로 모델의 입력 한도 안에서 여러 쪽의 항목을 순서대로 한 요청에 담는다. 모델이 한 요청에 이미지를 여러 장 받으면 `a`도 여러 쪽을 묶는다. 요청은 `{ items: [{ item_id, kind, text, detail, context }], images? }`, 응답은 `{ answers: [{ item_id, verdict, value? }] }`다. 요청하지 않은 `item_id`는 버리고, 답이 없거나 형식이 틀렸거나 목록에 없는 `verdict`인 항목은 `failed`다. 다른 항목의 답은 그대로 쓴다. 값을 추측해 채우지 않는다. 사용한 모델과 입력 해시는 처리 이력(3.8)에 남기고, 같은 `input_hash`·모델·지시문의 답은 다시 호출하지 않고 쓴다.

**답의 재사용.**
- **같은 입력:** `input_hash`가 같고, `a`는 함께 보내는 이미지도 같아야 한다. 이미지가 달라진 답은 다른 입력에 대한 답이므로 적용하지 않는다.
- **같은 모델:** `model_id`와 `settings_hash`가 모두 같아야 한다. 지시문은 지시문 버전이 같아야 한다.
- 셋이 모두 같으면 `undetermined` 답도 다시 묻지 않는다.
- 모델이나 지시문만 달라 다시 묻는 경우, 쓸 모델이 없거나 호출이 실패하면 이전 답을 유지한다. 검사를 통과한 새 답은 `undetermined`여도 이전 답을 대체한다.
- 반영할 내용이 활성 세대에 반영된 것과 달라지면(교정이 빠지는 경우 포함) 새 세대를 만든다.
- 오탈자 추천도 같은 규칙이다. 같은 요소의 같은 글을 같은 모델·지시문에 물었으면 다시 묻지 않는다. 이미 나온 추천과 사용자의 선택은 유지한다.

**답의 검사**
- `line_break`: 공백·줄 바꿈을 뺀 글자가 입력과 같아야 하되, 줄 끝 하이픈은 하나씩 남기거나 뺄 수 있다. 낱말에 속한 하이픈(`COVID-19`)인지 줄을 나누며 생긴 것인지는 문자열만으로 정할 수 없어 모델이 판정하고, 원래 글은 `Element.corrections`의 `before`에 남는다. 또한 이어진 숫자들(연속한 숫자의 순서 있는 목록)도 입력과 같아야 한다(숫자를 합치거나 나누지 않는다). 다르면 반영하지 않고 `undetermined`다.
- `table_structure`: 셀이 겹치지 않는 격자여야 한다. `file` 글의 표는 낱말·숫자(공백으로 나뉜 단위)가 그대로여야 한다. 셀을 행 순서(위→아래, 같은 행은 왼→오른) 또는 열 순서(왼→오른, 같은 열은 위→아래)로 읽은 낱말 목록 가운데 하나가 입력의 같은 순서 목록과 같아야 한다. 셀 병합과 낱말 사이의 분할은 되고, 낱말을 자르거나 잇거나 순서를 바꾸는 답은 `undetermined`다. 두 순서가 모두 달라지는 재배치는 값의 위치를 바꾼 것과 구별할 수 없어 반영하지 않는다.
- `transcription`: `image_reading`·`embedded_ocr` 글에만 만든다. `file` 글의 글자는 자동으로 바꾸지 않는다.
- `page_boundary`: `continues`면 2.9 관계(`origin = model_generated`)를 만들고, 검색 표현과 모델에 주는 글에서는 두 글을 이어 붙인다(5.4). 요소는 쪽별로 따로 두어 원본 위치와 인용을 유지한다.
  - **순위 검색:** 검색 표현은 그 글이 실제로 담는 요소만 가리키고, 요소별로 담은 범위를 소속(membership)에 남긴다. 결과는 요소마다 따로이며 발췌와 원본 위치는 그 요소의 것이다.
  - **정확 일치:** 이어진 글을 하나로 대조한다. 일치는 **시작하는 요소**의 것이고(`char_span`은 그 요소 안의 몫), 뒤 요소까지 걸치면 결과의 `source_locations`에 뒤 요소의 위치를 더한다. 걸친 요소가 모두 검색 범위 안일 때만 일치다. 반쪽은 그것만으로 온전한 값이 아니다.
  - **`read`의 `scan`:** 걸친 일치는 요소마다 자기 글을 근거로 준다. 걸친 요소가 모두 확인 범위에 있어야 한다.

**반영.** 답은 원래 읽기 결과에 적용해 새 세대를 만든다. 저장해 둔 읽기 결과를 재사용하며 문서를 다시 파싱하지 않는다. 검색·답변·인용·화면은 그 활성 세대를 따른다. 게시 조건(품질 게이트, 3.13 보안 판별·승인)은 재처리와 같다.

**원래 글의 보존.** 바뀐 요소는 `Element.corrections: { item_id, kind, before, after, origin }[]`를 가진다. `ElementId`(2.6)는 원래 읽기의 글과 위치로 만들며 교정으로 바뀌지 않는다. 구조 판정으로 요소가 나뉘거나 합쳐지면 2.6·4.3을 따른다.

**오탈자 추천** — `file` 글만 대상이며 미판별 항목이 아니다. 원본 단위(3.2)마다 글(텍스트)만 LLM에 보내고 `{ element_id, before, after, start, end }` 목록을 받는다. `before`가 요소의 그 범위와 일치하지 않는 추천은 버린다. 원문의 표기에는 작성자의 의도가 있을 수 있으므로 자동으로 반영하지 않는다.

**`TypoSuggestion`**: `{ suggestion_id, document_id, source_unit_id, element_id, range, before, after, input_hash, state: open | accepted | rejected | stale }`. 사용자가 고른 것만 `Override`(3.11, `property = text`)로 저장해 새 세대에 반영한다. 원본 단위별로 묶어 원래 글과 함께 보여 준다. 선택을 기다리는 상태는 처리 중이 아니다. 재처리로 입력이 바뀌면 열린 추천은 `stale`, 적용한 수정은 `needs_reconfirmation`이다.

**선택의 보관.** 사용자의 선택(`Override`와 거절)은 세대가 아니라 **문서** 단위로 보관한다. 게시가 실패하거나 보류되거나 대기 작업이 대체되어도 사라지지 않고, 이후 만드는 모든 세대에 다시 적용한다. 아직 활성 세대에 없는 선택은 그 수를 알린다.

**`RefinementSelection`**: `{ a: boolean, b: boolean }`. 값의 순서는 요청 → 문서에 저장한 값 → 운영자 설정 `refinement_default`(제품 기본값은 둘 다 `false`). 켜지 않았던 문서도 나중에 실행할 수 있고, 단계마다 따로 다시 시도한다.

**적용 조건**
- 정밀 분석(`PageOcr.whole_document`)을 쓴 문서는 `b`를 실행하지 않는다(이중 처리). 파서가 빠뜨려 텍스트층에서 채운 글과 실패한 쪽도 같다. 판단은 문서에 정밀 분석을 골랐는지로 하며 성공한 쪽이 하나도 없어도 같다. `b`의 상태는 `not_applicable`이다.
- `b`만 반영한 문서에 `a`를 실행하면 화면이 경고를 보이고, 실행 요청은 `confirm_rerun_b = true`를 담아야 한다. `a` 뒤에 `b`를 다시 판정한다.
- `external_transfer = denied`인 문서는 `data_location = local`인 모델만 쓴다. 승인 상태가 `pending`·`rejected`이면 실행하지 않는다.
- 문서당 모델 호출 상한은 운영자 설정 `refinement_call_limit`(제품 기본값 200)이다. 실행 전에 항목 수와 예상 호출 수를 보이며, 상한으로 남은 항목은 `open`이다.

**`RefinementStageState`**: `{ stage, state: none | not_applicable | not_run | completed | partial | failed, item_counts: map<state, integer> }`. `none`은 대상 항목이 없음, `not_run`은 실행하지 않음(상한으로 남은 항목만 있는 경우 포함)이다.

**처리 중과 대기.** "처리 중"은 작업이 임대되어(`leased`) DB 반영이나 모델 요청을 실제로 수행하는 상태다. 처리 중인 문서의 변경 요청은 삭제(`cancel` 포함), `pause`(다음 체크포인트에서 멈출 뿐 결과를 바꾸지 않는다)와 그것을 되돌리는 `resume`만 받고 나머지는 `CONTROL_NOT_ALLOWED`다. 대기(`queued`, `retry_wait`, `paused`, 임대가 만료되어 회수된 작업)와 오탈자 선택 대기에서는 새 요청을 받는다. 검색은 이전 활성 세대로 계속한다.

**대기 작업의 폐기.** 작업(`inspect`·`extract`·`refine_region`·`publish`) 하나는 여러 단계를 거치며, 대기는 어느 단계까지 진행한 뒤에도 생긴다(재시도 대기, 일시 중지, 임대 회수, 승인 대기). 새 요청은 **작업이 도달한 단계**를 보고, 자기가 다시 만드는 단계의 결과만 폐기한다. 요청은 재처리(R), 보조 판정(J, 오탈자 선택 적용 포함), 오탈자 추천(T)이다.

| # | 작업 | 단계 | 저장되는 것 | 여기까지 진행해 대기 중일 때 R | J | 다시 쓰는 것 |
|---|---|---|---|---|---|---|
| 1 | `inspect` | 원본 검사·원본 단위 확정 | 원본 단위 | 작업 유지, 지정값을 다음 `extract`에 넘김 | 올 수 없음 | 원본 단위 |
| 2 | `extract` | 원본 직접 읽기(변환 포함) | 변환본, 로컬 내용 | 3–5를 폐기 | 유지, 선택을 합침 | 변환본·로컬 내용(같은 원본·지정) |
| 3 | `extract` | 읽기 계획 | 계획 | 폐기하고 다시 계획 | 유지, 선택을 합침 | — |
| 4 | `extract` | 쪽·이미지 모델 호출 | 단위별 결과(일부일 수 있음) | 폐기 | 유지, 선택을 합침 | 확인된 단위 결과(같은 원본·OCR·DPI). 보냈으나 완료를 못 본 요청은 다시 보내지 않는 기존 규칙 |
| 5 | `extract` | 세대 발급·문서 모델·표 데이터셋 | 봉인 전 세대, 데이터셋 파일 | 세대 폐기(정리 대상) | 유지, 선택을 합침 | — |
| 6 | `extract` | 세대 봉인·품질 게이트 | 봉인한 세대, 미판별 항목 | 게시하지 않음 | 그 세대를 입력으로 | — |
| 7 | `extract` | 문서 보안 판별(모델 호출) | 판별 기록 | 게시하지 않음. 기록은 남음 | 그 세대를 입력으로. 새 세대는 다시 판별 | 같은 내용의 판별 |
| 8 | `refine_region` | 항목 묶음 질의 | 항목별 답 | `refine_region` 폐기, 선택은 새 작업에 | 폐기하고 대체 | `input_hash`·모델·지시문이 같은 답 |
| 9 | `refine_region` | 답 적용·새 세대 봉인·판별 | 새 세대 | 게시하지 않음 | 게시하지 않고 8부터 | 위와 같음 |
| 10 | `publish` | 게시 목록 준비 | `preparing` 목록 | `publish` 폐기, 목록 `aborted` | 폐기, 그 세대를 입력으로 | — |
| 11 | `publish` | 표현 생성·섹션 요약·문서 개요(모델 호출) | 표현 | 위와 같음 | 위와 같음 | 입력 digest가 같은 요약·개요 |
| 12 | `publish` | 어휘 색인 | 비노출 색인 항목 | 위와 같음. 비노출 항목은 보존 정리 대상 | 위와 같음 | — |
| 13 | `publish` | 임베딩(모델 호출)·벡터 색인 | 비노출 벡터 | 위와 같음 | 위와 같음 | 같은 입력의 벡터 |
| 14 | `publish` | 준비 완료(`ready`) | `ready` 목록 | 위와 같음 | 위와 같음 | — |
| 15 | `publish` | 확정(`committing` → `active`) | 활성 세대 | 폐기하지 않음. 끝난 뒤 새 요청으로 처리 | 같음 | — |

- **J는 활성 세대가 있는 문서만 받는다.** 첫 수집(과 실패 재시도)에는 J가 올 수 없고 업로드 때의 `RefinementSelection`으로만 실행하므로, J 열의 2–7·10–14는 재처리 중인 문서에만 해당한다. 1은 첫 수집과 재시도만 거치는 단계다.
- **T**(오탈자 추천)는 활성 세대를 읽어 추천만 저장하므로 위의 어떤 작업도 폐기하지 않는다. R·J로 입력이 바뀌면 대기 중인 T는 폐기하고 열린 추천은 `stale`이다.
- **삭제**는 모든 단계의 작업을 폐기하며 폐기되지 않는다. 데이터셋 정리·보안 재판별 등록 같은 시스템 작업은 위 규칙을 따른다(재판별은 R).
- 승인 대기 문서는 7 뒤에서 기다리며 R·J를 `SECURITY_APPROVAL_REQUIRED`로 거부한다(3.12).
- **단위 결과의 인계:** 4에서 폐기하는 작업의 확인된 단위 결과는 대체하는 작업이 넘겨받는다. 넘겨받지 못하면 같은 호출에 비용이 다시 든다.
- 대체하는 요청은 폐기하는 요청의 데이터 정책을 결합하고(1.7, 더 엄한 쪽), 새 요청이 지정하지 않은 `source_reading`·`page_ocr`·`RefinementSelection`은 폐기하는 요청의 값을 이어받는다. 지정한 값은 새 요청이 우선한다.
- 첫 수집의 대기 작업을 대체하면 첫 수집 작업으로 남는다(단계·실패 의미가 바뀌지 않는다). 승인 대기 문서의 거부 규칙(3.12)은 그대로다.
- **게시 중 폐기(10–14):** 게시 목록이 `preparing`·`ready`로 남은 대기 작업을 폐기하면 `aborted` 절차(4.2: 비노출 쓰기 제거 확인)를 따른다. `committing` 이후는 폐기하지 않는다.
- **동시성:** 판정·폐기·등록은 한 트랜잭션에서 문서 행 → 처리 행 → 작업 행의 순서로 잠근다. 폐기는 상태가 여전히 대기인 작업만 바꾸는 조건부 갱신이며, 그 사이 임대된 작업이 하나라도 있으면 전체를 되돌리고 `CONTROL_NOT_ALLOWED`로 답한다. 폐기한 작업의 늦은 쓰기는 `fencing_token`으로 거부한다. 게시의 `expected_active_generation` 검사는 그대로다.
- 보조 판정 작업이 시간 상한(운영 설정)을 넘으면 남은 항목을 `failed`로 끝낸다.

---

## 4. 게시·저장 계약

구조 방안 2.3·2.4·5.2의 세대, 게시 목록, 읽기 스냅샷을 정한다. 게시 스냅샷의 필터 구현(다중 세대 소속 표식 또는 전역 게시 순번 구간)은 정하지 않는다. 이 장의 인터페이스는 두 후보 모두로 구현할 수 있어야 한다.

### 4.1 문서 세대 상태

**`DocumentGenerationState`** — PostgreSQL이 원천인 문서별 세대 포인터.

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `document_id` | `DocumentId` | Y | |
| `active_generation` | `Generation \| null` | Y? | 검색에 노출되는 세대. 1차 게시 전이면 `null` |
| `active_publication_id` | `PublicationId \| null` | Y? | |
| `latest_generation` | `Generation \| null` | Y? | 발급된 가장 큰 세대(준비 중 포함). 첫 세대를 발급하기 전이면 `null`이다. `active_generation = null`이면서 `latest_generation`이 있으면 첫 세대를 준비 중이다 |
| `deleted_at` | `timestamp \| null` | Y? | 삭제 요청 시각. 값이 있으면 모든 스냅샷에서 즉시 보이지 않는다 |

### 4.2 게시 목록

**`PublicationManifest`** — 한 세대의 게시 단위(구조 방안의 "게시 목록").

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `publication_id` | `PublicationId` | Y | |
| `document_id` | `DocumentId` | Y | |
| `generation` | `Generation` | Y | |
| `base_generation` | `Generation \| null` | Y? | 준비를 시작할 때의 활성 세대. 활성화 시 비교 대상 |
| `model_version` | `ModelVersion` (2.2) | Y | |
| `embedding_spaces` | `{ embedding_model_id: ModelId, embedding_contract: string, document_model: ModelRef, document_connection_version: integer, query_model: ModelRef, query_connection_version: integer }[]` | Y | 이 세대를 색인한 임베딩 공간(1.10). 기본은 하나이며 업로드에서 여러 모델을 고르면 여러 개다. BM25만 게시하면 빈 목록. `embedding_model_id`는 기존 임베딩 프로필 식별자를 이전한 값이다. 문서·질의 모델 참조는 호환 인코더를 가리킨다 |
| `components` | `{ elements: boolean, datasets: boolean, relations: boolean, evidence_coverage: boolean, capabilities: boolean, lineage: boolean }` | Y | 이 세대가 제공한다고 선언한 구성 요소. 문서에 해당하지 않는 구성 요소는 `false`다 |
| `representation_count` | `integer` | Y | 구성원 표현 수. 구성원 목록 자체는 별도 저장 |
| `channels` | `ChannelPublication[]` | Y | 5.2. `dense`는 임베딩 공간마다 하나다 |
| `status` | `PublicationStatus` | Y | |
| `created_at` | `timestamp` | Y | |
| `activated_at`, `superseded_at` | `timestamp` | N | |

**`ChannelPublication`**: `{ channel: SearchChannel, embedding_contract?: string, required: boolean, state: pending | ready | failed | not_applicable, item_count: integer, verified_at?: timestamp, error?: Error }`. `embedding_contract`는 `dense`일 때 필수다.

**게시 구성 요소:** `elements`·`evidence_coverage`·`capabilities`는 기본 게시에 필수이며 다른 구성 요소는 해당 세대의 제공 능력과 이전 세대 대응 필요 여부에 따라 선언한다. `true`는 제공 선언이지 적재 성공 표시가 아니다. 준비 완료 여부는 실제 불변 산출물과 검증 결과로 확인한다(4.5).

**`PublicationStatus`** 열거값과 전이. 두 필터 후보(구조 방안 5.2) 모두 이 상태로 표현한다. 후보별 내부 값(세대 표식, 전역 순번)은 `PublicationStore` 밖으로 나오지 않는다.

```
preparing → ready → committing → active → superseded → retired
    │         │          │
    └─────────┴──────────┴──→ aborted   (committing에서는 정리 확인 후에만)
```

| 값 | 뜻 |
|---|---|
| `preparing` | 문서 모델·표현·채널 반영을 비노출 상태로 준비 중 |
| `ready` | 비노출 준비를 마치고 가능한 검증을 끝냄 |
| `committing` | 확정을 시작함(기대 활성 세대 비교 통과). 후보 B에서는 순번 발급 후 구간 반영·최종 검증·전역 노출 대기가 이 상태다. 아직 검색 후보에 들어가지 않는다 |
| `active` | 스냅샷에 노출되는 활성 세대. 문서마다 최대 1개 |
| `superseded` | 새 세대가 활성화됨. 보존 중인 스냅샷에서만 보임 |
| `retired` | 보존이 끝나 정리 대상 |
| `aborted` | 중단. `committing`에서 중단하면 일부 반영된 쓰기를 제거·복원하고 늦은 쓰기를 무효화했음을 모든 필수 저장소에서 확인한 뒤에만 이 상태가 된다 |

- 확정은 `commit(document_id, publication_id, expected_active_generation)`으로 시작한다. 현재 활성 게시가 바로 이 `publication_id`면 이미 확정된 것이므로 성공으로 돌려준다(멱등). 그 외에 현재 활성 세대가 기대값과 다르면 `GENERATION_MISMATCH`로 거부한다. 같은 문서의 확정은 직렬화된다. 확정 직전에 문서 삭제(수집 중단 포함)와 보안 상태를 다시 확인한다.
- **작업 복구:** `publish` 작업(3.12)은 확정 성공 뒤 작업 상태를 기록하기 전에 멈출 수 있다. 재시도한 작업은 먼저 자기 `publication_id`의 상태를 보고 `active`(또는 이후 상태)면 작업을 `succeeded`로 정리한다. 다른 게시가 활성이면 성공으로 처리하지 않는다.
- **보안 조건:** 문서의 `DocumentSecurityState.approval_state`(3.13)가 `not_required`·`approved`일 때만 확정한다. 재처리로 판별 근거가 바뀐 세대는 그 `reprocess` 판별을 반영한 뒤의 승인 상태로 확인한다. 조건을 만족하지 않으면 `SECURITY_APPROVAL_REQUIRED`로 거부하고 게시 목록은 `ready`로 남아 승인을 기다린다. 승인 대기 중인 문서는 같은 문서의 기존 활성 세대도 접근 판정 3(4.9)으로 검색되지 않는다(구조 방안 3.9 판별 근거의 변경). 별도 `DocumentId`로 이미 게시된 이전 개정본과 동일 컬렉션의 다른 문서는 각각 접근 판정하며 신규 개정본의 승인 대기를 이유로 검색 대상에서 제외하지 않는다. 신규 개정본은 승인·게시 및 기존 유효본 조건을 충족하기 전 기존 유효본을 대체하지 않는다.
- **준비 완료 조건:** `components`에서 `true`로 선언한 구성 요소가 모두 쓰기·검증을 마치고 필수 채널이 모두 `ready`여야 게시 목록이 `ready`가 된다. 아니면 `PUBLICATION_NOT_READY`다. `datasets`의 검증은 카탈로그만 본다. 그 세대의 `DatasetGeneration`(2.5.8)이 기록되어 있고 그 `table_count`가 카탈로그에 기록된 `ready`·`failed` 데이터셋 수와 같아야 한다. 파일 검증은 추출 작업자가 기록 전에 끝낸다(2.5.8). 표 데이터셋 파일은 `ready` 이후 바뀌지 않는다.
- 필수 채널이 `ready`가 아니면 `ready`가 될 수 없다(`PUBLICATION_NOT_READY`). 선택 채널이 `ready`가 아니면 그 채널은 해당 세대에서 사용하지 않고 능력 정보(3.10)의 `search_channels`에 반영한다.

### 4.3 세대 간 대응

**`ElementLineage`** — 재구성 전후 요소의 대응(구조 방안 2.3).

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `document_id` | `DocumentId` | Y | |
| `from_generation`, `to_generation` | `Generation` | Y | |
| `mappings` | `LineageMapping[]` | Y | |

**`LineageMapping`**: `{ kind: same | split | merged | removed | added, from_element_ids: ElementId[], to_element_ids: ElementId[] }`. `same`은 1:1, `split`은 1:N, `merged`는 N:1, `removed`는 `to`가 비고, `added`는 `from`이 빈다.

**`LatestResolution`** — 최신 탐색에서 `LogicalElementRef`를 해석한 결과: `{ state: same | split | merged | removed, element_refs: ElementRef[] }`. `split`이면 후보 전부를 돌려주고, `removed`면 빈 목록이다. 이 해석은 사용자가 최신 탐색을 요청했을 때만 한다. 실행 중 질문과 인용은 세대에 고정된다.

### 4.4 읽기 스냅샷

**`ReadSnapshot`** — 질문 실행이 시작할 때 고정하는 읽기 범위(구조 방안 2.4·5.2).

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `snapshot_id` | `SnapshotId` | Y | |
| `captured_at` | `timestamp` | Y | |
| `request_context` | `RequestContext` (1.7) | Y | 스냅샷을 만든 요청의 접근 정보. 실행 동안 바뀌지 않는다 |
| `embedding_spaces` | `{ embedding_model_id: ModelId, embedding_contract: string, query_model: ModelRef, query_connection_version: integer }[]` | Y | 이 스냅샷의 `dense` 검색에 쓰는 임베딩 공간. 질문에서 고른 모델(7.1) 또는 기본 모델의 임베딩 공간으로 정하며(모델 교체로 전환하기 전에는 기존 공간, 1.10), 그 공간으로 색인되지 않은 문서는 그 공간의 `dense` 검색에서만 빠진다. 호환되지 않는 공간을 대신 쓰지 않는다. 비어 있으면 `dense`를 쓰지 않는다. `query_model`은 해당 공간의 호환 질의 인코더 설정 버전이며 검색 중 바꾸지 않는다. 같은 `embedding_contract`는 한 번만 검색한다. 이전 인코더가 실제로 사용 불가이면 호환 공간 검색의 장애로 기록한다 |
| `expires_at` | `timestamp \| null` | Y? | 보존 종료 시각. 참조하는 실행·인용이 있으면 연장 |

- **보장:** 스냅샷은 범위 안의 문서마다 보이는 세대를 0개 또는 1개로 정한다. 모든 도구와 검증은 같은 스냅샷으로 읽는다. 스냅샷을 만든 뒤 활성화된 세대는 보이지 않는다.
- **접근 기준:** 스냅샷 안의 모든 읽기는 접근 판정(4.9)을 `request_context`로 수행한다. 실행 중 요청자의 역할·권한·허용 범위 변경은 반영하지 않는다(향후 확장, 13.3).
- **우선 규칙:** 문서 삭제(`deleted_at`)와 문서 보안 상태(`DocumentSecurityState`)는 스냅샷보다 우선한다. 4.9 판정 1·3, 판정 2의 앞단 허용 범위에 대한 현재 문서 속성, 판정 4의 문서 쪽 값, 판정 5는 매 도구 호출과 답변 확정 전에 현재 값으로 판정한다. 시작 시 접근 가능한 대상 집합을 상한으로 고정하며 새로 허용되거나 실행 중 한 번 제외된 문서는 기존 실행에 추가하지 않는다. 질문 범위에 쓰는 일반 태그·컬렉션 등은 스냅샷 값으로 판정한다.
- 필터 구현 정보(세대 표식 집합 또는 전역 순번)는 게시 저장소 내부 값이다. 도구·Agent는 `snapshot_id`만 전달한다.
- **읽기 일관성:** 요소 외에 질문 결과에 영향을 주는 정보도 같은 스냅샷으로 읽는다. 관계·원본 처리 범위(`EvidenceCoverage`)·능력 정보는 `visible_generation`에 속한 값을, 범위 판정에 쓰는 문서 메타데이터는 아래 `DocumentVisibility`에 고정한 값을 쓴다. 영역(`Region`)의 처리 상태는 운영 정보이며 도구는 읽지 않는다. 질문은 세대에 기록된 품질·범위 정보를 쓴다.

**`DocumentVisibility`** — 스냅샷 기준 문서 목록의 한 항목. 대상 범위 확정(7.6)에 쓴다.

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `document_id` | `DocumentId` | Y | |
| `visible_generation` | `Generation \| null` | Y? | 기본 게시 전이면 `null` |
| `phase` | `ProcessingPhase` | Y | 스냅샷 시점의 처리 단계 |
| `parent_document_id` | `DocumentId` | N | |
| `collection_id` | `CollectionId` | Y | 스냅샷 시점 값 |
| `tags` | `string[]` | Y | 스냅샷 시점 값 |
| `validity` | `Validity` | Y | 스냅샷 시점 값 |
| `effective_date` | `date \| null` | Y? | 스냅샷 시점 값 |

- 질문 범위(`requested_scope`)와 유효본 필터는 이 목록의 스냅샷 시점 값으로 판정한다. 승인 대기 중이거나 미게시인 신규 개정본을 기존 유효본의 대체 근거로 쓰지 않는다. 접근 불가능한 개정본도 현재 요청의 유효본 선택을 변경하거나 존재를 드러내는 근거로 쓰지 않는다. 색인 후보 생성에도 이 스냅샷의 값으로 확정한 대상 집합과 동일한 범위를 적용한다. 현재 색인 부가 정보로 유효한 스냅샷 대상을 누락하지 않는다. 최종 확인은 사전 필터를 대신하지 않는다. 문서 삭제·보안 상태·접근 태그의 접근 축소는 예외로 현재 값을 쓴다(4.9).
- 스냅샷의 문서 목록은 접근 판정(4.9)을 통과한 문서만 담으며, 그중 게시되지 않은 문서도 포함한다(구조 방안 5.2 규칙 7). 내용 검색에는 `visible_generation`이 있는 문서만 들어간다. 접근 판정을 통과하지 못한 문서는 목록과 개수 어디에도 나타나지 않는다.

### 4.5 저장소 인터페이스

물리 구조와 무관한 논리 연산이다. 구현은 PostgreSQL·객체 저장소·색인 제품을 쓴다. 수집 작업자가 호출하는 쓰기 연산은 모두 해당 작업의 `fencing_token`(3.12)을 받아 작업 식별 범위 내에서 현재 유효한 임대·토큰과 일치하는지 실제 쓰기 경계에서 확인하고, 유효하지 않으면 `STALE_WORKER`로 거부한다. 같은 쓰기에서 문서의 `deleted_at`도 확인해 삭제·중단된 문서의 새 내용·게시 상태를 쓰지 않는다. 삭제 전용 작업의 상태 기록과 정리 연산은 4.6의 삭제 절차에 필요한 범위에서 허용한다. 접근 판정은 `access` 모듈(4.9)이 하며 저장소는 판정하지 않는다. 질문 경로의 읽기 연산은 `snapshot_id`로 스냅샷을 적용하고, 후보·목록을 거르는 연산은 `access`가 만든 `AccessFilter`(4.9)를 받아 조회에 적용한다. 개별 대상을 여는 결과는 호출자(도구 실행기·API)가 `access`로 확인한다. 아래 연산 목록의 `fencing_token`·`snapshot_id`·`access_filter`는 이 규칙에 따른 인자다.

| 인터페이스 | 연산 | 계약 |
|---|---|---|
| `DocumentStore` | `get_document(document_id)`, `list_documents(access_filter, cursor)`, `list_source_units(document_id)`, `get_processing_state(document_id)`, `set_tags(document_id, tags, actor)`, `set_access_tags(document_id, access_tags, actor)`, `record_change(event: DocumentChangeEvent)` | 개별 조회 결과의 접근 확인은 호출자가 `access`로 한다 |
| `SecurityStore` | `record_assessment(assessment, expected_state_version, fencing_token?)`, `record_decision(decision)`, `get_state(document_id)`, `list_pending(access_filter, cursor)`, `get_settings()`, `put_settings(settings)` | 기록은 추가만 한다. `record_assessment`는 판별 기록과 `DocumentSecurityState` 갱신(3.13)을 한 번에 반영한다. 상태 갱신은 `state_version` 비교 후 교체. 요청자에게 보이는 값은 4.9의 관리 경로로만 나간다 |
| `ModelStore` | `write_generation(document_id, generation, elements, relations, evidence_coverage, overview, lineage, fencing_token)`, `get_element(snapshot_id, ref)`, `list_elements(snapshot_id, access_filter, document_id, filter, cursor)`, `get_lineage(snapshot_id, document_id, from, to)` | 한 세대의 구성 요소를 비노출 상태로 적재한다. `evidence_coverage`는 원본 단위 ID별 `EvidenceCoverage[]`이며, `overview`는 해당 세대의 `DocumentOverview`, `lineage`는 이전 세대와의 대응(첫 세대는 없음)이다. 분할 적재를 허용하되 제공 선언된 데이터와 검증이 모두 확정되기 전에는 노출하지 않는다. 확정된 세대는 바뀌지 않는다 |
| `TableDatasetStore` | `register(dataset, fencing_token) → boolean`, `record_generation(summary, fencing_token)`, `get(dataset_id)`, `list_generation(document_id, generation)`, `generation(document_id, generation)`, `generations()`, `delete_generation(document_id, generation) → object_key[]`, `delete_document(document_id) → object_key[]` | 표 데이터셋 카탈로그(2.5.8). `register`는 `ready`·`failed` 데이터셋을 파일·열과 함께 한 번에 기록하며, 같은 `content_hash`가 이미 있으면 바꾸지 않고 `false`, 같은 `dataset_id`에 다른 내용이면 `DATASET_CONFLICT`(4.8)다. `record_generation`은 세대의 기록 완료 요약(`DatasetGeneration`)이며 게시 준비 검증(4.2)이 본다. `get`은 없으면 `RESOURCE_NOT_FOUND`. 삭제 연산은 카탈로그만 지우고 그 데이터셋들의 객체 키를 돌려준다(객체 삭제는 호출자, 4.6). 이 저장소는 질의를 실행하지 않는다. 질의는 `datasets.QueryService`가 검증한 SQL만 격리된 질의 프로세스에서 실행한다(6.5) |
| `PublicationStore` | `prepare(document_id, generation, fencing_token)`, `record_channel(publication_id, channel, embedding_contract?, state, fencing_token)`, `verify_components(publication_id, fencing_token)`, `mark_ready(publication_id, fencing_token)`, `commit(document_id, publication_id, expected_active, fencing_token)`, `abort(publication_id, fencing_token)`, `capture_snapshot(request_context, embedding_model_ids)`, `visible_generation(snapshot_id, document_id)`, `list_documents(snapshot_id, access_filter, requested_scope, cursor)`, `evidence_coverage(snapshot_id, document_id)` | `verify_components`는 제공 선언된 구성 요소별 적재·검증 상태를 실제 저장 결과로 확인하며 `mark_ready`는 그 결과와 필수 채널 준비를 검사한다(4.2). `commit`은 비교 후 교체(CAS)이며 멱등이다(4.2). 기대 세대 충돌은 `GENERATION_MISMATCH`, 보안 조건·준비 실패 등은 해당 오류를 반환한다 |
| `RunStore` | `create_run(run)`, `save_ledger(run_id, ledger, expected_state_version, fencing_token)`, `save_tool_result(run_id, result, fencing_token)`, `get_run(run_id)`, `get_tool_result(run_id, tool_call_id)`, `request_cancel(run_id, actor)`, `finish_run(run_id, terminal_status, stop_reason, answer, expected_state_version, fencing_token)`, `get_answer(run_id)`, `append_event(run_id, event, fencing_token?)` | 실행·근거 장부·도구 실행 이력·체크포인트·답변의 영속 기준(구조 방안 5.5). 동일 도구 호출 참조는 불변이며, 끝 상태와 답변은 8.6에 따라 함께 기록한다 |
| `ConversationStore` | `append_turn(conversation_id, turn, fencing_token?)`, `get_state(conversation_id)` | 대화 상태와 질문·답변 이력. 내보낼 때 9.5를 적용한다(7.8) |
| `ModelRegistryStore` | `get_provider(provider_id, connection_version?)`, `put_provider`, `get_model(model_ref)`, `put_model`, `list_models(model_type?, task_type?)`, `get_task_defaults`, `put_task_defaults` | 1.10. 인증 정보는 다루지 않는다 |
| `ObjectStore` | `put(key, stream) → key`, `get(key) → stream`, `delete(key)`, `list_keys(prefix)`, 선택 연산 `local_path(key)` | 같은 키에 다른 내용을 쓰지 않는다(불변). 대용량 원본·산출물은 처리 단위로 스트리밍한다. 삭제는 4.6의 보존·참조·취소 규칙을 따른다. `list_keys`는 접두어(경로 구분 단위) 아래의 키를 정렬해 돌려주며 문서·세대 단위로 객체를 찾아 지울 때 쓴다(4.6). `local_path`는 객체를 로컬 파일로 가진 구현만 제공한다. 질의 프로세스가 Parquet 파일을 읽을 때 그 경로를 쓰고, 없으면 임시 파일로 내려받아 쓴 뒤 지운다 |

### 4.6 보존과 삭제

- 게시 목록·요소·표현은 그것을 참조하는 실행(`RunId`)과 인용(`EvidenceRef`)의 보존 기간이 끝날 때까지 지우지 않는다. 다른 보존 스냅샷에서 쓰지 않는 표현만 정리한다. 보존은 데이터를 남기는 것이며, 보존된 근거를 열 때도 접근 판정(4.9)을 적용한다.
- 실행·대화·보안 판별·승인·수집 제어 이력은 PostgreSQL에 두고, 대용량 원시 결과는 객체 저장소 키로 연결한다. 보존 기간 값은 정하지 않는다(13.3). 문서가 삭제되면 이력에 남은 그 문서의 원문 발췌·값은 정리 대상이며, 이력의 식별자와 결정 기록은 남길 수 있다.
- 문서 삭제(수집 중단 포함, 3.14)는 `deleted_at` 기록 → 모든 스냅샷에서 즉시 비노출 → 진행 중 작업·하위 작업 취소 → 준비 중 게시의 중단 및 늦은 쓰기 차단·정리 확인(4.2) → `aborted` 확정 → 남은 색인·캐시·영역 이미지·하위 문서·파생 표현·부분 업로드 원본 정리 순서로 진행한다. `committing`의 중단은 4.2와 후보 B의 순번 복구 조건을 우회하지 않는다. 정리가 끝나기 전에도 조회는 차단된다.
- `retention.legal_hold = true`인 문서는 삭제 요청이 와도 정리를 보류하고 조회만 차단한다.
- **표 데이터셋:** 문서 삭제는 그 문서의 객체(`documents/<document_id>/` 아래, 데이터셋 Parquet 포함)와 표 데이터셋 카탈로그를 같은 작업에서 지운다. 봉인되지 않은 채(`preparing`) 버려진 추출 시도의 데이터셋은 정리 작업(수집 작업자가 유휴 시 1시간마다)이 지운다. 대상은 문서에 더 새 세대가 발급되었고 생성 후 임대 시간의 두 배가 지난 `preparing` 세대이며, 게시·스냅샷·인용이 참조할 수 없는 세대다. 카탈로그에 있는 세대와, 카탈로그에 행이 없어도 `documents/<document_id>/datasets/<generation>/` 아래에 파일이 남은 세대(업로드 후 기록 전에 멈춘 경우)를 모두 찾아 카탈로그를 지우고 그 접두어의 객체를 모두 지운다. 봉인된 이전 세대의 데이터셋은 이 정리의 대상이 아니며 위 보존 규칙을 따른다. 정리된 데이터셋을 오래된 인용이 요구하면 `EVIDENCE_NOT_FOUND`다(1.2).

### 4.7 객체 저장소

- 객체 저장소에는 원본 파일, 처리 원시 산출물, 영역 이미지, 이미지 자산, 표 데이터셋 파일을 둔다. 키는 불변이며 문서 단위로 찾아 지울 수 있어야 한다. 키 형식은 저장소 구현 설계에서 정하되, 표 데이터셋 파일은 `documents/<document_id>/datasets/<generation>/<dataset_id>/<layer>.parquet`(`layer`: `cells`·`records`)로 문서·세대 접두어 아래에 둔다(4.6 정리). 이미지 자산은 기존처럼 내용 해시(`asset_id`)로 식별한다.
- 동일 내용 해시의 자산이 여러 문서에서 재사용되면 하나의 문서 삭제로 다른 유효한 문서의 자산을 지우지 않는다. 삭제 정책에 따라 제거 가능한 문서별 연결과 보존 참조만 제거하고, 법적 보존·유효한 실행·인용 등 남은 참조가 없는 자산만 물리 정리한다. 접근 판정은 공유 키가 아니라 요청 대상 문서와 원본 근거를 기준으로 한다. 원본 제공은 4.9의 별도 원본 제공 판정을 통과한 요청에만 허용한다. 원본 파일 자체의 직접 열람(원본 뷰어 포함)과 다운로드는 같은 조건을 쓰며, 검색 근거·파생 영역 이미지 API는 기존 내용 접근 조건을 유지한다.
- 원시 산출물과 처리 이력에 비밀값(공급자 API 키 등)을 저장하지 않는다. 공급자 설정은 `processor_contract` 해시와 비밀이 아닌 설정만 기록한다.

### 4.8 게시·저장 오류 코드

| 코드 | 범주 | 뜻 |
|---|---|---|
| `GENERATION_MISMATCH` | `conflict` | 1.8 |
| `PUBLICATION_NOT_READY` | `conflict` | 필수 구성 요소 또는 필수 채널이 준비·검증되지 않은 게시 목록을 활성화하려 함 |
| `SNAPSHOT_EXPIRED` | `conflict` | 1.8 |
| `OBJECT_IMMUTABLE` | `conflict` | 같은 키에 다른 내용을 쓰려 함 |
| `DATASET_CONFLICT` | `conflict` | 같은 `dataset_id`에 다른 내용(`content_hash`)의 표 데이터셋을 기록하려 함(4.5) |
| `SECURITY_APPROVAL_REQUIRED` | `conflict` | 3.15 |

### 4.9 문서 접근 판정

구조 방안 5.4의 접근 판정을 정한다. `access` 모듈(11.1)이 하나로 구현하고 모든 검색·열람·관리 경로가 이것을 쓴다. 도구·채널마다 따로 구현하지 않는다.

**검색·근거 열람 경로 판정 `can_access(context, requested_scope, document)`** — 모두 참이어야 한다.

| 번호 | 조건 | 값의 기준 시점 |
|---|---|---|
| 1 | `DocumentGenerationState.deleted_at = null` | 현재 |
| 2 | 문서가 `context.access_scope`(1.7)와 요청 범위(`collection_ids`·`document_ids`·`tags`)를 만족 | 요청자 쪽 값은 실행 시작 시점, 앞단 허용 범위에 대한 문서 접근 속성은 현재, 질문 범위 조건은 스냅샷 시점(4.4) |
| 3 | `security.approval_state ∈ { not_required, approved }` | 현재 |
| 4 | 보안 분류와 관계없이 `owner.user_id = context.actor.user_id`, 또는 요청자의 권한에 `other_document_access`(향후 앞단이 문서별 검색 권한을 전달하면 그 권한도 포함, 13.3) | 문서 쪽 값은 현재, 요청자 쪽 값은 실행 시작 시점 |
| 5 | 하위 문서면 상위 문서도 1, 2의 `access_scope` 조건, 3, 4를 만족. 상위 문서가 요청 범위(`requested_scope`)에 들어 있는지는 보지 않는다 | 현재 |

- 검색 경로는 요청자의 권한에 `document_search`가 있어야 한다. 없으면 요청 전체를 `PERMISSION_DENIED`로 거부한다.
- 접근할 수 있는 것과 검색 가능한 것은 다르다. 접근할 수 있으나 `visible_generation = null`인 문서는 문서 목록(4.4)에 남아 원본 처리 완전성(7.6)에 반영된다. 접근할 수 없는 문서는 목록에도 넣지 않는다.

**제공 조건 (#51)** — `can_access`(판정 1–5, 승인 상태 포함)를 통과한 문서의 게시 내용을 제공한다. 개별 내용의 판별 기록은 제공 조건으로 쓰지 않으며, 판별하지 않은 범위가 있다는 사실은 제공을 막지 않는다. 검색·열람·표 질의·인용·모델 입력 과정에서 보안 판별 모델을 호출하지 않는다. 이 조건은 검색·직접 열람·인용·이미지·모델 입력·캐시·이력·진행 이벤트의 문서 내용 및 파생 정보에 적용하며, 결과의 사용자 제공 직전에는 현재 문서 접근 상태를 다시 확인한다. 승인 검토 경로는 예외이며 검색 근거로 사용하지 않는다. 개별 원본 파일 자체의 열람·다운로드는 아래 별도 접근 규칙을 따른다.

**개별 원본 파일 열람·다운로드** (구조 방안 5.4)

- 전체 문서 일괄 다운로드 기능은 제공하지 않는다. 개별 원본 파일 자체의 제공은 원본 저장 완료와 판정 1·2의 앞단 허용 범위(요청 범위 없음)를 만족하고, 추가로 `owner.user_id = context.actor.user_id` 또는 `other_document_download` 권한 중 하나를 만족해야 한다. 현재 다른 사용자 원본 제공 권한은 Admin·팀장에게만 있다(1.7). 문서별 검색·근거 열람 권한은 원본 제공 권한을 대신하지 않는다. 이 판정은 `access`가 수행한다.
- 원본 제공은 `can_access`의 검색 승인 조건(판정 3), 게시 여부, 판별 완료에 의존하지 않는다. 승인 대기 중에도 원본 열람·다운로드는 가능하다. 승인 거부도 수집·검색의 거부이며 원본 제공 권한 자체를 바꾸지 않는다. 하위 문서를 직접 제공할 때는 상위 문서에도 동일한 원본 제공 조건을 적용하고, 하위 원본이 포함된 파일은 포함된 원본에도 동일 조건을 적용한다. 조건을 충족하지 않으면 `DOCUMENT_NOT_FOUND`로 처리한다. 원본 제공은 Agent의 도구·근거·모델 입력 경로와 구분되며 검색·근거 열람의 허용 여부를 변경하지 않는다. 객체 저장소 키·직접 접근 URL·다른 원본 제공 API를 통해 이 판정을 우회할 수 없도록 한다. 승인 검토용 원본 자체도 이 원본 제공 경로로 열며 판별 결과·구조화 내용은 아래 승인 검토 경로로 제공한다.

**검색 범위와 직접 조회** (구조 방안 5.4)

- **질문 범위:** `RunRequest.requested_scope`(7.1)의 `document_ids`·`collection_ids`·`tags`로 고른 문서 중 `can_access`를 통과하지 못한 문서(존재하지 않는 문서 포함)는 범위에서 빼고 실행한다. 이 때문에 실행을 거부하거나 오류·경고를 내지 않는다. 남은 문서가 없으면 대상 범위는 빈 집합으로 확정되고 기존 미발견 규칙(7.2 판정 6, 9.2 순서 6)을 적용한다. 요청한 컬렉션이 `access_scope.collection_ids`에 없는 경우의 `out_of_scope` 판정(9.2 순서 1)은 그대로다.
- **직접 조회:** 문서·요소·영역 이미지·인용처럼 대상을 지정해 여는 요청과 도구 입력의 `ElementRef`·`RelationEndpoint`가 `can_access`를 통과하지 못하면 `DOCUMENT_NOT_FOUND`(근거는 `EVIDENCE_NOT_FOUND`)다. 원본 파일 자체의 열람·다운로드는 별도 원본 제공 조건을 적용한다.

**관리 경로** — 일반 검색과 구분되는 두 경로. `can_access`와 같은 판정 함수를 쓰며 별도 권한 체계를 두지 않는다.

| 경로 | 허용 | 돌려주는 정보 |
|---|---|---|
| 진행 상태 확인 | 판정 1·2(요청 범위 없음)를 만족하고, 소유자이거나 `document_approval` 권한이 있거나 `can_access`가 참 | `DocumentStatusView`만 |
| 승인 검토 | 판정 1·2(요청 범위 없음)를 만족하고 `document_approval` 권한. 이 시스템은 팀 소속에 따른 제한을 따로 두지 않는다(구조 방안 1.3) | `SecurityAssessment`·`SecurityDecision`, 영역·요소 열람. 원본 자체는 별도 원본 제공 경로 |

- 문서 내용과 구조(원본 단위, 영역, 영역 이미지, 요소, 개정 후보)는 일반 경로의 `can_access` 또는 승인 검토를 통과해야 연다. 원본 파일 자체는 위 개별 원본 제공 규칙을 적용한다. 업로더 본인은 승인 전에도 진행 상태 확인 및 개별 원본 열람·다운로드가 가능하지만 구조화 내용·검색 근거·판별 상세는 제공하지 않는다.
- 문서 목록은 `can_access`를 통과한 문서와, 진행 상태 확인이 허용된 문서의 `DocumentStatusView`만 돌려준다.
- 관리 경로의 결과는 검색·답변에 쓰지 않는다.

**`DocumentStatusView`** — 진행 상태 확인의 응답. 내부 객체(`DocumentProcessingState`, `DocumentGenerationState`, `DocumentCapabilities`, `DocumentSecurityState`)를 그대로 돌려주지 않는다.

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `document_id` | `DocumentId` | Y | |
| `file_name` | `string` | Y | 업로드한 파일 이름 |
| `phase` | `ProcessingPhase` | Y | |
| `refinement_progress` | `number \| null` | Y? | |
| `searchable` | `boolean` | Y | 활성 세대가 있고 요청자가 `can_access`인지 |
| `paused` | `boolean` | Y | |
| `failure` | `{ reason: FailureReason, user_action: UserAction } \| null` | Y? | 오류 상세(`Error.details`)는 넣지 않는다 |
| `assessment_state` | `pending` \| `running` \| `succeeded` \| `failed` | N | 소유자와 `document_approval` 권한 사용자에게만 |
| `approval_state` | `ApprovalState` | N | 소유자와 `document_approval` 권한 사용자에게만 |
| `reading` | `ReadingSummary \| null` | N | 활성 세대를 만든 추출의 판독 요약(쪽 읽기나 읽을 그림이 있었던 문서는 호출이 없어도 있다). `unplaced_pages`는 꺼낼 수 없는 그림이 있는 쪽의 수. 쪽·그림 단위 개수, 미처리 범위와 함께 `page_ocr: { whole_document, ocr, dpi, parser: ModelUsage }`(적용값, 2.4)와 이미지 분석의 상태(`image_ocr: { model: ModelUsage \| null, deferred: integer, reason: no_model \| external_denied \| null }`. `deferred`는 OCR 모델을 쓸 수 없어 읽지 못한 그림 수, `reason`은 그 이유: `no_model`은 쓸 수 있는 OCR 모델이 없음(미지정·미등록·비활성·부적합), `external_denied`는 문서의 데이터 정책이 외부 전송을 금지함)를 보인다 |
| `warnings` | `string[]` | Y | 문서의 `quality_warnings`(3.1). 없으면 빈 목록 |
| `reprocess` | `ReprocessStatus \| null` | N | 가장 최근 재처리(3.12). 활성 세대의 검색 가능 상태와 별개다. 재처리한 적이 없으면 보내지 않는다 |
| `extraction` | `ExtractionProgress \| null` | N | 진행 중인 추출의 파서 호출 현황. 진행 중인 추출이 없으면 보내지 않는다 |
| `pause_state` | `stopping` \| `stopped` | N | `paused`일 때: 실행 중인 작업이 현재 단계를 마치는 중(`stopping`)인지 멈춘(`stopped`) 상태인지 |
| `updated_at` | `timestamp` | Y | |

**`ReprocessStatus`**: `{ state: waiting | running | publishing | approval_required | held_for_review | paused | completed | failed | cancelled | rejected, job_id: JobId, updated_at: timestamp }`.

**`ExtractionProgress`**: `{ units: integer, done: integer, failed: integer, waiting: integer, calling_since?: timestamp | null, last_progress_at?: timestamp | null, last_error?: string | null }`. 계획한 파서 호출 수와 읽음·실패·남은 수다. 호출 하나의 진행률은 파서가 알려 주지 않으므로 추정하지 않는다.

**변경 요청** — 수집 제어(3.14), 재처리(3.12), 태그·접근 태그, 사용자 수정, 검토 대기열 처리, 개정 관계, 영구 전환. 모델·설정 변경은 문서 변경 요청이 아니며 10.1의 설정 접근 확인을 따른다.

- 검색·열람할 수 있다는 사실(`can_access`, 진행 상태 확인)을 변경 권한으로 쓰지 않는다. 변경 요청의 허용 여부는 기존처럼 앞단이 판단하며, 이 시스템은 기능별 변경 권한 정책을 두지 않는다.
- 이 시스템은 변경 요청에 다음만 적용한다. (1) 대상 문서가 요청자에게 진행 상태 확인으로도 보이지 않으면 `DOCUMENT_NOT_FOUND`. (2) 승인 대기 제한(3.12 임대 조건, 3.14 판정 순서). (3) 아래 처리 중 접근 권한 변경 제한. 다른 절은 이 규칙을 참조만 한다.
- 승인·거부는 변경 요청이 아니라 승인 검토이며 `document_approval` 권한이 필요하다(3.13).

**처리 중 접근 권한 변경** (구조 방안 5.4)

- 접근 태그 변경(`PUT .../access-tags`)처럼 문서의 접근 권한을 바꾸는 변경 요청은 문서의 수집·정밀 처리가 끝났을 때만 받는다. 영구 전환(`persist`) 등 기존 기능이 컬렉션·접근 속성의 변경을 수반하는 경우도 같은 제한을 적용한다. 처리 중이면 `CONTROL_NOT_ALLOWED`다. 처리 중 여부를 판정하는 구체적인 조건은 구현계획에서 정한다.
- 문서별 개별 사용자 권한 부여·회수는 현재 계약에 없다. 향후 추가해도 같은 조건을 따른다(13.3).
- 하위 문서에 상속되는 접근 태그 변경도 처리 중 권한 변경 금지와 상속 일관성을 함께 만족해야 한다. 구체적인 일괄 요청 처리·보류 방식은 구현계획에서 정한다. 현재 기능 외의 개별 권한 변경 API를 추가하지 않는다.
- 처리 중에도 받는 것: 승인·거부(3.13), 수집 중단에 따른 삭제와 비노출, 일시 중단·재개·재처리(3.14), 판별 결과에 따른 승인 대기 전환(3.13). 이들은 권한 변경이 아니다.

**사전 필터** — 검색 채널(5.2)은 후보 생성 전에 `AccessFilter`를 적용한다.

**`AccessFilter`**: `{ scope: AccessScope, requested: { collection_ids?, document_ids?, tags? }, user_id: UserId, can_access_other_documents: boolean, excluded_document_ids: DocumentId[] }`.

- 사전 필터에 쓰는 문서 접근 속성(논리): `collection_id`, `access_tags`, `tags`, 소유자, 보안 분류, 승인 조건 충족 여부, 상위 문서. 이 중 승인 조건 충족 여부는 판정 3(`approval_state ∈ { not_required, approved }`)의 결과이며 사용자와 무관한 문서 공통 값이다. 사용자별 판정(판정 2·4)은 `AccessFilter`의 요청자 값과 이 속성들을 대조해 조회 때 정한다. 판정 4는 일반·보안 문서 모두에 적용하며 보안 분류에 따라 소유자 조건을 생략하지 않는다. 속성 변경은 재임베딩하지 않는다.
- `excluded_document_ids`는 삭제, 접근 태그 철회, 승인 조건 미충족 전환, 보안 분류 변경, 상위 문서 차단 등으로 현재 요청자가 접근할 수 없지만 색인 속성 반영이 확인되지 않은 문서와 실행 중 제외된 문서다. PostgreSQL 상태 및 실행의 고정 범위를 기준으로 계산한다. 색인 반영 완료 후에도 실행 중 이미 제외된 문서는 다시 넣지 않는다. 보안 상태가 바뀌었다는 이유만으로 여전히 접근 가능한 소유자·승인 권한자의 문서를 정상 미발견으로 처리하지 않는다. 색인 지연으로 허용 범위를 정확히 적용할 수 없으면 필요한 재조회 또는 미완료 처리로 구분한다.
- 필터의 물리 구현(색인 필드, 조인)은 저장소 구현 설계에서 정한다. 게시 스냅샷 필터(4.4)와 함께 적용하며 서로 대신하지 않는다.
- 스냅샷 검색의 일반 태그·컬렉션·유효본 필터는 4.4에서 고정한 집합을 후보 생성 전에 정확히 적용한다. 현재 문서 접근 속성은 별도로 적용한다. 색인 갱신 지연 중 승인 조건·접근 속성의 제한을 반영하며, 새로 허용된 문서를 기존 실행에 추가하지 않는다. 후보 생성 이후 보안 상태가 바뀌면 후보·순위·개수·이어 받기 및 확인 범위를 남은 대상에 맞춰 다시 확인한다. 필요한 경우 유효 범위로 검색을 다시 수행하며 단순 사후 제거를 정상 완료로 처리하지 않는다.

**적용 지점과 비노출**

- 도구 실행기(6.9)는 결과의 모든 항목을 `can_access`로 다시 확인한다. 이 확인은 사전 필터를 대신하지 않는 안전 확인이다. 사전 필터 이후 상태가 바뀌지 않았다면 문서 접근 판정에서 빠지는 항목이 없어야 한다.
- **제한과 실패의 구분:** 접근 판정을 처음부터 통과하지 못한 문서는 검색·완전성 판정의 대상이 아니다. 접근 가능한 문서의 처리 중 생긴 실패(도구 오류, 원본 미처리, 확인 방법 중단)는 `ToolOutcome`(`error`·`partial`)과 `CoverageGapReason`으로 그대로 남기며 `empty`나 `not_found`로 바꾸지 않는다. 실행 중 보안 판별·승인 상태가 바뀌어 접근할 수 없게 된 문서는 8.5의 근거 재확인과 7.6의 범위 재계산으로 처리한다.
- 건수(`total_count`, `SearchCounts`, `ExactMatchCoverage.scanned_document_count`), 완전성(`Completeness`, `CoverageReport`), 능력 정보(`child_documents`)는 접근 가능한 대상만 계산한다. 접근 판정 때문에 빠졌다는 사실을 나타내는 필드·이유 코드·메시지를 두지 않는다.
- 캐시 키에는 `access_fingerprint`(1.7)와 관련 문서들의 `DocumentSecurityState.state_version`을 넣는다. 둘 중 하나라도 다르면 캐시를 쓰지 않는다. 일치하더라도 반환 전 문서 삭제·현재 접근 속성·상위 문서 접근 및 스냅샷에 대한 공통 판정을 적용한다.
- 모델 입력에는 `can_access`를 통과한 내용만 넣는다(6.2). 보안 판별 자체의 입력은 3.13에 따라 접근 가능한 판별 대상 내용만 허용한다. 수집 단계의 모델 호출은 1.7과 3.13의 수집 규칙을 따른다.
- **관계:** 관계는 관계를 소유한 문서·세대, 양 끝 문서와 `Relation.evidence_locations`의 문서(관계를 추출한 출처)가 모두 `can_access`를 통과할 때만 돌려준다.
- **파생 결과:** 질의·계산 결과처럼 여러 문서에 의존하는 결과는 `EvidenceRef.document_ids`(1.2)의 문서가 모두 `can_access`를 통과할 때만 돌려주며, 외부 전송 정책도 그 문서들로 결합한다(1.7).
- 직접 조회의 미발견 오류는 없는 문서와 같은 코드·메시지로 응답하며 `details`에 사유를 넣지 않는다.

---

## 5. 검색 계약

구조 방안 5.1의 하이브리드 검색과 정확 조회를 정한다. 검색 서비스는 `search` 도구(6.3)의 구현이며, Agent는 융합 알고리즘을 직접 조작하지 않는다.

### 5.1 검색 표현

**`Representation`** — 문서 모델에서 파생한 검색 단위(구조 방안 4.1 "검색 단위"). 기존 청크를 대체한다. 표현은 세대에 묶이지 않는 불변 데이터이고, 어느 세대에 속하는지와 세대별 속성은 게시 목록의 구성원 정보(`RepresentationMembership`)가 정한다(구조 방안 5.2 공통 원칙 1).

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `representation_id` | `RepresentationId` | Y | 아래 불변 필드 전체(`document_id`, `element_ids`, `kind`, `text`, `representation_version`, `element_type`, `section_element_id`, `page_numbers`, `excluded_from_fact_search`)를 정규화한 해시. `document_id`를 포함하므로 다른 문서의 같은 요소 ID·내용과 충돌하지 않고, 불변 필드가 하나라도 바뀌면 다른 식별자가 된다 |
| `kind` | `RepresentationKind` | Y | |
| `document_id` | `DocumentId` | Y | |
| `element_ids` | `ElementId[]` | Y | 1개 이상. 세대와 무관한 원본 요소 |
| `text` | `string` | Y | 색인할 본문 |
| `representation_version` | `string` | Y | 표현 생성 규칙 버전(기존 이름 유지) |
| `element_type` | `ElementType` | Y | |
| `section_element_id` | `ElementId \| null` | Y? | |
| `page_numbers` | `integer[]` | N | |
| `excluded_from_fact_search` | `boolean` | Y | 목차 등 사실 근거용 검색에서 뺄 표현(구조 방안 4.1) |
| `content_hash` | `string` | Y | `text`·`kind`·`representation_version`의 해시. 같은 내용의 표현을 찾을 때 쓰며 식별자로 쓰지 않는다 |

**`RepresentationMembership`** — 게시 목록 하나에 속한 표현과 그 세대의 속성. 저장 형태와 필터 반영 방식은 필터 후보(4.2)에 따른다.

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `publication_id` | `PublicationId` | Y | |
| `representation_id` | `RepresentationId` | Y | |
| `element_refs` | `ElementRef[]` | Y | 이 세대에서 `element_ids`가 가리키는 요소 |
| `quality_status` | `QualityStatus` | Y | 이 세대 기준 |
| `validity` | `Validity` (2.4) | Y | 기본 검색은 `effective`만(구조 방안 5장) |
| `effective_date` | `date \| null` | Y? | |
| `semantic_type` | `string \| null` | Y? | 문서 개요 표현의 구성원에서는 그 개요 호출이 알려 준 문서 유형(2.10). 다른 표현은 `null` |
| `language` | `string \| null` | N | 문서 개요 표현의 구성원에서는 그 개요 호출이 알려 준 주 언어(BCP 47, 2.10). 다른 표현과 알려 주지 않은 경우는 `null` |

- 세대마다 바뀔 수 있는 속성(요소 참조, 품질, 유효 상태)은 `RepresentationMembership`에 두고 표현 자체는 바꾸지 않는다.
- 색인의 사전 필터 속성은 표현, 구성원 정보, 문서의 접근 속성(4.9: `collection_id`·`access_tags`·`tags`·소유자·보안 분류·승인 조건 충족 여부·상위 문서)에서 얻는다. 태그·접근 속성 같은 문서 속성은 바뀌어도 재임베딩하지 않는다(구조 방안 4.4).

**`RepresentationKind`** 열거값: `block_chunk`, `section_summary`, `table_summary`, `table_row`, `form`, `diagram`, `document_overview`, `dataset_schema`.

**`EmbeddingRecord`**: `{ representation_id, embedding_model_id: ModelId, embedding_contract: string, embedding_input_hash: string, dimension_count: integer }`. `embedding_input_hash`는 실제 임베딩 입력(표현에서 임베딩 입력 생성 규칙으로 만든 문자열)의 해시다. `embedding_input_hash`와 `embedding_contract`(1.10)가 같으면 다른 표현·세대의 기존 벡터를 재사용한다. 하나의 표현은 임베딩 공간마다 기록 하나를 가진다.

### 5.2 검색 채널

**`SearchChannel`** 열거값: `lexical`(BM25·부분 문자열), `dense`(벡터), `exact_match`(정확 식별자·명칭 전체 일치).

**`SearchChannelState`**: `{ channel: SearchChannel, embedding_model_id?: ModelId, embedding_contract?: string, state: CapabilityState, reason?: string }`. `dense`는 임베딩 공간마다 하나다. 임베딩 준비 전 BM25만 가능한 문서는 `dense`가 `unavailable`이다. 그 공간으로 색인하지 않은 문서도 그 공간은 `unavailable`이다. 모델·색인 장애는 이 값이 아니라 오류(`DEPENDENCY_UNAVAILABLE`)다(3.10).

**`ChannelExecution`**: `{ channel: SearchChannel, embedding_contract?: string, outcome: ok | empty | partial | error | not_applicable, target_ranges: CheckedRange[], completed_ranges: CheckedRange[], error?: Error }`. `dense`는 공간별로 구분한다. 검색 호출에서 실제 실행 결과를 나타내며 문서의 가용 능력(`SearchChannelState`)과 구분한다. `error`는 오류 정보가 필수이고 `partial`은 수행한 범위와 실패 사유를 함께 남긴다. 해당 범위에 색인이 정상적으로 제공되지 않는 경우만 `not_applicable`이며 제공하기로 한 채널의 장애에는 쓰지 않는다.

### 5.3 검색 요청

**`SearchRequest`**

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `snapshot_id` | `SnapshotId` | Y | |
| `request_context` | `RequestContext` (1.7) | Y | 실행의 고정 접근 정보. 검색 서비스가 `AccessFilter`(4.9)로 바꿔 후보 생성 전에 적용한다 |
| `mode` | `ranked` \| `exact_match` | Y | |
| `query` | `string` | N | `ranked`에서 필수. 1–2000자(기존 상한 유지) |
| `exact_conditions` | `ExactMatchCondition[]` | N | `exact_match`에서 필수. 조건끼리 OR |
| `filter` | `SearchFilter` | N | |
| `representation_kinds` | `RepresentationKind[]` | N | 생략 시 사실 근거용 전체 |
| `channels` | `SearchChannel[]` | N | `ranked`에서 쓸 채널. 생략 시 가용한 `lexical`·`dense`. 기존 `method`(`bm25`·`dense`·`hybrid`)와 대응한다(10.4) |
| `embedding_model_ids` | `ModelId[]` | N | `dense`에 쓸 임베딩 모델. 스냅샷의 `embedding_spaces`(4.4) 안에서만 고를 수 있고, 생략하면 그 전부다 |
| `rerank` | `boolean` | N | 생략 시 `false`(기존과 같음) |
| `limit` | `integer` | Y | `ranked`는 한 번에 돌려받을 결과 수로 1–20(기존 상한). `exact_match`는 페이지 크기이며 전체 결과는 `cursor`로 끝까지 이어 받는다 |
| `cursor` | `string` | N | `exact_match`의 다음 페이지 |
| `result_unit` | `document` \| `element` \| `occurrence` | N | `exact_match`의 결과 단위. 생략하면 `element`. `occurrence`는 정확한 열거·등장 횟수·식별자 확인이 필요할 때만 쓴다 |

**`SearchFilter`**: `{ document_ids?: DocumentId[], collection_ids?: CollectionId[], tags_any?: string[], tags_all?: string[], section_refs?: ElementRef[], element_types?: ElementType[], page_range?: { start, end }, effective_on?: date, include_validity?: Validity[], quality_statuses?: QualityStatus[] }`. `tags_any`는 태그 중 하나 이상, `tags_all`은 모두 가진 문서다. 필터와 `AccessFilter`(4.9)는 후보 생성 전에 적용한다. 사후 필터로 대체하지 않는다(구조 방안 5.2 공통 원칙 5). 필터는 접근 범위를 좁힐 수만 있고 넓힐 수 없다.
- `section_refs`는 현재 스냅샷에 속한 문서·세대의 섹션만 받는다. 다른 문서에서 같은 논리 요소 ID가 나온다는 이유로 같은 섹션으로 처리하지 않는다.

**`ExactMatchCondition`**

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `target` | `identifier` \| `name` \| `text` | Y | 등록 식별자, 명칭·제목, 저장 원문 |
| `values` | `string[]` | Y | 정규화 용어와 확정 별칭. 의미상 관련된 확장 용어는 `expansion_values`에 따로 둔다 |
| `expansion_values` | `string[]` | N | 검색 확장 용어. 일치해도 확정 별칭으로 간주하지 않는다(구조 방안 7.5 규칙 4) |
| `normalization` | `Normalization[]` | Y | 적용할 정규화 |
| `match` | `token` \| `substring` \| `exact` | Y | `exact`는 `target = identifier` 또는 `name`에서 등록 식별자 또는 확정 명칭 값 전체가 같은 경우. `token`·`substring`은 일반 문자열 일치 |

**`Normalization`** 열거값: `unicode_nfc`, `case_fold`, `width_fold`(전각·반각), `whitespace_collapse`, `punctuation_strip`.

### 5.4 검색 응답

**`SearchResponse`**

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `mode` | `ranked` \| `exact_match` | Y | |
| `hits` | `Page<SearchHit>` (1.9) | Y | `ranked`는 `has_more = false`, `total_count = null` |
| `channels_used` | `ChannelExecution[]` | Y | 적용한 채널·공간별 실제 실행 결과(5.2) |
| `counts` | `SearchCounts` | Y | |
| `exact_coverage` | `ExactMatchCoverage` | N | `exact_match`에서 필수 |
| `rerank_error` | `Error` (1.8) | N | 재정렬 모델 실패. 검색 결과는 검색 순서대로 유지하고 `counts`의 재정렬 건수는 `null`이다 |

**`SearchHit`**

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `element_ref` | `ElementRef` | Y | 스냅샷에서 보이는 세대의 원본 요소(`RepresentationMembership`으로 해석). 순위 검색에서는 같은 요소의 여러 표현을 하나로 묶음. `exact_match`의 `result_unit = document`면 문서의 첫 일치 요소 |
| `representation_id` | `RepresentationId` | N | 순위 검색에서는 필수. 저장 원문·구조값의 정확 조회는 해당 표현이 없으면 생략 |
| `representation_kind` | `RepresentationKind` | N | 위와 같음 |
| `rank` | `integer` | N | 순위 검색은 1부터, 정확 조회는 순위가 없으면 생략 |
| `score` | `number \| null` | Y? | 같은 응답 안에서만 비교 가능 |
| `matched_channels` | `SearchChannel[]` | Y | |
| `excerpt` | `string` | Y | 원문 발췌 |
| `generated` | `boolean` | Y | 발췌가 요약 등 모델 생성 텍스트면 `true` |
| `source_locations` | `SourceLocation[]` | Y | |
| `provenance` | `Provenance` | Y | |
| `quality_status` | `QualityStatus` | Y | |
| `occurrences` | `{ char_span?: CharSpan, source_location: SourceLocation, element_range?: ElementRange }[]` | N | `result_unit = occurrence`일 때 요소 안의 실제 발생 위치. 문자열은 `char_span`, 구조값은 원본 위치 및 필요한 셀·행 범위로 나타낸다 |
| `occurrence_count` | `integer` | N | `result_unit = occurrence`일 때 요소 안의 발생 횟수 |
| `boundary_context` | `BoundaryContext[]` | N | 문단 경계를 확인할 수 없는 경계 너머의 본문. 앞·뒤 각각 최대 1개 |
| `boundary_context_omitted` | `boolean` | N | 응답 크기 때문에 뺀 문맥이 있으면 `true` |

- 정확 일치의 발생 위치·횟수는 문서 모델에서 실제 원본 발생을 기준으로 센다. 같은 표·도식의 구조값이 `Element.text`에 직렬화되어 있어도 구조값과 직렬화 텍스트를 중복 집계하지 않는다. 모델 생성 표현(요약 등, `generated = true`)과 같은 요소의 여러 파생 표현에서 반복된 내용은 원본의 발생으로 세지 않는다. `ExactMatchCoverage`는 `result_unit`에 맞춰 일치 문서 수·일치 요소 수·발생 수를 함께 준다.
- **데이터셋 표의 정확 일치:** 요약 텍스트·검색 표현이 아니라 원본 셀만 대조한다. 요소가 가진 셀(작은 표는 모든 셀, 큰 표는 머리글 셀)과, 표 데이터셋 `cells` 층의 `norm`(2.5.8)으로 질의 프로세스에서 고른 후보 셀을 기존 일치 규칙으로 확정한다. 후보가 상한(5,000셀)을 넘거나 조회가 실패한 표, 데이터셋을 읽을 수 없는 표는 그 원본 단위를 확인하지 못한 범위(`scope_completeness.unconfirmed_ranges`)로 남긴다.

**`BoundaryContext`**: `{ side: "before" | "after", element_ref: ElementRef, excerpt: string, truncated: boolean, source_locations: SourceLocation[], provenance: Provenance, quality_status: QualityStatus }`. 결과 요소의 글이 이 본문과 이어지는지는 **확인되지 않았다.** 연결 관계(2.9 `continues`)를 만들거나 저장하지 않고, 두 글을 합치지 않는다. 예외는 보조 판정 `b`가 `continues`로 판정한 쌍이다(3.16). 이 쌍(여러 쪽에 이어지면 연속한 요소 전체)은 **하나의 검색 표현**으로 이어 붙여 순위 검색·정확 일치·임베딩·모델 입력의 대상으로 삼는다. 표현은 구성 요소 전부를 가리키며, 인용과 원본 위치는 요소별로 남는다. 구성 요소의 개별 표현은 만들지 않아 같은 글이 두 번 걸리지 않는다. 관계의 출처는 `model_generated`로 밝힌다.

**판단 기준**은 파일 형식이 아니라 요소를 만든 읽기 결과가 문단 경계를 주는가다(2.5 `Element.paragraph_bounds`).

| 읽기 결과 | 예 | 처리 |
|---|---|---|
| 원본 문단의 시작과 끝을 확인할 수 있음(`stated`) | DOCX·HWP·HWPX의 직접 읽기 | 그 경계를 쓴다. 확인한 문단을 나누지 않는다. 경계 문맥 없음 |
| 확인할 수 없음(`unstated`) | PDF 텍스트층, 쪽·이미지 단위 문서 분석·OCR(원본이 DOCX·HWP여도 같다) | 아래 조건으로 경계 문맥을 찾는다 |

**경계.** `unstated` 본문 글 요소 둘이 읽기 순서에서 이어지고, 다음 중 하나일 때만이다.

- 쪽 경계: 두 요소의 쪽이 연속한다.
- 그림 경계: 두 요소 사이에 그림이 하나 이상 있고, 그 밖의 요소는 건너뛸 수 있는 것뿐이다.

같은 쪽에서 그림 없이 나뉜 본문은 대상이 아니다.

**이웃 선택.**

- 같은 문서, 스냅샷에 고정된 같은 세대에서만 찾는다.
- 읽기 순서는 문서 모델이 가진 순서(`Element.order`)다. 앞선 모듈이 파서·텍스트층이 반환한 순서로 만든 것이며(텍스트층은 레이아웃 모델의 읽기 순서, 문서 분석·OCR은 공급자가 낸 순서), 검색 단계는 순서를 새로 추정하거나 다시 정렬하지 않는다. 화면의 읽기 순서와 같은지는 확인하지 못한다. 문서 모델에서 순서를 확인할 수 없으면 그 방향의 문맥을 반환하지 않는다.
- 건너뛸 수 있는 요소는 그림, 그림 캡션, 머리글, 바닥글, 쪽 번호다.
- 문단이 다음 쪽으로 이어지는지는 읽기가 알려 주지 않는다. 각 조각은 따로 색인하고, 문맥은 연결 미확인으로 함께 준다.
- 제목, 목록, 표, 각주가 끼어 있거나, 상위 섹션이 다르거나, 사이에 읽지 못한 쪽이 있으면 그 방향은 생략한다.
- 순서, 쪽의 선후, 섹션 소속, 끼어 있는 요소의 종류를 알 수 없으면 추정하지 않고 그 방향을 생략한다. 한 요소 **안에** 섞인 머리글·캡션은 구분하지 못하므로 그 요소를 그대로 준다.
- 문장부호, 대소문자, 줄 바꿈 **하나만으로** 반환 여부를 정하지 않는다.
- 자리를 알 수 없는 글(`paragraph_bounds`가 없는 텍스트층·직접 추출의 글)이 경계 양쪽 쪽에 있으면 생략한다. 사이의 쪽이 읽히지 않았거나 요소가 하나도 없으면 생략한다.
- 접근 판정(4.9)과 검색 범위·필터를 통과하지 않는 요소는 반환하지 않는다.


- 보이는 글과 숨은 글(OCR 층)이 함께 있는 쪽은 둘의 읽기 순서를 알 수 없으므로 그 글에 `paragraph_bounds`를 두지 않는다.

**문맥이 없다는 것은 내용이 이어지지 않는다는 뜻이 아니다.**

**발췌와 위치.** 방향별 최대 1,000자다. 앞 본문은 마지막, 뒤 본문은 처음을 준다. `element_ref.range`는 발췌의 `char_span`이다. `truncated`는 요소 전체를 주지 않았으면 `true`다. `source_locations`는 발췌에 해당하는 위치를 주고, 좁힐 수 없으면 요소의 위치를 그대로 준다. `read`로 전체를 열 때는 접근·범위 조건을 다시 확인한다.

**응답 크기.** 한 응답의 `boundary_context` 발췌 합은 10,000자 이하다. 이 상한은 검색 결과와 별도이며, 문맥 때문에 검색 결과를 줄이지 않는다. 검색 순위가 높은 결과부터(순위가 없으면 응답 순서) 각 결과의 `before`, `after`를 차례로 채운다. 남은 상한에 들어가지 않는 문맥은 자르지 않고 통째로 빼며, 그 결과에 `boundary_context_omitted = true`를 둔다.

**검색과의 관계.** 순위 검색과 정확 일치 모두에 붙는다. 일치 여부는 검색된 요소 안에서만 판단하며, 경계 문맥은 일치 건수·발생 위치·점수·`ExactMatchCoverage`에 넣지 않는다. 요소 경계를 넘는 문구를 찾는 기능이 아니다.

**근거 등록.** 각 `BoundaryContext`는 검색 결과와 구별되는 항목("검색 일치 아님, 연결 미확인")으로 도구 결과와 근거 장부에 별도 근거 식별자로 등록한다. 코드는 이를 일치 결과나 지지 근거로 판정하지 않는다. 지지·반박·문맥 여부는 다른 근거처럼 판정 단계에서 정한다(`read`의 주변 요소처럼 `context`로 고정하지 않는다). 답변이 사용하면 그 요소의 원본 위치로 인용한다. 같은 응답의 검색 결과이기도 한 요소는, 그 결과의 발췌가 경계 부분을 이미 담고 있으면 항목을 따로 만들지 않는다.

**`SearchCounts`**: `{ retrieved_count: integer, reranked_count: integer | null, returned_count: integer }`. 기존 `search_counts`의 값 이름을 유지한다. 접근 가능한 후보만 센다(4.9).

**`ExactMatchCoverage`**: `{ conditions: ExactMatchCondition[], scanned_document_count: integer, matched_document_count: integer, matched_element_count: integer, occurrence_count: integer | null, scope_completeness: Completeness, exhausted: boolean }`. `occurrence_count`는 `result_unit = occurrence`일 때만 값이 있다. `exhausted = true`는 일치 집합 전체를 반환했다는 뜻이며 조건에 대한 완전성만 나타낸다. 동의어·암묵적 의미까지 찾았다는 뜻이 아니다.

### 5.5 순위 규칙

순위 규칙은 구조 방안 5.1 표를 따르며 다음을 계약으로 고정한다.

- 원문 식별자 일치가 의미 유사성에 밀려 제외되지 않는다(기존 `prioritize_identifiers` 동작).
- 같은 원본 요소에서 나온 여러 표현은 `element_ref` 기준으로 한 결과로 묶는다.
- 여러 임베딩 공간을 쓰면 `lexical`은 한 번만 실행하고 `dense`는 서로 다른 `embedding_contract`마다 스냅샷의 질의 인코더 설정으로 한 번씩 검색한 뒤, 모든 채널의 결과를 순위로만 결합한다(기존 RRF). 서로 다른 공간의 점수를 직접 비교·평균하지 않는다. 이 때문에 `SearchHit.score`는 같은 응답 안의 결합 순위 점수다.
- 적용되는 채널·공간 중 일부에서 장애가 생기면 정상 결과를 반환할 수 있으나 `ToolOutcome = partial` 및 해당 `ChannelExecution`의 오류를 기록한다. 정상 결과가 전혀 없고 적용 채널이 모두 실패하면 `error`다. 정상 조회 결과가 0건이더라도 적용 채널의 미완료가 있으면 `empty`로 처리하지 않는다. `ranked_search`의 완료 여부는 적용 채널·공간별 정상 수행을 확인한다(7.4).
- 재순위나 다른 모델에 넘길 후보 중 보안 판별되지 않은 내용은 넘기기 전에 판별한다(3.13). 판별로 접근할 수 없게 된 후보는 뺀다.
- 질의 재작성은 질의의 정확 식별자를 지우지 않는다.
- 기존 구현의 순위 검색 설정값: 검색 후보 수(`retrieval_top_n`) 기본 25(XLSX 명시 범위 50, 최대 100), 재순위 뒤 남기는 결과 수(`rerank_top_n`) 기본 5(XLSX 명시 범위 10, 최대 20, 후보 수 이하), 반환 수 상한 20. 재순위는 후보 전체를 입력으로 받는다. 이 값은 순위 검색(`mode = ranked`) 한 번의 후보·결과 수일 뿐이며, 정확 일치 조회·구조 질의·범위 대조의 완료 조건이나 Agent의 전체 탐색 범위를 제한하지 않는다(그런 조회는 이어 받기로 끝까지 확인한다, 7.4).
- 재순위 모델은 `TaskType.reranking`의 모델 결정 규칙(1.10)으로 고르며, 후보 문서들의 결합 `DataPolicy`(1.7)를 만족하는 모델이 없으면 재순위를 건너뛰고 `reranked_count = null`로 둔다.

---

## 6. 도구 계약

구조 방안 7.3의 도구 5개를 정한다. 구조 방안과 같은 이름을 쓴다.

| 도구 | 하는 일 |
|---|---|
| `search` | 순위 검색, 정확 조건의 전체 일치 조회 |
| `read` | 요소 열람, 확정 범위의 코드 대조 |
| `query` | 표 데이터셋에 대한 구조화 질의(모델이 쓴 SQL의 검증·격리 실행) |
| `get_relations` | 관계 조회 |
| `calculate` | 확인된 값의 계산 |

### 6.1 공통 호출과 결과

**`ToolCall`**

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `tool_call_id` | `ToolCallId` | Y | |
| `run_id` | `RunId` | Y | |
| `tool` | `ToolName` | Y | 열거값 `search`, `read`, `query`, `get_relations`, `calculate` |
| `snapshot_id` | `SnapshotId` | Y | 실행의 스냅샷. 도구마다 바꿀 수 없다 |
| `request_context` | `RequestContext` (1.7) | Y | 실행 시작 때 고정한 접근 정보. 도구마다 바꿀 수 없다 |
| `action_id` | `ActionId` | N | 이 호출을 실행한 작업(8.3). 결과를 쓰는 확인 방법은 `Action.check_ids`가 가리킨다 |
| `input` | 도구별 입력(6.3–6.8) | Y | |
| `deadline_ms` | `integer` | Y | 실행 제어기가 실행 한도에서 예약한 시간 |

**`ToolResult`**

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `tool_call_id` | `ToolCallId` | Y | |
| `tool` | `ToolName` | Y | |
| `outcome` | `ToolOutcome` | Y | |
| `error` | `Error` | N | `outcome = error`·`unsupported`일 때 필수 |
| `performed` | `PerformedScope` | Y | 실제 수행한 방법·조건·범위 |
| `output` | 도구별 출력 | N | 아래 표의 결과 상태별 규칙을 따른다 |
| `elapsed_ms` | `integer` | Y | |

**`ToolOutcome`** 열거값

| 값 | 뜻 |
|---|---|
| `ok` | 요청 범위를 수행했고 결과가 있음 |
| `empty` | 적용되는 확인을 정상 완료했고 해당 요청의 결과가 없음. 미완료 채널·범위 또는 아직 반환할 결과가 있으면 전체 미발견으로 쓰지 않음 |
| `partial` | 일부 범위·필수 채널·요청 결과만 정상 수행함. 남은 범위 또는 미완료 채널·이어 받기를 기록 |
| `unsupported` | 대상·능력이 이 연산을 지원하지 않음. 수행하지 않음 |
| `error` | 실행 실패. 수행 범위는 `performed`에 기록 |

| 결과 상태 | `output` | `error` | `performed` |
|---|---|---|---|
| `ok` | 필수 | 없음 | 이 호출에서 요청한 작업 범위의 미완료가 없음. 정상 페이지의 이어 받기는 전체 확인 완료와 별개 |
| `empty` | 필수. 결과 목록은 비어 있음 | 없음 | 미완료 범위·채널·반환할 결과가 없음 |
| `partial` | 필수. 수행한 범위의 결과(정상 채널의 0건도 가능) | 선택(중단 원인) | 미완료 범위·채널·이어 받기 중 해당 정보를 남김. 범위가 모두 읽혔어도 채널 또는 반환 결과가 미완료이면 `partial` 가능 |
| `unsupported` | 없음 | 필수 | 수행 범위 없음 |
| `error` | 없음 | 필수 | 실패 전까지 수행한 범위 |

- `empty`와 `error`·`unsupported`·`partial`을 섞지 않는다. 정상적으로 반환한 페이지에 다음 커서가 있으면 확인 방법은 `awaiting_continuation`이며, 그 페이지의 성공은 전체 확인 완료를 뜻하지 않는다. 실패·미지원을 빈 결과로 돌려주지 않는다(구조 방안 7.3).
- 도구 결과 전체는 `RunStore.save_tool_result`(4.5)로 불변 보존되며 `(run_id, tool_call_id)`로 다시 연다.

**`PerformedScope`**

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `method` | `CheckType` (7.4) | Y | 실제 수행한 확인 방법 종류 |
| `exhaustive` | `boolean` | Y | 이 호출까지 이어 받은 결과로 조건에 맞는 결과 집합 전체를 순위 절단 없이 확인했는지. 마지막 범위를 받은 호출에서만 `true`가 될 수 있다. 순위 검색은 항상 `false`. 확인 방법 단위의 누적 판정은 `Check.performed`(7.4)가 한다 |
| `conditions` | `string[]` | Y | 적용한 조건의 정규화 표현(검색어·필터·정규화 규칙) |
| `target_ranges` | `CheckedRange[]` | Y | 수행 대상 범위 |
| `completed_ranges` | `CheckedRange[]` | Y | 이 호출에서 실제 조건 확인을 끝낸 범위. 범위를 확정하지 못하면 추정하지 않는다 |
| `unprocessed_ranges` | `CheckedRange[]` | Y | 대상 중 수행하지 못한 범위 |
| `continuation` | `Continuation` (1.9) | Y | 남은 결과가 있는지 |

- 결과 페이지 범위와 실제 확인 범위는 다르다. 행·셀·문자 등 실제 확인을 끝낸 범위를 기록하고, 이어 받기나 `offset`에 따른 결과 절단 여부는 `continuation`·`exhaustive`로 따로 관리한다. 정형 집계가 전체 입력을 읽었더라도 그룹·행 목록의 요청 범위를 모두 반환하지 않았으면 그 목록의 전체 확인은 완료되지 않는다. `error`에서 결과를 보존하지 못한 수행 범위는 후속 확인의 완료 범위로 누적하지 않는다.
- 표 데이터셋 질의(`query`, 6.5)는 연속 조회(커서)를 제공하지 않는다. 결과는 한 번에 상한(100행)까지만 돌려주며, 넘으면 `truncated = true`, `performed.exhaustive = false`이고 `continuation.has_more = false`다. 전체 확인이 필요하면 집계로 다시 쓰거나 범위를 좁혀 다시 질의한다.

### 6.2 LLM에 전달하는 정보

- 실행기는 `ToolResult`를 근거 장부에 저장하고, LLM에는 근거 장부에서 만든 입력만 전달한다. 근거 항목은 장부의 식별자(답변 입력에서는 그 순번), 발췌, 품질과 필요한 요소 참조·구조값을 담는다.
- 계산값·그룹 집계처럼 요소 하나의 발췌로 나타낼 수 없는 결과는 저장된 도구 결과의 항목 내용(아래 `query`·`calculate`의 `content`)을 함께 담는다.

| 도구 | `content` |
|---|---|
| `search` | `{ excerpt, rank?, matched_conditions? }`. 순위 또는 확인 범위는 `performed`로 |
| `read` | `{ text?, structure? }`. `structure`는 필요한 셀·축·노드·간선·양식 항목만, 주변 문맥은 별도 항목으로 |
| `query` | `{ sql, interpretation, columns: { name, type, unit?, unit_state? }[], rows, row_count, truncated, lineage, warnings, conditions, unmatched_values?, row_headers?, table_context? }`. `rows`는 반환한 행 전체(최대 100행)이며 값은 확정 단위면 기준 단위의 수치, 아니면 원문이다. `lineage`는 계보 수준(`row` \| `group` \| `table`), `conditions`는 SQL 조건의 리터럴(6.5)이다 |
| `get_relations` | `{ relation_type, direction, endpoint, evidence_excerpt? }` |
| `calculate` | `{ result, unit, operation, operand_refs }` |

- LLM은 입력에 있는 근거 식별자(또는 순번)로만 근거를 지목·인용하고 근거 내용을 만들지 않는다.
- 처리 경로·공급자·판별 신호·원본 형식은 LLM 입력에 넣지 않는다. 문서 내용은 데이터로만 전달하고 지시로 취급하지 않는다.
- 입력 한도에 맞춰 잘랐거나 뺀 부분은 그 항목에 `truncated`로 표시한다. 요약에서 예외·단서가 빠졌을 수 있다는 표시이며, 필요한 범위는 `read`로 다시 연다.

### 6.3 `search`

**입력**: `SearchRequest`(5.3)에서 `snapshot_id`·`request_context`를 뺀 필드. 두 값은 `ToolCall`에서 가져온다.

**출력**: `SearchResponse`(5.4).

- `mode = ranked`: `performed.method = ranked_search`, `exhaustive = false`.
- `mode = exact_match`: `performed.method = exact_match_scan`. 모든 페이지를 소비하고 `exact_coverage.exhausted = true`일 때만 `exhaustive = true`다. 대상 채널이 없으면 `outcome = unsupported`, `CAPABILITY_UNAVAILABLE`.

### 6.4 `read`

**입력**

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `mode` | `view` \| `scan` | Y | |
| `element_ref` | `ElementRef` | N | `view`에서 필수 |
| `context` | `{ before: integer, after: integer }` | N | `view`에서 앞뒤로 함께 열 요소 수 |
| `scan_scope` | `SourceRange[]` 또는 `ElementRef[]` | N | `scan`에서 필수. 확정된 대상 범위 |
| `scan_conditions` | `ExactMatchCondition[]` 또는 `ValueCondition[]` | N | `scan`에서 필수. 코드로 대조 가능한 조건만 받는다 |
| `cursor` | `string` | N | |

**`ValueCondition`**: `{ field: string, operator: FilterOperator, value: TypedValue }`. 표·양식·데이터셋의 구조값 조건이다.

**`FilterOperator`** 열거값: `eq`, `ne`, `lt`, `lte`, `gt`, `gte`, `contains`, `is_blank`, `not_blank`.

**출력 — `view`**: **`ReadView`**

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `element` | `Element` (2.5) | Y | 확장 포함. 유형 묶음의 `read_view`가 범위에 맞게 자른다 |
| `context_elements` | `Element[]` | N | |
| `capabilities` | `ElementCapabilities` (3.10) | Y | |
| `region_image_available` | `boolean` | Y | 저하 근거의 원본 영역 이미지 제공 가능 여부(정책·모델 허용 포함) |
| `continuation` | `Continuation` (1.9) | Y | 긴 요소의 다음 범위 |

**출력 — `scan`**: `Page<{ element_ref: ElementRef, matched_condition: integer, excerpt: string }>`. `performed.method = range_scan`. 저장된 원문·구조값만 대조하며 원본 파일을 새로 읽거나 파싱하지 않는다. 의미 조건은 받지 않는다(`TOOL_INPUT_INVALID`).

**데이터셋 표(2.5.2·2.5.8)**

- `view`: 작은 표는 요소가 가진 모든 셀로 보인다. 큰 표는 요소(머리글 셀과 요약)와 데이터셋의 열 정보(이름·타입·단위·역할, 행 수, 모양, 구조 상태)를 보이고, `ElementRef.range`(`row_range`·`cell_range`, 원본 격자 좌표)를 주면 그 범위의 셀을 `cells` 층에서 읽어 최대 200행까지 보인다.
- `scan`의 `ExactMatchCondition`은 데이터셋 표의 원본 셀을 5.4의 데이터셋 정확 일치 규칙으로 대조한다. 후보가 상한을 넘어 정확히 대조할 수 없는 표는 미처리 범위로 남긴다.
- `scan`의 `ValueCondition`은 표의 질의 뷰(6.5)에서 SQL로 실행하므로 수치는 열의 기준 단위로 비교한다. `field`는 열 표시 이름이며 없는 열이면 `TOOL_INPUT_INVALID`다. 값의 확정 단위가 열의 확정 단위와 다르거나, 백분율 값을 백분율이 아닌 열과 비교하면 `TOOL_INPUT_INVALID`다. `cell_range` 밖의 열에 대한 조건은 정확히 지킬 수 없으므로 미처리 범위다.

### 6.5 `query`

표 데이터셋(2.5.8)에 대해 모델이 쓴 SQL을 실행한다. 모델은 질문과 표 카드(아래)를 보고 SQL 한 문장과 그 SQL이 구현하는 해석문을 쓰고, 코드는 SQL을 허용 목록으로 검증한 뒤 격리된 질의 프로세스에서 실행한다. 결과에는 타입이 있는 값, 결과가 의존하는 원본 행(계보), 확정을 막거나 알리는 경고가 붙는다. 기존 XLSX `QueryPlan` 계약(연산·`ColumnRef`·`TableFilter`·`ApprovedJoin`/`MappedJoin`·`offset`·`cursor`)은 쓰지 않는다. 필터·그룹·정렬·조인·중복 제외 개수 같은 분석은 SQL로 쓴다.

**입력**: **`TableQuery`**

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `tables` | `QueryTable[]` | Y | 질의할 표. 1–4개. 여기 적은 표만 접근 판정 후 질의 프로세스에 올라간다 |
| `sql` | `string` | Y | SELECT 한 문장. 1–20,000자. 별칭이 만드는 뷰 이름만 쓸 수 있다 |
| `interpretation` | `string` | Y | SQL이 구현하는 질문의 해석(가정 포함). 1–2,000자. 모델이 판단한 단위와 그 근거도 여기에 적는다 |

**`QueryTable`**: `{ alias: string, target: ElementRef }`. `alias`는 `^[a-z][a-z0-9_]{0,30}$`이며 별칭끼리 서로 다르고, 다른 별칭의 뷰 이름(`t__all`·`t__cells`)과 같을 수 없다(어기면 `TOOL_INPUT_INVALID`). `target`은 스냅샷에서 보이는 세대의 `table` 요소이며 범위(`range`)는 무시한다. 보이지 않거나 없는 요소는 `EVIDENCE_NOT_FOUND`, 데이터셋이 준비되지 않은 표(격자 표, 데이터셋 실패)는 `unsupported`(`CAPABILITY_UNAVAILABLE`)다.

**질의 뷰** — 별칭 `t`마다 세 이름을 만든다. 열 이름은 `DatasetColumnInfo.name`(큰따옴표 식별자)이다.

| 이름 | 내용 |
|---|---|
| `t` | 기본 데이터 뷰. 데이터 행과 합계인지 확정하지 못한 행(`uncertain_total`)을 담고, 검증된 합계 행은 뺀다(교차표는 검증된 합계 열도 뺀다). 숨김 행도 담고 `_hidden`으로 표시한다. `_row`는 원본 격자 행 번호라 `ORDER BY _row`가 표 순서다. 확정 단위의 수치는 기준 단위로 보인다(저장값 × 배율: 천원 열은 원으로). 확정되지 않은 수치는 적힌 그대로다. 교차표(`layout = long`)는 행 머리 열, 열 머리, `값`, `단위`, `단위 상태`, `열 구분` 열이다 |
| `t__all` | `records` 층의 모든 행과 `_kind`(`data` \| `total` \| `uncertain_total`) |
| `t__cells` | `cells` 층: `_row`, `col`, `text`, `value_type`, `num`(`unit`의 기준 단위), `dt`, `unit`, `header`, `hidden`, `note`(각주 표시), `norm` |

구조를 해석하지 못한 표(`unresolved`)는 `t__cells`만 있다.

**SQL 검증** — 고정한 버전의 DuckDB 파서로 AST를 얻어(실행하지 않음) 전체를 허용 목록으로 검사한다. 모르는 노드는 거부한다.

| 대상 | 규칙 |
|---|---|
| 문장 | 정확히 한 문장의 SELECT(집합 연산, 재귀 아닌 CTE 포함). 여러 문장, SELECT가 아닌 문장, `SUMMARIZE`·`DESCRIBE`·`SHOW`, 파일 읽기, 동적 PIVOT은 거부한다. `IN` 목록이 있는 PIVOT·UNPIVOT은 허용한다 |
| 표 | 이 질의의 뷰 이름과 CTE 이름만, 스키마 한정 없이. CTE 이름은 `_`로 시작하거나 뷰 이름과 같을 수 없다. 표 함수는 `unnest`만. 서브쿼리·조인 허용 |
| 함수 | 산술·문자열·날짜·집계·윈도·조건·유사도(`jaro_winkler_similarity` 등)의 고정 허용 목록. 파일·설정·환경·메타데이터를 읽는 함수, `query`·`read_*`·`glob`·`getenv`·`error`·`range`·`repeat`, 한 호출로 메모리를 키우는 `format`·`printf` 등은 없다 |
| 그 밖 | `USING SAMPLE`·`TABLESAMPLE`·`AT` 절·매개변수·재귀 CTE 거부, `QUALIFY` 허용. 너무 깊은 식은 거부한다. 여러 행을 돌려줄 수 있는 질의(GROUP BY 없는 집계 한 행이 아닌 질의)는 바깥에 `ORDER BY`가 있어야 한다 |

**실행** — 질의마다 전용 하위 프로세스(spawn 방식의 프로세스 풀)에서 실행한다. 부모가 허용한 Parquet 파일만 그 프로세스의 인메모리 DuckDB에 표로 올리고 뷰를 만든 뒤, 외부 접근·확장 설치와 자동 적재를 끄고 스레드 1개로 설정을 잠근다. SQL은 파일 경로를 볼 수 없다. 시간(기본 15초), DuckDB 메모리(기본 1GB)와 프로세스 메모리(기본 3GB, 감시해 넘으면 종료), 결과 행(100)·바이트(4MB)·셀 길이(10,000자) 한도를 둔다. 프로세스가 죽어도 API·작업자는 영향을 받지 않는다. 오류 메시지에서 셀 값은 지운다. 구문·바인딩 오류는 따옴표 리터럴을 `«값»`으로 바꾸고 세션이 아는 이름만 남기며, 실행 중 오류는 원문 대신 오류 종류와 확인할 점만 준다. 로그에도 이 메시지만 남긴다.

**출력**: **`TableQueryResult`**

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `query_hash` | `string` | Y | 위치 정보를 뺀 정규화 AST와 사용한 표들의 `content_hash`의 해시. 같은 질의를 같은 데이터에 다시 실행하면 같은 결과임을 확인하는 값이며 `EvidenceRef.query_plan_hash`(1.2)에 들어간다. 결과 자체는 `(run_id, tool_call_id)`로 연다 |
| `sql` | `string` | Y | 실행한 SQL(검증을 통과한 원문) |
| `interpretation` | `string` | Y | 입력의 해석문 |
| `tables` | `TableUse[]` | Y | SQL이 실제로 읽은 표 |
| `columns` | `ResultColumn[]` | Y | 결과 열 |
| `rows` | `TypedValue[][]` | Y | 결과 행(최대 100). 열 순서대로 |
| `row_count` | `integer` | Y | 결과 행 수 |
| `truncated` | `boolean` | Y | 한도 때문에 행을 다 돌려주지 못함 |
| `exhaustive` | `boolean` | Y | `truncated`가 아니면 `true` |
| `lineage` | `Lineage` | Y | 계보(아래) |
| `warnings` | `string[]` | Y | 아래 경고. 모르는 값은 표시만 하고 무시(0.4) |
| `unmatched_values` | `{ column: string, value: string, similar_values: string[] }[]` | N | 빈 결과에서 어떤 행에도 없는 조건 리터럴과 비슷한 저장값(최대 10개) |
| `row_headers` | `RowHeaderValues[]` | N | 단위가 확정되지 않은 수치가 있을 때, 읽은 원본 행의 행 머리 값 |
| `table_context` | `TableContext[]` | N | 단위가 확정되지 않은 수치가 있거나 읽은 값에 각주 표시가 있을 때, 읽은 표의 캡션·머리글·연결 요소·주변 글·각주 표시 |
| `source_ranges` | `ElementRef[]` | Y | 결과가 의존하는 범위. 계보가 행을 지목하면 그 원본 격자 행 구간(`row_range`), 그 밖에 읽은 표는 표 전체 |
| `checked_ranges` | `ElementRef[]` | Y | 읽은 표 전체 |

**`TableUse`**: `{ alias: string, target: ElementRef, dataset_id: string, content_hash: string, columns: string[] }`. `columns`는 SQL이 이름으로 쓴 그 표의 열이다.

**`ResultColumn`**: `{ name: string, sql_type: string, value_type: ValueType, approximate?: boolean, unit?: string, unit_state?: confirmed | unconfirmed | not_applicable, source?: string }`. 별칭 없는 집계 열은 읽을 수 있는 이름을 받는다(`sum("금액")` → `금액 합계`, `count_star()` → `건수`). 결과 열이 한 표의 열이거나 단위를 유지하는 집계(`sum`·`min`·`max`·`avg` 등)이면 그 열의 기준 단위와 `unit_state`를, 개수·순위 계열이면 `not_applicable`을, 그 밖의 수치 식이면 `unconfirmed`를 가진다. `source`는 원천 열(`alias.열`)이다. 부동소수점 결과(평균·나눗셈 등)는 `approximate = true`다. 10진 결과는 SQL 자릿수의 꼬리 0을 뗀다.

**`Lineage`**: `{ level: row | group | table, rows?: RowLineage[][] }`. 계보는 실행하는 SQL의 AST를 고쳐 같은 실행에서 계산한다. 표 뷰 하나에서 집계 없이 읽은 결과는 `row`(결과 행마다 원본 행 하나), 표 뷰 하나에서 GROUP BY·집계로 만든 결과는 `group`(결과 행마다 그 값을 계산하려고 읽은 행, 최대 2,000개와 그 수. min·max도 그룹 전체), 조인·FROM의 CTE·서브쿼리·집합 연산·DISTINCT는 `table`(사용한 표만)이다. `rows`는 결과 행과 순서가 같다.

**`RowLineage`**: `{ alias: string, ranges: RowRange[], row_count: integer, complete: boolean }`. `ranges`는 원본 격자 행(0부터, 머리글 포함)의 연속 구간이며 200개까지다. 행이나 구간을 잘랐으면 `complete = false`다.

**경고** — 확정을 막는 경고가 있으면 실행은 성공해도 확정된 전체 결과가 아니다(7.4). 정보 경고는 확정을 막지 않는다.

| 경고 | 종류 | 조건 |
|---|---|---|
| `filter_value_not_found` | 확정 막음 | 결과가 비었거나 집계가 0행을 읽었고, 글자 열과 비교한 조건 리터럴(`=`, `IN`, `LIKE`·`ILIKE`, `contains`, `lower(col) =`)이 그 열의 어떤 값에도 없음. `unmatched_values`에 비슷한 저장값을 담아 교정 사유가 된다. `LIKE`·`contains`는 조건 자신의 대소문자 규칙으로 다시 확인한다 |
| `empty_result_unverified` | 확정 막음 | 결과가 비었는데 위 방식으로 확인할 수 없는 조건(HAVING, QUALIFY, 조인 조건, 그 밖의 식)이 있음 |
| `unprocessed_cells_used` | 확정 막음 | 읽은 표 요소의 품질이 `unprocessed`(1.5) |
| `truncated` | 확정 막음 | 결과 한도 초과 |
| `mixed_units` | 확정 막음 | SQL이 쓴 열이 셀마다 단위가 다르거나, 단위가 다른 열을 한 식에서 더하거나 비교함(AST로 판정할 수 있는 산술·집계) |
| `ambiguous_total_rows` | 확정 막음 | 기본 뷰에서 읽은 범위에 합계인지 확정하지 못한 행이 있음 |
| `values_excluded` | 확정 막음 | SQL이 쓴 글자 열이 아닌 열(숫자·날짜 등)에 해석하지 못한 값이 있어 계산에서 빠짐 |
| `unconfirmed_unit` | 정보 | 단위가 확정되지 않은 수치 결과가 있음. 계산(6.8)에서는 확정을 막는다 |
| `structure_inferred` | 정보 | 구조를 추론한 표를 읽음 |
| `formula_cached` | 정보 | 수식의 저장된 결과가 있는 표를 읽음(1.6) |
| `approximate` | 정보 | 부동소수점 결과가 있음 |

**`RowHeaderValues`**: `{ column: string, values: string[], complete: boolean }`. 결과에 단위가 확정되지 않은 수치가 있고 계보가 행을 지목할 때, 계보의 원본 행(최대 2,000행)에서 행 머리 역할의 열(행 이름, 단위 열, 교차표의 열 머리)이 가진 값(조합 200개, 열마다 값 20개까지)이다. 잘랐으면 `complete = false`. 코드는 이 값으로 단위를 정하지 않으며 모델이 판단한다(단위 열의 값은 그 행의 금액에 해당하고 비율·연도·코드에는 해당하지 않음).

**`TableContext`** — 읽은 표 하나가 셀 밖에서 말하는 것. 결과에 단위가 확정되지 않은 수치가 있거나 읽은 값에 각주 표시가 있으면 읽은 표마다 붙는다.

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `alias` | `string` | Y | |
| `caption` | `string` | N | 표의 캡션 또는 제목 행 |
| `headers` | `ColumnHeaders[]` | N | SQL이 쓴 열 중 머리글이 여러 단인 열의 머리글 경로 |
| `linked` | `ContextText[]` | N | 구조 관계로 연결된 요소: 캡션 요소(`caption_of`, 캡션과 같은 글이면 생략)와 표의 각주(`footnote_of`, 쪽을 넘는 표는 모든 부분의 각주, 최대 10개) |
| `nearby` | `ContextText[]` | N | 관계가 확정되지 않은 참고 문맥: 같은 부모 아래 표 바로 앞뒤의 글 요소 2개씩, 표 부분들의 원본 단위에 있는 다른 각주(최대 5개) |
| `cell_notes` | `string[]` | N | 값에 붙은 각주 표시(`*`, `주1)` 등). 계보가 행을 지목하면 읽은 행과 SQL이 쓴 열의 값에 붙은 표시, 아니면 표 전체의 표시(최대 20개) |
| `cell_notes_scope` | `values_read` \| `table` | N | `table`이면 표시가 읽은 값에 붙었는지 확인되지 않았다. 답변은 그 각주를 특정 수치에 붙이지 않는다 |
| `cell_notes_complete` | `boolean` | N | 행·표시를 잘랐으면 `false` |

**`ContextText`**: `{ text: string, relation?: string, position?: before | after | same_unit }`. 문맥 글은 300자까지다. **`ColumnHeaders`**: `{ column: string, header_path: string[] }`. 상위 머리글의 단위·조건(`매출액(억원) > 2022`)은 그 열의 확정 단위가 아니다(1.6).

**규칙**

- **표 카드(질의 전):** 모델이 SQL을 쓰기 전에 실행기가 후보 표마다 카드를 만든다(한 요청에 4개까지). 카드는 별칭, 캡션, 모양, 구조 상태, 행 수, 열(이름·타입·역할·다단 머리글 경로·확정 단위와 단위 상태·합계 열 구분·빈 값과 해석 실패 수·대표값 5개. 교차표의 단위 배율 열은 뷰가 적용하므로 넣지 않는다), 질문의 어절을 `cells` 층 `norm`에서 찾은 일치 저장값(`matching_values`), 표 주변 문맥(`linked`·`nearby`, 위와 같은 규칙), 각주 표시(`cell_notes`)를 담는다. 뷰와 SQL 작성 규칙(각 뷰의 내용, 여러 행이면 `ORDER BY`, 나눗셈·평균의 반올림 등)을 함께 준다.
- **단위 판단:** 확정 단위가 아닌 단위(1.6)는 모델이 카드와 결과의 문맥으로 판단해 그 단위와 출처를 해석문에 적고, 판단한 단위로 수치를 환산하지 않는다. 결과의 `row_headers`·`table_context`는 질의 뒤의 확인과 답변의 단위 근거로 쓴다(9.4).
- **교정:** 검증·실행 오류(`SQL_INVALID`, `SQL_NOT_ALLOWED`)와 확정을 막는 경고는 사유와 함께 모델에 돌려주어 SQL을 다시 쓰게 한다(교정 라운드, 최대 2회). 결과가 한도를 넘으면 집계로 다시 쓰거나 범위를 좁히는 것이 교정 사유다.
- **합계 행:** 검증된 합계 행·열은 기본 뷰에서 빠지고 `t__all`에서 `_kind`로 볼 수 있다. 합계인지 확정하지 못한 행은 기본 뷰에 남고 읽으면 `ambiguous_total_rows`다. 일반 행은 값이 같아도 중복으로 빼지 않는다.
- **빈 결과:** 결과가 비었거나 집계가 0행을 읽었으면 글자 조건의 리터럴을 한 번 더 확인한다(위 `filter_value_not_found`·`empty_result_unverified`). 값이 하나도 없는 집계는 SQL 규칙대로 `count`는 0, 그 밖은 0이 아니라 `NULL`이다.
- **수행 범위:** `performed.method = structured_query`, `conditions = [sql]`, `target_ranges`는 입력의 표, `completed_ranges = checked_ranges`, `exhaustive = TableQueryResult.exhaustive`. 결과 행이 없으면 `outcome = empty`, 있으면 `ok`이며 연속 조회는 없다(6.1).
- **근거:** 결과는 `EvidenceRef(kind = query_result)`이며 `query_plan_hash = query_hash`, `inputs`는 `source_ranges`의 표 요소 범위(발췌는 머리글), `values`는 결과 값(최대 50개), `excerpt`는 앞 행 요약이다.
- `tables`의 각 `target` 문서는 접근 판정(4.9)을 통과해야 한다. 질의 프로세스 풀은 저장소 묶음마다 하나이며 검색·Agent·API가 같은 풀을 쓴다.

### 6.7 `get_relations`

**입력**: `{ from: RelationEndpoint, relation_types?: RelationType[], layers?: RelationLayer[], direction: outgoing | incoming | both, cursor?: string }`. `layers` 생략 시 `structural`만 조회한다.

**출력**: `Page<Relation>`. `semantic` 관계는 `usable_as_evidence = false`로 반환하며 근거 장부에 근거로 등록하지 않는다. 관계를 돌려줄지는 4.9의 "관계" 규칙으로 정하며, 통과하지 못한 관계는 끝점 존재 여부를 포함해 반환하지 않는다. `attachment_of`·`contains`로 접근할 수 없는 하위 문서를 드러내지 않는다.

### 6.8 `calculate`

**입력**

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `operation` | `add` \| `subtract` \| `multiply` \| `divide` \| `sum` \| `average` \| `min` \| `max` \| `difference` \| `ratio` \| `percent_change` \| `round` \| `convert_unit` | Y | |
| `operands` | `Operand[]` | Y | |
| `rounding` | `{ mode: half_up \| half_even \| down, digits: integer }` | N | |
| `target_unit` | `TargetUnit` | N | |

**`TargetUnit`**: `{ unit: string, scale: decimal }`. `scale`은 양수다.

**`Operand`**: `{ source: EvidenceSource | QueryResultSource | QuestionLiteralSource, value?: TypedValue }`. 피연산자는 근거 장부의 근거(`EvidenceRef.values`의 몇 번째 값인지), 저장된 `query` 결과의 한 셀, 질문에 직접 나온 상수에서만 온다.

**`EvidenceSource`**: `{ evidence_id: EvidenceId, value_index?: integer }`.

**`QueryResultSource`**: `{ query_result: QueryResultRef, row?: integer, column?: string }`. 저장된 `TableQueryResult`(6.5)의 한 셀이다. `row`는 반환한 행의 번호(0부터, 생략하면 0), `column`은 결과 열 이름이며 생략하면 결과의 유일한 숫자 열이다. 결과 열이 확정 단위이면 피연산자는 그 기준 단위를 가진다. **`QueryResultRef`**: `{ run_id: RunId, tool_call_id: ToolCallId }`.

**`QuestionLiteralSource`**: `{ question_literal: string }`. 1–100자.

- 실행기는 `source`에서 실제 값을 가져온다. `value`를 함께 받으면 가져온 값과 같은지 확인하고, 다르면 `OPERAND_SOURCE_INVALID`로 거부한다. LLM이 만든 값이나 근거에 없는 숫자는 받지 않는다.
- 질문 상수(`question_literal`)는 실행의 원질문 또는 확인된 사용자 명시 조건에서 실제로 나온 값인지 코드가 확인하고 문서 근거와 구분해 결과에 표시한다. 저장된 질의 결과를 피연산자로 읽을 때도 같은 실행·스냅샷의 유효한 결과인지와 원본 문서 접근 가능 여부를 확인한다.
- 배율·단위 환산과 반올림은 코드가 한다(1.6).
- 피연산자가 질의 결과에서 오면 그 결과의 확정을 막는 경고(6.5)와 `unconfirmed_unit`을 계산 결과의 `warnings`로 옮긴다. 단위가 확정되지 않은 피연산자로 만든 결과는 `unit_state = unconfirmed`이고 `unconfirmed_unit`을 경고하며, 질의 결과와 달리 계산에서는 이 경고가 확정을 막는다(7.4).

**출력**: `{ result: TypedValue, expression: string, operands: { source: Operand["source"], value: TypedValue, origin: document | question }[], evidence: EvidenceRef, warnings: string[] }`. `evidence`는 `kind = calculation`이며 `inputs`에 모든 피연산자 근거를, `document_ids`에 관련 문서 전부를 담는다(1.2). 합·차·비교처럼 호환 단위가 필요한 연산에서 환산할 수 없으면 `UNIT_MISMATCH`로 실패한다. 곱·나눗셈은 연산의 의미에 맞는 결과 단위를 사용하며 결과 단위를 확정할 수 없으면 확정 계산으로 처리하지 않는다.

### 6.9 실행기 검사와 도구 오류

실행기는 호출 전에 입력 계약, 스냅샷 유효성, 접근 판정(4.9), 데이터 정책, 대상 요소의 능력(3.10), 실행 한도 예약(8.2)을 검사한다. 결과를 장부·모델에 넘기기 전에 모든 항목에 접근 판정을 다시 적용한다. 그 사이 문서가 `pending`이 되면 그 문서의 항목은 접근 판정으로 빠지며, 이것은 실행 실패나 빈 결과가 아니다(4.9 제한과 실패의 구분). 도구 자체의 실패는 `error`·`partial`로 돌려주며 `empty`로 바꾸지 않는다. 모델 제안이라는 이유로 검사를 생략하지 않는다. 결과 캐시는 4.9의 캐시 키 규칙을 따른다.

| 코드 | 범주 | 뜻 |
|---|---|---|
| `TOOL_INPUT_INVALID` | `invalid_request` | 입력 계약 위반 |
| `CAPABILITY_UNAVAILABLE` | `unsupported` | 1.8 |
| `CURSOR_INVALID` | `invalid_request` | 다른 스냅샷·조건의 커서. 표 데이터셋 질의는 커서가 없으므로 쓰지 않는다 |
| `SQL_INVALID` | `invalid_request` | `query`의 SQL이 구문·바인딩에서 실패하거나 데이터에서 실행 중 실패함. 모델이 다시 쓸 수 있으며 메시지에 셀 값이 없다(6.5) |
| `SQL_NOT_ALLOWED` | `invalid_request` | `query`의 SQL이 허용 목록 밖(문장·표·함수·절, 너무 깊은 식, 여러 행인데 `ORDER BY` 없음, 길이 초과) |
| `QUERY_TIMEOUT` | `timeout` | `query`의 실행 시간 한도 초과 |
| `QUERY_LIMIT` | `limit_exceeded` | 질의 프로세스의 메모리·결과 크기·셀 길이 한도 초과, 질의 프로세스의 비정상 종료·혼잡, `read` scan의 범위 한도 초과(기존 `XLSX_QUERY_LIMIT` 일반화) |
| `UNIT_MISMATCH` | `invalid_request` | `calculate`에서 환산 정보 없는 단위 혼합. 표 데이터셋 질의는 이 오류 대신 `mixed_units` 경고를 낸다(6.5) |
| `OPERAND_SOURCE_INVALID` | `invalid_request` | 근거에 연결되지 않은 피연산자 |

- 표 데이터셋 질의는 단위·소계·의미를 이유로 실행을 거부하지 않는다(이전의 `QUERY_AMBIGUOUS`는 쓰지 않는다). 확정할 수 없는 의미는 경고(6.5)와 모델 판정으로 다룬다.

---

## 7. Agent 상태 계약

구조 방안 7.4·7.5의 목표·근거 요구·확인 방법·근거 장부를 정한다. 판정 규칙은 구조 방안 7.5를 따르고, 이 장은 그 규칙이 읽고 쓰는 상태를 정한다.

### 7.1 요청

**`RunRequest`** — 구조 방안의 "요청 계약". 실행 중 바뀌지 않는다.

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `run_id` | `RunId` | Y | |
| `conversation_id` | `ConversationId` | N | |
| `question` | `string` | Y | 원질문. 1–2000자 |
| `requested_scope` | `{ collection_ids?: CollectionId[], document_ids?: DocumentId[], tags?: string[], published_only: boolean }` | Y | 사용자가 지정한 범위. 생략 필드는 접근 가능 범위 전체. `tags`는 하나 이상 일치. 범위 안에서 접근 판정을 통과하지 못한 문서는 빼고 실행하며, 이 때문에 실행을 거부하지 않는다(4.9 검색 범위와 직접 조회) |
| `answer_options` | `{ allow_partial: boolean, output_format: text \| table \| list \| null }` | Y | `allow_partial`은 한도 소진·중단(8.5) 때 검증된 부분 결과를 돌려줄지 |
| `request_context` | `RequestContext` (1.7) | Y | 실행 시작 시점 값으로 고정. 실행 중 역할·권한·허용 범위 변경을 반영하지 않는다(4.4) |
| `model_options` | `{ model_selection?: ModelSelection, reasoning_effort?: string }` | N | `model_selection`은 1.10의 질문 요청 작업 유형만 받는다. `embedding`은 여러 모델을 고를 수 있으며 검색할 임베딩 공간을 정한다(기존 `index_version`·`profile_id`). 기존 `ChatRequest.model`은 `answer_generation`과 `agent_reasoning`의 선택으로 옮긴다 |
| `created_at` | `timestamp` | Y | |

### 7.2 목표

**`Goal`**

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `goal_id` | `GoalId` | Y | |
| `parent_goal_id` | `GoalId \| null` | Y? | 최상위 목표는 `null` |
| `goal_type` | `GoalType` | Y | |
| `required` | `boolean` | Y | 필수 목표 여부. 최상위 목표는 항상 `true`. `true → false` 변경 금지 |
| `statement` | `string` | Y | 확인할 대상·속성·질문의 정규화 서술 |
| `conditions` | `Condition[]` | Y | |
| `depends_on` | `GoalId[]` | Y | 결과가 필요한 선행 목표 |
| `candidates` | `{ description: string, element_refs: ElementRef[] }[]` | Y | 미확정 대상의 후보. 확정되면 1개 |
| `verdict` | `GoalVerdict` | Y | |
| `verdict_reason` | `string` | N | |
| `outputs` | `GoalOutput[]` | Y | 이 목표에서 현재 유효하게 확정한 대상·값·결과. 후속 목표의 확인 방법이 `Check.parameters.inputs`로 쓴다. 없으면 빈 목록 |
| `history` | `{ state_version: integer, change: string, reason: string, affected_goal_ids: GoalId[] }[]` | Y | 목표 추가·구체화·재개와 계획 조정의 기록. 원래 사용자 목표·명시 조건을 줄이는 변경은 기록하지 않고 거부한다 |

**`GoalOutput`**: `{ key: string, values: TypedValue[], element_refs: ElementRef[], evidence_ids: EvidenceId[], document_ids: DocumentId[], result_ref?: { run_id: RunId, tool_call_id: ToolCallId } }`. 예: "최대 증가 사업" 목표의 출력 `key = target_project`에 사업 식별자 값·요소·근거를 담아, 추진 배경을 찾는 후속 목표가 이름 문자열이 아닌 실제 식별자로 탐색한다.

- **초기 계획:** 목표 분석(LLM)이 최상위·하위 목표, 근거 요구, 확인 방법(`Check`, 예상 순서는 `sequence`), 의존 관계(`depends_on`), 완료 조건을 한 번에 등록한다. 별도 계획 타입을 두지 않는다. 실행 중 조정은 위 타입을 추가·수정하고 `history`에 남긴다(구조 방안 7.4).
- `GoalOutput.key`는 목표 안에서 유일하다. 후속 입력 연결은 선행 목표의 현재 유효한 출력, 선택한 `output_field`와 필요한 `output_index`, 대상 도구의 `input_field`(허용된 필드 또는 그 하위 필드 경로)를 확인한다(7.4). 사용자 명시 조건·이미 확정한 범위와 충돌하는 연결은 거부하며 단순히 기존 입력을 덮어쓰지 않는다. 배열 전체와 단일 항목은 입력 타입에 따라 구분하고, 여러 값 중 어떤 값을 쓸지 불명확하거나 입력 타입·조건이 맞지 않으면 임의로 고르지 않는다. 필요한 의미 판단 또는 확인을 다시 수행한다. 결과 참조는 실제 저장된 결과와 그 접근 가능한 근거를 확인하여 해석한다.
- `GoalOutput.document_ids`는 코드가 실제 참조 근거·결과·선행 출력 및 결론에 사용된 확인 범위에서 산출한다. 예를 들어 최댓값·부재·전체 개수는 결과가 있는 문서만이 아니라 결론을 결정하기 위해 실제 확인한 대상 문서도 포함한다. 단순 사실 조회에서는 탐색에 참여했지만 결론에 의존하지 않는 문서까지 넣지 않는다. 이 목록을 모델이 임의로 작성하지 않는다.

**`GoalType`** 열거값(구조 방안 7.5 표): `lookup`(단건 조회·존재 여부), `enumeration`, `aggregation`, `comparison`, `multi_hop`, `diagram_explanation`, `summary`, `absence_proof`, `point_in_time`, `version_comparison`, `procedure`, `location`, `fact_check`, `extraction`, `out_of_scope`.

**`Condition`**: `{ condition_id: string, kind: document | section | period | unit | validity | target_set | value | other, value: string, origin: user_explicit | inferred, confirmed: boolean }`. `user_explicit` 조건은 삭제하거나 완화할 수 없다. 모델이 해석한 조건은 `inferred`로 두며 사용자 조건으로 바꾸지 않는다.

**`GoalVerdict`** 열거값

| 값 | 뜻 |
|---|---|
| `pending` | 판정 전 |
| `satisfied` | 필수 근거 요구가 모두 충족됨 |
| `insufficient` | 미충족 요구가 남음 |
| `ambiguous` | 대상·조건의 모호성이 해소되지 않음 |
| `conflicting` | 결론을 좌우하는 근거 충돌 |
| `unsupported` | 필요한 능력이 없음 |
| `not_found` | 일반 탐색 미발견(구조 방안 7.5 규칙 4의 완료 조건 충족) |
| `out_of_scope` | 목표 자체가 범위 밖(`goal_type = out_of_scope`). 범위 밖 대상의 존재를 조회해 판정하지 않는다 |

- 실행 한도 소진·취소는 목표 판정이 아니라 실행 종료 사유(8.5)다.
- 목표의 대상 범위와 후보는 접근 판정(4.9)을 통과한 문서 안에서만 정한다. 접근할 수 없는 문서는 후보·근거·반증 어디에도 들어오지 않으므로 판정에 영향을 주지 않는다(구조 방안 7.5).

**목표 판정 규칙** — 코드가 필수 근거 요구(`EvidenceRequirement`)의 상태로 위에서부터 검사한다.

| 순서 | 조건 | `verdict` |
|---|---|---|
| 1 | `goal_type = out_of_scope` | `out_of_scope` |
| 2 | 필수 근거 요구가 하나 이상 있고 모두 `satisfied`이며, 필수 선행 목표의 필요한 결과가 유효하고 대상·조건의 핵심 모호성이 해소됨 | `satisfied` |
| 3 | 핵심 대상·조건이 확정되지 않아 필수 근거 요구의 `coverage.scope.reasons`(7.6)에 `ambiguous_scope`가 있음. 후보 수만으로 모호성을 판단하지 않는다 | `ambiguous` |
| 4 | `conflicting`인 필수 요구가 있음 | `conflicting` |
| 5 | `unsupported`인 필수 요구가 있고 대체된 확인 방법이 없음 | `unsupported` |
| 6 | 미충족 필수 요구가 하나 이상이고 모두 `strictness = standard`, 지지·결론을 확정하는 반증 근거 없음, 실제 적용되는 탐색 방법이 정상 완료되고 세 완전성(7.6)이 모두 `complete`. 확정된 빈 대상 집합은 범위 확정의 검증 결과로 인정하며, 범위가 비어 있지 않은데 모든 내용 확인이 미지원·실패 또는 미등록인 경우에는 적용하지 않음 | `not_found` |
| 7 | 그 외(필수 근거 요구가 하나도 등록되지 않은 경우 포함) | `insufficient` |

- 필수 목표(`required = true`)의 근거 요구는 모두 필수다. 요구별 필수 여부 필드는 두지 않는다.

### 7.3 근거 요구

**`EvidenceRequirement`**

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `requirement_id` | `RequirementId` | Y | |
| `goal_id` | `GoalId` | Y | |
| `statement` | `string` | Y | 확인할 사실·연산 결과·범위의 서술 |
| `strictness` | `standard` \| `strict` | Y | `standard`는 일반 탐색(규칙 4), `strict`는 부재 입증·전체 열거·집계(규칙 5) |
| `status` | `RequirementStatus` | Y | |
| `coverage` | `RequirementCoverage` (7.6) | Y | |
| `relevant_source` | `RelevantSource` (7.6) | Y? | 대상 범위가 확정되면 고정. 전에는 `null` |
| `check_ids` | `CheckId[]` | Y | |
| `evidence_ids` | `EvidenceId[]` | Y | 지지 근거 |
| `counter_evidence_ids` | `EvidenceId[]` | Y | 반증 |
| `depends_on` | `RequirementId[]` | Y | 선행 요구 |

**`RequirementStatus`** 열거값: `satisfied`, `partial`, `unconfirmed`, `conflicting`, `unsupported`.

**근거 요구 상태의 판정** — 코드가 모델의 의미 판단(`EvidenceAssessment`, `judged_by = model`)과 객관적 실행 결과(`Check` 상태, 7.6의 세 완전성)를 결합해 정한다. 질문 유형별 판정 알고리즘을 따로 두지 않는다.

| 상태 | 조건 |
|---|---|
| `conflicting` | 해소되지 않은 `supports`와 `refutes`가 함께 있음 |
| `satisfied` | 공통: 필요한 확인 방법이 등록되어 있고 결론에 필요한 조건과 근거가 검증됨. `standard`: 조건을 만족하는 검증 근거로 요청한 결과를 확정함(사실 확인의 지지 또는 반증 포함, 전체 탐색 불필요). `strict`: 적용되는 필수 확인 방법이 완료 또는 동등하게 대체되고 세 완전성이 `complete`이며 해당 조건의 전수 확인 능력으로 결과를 확정함(검증된 0건·빈 목록 포함). 단, 부재 주장을 반박하는 검증 사례로 해당 부재 주장에 대한 결론이 확정되면 그 요구만 충족할 수 있다. 별도의 전체 열거·집계 요구는 유지한다 |
| `partial` | `supports` 근거가 있으나 `strict` 요구의 완전성이 `complete`가 아님 |
| `unsupported` | 필수 확인 방법이 `unsupported`이고 대체(`substituted`)가 없음 |
| `unconfirmed` | 그 외. 등록된 `necessity = required` 확인 방법이 하나도 없는 요구도 여기에 해당한다 |

- 모델이 충분하다고 판단해도 전수 확인이 필요한 `strict` 결론은 범위 확인을 완료하지 않으면 `satisfied`가 아니다. 부재 주장을 반박하는 검증 사례의 예외는 위 표와 구조 방안 7.5 규칙 5를 따른다. 근거 요구 또는 필요한 확인 방법이 하나도 등록되지 않았다면 충족·미발견을 자동 판정하지 않는다. 구조적으로 확정된 값·조건 대조는 `judged_by = code`로 기록한다.
- 표 데이터셋 질의(`query`, 6.5) 결과가 요구를 지지하는지는 코드가 확정하지 않고 모델이 판정한다(`judged_by = model`). 판정 입력에는 결과 보기와 함께 실행한 SQL과 해석문을 준다. 확정을 막는 경고가 있거나 `exhaustive = false`인 결과는 그 확인 방법을 `completed`로 만들지 못하므로(7.4) 전수 확인이 필요한 `strict` 요구를 충족시키지 못한다.

### 7.4 확인 방법

**`Check`** — 구조 방안의 "확인 방법". 근거 요구에 등록되는 확인 사항이며 실행 순서가 아니다.

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `check_id` | `CheckId` | Y | |
| `requirement_id` | `RequirementId` | Y | |
| `check_type` | `CheckType` | Y | |
| `sequence` | `integer` | Y | 실행 안에서 등록 순서. 선택 정렬에 쓴다(8.4) |
| `necessity` | `required` \| `not_applicable` | Y | 구조 방안 7.5 표의 조건부 필수 방법은 등록할 때 조건을 평가해 둘 중 하나로 정한다 |
| `not_applicable_reason` | `string` | N | `not_applicable`이면 필수. 목표 조건상 불필요한 경우에만 쓰며, 채널 장애·실패·한도 소진은 사유가 될 수 없다 |
| `parameters` | `{ terms?: string[], expansion_terms?: string[], scope?: CheckedRange[], conditions?: string[], channels?: SearchChannelState[], tool_input?: object, inputs?: { from_goal: GoalId, output_key: string, output_field: values \| element_refs \| result_ref, output_index?: integer, input_field: string }[] }` | Y | 검색 용어·범위·조건 및 필요한 검색 채널·공간. 확정된 도구 입력은 해당 도구의 입력 계약(6장)을 따르며 `inputs`는 선행 목표의 유효한 `GoalOutput`에서 실제 값·식별자를 받아 연결한다. 내부 확인은 해당 `CheckType`에 필요한 값만 쓴다 |
| `state` | `CheckState` | Y | |
| `substitutes_check_id` | `CheckId` | N | 대체 방법일 때 원래 방법 |
| `tool_call_ids` | `ToolCallId[]` | Y | |
| `performed` | `PerformedScope \| null` | Y? | 유효한 `tool_call_ids`와 실제 내부 확인 작업의 결과를 합친 누적 수행 범위. 내부 확인 결과도 장부에 기록하며 공개 도구 호출을 만들도록 강제하지 않는다. `target_ranges`는 이 확인 방법의 대상 범위다. 같은 조건에서 유효하고 결과를 확인할 수 있는 각 호출의 `completed_ranges`를 합친 뒤, `unprocessed_ranges = target_ranges − 완료 범위 합`으로 계산한다. 예: 대상 1–100에서 첫 호출이 1–60을, 둘째 호출이 61–100을 완료하면 미완료는 없다. `exhaustive`는 이어 받기를 끝까지 소비하고 마지막 호출이 `exhaustive = true`일 때만 `true` |

**`CheckType`** 열거값

| 값 | 확인 내용 | 수행 도구 |
|---|---|---|
| `scope_resolution` | 대상 범위 확정 | 실행기(게시 저장소 문서 목록), `read` |
| `target_identification` | 대상 식별 | `search` |
| `ranked_search` | 후보 발견 | `search`(ranked) |
| `exact_match_scan` | 정확 조건 전체 일치 | `search`(exact_match) |
| `structured_query` | 구조 질의 | `query` |
| `range_scan` | 확정 범위의 코드 대조 | `read`(scan) |
| `content_read` | 원문·구조 열람 | `read`(view) |
| `relation_lookup` | 관계 확인 | `get_relations` |
| `calculation` | 계산 | `calculate` |
| `candidate_judgment` | 후보의 의미·조건 판정 | LLM 판정(8.4) |
| `revision_lineage` | 개정 계보·시행일 확인 | `get_relations`(revises), `read` |

**`CheckState`** 열거값과 전이

```
pending → running → completed
               ├──→ awaiting_continuation ──→ running      (남은 결과 이어 받기)
               ├──→ failed ──(재시도 허용)──→ running
               ├──→ unsupported
               └──→ exhausted          (가능한 수행을 모두 했으나 완료 조건 미충족)
pending | failed | unsupported | exhausted ──(대체 방법이 완료됨)──→ substituted
completed | failed | unsupported | exhausted | substituted ──(대상·조건·범위 변경)──→ pending
```

- `necessity = not_applicable`인 확인 방법은 상태를 가지지만 선택과 완전성 판정에서 제외한다.
- `scope_resolution`·`candidate_judgment`처럼 공개 도구가 아닌 확인은 내부 작업(`Action.tool = internal`, 8.3)으로 수행한다. 공개 도구는 6장의 5개뿐이다.
- 순위 검색 뒤 후보가 생기면 그 요구에 `candidate_judgment`를 `required`로 등록하거나 다시 연다. 후보가 없으면 등록하지 않는다. 대상·조건·선행 결과가 바뀌면 이전 작업 결과의 유효성을 다시 확인하고 필요한 확인 방법만 재개한다. 순위 검색의 채널별 정상 제공 여부와 장애를 구분한다.

- 완료 조건은 구조 방안 7.5 확인 방법 규칙 2를 따른다. 전체 확인 방법(`exact_match_scan`, `structured_query`, `range_scan`)은 `performed.exhaustive = true`이고 `unprocessed_ranges`가 비어야 `completed`다. `ranked_search`는 적용되는 채널·공간 모두가 정상 결과(`ok`·`empty`)를 반환하면 `completed`다. 정상적인 미제공만 미적용으로 처리하고 채널 오류·부분 결과는 재시도 또는 동등 대체 전까지 미완료다(5.2·5.5). `candidate_judgment`는 필요한 후보 판정이 모두 끝나면 `completed`다. 후보가 없으면 등록하지 않는다.
- `structured_query`는 위 조건에 더해 실행이 성공하고(`ok`·`empty`) 결과에 확정을 막는 경고(6.5: `filter_value_not_found`, `empty_result_unverified`, `unprocessed_cells_used`, `truncated`, `mixed_units`, `ambiguous_total_rows`, `values_excluded`)가 없어야 `completed`다. 실행은 성공했으나 `exhaustive = false`이거나 그런 경고가 있으면 `exhausted`다. `calculation`도 결과에 확정을 막는 경고(질의 결과에서 옮긴 경고, `unconfirmed_unit`, `formula_not_calculated`)가 있으면 `exhausted`다. 정보 경고(`unconfirmed_unit`(질의), `structure_inferred`, `formula_cached`, `approximate`)는 질의의 완료를 막지 않는다.
- 복수 검색 채널의 누적 완료는 같은 채널·공간 및 조건에 대해 `ChannelExecution`별로 판단한다. 한 공간에서 완료한 범위를 다른 공간의 완료로 합치지 않는다. 정상 채널의 후보를 재사용할 수 있으나 일부 채널만 성공한 결과는 전체 순위 검색 확인을 완료시키지 않는다. 범위가 달라져 이전 결과가 유효하지 않으면 해당 채널의 누적 확인도 다시 계산한다.
- 대체는 같은 요구·조건·범위를 보장하는 방법만 인정한다(규칙 3). 전체 범위의 의미 조건은 대체할 수 없다.
- 엄격한 부재 확인 또는 검증된 빈 집합처럼 원문 일치 요소가 없어도 코드가 완료한 실제 확인의 조건·범위·불변 호출 참조를 `EvidenceRef(kind = check_result)`로 남길 수 있다(1.2). 단순 순위 검색의 0건이나 실패·미확인 범위는 전수 확인 근거로 등록하지 않는다. 범위의 변경으로 해당 확인 결과가 무효화되면 이 근거도 현재 판정에서 제외한다(7.6).

### 7.5 근거 항목

**`EvidenceItem`**

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `evidence_id` | `EvidenceId` | Y | 근거 장부의 식별자. 모델에 전달하는 근거는 이 식별자(답변 입력에서는 그 순번, 6.2)로 연결한다. 내부 확인 결과도 동일한 ID로 식별하며 별도 도구 호출을 만들지 않는다 |
| `evidence_ref` | `EvidenceRef` (1.2) | Y | |
| `tool_call_id` | `ToolCallId` | N | 근거를 가져온 도구 호출. 코드가 완료한 확인 결과(`check_result`)는 호출 하나로 표현할 수 없으므로 생략 가능. 모델이 만든 근거는 없다 |
| `assessments` | `EvidenceAssessment[]` | Y | 요구별 판정 |

**`EvidenceAssessment`**: `{ requirement_id: RequirementId, stance: Stance, judged_by: code | model, reason?: string, superseded_by?: EvidenceId }`. 교정·반증이 생겨도 기존 판정은 지우지 않고 `superseded_by`로 잇는다. **`Stance`** 열거값: `supports`, `refutes`, `context`, `irrelevant`.

### 7.6 완전성

**`RequirementCoverage`** — 근거 요구별 세 완전성(구조 방안 7.5).

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `scope` | `Completeness` (1.5) | Y | 대상 범위 |
| `source_processing` | `Completeness` | Y | 관련 원본 처리 |
| `execution` | `Completeness` | Y | 필수 확인 방법 수행 |

판정 기준은 코드로 계산한다.

| 축 | `complete` 조건 |
|---|---|
| `scope` | 대상 집합이 요청 조건·스냅샷 문서 목록(4.4, 접근 가능한 문서만)·확정 구조 범위로 고정되고, 모호한 대상 후보가 없음 |
| `source_processing` | `relevant_source.ranges`의 모든 범위에서, 스냅샷에서 보이는 세대의 `EvidenceCoverage`(3.4, `PublicationStore.evidence_coverage`)가 `relevant_source.evidence_kinds`에 대해 `extracted`·`validated`가 `complete`이고, `unverified_properties`에 `relevant_source.required_properties`가 없으며, 확인 방법이 해당 범위에서 실제 적용하는 색인 채널(임베딩 공간 포함)의 `indexed`가 `complete`. 정상 미제공 공간 또는 색인을 사용하지 않는 구조 질의·코드 대조에는 해당 색인 완료를 요구하지 않으며, 제공하기로 한 채널의 장애·미반영은 제외하지 않는다. 범위가 영역(`SourceRange.region_ids`)으로 확정되면 그 영역의 값만 보며 같은 원본 단위의 다른 영역은 보지 않는다. 더 좁은 원본 범위가 요구되면 실제 저장된 검증 범위와 구조 위치의 대응을 확인하며, 부분 검증을 전체 범위 완료로 확대하지 않는다. 게시 전 문서는 `unknown`. `validated`의 빈틈 사유가 `degraded_property`뿐이면 그 범위는 처리된 것으로 본다(1.5). |
| `execution` | 필요한 확인 방법이 하나 이상 등록되고, `necessity = required`인 모든 `Check`가 `completed` 또는 `substituted`. 정상적으로 확정된 빈 대상 집합은 범위 확정 작업의 결과로 기록한다. 확정을 막는 경고나 결과 절단으로 `exhausted`가 된 구조 질의·계산(7.4)은 완료가 아니며 `method_incomplete`로 남는다 |

**`RelevantSource`**: `{ ranges: SourceRange[], evidence_kinds: EvidenceKind[], required_properties: string[], exclusions: { range: SourceRange, reason: string }[] }`. `required_properties`는 이 요구의 판정에 필요한 속성(예: 셀 값과 축은 필요하지만 채움 색은 필요 없음)이며, 대상이 확정되기 전에는 근거 종류 전체로 본다. 제외는 `EvidenceCoverage.may_contain = no`인 범위만 허용한다. 검색 미발견이나 추출 값 없음은 제외 사유가 아니다. `ranges`는 처음부터 접근 가능한 문서만 담으므로 접근 제한은 제외 사유로 기록하지 않는다. 하위 문서로 분리된 원본 단위(`attachment`·`embedded_object`)는 상위 문서의 범위가 아니라 하위 문서의 범위로 다룬다. 하위 문서가 접근 가능하면 그 문서를 `ranges`에 넣고, 접근할 수 없으면 상위 문서의 해당 단위도 `ranges`·`exclusions`에 넣지 않는다(`attachment_pending`으로 기록하지 않음).

- 실행 중 문서가 삭제되거나 문서 쪽 접근 판정(4.4·4.9의 현재 상태 기준)을 통과하지 못하게 되면 그 문서를 `ranges`·근거·확인 방법 결과에서 빼고, `GoalOutput`의 근거·결과 참조, `Check.parameters.inputs`, 목표·요구 의존 관계 및 `Claim`의 근거를 따라 직접·간접 의존 결과와 조건을 재판정한다. 유효하지 않은 집계·계산·출력·후속 조건·확인 결과는 현재 판정에 쓰지 않고 관련 목표를 다시 연다. 접근 가능한 독립 근거는 유지하되 무효화된 전제를 기준으로 얻은 결론은 재사용하지 않는다. 현재 유효한 범위의 세 완전성을 다시 계산한다. 문서 접근 제한 자체는 `CoverageGapReason`으로 남기지 않는다. 이미 저장한 원본 실행 이력은 변경하지 않으며 외부 반환에는 9.5를 적용한다.

### 7.7 근거 장부

**`EvidenceLedger`** — 실행 하나의 상태 전체.

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `run_id` | `RunId` | Y | |
| `state_version` | `integer` | Y | 장부가 바뀔 때마다 1 증가 |
| `snapshot_id` | `SnapshotId` | Y | |
| `goals` | `Goal[]` | Y | |
| `requirements` | `EvidenceRequirement[]` | Y | |
| `checks` | `Check[]` | Y | |
| `evidence` | `EvidenceItem[]` | Y | |
| `actions` | `Action[]` (8.3) | Y | |
| `excluded_document_ids` | `DocumentId[]` | Y | 실행 중 제외된 문서(삭제, 문서 쪽 접근 판정 실패: 4.9). 늘기만 하며 재개한 실행도 유지한다 |

- 장부 갱신은 코드만 한다. LLM 출력은 판정 입력이 될 뿐 장부를 직접 바꾸지 않는다.

### 7.8 대화 상태

**`ConversationState`** — PostgreSQL에 저장한다(`ConversationStore`, 4.5).

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `conversation_id` | `ConversationId` | Y | |
| `owner` | `Actor` | Y | 대화를 만든 사용자. 조회 허용 여부는 앞단이 판단한다(10.2) |
| `turns` | `ConversationTurn[]` | Y | |

**`ConversationTurn`**: `{ run_id: RunId, question: string, answer_status: AnswerStatus | null, focus: { element_refs: ElementRef[], conditions: Condition[] }, clarifications: Clarification[], citations: CitationId[] }`. 답변이 없는 실행(검색 중단으로 답변을 만들지 않았거나 `failed`)은 `answer_status = null`이다. `Clarification`은 9.1에서 정한다.

- 다음 질문은 이전 턴의 `focus`와 `clarifications`를 대상 후보와 조건으로 쓸 수 있으나, 새 실행의 스냅샷과 새 요청의 `RequestContext`로 다시 해석한다. 이전 턴의 `ElementRef`는 과거 인용으로 표시하고 최신 탐색과 구분한다.
- **모호성 후속 질문:** 직전 턴이 `ambiguous`로 끝났고 사용자가 조건을 보내면, 목표 분석은 직전 턴의 `clarifications`와 새 질문을 결합해 새 실행의 `Condition`(`origin = user_explicit`)을 만든다. 이전 실행을 다시 열지 않는다.
- **접근 재판정:** 이전 턴을 새 실행의 입력이나 화면으로 쓸 때 `focus`·`clarifications`·`citations`에는 새 요청으로 접근 판정(4.9)을 적용해 통과한 항목만 쓰고, 이전 답변 본문은 9.5를 적용한 값만 목표 분석 입력과 대화 이력 응답에 쓴다.
- 대화 전문을 검색어에 붙이지 않는다. 기존 `history`(최대 50개, 각 4000자)는 목표 분석의 입력으로만 쓴다.

---

## 8. Agent 실행 계약

구조 방안 7.6의 선택·실행·종료를 정한다.

### 8.1 실행

**`Run`**

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `run_id` | `RunId` | Y | |
| `request` | `RunRequest` | Y | |
| `snapshot_id` | `SnapshotId` | Y | |
| `status` | `RunStatus` | Y | |
| `stop_reason` | `StopReason \| null` | Y? | 종료 후 필수 |
| `limits` | `ExecutionLimits` | Y | |
| `usage` | `ExecutionUsage` | Y | |
| `model_usages` | `ModelUsage[]` | Y | 목표 분석·답변 생성·주장 검증 등 작업(`Action`) 밖에서 호출한 모델 |
| `lease` | `{ owner: string, expires_at: timestamp, fencing_token: integer } \| null` | Y? | 장애 후 재개의 동시 실행 제어 |
| `cancel_requested` | `{ requested_by: Actor, requested_at: timestamp } \| null` | Y? | 검색 중단 요청 |
| `contract_version` | `string` | Y | 실행을 만든 계약 버전(0.4) |
| `started_at` | `timestamp` | Y | |
| `finished_at` | `timestamp \| null` | Y? | |

**`RunStatus`** 열거값과 전이

```
queued → running → answering → completed
            │  ↑        │
            │  └────────┘ (검증에서 부족 근거 → 탐색 재개)
queued | running | answering ──(검색 중단)──→ cancelled
running | answering ──(복구할 수 없는 내부 오류)──→ failed
```

- 사용자 응답을 기다리는 상태는 없다. 모호성이 해소되지 않으면 `answer_status = ambiguous`와 `Answer.clarifications`(9.1)로 `completed`에 이르고, 사용자의 추가 조건은 새 실행이 처리한다(7.8).
- `completed`·`cancelled`·`failed`는 끝 상태다. 끝난 실행에는 어떤 결과도 반영하지 않는다(8.6).

### 8.2 실행 한도

**`ExecutionLimits`** — 무한 반복 방지와 응답 시간·자원 안정성을 위한 한도. 금액 한도가 아니다. 수치는 운영자 설정이며 이 계약에서 정하지 않는다(13장).

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `max_logical_depth` | `integer` | Y | 다단계 연결 깊이 |
| `max_actions` | `integer` | Y | |
| `max_tool_calls` | `integer` | Y | |
| `max_model_calls` | `integer` | Y | |
| `max_model_tokens` | `integer` | Y | |
| `max_wall_time_ms` | `integer` | Y | |
| `max_parallel_actions` | `integer` | Y | |
| `max_retries_per_action` | `integer` | Y | |

**`ExecutionUsage`**: `{ used: ExecutionLimits, reserved: ExecutionLimits }`. 두 값 모두 `ExecutionLimits`와 같은 키에 양을 담는다. `used`는 끝난 작업의 사용량, `reserved`는 시작 전에 예약했으나 끝나지 않은 양이다. 남은 양은 `한도 − used − reserved`다. 병렬 작업은 시작 전에 예약하고, 완료·실패·취소 시 한 번만 정산한다.

### 8.3 작업

**`Action`**

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `action_id` | `ActionId` | Y | |
| `check_ids` | `CheckId[]` | Y | 이 작업의 결과를 쓰는 확인 방법. 1개 이상 |
| `tool` | `ToolName` \| `internal` | Y | 공개 도구(6장) 또는 내부 작업 |
| `internal_kind` | `scope_resolution` \| `state_judgment` \| `model_judgment` | N | `tool = internal`일 때 필수. 대상 범위 확정, 코드의 상태 판정, 모델의 후보 의미 판단 |
| `input` | 도구 입력 또는 내부 작업 입력 | Y | 공개 도구는 6장의 입력, 내부 작업은 관련 목표·요구·확인 방법 및 필요한 근거 참조 |
| `fingerprint` | `string` | Y | 도구·정규화 입력·스냅샷·정책 버전·선행 결과 참조의 해시 |
| `selected_by` | `rule` \| `model` | Y | |
| `rule_id` | `string` | N | `rule`이면 필수(8.4 규칙 식별자) |
| `batch_id` | `string` | Y | 같은 선택 단계에서 함께 실행된 묶음 |
| `status` | `planned` \| `running` \| `succeeded` \| `failed` \| `cancelled` | Y | |
| `attempt_count` | `integer` | Y | 제한 재시도 횟수 포함 |
| `tool_call_id` | `ToolCallId \| null` | Y? | |
| `progress` | `boolean \| null` | Y? | 진전 판정(8.5). 실행 전 `null` |
| `model_usages` | `ModelUsage[]` (1.10) | Y | 이 작업에서 호출한 모델. 없으면 빈 목록 |

- **결과 공유:** 새로 필요한 작업과 `fingerprint`가 같은 유효한 작업이 있으면 새 작업을 만들지 않는다. 이전 성공 결과가 접근 제한·조건 변경·선행 결과 무효화로 더는 유효하지 않으면 공유하지 않는다. 현재 유효한 입력·범위로 필요한 작업을 다시 수행하고 이전 작업 이력은 보존한다. 그 작업이 `succeeded`이고 결과가 유효하면 결과를 공유하고, `running`이면 끝날 때까지 기다려 공유하며, 두 경우 모두 필요한 확인 방법을 `check_ids`에 더한다. `failed`이고 재시도가 허용되면 같은 작업을 다시 실행한다(`max_retries_per_action` 안에서). 공유한 결과는 `check_ids`의 확인 방법마다 따로 판정하며, 호출을 생략했다고 근거 요구를 생략하거나 충족으로 처리하지 않는다.

### 8.4 작업 선택

선택 규칙은 구조 방안 7.6의 두 표를 따른다. 규칙 식별자를 다음으로 고정해 `Action.rule_id`와 실행 기록에 쓴다.

| 규칙 식별자 | 구조 방안 7.6 |
|---|---|
| `common.continue_page` · `common.retry` · `common.resolve_prerequisite` · `common.substitute` | 공통 실행 규칙 1–4 |
| `tool.exact_search` · `tool.query` · `tool.calculate` · `tool.get_relations` · `tool.read` · `tool.ranked_search` | 도구 선택 규칙 1–6 |

- 입력은 미충족 요구와 종료되지 않은 `Check`(`pending`, `awaiting_continuation`, 재시도가 남은 `failed`, 대체가 필요한 `unsupported`·`exhausted`)다. 같은 상태·설정·시도 이력이면 같은 작업 묶음을 같은 순서로 고른다. 정렬 키는 (규칙 우선순위, 목표 등록 순서, 요구 등록 순서, `Check.sequence`)다.

**LLM 보완** — 구조 방안 7.6 "LLM 보완이 필요한 조건"에 해당할 때만 호출한다.

**`AssistRequest`**: `{ reason: semantic_resolution | no_applicable_rule | ambiguous_candidates | new_search_terms | candidate_judgment | plan_adjustment, goal_ids: GoalId[], requirement_ids: RequirementId[], evidence_ids: EvidenceId[], allowed_tools: ToolName[], remaining: ExecutionLimits }`. 요청에는 원래 사용자 목표·명시 조건과 해당 목표·요구·확인 방법·선행 결과의 현재 상태를 필요한 범위에서 함께 제공한다. `remaining`은 남은 양(`ExecutionUsage` 참고)이다.

**`AssistResponse`**: `{ judgments: { evidence_id: EvidenceId, requirement_id: RequirementId, stance: Stance, reason: string }[], proposed_actions: { check_id: CheckId, tool: ToolName, input: object }[], proposed_requirements: { goal_id: GoalId, statement: string, strictness: standard | strict }[], proposed_terms: string[], plan_changes?: { reason: string, affected_goal_ids: GoalId[], goals: object[], requirements: object[], checks: object[] } }`. `plan_changes`는 7.2~7.4의 기존 목표·요구·확인 방법에 대한 추가·구체화 제안이며 새 하위 목표, 의존 관계, 확인 방법, 구조화된 후속 입력 연결을 표현한다. 제안 안의 새 객체는 임시 참조로 연결하고 코드가 실행 내부 ID를 부여한다. 각 객체의 허용 필드는 기존 타입의 목표·조건·확인 방법 정의에 한정하며 상태·근거·실행 결과를 모델이 직접 지정할 수 없다.

- `proposed_actions`는 실행기 검사(6.9)와 확인 방법 제한(7.4)을 통과해야 실행된다. `judgments`의 `evidence_id`는 장부에 있는 값만 받는다. 형식이 맞지 않는 응답은 버리고 `AssistResponse` 없음으로 처리한다.
- 계획 조정은 원래 사용자 목표와 명시 조건, 필수 확인 수준, 의존 관계의 순환 여부, 접근 범위 및 실제 도구 능력을 검증한 뒤 코드가 반영한다. 변경 사유와 관련 목표를 기록하고 영향을 받은 확인 방법·선행 출력·후속 목표를 재판정한다. 계획 변경만으로 근거 충족이나 실행 진전을 인정하지 않는다. 별도의 계획 엔진은 두지 않는다.

### 8.5 진전과 종료

- 진전은 새 근거 확보, 후보 축소, 미충족 요구 감소, 확인 방법 완료, 확인 범위 확장 중 하나다. 판정은 코드가 하고 `Action.progress`에 기록한다.

**`StopReason`** 열거값

| 값 | 뜻 |
|---|---|
| `goals_resolved` | 모든 필수 목표가 `satisfied`이거나 종료 대상(`not_found`·`ambiguous`·`conflicting`·`unsupported`·`out_of_scope`)임. `pending`·`insufficient` 목표가 남으면 이 값이 아니다 |
| `no_executable_action` | 미충족 요구가 남았으나 실행 가능한 작업이 없음 |
| `no_progress` | 연속된 작업 묶음에서 진전이 없음 |
| `cycle_detected` | 같은 지문의 반복·순환 |
| `limit_exhausted` | 실행 한도 소진 |
| `cancelled` | 사용자·시스템 취소 |
| `internal_error` | 복구할 수 없는 오류 |

- 목표 판정(7.2)과 종료 사유를 섞지 않는다. 예: 한도가 소진되면 `stop_reason = limit_exhausted`이고 미충족 목표는 `insufficient`로 남는다.
- 핵심 근거가 `degraded`·`unprocessed`면 `ReprocessRequest`(3.12, `reason = query_time`)를 보내고 현재 스냅샷으로 답한다.
- 답변 조립 직전에 다음을 차례로 한다. (1) 모든 근거에 접근 판정(4.9)을 다시 적용한다(판정 1~5의 시점은 4.4·4.9를 따름). (2) 통과하지 못한 근거와 그 근거에 의존하는 결과·조건·주장을 7.6에 따라 직접·간접으로 무효화하고 목표를 다시 판정한다. 이 과정은 요청자의 접근 정보를 바꾸지 않는다.
- 답변 검증과 생성이 끝난 뒤 확정 출력 직전에도 동일한 접근 판정을 적용한다. 그 사이 사용할 수 없게 된 근거에 의존하는 내용은 제외하고 필요한 목표를 재판정한다. 최종 출력과 이벤트는 이 확인을 통과한 결과만 사용한다.

**검색 중단** — `POST /v1/runs/{run_id}/cancel`(10.2)이 `cancel_requested`를 기록한다.

1. 새 작업 선택, 도구 호출, 모델 호출을 시작하지 않는다. 실행 중인 도구·모델 호출에는 취소를 전파하고, 끝나지 않으면 결과를 버린다.
2. 중단 전에 정산된 장부·작업·근거 이력은 그대로 저장한다. 늦게 도착한 결과는 `lease.fencing_token`과 끝 상태 확인으로 거부한다(8.6).
3. `allow_partial = true`이고 `ClaimSupport = supported`인 주장이 이미 있으면, 추가 모델 호출 없이 그 주장과 인용에 공통 접근 판정(4.9)을 다시 적용해 통과한 것만으로 `Answer`를 만들고 9.2로 답변 상태를 정한다. 문서 삭제·보안 상태 변경으로 쓸 수 없게 된 근거 및 이에 직간접적으로 의존하는 결과·주장은 7.6에 따라 빼며, 중단에만 쓰는 접근 규칙을 두지 않는다. 남는 주장이 없거나 그 외의 경우에는 `Answer`를 만들지 않으며 `answer = null`이다.
4. 실행은 `status = cancelled`, `stop_reason = cancelled`로 끝낸다. 이것은 실행 상태이며 `AnswerStatus`로 쓰지 않는다. 미완료 확인 방법은 미완료로 남으므로 중단된 탐색이 `not_found`나 정보 부재로 판정되지 않는다.
5. 문서·수집 작업에는 영향을 주지 않는다. 질문 경로가 보낸 `ReprocessRequest`도 취소하지 않는다.

### 8.6 체크포인트와 재개

- 장부는 `state_version`마다 PostgreSQL(`RunStore`, 4.5)에 저장하며, 저장은 기대 `state_version`과 `lease.fencing_token`을 비교한 뒤에만 성공한다(CAS). 메모리 상태는 캐시이며 기준이 아니다. 재개는 `lease`를 얻은 런타임 하나만 한다.
- 실행 종료는 `finish_run`(4.5)에서 유효한 임대·장부 버전과 현재 취소 요청을 확인하고, 최종 실행 상태·종료 사유·답변 유무와 답변을 원자적으로 기록한다. 취소 요청이 먼저 확정되면 정상 완료로 덮지 않고 8.5의 중단 규칙을 따른다. 이미 끝난 실행에는 늦은 결과나 중단 요청으로 다시 종료 상태를 기록하지 않는다. 대화 턴·완료 이벤트는 확정된 `run_id`의 결과에서 멱등하게 반영하거나 복구한다. 진행 중 작업의 새 결과·이벤트에는 유효한 임대가 필요하다. 종료 후 복구에서는 이전 임대를 되살리지 않고 이미 확정한 결과와 일치하는 대화 턴·완료 이벤트의 누락분만 멱등하게 반영할 수 있다. 이 복구에는 `fencing_token`을 생략할 수 있으나 확정 결과의 변경이나 늦은 작업 결과의 추가는 허용하지 않는다. 답변 저장 전의 완료 이벤트는 전송하지 않는다.
- 장애 후 재개 조건: 실행이 끝 상태가 아니고, 스냅샷이 만료되지 않았으며(`SNAPSHOT_EXPIRED` 아님), `RunRequest.request_context`와 문서의 현재 상태로 접근 판정(4.9)을 다시 적용한다. 도구 결과·체크포인트가 유실된 작업은 `failed`로 두고 근거 없이 완료 상태를 복원하지 않는다.
- 실행 임대는 런타임이 실행을 처리하는 동안에만 유지한다. 사용자 응답을 기다리며 임대나 스냅샷을 유지하지 않는다. 스냅샷 보존은 실행·인용 참조 규칙(4.6)만 따른다.

### 8.7 실행 오류 코드

| 코드 | 범주 | 뜻 |
|---|---|---|
| `RUN_NOT_FOUND` | `not_found` | 실행이 없음 |
| `RUN_LEASE_CONFLICT` | `conflict` | 다른 런타임이 실행 중 |
| `RUN_NOT_RESUMABLE` | `conflict` | 스냅샷 만료·체크포인트 유실 |
| `RUN_ALREADY_FINISHED` | `conflict` | 끝 상태의 실행에 대한 중단 요청 |
| `EXECUTION_LIMIT_EXHAUSTED` | `limit_exceeded` | 1.8. 실행은 실패하지 않고 `stop_reason`으로 끝난다. 이 코드는 도구 호출 거부에만 쓴다 |
| `LLM_*` | 기존 코드 유지 | 모델 호출 실패. 코드로 가능한 작업은 계속한다 |

---

## 9. 응답 계약

구조 방안 8장의 응답 정보와 8.1의 상태 연결을 정한다. 답변 상태 결정은 이 장에서만 정의한다.

### 9.1 답변

**`Answer`**

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `run_id` | `RunId` | Y | 실행 기록 식별자 |
| `answer_status` | `AnswerStatus` | Y | 9.2 |
| `body` | `string` | Y | Markdown. 인용은 `[n]` |
| `citations` | `Citation[]` | Y | |
| `claims` | `Claim[]` | Y | |
| `steps` | `{ goal_id: GoalId, claim_ids: ClaimId[] }[]` | N | 다단계일 때 단계 사슬 |
| `goals` | `GoalOutcome[]` | Y | 사용자 목표(최상위·필수)별 결과 |
| `coverage` | `CoverageReport[]` | Y | 요구별 확인 범위 |
| `clarifications` | `Clarification[]` | Y | `ambiguous`일 때 사용자가 정할 사항. 그 외에는 빈 목록 |
| `stop_reason` | `StopReason` | Y | |
| `snapshot_id` | `SnapshotId` | Y | |
| `completed_at` | `timestamp` | Y | |

**`AnswerStatus`** 열거값: `answered`(답변 완료), `partial`(부분), `not_found`(찾지 못함), `ambiguous`(모호), `conflicting`(충돌), `out_of_scope`(범위 밖), `indeterminate`(확인 불가).

**`GoalOutcome`**: `{ goal_id: GoalId, statement: string, verdict: GoalVerdict, missing: string[], fact_check_verdict?: consistent | inconsistent | indeterminate }`. `fact_check_verdict`는 `goal_type = fact_check`인 목표마다 둔다. 사실 확인 목표가 여럿이면 각각의 판정이 따로 남는다.

**`Clarification`**: `{ goal_id: GoalId, question: string, candidates: { label: string, condition_kind: Condition["kind"], evidence_ids: EvidenceId[] }[] }`. 후보는 접근 가능한 근거에서 나온 것만 넣고, 후보를 만든 근거를 `evidence_ids`로 남겨 이후 재판정(7.8)에 쓴다. 실행은 이 값을 반환하고 끝나며 응답을 기다리지 않는다(8.1).

**`CoverageReport`**

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `requirement_id` | `RequirementId` | Y | |
| `coverage` | `RequirementCoverage` | Y | |
| `checked_ranges` | `CheckedRange[]` | Y | 실제로 확인한 범위 |
| `unconfirmed` | `{ range: CheckedRange, reason: CoverageGapReason }[]` | Y | 미확인 범위와 이유. 접근 가능한 문서의 범위만 |
| `checks` | `{ check_type: CheckType, state: CheckState, terms: string[] }[]` | Y | 적용한 방법·검색 용어와 완료 여부 |
| `not_found_in_checked_range` | `boolean` | Y | 확인한 범위에서 찾지 못했는지("확인한 범위에서 찾지 못함" 표시용) |

### 9.2 답변 상태 결정

코드가 위에서부터 검사해 처음 맞는 조건의 상태를 쓴다. "필수 목표"는 `required = true`인 최상위 목표와 그 필수 하위 목표이고, "필수 주장"은 필수 목표에 속한 주장이다. 답에 해당하는 주장은 사용자 질문의 결과를 구성하는 최상위 목표에 대해서만 요구하며, 탐색을 위한 하위 목표는 판정(`satisfied`)만 본다(구조 방안 8.1).

| 순서 | 조건 | `answer_status` |
|---|---|---|
| 1 | 요청 자체를 `AccessScope`·시스템 지원 범위와 비교해 요청 전체가 범위 밖임(범위 밖 대상의 존재를 조회하지 않음) | `out_of_scope` |
| 2 | 모든 필수 목표가 `satisfied`이고, 각 최상위 목표의 답에 해당하는 `supported` 주장이 `Answer.claims`에 하나 이상 있으며(검증된 0건·빈 목록 주장 포함), 필수 주장이 모두 `supported` | `answered` |
| 3 | 핵심 대상·조건의 모호성으로 `ambiguous`인 필수 목표가 있음 | `ambiguous` |
| 4 | 결론을 좌우하는 `conflicting` 필수 목표가 있음 | `conflicting` |
| 5 | `Answer.claims`에 실제로 반환하는 `supported` 주장이 하나 이상 있음 | `partial` |
| 6 | 검증된 주장이 없고 모든 필수 목표가 `not_found` | `not_found` |
| 7 | 그 외(검증된 주장이 없고 필요한 확인 수준을 충족하지 못함) | `indeterminate` |

- 모호와 충돌이 함께 있으면 순서 3이 먼저다. 충돌 사유도 `goals`에 남긴다.
- 일부 필수 목표만 `out_of_scope`이면 순서 1이 아니라 나머지 결과로 5 또는 7을 적용한다.
- 보조 목표의 결과는 상태 결정에 쓰지 않는다.
- 범위·조건이 검증된 전체 질의의 빈 결과(0건, 빈 목록)가 요청한 답이면 해당 목표는 `satisfied`다. 미조회·실패를 빈 결과로 취급하지 않는다.
- `GoalOutcome.fact_check_verdict`는 `answer_status`와 별개로 정한다.
- 반환할 주장이 없으면 목표가 `satisfied`여도 순서 2·5에 해당하지 않는다. 답변 조립·검증에서 필수 주장이 `unsupported`로 제거되거나 필수 목표의 답이 빠지면, 그 목표를 `insufficient`로 다시 열고 실행 한도가 남았으면 탐색을 재개한다(`answering → running`, 8.1). 재개할 수 없으면 남은 결과로 이 표를 적용한다.
- 접근 판정(4.9)을 통과하지 못한 문서는 목표·근거·완전성 어디에도 들어오지 않으므로 이 표의 입력이 아니다. 그런 문서에만 관련 정보가 있으면 다른 문서의 정상 탐색 결과대로 `not_found` 등이 된다. 보안 기능 때문에 `AnswerStatus` 값을 추가하지 않는다.
- 검색 중단(8.5)으로 만든 부분 답변은 이 표를 따른다. 중단으로 답변을 만들지 않은 실행에는 `AnswerStatus`가 없다.

### 9.3 인용

**`Citation`**: `{ citation_id: CitationId, number: integer, evidence_ref: EvidenceRef, display: { document_title: string | null, location_label: string }, region_image_available: boolean }`.

- `number`는 1부터 본문 등장 순서로 매긴다. 코드로 완료한 빈 결과·부재 확인의 `check_result`는 원문 일치 인용이 아니라 확인 조건·범위·방법을 표시하는 근거로 연다. 원문 위치가 없으면 문서 제목·영역 이미지를 만들어 내지 않는다. 근거 확인이 필수인 주장의 인용이 없거나 유효하지 않으면 주장 검증에서 확정 주장을 허용하지 않는다. 기존 응답 표시의 미등록 인용은 `[근거 확인 불가]`로 바꿀 수 있으나 이것을 검증 성공으로 간주하지 않는다.
- 과거 턴의 인용은 당시 `EvidenceRef`로 연다. 최신 값은 별도 표시한다. 열 때마다 새 요청의 `RequestContext`로 접근 판정(4.9)을 적용하며, 통과하지 못하면 `EVIDENCE_NOT_FOUND`(`details` 없음)로 응답해 삭제된 근거와 구분하지 않는다.

### 9.4 주장

**`Claim`**

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `claim_id` | `ClaimId` | Y | |
| `text` | `string` | Y | |
| `goal_id` | `GoalId` | Y | |
| `citation_numbers` | `integer[]` | Y | |
| `dependency_document_ids` | `DocumentId[]` | N | 저장된 주장은 필수(문서 비의존이면 빈 목록). 코드가 실제 인용·계산·선행 출력·확인 범위의 직간접 의존 문서로 산출한다(7.2·7.6). 외부 조회 표현에서는 이 내부 참조 목록을 생략한다 |
| `dependency_evidence_ids` | `EvidenceId[]` | N | 저장된 주장은 필수(문서 비의존이면 빈 목록). 같은 실행의 불변 근거 장부에서 실제 의존 내용·세대·확인 범위를 확인하는 참조. 직접 인용과 인용되지 않은 선행 근거를 포함하되 단순 검색 후보는 제외한다. 외부 조회에서는 생략한다 |
| `support` | `ClaimSupport` | Y | |
| `derived_from` | `{ run_id: RunId, tool_call_id: ToolCallId }` | N | 파생 값이면 필수. 그 값을 만든 `query`·`calculate` 호출 |
| `body_spans` | `CharSpan[]` (1.2) | Y | 이 주장이 `body`에서 차지하는 범위. 9.5의 분리에 쓴다 |

**`ClaimSupport`** 열거값(구조 방안 7.8): `supported`, `unsupported`, `conflicting`, `unverifiable`, `unchecked`.

- 답변 조립은 본문의 사실 내용(문장, 표의 행·셀, 제목·요약에 담긴 사실)을 모두 어떤 주장의 `body_spans`에 넣는다. 주장 범위 밖에는 연결어와 서식만 둔다. 9.5가 이 규칙에 기대 제한된 내용만 분리한다.
- `unsupported`인 주장은 1회 수정 후에도 `unsupported`면 `body`에서 제거한다. `unverifiable`·`unchecked`는 확정 사실로 쓰지 않는다.
- 파생 계산값은 `query`·`calculate` 결과에서만 만든다. `derived_from`이 없는 계산 주장은 `unsupported`다.
- **질의 결과와의 대조:** 주장 속 수치는 `query` 결과의 셀(반환한 행의 값, 확정 단위면 기준 단위의 수치)과 대조한다. SQL 조건의 리터럴(6.2 `conditions`)은 질문받은 조건이며 결과 값이 아니므로, 주장의 조건과만 묶고 수치 근거로 쓰지 않는다. 조건의 수치만으로 결과를 말한 주장(예: 조건 연도를 건수로 말함)은 `unsupported`다. 확정을 막는 경고가 있는 결과나 단위가 확정되지 않은 값에 기댄 주장은 `unverifiable`이다.
- **단위와 각주:** 단위가 확정되지 않은 수치의 단위는 결과가 가진 원문 근거(`table_context`의 캡션·머리글·연결 요소, `row_headers`, 결과 행)에서만 말한다. 해석문만으로 단위를 말하지 않으며 주변 글(`nearby`)은 확정되지 않은 근거로 다룬다. 각주 표시는 그 표시로 시작하는 각주로 읽고, `cell_notes_scope = table`이면 그 각주를 특정 수치에 붙이지 않는다.
- `dependency_document_ids`는 답변 확정과 외부 모델 입력의 공통 접근·외부 전송 판정에도 쓴다(1.7·4.9). 실제 내용의 판별·승인 유효성은 `dependency_evidence_ids`가 가리키는 불변 근거와 그 참조를 따라 확인한다. 별도 의존 저장소를 만들지 않으며 실제 결론에 영향이 없는 후보·탐색 이력은 포함하지 않는다. 문서에 의존하는 결과의 참조가 확인되지 않으면 이를 독립적인 결과로 취급하지 않는다.

### 9.5 저장된 답변의 재노출

구조 방안 5.4 "과거 답변과 이력"을 정한다. 저장된 `Answer`를 다시 내보내는 모든 경로, 즉 실행·대화 이력 조회(10.2), 진행 이벤트 재전송(10.3), 다음 실행의 대화 문맥(7.8)이 이 규칙 하나를 쓴다. 인용 하나를 여는 경로는 9.3을 쓴다. 저장된 답변과 실행 이력 자체는 바꾸지 않는다.

1. 새 요청의 `RequestContext`로 각 `Citation.evidence_ref`와 실제 의존 내용에 문서 접근 판정(4.9)을 적용한다. 근거가 삭제·보존 만료된 경우도 통과하지 못한 것으로 본다. `query` 결과는 그 실행 계획의 표마다 요소와 데이터셋이 남아 있고 문서가 접근 판정을 통과해야 하며, `calculate` 결과는 모든 입력이 통과해야 한다.
2. 통과하지 못한 인용을 쓰거나 저장된 `dependency_document_ids`의 문서 중 하나라도 현재 접근 불가인 주장, 또는 `dependency_evidence_ids`가 가리키는 실제 의존 내용이 접근 판정이나 보존 조건을 통과하지 못한 주장을 "의존 주장"으로 둔다. 인용하지 않은 선행 결과·전수 확인의 의존 내용도 확인한다. 실제 의존 범위를 확정할 수 없는 과거 기록은 안전하게 분리 가능한 부분만 제공한다.
3. 의존 주장이 없더라도 인용, 목표·확인 범위·후속 확인 질문 등 모든 파생 정보에 접근 판정을 적용한다. 제한 정보가 전혀 없을 때만 그대로 내보낸다.
4. 의존 주장이 있으면 그 주장의 `body_spans`, 인용, `steps`의 해당 항목을 빼고, 그 주장이나 통과하지 못한 근거에 기대는 `goals`(`statement`·`missing` 포함)·`coverage`(범위·이유 포함)·`clarifications` 항목도 뺀 뒤, 남은 인용 번호와 `Claim.citation_numbers`, `body_spans`를 제공할 본문에 맞춰 갱신하고(9.3) 내보낸다. 제거된 주장·근거를 참조하는 항목도 남기지 않는다.
5. 다음 중 하나면 안전하게 분리할 수 없으므로 `answer = null`로 내보낸다. 의존 주장의 `body_spans`가 비었거나 다른 주장과 겹친다. 의존 주장을 뺀 뒤 `body`의 남은 부분에 그 인용 번호가 남는다. 남는 주장이 하나도 없다.
6. 내보낸 결과에는 무엇이 빠졌는지, 왜 빠졌는지 표시하지 않는다(4.9 비노출).
7. 이 결과는 과거 실행의 기록 보기이며 새 실행의 답변이 아니다. 저장된 답변을 다시 만들거나 상태를 다시 계산하지 않는다. 함께 내보내는 `answer_status`와 `goals[].verdict`는 당시 실행의 판정이며, 지금 내보내는 내용의 완전성을 뜻하지 않는다. 화면은 이를 당시 판정으로 표시한다.

실행·대화 조회와 중단 응답은 저장소의 원본 `Run`·`ConversationTurn`을 그대로 직렬화하지 않는다. 동일한 접근 판정으로 필요한 외부 조회 표현을 구성한다. `Run`의 조회 표현은 `run_id`, `status`, `stop_reason`, `started_at`, `finished_at`을 제공하며 문서 의존 부가 정보는 필요한 경우에만 같은 판정으로 제공한다. `ConversationTurn`의 조회 표현은 `run_id`, `question`, `answer_status`와 접근 가능한 `focus`·`clarifications`·`citations`로 구성한다. 요청자의 질문 자체는 앞단의 이력 조회 허용 범위를 따르며 시스템이 추가한 문서 참조·목표·조건·이력·모델 입력 등 문서에서 파생된 부가 정보는 현재 접근 가능한 부분만 제공한다. 분리할 수 없는 파생 항목은 그 항목만 생략하며 답변 전체를 자동으로 숨기는 규칙을 추가하지 않는다.

---

## 10. 외부 인터페이스 계약

기존 HTTP API(`apps/api/main.py`)는 호환을 위해 유지하고 내부 호출만 새 서비스로 바꾼다(구조 방안 10.2). 새 기능은 아래 엔드포인트로 추가한다. 경로 접두사는 기존과 같은 `/v1`이다.

### 10.1 앞단 전달 정보

`RequestContext`(1.7)를 요청마다 받는다. 이 시스템은 값의 진위를 판단하지 않으며, 신뢰할 수 있는 앞단에서 온 요청만 받는 것은 배포 경계의 책임이다. `actor`(사용자 식별 정보와 역할)는 모든 요청에서 필수이며, 없으면 `INVALID_REQUEST`다.

- 전달 방식: 본문이 JSON인 요청(`POST`·`PUT`·`PATCH`)은 본문의 `context` 필드, 멀티파트 업로드는 `context` 파트(JSON), 본문이 없는 요청(`GET`·`DELETE`)은 `X-Request-Context` 헤더(Base64로 인코딩한 JSON)로 보낸다. 쿼리 문자열에 넣지 않는다. 한 요청에 둘을 함께 보내면 `INVALID_REQUEST`다.
- 문서 변경 요청(수집 제어, 재처리, 태그·접근 태그, 사용자 수정, 개정 등)의 허용 여부는 기존처럼 앞단이 판단하며 이 시스템은 4.9의 변경 요청 규칙만 적용한다. 실행·대화 이력 조회와 검색 중단의 허용 여부도 앞단이 판단하되 문서 변경 규칙을 적용하지 않는다. 설정·진단 API는 기존 설정 접근 확인(`require_settings`: 삽입 화면 토큰을 제외한 로그인 세션)을 그대로 유지한다. 새 역할·인증 체계·기능별 권한을 두지 않는다.

### 10.2 새 엔드포인트

"접근" 열의 이름은 4.9의 판정을 뜻한다. **검색**: 권한에 `document_search`가 있고 대상 문서가 `can_access`를 통과. **진행 상태**: 진행 상태 확인. **내용**: `can_access` 또는 승인 검토. **검토**: 승인 검토(`document_approval`). **원본 제공**: 4.9의 개별 원본 파일 자체의 열람·다운로드 조건. **변경**: 변경 요청 규칙. **설정**: 10.1의 설정 접근 확인. **이력 조회**: 실행·대화 이력 조회. 허용 여부는 앞단이 판단하며 내용에는 9.5를 적용한다. 대상이 보이지 않으면 `DOCUMENT_NOT_FOUND`·`RUN_NOT_FOUND`, 보이지만 `document_approval` 같은 기능 권한이 없으면 `PERMISSION_DENIED`다.

| 메서드·경로 | 요청 | 응답 | 접근 | 화면(구조 방안 12장) |
|---|---|---|---|---|
| `POST /v1/runs` | `{ context, question, conversation_id?, requested_scope?, answer_options?, model_options?, wait: boolean }` | `wait = true`: `{ run: Run의 외부 조회 표현, answer: Answer \| null }`. `false`: `202 { run_id }` | 검색. 범위는 7.1 | 답변 |
| `GET /v1/runs/{run_id}` | — | `{ run: Run의 외부 조회 표현, answer: Answer \| null }`. 두 값 모두 9.5를 적용 | 이력 조회 | 답변 |
| `GET /v1/runs/{run_id}/events` | `Last-Event-ID` 헤더로 이어 받기 | `text/event-stream`, 10.3 | 이력 조회 | 답변 |
| `POST /v1/runs/{run_id}/cancel` | `{ context }` | `{ run: Run의 외부 조회 표현, answer: Answer \| null }` (8.5, 9.5) | 이력 조회 및 앞단의 실행 중단 허용 확인 | 답변(검색 중단) |
| `GET /v1/conversations/{conversation_id}` | `cursor` | `{ conversation_id, turns: Page<{ turn: ConversationTurn의 외부 조회 표현, answer: Answer \| null }> }`. 두 값 모두 7.8·9.5를 적용 | 이력 조회 | 답변(대화 이력) |
| `GET /v1/model-options` | `task_type` | `{ models: { model_id, display_name, model_type, capabilities }[], default_model_id: ModelId \| null }` | `document_upload` 또는 `document_search` | 업로드·재처리·답변(모델 선택) |
| `GET /v1/ingest/{document_id}/source` | — | 개별 원본 파일 스트림(4.7) | 원본 제공. 승인 대기 포함 | 업로드·문서 상태·보안 승인(원본 열람·다운로드) |
| `GET /v1/documents/{document_id}/processing` | — | `DocumentStatusView`(4.9) | 진행 상태 | 업로드·문서 상태 |
| `GET /v1/documents/{document_id}/events` | 동일 | `text/event-stream`, 10.3 | 진행 상태 | 업로드·문서 상태 |
| `GET /v1/documents/{document_id}/source-units` | `cursor` | `Page<SourceUnit>` | 내용 | 문서 상태 |
| `GET /v1/documents/{document_id}/regions` | `status?`, `content_type?`, `cursor` | `Page<Region>` | 내용 | 영역 목록 |
| `GET /v1/documents/{document_id}/regions/{region_id}/image` | `?generation=` | 영역 이미지(PNG). PDF 쪽·이미지 파일은 영역 상자만큼, Office·HWP는 그 영역을 읽은 그림(어느 그림인지 정해지지 않으면 없음). 보여 줄 그림이 없으면 `EVIDENCE_NOT_FOUND`. 일반 경로는 문서가 공통 제공 조건(4.9)을 통과해야 한다 | 내용 | 영역 목록·근거·보안 승인 |
| `GET /v1/documents/{document_id}/elements/{element_id}` | `generation?`, `range?` | `ReadView`(6.4) | 내용 | 표·도식 확인·보안 승인 |
| `POST /v1/documents/{document_id}/cancel` · `/pause` · `/resume` · `/retry` | `{ context, reason? }` (`/retry`는 `source_reading?`, `page_ocr?` 추가) | `DocumentStatusView` (`cancel`은 `202`) | 변경 | 업로드·문서 상태 (3.14) |
| `POST /v1/documents/{document_id}/reprocess` | `{ context, region_ids?, requested_route?, from_step?, model_selection?, source_reading?, page_ocr?, scope?, reason }` | `202` 3.12 응답 | 변경 | 문서 상태·영역 목록 |
| `GET /v1/documents/{document_id}/refinement` | — | `{ stages: RefinementStageState[], items: Page<UnresolvedItem> }` | 내용 | 문서 상태(접힌 요소) |
| `POST /v1/documents/{document_id}/refinement` | `{ context, stages: ("a" \| "b")[], confirm_rerun_b?: boolean }` | `202` 3.12 응답 | 변경 | 문서 상태 |
| `GET /v1/documents/{document_id}/typo-suggestions` | `source_unit_id?`, `cursor` | `Page<TypoSuggestion>` | 내용 | 오탈자 선택 |
| `POST /v1/documents/{document_id}/typo-suggestions/decisions` | `{ context, accept: string[], reject: string[] }` | `202` 3.12 응답 | 변경 | 오탈자 선택 |
| `PUT /v1/documents/{document_id}/tags` | `{ context, tags: string[] }` | `{ document_id, tags }` | 변경 | 문서 상태(일반 문서 태그). 재임베딩하지 않으며 보안·접근 상태를 바꾸지 않는다 |
| `PUT /v1/documents/{document_id}/access-tags` | `{ context, access_tags: string[] }` | `{ document_id, access_tags }` | 변경. 처리 중인 문서는 `CONTROL_NOT_ALLOWED`(4.9 처리 중 접근 권한 변경) | 접근 태그 변경(구조 방안 4.4). 받을 수 있는 조건은 4.9 "처리 중 접근 권한 변경"을 따른다. 받으면 재임베딩 없이 반영하고 하위 문서에 전파하며, 접근을 줄이는 변경은 색인 반영 전에도 막는다(4.9) |
| `POST /v1/documents/{document_id}/overrides` | `{ context, region_id, input_hash, target, operation, value? }` | `Override` | 변경. 대상 요소는 내용 접근이 필요 | 표·도식 확인·검토 |
| `GET /v1/documents/{document_id}/revision-candidates` | — | `{ candidates: { document_id: DocumentId, similarity: number }[] }` | 내용. 후보도 `can_access`인 문서만 | 개정판 |
| `PUT /v1/documents/{document_id}/revision` | `{ context, revises_document_id: DocumentId \| null, effective_date: date \| null }` | `{ document_id, revises_document_id, effective_date }` | 변경 | 개정판(개정 관계 확정, 시행일 수정) |
| `POST /v1/documents/{document_id}/persist` | `{ context, collection_id }` | `{ document_id, collection_id }` | 변경 | 대화 중 올린 임시 문서를 영구 문서로 전환 |
| `GET /v1/security-reviews` | `approval_state?`(기본 `pending`), `cursor` | `Page<{ document_id, title, owner: Actor, security: DocumentSecurityState, latest_assessment: SecurityAssessment }>` | 검토 | 보안 승인 |
| `GET /v1/documents/{document_id}/security` | — | `{ state: DocumentSecurityState, assessments: SecurityAssessment[], decisions: SecurityDecision[] }` | 검토 | 보안 승인 |
| `POST /v1/documents/{document_id}/security/decisions` | `{ context, assessment_ids: SecurityAssessmentId[], expected_state_version: integer, decision, reason }` | `DocumentStatusView` | 검토 | 보안 승인 (3.13) |
| `GET /v1/review-items` | `status?`, `document_id?`, `cursor` | `Page<ReviewItem>` | 내용 접근이 있는 문서의 항목만 | 검토 대기열(추출 품질) |
| `POST /v1/review-items/{review_item_id}/resolve` | `{ context, resolution: approved \| corrected \| excluded, override_ids? }` | `ReviewItem` | 변경 | 검토 대기열(추출 품질) |
| `GET /v1/citations/{run_id}/{number}` | — | `{ citation: Citation, latest: LatestResolution \| null }` | 이력 조회 + 검색(9.3) | 답변(근거 열기, 최신 별도 표시) |
| `GET`·`PUT`·`DELETE /v1/model-providers/{provider_id}`, `POST .../validate` | `PUT`: `{ context, provider: ModelProvider 필드, credential?: string }`(`credential`은 쓰기 전용) | `ModelProvider`(인증 정보 없음) | 설정 | 모델 설정 (1.10) |
| `GET`·`PUT`·`DELETE /v1/models/{model_id}`, `POST .../validate`, `GET /v1/models` | `PUT`: `{ context, model: RegisteredModel의 쓰기 가능 필드 }` | `RegisteredModel` | 설정 | 모델 설정 |
| `GET`·`PUT /v1/task-model-defaults` | `PUT`: `{ context, defaults: TaskModelDefault[] }` | `TaskModelDefault[]` | 설정 | 모델 설정 |
| `GET`·`PUT /v1/security-assessment-settings` | `PUT`: `{ context, additional_instructions: string \| null }` | `SecurityAssessmentSettings`(3.13) | 설정 | 보안 판별 설정. 판별 모델은 `task-model-defaults`의 `security_assessment`로 지정 |

- **실행의 끝 상태와 답변:** `POST /v1/runs`(`wait = true`), `GET /v1/runs/{run_id}`, `POST .../cancel`이 돌려주는 값은 다음과 같다. `queued`·`running`·`answering`이면 `answer = null`이다. `completed`면 실행 결과로 `answer`가 만들어진다(모든 `AnswerStatus`). 끝난 실행을 다시 조회할 때는 9.5에 따라 `answer = null`일 수 있다. `cancelled`면 8.5의 조건을 만족할 때만 `answer`가 있다. `failed`면 `answer = null`이고 `run.stop_reason = internal_error`다. `wait = false`는 `202 { run_id }`만 돌려주고 결과는 조회·이벤트로 받는다. 모든 외부 실행 조회 및 응답에 9.5의 접근 판정을 적용한다.
- 업로드가 받는 형식에는 구형 Office(`doc`·`xls`·`ppt`, 3.6 `format_conversion`)를 포함한다.
- 업로드(`POST /v1/ingest`)는 기존 경로를 유지하고 `refinement`(JSON `RefinementSelection`, 3.16), `context` 파트, `collection_id`, `tags`, `model_selection`, `document_policy: { external_transfer?: denied }`(문서별 정책을 금지로만 강화, 1.7), `source_reading`(JSON `SourceReading`, 2.4), `page_ocr`(JSON `PageOcr`, 2.4), 임시 문서용 `conversation_id` 필드를 추가한다. 권한에 `document_upload`가 있어야 한다. 파일마다 별도 `Document`와 승인 상태를 만든다(3.13). 본문은 객체 저장소로 스트리밍하며 상한은 200MB다(구조 방안 1.1).
- 문서 삭제는 기존 `DELETE /v1/ingest/{document_id}`를 유지하며 `POST .../cancel`과 같은 처리(3.14, 4.6)다. 접근은 변경이다.
- 개별 원본 제공(기존 `GET /v1/ingest/{document_id}/source`)은 4.9의 원본 열람·다운로드 규칙을 따른다. 업로더 및 Admin·팀장은 승인 대기 중에도 동일 경로에서 원본 자체를 열거나 다운로드할 수 있다. 승인 검토 화면에서도 같은 경로를 사용하며 판별 상세는 검토 API로 조회한다. 하위 원본 포함 여부는 같은 원본 제공 조건으로 확인하고, 접근할 수 없는 내용을 분리할 수 없으면 원본 제공만 미발견으로 처리한다. 원본 파일의 자동 재작성 기능은 추가하지 않는다. 객체 저장소의 직접 접근 URL 등으로 권한 판정을 우회할 수 없어야 한다.
- 모델 설정 API는 인증 정보를 응답·로그·오류 메시지에 넣지 않는다. `credential`을 생략한 `PUT`은 기존 인증 정보를 유지한다.

### 10.3 진행 이벤트

`text/event-stream` 형식. 각 이벤트의 `id`는 실행·문서 안에서 단조 증가하는 정수이며 `Last-Event-ID`로 이어 받는다.

- 진행 중 수신 및 끝난 실행의 이벤트 재전송 모두 전달 시점에 9.5의 접근 판정을 적용한다. 재전송에서는 `answer.delta`를 다시 보내지 않고 `answer.completed`에 9.5를 적용한 `Answer`를 보내며, 답변이 없거나 전체 비노출이면 보내지 않는다. `run.coverage`·`run.action`도 9.5의 접근 판정을 통과한 항목만 보낸다. 문서 이벤트는 받을 사람마다 4.9의 진행 상태 확인(`document.phase`·`document.control`), 소유자·`document_approval` 권한(`document.security`), 내용 접근(`document.region`)을 적용한다.
- 확정 답변을 나누어 보내는 경우에도 각 전송 직전에 관련 근거·파생 결과의 현재 접근 상태를 확인한다. 중단·제한 이후의 조각을 임의로 이어 붙여 기존 완전한 답변으로 표현하지 않는다. 전달 중 제한이 발생하면 이후 제한된 조각을 보내지 않고 안전하게 남은 내용만 제공한다. 이미 전달된 내용을 회수할 수 있다고 가정하지 않는다. 최종 이벤트 및 재조회는 현재 접근 판정과 9.5를 따른다.

| `event` | `data` | 설명 |
|---|---|---|
| `run.status` | `{ status: RunStatus, state_version: integer }` | |
| `run.action` | `{ action_id, tool, rule_id?, status, summary: string }` | 원문을 넣지 않는다 |
| `run.coverage` | `{ requirement_id, coverage: RequirementCoverage }` | |
| `answer.delta` | `{ text: string }` | 검증이 끝난 최종 답변의 조각만 보낸다(구조 방안 7.8) |
| `answer.completed` | `Answer` | |
| `run.error` | `Error` | |
| `document.phase` | `{ phase: ProcessingPhase, refinement_progress: number \| null }` | 문서 이벤트. 처리 진행 상태이므로 진행 상태 확인 대상에게 보낸다 |
| `document.region` | `{ region_id, status: RegionStatus }` | 문서 이벤트 |
| `document.control` | `{ action: DocumentControlAction \| reprocess, accepted: boolean, paused: boolean }` | 문서 이벤트(3.14) |
| `document.security` | `{ approval_state: ApprovalState, assessment_state }` | 문서 이벤트. 승인 진행 상태이므로 소유자와 `document_approval` 권한 사용자에게만 보낸다(4.9 `DocumentStatusView`와 같음). 분류·판별 상세 결과와 원문 근거는 이벤트에 넣지 않고 승인 검토 경로(`GET .../security`)로만 제공한다 |

### 10.4 기존 API 호환

| 기존 | 새 계약으로의 대응 | 호환 기간 동작 |
|---|---|---|
| `POST /v1/ingest-chat` (`ChatRequest`) | `message` → `question`, `history` → 대화 상태 입력, `document_id` → `requested_scope.document_ids`, `model` → `model_options.model_selection`(`answer_generation`·`agent_reasoning`), `reasoning_effort` → `model_options.reasoning_effort`, `profile_id` → `model_selection.embedding`, `index_version` → 그 게시의 스냅샷, `method`·`rerank`·`top_k` → 실행의 검색 기본값(`SearchRequest.channels`·`rerank`·`limit`), 앞단 정보 → `context` | `wait = true` 실행으로 처리하고 응답을 기존 형태 `{ answer, sources, answer_verification, coverage, search_counts, index_version, page_scope }`로 변환. `method`는 `bm25` → `lexical`, `dense` → `dense`, `hybrid` → 둘 다. `xlsx_full_table = true`는 기존의 확인된 표 전체 질의를 뜻하므로 사용자 명시 조건(`Condition.kind = target_set`, `origin = user_explicit`, 대상은 그 문서의 확인된 표)으로 바꿔 목표 분석이 `query` 전체 질의를 필수 확인 방법으로 등록하게 한다 |
| `POST /v1/retrieve` | `search` 도구(ranked) | 기존 `IngestionSearchRequest`의 `limit`은 그대로, `method` → `channels`(위와 같음), `rerank` → `rerank`, `profile_id` → `embedding_model_ids`, `document_id` → `filter.document_ids`. `index_version`은 단계 1-A 동안 기존 색인 버전 고정에 쓰고, 단계 2 이후 해당 게시 목록의 스냅샷으로 바꾼다. 대응하는 게시 목록이 없으면 `INVALID_REQUEST`. 4.9를 적용한다 |
| `POST /v1/xlsx-query` (`PublishedTableQuery` = 기존 `QueryPlan` + `document_id`·`index_version`·`profile_id`·`join`) | `query` 도구(`TableQuery`, 6.5) | 변환하지 않는다. `QueryPlan` 질의 형식과 JSONB 데이터셋 저장소는 표 데이터셋 재설계에서 삭제했고, 표 질의는 모델이 쓴 SQL(6.5)로만 한다 |
| `GET /v1/ingest/{d}/jobs/{j}/elements/{e}` | `read`(view) | 기존 `cells`·`table_cells` 질의를 `ElementRange`로 변환 |
| `GET /v1/ingest/{d}/jobs/{j}` | `DocumentStatusView`(4.9) | 기존 `status`·`stage`를 `phase`로 대응(12.3). 진행 상태 확인 경로이므로 내부 객체를 그대로 돌려주지 않는다 |
| `POST /v1/ingest/{d}/jobs` (재처리, 기존 `ReprocessRequest { base_job_id, mode, settings, embedding_profile_id }`) | `ReprocessRequest`(3.12) | `mode: reparse \| rechunk \| complete_images`를 `reason = user_request`와 대상 영역·`from_step`으로 변환(`reparse` → `extract`, `rechunk` → `represent`, `complete_images` → 이미지 영역의 `extract`). `settings`의 처리 설정은 처리 설정 계약(13.1)이 정해질 때까지 기존 의미로 전달하고, `embedding_profile_id` → `model_selection.embedding`. `base_job_id`는 현재 활성 세대로 대응 |
| `GET /v1/processing-options` | `GET /v1/model-options`(10.2)와 처리 설정 계약(13.1) | 형식 목록과 모델 선택지는 모델 옵션으로, 추출 모드·OCR 정책 등 처리 설정은 처리 설정 계약이 정해질 때까지 기존 응답을 유지한다 |
| `GET`·`POST /v1/ingest/{d}/jobs/{j}/xlsx-structure`, `POST .../xlsx-structure/reset` | 표 영역의 사용자 확인(`Override`, `origin = user_verified`, 3.11) | 사용자가 확인한 표 범위·구조는 덧씌움으로 저장하고, 초기화는 해당 덧씌움의 철회(`application_state = withdrawn`)로 대응한다 |
| `POST /v1/ingest/{d}/jobs/{j}/images/actions` (`ImageActionsRequest`) | 영역별 경로 지정·제외·사용자 수정 | `analyze` → 그 이미지 영역의 `ReprocessRequest`(이미지 분석 경로), `both` → 그 영역을 새로 분석하는 `ReprocessRequest`와 함께 원본 이미지 요소도 유지, `original` → 분석 없이 원본 이미지만(`document_override`), `exclude` → `excluded`(3.5), `reuse` → 기존 처리 이력의 결과 재사용, `describe` → 사용자가 쓴 설명을 `Override`(`origin = user_verified`)로. `embedding_profile_id` → `model_selection.embedding` |
| `POST /v1/ingest/{d}/jobs/{j}/resume` | `POST /v1/documents/{d}/retry`(3.14) 또는 `ReprocessRequest`(3.12) | 기존 동작은 `can_resume`이면 체크포인트에서 처리를 이어 가고(`resume_processing`), 아니면 저장된 청크로 임베딩·색인부터 다시 진행한다(`resume_index`). 앞의 것은 `retry`, 뒤의 것은 `from_step = embed`인 재처리로 대응한다. 기존에는 일시 중단이 없으므로 새 `resume`(일시 중단 해제)과 대응하지 않는다 |
| `GET /v1/ingest/{d}/jobs/{j}/content-review`, `POST .../accept-content-changes`, `POST .../accept-partial` | 품질 검토 대기(`held_for_review`, 3.1)와 `ReviewItem` 처리(10.2) | 기존 내용 변경 비교·승인과 부분 결과 게시는 품질 검토 후 게시(`held_for_review → basic_published`)로 대응한다. 보안 승인과 무관하다 |
| `POST /v1/xlsx-join-preview`, `GET /v1/ingest/{d}/xlsx-join-candidates`, `GET /v1/ingest/{d}/xlsx-tables` | 없음 | `ApprovedJoin`·`MappedJoin`은 없다. 표 사이의 조인은 `TableQuery`의 SQL로 쓴다(6.5). 데이터셋 간 조인 미리보기 화면은 현재 범위 밖이다(13.3) |
| `GET /v1/ingest-index-versions`, `GET /v1/ingest-index-status`, `POST /v1/ingest-index-rebuild` | 게시 목록·세대 조회(4.2), 일괄 재구성(`JobKind.rebuild_model`) | 기존 색인 버전 목록은 게시 목록으로, 재구축은 일괄 재처리로 대응한다. 접근은 기존과 같다(버전 목록은 일반 로그인, 상태·재구축은 설정 접근 확인) |
| `/v1/auth/*` | 앞단 인증(1.2) | 앞단이 인증하고 `RequestContext`로 사용자·역할을 전달한다. 기존 로그인 세션은 설정 접근 확인에 계속 쓰므로 유지한다 |
| `DELETE /v1/ingest/{d}/jobs/{j}` | 작업 기록 삭제(변경 요청, 4.9) | 문서 삭제가 아니며 수집 중단과 다르다. 진행 중 작업에는 쓰지 않는다 |
| `GET /v1/parser-profiles`, `PUT`·`DELETE /v1/parser-profiles/{id}`, `POST .../activate` | `ModelProvider`·`RegisteredModel`(`document_parser`)·`TaskModelDefault`(`layout_analysis`) | 프로필 하나를 연결 하나와 모델 하나로 이전. `activate`는 기본 모델 지정으로 변환. `parser_api_key`는 비밀 저장소로 옮김 |
| `GET /v1/embedding-profiles`, `PUT`·`DELETE /v1/embedding-profiles/{id}`, `POST .../validate` | `RegisteredModel`(`embedding`) | `profile_id`를 `model_id`로 그대로 쓴다. 기존 색인이 참조하면 삭제 거부(`MODEL_IN_USE`) |
| `GET`·`PUT /v1/settings`의 `llm_*`·`reranker_*`·`xlsx_structure_model`·`embedding_*`·`parser_*` 항목 | 1.10의 등록 모델과 `TaskModelDefault` | 이전 후 해당 항목은 읽기 전용 호환 값으로 보이며, 변경은 모델 설정 API로 한다 |
| `GET /v1/chat/options` (`llm_models`) | `GET /v1/model-options?task_type=answer_generation` | 기존 모델 이름 목록은 등록 모델로 이전 |

- 위 표에 없는 기존 문서 단위 엔드포인트(`GET /v1/ingestion-documents`, `/v1/ingest/{d}/jobs/*`, 이미지·`pdf-pages`·`source-details`·`xlsx-*`, 원본 다운로드)도 `RequestContext`를 받고 4.9를 적용한다. 문서 목록은 4.9 문서 목록 규칙을, 내용을 주는 엔드포인트는 내용 접근을, 원본 파일 자체의 열람·다운로드는 4.9의 별도 원본 제공 규칙을, 처리 상태·작업 조회는 진행 상태 확인(`DocumentStatusView`)을, 변경 엔드포인트는 변경 요청 규칙을 쓴다. 진단 엔드포인트(`/v1/diagnostics/*`)는 설정 API와 같이 기존 설정 접근 방식을 유지한다.
- 호환 기간의 종료 시점은 구현 계획 문서에서 정한다.

### 10.5 오류 응답

본문은 기존 형태를 확장한다: `{ "error": { code, message, request_id, category, retryable, retry_after_ms?, details? } }`. `request_id`는 기존 `X-Request-ID`와 같다.

| `ErrorCategory` | HTTP 상태 |
|---|---|
| `invalid_request` | 422 (기존 기본값 유지) |
| `not_found` | 404 |
| `unsupported` | 422 |
| `conflict` | 409 |
| `policy_denied` | 403 |
| `limit_exceeded` | 크기 상한은 413, 그 외 422 |
| `unavailable` | 503 |
| `timeout` | 504 |
| `internal` | 500 |

- 기존 코드 중 다른 상태를 쓰던 것(`DUPLICATE_DOCUMENT` 409, `INGESTION_FAILED` 502)은 그대로 둔다.
- 접근 판정(4.9)을 통과하지 못한 대상은 항상 404이며 403을 쓰지 않는다. 403(`PERMISSION_DENIED`)은 요청자에게 기능 권한이 없을 때만 쓴다.
- Agent 실행 중 도구 오류는 HTTP 오류가 아니라 `Answer`의 `stop_reason`·`coverage`로 전달한다.

---

## 11. 모듈 책임과 의존

### 11.1 모듈

| 모듈 | 책임 | 공개 계약 |
|---|---|---|
| `api` | HTTP 입출력, `RequestContext` 수신, 기능 권한 확인, 기존 API 호환 변환 | 10장 |
| `access` | 검색·근거 열람 접근 판정, 개별 원본 제공 판정, 관리 경로 판정, `AccessFilter` 생성, `access_fingerprint` 계산 | 4.9, 1.7 |
| `security` | 보안 판별 실행(재사용 포함), 분류 결합과 승인 필요 판정, 승인·거부 기록, 보안 판별 설정, 판별 결과에 따른 색인 접근 속성 갱신 요청 | 3.13 |
| `ingestion.scheduler` | 작업 생성·우선순위·임대·재시도·재처리 요청 접수, 승인 대기·일시 중단 문서의 임대 제한, 수집 제어 처리 | `Job`, `ReprocessRequest` (3.12), 3.14 |
| `ingestion.workers` | 사전 검사, 변환, 판별용 추출, 영역 판별, 경로 실행, 모델 구성, 표현 생성, 임베딩, 게시 | 3장 |
| `ingestion.routing` | 정책 적재·검사, 영역별 경로·대체·시도 한도 결정 | `RoutingPolicy` (3.9) |
| `ingestion.routes` | 처리 경로 구현(기존 `parsing/*` 이식). 공급자 응답 → `Candidate` 변환 | `Candidate` (3.7) |
| `element_types` | 유형 묶음 등록과 구현 | `TypeBundle` (2.7) |
| `model_gateway` | 모든 모델 호출의 모델 결정 규칙 적용, 공급자 어댑터 호출, 동시성·차단기, 외부 전송 정책 결합·확인, `ModelUsage` 기록 | 1.10, 내부 호출 인터페이스 |
| `model_registry` | 공급자 연결·등록 모델·작업 유형별 기본 모델 관리, 연결 검증, 인증 정보 참조 | `ModelRegistryStore` (4.5), 1.10 |
| `store.documents` | 문서·원본 단위·처리 상태 | `DocumentStore` (4.5) |
| `store.model` | 문서 모델·관계·세대 간 대응(4.3) | `ModelStore` |
| `store.datasets` | 표 데이터셋 카탈로그 | `TableDatasetStore` (4.5) |
| `tables` | 형식 공통 표 격자, 구조 해석, 값 문법, `cells`·`records` 두 층 변환(모델 호출 없는 결정적 함수) | 2.5.8 |
| `datasets` | 표 데이터셋 생성(Parquet 쓰기·파일 검증·카탈로그 기록), 질의 뷰, SQL 허용 목록 검증, 격리된 질의 프로세스 풀, 계보, 값 연결, 각주 표시·셀 범위 조회 | 2.5.8, 6.5 (`QueryService`) |
| `store.publication` | 세대·게시 목록·스냅샷 | `PublicationStore` |
| `store.objects` | 원본·원시 산출물·영역 이미지·대용량 원시 결과 | `ObjectStore` |
| `store.security` | 보안 판별·승인 기록과 문서 보안 상태 | `SecurityStore` |
| `store.runs` | 실행·근거 장부·도구 실행 이력·체크포인트·대화 상태 | `RunStore`, `ConversationStore` |
| `search` | 색인 쓰기(접근 속성 포함), 순위 검색, 정확 조회. `AccessFilter`를 후보 생성 전에 적용 | 5장 |
| `tools` | 도구 5개와 실행기 검사 | 6장 |
| `agent` | 목표 분석, 근거 장부, 작업 선택, 실행 제어, 판정, 답변 조립·검증 | 7–9장 |
| `observability` | 실행 기록, 처리 지표 | 실행 기록은 장부와 도구 결과를 `run_id`로 묶는다 |

### 11.2 의존 방향

```
api ──> agent ──> tools ──> search ──> store.publication, store.model
  │       │         └────> store.model, store.publication, store.documents
  │       ├──> ingestion.scheduler (ReprocessRequest만)
  │       ├──> security (제공 가능 여부 확인)
  │       └──> store.runs
  ├──> security ──> store.security, model_gateway
  ├──> model_registry ──> store (ModelRegistryStore)
  └──> ingestion.scheduler ──> ingestion.workers ──> ingestion.routing ──> element_types
                                     │                 ingestion.routes ──> model_gateway
                                     ├──> security (업로드·세대 판별)
                                     └──> store.*, search(색인 쓰기)
agent ──> model_gateway ──> model_registry
api, tools, search ──> access ──> store.documents, store.security
```

- `agent`는 `ingestion.workers`·`ingestion.routes`·`ingestion.routing`에 의존하지 않는다. 수집과의 연결은 `ReprocessRequest`뿐이다.
- 표 데이터셋: `ingestion`(생성·정리)은 `tables`·`datasets`를, `tools`·`agent`(질의·범위 열람·재노출)는 `datasets`를 쓴다. `search`는 `datasets`를 직접 가져오지 않고 주입받은 데이터셋 접근으로 정확 일치(5.4)를 한다. `datasets`는 `tables`와 저장소(`store.datasets`·`store.objects`)에 의존하고 `tables`는 계약에만 의존한다. 질의 프로세스 풀은 저장소 묶음마다 하나이며 API·작업자가 끝날 때 멈춘다.
- `tools`·`agent`는 `RouteId`·공급자·판별 신호를 읽지 않는다. 능력 정보와 근거 종류별 범위만 읽는다.
- 유형별 확장 데이터는 `element_types`의 해당 묶음만 해석한다. `search`·`tools`·화면은 묶음에 위임한다.
- 저장소 모듈은 상위 모듈과 `access`에 의존하지 않는다. 저장소는 `access`가 만든 `AccessFilter`와 스냅샷을 조회에 적용할 뿐 접근을 판정하지 않는다.
- 위 그림은 모듈의 호출 방향이다. 0.1의 계약 간 참조(타입 참조)와 같지 않다. 예를 들어 1.10의 `ModelUsage`는 3장·8장 계약이 참조하지만 `agent`·`ingestion`은 `model_gateway`를 호출할 뿐 `model_registry`를 직접 호출하지 않는다.
- 보안 판별(수집 작업자)과 제공 가능 여부 확인(`api`의 직접 열람·인용, `tools`의 실행기, `agent`의 답변·이력 제공 전)은 `security`를 호출한다. 판별 여부 확인과 결과 기록을 각자 구현하지 않는다.
- 접근 판정은 `access` 하나만 구현한다. `search`·`tools`·`api`·저장소가 판정 조건을 따로 구현하지 않는다.
- 공급자·모델 정보는 `model_registry`·`model_gateway` 밖으로 나가지 않는다. 다른 모듈은 `TaskType`과 `ModelSelection`, 필요하면 읽기 스냅샷의 호환 모델·연결 참조와 실제 입력의 원본 의존 정보를 넘기고 `ModelUsage`를 받는다. 공급자 인증 정보와 구체적인 호출 방식은 보지 않는다.

---

## 12. 현재 코드와의 대응

저장소 최신 코드(`c661185`)를 조사한 결과다. 이식 순서와 변경 범위는 구현 계획 문서에서 정한다.

### 12.1 재사용하는 계약

| 현재 | 이 계약 |
|---|---|
| `document_id`(UUIDv4) | `DocumentId`. 기존 값은 그대로 유효(불투명 문자열) |
| `IndexerError(code, message, status, retryable)`, 오류 본문 `{error: {code, message, request_id}}`, 대문자 오류 코드 | `Error`(1.8), 10.5. 범주와 필드를 추가 |
| `QueryPlan` 연산·`TableFilter` 연산자·`blanks`·`limit ≤ 100`·필터 ≤ 20 | 재사용하지 않는다(12.2). 필터 연산자 이름만 `FilterOperator`(6.4)로 남았다 |
| `ApprovedJoin` | 재사용하지 않는다(12.2) |
| `representation_version`, `embedding_contract` | `Representation`(5.1), `PublicationManifest`(4.2) |
| `embedding_profile_id`, 임베딩 프로필(`ProfileDefinition`) | `embedding_model_id`(`ModelId`)와 `RegisteredModel`(`embedding`, 1.10). 값은 그대로 이전 |
| `ParserRegistry`의 공급자 팩토리(`upstage`, `paddle_vl`), `ParserProfiles` | `ModelProvider.provider_kind`의 공급자 어댑터, 파서 프로필은 `ModelProvider` + `RegisteredModel`(`document_parser`) (1.10) |
| 서버 설정의 `llm_model`·`llm_models`·`reranker_*`·`xlsx_structure_model`, `SECRET_FIELDS` 가림 | `RegisteredModel`·`TaskModelDefault`(1.10). 비밀값 가림은 `credential_ref` 분리로 대체 |
| 작업 재개(`resume_processing`, `can_resume`, 체크포인트), 작업 삭제 | 수집 실행 제어 `retry`·`resume`(3.14), 체크포인트 재사용 |
| 채팅 응답 생성의 사용자 모델 선택(`ChatRequest.model`) | `RunRequest.model_options.model_selection`(7.1) |
| `parser_contract` | `ProcessingAttempt.processor_contract`(3.8)로 일반화 |
| BM25 채널 융합·`prioritize_identifiers`·RRF(k=60)·검색 수 기본값 | 5.5 순위 규칙 |
| `search_counts`의 `retrieved_count`·`reranked_count`·`returned_count` | `SearchCounts`(5.4) |
| 인용 `[n]`, 잘못된 번호 → `[근거 확인 불가]` | 9.3 |
| 이미지 `asset_id`(sha256) | 4.7 이미지 자산 키 |
| XLSX 영역 `verification`의 `user_verified` | `Origin.user_verified`, `RegionStatus.user_verified` |

### 12.2 바뀌는 계약

| 현재 | 문제 | 이 계약 |
|---|---|---|
| `element_id = "e{순번}"`(작업 안 위치) | 재처리 때마다 바뀌어 인용·수정이 끊김 | `ElementId` 식별 규칙(2.6) |
| `chunk_id = uuid5(job_id, …)`, 청크 딕셔너리 | 작업마다 새 ID, 표현 재사용 불가 | `Representation`, 내용 기반 `RepresentationId`(5.1) |
| `index_version`·manifest `version`·Qdrant `collection` 세 이름 | 같은 개념의 이름이 셋 | `PublicationId`·`Generation`·`SnapshotId`로 분리(4장) |
| 게시마다 전체 재구축, 검색마다 `chunks.json` 전체 읽기 | 문서 수에 비례해 느려짐 | 문서 단위 게시·스냅샷(4장) |
| Qdrant 필터 `document_id`만 | 접근 범위·스냅샷 사전 필터 불가 | `RepresentationMembership`(5.1)과 문서 접근 속성(4.9)의 사전 필터 |
| 작업 기록 `processing.json`(타입 없는 딕셔너리, `status`·`stage`·`mode`·`recovery_mode` 겹침) | 단일 스키마 없음 | `Job`(3.12), `DocumentProcessingState`(3.1), `ProcessingAttempt`(3.8) |
| 결과 수 `limit`(API) / `top_k`(모델) / `result_limit`(집계) | 같은 개념 세 이름 | `limit`으로 통일(5.3, 10.4) |
| OCR 정책 `automatic\|force`와 `auto\|force` | 두 어휘 | `PageOcr.ocr = auto\|force` 하나로 통일(2.4) |
| 출처 어휘 `origin`·`source_origin`·`heading_path_origin`, 검증 어휘 `status`·`quality`·`source_range_quality`·`verification` | 같은 개념의 여러 어휘 | `Origin`(1.4), `QualityStatus`(1.5) |
| `profile`이 처리 프리셋·임베딩 프로필·파서 프로필 세 의미 | 이름 충돌 | 처리 프리셋은 `DocumentCategory`(3.3)와 처리 설정으로, 임베딩·파서 프로필은 등록 모델(1.10)로 바꾼다. 문서 카드는 `DocumentOverview` |
| 공급자 접속 정보가 서버 설정·파서 프로필·임베딩 프로필에 따로 있고 API 키가 각각 저장됨 | 같은 공급자 정보가 흩어지고 처리 이력에 모델 설정을 남길 기준이 없음 | `ModelProvider`·`RegisteredModel`·`ModelUsage`(1.10) |
| 사용자 식별·역할 없음(공유 접근 키·세션 인증), 문서 소유자 없음 | 역할 기반 승인·접근 제한을 할 수 없음 | `RequestContext.actor`(1.7), `Document.owner`(2.4), 접근 판정(4.9) |
| 질문 실행을 중단하는 기능 없음(동기 응답만) | 검색 중단 불가 | `POST /v1/runs/{run_id}/cancel`(8.5, 새로 작성) |
| 채팅 이력을 요청의 `history`로만 받음 | 서버에 대화·실행 이력이 남지 않음 | `ConversationStore`·`RunStore`(4.5) |
| `ParseResult` 클래스 2개 | 이름 충돌 | 품질 단계 결과는 `ValidationResult`(3.7)로 대체 |
| `chat` 응답 `coverage`(`scope_complete: null` 등 고정값) | 실제 확인 범위를 나타내지 않음 | `CoverageReport`(9.1) |
| XLSX `QueryPlan` 질의(`xlsx_query`: 연산·`ColumnRef`·`TableFilter`·`ApprovedJoin`/`MappedJoin`)와 행마다 JSONB로 저장한 데이터셋 | XLSX만 데이터셋이 되고 다른 형식의 표는 질의할 수 없음. AND 필터·단일 그룹만 되고 OR·IN·중복 제외 개수·자유로운 조인이 없음. 모델이 DSL 계약을 반복해 어김. 큰 표 질의가 느림 | 표 데이터셋(Parquet 두 층과 카탈로그, 2.5.8)과 모델이 쓴 SQL의 검증·격리 실행(`TableQuery`·`TableQueryResult`, 6.5) |

### 12.3 작업 상태 대응

| 현재 `status`/`stage` | `ProcessingPhase` |
|---|---|
| `queued` | `uploaded` |
| `processing` + `parsing`·`quality`·`retrying` | `inspecting`·`extracting` |
| `processing` + `representing`·`embedding`·`indexing` | `extracting` |
| `completed` | `basic_published`(정밀 처리 대상이 없으면 `completed`) |
| `partial` | `basic_published` + `DocumentFailure` 없음, 영역 상태 `failed`·`deferred` 포함 |
| `parsed` | `held_for_review` |
| `failed` | `failed` |
| (API 합성) `deleting` | `deleting` |

### 12.4 즉시 확인이 필요한 사항

- `ingestion_service.py`가 `parser_config.json`에 `asdict(ParserConfig)`를 저장하며, 여기에 공급자 `api_key`가 포함된다. 4.7("원시 산출물과 처리 이력에 비밀값을 저장하지 않는다")과 충돌하며 계약과 무관하게 현재 코드의 비밀값 노출 문제다. 새로 저장하지 않게 하는 수정은 별도 브랜치에 있으나 이 체크아웃에는 반영되지 않았고, 이미 저장된 산출물의 키는 남아 있다. 모델 등록 이전(1.10) 때 `credential_ref`로 옮긴다.
- 웹 `api.ts`의 `Job`·`DocumentItem` 타입에 백엔드가 반환하지 않는 필드가 있고 `Status`에 `parsed`가 없다. 10.4 호환 변환 때 함께 정리한다.

---

## 13. 이 문서에서 정하지 않는 것

### 13.1 결정 시점이 다른 항목

| 항목 | 결정 시점 |
|---|---|
| PostgreSQL 물리 테이블·인덱스·파티션 | 저장소 구현 설계 |
| 임베딩 공간별 벡터 저장 방식(Qdrant Named Vectors 또는 모델별 색인) | 색인 구현 설계 |
| 객체 저장소 제품과 실제 저장 경로 | 저장소 구현 설계 |
| 공급자별 어댑터 | 모델 등록 구현 |
| 추가 판별 지침 설정 화면, 모델 등록·선택 화면(Dify의 모델 관리 화면을 참고하되 종속되지 않음) | 화면 구현 |
| 영역별 인식·검증 알고리즘, 형식별 파싱·표 인식 알고리즘 | 유형별 기능 구현 |
| 기능 플래그와 전환·롤백 절차 | 구현계획 |
| 성능 병목과 최적화 | 실제 측정과 구현 |
| 게시 스냅샷 필터 방식(구조 방안 5.2 후보 A·B) | 두 후보 실측 비교 후(단계 1-B) |
| 어휘 색인 제품 | 제품 검토 후 |
| LLM·OCR·VLM·문서 분석·임베딩·재순위 모델 선정 | 해당 기능 구현 시 |
| 판별 임계값·검증 기준값·시도 한도 수치 | 실제 문서 처리 시 |
| `ExecutionLimits` 수치, 보존 기간 수치 | 운영 설정과 구현 |
| 보안 판별의 기본 지침(프롬프트)과 세부 판별 기준(`SecurityFinding.category` 목록) | 보안 판별 구현 (단계 1-A 착수 시). 버전은 `SecurityAssessment.criteria`로 기록 |
| 색인 접근 속성의 물리 필드와 `excluded_document_ids` 구현 | 저장소 구현 설계 (4.9) |
| 공급자 어댑터별 `settings` 허용 키, 인증 정보 비밀 저장소 제품 | 모델 등록 구현 시 (1.10) |
| 유형별 `candidate_schema`·식별 규칙의 `position_key` | 해당 유형 묶음 착수 시 |
| 처리 설정 계약(기존 `ProcessingSettings`의 추출 모드·청크 크기 통합). OCR 정책과 DPI는 `PageOcr`(2.4)로 정했다 | 수집 골격(단계 3) 착수 시 |
| 기존 API 호환 기간 | 구현 계획 |

### 13.2 종결한 쟁점

v0.1에서 확인이 필요하다고 남긴 쟁점 6개와 이후 원본 제공·문서 검색 정책은 다음과 같이 결정되어 계약에 반영했다. 다시 미확정으로 두지 않는다.

| 번호 | 쟁점 | 결정 | 반영 |
|---|---|---|---|
| 1 | 사용자 수정·검토 기록의 행위자 | 앞단이 사용자 식별 정보와 역할을 전달한다. 업로드·검색·승인 등 모든 요청에서 필수 | `Actor`, `Role`, `Permission`, `RequestContext.actor`(1.7), `Document.owner`(2.4), 각 기록의 `*_by: Actor` |
| 2 | 요청별·문서별 데이터 정책 결합 | 외부 전송 정책 유지, 더 제한적인 쪽 적용. 열 차단·최소 집단 크기 제거. 문서 단위 접근 제한 추가 | `DataPolicy`(1.7), 질의 결과(당시 `QueryResult`, 현재 `TableQueryResult` 6.5)의 관련 경고·제외 건수 삭제, 접근 판정(4.9) |
| 3 | 일반 탐색 미발견의 목표 판정 | `GoalVerdict.not_found` 유지. 접근 가능한 대상 범위를 기준으로 판정 | 7.2, 7.6, 9.2 |
| 4 | 문서와 컬렉션의 관계 | 1:N 확정. 일반 문서 태그 추가 | `Document.collection_id`·`tags`(2.4), `SearchFilter`(5.3), `PUT .../tags`(10.2) |
| 5 | 실행 중 접근 범위 변경 | 실행 시작 시 요청자의 접근 정보와 대상 집합 상한 고정. 문서 삭제·보안 상태 및 현재 문서 접근 속성에 따른 제한은 즉시 적용. 실시간 사용자 권한 변경은 향후 확장 | `ReadSnapshot.request_context`(4.4), 4.9, 8.5. `/v1/runs/{id}/context`와 `StopReason.scope_revoked` 삭제 |
| 6 | 사용자 확인 대기 시간 | 사용자 응답 대기 방식 자체를 제거하고 새 대화 턴에서 처리. 수집·검색 중단 기능 유지 | `RunStatus`(8.1), `Answer.clarifications`(9.1), 7.8, 3.14, 8.5. `awaiting_user`·`/clarifications`·`run.clarification_needed` 삭제 |
| 7 | 개별 원본 파일 열람·다운로드 | 전체 문서 일괄 다운로드 미제공. 개별 원본은 업로더 또는 Admin·팀장만 원본 제공 조건에 따라 열람·다운로드. 승인 대기 포함, 승인·게시·추가 판별 완료를 선행 조건으로 요구하지 않음 | 구조 방안 1.3·5.4, `Permission`(1.7), 4.9, 10.2 |
| 8 | 일반 문서의 검색 권한과 승인 대기 중 검색 | 보안 분류와 무관하게 업로더 또는 Admin·팀장만 검색·근거 열람. 승인 대기 신규 문서는 게시하지 않으며 동일 컬렉션의 별도 게시된 이전 개정본은 기존 접근 조건에 따라 검색 유지 | 구조 방안 1.3·3.9·4.4·5.2·5.4, 1.7·4.2·4.4·4.9 |

### 13.3 향후 확장 (현재 계약에 없음)

| 항목 | 현재 계약 |
|---|---|
| 팀·부서·조직 단위 권한과 접근 범위 | 적용하지 않음. `Role`은 세 값 |
| 사용자별·문서별 세부 권한 부여·회수 | 앞단이 담당한다. 전달 필드는 기능을 둘 때 `RequestContext`에 추가하며, 권한 판정(1.7)과 4.9 판정 4의 입력으로만 쓴다 |
| 실행 중 실시간 사용자 권한 변경 처리, 실행 중 접근 범위 갱신 API | 없음. 새 실행에서 반영 |
| 보안 분류 기준·등급 확장 | `SecurityClassification` 세 값. 기본 지침 버전과 추가 판별 지침(`SecurityAssessmentSettings`)으로 보완 |
| 여러 컬렉션 소속(N:M) | `Document.collection_id` 하나 |
| 보존 기간 값(게시 세대, 실행·대화·보안·제어 이력)과 저장 최적화 | 구현 단계에서 정한다. 계약은 보존 대상과 참조 규칙(4.6)만 정한다 |
| 표 데이터셋 질의의 연속 조회(키셋 커서), 데이터셋 간 조인 미리보기 화면, 열 의미 확정 화면, 열 단위 공개 규칙 | 없음. 한도를 넘는 질의 결과는 `truncated`·`exhaustive = false`(6.5), 조인은 SQL로 쓴다 |

---

## 14. 용어 대응

구조 방안의 작업용 이름과 이 계약의 이름이다. 구현과 이후 문서는 오른쪽 이름을 쓴다.

| 구조 방안 | 계약 |
|---|---|
| 핸들(논리 요소 ID / 요소 버전 ID) | `LogicalElementRef` / `ElementRef` |
| 근거 참조 | `EvidenceRef` |
| 출처(원본·인식 처리·추정·모델 생성·사용자 확인) | `Origin`(`source`·`parser`·`inferred`·`model_generated`·`user_verified`) |
| 확실성 | `Provenance.confidence` |
| 문서 카드 | `DocumentOverview` |
| 능력 정보 | `DocumentCapabilities` / `ElementCapabilities` |
| 원본 단위 | `SourceUnit` |
| 영역 상태(채택·저하·실패·보류·사용자 확인·제외) | `RegionStatus`(`accepted`·`degraded`·`failed`·`deferred`·`user_verified`·`excluded`) |
| 원천 계층 | `SourceLayer` |
| 표 등급 T0–T4 | `TableExtension.table_complexity` 0–4 |
| 텍스트 등급 X0–X3 | `text_complexity` 0–3 |
| 그림 등급 F0–F4 | `FigureClass` |
| 근거 종류 | `EvidenceKind` |
| 처리 이력 | `ProcessingAttempt` |
| 후보 형태 | `Candidate` |
| 유형 묶음 | `TypeBundle` |
| 덧씌움 | `Override` |
| 처리 경로 `R_native`·`R_convert`·`R_pdf_tags`·`R_container`·`R_layout`·`R_table_geom`·`R_table_vlm`·`R_ocr_hi`·`R_chart_native`·`R_chart_vlm`·`R_diagram_native`·`R_diagram_geom`·`R_diagram_vlm`·`R_graph`·`R_form`·`R_math`·`R_meta`·`R_describe`·`R_dataset`·`R_exclude`·`R_review` | `native_extraction`·`format_conversion`·`pdf_tag_extraction`·`container_extraction`·`layout_analysis`·`table_geometry`·`table_vlm`·`high_res_ocr`·`chart_native`·`chart_vlm`·`diagram_native`·`diagram_geometry`·`diagram_vlm`·`semantic_relation_extraction`·`form_extraction`·`formula_extraction`·`metadata_only`·`image_description`·`dataset_load`·`exclusion`·`manual_review` |
| 관계 층 L0·L3 | `layer`: `structural`·`semantic` |
| 표 데이터셋(원본 셀 층·해석한 행 층) / 데이터셋 카탈로그 | `cells`·`records` 층(`DatasetFile.layer`) / `TableDataset`, `TableDatasetStore` |
| 구조화 질의 / 질의 결과 / 계보 | `TableQuery` / `TableQueryResult` / `Lineage` |
| 1차 게시 / 2차 정밀 처리 | `ProcessingPhase.basic_published` / `refining` |
| 게시 목록 | `PublicationManifest` |
| 읽기 스냅샷 | `ReadSnapshot` |
| 세대 간 대응 | `ElementLineage` |
| 재처리 요청 창구 | `ReprocessRequest` 접수(`ingestion.scheduler`) |
| 검색 단위 | `Representation` |
| 요청 계약 | `RunRequest` |
| 목표 / 목표 판정 | `Goal` / `GoalVerdict` |
| 근거 요구 | `EvidenceRequirement` |
| 확인 방법 | `Check` / `CheckType` |
| 근거 장부 | `EvidenceLedger` |
| 세 완전성(대상 범위·원본 처리·실행) | `RequirementCoverage`(`scope`·`source_processing`·`execution`) |
| 확정·부분·불명 | `Completeness.state`: `complete`·`partial`·`unknown` |
| 실행 한도 | `ExecutionLimits` |
| 작업 지문 | `Action.fingerprint` |
| 실행 종료 사유 | `StopReason` |
| 답변 상태(답변 완료·부분·찾지 못함·모호·충돌·범위 밖·확인 불가) | `AnswerStatus`(`answered`·`partial`·`not_found`·`ambiguous`·`conflicting`·`out_of_scope`·`indeterminate`) |
| 주장 상태(뒷받침됨·뒷받침되지 않음·충돌·검증 불가·미검사) | `ClaimSupport`(`supported`·`unsupported`·`conflicting`·`unverifiable`·`unchecked`) |
| 허용 범위 | `AccessScope` |
| 외부 전송 정책 | `DataPolicy.external_transfer` |
| 접근 가능 범위 / 접근 판정 | `can_access`, `AccessFilter` (4.9) |
| 관리 경로 | 4.9 관리 경로 판정 |
| 역할(Admin·팀장·User) / 권한 | `Role`(`admin`·`manager`·`user`) / `Permission` |
| 요청자 / 문서 소유자 / 승인자 / 수정자 / 시스템 행위자 | `RequestContext.actor` / `Document.owner` / `SecurityDecision.decided_by` / `Override.created_by`·`DocumentChangeEvent.requested_by` / `Actor.actor_type = system` |
| 보안 분류(일반·보안·미확정) | `SecurityClassification`(`general`·`sensitive`·`undetermined`) |
| 보안 판별 / 판별 실행 상태 | `SecurityAssessment` / `execution_status`, `DocumentSecurityState.assessment_state` |
| 승인 상태(불필요·대기·승인·거부) | `ApprovalState`(`not_required`·`pending`·`approved`·`rejected`, 판정 전 `not_evaluated`) |
| 승인·거부 결정 | `SecurityDecision` |
| 일반 문서 태그 / 접근 태그 | `Document.tags` / `Document.access_tags` |
| 수집 중단·일시 중단·재개·재시도 | `DocumentControlAction`(`cancel`·`pause`·`resume`·`retry`) |
| 검색 중단 | `POST /v1/runs/{run_id}/cancel`, `StopReason.cancelled` |
| 확인 필요 사항 | `Answer.clarifications`, `Clarification` |
| 공급자 연결 / 등록 모델 / 모델 유형 | `ModelProvider` / `RegisteredModel` / `ModelType` |
| 작업 유형별 기본 모델 | `TaskModelDefault`, `TaskType` |
| 처리 이력의 사용 모델 | `ModelUsage`, `ModelRef` |
