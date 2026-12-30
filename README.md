# TranslaCat Content

붙여넣은 글을 번역하는 독립 서비스다. [Docs #67](https://github.com/krumichan/CatPjt-TranslaCat-docs/issues/67)의 v1.0 계약을 따르며 [BE #106](https://github.com/krumichan/CatPjt-TranslaCat-be/issues/106)에서 구현과 Core 연동을 추적한다.

## 번역 요청 처리

```text
POST /api/v1/content/translations
  └─ FastAPI
       ├─ CoreSession           본문 수신 전 세션 확인
       ├─ translation.prepare   입력 검사, 개행 정규화, 구간과 묶음 계획
       └─ TranslationExecutor
            ├─ reserve          중복 판정과 비용 예약 후 세션 재확인
            ├─ record           발송 전 묶음별 실행 ID 기록
            ├─ dispatch         보호된 구간을 공용 AI에 전달
            ├─ settle           실행 ID별 사용량 정산
            └─ assemble         결과 검증, 원문 순서와 URL 복원
```

Python 3.11 이상과 FastAPI를 사용한다. `content.translation`과 `content.usage`는 표준 라이브러리만 사용하며 각각 공개한 인터페이스로만 접근한다. 서비스 내부에서 다른 모듈의 저장소를 직접 읽지 않는다.

## 연동 계약

`content.http_api.create_app(authenticate, execute)`에 `CoreSession`과 `TranslationExecutor`를 전달한다. 서버는 인증과 입력 대기를 포함한 30초 중 마지막 1초를 응답 준비에 남긴다. 묶음은 최대 두 개씩 처리하고 묶음별 기한은 남은 시간과 12초 중 작은 값이다.

- **예약** — `reserve(Claim)`이 비동기 컨텍스트 관리자를 반환한다. 서버 전용 키로 만든 입력 지문과 사용자별 요청 키를 먼저 대조한다. 새 요청만 `content.usage.decide`로 검사하며 예산·단가를 확인할 수 없으면 거부한다. 비용은 묶음별 토큰 상한과 단가로 계산한다. 판정과 예약을 같은 트랜잭션에서 완료한 뒤 외부 호출 전에 잠금을 해제한다.
- **실행** — `record(index)`가 발송 전에 기록한 실행 ID를 반환한다. `dispatch(ModelCall)`은 전용 권한으로 한 번만 호출한다. URL만 있는 구간은 보내지 않는다. 테스트의 AI 응답 형식은 `id`, `language`, `translation` 목록과 사용량을 가정한다. 실제 내부 API는 [AI #35](https://github.com/krumichan/CatPjt-TranslaCat-ai/issues/35)에서 대조한다.
- **정산** — 확정된 사용량만 기존 실행 ID로 정산한다. 응답 유실·시간 초과·취소 시 미결 발송 기록을 유지한다. 컨텍스트 종료 시 미발송이 확실한 예약만 해제한다. 원문·번역·사용자 토큰은 기록하지 않는다.

## 실행과 검증

`content.runtime:create_service`가 FastAPI 앱을 만든다. 기본 상태에서는 Core의 준비 확인과 탈퇴 경로만 등록한다. 전용 영속 볼륨, 서로 다른 방향 키, 예산과 AI 수락 조회 계약을 갖춘 뒤 번역을 활성화한다. 운영 설정과 복구 절차는 문서 저장소의 `repositories/content/docs/translation-operations.md`에 있다.

- **저장소** — 한 호스트의 모든 작업 프로세스가 같은 SQLite 파일을 사용한다. 접수 시 중복 확인과 예산 선점을 하나의 트랜잭션으로 묶는다. 본문·번역은 기록하지 않는다.
- **미결** — 응답을 받지 못하면 원래 실행 ID로 조회한다. 확정된 미수락만 예약을 해제한다. AI의 실행 ID 헤더와 조회 응답은 [AI #35](https://github.com/krumichan/CatPjt-TranslaCat-ai/issues/35)에서 공급 측 검증이 필요하다.
- **탈퇴** — 삭제 전용 키를 확인한 뒤 후속 발송을 차단한다. 실행이 끝나기 전에는 완료 응답을 보내지 않는다.
- **검증** — 격리한 공용 큐에서 `requirements.txt`를 준비하고 `python -B -m unittest discover -s tests -v`를 실행한다. 실제 사용자 데이터와 외부 제공자 키는 필요하지 않다. 운영 비용·성능은 [Docs #68](https://github.com/krumichan/CatPjt-TranslaCat-docs/issues/68)에서 확인한다.
