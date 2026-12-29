# 지식 문서 허브 · DocumentIndexer

문서를 등록하고 보안 판별·승인을 거쳐 검색과 문서 기반 질문에 사용하는 서비스입니다. 한 이미지에서 API(웹 포함), `ingest-worker`(문서 처리), `run-worker`(질문 실행)를 실행하고 PostgreSQL에 상태를 저장합니다. Qdrant는 선택 사항이며 없으면 키워드 검색만 사용합니다. 문서 분석·이미지 분석·임베딩·LLM·재순위 모델은 환경 변수가 아니라 실행 후 설정 화면에서 등록합니다.

## 개발 실행

Python 3.12, `uv`, Node.js 22.12 이상과 npm, Docker Compose가 필요합니다.

```sh
make setup      # 의존성 설치, .env 생성
make dev-db     # 개발용 PostgreSQL (127.0.0.1:5432)
```

`.env`는 예제 값 그대로 개발 DB와 개발용 요청 문맥(`INDEXER_DEV_ACTOR`)을 사용합니다. 각각 다른 터미널에서 실행합니다.

```sh
make build && make run   # API와 웹 (127.0.0.1:8000)
make ingest-worker
make run-worker
```

[웹 화면](http://127.0.0.1:8000/)의 **설정**에서 모델을 등록한 뒤 문서를 올립니다. [API 문서](http://127.0.0.1:8000/docs) · [상태 확인](http://127.0.0.1:8000/health) · 검사는 `make check`

## 문서

- [설정·실행·운영](docs/user-guide/01-setup-build.md): 개발 환경, 운영 배포, 앞단 프록시 요구 사항, 첫 모델 설정, 업그레이드와 백업
- [웹 사용법](docs/user-guide/02-web-usage.md)
- [iframe·API 연동](docs/user-guide/03-integration.md)
- [저장 구조](docs/implementation/03-storage-operations.md) · [문서 분석 모델 설정](docs/implementation/05-processing-settings.md) · [외부 구성요소](external_tools.md)
- [설계 원칙](initial_design.md) · [구현 문서](docs/implementation/README.md)

운영 배포에는 사용자를 인증하고 요청 문맥을 넣는 앞단 프록시가 필요하며, 현재 저장소에는 포함되어 있지 않습니다.
