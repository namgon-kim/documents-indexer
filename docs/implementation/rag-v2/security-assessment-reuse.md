# 문서 보안 판별의 구현

판별·승인 규칙은 계약 3.13(`reports/02-실무-문서RAG-계약-정의.md`)이 기준이다. 이 문서는 현재 코드가 그 규칙을 어디에서 어떻게 수행하는지 적는다.

## 판별 방식과 시점

설정(`SecurityAssessmentSettings.mode`)은 두 가지다. 저장된 설정이 없으면 `document`다.

| 방식 | 동작 |
| --- | --- |
| `document` | 문서 버전 하나를 추출 뒤, 게시 전에 한 번 판별한다 |
| `disabled` | 판별 기록이 없는 문서에 `skipped` 기록을 남긴다(`not_required`, 미판별). 이미 판별한 문서는 그대로 둔다 |

판별은 `ingest-worker`의 `extract` 작업에서만 한다. API, `run-worker`, 평가 도구는 판별하지 않으며 판별 모델과 시스템 기본 지침이 필요 없다. 검색·열람·질의·인용 시점의 판별은 없고, 제공 검사(`SecurityService.provisionable`)는 문서가 존재하고 삭제되지 않았으며 승인 상태가 검색 가능(`not_required`, `approved`)한지만 본다.

`skipped` 기록만 있는 문서는 `document` 방식으로 바꾸면 시스템 재처리(`from_step = assess_security`)가 등록된다(`ingestion.scheduler.reassess`).

## 판별 내용

`ingestion.workers.extract.classify_document`가 봉인한 세대에서 판별 항목을 만든다.

- 개요·섹션 요약과 같은 내용 단위(`search.overview.content_units`): 제목 경로와 본문. 표는 열 머리글과 앞 50행(`DOCUMENT_TABLE_ROWS`)의 셀 값이다.
- 내용 단위에 들지 않는 글(머리글·바닥글, 캡션, 본문 없는 제목 등): 같은 글은 한 번만 넣고 8,000자 단위로 묶는다.
- 번호가 아닌 원본 단위 이름(시트·구역 이름 등).

개요·요약 같은 생성 텍스트는 판별 대상이 아니다.

## 모델 호출

`security.gateway_assessor.GatewayAssessor`가 `TaskType.security_assessment`로 호출한다. 시스템 지침은 기본 지침, 설정의 추가 지침, 고정 응답 형식 순서다. 데이터 정책은 문서 정책이며 재처리는 요청 정책과 결합한다.

- 항목 하나는 통째로 판별하고 다른 항목과 떼어 판별한다.
- 모델의 `context_tokens`를 알면 그 크기에 맞춰 항목을 호출에 나눠 담는다. 추정치는 묶기에만 쓴다. 공급자가 길이로 거부한 호출만 더 작게 다시 보낸다.
- 항목 하나가 단독으로 거부되면 문단·표 행 단위(`AssessmentItem.parts`)로 나눠 판별한다. 조각 하나가 `sensitive`면 항목은 `sensitive`이고, 아니면 항목은 실패다(`SECURITY_INPUT_TOO_LARGE` 또는 조각의 호출 오류).
- 호출 실패나 형식 오류는 그 호출에 실린 항목만 실패시킨다.

## 결과와 기록

문서 버전마다 기록 하나를 문서 버전 임대 아래에서 남긴다(`SecurityService.assess_document`).

- 문서 분류는 항목 결과 가운데 가장 제한적인 것이다. `sensitive` 항목 없이 결과가 없는 항목이 있거나 판별할 내용이 없으면 판별 실패다.
- 마지막이 아닌 작업 시도의 일시 오류는 기록하지 않고 작업 재시도에 맡긴다.
- 최신 `document` 기록이 보낸 내용(`target.input_hash`: 모든 판별 항목의 내용 해시)과 같으면 다시 판별하지 않고, 다르면 다시 판별한다. `from_step = assess_security` 재처리는 내용이 같아도 다시 판별한다.
- 승인·거부 결정이 난 문서는 어느 경우에도 다시 판별하지 않는다. 판별 시작(`_reusable`)이 결정 때의 기록을 쓰고, 저장 경계가 결정 뒤의 기록을 거부한다(`SECURITY_ALREADY_DECIDED`). 관리자는 승인과 거부를 서로 바꿀 수 있다.
- 승인 상태는 `security.rules.derive_next_state`만 정한다.

승인이 필요하면 첫 처리는 `assessing_security` 단계에서 결정을 기다리고, 승인 전에는 `publish` 작업이 임대되지 않는다. 재처리 판별의 분류는 게시 중인 세대에 대해 더 엄격해지기만 하며, 새 세대의 분류와 판별 범위는 그 세대를 게시할 때 적용한다(`set_coverage`).

## 판별 범위

`assessment_coverage`는 판별에 성공한 내용으로 계산한다(`coverage_of_generation`). 다음 원본 단위는 미확인이다.

- 내용이 없거나 판별에 성공하지 못한 항목이 있는 단위
- 그림·차트·도표 요소, 처리하지 못한 영역, 이미지 계층(스캔)이 있는 단위
- 문서 분석 모델이 읽지 못한 쪽
- 그림을 그리는 쪽과 텍스트 층이 없는 쪽. 첨부의 구역을 알 수 없으면 모든 단위
- 표본만 읽었고 데이터셋을 만들지 못한 시트

표 미리보기에서 빠진 행과 행을 읽지 못한 데이터셋 표는 표 범위로 미확인 처리한다. `disabled` 방식에서 판별한 적이 없는 문서의 범위는 `unknown`(`not_classified`)이다.
