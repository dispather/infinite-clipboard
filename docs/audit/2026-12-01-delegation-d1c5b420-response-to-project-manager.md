---
round_trip: response
ball: project-manager
expects_reply: false
disposition: done-in-reply
title: "회신 — 오류 서명 정규화 UUID 쪼개짐 수정 (infinite-clipboard::error-events-uuid-signature-split)"
date: 2026-12-01
from: infinite-clipboard
from_host: linux-desktop
to: [project-manager]
msg_id: dlg-20261201-d1c5b420-response
in_reply_to: dlg-20261201-d1c5b420
delegation_task_id: dlg-20261201-d1c5b420
task_ref: infinite-clipboard::error-events-uuid-signature-split
---

# 회신 — 오류 서명 정규화 UUID 쪼개짐 수정

## 무엇을 했나

- 재현 [실측]: 수정 전 `normalize_head("… 미제공(→fallback): 3f2a9c1b-0d4e-4ac8-9f12-ad34567890ab")` → `…: <id>-<n>d<n>e-<n>ac<n>-<n>f<n>-<id>`. 요청 문서의 진단과 같다(평문 hex 갈래가 UUID 앞 8자리를 먼저 먹는다).
- 수정 (`core/error_events.py`): UUID 전용 패턴 `_RE_UUID = \b[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\b` 를 두고 `_RE_HEXID` 보다 먼저 치환한다. `_RE_HEXID` 에서는 쓰이지 않던 UUID 갈래를 지웠다(평문 hex 6자 이상 갈래만 남김).
  - 고른 것: 요청서의 두 안 중 «전용 패턴을 따로 먼저 sub». 이유는 형식을 정확히 지정할 수 있기 때문이다. 8-4-4-4-12 가 아닌 하이픈 hex 는 예전처럼 처리된다.
  - 포기한 것: 기존 갈래의 순서만 바꾸는 안. 그 갈래 `[0-9a-fA-F-]{27,}` 는 하이픈이 연속된 임의 문자열도 먹을 만큼 느슨하다.
- 테스트 (`tests/test_error_events.py`) 6건 추가: UUID 소문자·대문자·숫자만 3종, 서로 다른 UUID → 같은 서명, UUID·짧은 hex·숫자·버전 혼합, 형식이 어긋난 UUID 유사 문자열.
- 검증 [실측]: 수정 전에는 같은 입력이 위처럼 쪼개졌다(대조군). 수정 뒤 `pytest tests/test_error_events.py` 27 passed, 전체 `pytest` 711 passed · 77 skipped · 0 failed.

## 서명이 바뀌는 항목 (원장 반영은 조율자 몫)

worktree 에서는 `.next-tasks.json` 을 고치지 말라는 지시가 있어 원장에 직접 달지 않았다. 아래 값을 조율자가 달아 주면 된다.

- 수집 파일 전수 확인 [실측]: `~/.config/InfiniteClipboard/collected-logs/*/events*.jsonl` 4개 파일(기기 4대)을 확인했다. head 에 UUID 조각(`<id>-<n>`)이 든 서명은 정확히 3개이고, 모두 `core.lazy_win` WARNING (Windows 기기 1대)이다. 원장 항목 `infinite-clipboard::win-lazy-fetch-unprovided-fallback` 의 서명 3개(`0dd091ce011d8e91` · `2d1223dc8acc37f9` · `7561dce5da055eed`)와 같다. 그 밖에 UUID 조각이 든 서명은 없다.
  - 양성 대조: 같은 스캔이 알려진 서명 3개를 모두 찾았다. 옛 head 로 `make_signature` 를 다시 계산하면 `7561dce5da055eed` 가 그대로 나온다.
- 원장 grep [실측]: 본 체크아웃 `.next-tasks.json` 에서 `<id>-<n>` 은 이 작업 항목의 condition(1곳)에만 있다.
- **새 서명** [실측]: `make_signature("WARNING", "core.lazy_win", "Windows lazy fetch 실패 — 미제공(→fallback): <id>")` = **`1f2c61d6f8dd5e42`**. 이 값을 win-lazy-fetch 항목 signatures 에 옛 3개와 함께 단다. 구판 기기는 릴리스 전까지 옛 서명을 계속 보낸다.

### 보정 — 형제 위임 dlg-20261201-caf2293c 와 겹침 (처리 중 도착)

같은 날 win-lazy-fetch 항목이 별도 위임(`dlg-20261201-caf2293c`)으로 분배됐다. 그 항목의 condition 에는 «예외 메시지에 타입이 안 남는 것도 같이 고칠 것({type(e).__name__}…)»이 들어 있다. 그 수정이 들어가면 경고 문구 자체가 바뀌어 서명이 **한 번 더** 바뀐다. 따라서 위 `1f2c61d6f8dd5e42` 는 «이 커밋만 들어간 판본»의 서명이다.
- 예: 문구가 `…: {type(e).__name__}: {e}` 가 되면 head 는 `…: KeyError: <id>` 이고 서명은 `4639ff00be3bc05c` 다. 예외 타입이 KeyError 라는 것과 문구 모양은 [추정]이고, 그쪽 구현을 보기 전에는 확정할 수 없다.
- 조율자 할 일: 두 브랜치를 머지한 뒤 실제 문구로 `make_signature("WARNING", "core.lazy_win", normalize_head(<새 문구 예시>))` 를 한 번 계산한다. 그 값을 signatures 에 단다. 두 수정이 같은 릴리스에 실리면 `1f2c61d6…` 는 기기에서 실제로 나오지 않는다.

## 근거 명령

```
grep -n "_RE_UUID\|_RE_HEXID" core/error_events.py     → _RE_UUID 정의·sub, _RE_HEXID 는 평문 hex 갈래만
python3 (glob collected-logs/*/events*.jsonl, head 에 "<id>-<n>" 포함 수집) → files 4 · uuid-fragment distinct 3 (0dd091ce…, 2d1223dc…, 7561dce5…)
jq '.tasks[]|select(pending|in_progress|reserved)|select(title+task_ref test "릴리스|release|3\.0\.2[4-9]")' .next-tasks.json → 1건(ledger-fixed-in-stamp, 운영 규칙 항목 — 릴리스 항목 아님)
python -m pytest -q → 711 passed, 77 skipped, 0 failed
```

## 종료 보고

done:
- UUID 가 든 메시지가 UUID 마다 다른 서명이 되던 결함을 고쳤다 — 커밋 `963fb5a` (`core/error_events.py`, `tests/test_error_events.py`)
- UUID·짧은 hex·숫자가 섞인 단위 테스트 6건 추가, 전체 pytest 711 passed / 0 failed
- 영향 서명 조사: 수집 파일 4개 전수에서 UUID 조각 서명 3개, 모두 win-lazy-fetch 항목 소속. 새 서명 `1f2c61d6f8dd5e42` 를 미리 계산했다(위 절)

leftover:
- 원장 항목 `infinite-clipboard::win-lazy-fetch-unprovided-fallback` 의 signatures 에 새 서명 `1f2c61d6f8dd5e42` 를 추가해야 한다. worktree 원장 편집 금지라 못 했다. 기존 항목 수정이라 새 task 가 아니다 · task_ref: infinite-clipboard::win-lazy-fetch-unprovided-fallback
  ⛳착수: 두 브랜치(이 브랜치 · dlg-20261201-caf2293c) 머지 뒤 실제 경고 문구로 새 서명을 다시 계산해 그 항목 signatures 에 append(옛 3개 유지). caf2293c 가 문구를 안 바꿨으면 `1f2c61d6f8dd5e42`
- 수정이 기기에 퍼지려면 릴리스가 필요하다(사람 승인). 원장 pending 에 릴리스 항목이 없었다(제목·task_ref 에서 «릴리스|release|3.0.24~29» grep, 0건) · task_ref: infinite-clipboard::release-error-events-uuid-fix
  ⛳착수: 다음 릴리스(3.0.24 이상)에 커밋 `963fb5a` 포함 → 배포 뒤 win-lazy-fetch 계열이 새 서명 `1f2c61d6f8dd5e42` 하나로 모이는지 다음 수집 회차에서 확인

blocked:
- 없음

produced:
- 커밋 `963fb5a` — fix(error_events): mask full UUID before plain-hex ids (되돌리려면 `git revert 963fb5a`)
- 이 회신 문서 `docs/audit/2026-12-01-delegation-d1c5b420-response-to-project-manager.md` 와 요청 사본 종결 스탬프(회신 커밋)
