# 데이터와 API 계약

데이터 모델, 상태, 오류의 계약은 [계약 정의](../../reports/02-실무-문서RAG-계약-정의.md)가 기준이고, 요청 필드와 유효성 검사는 실행 중인 서버의 `/docs`가 기준이다. 경로 목록과 인증, iframe 연동은 [iframe·API 연동](../user-guide/03-integration.md)에 있다. 이 문서는 API 경계에서 지키는 것만 적는다.

## 요청

- 업무 요청에는 앞단이 넣는 요청 문맥(행위자, 역할, 허용 범위)이 있어야 한다. 문서의 접근은 요청마다 그 문맥으로 판정한다.
- 업로드(`POST /v1/ingest`)는 multipart이며 `file`, `context`와 선택 항목 `collection_id`, `tags`, `model_selection`, `document_policy`, `source_reading`, `page_ocr`, `conversation_id`, `allow_duplicate`를 받는다. 202로 접수하고 처리는 작업자가 한다. 같은 파일은 `allow_duplicate=true`가 아니면 409 `DUPLICATE_DOCUMENT`다.
- 질문(`POST /v1/runs`)은 202와 `run_id`를 돌려주고, `wait=true`면 결과를 기다린다. 검색, 표 질의, 계산은 실행 안의 도구로만 한다.
- 열람은 실행 밖에서도 직접 경로로 한다. 요소 보기(`GET /v1/documents/{id}/elements/{element_id}`, `read` 도구와 같은 `ReadView`), 원본 단위 목록(`.../source-units`), 원본 영역 이미지(`.../regions/{region_id}/image`), 원본 파일(`GET /v1/ingest/{id}/source`)이다. 직접 경로도 요청마다 접근을 판정하며, 원본 파일은 내용 접근과 별도의 원본 제공 판정을 쓴다. 승인 검토자는 승인 검토 경로로 요소, 원본 단위, 영역 이미지를 본다.

## 응답과 오류

- 문서, 작업, 실행은 UUID로 식별한다. 원본, 문서 모델 세대, 데이터셋, 게시(검색 색인)는 따로 저장한다.
- 오류 본문은 `error.code`, `message`, `request_id`, `category`, `retryable`이며, 있으면 `retry_after_ms`, `details`를 더한다. 코드와 분류의 목록은 `apps/api/errors.py`다.
- 없는 문서와 접근할 수 없는 문서는 같은 404다.
- 세션 요청의 GET 외 메서드는 `Origin`과 CSRF 토큰을 검증한다. iframe 토큰은 설정 API에 쓸 수 없다.

## 근거와 인용

답변의 인용은 `GET /v1/citations/{run_id}/{number}`로 연다. 열 때마다 접근과 문서의 승인 상태를 다시 확인한다. 원본 영역 이미지는 저장하지 않고 요청할 때 원본 파일에서 만든다(`ingestion/region_image.py`). PDF는 쪽을 그려 영역 상자로 자르고, 이미지 파일은 그 이미지를 쓰며, Office·HWP는 원본을 수집 때와 같은 코드로 다시 읽어 영역을 맞춘다. 서로 다른 그림이 같은 위치에 있으면 보여 주지 않는다. 영역 목록(`GET /v1/documents/{id}/regions`)은 영역을 저장하지 않아 `CAPABILITY_UNAVAILABLE`이다.

검색 품질은 `scripts/evaluate.py`로 잰다([검색 품질 평가](../user-guide/03-integration.md#검색-품질-평가)).
