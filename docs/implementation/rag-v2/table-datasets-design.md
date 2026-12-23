# 문서 표 데이터셋 재설계 (DuckDB + Parquet)

상태: v0.2 (독립 검토 반영) · 브랜치 `feat/document-datasets` · 기준 커밋 `ae91e6d`
관련: 구조 방안(01)·계약 정의(02, `docs/rag-implementation-plan` 브랜치 `reports/`), [진행 기록](progress.md)
변경 이력: v0.1 초안 → v0.2 독립 검토 반영(실행 격리, 허용 목록 검증, 오류 마스킹, 기준 단위 뷰, 계보 재정의, 실패 경로, 소비자·계약 목록 보완). 검토 항목 대응은 §16.

## 0. 목적과 범위

모든 문서 형식에서 표로 인식된 요소를 하나의 **표 데이터셋**으로 바꿔 저장하고, LLM이 만든 SQL로 질의·분석한다. 저장소 교체가 아니라, 형식마다 다르게 처리되던 표를 공통 중간 표현으로 모으고 구조 해석·프로파일·값 연결·질의·검증·근거 추적을 한 경로로 재설계한다.

| 결정 | 내용 |
|---|---|
| 표 데이터 | Parquet 파일(객체 저장소, 불변)에 저장하고 DuckDB로 질의한다. |
| 메타데이터 | 문서·세대·요소와의 연결, 열 정보, 상태, 파일 목록은 PostgreSQL `dataset` 스키마에 둔다. |
| 질의 | LLM이 SQL을 쓰고, 코드가 허용 목록으로 검증한 뒤 **격리된 하위 프로세스의 잠긴 인메모리 DuckDB**에서 실행한다. MCP는 쓰지 않는다. |
| 형식 | XLSX, DOCX, PPTX, HWP, HWPX, PDF(레이아웃 파서), Markdown 표를 같은 경로로 처리한다. |
| 기존 데이터 | 이전하지 않는다. 기존 데이터셋 코드(JSONB 행 저장, QueryPlan DSL)는 제거하고 재작성한다. |
| 유지하는 정책 | 보안 판별(업로드 판별 범위, 제공 전 판별, 승인), 접근 판정, 스냅샷 기준 읽기, 세대·게시 수명주기, 펜싱, 구조 질의 결과의 모델 지지 판정(R05-1), 보존 정책(4.6). |

범위 밖: CSV/TSV·HTML 문서 형식 추가(별도 작업), 데이터셋 간 조인 미리보기 UI, 열 의미 확정 화면, 열 단위 공개 규칙(k-익명성), 객체 저장소의 S3 전환(확장 지점만), 키셋 커서(§7.6).

## 1. 현재 구조의 문제

| # | 문제 | 근거 |
|---|---|---|
| P1 | XLSX만 데이터셋이 된다. 다른 형식의 표는 HTML 문자열로만 남고 셀 타입이 없다. | `extract.py:184`, `datasets.py:328-335`, `datasets.py:66-69` |
| P2 | 형식별 손실: DOCX 병합 소실, PPTX·HWP 머리글 없음, 중첩 표 처리 불일치, 쪽 넘김 표 미병합, Markdown 표 미인식, 블록 변환이 표 구조 정보를 버림 | `parser_output.py:92-116`, 표 인식 분석 |
| P3 | 데이터셋 계약이 시트를 전제한다(`source_row` 시트 행, `source_column` A–XFD). | `contract/model.py:353-389`, `coordinates.py:17-38` |
| P4 | 행마다 JSONB, 값 색인 없음. 11만 행 질의 6~12초. | `0005_model.sql:121-131`, `query_sql.py` |
| P5 | 질의 표현력 부족(AND 필터, 단일 group_by, OR/IN·중복 제외 개수·조인 없음), DSL 계약 위반 반복 | `contract/query.py:92-115` |
| P6 | 질의 계획 전에 값을 연결하지 않는다. | `represent.py:16-18`, `assist.py:65-83` |
| P7 | 데이터셋 전체 행을 파이썬으로 읽는 경로(정확 일치, 범위 없는 인용 재확인) | `search/service.py:667-687`, `agent/service.py:283-297` |
| P8 | 게시가 데이터셋 준비를 직접 검증하지 않는다. 실패한 시도의 데이터셋이 정리되지 않는다. | `publication/postgres.py:289-301`, `extract.py:14-15` |
| P9 | 계약·코드 불일치(DatasetId 형식, hidden_rows 좌표, 수식 캐시값, plan_hash) | 계약 분석 |

## 2. 전체 구조

```
[형식별 표 추출기] ─TableGrid─▶ [구조 해석] ─TableStructure─▶ [값 해석·프로파일(1차 통과)] ─▶ [Parquet 빌더(2차 통과)]
   XLSX·DOCX·PPTX·HWP(X)·                                                                   │ cells / records 층
   레이아웃 파서·Markdown                                                                     ▼
                                                                    객체 저장소 + PostgreSQL dataset.* 카탈로그
질문 ─▶ 카드 검색 ─▶ 값 연결 ─▶ [제공 전 판별] ─▶ SQL 생성(LLM) ─▶ 허용 목록 검증 ─▶ 질의 하위 프로세스(잠긴 DuckDB)
                                                                                         └▶ 결과·계보 ─▶ 제공 전 판별 ─▶ 모델 판정·답변
```

| 모듈 | 책임 | 의존 |
|---|---|---|
| `indexer.tables` | `TableGrid`, HTML→Grid, 구조 해석, 숫자·결측 문법, 레코드 변환, 프로파일(순수 함수) | contract |
| `indexer.datasets` | Parquet 빌더, 카탈로그 서비스, SQL 검증기, 질의 하위 프로세스 풀·실행기, 값 연결, 계보, 카드 | contract, tables, store, duckdb, pyarrow |
| `indexer.store.datasets` | PostgreSQL 카탈로그 저장소(마이그레이션 0010), 메모리 구현 | contract, store.base |

의존 허용 목록 변경: `ingestion → tables, datasets`, `tools → datasets`, `search → datasets`, `agent → datasets`. `element_types`는 저장소·파서를 import하지 않는다(표 요소 생성은 `TableGrid`를 인자로 받는다).

## 3. 공통 중간 표현 `TableGrid`

형식별 추출기는 HTML과 함께 `TableGrid`를 내보낸다. `parser_output.Block`에 `table: TableGrid | None` 필드를 정식으로 둔다(비공개 필드 탈락 문제 해결). 큰 표는 셀 객체 대신 열 단위 배열로 담는다(§3.3).

```python
@dataclass(frozen=True, kw_only=True)
class GridCell:
    row: int; col: int                    # 0부터, 병합 셀은 왼쪽 위 기준
    row_span: int = 1; col_span: int = 1
    text: str                             # 표시 문자열
    raw: str | None = None                # 원본 저장값
    typed: TypedHint | None = None        # 원본이 타입을 줄 때만(XLSX 숫자·날짜·불리언·수식 캐시)
    header: bool | None = None            # 원본 머리글 표시(th, tblHeader, tc@header, firstRow, Excel 표 머리글)
    hidden: bool = False                  # 숨김 행·열
    source: CellSource                    # {sheet, a1} | {page, bbox?} | {block, tr, tc} | {slide, r, c} | {section, ...}
    quality: QualityStatus = "accepted"   # 파서 셀은 degraded(계약 2.5.2)
    note: str | None = None               # 병합 안 숨은 값, 수식 원문 등

@dataclass(frozen=True, kw_only=True)
class TableGrid:
    rows: int; cols: int
    cells: tuple[GridCell, ...]
    origin: Literal["source", "parser"]
    route: RouteId; provider: str | None
    caption: str | None
    location: SourceLocation
    fragments: tuple[GridFragment, ...]   # 쪽 넘김 병합 시 조각별 (쪽, 격자 행 구간, bbox)
    signals: GridSignals                  # Excel 표 등록, 합계 선언, 스타일 띠, 단위 주석 등
```

### 3.1 형식별 생산 규칙

| 형식 | 생산 | 함께 고칠 점 |
|---|---|---|
| XLSX 직접 추출 | 셀 레코드에서(타입·표시·수식 상태·숨김 행·열) | 숨김 열 반영, `_xlsx_region` 대체 |
| XLSX 대형 시트 | 스트리밍 표(`StreamedTable`: 머리글 + 행 이터레이터, §3.3) | 현행 `WorkbookStream` 재사용 |
| DOCX | `w:tc`의 `gridSpan`·`vMerge`로 병합 계산(값 반복 금지), `gridBefore/After` 반영, `tblHeader` 머리글, 중첩 표는 별도 표 + 부모 셀 연결 | 병합·정렬·중첩 |
| PPTX | 병합 기준 셀(현행), 표 `firstRow` 플래그를 머리글 표시로 | 머리글 |
| HWPX | `cellAddr`/`cellSpan`(현행), `tc@header`, 캡션 읽기, 중첩 표 분리 | 캡션·중첩 |
| HWP | `TableCell`(현행), 캡션(현행) | – |
| 레이아웃 파서 | `html_content.grid_cells` 일반화: HTML → `TableGrid`(쪽·bbox, `quality=degraded`) | – |
| Markdown | 파이프 표(머리글 구분선 필수) | 표 미인식 |

### 3.2 크기
현재처럼 한도를 넘는 표를 텍스트로 떨어뜨리거나 문서 전체를 실패시키지 않는다. 문서 실패는 원본을 읽을 수 없을 때로 한정하고, 표 하나의 실패는 §8.3의 대체 경로를 따른다.

### 3.3 큰 표
셀 수가 200,000을 넘는 비XLSX 표는 `GridCell` 객체 대신 열 단위 배열(`ColumnarGrid`: 열마다 text/raw/typed 배열)로 만든다. XLSX 대형 시트는 스트리밍으로 두 번 읽는다(1차 프로파일, 2차 쓰기). 표 하나의 셀 수 상한은 50,000,000으로 두고 넘으면 그 표를 실패 처리한다(§8.3).

## 4. 구조 해석 `TableStructure`

`indexer.tables.structure`가 결정론적으로 계산한다(모델 호출 없음).

| 항목 | 규칙 |
|---|---|
| 머리글 띠 | 원본 머리글 표시가 있으면 그대로(`source`). 없으면 ① 위에서부터 글자 행이 이어지다 아래 행부터 타입 패턴이 바뀌는 신호(최대 5행, 아래에서 타입이 있는 열마다 머리글 행에 글자가 있어야 함 — 숫자가 비어 있는 첫 데이터 행을 머리글로 오인하지 않음), ② 모든 열이 글자인 표는 "첫 행이 비어 있지 않고 열마다 값이 고유하며 아래 행에서 반복되지 않으면 머리글" 규칙(`inferred`). 실패하면 머리글 없음(열 이름 `c1..cn`, `none`). 다단 머리글은 현행 `xlsx_structure.header_layout` 규칙을 일반화해 쓴다. |
| 행 머리 열 | 왼쪽 글자 열 + 오른쪽 숫자 열 패턴, `th scope=row` |
| 모양 | `records` / `cross_tab` / `key_value` / `irregular` |
| 합계 행·열 | Excel 표 합계 선언(`source`). 라벨 패턴(합계·총계·계·소계·total·subtotal) + 산술 검증 → `total`. 소계는 바로 위 소계 사이 구간 합계로 검증하고, 합계는 소계들의 합 또는 데이터 행 합으로 검증한다. 라벨만 맞으면 `uncertain_total`. 교차표는 합계 **열**도 같은 규칙으로 판정한다. |
| 쪽 넘김 병합 | 기존 `CONTINUES` 관계가 있고 ① 머리글이 반복되면 머리글 서명 일치, ② 머리글이 반복되지 않으면 열 수와 열 타입 서명 일치. 반복 머리글 행은 제거하고 `fragments`와 연결 신뢰도를 남긴다. |
| 단위 | 범위가 좁은 것이 이긴다(계약 1.6): 셀 접미사(`1,200원`) > 열 머리글(`(천원)`) > 행 머리 > 캡션·주석(`단위: 천원`) > 문서. 단위 사전은 현행 `UNITS`를 확장한다. |
| 신뢰 상태 | `structure_state`: `source`(원본이 머리글을 표시하거나 선언) / `inferred`(머리글 추론, 또는 머리글 없이 열 이름 `열1..열n`) / `unresolved`(irregular, 데이터 행 없음 — records 층 없이 cells 층만) |
| 제목 행 | 첫 내용 행이 표 너비의 병합 셀 하나이거나 첫 칸만 글자이고 나머지가 비면 제목(캡션이 없으면 캡션으로) |
| 기간 머리글 | 첫 행이 연도·월·분기 같은 기간이고 그 아래가 숫자이면 머리글(`지역 | 2019 | 2020`) |
| 키-값 | 두 열, 왼쪽이 고유한 글자, 오른쪽 값의 종류가 여럿이면 `key_value` |

## 5. 값 해석 (숫자·결측 문법)

XLSX가 아닌 표의 값은 문자열이다. `indexer.tables.values`가 정한다.

| 항목 | 규칙 |
|---|---|
| 결측 토큰 | 빈 문자열, `-`, `–`, `—`, `N/A`, `n/a`, `NA`, `해당없음`, `해당 없음`, `없음`, `*`, `.` → 값 없음(`value_type=empty`, cells 층에 원문 보존) |
| 숫자 문법 | 공백·전각 숫자 정규화(NFKC) → 천 단위 쉼표(`1,234`) → 음수 표기(`-1`, `−1`, `(1,234)`, `△1`, `▲`는 증가 표기라 음수 아님) → 소수점 → 퍼센트 접미사(`%`, `％`) → 통화 기호(`₩`, `$`, `원` 접미사) → 알려진 단위 접미사(`명`, `건`, `천원` 등) |
| 각주 | 숫자 뒤 `*`, `†`, `1)`, `주1)` 등은 떼고 cells 층 `note`에 남긴다. |
| 혼합 판정 | 결측을 뺀 값 중 95% 이상이 숫자로 해석되면 숫자 열. 해석되지 않은 값은 records에서 `NULL`, cells 층에 원문, 열 메타 `unparsed_count`. 95% 미만이면 `VARCHAR` 열. |
| 날짜 | XLSX 날짜 일련번호(현행 `decode_raw`), 글자 날짜는 `YYYY-MM-DD`, `YYYY.MM.DD`, `YYYY년 M월 D일` 형식만 |
| scale | XLSX 숫자는 Excel의 15 유효숫자 기준으로 십진화해 열의 최대 소수 자릿수를 정한다(`0.30000000000000004` → `0.3`). 글자 숫자는 적힌 자릿수. 소수 자릿수가 18을 넘거나 정수부가 20자리를 넘으면 그 열은 `VARCHAR` + 메타 `overflow`. |

## 6. 데이터셋 모델과 저장

### 6.1 두 층

| 층 | 내용 | 용도 |
|---|---|---|
| **cells** | 원본 셀 1개 = 1행: `r, c, row_span, col_span, text, raw, value_type, num DECIMAL, dt TIMESTAMP, flag BOOLEAN, unit, scale, unit_state, formula_state, header, hidden, quality, src(JSON), note, fragment` | 원본 재현, 근거 표시, 정확 일치 검색, `read` 범위 보기 |
| **records** | 해석된 행: `_row`(내부, 0부터), `_src_rows`(원본 격자 행 목록), `_kind`(data/total/uncertain_total), `_hidden`, `_quality`(행의 최저 셀 품질), 의미 열 `c0..cn`(물리 이름) | SQL |

- records 층은 `structure_state ≠ unresolved`일 때 만든다. `unresolved` 표도 cells 층으로 질의할 수 있다.
- **긴 형식**(교차표): `_row, 행 머리 열들, 열 머리 열들, value, unit, scale, unit_state, _col_kind(data/total/uncertain_total), _kind, _src_cell(r,c), _quality`. 열마다 단위가 다른 교차표를 한 열로 표현한다.
- `key_value`: `(key, value, _src_cell)`.
- Parquet 물리 열 이름은 `c0..cn`(대소문자·중복 문제 회피). 표시 이름은 카탈로그에 두고 뷰에서 별칭을 붙인다(§7.2). 표시 이름 중복 판정은 NFC + casefold, 중복 시 `#2` 접미사.

### 6.2 값과 정밀도

| 원본 | records 타입 | 규칙 |
|---|---|---|
| 정수·소수 | `DECIMAL(38, s)` | §5 scale. 부동소수 금지 |
| 퍼센트 | `DECIMAL` 비율 | 계약 1.6 |
| 날짜·시각·시간 | `DATE` / `TIMESTAMP` / `TIME` | |
| 기간 | `DECIMAL` 초 | 현행 duration 규칙 |
| 통화 | `DECIMAL` + 열 메타 통화 단위 | |
| 불리언 | `BOOLEAN` | |
| 글자·혼합·overflow | `VARCHAR` | 원문 |
| 빈 값·오류 | `NULL` + cells `value_type`(empty/error/unparsed) | |
| 단위 | 저장값은 적힌 그대로(계약 1.6: scale을 미리 곱하지 않음), 열 메타에 `unit, scale, unit_state` | 뷰가 기준 단위로 노출(§7.2) |
| 수식 | 캐시 결과를 값으로, `formula_state=cached`. 캐시 없음은 `NULL` + `not_calculated` | §9.4 |

### 6.3 PostgreSQL 카탈로그 (`dataset` 스키마, 마이그레이션 0010)

```
dataset.datasets  (dataset_id PK, document_id, generation, element_id, status preparing|ready|failed,
                   failure jsonb, shape, structure_state, row_count, column_count, rules_version,
                   content_hash, source_location jsonb, fragments jsonb, signals jsonb, created_at, ready_at)
                   FK (document_id, generation) → model.generations; UNIQUE (document_id, generation, element_id)
dataset.files     (dataset_id, layer cells|records, object_key, sha256, bytes, rows, verified_at)  PK (dataset_id, layer)
dataset.columns   (dataset_id, ordinal, physical_name, name, header_path jsonb, src_cols jsonb, sql_type, value_type,
                   role, unit, scale, unit_state, unit_source jsonb, percent, is_identifier, null_count,
                   unparsed_count, distinct_count, min_value, max_value, top_values jsonb, overflow, description)
                   PK (dataset_id, ordinal)
dataset.generations (document_id, generation, table_count, dataset_count, verified_at)  PK (document_id, generation)
```

- `dataset_id` = `ds_` + `canonical_hash(document_id, generation, element_id)` 앞 32자. 같은 세대 안에서 결정론적(같은 세대 안 재기록이 같은 ID). 계약 1.1 변경.
- `content_hash`: 논리 내용 해시(열 스키마 + 행을 정해진 순서로 정규 직렬화한 해시). 멱등·충돌 판정 기준. 파일 `sha256`은 무결성 확인용이다(pyarrow 버전이 바뀌면 바이트가 달라질 수 있음).
- 값 목록 테이블은 두지 않는다. 값 연결은 질의 프로세스에서 DuckDB로 한다(§7.4). `top_values`(열당 최대 20개)는 카드용이다.
- 기존 `model.datasets / dataset_batches / dataset_rows`는 0010에서 삭제한다.

### 6.4 쓰기 절차

추출 작업의 세대 임대 안에서, 표마다:

1. 구조 해석 → 1차 통과(값 해석·프로파일: 열 타입, 최대 scale, 혼합·overflow, 통계, 대표값) → 열 정의 확정.
2. 2차 통과로 임시 디렉터리에 Parquet를 쓴다(pyarrow, 행 그룹 128k, ZSTD, `created_by` 고정 문자열). 쓰면서 `content_hash`를 누적한다.
3. 객체 저장소에 `documents/<doc>/datasets/<generation>/<dataset_id>/<layer>.parquet`로 올린다. 키가 이미 있으면 같은 `content_hash`일 때 no-op이다.
4. 작업자 쪽에서 파일 검증(존재, 바이트 수, Parquet 푸터의 행 수)을 한다.
5. 한 트랜잭션에서 펜싱 검증(`_preparing`) 후 `datasets`·`files`(`verified_at`)·`columns`를 기록하고 `status=ready`. 같은 `content_hash` 재기록은 no-op, 다른 내용은 `DATASET_CONFLICT`.
6. 모든 표를 처리한 뒤 `dataset.generations`(표 요소 수, `ready`+`failed` 수, `verified_at`)를 같은 펜싱으로 기록한다.
7. 업로드 후 문서가 삭제됐으면 객체를 지우고 작업을 멈춘다(현행 규칙).

장애 창: 3과 5 사이에 죽으면 카탈로그에 없는 객체가 남는다. 정리 작업은 카탈로그가 아니라 **객체 접두어 나열**로 찾는다(§10.4). 세대 간 중복 제거는 하지 않는다(재시도는 새 세대).

### 6.5 요소와의 연결

- 모든 표 요소: `TableExtension.representation = "dataset"`, `dataset_id`.
- **작은 표**(≤ 200행이고 ≤ 5,000셀): 요소에 전체 셀(`cells`)을 둔다(이중 표현). `read`·요소 보기·인용 재확인이 Parquet 없이 동작한다. **큰 표**: 머리글 셀만. 계약 2.5.2의 "dataset이면 cells는 머리글만"을 이 규칙으로 바꾼다.
- `Element.text`: 작은 표는 현행 행 직렬화, 큰 표는 요약(캡션, 모양, 행·열 수, 열 구성).
- 검색 표현: `table_summary`, `dataset_schema`(열 이름·타입·단위·역할). 작은 표는 `table_row`도 만든다(서술형 질문의 의미 검색 유지). 대표값은 판별 전이므로 검색 표현에 넣지 않는다.
- 데이터셋 생성이 실패한 표: `representation="grid"`(작은 표) 또는 텍스트 요소, 능력 `LIMITED`(§8.3).

## 7. 질의

### 7.1 실행 격리

질의는 **전용 하위 프로세스**에서 실행한다(`datasets.QueryPool`, `multiprocessing` spawn, 프로세스당 질의 1건 후 재사용 상한 50건).

| 경계 | 설계 |
|---|---|
| 데이터 적재 | 부모가 허용한 Parquet 파일만 자식이 pyarrow로 읽어 DuckDB 인메모리 테이블로 등록한다. SQL은 파일 경로를 볼 수 없다. |
| 세션 잠금 | 등록 후 `enable_external_access=false`(허용 경로 없음), `autoinstall/autoload_known_extensions=false`, `threads=1`(결정성), `memory_limit`, `lock_configuration=true` |
| 자원 | DuckDB `memory_limit`(기본 1GB) + 자식 안의 감시 스레드가 프로세스 최대 RSS(기본 3GB)를 넘으면 질의를 중단하고 그 프로세스를 은퇴시키며, 함수 호출 하나 안에서 커지는 경우를 위해 부모도 0.2초마다 자식의 RSS를 읽어 넘으면 죽인다(`QUERY_LIMIT`)(`RLIMIT_AS`는 DuckDB 할당기가 예약하는 주소 공간 때문에 쓰지 않는다). 자식 타이머가 기한에 `interrupt()`하고, 부모는 기한 + 3초에도 답이 없으면 자식을 죽인다. 결과는 Arrow 배치로 받으며 행(기본 100)·바이트(기본 4MB)·셀 길이(기본 10,000자) 상한 |
| 장애 | 자식 크래시·OOM은 `QUERY_LIMIT`, 시간 초과는 `QUERY_TIMEOUT`. API·작업자 프로세스는 영향 없음 |
| 동시성 | 프로세스 풀 크기(기본 2, 설정) |

검증(§7.3)이 1차 방어이며 질의 프로세스도 뷰 이름만 허용해 다시 검증한다. 세션 잠금은 파일 읽기·확장 설치를 막는 보조 방어이며, 데이터 파일 경로 자체가 SQL 세션에 없어서 쓰기·덮어쓰기 경로가 없다.

### 7.2 질의 입력과 뷰

`query` 도구 입력:
```json
{"tables": [{"alias": "t1", "element_ref": {...}}], "sql": "SELECT ...", "interpretation": "가정 포함 해석문"}
```
- `tables`에 적힌 표만 접근 판정(스냅샷 가시성, `can_access`) 후 적재한다. 별칭은 `^[a-z][a-z0-9_]{0,30}$`.
- 별칭마다 만드는 이름:

| 이름 | 내용 |
|---|---|
| `t1` | 기본 데이터 뷰: `_kind='data'`와 `uncertain_total` 행, 숨김 행 포함(`_hidden` 열 노출, 계약 6.5 기본 `include_hidden_rows=true`). 숫자 열은 **기준 단위**로 노출(`unit_state=confirmed`이면 `value*scale`, 그 밖은 적힌 그대로). 열 이름은 표시 이름(큰따옴표 식별자). `_row`는 **원본 격자 행 번호**로 노출한다(`ORDER BY _row` = 표 순서, 계보의 근거). 교차표(긴 형식)는 검증된 합계 열도 뺀다. |
| `t1__all` | 합계 행 포함 전체(`_kind` 노출) |
| `t1__cells` | cells 층(`_row, col, text, value_type, num, dt, unit, header, hidden, norm`). `norm`은 NFKC·소문자·글자와 숫자만 남긴 검색 키로, 정확 일치의 후보를 고르는 데 쓴다(후보는 기존 일치 규칙으로 확정). |
| `t__cell_layout` | 시스템 조회 전용(모델 SQL에는 없음): cells 층의 `_row, col, row_span, col_span, text, raw, header`. 개요와 보안 판별이 큰 표의 머리줄과 앞 행을 표 구조로 읽는 데 쓴다(`QueryService.read_cells`, #51) |

- 카드(§7.4)에 각 열의 기준 단위, 역할, 결측·해석 실패 수를 적는다.

### 7.3 SQL 검증 (허용 목록)

1. `extract_statements`로 문장이 정확히 1개이고 `SELECT`인지 확인한다.
2. `json_serialize_sql`로 AST를 얻는다(오류 응답이면 `SQL_INVALID`).
3. AST 전체를 깊이 우선 순회하며 허용 목록으로 검사한다. 모르는 노드 타입은 거부한다.

| 대상 | 허용 |
|---|---|
| 쿼리 노드 | `SELECT_NODE`, `SET_OPERATION_NODE`(UNION/INTERSECT/EXCEPT), CTE(비재귀만). `SUMMARIZE`·`DESCRIBE`·`SHOW`·`FROM '<파일>'`·동적 PIVOT 거부, `IN` 목록 있는 PIVOT/UNPIVOT 허용 |
| 테이블 참조 | `BASE_TABLE` 중 세션 이름(`t1`, `t1__all`, `t1__cells`)과 CTE 이름, 스키마 한정 없음. `TABLE_FUNCTION`은 `unnest`만, `SUBQUERY`, `JOIN` 허용 |
| 함수 | `duckdb_functions()`에서 고른 고정 허용 목록(산술, 문자열, 날짜, 집계, 윈도, 조건, `jaro_winkler_similarity` 등 유사도). `query`, `query_table`, `read_*`, `glob`, `error`, `getvariable`, `current_setting`, `getenv`, `repeat`, `range`, `generate_series`, `duckdb_*`, `pragma_*`, `parquet_*` 등은 목록에 없다 |
| 그 밖 | `USING SAMPLE`·`TABLESAMPLE`·`AT` 절·매개변수(`?`, `$x`)·재귀 CTE 거부, `QUALIFY` 허용, SQL 길이 ≤ 20,000자. 바깥 질의가 GROUP BY 없는 집계(한 행)가 아니면 `ORDER BY` 필수(`GROUP BY`, `DISTINCT`, `LIMIT 1`도 순서가 정해지지 않으므로 포함) |

DuckDB 버전을 고정하고(`duckdb==` 고정), 허용 목록과 거부 사례를 회귀 테스트로 묶는다.

### 7.4 카드·값 연결·SQL 생성

1. **카드 검색**: 하이브리드 검색으로 후보 표를 찾는다.
2. **값 연결**: 질문의 어절·n-gram을 후보 표의 글자 열 값과 대조한다. 질의 하위 프로세스에서 DuckDB로 `contains`·정규화 일치·`jaro_winkler_similarity`를 실행한다(열당 상위 5개).
3. **제공 전 판별**: 카드(머리글, 대표값, 최솟값·최댓값)와 값 연결 후보는 원문 값이므로 `table_value` 항목으로 만들어 `ensure_assessed`를 거친 뒤 모델에 준다. 통과하지 못한 값은 빼고 "값 숨김"으로 표시한다.
4. **SQL 생성**: LLM 1회, 입력은 카드·값 연결·질문·SQL 방언 규칙(나눗셈과 평균은 `round(x, n)`이나 `CAST(... AS DECIMAL(38,n))`, 행 반환 시 `ORDER BY`, 합계 행은 기본 뷰에 없음). 출력 `{tables, sql, interpretation}`.
5. **교정**: 검증·실행 오류와 확정 불가 경고(§9.3)를 사유와 함께 돌려줘 최대 2회 다시 쓴다(현행 교정 라운드 재사용). 오류 메시지는 §8.1처럼 마스킹한다.

### 7.5 결과

```python
class TableQueryResult(ContractModel):
    query_hash: str              # canonical_hash(정규화 AST, 사용 데이터셋 content_hash들)
    sql: str                     # 실행한 SQL(검증 통과 원문)
    tables: list[TableUse]       # alias, element_ref, dataset_id, content_hash, 사용 열(물리 이름)
    columns: list[ResultColumn]  # 이름, SQL 타입, approximate(DOUBLE 결과), 단순 열 참조면 원천 열·기준 단위
    rows: list[list[TypedValue]] # ≤ limit
    row_count: int; truncated: bool; exhaustive: bool
    lineage: Lineage
    warnings: list[str]
```

- 정규화: `json_serialize_sql` AST에서 위치 정보를 지운 정규 JSON. `query_hash`가 계약의 `query_plan_hash` 자리에 들어간다(`EvidenceRef` 필드 이름 유지).
- DOUBLE 결과 열은 `approximate=true`. `threads=1`이므로 같은 입력은 같은 결과다.
- 기준 단위 뷰이므로 결과 단위는 계보에 의존하지 않는다: 단순 열 참조나 단위가 같은 열의 집계는 그 기준 단위, 그 밖은 `unit_state=unconfirmed`로 표시하고 카드의 단위 설명을 해석문에 쓰게 한다.

### 7.6 행 반환과 전수 확인
- 한 행으로 보장되지 않는 질의는 `ORDER BY` 필수(§7.3), 결과가 상한을 넘으면 `truncated=true`, `exhaustive=false`. 이 결과는 전수 확인이 아니므로 확인 상태는 `exhausted`이고, 교정 사유로 "집계로 다시 쓰거나 범위를 좁힐 것"을 준다.
- 키셋 커서는 이번 범위에서 만들지 않는다(계약 6.1의 연속 조회는 데이터셋 질의에서 지원하지 않음으로 명시).

## 8. 계보와 좌표

### 8.1 오류 메시지 마스킹
DuckDB 오류는 오류 종류, 열 이름, 위치만 남기고 따옴표 리터럴·값을 `«값»`으로 바꾼다. 원문이 필요한 경우는 없다(교정에 필요한 것은 열과 연산). 로그에도 마스킹된 메시지만 남긴다.

### 8.2 계보
계보는 **실행하는 질의를 AST 재작성해 같은 실행에서** 계산한다.

| 질의 형태 | 계보 |
|---|---|
| 단일 표 뷰 하나에서 집계 없는 SELECT | 반환 행마다 `_row`를 숨은 열로 덧붙임 → 행 계보 |
| 단일 표 뷰 하나에서 GROUP BY 또는 집계(HAVING, 윈도 허용) | 그룹마다 `array_slice(list(_row ORDER BY _row), 1, 2000)`과 `count(*)`를 숨은 열로 덧붙임. 계보는 "이 결과를 계산하려고 읽은 행"이다(min/max도 그룹 전체) |
| 단일 표 뷰 하나에서 집계 없는 SELECT(윈도·QUALIFY·LIMIT 허용, DISTINCT 제외) | 행 계보 |
| 조인, CTE·서브쿼리(FROM), 집합 연산, DISTINCT, `COLUMNS(...)` | **표 수준 계보**: 사용한 표만 |

- 행 목록은 `_src_rows`를 거쳐 **원본 격자 행**으로 바꾸고 연속 구간으로 압축한다(구간 200개 상한, 넘으면 "범위 생략" 표시).
- 결과 셀이 단순 열 참조이고 행 계보가 한 행이면 원본 셀 좌표(cells 층 `src`)까지 준다.

### 8.3 좌표 규칙
- `ElementRange`(`cell_range`, `row_range`)는 항상 **원본 격자 좌표**(0부터, 머리글 포함)다. `_row`는 내부 값이며 밖으로 내보내지 않는다.
- `hidden_rows`, `uncertain_total_rows`도 격자 행 기준(계약 2.5.2 원래 의미 유지, P9 해결).
- 긴 형식의 근거는 `_src_cell`(r, c)로 격자 셀을 가리킨다.

## 9. 정확성 규칙

### 9.1 원본 보존
cells 층이 원본 셀을 손실 없이 보존한다. records 층 해석이 틀려도 원본을 재현할 수 있다.

### 9.2 결정론
같은 원본·같은 `rules_version`은 같은 `content_hash`를 만든다. 질의는 `threads=1`.

### 9.3 확정을 막는 경고 (`UNCONFIRMING_WARNINGS`)

| 경고 | 조건 |
|---|---|
| `filter_value_not_found` | 결과가 비었거나 **집계가 0행을 읽었고**(`count(*)`가 0 한 행인 경우 포함), `col = 'lit'`, `col IN (...)`, `col LIKE/ILIKE`, `contains(col, 'lit')`, `lower(col) = 'lit'` 형태의 리터럴이 해당 열 값에 없음. 결과에 `unmatched_values`(열, 값, 비슷한 저장값 최대 10개)를 담고 교정 사유가 된다 |
| `empty_result_unverified` | 결과가 비었고 위 형태로 판정할 수 없는 조건이 있음 |
| `unprocessed_cells_used` | 읽은 표 요소의 품질이 `unprocessed`(계약 1.5·6.5). 파서 셀(`_quality=degraded`)은 확정을 막지 않음 |
| `truncated` | 행 상한 초과(§7.6) |
| `mixed_units` | 단위가 다른 열을 한 식에서 더하거나 비교(AST로 판정 가능한 산술·집계만) |
| `ambiguous_total_rows` | `uncertain_total` 행이 결과에 포함됨 |
| `values_excluded` | 사용한 숫자 열에 `unparsed_count > 0`(해석 실패 값이 집계에서 빠짐) |

### 9.4 정보 경고 (확정을 막지 않음)
`unconfirmed_unit`(단위 미확인 숫자 결과, 2026-12-03 결정. 질의 결과에서는 정보 경고이고, 계산(`calculate`)에서는 기존대로 확정을 막는다), `structure_inferred`(추론된 구조의 표 사용), `formula_cached`(수식 캐시값 사용), `approximate`(DOUBLE 결과). 수식 캐시값은 Excel이 저장한 값이고 재계산 수단이 없으므로 값으로 쓴다 — **계약 1.6을 "캐시값은 값으로 쓰되 결과에 표시"로 바꾼다(§11, 사용자 확인 필요 C1)**.

## 10. 게시·버전·동시성·장애 복구

### 10.1 버전
데이터셋은 세대에 속한다. 재처리는 새 세대에 새 데이터셋을 만들고, 이전 세대는 활성 게시가 바뀔 때까지 읽힌다. 파일은 불변이다.

### 10.2 게시 준비 검증
`publish`의 `_check`는 카탈로그만 본다: 그 세대의 `dataset.generations.verified_at`이 있고 `dataset_count == table_count`(ready + failed). 파일 검증은 작업자 쪽(§6.4의 4단계)에서 끝낸다.

### 10.3 표 하나의 실패
값 범위 초과, 메모리, 구조 오류로 표 하나를 만들 수 없으면 `status=failed`, `failure={code, message}`. 요소는 §6.5의 대체 표현을 쓰고 문서 처리는 계속한다. 품질 경고에 `table_dataset_failed`를 남긴다.

### 10.4 정리
정리 작업(`cleanup_datasets`, ingest-worker가 유휴 시 1시간마다):
- 대상 세대: 봉인되지 않은(`preparing`) 채 버려진 추출 시도 — 문서에 더 새 세대가 발급됐고 생성 후 임대 시간의 2배가 지난 세대. 게시·스냅샷·인용이 참조할 수 없다. 카탈로그에 있는 세대와, 카탈로그에 행이 없어도 `documents/<doc>/datasets/<gen>/`에 파일이 남은 세대를 모두 찾는다.
- 카탈로그 행을 지우고 그 세대 접두어의 객체를 모두 지운다.
- 봉인된 이전 세대(활성 게시가 바뀐 뒤)는 계약 4.6 보존 규칙에 따라 남긴다. 스냅샷·인용 참조 판정이 생기면 정리 대상에 넣는다(후속).
- 정리된 파일을 오래된 인용이 요구하면 `EVIDENCE_NOT_FOUND`.
- 현재 질문 스냅샷이 만료되지 않는 문제(분석 결과 C)는 이 작업의 범위 밖이며, 그 결과 이전 세대가 더 오래 남는다(저장량 증가로 기록).

### 10.5 삭제
`delete_document`가 `documents/<id>/` 객체(Parquet 포함)를 지우고, 같은 작업에서 카탈로그 행을 지운다. 법적 보존이면 둘 다 유지(현행). 실행 기록의 SQL·결과 정리는 기존 4.6 절차를 따른다.

### 10.6 동시성
쓰기는 추출 작업자만, 세대 임대·펜싱으로 직렬화. 읽기는 질의 하위 프로세스가 불변 파일을 읽는다. 공유 DuckDB 파일이 없어 프로세스 간 잠금이 없다. 객체 저장소에 `local_path(key)` 확장점을 둔다(파일 시스템 구현은 경로, 원격 구현은 임시 파일 내려받기).

## 11. 보안·접근

| 항목 | 설계 |
|---|---|
| 접근 | `tables`의 각 `element_ref`를 스냅샷 가시성 + `can_access`로 판정한 뒤에만 적재한다. |
| 실행 | §7.1 격리 + §7.3 허용 목록 |
| 업로드 판별 | 데이터셋이 만들어질 격자의 셀(표시 문자열·저장값)을 50행 블록으로 판별한다(`ingestion.table_sources`, #61). 블록은 기록 대상이고, 모델은 행 하나를 판별 단위로 받는다: 그 행의 셀이 차지하는 열(병합 범위 포함) 위의 열 머리글 띠와, 앞 행에서 내려오는 병합 셀(행 머리글·병합 값)이 함께 간다(보안 판별 작업서 §12). 대형 스트리밍 표는 머리글 + 표본만 읽어 시트를 미확인으로 두고, 추출이 데이터셋을 쓰면서 모든 블록을 판별한다. 레이아웃 파서 표는 추출의 수집 단계 판별을 따른다. |
| 모델 입력 판별 | 카드·값 연결 값은 제공 전 판별 후 전달(§7.4). |
| 결과 판별 | 결과는 사용한 표에서 파생되므로 각 표의 `check_items`(수집 때 판별된 모든 행 블록과 캡션)로 확인하고, 결과 보기 자체를 판별 항목으로 만들지 않는다(#61, 2026-12-03 결정 대체). 저장 출력의 `tables[]`로 재노출 시 같은 항목을 쓴다. |
| 오류·로그 | 오류 메시지 마스킹(§8.1). 로그에는 SQL의 구조(표·열·함수 목록)만, 리터럴 없음 |
| 감사 | `runs.tool_results`에 SQL, 사용 표·`content_hash`, 결과, 계보, 소요 시간 |

## 12. 에이전트·도구 영향

| 위치 | 변경 |
|---|---|
| `agent/assist.py` | 질의 프롬프트를 SQL 생성으로 교체(카드·값 연결·방언 규칙), 제안 형식 `{tables, sql, interpretation}` |
| `agent/runtime.py` | `_column_names`·`parse_plan` 제거, 교정 사유에 SQL 오류·§9.3 경고, 구조 질의 확인 완료 조건(§7.6) |
| 판정 | **구조 질의 결과의 모델 지지 판정은 유지**한다(R05-1). 코드 확정(`_confirmed_result`)은 질의에서 제거하고(계산만 남김), 모델 판정 입력에 SQL과 해석문을 함께 준다. 답변 대조에서 SQL 조건의 리터럴(`conditions`)은 조건으로 묶이고 결과 값으로 쓰이지 않는다. |
| `agent/result_view.py`, `binding.py`, `answer.py`, `claims.py` | 결과 보기를 `TableQueryResult` 모양(열, 행, 계보)으로 바꾸고 숫자 대조는 결과 셀 기준 |
| `tools/query.py` | 재작성(입력 검증, 접근 판정, 풀 실행, 판별 항목, 재노출 재구성 `query_check_items`) |
| `tools/calculate.py` | 피연산자 `{query_result, row, column}`(결과 행 번호, 결과 열 이름; 열을 생략하면 유일한 숫자 열). 확정 단위 열이면 그 기준 단위를 갖는다 |
| `tools/read.py` | 데이터셋 표 view: 작은 표는 요소 셀, 큰 표는 cells 층에서 범위 제한 렌더링(최대 200행). scan의 값 조건: cells 층 DuckDB 검색 |
| `tools/search.py`, `search/service.py` | 정확 일치: 표마다 cells 층 `norm`에서 후보를 고르고(질의 프로세스 재사용) 기존 일치 규칙으로 확정. 후보가 상한(5,000)을 넘거나 질의가 실패하면 그 표는 확인하지 못한 범위(gap)로 남긴다 |
| `tools/relations.py`, `apps/api/routes/documents.py` | `element_check_items`: 작은 표는 요소 셀, 큰 표는 머리글 셀 |
| `tools/executor.py` | 재개 시 결과 재구성을 새 결과 모양으로 |
| `agent/service.py` | 재노출: 질의 결과는 저장 출력의 `tables[]`로 판별 항목 재구성. 범위 없는 데이터셋 인용은 머리글·요약만 판별(전체 행 읽기 제거) |
| `element_types/table.py`, `represent.py` | 능력: 데이터셋 표는 `aggregate/filter/sort/enumerate/exact_lookup` 가능, `structure_state=inferred`면 `LIMITED(structure_inferred)`, 실패 표는 `LIMITED`. 표현 규칙 §6.5 |
| `workers/publish.py`, `publication` | `components.datasets` 유지, 검증은 §10.2 |

## 13. 계약 변경 (02·01 반영 대상)

| 문서·절 | 변경 |
|---|---|
| 01 §5 표·데이터셋 | "표·데이터셋은 PostgreSQL" → "표 데이터는 Parquet, 메타데이터는 PostgreSQL". "LLM이 SQL을 직접 쓰지 않음" → "LLM SQL을 허용 목록 검증·격리 실행". "비정형 대용량 표는 데이터셋으로 강제 변환하지 않음" → "모든 표는 데이터셋, 비정형은 cells 층만" |
| 02 1.1 | `DatasetId` = `ds_` + 문서·세대·요소 해시 |
| 02 1.2 | `ElementRange`는 원본 격자 좌표 유지(명시). `query_result.query_plan_hash` = `query_hash` |
| 02 1.6 | 수식 캐시값은 값으로 쓰고 `formula_cached` 표시(C1) |
| 02 2.5.2 | 모든 표 `representation=dataset`, 작은 표는 전체 셀·큰 표는 머리글 셀, `hidden_rows`·`uncertain_total_rows`는 격자 행 |
| 02 2.5.8 | `Dataset`/`DatasetColumn`/`DatasetRow` → 카탈로그 모델(`TableDataset`, `DatasetColumn` 재정의, 두 층 파일). `source_column` → `src_cols` |
| 02 3.10 | 능력: 데이터셋 표 연산, `structure_inferred`·실패 표 `LIMITED` |
| 02 3.13 | 업로드 판별 범위 유지 명시, 카드·값 연결 값의 제공 전 판별 |
| 02 4.2 | 게시 준비에 데이터셋 세대 검증 |
| 02 4.5 | `DatasetStore`: `register_dataset`(원자적)·`mark_failed`·`record_generation`·조회. **"execute는 SQL을 받지 않는다" 삭제**, 질의는 `datasets.QueryService`(검증된 SQL만) |
| 02 4.6·4.7 | 데이터셋 객체 경로·정리 규칙, `ObjectStore.local_path` |
| 02 5.4 | 정확 일치: 데이터셋 표는 cells 층 |
| 02 6.1 | 데이터셋 질의는 연속 조회(커서) 없음, 상한 초과는 `exhaustive=false` |
| 02 6.4 | `read` view·scan의 데이터셋 표 규칙 |
| 02 6.5 | `query` 입력 `{tables, sql, interpretation}`, 결과 `TableQueryResult`, QueryPlan·ColumnRef·TableFilter·조인 계약 삭제, 경고 목록 §9.3·9.4 |
| 02 6.8 | `calculate` 피연산자 `{query_result, row, column}` |
| 02 6.9 | 오류: `SQL_INVALID`, `SQL_NOT_ALLOWED`, `QUERY_TIMEOUT`, `QUERY_LIMIT`, `CAPABILITY_UNAVAILABLE`. `QUERY_AMBIGUOUS`·`UNIT_MISMATCH`·`CURSOR_INVALID`는 데이터셋 질의에서 쓰지 않음 |
| 02 7.3·7.6 | `structure_query` 완료 조건: 실행 성공, `exhaustive=true`, §9.3 경고 없음 |
| 02 9.4·9.5 | 숫자 대조 대상이 결과 셀, 재노출 재구성 규칙 |

## 14. 기존 코드 처리

| 구분 | 대상 |
|---|---|
| 재사용(단위 함수) | `TypedValue`·`as_percent`·`canonical_hash`, `header_unit`·`UNITS`, `typed`의 셀→값 규칙, `decode_raw`·`render`·`value_category`, `WorkbookStream`, `xlsx_structure.header_layout`, `html_content.grid_cells`, `coordinates.sheet_cell`, 교정 라운드, `binding` 대조 로직 |
| 재작성 | `ingestion/datasets.py`, `tools/query.py`, `tools/read.py`·`search.py`·`relations.py`·`executor.py`·`calculate.py`의 데이터셋 부분, `search/service.py` 정확 일치, `agent/assist.py`·`runtime.py`·`service.py`·`result_view.py`·`binding.py`의 질의 결과 부분, API 요소 보기 |
| 삭제 | `store/model/query.py`, `query_sql.py`, `store/model`의 `DatasetStore`, `contract/query.py`의 QueryPlan 계열, `_unmatched_filters`/`resolved_plan`, `model.dataset_*` 테이블, 관련 테스트(재작성) |

## 15. 검증 계획과 단계

| 단계 | 내용 | 완료 기준 |
|---|---|---|
| D1 | 의존성(duckdb, pyarrow 고정), 질의 하위 프로세스·잠금·허용 목록 검증기 | 거부 사례 회귀(다중 문장, COPY 덮어쓰기, ATTACH, `query()`, `read_*`, `glob`, PRAGMA, `information_schema`, `duckdb_*`, `getenv`, `error()`, 동적 PIVOT, `repeat` 메모리, 무한 CROSS JOIN 시간 초과, 오류 메시지 마스킹) |
| D2 | `indexer.tables`(TableGrid, HTML 변환, 구조 해석, 값 문법, 레코드·긴 형식) | 단위 테스트 |
| D3 | Parquet 빌더·카탈로그(0010)·추출 연결·게시 검증·실패 경로 | 통합 테스트(멱등, 충돌, 실패 표, 삭제) |
| D4 | 질의 서비스·값 연결·계보·카드 판별 + `query` 도구 + 에이전트 | 실데이터 질의(2026-12-03 엑셀) |
| D5 | 형식별 추출기 개선(DOCX 병합, PPTX 머리글, HWPX 캡션, Markdown, 쪽 넘김 병합) | 형식 골든 테스트 |
| D6 | read·정확 일치·재노출·정리 작업, 문서 갱신, 계약 대조 | 관련 테스트, §13 대조 |

## 16. 독립 검토 대응

| 검토 항목 | 대응 |
|---|---|
| B-1, D-1 잠금 상태 쓰기·ATTACH | 인메모리 적재 + 허용 경로 없음 + 하위 프로세스(§7.1) |
| B-3, D-2 거부 목록 불완전 | 노드·테이블·함수 허용 목록(§7.3) |
| B-4, B-6 메모리·크래시 | 하위 프로세스, rlimit, 바이트 상한(§7.1) |
| B-7 바이트 결정성 | 논리 `content_hash`(§6.3) |
| B-8 정밀도 | 15 유효숫자 scale, overflow 대체, `threads=1`, `approximate`(§5, §7.5) |
| B-9 스트리밍 타입 | 1차 프로파일 → 2차 쓰기(§6.4) |
| B-10 로컬 경로 | 자식이 pyarrow로 읽음, `local_path` 확장점(§10.6) |
| B-11 식별자 | 물리 `c0..cn`, 뷰 별칭(§6.1) |
| B-12 dataclass | `kw_only=True`(§3) |
| C-1 배율 | 기준 단위 뷰(§7.2) |
| C-2 숫자 문법 | §5 |
| C-3 셀 품질 | `quality`/`_quality`, `unprocessed_cells_used`(§6.1, §9.3) |
| C-4 교차표 | 긴 형식 열 확장(§6.1) |
| C-5 합계 기본값 | 기본 뷰·`__all`, 소계 검증(§4, §7.2) |
| C-6 계보 | 같은 실행 AST 재작성, 형태별 수준(§8.2) |
| C-7 좌표 | 격자 좌표 유지(§8.3) |
| C-8 머리글 추론 | 전부 글자 표 규칙, `structure_inferred`(§4, §9.4) |
| C-9 쪽 넘김 | 타입 서명 조건(§4) |
| C-10 수식 캐시 | 정보 경고, 계약 1.6 변경(C1) |
| C-11 타입 | §6.2 |
| C-12 빈 결과 | 지원 형태·판정 불가 경고(§9.3) |
| D-3 오류 누출 | 마스킹(§8.1) |
| D-4 모델 입력 | 카드·값 연결 판별(§7.4) |
| D-5 업로드 판별 | 현행 범위 유지(§11) |
| D-6 조인 판별 | 표마다 항목, `tables[]` 저장(§11) |
| D-7 뷰 범위 | `tables` 입력(§7.2) |
| D-8 실행 기록 정리 | 4.6 절차(§10.5) |
| E-1 중복 제거 | 주장 삭제(§6.4) |
| E-2 고아 정리 | 접두어 나열, 참조 기준(§10.4) |
| E-3 게시 검증 위치 | 작업자 검증 + 카탈로그 확인(§10.2) |
| E-4 표 실패 | `failed` + 대체 표현(§10.3) |
| E-5 정리 후 읽기 | `EVIDENCE_NOT_FOUND`(§10.4) |
| E-6 큰 표 메모리 | 열 단위 격자(§3.3) |
| F-1 소비자 | §12 |
| F-2 read | 작은 표 이중 표현, 큰 표 cells 층 렌더링(§6.5, §12) |
| F-3 01 충돌 | §13 |
| F-4 연속 조회 | ORDER BY 필수, 커서 없음, `exhaustive=false`(§7.6) |
| F-5 6.x 정리 | §13 |
| F-6 Q1 | 철회, 모델 판정 유지(§12) |
| G-1 뷰 구성 | §7.2 |
| G-2 정규화 | §7.5 |
| G-3 정렬 래핑 | ORDER BY 필수로 대체(§7.3) |
| G-4 이중 표현 | §6.5 |
| G-5 범위·버전 | CSV/TSV·HTML 범위 밖, DuckDB 고정(§0, §7.3) |
| G-6 값 목록 복제 | `column_values` 삭제, DuckDB 값 연결(§6.3) |

## 17. 사용자 확인이 필요한 결정

| # | 결정 | 설계의 선택 |
|---|---|---|
| C1 | 수식 캐시값을 확정 값으로 쓸지(계약 1.6 변경) | 값으로 쓰고 `formula_cached` 정보 경고 |
| C2 | 추론된 구조(`inferred`) 표의 결과를 확정 결과로 쓸지 | 쓰되 `structure_inferred` 정보 경고와 능력 `LIMITED` |
| C3 | 작은 표 기준(200행·5,000셀) | 초안대로 |

## 18. 구현 중 확정한 세부 (2026-12-04)

| 항목 | 내용 |
|---|---|
| 카드 | `ToolExecutor.table_cards`: 열(이름·타입·역할·단위·빈 값·해석 실패 수·대표값 5개), 질문 어절과 일치하는 저장값(`matching_values`, cells 층 `norm` 검색). 값은 `table_value` 항목으로 제공 전 판별을 통과할 때만 주고, 아니면 `values_withheld`. 한 요청에 표 4개까지 |
| 작은 표의 검색 표현 | 모든 셀을 가진 데이터셋 표는 격자 표처럼 `table_summary`와 `table_row`로 표현한다 |
| 작은 표 근거 | 작은 표의 요소 근거는 행 값을 모두 담으므로, 일부만 보인 경우 엄격한 요구사항은 `answered`가 될 수 없다(9.2 기존 규칙) |
| 질의 결과 판별 | 사용한 표의 머리글 셀과 결과 보기만 판별한다. 요소의 행 텍스트(작은 표)는 판별·제공하지 않으며, 근거 입력의 발췌도 머리글이다 |
| read 값 조건 | 표 뷰에서 SQL로 실행(기준 단위 비교). 값의 확정 단위가 열의 확정 단위와 다르거나 백분율 값을 금액 열과 비교하면 `TOOL_INPUT_INVALID` |
| 오류 코드 | `QUERY_AMBIGUOUS`, `UNIT_MISMATCH`, 저장소 오류 `DATASET_NOT_PREPARING`·`DATASET_BATCH_CONFLICT`·`DATASET_INCOMPLETE` 삭제, `DATASET_CONFLICT` 추가 |
| 질의 프로세스 공유 | `datasets.access.shared_access(stores)`: 저장소 묶음마다 하나(검색·에이전트·API가 같은 풀을 쓴다) |

## 19. 계약·설계 대조 (2026-12-04, 구현 후)

| §13 항목 | 구현 | 비고 |
|---|---|---|
| 1.1 DatasetId | `contract.datasets.dataset_id_for` | `ds_` + 32자 |
| 1.2 좌표·`query_plan_hash` | `ElementRange`는 격자 좌표, `EvidenceRef.query_plan_hash` = `query_hash` | |
| 1.6 수식 캐시 | 캐시값을 값으로, `formula_cached` 정보 경고 | C1 |
| 2.5.2 표 요소 | 모든 표 `dataset`, 작은 표 전체 셀, `hidden_rows`·`uncertain_total_rows` 격자 행, `dataset_structure` 추가 | 쪽 넘김 병합 표는 첫 요소에 조각별 `fragments` |
| 2.5.8 데이터셋 | `TableDataset`·`DatasetColumnInfo`·`DatasetFile`·`DatasetGeneration` | 이전 `Dataset`·`DatasetRow` 삭제 |
| 3.10 능력 | 추론 구조 `LIMITED(structure_inferred)`, 미해결 `LIMITED(structure_unresolved)` | 데이터셋 생성이 실패한 표는 격자 요소의 능력(구조 질의 불가)을 그대로 쓴다 |
| 3.13 판별 | 업로드 판별 범위 유지, 카드·값 연결·결과 보기·범위 열람 셀은 제공 전 판별 | |
| 4.2 게시 | `ComponentCheck.datasets_complete` | |
| 4.5 저장소 | `TableDatasetStore`(등록·실패·세대 요약·조회·세대/문서 삭제) | 질의는 `datasets.QueryService` |
| 4.6·4.7 | 객체 경로 `documents/<doc>/datasets/<gen>/<id>/<layer>.parquet`, 문서 삭제 시 카탈로그 삭제, 버려진 세대 정리 | 봉인된 이전 세대는 4.6 보존 규칙(정리 대상 아님) |
| 5.4 정확 일치 | cells 층 `norm` 후보 + 기존 일치 규칙 | |
| 6.1 연속 조회 | 없음, 상한 초과 `truncated`·`exhaustive=false` | |
| 6.4 read | 큰 표 범위 열람(최대 200행), scan 값 조건은 표 뷰 SQL | |
| 6.5 query | `TableQuery` → `TableQueryResult` | |
| 6.8 calculate | `{query_result, row, column}` | |
| 6.9 오류 | `SQL_INVALID`, `SQL_NOT_ALLOWED`, `QUERY_TIMEOUT`, `QUERY_LIMIT` | |
| 7.3·7.6 | 확정 불가 경고가 있으면 `exhausted` | |
| 9.4·9.5 | 결과 행 대조, SQL 조건 리터럴은 조건으로만 | |

남은 일(이번 범위 밖): HWPX 중첩 표 분리, 레이아웃 파서 표의 `ColumnarGrid`(현재 HTML 격자 상한 내 처리). 01·02 계약 문서 본문 갱신은 `docs/rag-implementation-plan` 브랜치에서 진행한다. HWPX 표 캡션과 위쪽 합계 행 검증은 구현했다(2026-12-04). 활성 세대가 바뀐 뒤 이전 봉인 세대의 데이터셋 정리는 하지 않는다(사용자 결정 2026-12-04: 기존 데이터 이전이 없어 불필요).

## 20. 독립 검토(구현) 대응 (2026-12-04)

| 지적 | 확인 | 대응 |
|---|---|---|
| 정규식 오류로 셀 값 누출 | 재현 | 실행 중 오류는 원문 대신 종류별 안내문만(`masking.runtime_message`) |
| CTE 이름 범위 우회(`_s0_r`, `pg_settings`, 자기 참조) | 재현 | CTE 이름을 범위별로 보이게 하고 `_`로 시작하거나 뷰 이름과 같은 CTE 거부 |
| 판별 범위(앞 20행) < 제공 범위(100행) | 코드 확인 | 결과 보기가 반환 행 전체를 담고 그대로 판별 |
| 함수 하나로 메모리 상한 초과(`format` 패딩) | 재현(검토자) | `format`·`printf` 제외, 부모의 RSS 감시로 강제 종료 |
| 같은 이름 결과 열의 값 밀림 | 재현 | 결과를 열 위치로 읽음 |
| HAVING·JOIN·QUALIFY로 빈 결과 무경고 | 재현(검토자) | `empty_result_unverified` |
| `t__cells`의 숫자·단위 불일치 | 재현(검토자) | `num`을 기준 단위로 노출 |
| 정확 일치 후보 5,000개 절단·오류 | 코드 확인 | 절단·실패는 gap(검색), 미처리 범위(read scan) |
| `_hidden` 제곱 비용 | 재현(검토자) | 한 번 계산 |
| `lower(col)` 조건 재조회 오류 | 코드 확인 | 대소문자 무시 비교로 재조회 |
| 서브쿼리 표의 계보 누락 | 코드 확인 | 다른 표는 표 전체로 근거에 추가 |
| 정리 대상이 카탈로그 기준 | 코드 확인 | 객체 경로로도 찾음(§10.4) |
| 게시 검증이 항상 참 | 코드 확인 | 카탈로그 행 수와 표 수를 대조 |
| `table_dataset_failed` 경고 없음 | 코드 확인 | 품질 경고 추가 |
| 깊은 식의 RecursionError | 코드 확인 | `SQL_NOT_ALLOWED` |
| 격자 변환·병합 실패가 문서 실패 | 코드 확인 | 표를 만들 때 변환해 그 표의 실패로 |
| 위쪽 합계 행은 검증 안 됨 | — | 아래쪽 행·소계와도 대조(2026-12-04) |
