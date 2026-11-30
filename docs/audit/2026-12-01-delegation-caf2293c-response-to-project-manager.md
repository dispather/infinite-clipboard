---
round_trip: response
title: "회신 — win-lazy-fetch-unprovided-fallback: 결함 아님(grace peek 정상 경로) + 로그 수준 결함 수정"
date: 2026-12-01
from: infinite-clipboard
to: [project-manager]
msg_id: dlg-20261201-caf2293c-response
in_reply_to: dlg-20261201-caf2293c
delegation_task_id: dlg-20261201-caf2293c
disposition: done-in-reply
expects_reply: false
ball: none
---

# 회신 — infinite-clipboard::win-lazy-fetch-unprovided-fallback

## 결론

- 3.0.23 Windows 기기 1대의 11-30 08:29~08:36Z 경고 8건(서명 3개)은 **fetch 실패가 아니라 grace 가드의 정상 보류**다 `[추정 — 시각·문자열 형태 일치, 아래 근거]`.
  등록 직후(기본 `fetch_grace_seconds=2.0`) 들어온 OS 셸 peek 을 `_provider_fetch` 가 `_GracePeek(offer_id)` 로 거부하고, provider 가 이를 다른 예외와 똑같이 «lazy fetch 실패 — 미제공(→fallback)» WARNING 으로 남겼다. 진짜 paste 는 그 뒤 콜백을 다시 부른다(캐시를 채우지 않음) `[문서]`.
- **결함은 로그 수준**: 정상 경로가 WARNING 이라 오류 수집에 올라갔고, 예외 문자열이 offer_id 뿐이라 원인도 안 보였다. 수정함(커밋 `be4028a`).

## 근거

1. 시각 대조 `[실측]` — 서버 PC 로그의 offer 수신 시각과 그 기기 경고 시각(수집 events 의 `first_ts`)이 세 번 모두 1초 안:
   - offer 08:29:33.587Z → 경고 08:29:34Z (count 2)
   - offer 08:36:19.326Z → 경고 08:36:19Z (count 3)
   - offer 08:36:22.336Z → 경고 08:36:22Z (count 3)
   셋 다 같은 발신 PC 의 새 offer(이전 offer supersede) 직후다. 네트워크 fetch 라면 최소 왕복이 걸리고 실패도 `FetchFailure` 의 timeout(≥30s)·offline 문구로 나온다.
2. 예외 문자열 형태 `[문서]` — 로그의 `{e}` 가 맨 UUID 하나. `FetchFailure` 는 모두 한국어 detail(«알 수 없는 offer: …» 등)을 가지고, `KeyError(offer_id)` 는 따옴표가 붙는다. 맨 UUID 를 내는 예외는 `main.py` `_provider_fetch` 의 `raise _GracePeek(offer_id)` 하나다.
3. count 2/3/3 은 offer 하나에 셸이 여러 포맷을 peek 한 것과 맞는다 `[추정]`.
4. 사용자 영향 `[문서]` — grace 경로는 `_provider_fetch` 에서 `_notify`(«받기 실패» 알림) 전에 re-raise 되고 `_add_receivable` 도 부르지 않는다. 즉 «받기 폴더로 감»은 이 경로에서 생기지 않는다.

## 정정 (항목 원문 대비 3건)

1. 원문의 `KeyError(offer_id)` 류 «그 offer 를 모름» `[추정]` → 실제는 `_GracePeek(offer_id)` (위 근거 2).
2. «사용자 체감: 붙여넣기 대신 받기 폴더로 감» 전제는 근거가 없다 — 제목의 «→fallback» 은 사용자 제보가 아니라 로그 문구에서 왔다. grace 경로는 알림도 받기 목록도 만들지 않는다(위 근거 4).
3. 요청 ① «그 기기 원시 로그에서 앞뒤 줄 확인»은 **하지 못했다** — 수집된 그 기기 전체 로그는 11-27 것뿐이다. 그래서 판정은 `[추정]` 이고, 대신 이번 수정이 다음 발생을 스스로 가르게 했다: grace peek 은 이제 INFO(수집 대상 WARNING+ 밖), 진짜 실패는 WARNING + 예외 타입명.

## 고른 것 · 포기한 것

- 골랐다: 조건의 «결함이면 수정 + 회귀 테스트» 분기 — 사건 자체는 정상이나 로그 수준이 결함이라 고칠 대상이 있었다. 원문의 «예외 타입 남기기»도 같이 했다.
- 포기했다: «정상 경로 → cancelled + 서명 유지(ignored)» 분기 — 서명을 ignored 로 묶으면 같은 문구의 **진짜** fetch 실패도 묻힌다.
- 되돌리려면: `git revert be4028a`.

## 수정 내용 (`be4028a`)

- `core/lazy_clipboard.py`: `GracePeek` 기반 예외 + `log_fetch_exception(log, backend, outcome, e)` (GracePeek → INFO «lazy fetch 보류 — grace peek(정상…)», 그 외 → WARNING «lazy fetch 실패 — <outcome>(→fallback): <Type>: <msg>») + `fetch_error_text`.
- `main.py`: `_GracePeek` 이 `GracePeek` 하위.
- `core/lazy_win.py`·`lazy_mac.py`·`lazy_x11.py`·`lazy_wayland.py`: 공통 헬퍼 사용 (Windows 만이 아니라 네 provider 모두 같은 결함이었다).
- `tests/test_lazy_fetch_log_level.py` 8건: GracePeek→INFO, KeyError/RuntimeError→WARNING+타입명, 네 provider 소스가 헬퍼를 쓰는지.

## 조율자에게 (원장 처리 제안)

- 이 항목은 `completed`, 서명 3개는 이 항목에 그대로 두고 `fixed_in` 을 이 커밋이 실리는 릴리스 버전으로. `scripts/log_triage.py` 는 `completed + fixed_in` 이면 그 버전 이상에서 재발 시 regression, 없으면 gone 으로 스스로 판정한다 `[문서]`. 3.0.23 기기에서는 업데이트 전까지 같은 서명이 계속 오며 그건 예상된 것이다(재오픈 사유 아님).
- 서명이 3개로 갈린 정규화 결함은 별건(`infinite-clipboard::error-events-uuid-signature-split`) — 이번 수정 뒤엔 이 경로가 WARNING 을 안 내므로 그 항목의 재현 사례로는 더 이상 쓸 수 없다.

## 종료 보고

done:
- 원인 판정(결함 아님 — grace peek 정상 보류, 로그 수준 결함) — 근거: 서버 로그 offer 시각 ↔ 수집 events `first_ts` 3/3 1초 안 대조, `main.py` `_provider_fetch`/`FetchFailure` 문구 대조
- 로그 수준 수정 + 예외 타입명 — 커밋 `be4028a` (6개 소스 + 테스트 1개)
- 회귀 테스트 — `tests/test_lazy_fetch_log_level.py` 8 passed; 양성 대조: HEAD 판본 네 provider 모두 헬퍼 0·직접 문구 1 → 소스 검사 실패 확인
- 전체 스위트 `python -m pytest -q` → 713 passed, 0 failed, 77 skipped; win/mac 모듈은 `py_compile` 통과(이 환경에서 import 불가라 문법만)
leftover:
- 다음 릴리스 발행 때 이 항목에 `fixed_in` 기입 — 이 세션은 원장·릴리스를 만지지 않는다. 기입 전에는 log_triage 가 `no_fixed_in` 으로 회귀 판정을 못 한다 · task_ref: infinite-clipboard::win-lazy-fetch-grace-peek-fixed-in
  (원장에 `infinite-clipboard::ledger-fixed-in-stamp` 가 있다고 편집 훅이 알렸다 — 이 세션은 원장을 읽지 않았다. 릴리스 때 fixed_in 을 일괄 찍는 항목이면 이 제안 대신 그쪽에 이 항목을 덧붙일 것)
  ⛳착수: 이 커밋이 실린 첫 릴리스 태그를 확인하고 원장 `infinite-clipboard::win-lazy-fetch-unprovided-fallback` 을 completed + fixed_in=<그 버전> 으로 전이(서명 3개 유지)
blocked:
- 없음
produced:
- 커밋 `be4028a` — `core/lazy_clipboard.py`, `core/lazy_{win,mac,x11,wayland}.py`, `main.py`, `tests/test_lazy_fetch_log_level.py`
- 이 회신 문서 + 요청 사본 종결 스탬프 (docs 커밋)
