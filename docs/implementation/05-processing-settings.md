# 파서 모델 설정

파서, 임베딩, LLM, 재순위 모델은 환경 변수가 아니라 모델 등록(설정 화면 또는 `/v1/model-providers`, `/v1/models`, `/v1/task-model-defaults`)에서 관리한다. 등록 순서와 작업 유형은 [첫 모델 설정](../user-guide/01-setup-build.md#7-첫-모델-설정)을 참고한다. 이 문서는 문서 파서(`document_parser`) 모델의 설정 키를 다룬다. 이전 PoC의 `PARSER_*`, `DEFAULT_OCR_POLICY`, `DEFAULT_DPI`, `MAX_PAGES` 등 환경 변수와 `server-settings.json`은 읽지 않는다.

## 공급자와 모델

공급자 종류 `upstage` 또는 `paddle_vl`로 연결을 만들고 모델 유형 `document_parser`로 모델을 등록한다. 공급자 모델 이름은 파서 요청의 모델 값이다. 작업 유형 `layout_analysis`의 기본 모델로 지정하면 문서 처리에 사용한다. 지정된 파서가 없거나 문서 정책상 사용할 수 없으면 텍스트 층의 글자와 표만 추출하고 경고를 남긴다.

| 공급자 | 인증 정보 | 형식 | 요청 |
|---|---|---|---|
| `upstage` | 필요 | PDF, HWP, HWPX, XLSX, PPTX, XLS, PPT | `{주소}/document-digitization`. HWP·HWPX와 100쪽 초과 PDF는 비동기(`/async`) |
| `paddle_vl` | 선택 | PDF, PNG, JPEG | `{주소}{endpoint_path}`(기본 `/ocr/vl/layout-parsing`) |

## 설정 키

모델 설정(JSON)에는 다음 키만 넣을 수 있다. 다른 키나 다른 타입은 등록할 때 거부한다.

| 키 | 타입 | 의미 |
|---|---|---|
| `mode` | 문자열 | Upstage 요청의 `mode` 값(예: `enhanced`). 지정하지 않으면 빈 값을 보낸다. `paddle_vl`은 사용하지 않는다. |
| `options` | 문자열 | 추가 요청 항목. `key=value`를 세미콜론으로 구분한다. 예: `coordinates=true;words=false` |
| `sync_timeout` | 정수(초) | 동기 요청 제한 시간(기본 900) |

`options` 규칙:

- 키는 영문자로 시작하는 영숫자·밑줄이다. 빈 값, 중복 키, 공통 필드(`model`, `mode`, `document`, `ocr`, `dpi`, `api_key`, `authorization`, `base_url`)는 거부한다.
- 값에 세미콜론이 있으면 항목 전체를 큰따옴표로 감싸고 큰따옴표는 두 번 써서 이스케이프한다.
- 인증 정보는 `options`가 아니라 공급자 연결에 둔다.
- `paddle_vl`: `endpoint_path`(요청 경로), `image_timeout_seconds`(이미지 요청 제한, 1~3,600초, 기본 90, `sync_timeout` 이하로 적용)는 어댑터가 사용한다. 나머지 값은 JSON으로 읽을 수 있으면 JSON 값으로, 아니면 문자열로 요청에 넣는다. 이미지 단독 분석에서는 `useOcrForImageBlock`, `useChartRecognition`을 지정하지 않으면 `true`로 보낸다.

외부 요청 한 번의 제한 시간 90초와 비동기 작업 대기 900초는 코드의 고정값이다. 동기 요청이 시간 초과되면 접수 여부를 알 수 없으므로 자동으로 다시 보내지 않는다. 파서나 프록시 자체의 시간 제한은 별도로 확인한다.

설정을 바꾸면 모델 버전이 바뀌고 이후 처리에 적용된다. 이미 처리한 문서는 재처리해야 반영된다. 실제 지원 옵션은 각 파서 API의 계약을 따른다.
