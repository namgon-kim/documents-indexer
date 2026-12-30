# 외부 구성요소와 연결 계약

모델 공급자와 모델은 실행 후 설정 화면의 모델 등록에서 지정한다. 연결 가능 여부, 모델 사용 권한, 데이터 처리 조건과 대상 문서의 검색 품질은 배포 환경에서 확인한다. [첫 모델 설정](docs/user-guide/01-setup-build.md#7-첫-모델-설정)

| 영역 | 현재 구성 | 역할과 경계 |
|---|---|---|
| 상태 저장 | PostgreSQL 17 | 문서, 작업 대기열, 보안 판별, 질문 실행, 모델 등록, 키워드 색인. 필수(`INDEXER_DATABASE_URL`) |
| 문서 분석 | 공급자 종류 `upstage`(Upstage Document Parse), `paddle_vl`(PaddleOCR-VL) | `layout_analysis` 작업의 `document_parser` 모델. 없으면 텍스트와 표만 추출한다. [문서 분석 모델 설정](docs/implementation/05-processing-settings.md) |
| LLM | `openai_compatible`의 `llm` 모델, `{주소}/chat/completions` | 보안 판별(`security_assessment`), 질문 분석(`agent_reasoning`), 답변(`answer_generation`) |
| 임베딩 | `openai_compatible`의 `embedding` 모델, `{주소}/embeddings` | 모델 설정의 `document_model`, `query_model`, `dimension_count`. Qdrant가 있을 때만 사용 |
| 벡터 저장 | Qdrant(선택, `INDEXER_QDRANT_URL`) | 임베딩 공간마다 `rep_<해시>` 컬렉션. 인증이 필요한 Qdrant는 지원하지 않는다. 개발 Compose는 `qdrant/qdrant:v1.19.1`. 벡터만으로 문서와 게시 상태를 복원할 수 없다. |
| 키워드 검색 | PostgreSQL `tsvector`(`search.lexical`) | 게시본의 표현을 색인한다. 한국어 형태소 분석의 품질은 별도 평가 대상이다. |
| 재순위 | 공급자 종류 `cohere`, `{주소}/rerank` | `reranking` 기본 모델이 없으면 생략 |
| 직접 추출 | pyhwp(`hwp5proc`), openpyxl, python-docx, python-pptx, pypdf, pypdfium2, Docling(PDF 레이아웃·표 구조 모델, CPU용 torch), refinedoc(반복 줄 감지), LibreOffice(DOC·XLS·PPT 변환) | 직접 추출 라이브러리는 운영 이미지에 포함. LibreOffice는 격리된 `converter` 이미지에만 설치하며 로컬에서는 `make dev-converter`로 실행한다. |
| 프레임워크 | FastAPI, LangGraph | API, 질문 실행 그래프 |
| 웹 | React, TypeScript, Vite | 독립 화면과 iframe 경로. 운영 이미지에서는 빌드된 정적 파일을 API가 제공한다. |
| 앞단 프록시 | 미포함(D-01) | 사용자 인증, 요청 문맥 주입, HTTPS 종료. [요구 사항](docs/user-guide/01-setup-build.md#요청-문맥과-앞단-프록시) |

공급자 연결마다 주소와 인증 정보를 따로 둔다. 주소는 프록시여도 되지만 해당 API 계약을 지원해야 한다. 연결 검증은 `openai_compatible`만 `{주소}/models`를 호출하며 나머지는 설정 형식만 확인한다. 데이터 위치가 `external`인 연결은 `external_transfer: denied`인 문서와 요청에 사용하지 않는다.

특정 상용 모델이나 DB가 이 프로젝트의 문서에서 우수하다는 비교 결과는 아직 없다.
