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
