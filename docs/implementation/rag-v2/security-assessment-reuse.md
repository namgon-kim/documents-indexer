# 보안 판별 재사용과 수집 단계 판별 (#61 작업서)

기준: develop 3db34cd, 이슈 #61(S1–S7, C1–C10). 관련: #51(판별 정책), #52(PDF 쪽 단위 파싱·OCR).

## 1. 결정 (사용자, 2026-12-08)

| 항목 | 결정 |
| --- | --- |
| 판별 시점 | 게시하는 내용은 **수집 단계(extract 끝, publish 전)** 에서 판별한다. 질문 시점 판별은 수집 단계에서 보장하지 못한 내용에만 쓰는 예외 경로다 |
| 큰 데이터셋 표의 행 | 수집 단계에서 **행 묶음 단위로 판별**해 둔다. 질의 결과, 셀 일부, 표 카드 값은 그 표의 판별(원본 의존 내용)로 확인하고 새 판별 항목을 만들지 않는다. 12-03 결정(질의 결과 보기를 질문마다 판별)을 대체한다 |
| 질문 시점 판별과 승인 | 질문 시점 판별은 **문서의 승인 상태를 바꾸지 않는다.** 통과하지 못한 내용만 제공하지 않는다. 승인 판단은 수집 단계에서만 한다 |

## 2. 원칙

1. **항목 규칙은 하나다.** 판별(업로드·추출·재처리)과 제공 검사(검색·열람·관계·질의·인용·문서 API)는 같은 함수로 같은 항목을 만든다. 같은 내용·같은 위치면 같은 키다.
2. **제공하는 것은 문서 모델 요소다.** 그래서 판별 항목도 요소에서 만든다. 업로드 판별은 로컬 내용으로 문서 모델을 만들어(`build_model`, 저장하지 않음) 그 요소에서 항목을 만든다. 원본 형식(DOCX·PPTX·XLSX·HWP·HWPX·TXT·MD)은 추출이 같은 로컬 내용을 다시 쓰므로 항목이 같고 다시 판별하지 않는다.
3. **파생 결과는 원본 의존 내용으로 확인한다**(계약 3.13 "실제 제공하려는 내용 및 파생 결과의 원본 의존 내용"). 질의 결과·표 카드 값·셀 일부·생성 요약은 그것이 나온 요소의 항목으로 확인한다. 결과 텍스트 자체를 판별 항목으로 만들지 않는다.
4. **질문 시점에는 조회가 기본이다.** 판별 여부는 한 번의 묶음 조회로 확인한다. 모델 호출은 예외 경로이고, 도구 호출의 남은 시간 안에서만 한다.
5. **호환 코드를 남기지 않는다.** 기존 항목 함수와 12-03 경로(결과 보기 판별), `_assess_changes`, `SecurityService.changed`는 지운다. 기존 판별 기록은 이전하지 않는다(키 규칙이 바뀌므로 재처리로 다시 기록한다).

## 3. 설계

### 3.1 항목과 키 (S1, C1–C3)

- **새 모듈 `security/elements.py`** 가 요소의 판별 항목을 만든다(`element_check_items(element)`, `table_block_items(...)`·`TableItems`, `unit_label_item(unit)`). security는 contract만 읽으면 되므로 의존 방향(11.2)을 지킨다.
  - 범위: `SourceRange(document_id, [첫 위치의 source_unit_id], [첫 위치])`.
  - 표가 아닌 요소: `body_text` 항목 하나(내용은 `element.text`). 텍스트가 비면 항목을 만들지 않는다.
  - 표: 셀을 **고정 행 블록**(`TABLE_BLOCK_ROWS` = 50행, `table_value`)으로 묶는다. 블록 하나가 판별 대상 하나이고, 식별자는 표 위치 + 블록의 행 범위(`element_range`)다. 셀은 표시 문자열과, 다르면 저장값을 함께 넣는다(§8 R02·R03).
  - 데이터셋 표: 요소에 셀이 일부만 남으므로, 추출이 데이터셋 cells 층을 쓰면서 만든 블록 항목과 캡션 항목을 확장 필드 `TableExtension.check_items`(위치·행 범위·근거 종류·내용 해시)에 남긴다. 질문 시점 항목은 이 해시로 만든다(내용 없음 → 판별되지 않았으면 제공하지 않음).
- **`source_range_key`는 값이 없는 필드를 빼고 정규화**한다(`model_dump(mode="json", exclude_none=True)`). 명시한 `None`과 생략이 같은 키가 된다.
- 위치는 요소의 위치를 그대로 쓰므로 `bbox`도 같다(C2). 표 값은 셀 기준 하나로 통일한다(C3).
- **지울 것**: `search/service.py`의 `assessment_item`·`header_check_item`·`rerank_check_items`, `tools/query.py`의 `cells_item`·`element_check_items`·`provided_items`의 결과 보기 항목, `tools/search.py` `_dataset_item`, `tools/read.py` `shown_cells_items`와 `_exact`의 셀 항목, `executor._values_provisionable`, `agent/service.py` `_element_items`의 셀 항목, `ingestion/workers/assess.py` `content_items`의 블록 항목.

### 3.2 업로드 판별

- `assessment_items`가 로컬 내용으로 `build_model`을 돌려 요소를 얻고, 모든 요소의 `element_items`와 이름이 있는 원본 단위의 `unit_label_item`(XLSX 시트 이름, HWP·HWPX 구역 이름)을 판별한다.
- 표는 요소 셀 항목과 함께, 데이터셋이 만들어질 격자(`ingestion.table_sources`: XLSX 영역의 저장값, 쪽을 넘어 합친 표)의 블록 항목과 캡션 항목도 판별한다. 추출이 같은 격자로 데이터셋을 만들므로 원본 형식은 다시 판별하지 않는다.
- 미확인 단위: 항목이 없는 단위, 그림·차트·도표 요소가 있는 단위, 처리하지 못한 영역(`failed`, `deferred`)이 있는 단위, 그림을 그리거나 텍스트 층이 없는 PDF 쪽, 스트림으로 읽은 시트(헤더·표본만 읽음). 원인별 규칙은 §8 R08.

### 3.3 수집 단계 판별 (S2, S7)

- `extract`가 세대를 쓰고 봉인한 뒤, **새 세대의 모든 요소 항목**(데이터셋 행 묶음 포함, 원본 단위 이름 포함) 가운데 판별되지 않은 것만 판별한다. 첫 처리는 `trigger = upload`, 재처리는 `reprocess`(요청자 정책). 재처리의 `_assess_changes`를 대체한다.
- 승인이 필요한 결과가 나오면 문서가 `pending`이 되고, `publish` 작업은 기존 규칙대로 결정 전까지 임대되지 않는다(`checkpoint`의 승인 확인, `commit`의 `SECURITY_APPROVAL_REQUIRED`).
- 일시 오류는 작업 재시도에 맡기고(`defer_transient`), 마지막 시도만 최종 실패를 기록한다(업로드 판별과 같다).
- **판별 범위는 수집 단계 판별 뒤 세대 내용으로 계산**한다. 미확인 = 판별되지 않은 항목이 남은 단위 + 그림·차트·도표 요소가 있는 단위 + 처리하지 못한 영역이 있는 단위 + 이미지 계층 단위(스캔) + 파서가 실패한 쪽 + **원본이 남기는 원인**(그림을 그린 쪽, 텍스트 층이 없는 쪽, 구역을 알 수 없는 첨부: 나중에 글자만 읽었다고 다른 내용이 없다는 근거가 되지 않음, #51 원칙). 이전 범위를 그대로 이어받지 않는다: 표본만 읽은 시트는 그 행이 판별되면 확인된다(§8 R08). 계산한 범위는 `publish` 작업에 넘기고 `commit`과 같은 트랜잭션에서 보안 상태에 기록한다(`set_coverage`). 질문 시점 판별은 범위를 바꾸지 않는다.
- 데이터셋 블록: 빌더가 cells 층에 쓰는 셀(행·열·표시 문자열·저장값)을 그대로 받아(`DatasetBuilder.build(cells=...)`) 블록마다 바로 판별한다(`SecurityService.assessing`). 스트림 시트도 쓰는 패스에서 만들므로 원본을 세 번 읽지 않고 전체를 메모리에 두지 않는다(§8 R03·R09). 데이터셋 생성부터는 체크포인트가 승인을 기다리지 않는다(승인은 publish가 기다린다).

### 3.4 판별 실행 (S3, C10)

- 처리 단위(쪽·시트) 안의 항목은 내용 크기 `ASSESS_BATCH_CHARS` 이하로 나눠 묶음마다 한 번 판별한다. 묶음은 모델 호출 단위일 뿐이고, **최초 판별 완료는 항목 키(대상 + 내용 해시)마다** 정한다(§8 R01).
- 판별 여부 확인은 저장소의 **상태 조회**(`item_states`: `assessed`·`recorded`·`none`) 한 번으로 한다(항목마다 질의하지 않음, 판별 기록 전체를 읽지 않음).
- 같은 대상을 다른 호출이 판별 중이면 결과를 기다리되, 도구 호출이나 질문 실행 안에서는 남은 시간까지만 기다린다.
- 판별 모델의 실제 입력 한도(`context_tokens`)를 넘는 요청은 줄·낱말 경계로 나눠 여러 번 호출하고 결과를 합친다(§8 R09).

### 3.5 질문 시점 (S4, S5, C4–C6, C9)

- 제공 검사는 위 항목으로만 한다. 질의 결과·표 카드·셀 일부는 그 표의 `element_items`로, 생성 요약·개요는 그것이 다루는 요소의 항목으로 확인한다.
- 판별되지 않은 항목이 내용을 가지고 있으면 예외 경로로 판별한다. 결과 처리:
  - `general`이면 승인 상태·근거를 그대로 두고 기록하고 제공한다(`keep_approval`, §8 R04).
  - 그 밖의 성공 결과(민감·미확정)는 **기록하지 않고 제공하지 않는다**(`withheld`, 정책 거부). 같은 실행 안에서는 이 판단을 재사용한다(§8 R06).
  - 요청 정책 제한·다른 호출의 판별 대기 초과는 `incomplete`, 기한 초과는 `timeout`, 호출 실패·형식 오류·모델 없음은 `failed`이며 모두 기록하지 않는다. 문서 자체를 지금 제공하지 않으면 `unavailable`.
- 정확 일치의 검사 입력(문서 전체 요소)은 조회만으로 확인된다(수집 단계에서 판별되어 있으므로).

### 3.6 시간·재시도 (S6, C7, C8)

- 보안 판별 LLM 호출, 공급자 호출 슬롯 대기·재시도, 판별 임대 대기는 도구 호출의 기한과 질문 실행의 절대 기한(`deadline.run_deadline`) 가운데 이른 쪽을 따른다(§8 R05).
- 한 묶음의 도구 호출은 남은 탐색 시간을 남은 행동 수로 나눠 시한을 받는다. 마지막 행동이 남은 시간을 모두 받는다.
- 제공 검사가 끝나지 않아 생긴 `partial`은 결과에 `SECURITY_CHECK_INCOMPLETE`를 남긴다. 남은 것이 일시 호출 실패뿐이면 재시도 가능(`retryable`), 아니면 실행은 그 검사를 `exhausted`로 둔다. 정책 거부(`withheld`)는 같은 도구를 다시 부르지 않는다(§8 R06).
- 질문 시점 판별 호출은 실행 한도에 넣지 않는다. 대신 수집 단계 판별로 정상 경로에서는 일어나지 않고, 도구 시한 안에서만 돈다.

## 4. 계약·문서 반영 대상

- 계약 3.13: "업로드" 뒤 게시 내용의 판별 시점(수집 단계), 판별 여부 키의 위치 정규화, 행 묶음, 질문 시점 판별 결과가 승인 상태를 바꾸지 않는 규칙.
- 계약 4.9: 공통 제공 전 판별의 예외 경로 규칙.
- 계약 9장(답변 조립 직전 질문 중 보안 판별의 `pending` 전환 문장).
- 계약 2.5.2: `TableExtension.check_items`.
- `table-datasets-design.md` §11·§12: 결과 보기 판별(12-03) 대체.
- 계약 문서 본문은 `docs/rag-implementation-plan` 브랜치에서 갱신한다(이 브랜치는 코드와 구현 문서).

## 5. 간과하기 쉬운 점 (리뷰 체크리스트)

- [ ] 업로드 `build_model`과 추출 `build_model`이 같은 로컬 내용에서 같은 요소를 만드는지(원본 형식). 제목·유효 상태 같은 옵션이 항목에 들어가지 않는지.
- [ ] 판별 묶음 나누기가 같은 입력에서 늘 같은 묶음을 만드는지(최초 판별 재개, 임대 키).
- [ ] 최초 판별(`not_evaluated`)의 정산 키 계산이 묶음 나누기와 같은 기준인지.
- [ ] 큰 데이터셋 표의 `check_items`가 쪽을 넘어 합친 표의 모든 조각을 덮는지. 질의 결과가 덮이지 않는 행에 의존하지 않는지.
- [ ] 원본 단위 이름(시트·구역)이 업로드 판별 항목에 들어가 문서 API의 이름 표시가 질문 시점 판별을 부르지 않는지.
- [ ] 질문 시점 기록 규칙이 승인 상태와 결합 분류를 바꾸지 않는지(`approved` 문서 포함).
- [ ] 판별 범위를 세대 단위로 다시 계산해도 그림·스캔 단위가 확인됨으로 바뀌지 않는지.
- [ ] `publish`가 넘겨받은 판별 범위를 확정과 같은 트랜잭션에서 쓰는지, 재시도·복구 때 같은 값을 쓰는지.
- [ ] 저장 결과 재사용(`rehydrate`, 공유 결과, 실행 재개)도 새 항목으로 다시 확인되는지.
- [ ] 정확 일치 검사 입력의 묶음 조회가 요소 수에 비례한 질의를 만들지 않는지.
- [ ] 의존 방향 테스트(`test_module_dependencies`)를 지키는지.
- [ ] 지운 함수의 호출처와 테스트가 남지 않는지.

## 6. 테스트

- 항목: 업로드(로컬 내용) 항목과 게시 요소 항목의 키가 같다(형식별). 명시한 `None`과 생략이 같은 키다. 표 행 묶음이 결정적이다.
- 수집: 원본 형식은 추출에서 판별 호출이 없다. 파서로 읽은 PDF는 추출에서 판별되고 게시 뒤 질문 시점 판별이 없다. 승인 필요 결과면 publish가 기다린다. 판별 범위 재계산.
- 데이터셋: 큰 표·합친 표·스트림 시트의 `check_items`, 질의 결과·표 카드·셀 일부가 판별 호출 없이 제공된다.
- 질문 시점: 승인 상태 불변, 일시 실패는 `incomplete`, 민감 결과는 `withheld`·미기록, 묶음 조회.
- 실행: 호출 시한 나누기, `SECURITY_CHECK_INCOMPLETE`면 재시도하지 않음.
- 관련 테스트만 돌린다. 저장소 변경(`assessed_items`, 판별 범위 기록)은 PostgreSQL 구현도 확인한다.

## 7. 진행 상황 (2026-12-08)

- 구현 완료: 3.1–3.6 전부. `security/elements.py`, `TableExtension.check_items`(근거 종류 포함), `source_range_key` 정규화, 저장소 `assessed_items`·`set_coverage`, 모든 제공 검사 경로의 항목 교체와 옛 함수 제거, 판별 묶음·묶음 조회·남은 시간 대기, 질문 시점 기록 규칙(`keep_approval`)과 실패 미기록, 판별 LLM 호출 시한, 업로드 판별의 `build_model` 기반 항목, `extract`의 수집 단계 판별(`assess_generation`)과 데이터셋 행 묶음·캡션·스트림 행, `publish`의 생성 요약 판별(`assess_generated`)과 판별 범위 기록, 실행의 호출 시한 나누기와 `SECURITY_CHECK_INCOMPLETE`.
- 첫 처리의 수집 단계 판별은 `trigger = upload`라 대상 세대를 비운다(계약: 업로드 판별의 `generation = null`). 재처리는 세대를 넣는다.
- 테스트: 관련 파일(보안·저장소·도구·검색·수집·에이전트·API·데이터셋)과 새 `tests/test_assessment_reuse.py`. 메모리 전부 통과, PostgreSQL 변형은 별도 테스트 DB에서 통과.
- 남은 일: §4 계약 문서 반영(`docs/rag-implementation-plan` 브랜치), `table-datasets-design.md` §11·§12의 12-03 결정 대체 표기(작업 트리에 커밋되지 않은 다른 변경이 있어 이 커밋에 넣지 않음).

## 8. 리뷰 R01–R10 반영 (2026-12-09)

판별 대상 식별·판별 실행·제공 판단을 나눈다: 원본 범위(`source_range`)는 내용이 있는 **위치**, 판별 대상(`subject`, §9 R02-1)이 **대상**, 내용 해시는 그 대상의 **내용 변경**, 묶음(batch)은 **모델 입력 구성**, 판별 기록은 **대상별 결과**, 승인은 문서 승인, 제공 여부는 요청마다 판단한다.

| 항목 | 바꾼 것 | 확인 |
| --- | --- | --- |
| R01 묶음과 완료 기준 | 최초 판별 완료를 묶음 대상 키가 아니라 항목 키(`item_key` = 범위 키·근거 종류·내용 해시)로 정한다(`rules.initial_settled`). 같은 항목은 한 번만 보낸다. 대기 중 다른 호출이 일부를 정산하면 남은 항목이 새 대상·임대가 된다 | `test_r01_first_assessment_settles_whatever_batches_the_items_fell_into`, `test_security_rules.py` |
| R02 표 행 배치 | 표 항목을 고정 50행 블록으로 만들고 블록 행 범위를 대상 식별자(`SecurityAssessmentTargetItem.element_range`)에 넣는다. 점검에서 같은 위치를 공유하는 요소(DOCX 문단은 위치가 파일 전체뿐)도 같은 대상이 되는 것을 찾아, 요소 식별자(`element_id`, 재처리에도 유지되는 `ElementId`)도 대상 식별자에 넣었다. 대체(supersede)는 같은 대상끼리만 | `test_r02_row_parts_of_one_table_are_separate_targets`, `test_r02_elements_sharing_a_location_are_separate_targets`, `test_3_13_parts_of_one_element_are_separate_targets`, `test_table_blocks_are_fixed_row_ranges_whatever_their_content` |
| R03 제공 데이터와 판별 대상 | 데이터셋 표 항목은 빌더가 cells 층에 쓰는 셀(표시 문자열 + 다르면 저장값)에서 만든다. 업로드도 같은 격자(`ingestion.table_sources`)로 만든다 | `test_r03_r09_a_streamed_sheet_is_assessed_from_the_cells_its_dataset_writes`, `test_an_original_format_is_not_assessed_again_by_extraction` |
| R04 판별 결과와 승인 | 질문 시점에는 `general`만 승인 상태·근거를 유지한 채 기록·제공하고, 그 밖은 기록·제공하지 않는다. 승인 유지는 기록 조건이 아니다 | `test_r04_*` 2개 |
| R05 전체 기한 | 질문 실행의 절대 기한을 실행 단계마다(`finalize`·`cancel`·`fail` 제외) 설정. 모델 요청 시한, 공급자 슬롯 대기·재시도, 판별 임대 대기가 따른다. 기한이 지나면 판별을 시작하지 않는다(`timeout`). 저장소 문장은 호출 기한만 따른다 | `test_r05_*` 4개 |
| R06 거부와 실패 구분 | 상태 `withheld`(정책 거부)·`unavailable`(문서 제공 불가)·`incomplete`·`timeout`·`failed`. 정책 거부는 재실행하지 않고 실행(run id) 안에서 재사용. 일시 실패만 재시도 가능 | `test_r06_*` 3개 |
| R07 조회 비용 | `ensure_assessed`는 상태 조회 한 번, 판별된 항목은 실행 경로에 들어가지 않는다. PostgreSQL 조회는 기록 JSON이 아니라 대상·결과 열만 읽는다 | `test_r07_a_provision_check_of_assessed_items_is_one_read` |
| R08 미확인 원인 | 세대 원인(내용 없음, 그림·도표, 미처리 영역, 이미지 층, 미판별 항목, 파서 실패 쪽)과 원본 원인(그림 쪽, 텍스트 층 없는 쪽, 구역 미상 첨부)을 매번 계산하고, 표본만 읽은 시트는 행이 판별되면 확인한다. 이전 범위를 일괄 유지하지 않는다 | `test_large_data_sheet_is_published_as_a_dataset`(`complete`), `test_pdf_goes_through_the_layout_route_and_unreadable_pages_stay_unassessed`(`partial` 유지) |
| R09 스트리밍 | 데이터셋을 쓰는 패스에서 블록을 만들어 바로 판별(`AssessmentStream`), 원본 재읽기 없음. 모델 입력 한도(`context_tokens` − 출력 예약 − 지침)를 넘는 요청은 잘라내지 않고 여러 호출로 나누고, 공급자가 길이로 거부하면 반으로 나눠 다시 보낸다 | `test_r03_r09_*`, `test_r09_an_item_larger_than_the_model_input_is_assessed_whole_in_parts` |
| R10 기존 색인 데이터 | 아래 "전환 조건" | `test_r10_a_dataset_table_published_before_its_check_items_is_withheld_not_failed` |

### 계약 변경과 전환 조건

- 구현이 계약 문서보다 먼저 둔 필드: `AssessmentSubject`(§9), `SecurityAssessmentTargetItem.subject`, `TableCheckItem.subject`, `SearchResponse.unchecked_ranges`·`check_error`, `TableExtension.check_items`(데이터셋 표에서 생략 가능, 다른 표에는 금지). 판별 항목 키(`targets.source_range_key` 열 값)는 범위 + 판별 대상의 키다. 저장소 메서드 `assessed_items` → `item_states`. 표 확장 버전 1.0.0 → 1.2.0.
- 재처리 조건: 이 변경 전에 색인된 문서는 모두 재처리한다(판별 항목 키·표 항목 규칙이 바뀌었고, 기존 판별 기록은 이전하지 않는다).
- 식별: 세대의 `model_version.extensions.table`이 1.2.0보다 낮은 세대, 그리고 `check_items`가 없거나 비었거나 판별 대상이 없는 데이터셋 표 요소(`security.elements.needs_reprocess`).
- 재처리 전 검색 가능 여부: 그런 데이터셋 표는 판별되지 않은 항목 하나로 확인되어 제공하지 않는다(읽기는 실패하지 않는다). 다른 요소는 새 키의 판별 기록이 없으므로 질문 시점 예외 경로로 판별된다(일반만 기록·제공). 전체 재색인을 전제로 하므로 기존 기록을 새 키로 옮기는 호환 코드는 두지 않는다.
- 계약 문서(3.13 판별 대상 식별·최초 판별 완료 기준·질문 시점 기록, 4.9 상태 구분, 6.1 실행 절대 기한, 2.5.2 `check_items`)는 `docs/rag-implementation-plan` 브랜치에서 반영한다.

## 9. 2차 리뷰 반영 (2026-12-09)

원칙: 원본 요소와 논리적 판별 대상을 구분하고, 판별 상태와 오류 정보를 단계 사이에서 잃지 않으며, 모델 입력을 나눠도 판단 문맥을 유지한다.

| 항목 | 바꾼 것 | 확인 |
| --- | --- | --- |
| R02-1 논리적 판별 대상 | 판별 대상을 `AssessmentSubject` 하나로 둔다: `element`(요소 내용, 표 블록은 행 범위), `generated`(생성 텍스트: 표현 종류 + 요약하는 절, 개요는 절 없음), `unit_label`. 범위는 내용의 위치, 해시는 같은 대상의 내용 변경이다. 표는 한 가지 읽기만 대상으로 판별한다(업로드도 데이터셋 격자만). 생성 요약은 자기 대상이고, 만든 요소(`made_from`)와는 의존 관계로 제공 때 함께 확인한다 | `test_r02_1_*` 3개 |
| R06-1 재순위의 판별 상태 | 재순위 전 판별이 끝나지 않은 후보의 문서를 `SearchResponse.unchecked_ranges`로, 오류를 `check_error`로 돌려준다. 검색 도구는 그 결과를 `partial`과 미처리 범위로 보고하고 `empty`로 만들지 않는다. 정책 거부는 흔적을 남기지 않는다 | `test_r06_1_*` 2개 |
| R06-2 재시도 가능 여부 | `ProvisionCheck`·`AssessmentOutcome`에 항목별 `retryable`을 둔다: 호출이 준 오류의 `retryable`, 다른 호출의 판별이 진행 중이면 참, 요청 정책 제한은 거짓. 실행기는 상태 이름으로 추정하지 않는다 | `test_r06_2_*`, `test_r06_an_incomplete_check_is_retryable_only_when_its_error_is` |
| R07-1 이력 계산 비용 | `valid_assessments`를 최신 기록부터 한 번 역순 순회(누적 집합)로 계산한다. `previous_assessment_id`는 기록 때 읽은 이력에서 구해 이력을 한 번만 읽는다 | `test_r07_1_*` 3개 |
| R09-1 표 문맥 | 블록 내용에 그 블록 앞의 머리글 셀(표 구조가 표시한 것: cells 층 `header`, 요소 셀 `is_header`)을 문맥으로 넣는다. 문맥은 해시에 들어가 머리글이 바뀌면 다시 판별한다. 모델 입력을 나눌 때는 본문만 나누고 조각마다 문맥을 붙인다 | `test_r09_1_*` 3개 |
| 빈 `check_items` | 비었거나 판별 대상이 없는 데이터셋 표도 판별되지 않은 표로 보아 제공하지 않는다 | `test_r02_1_a_dataset_table_with_no_check_items_is_not_provided` |

### 실행 기한과 저장소 조회

질문 실행의 절대 기한은 모델 작업(모델 요청 시한, 공급자 슬롯 대기·재시도, 판별 임대 대기, 기한 뒤 판별 시작 금지)에 적용한다. 저장소 문장은 도구 호출의 기한만 따른다: 실행 단계의 체크포인트·종료 기록이 실행 기한에 끊기면 한도 도달로 끝나야 할 실행이 기록 실패로 끝나기 때문이다. 도구 호출 밖의 저장소 조회는 짧은 읽기(상태 조회 한 번, 요소 읽기)이고 그 사이에 기한이 지나면 다음 모델 작업이 시작되지 않는다.

