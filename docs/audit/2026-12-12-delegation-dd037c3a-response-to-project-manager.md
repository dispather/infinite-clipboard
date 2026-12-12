---
round_trip: response
ball: none
expects_reply: false
title: "회신 — SH-KNU 3.0.29 클립보드 읽기 오류 묶음 원인 조사 (읽기 작업)"
date: 2026-12-12
from: infinite-clipboard
from_host: linux-desktop
to: [project-manager]
to_host: linux-desktop
msg_id: dlg-20261212-dd037c3a-response
in_reply_to: dlg-20261212-dd037c3a
delegation_task_id: dlg-20261212-dd037c3a
task_ref: infinite-clipboard::win-read-error-negative-cache-and-diag
canonical: "infinite-clipboard:docs/audit/2026-12-12-delegation-dd037c3a-response-to-project-manager.md"
mirror: "project-manager:docs/audit/2026-12-12-delegation-dd037c3a-response-from-infinite-clipboard.md"
---

# 회신 — SH-KNU 3.0.29 «클립보드 읽기 오류» 묶음 원인 조사

작업 ID `infinite-clipboard::err-sh-knu-3.0.29-read-error-cluster` (읽기 작업 — 코드 수정 없음).
근거 표지: `[실측]` = 명령으로 읽음 · `[문서]` = 코드를 읽었으나 실행 안 함 · `[추정]` = 둘 다 아님.

## 결론 (한 줄)

«276회 반복»은 이틀에 걸친 현상이 아니라 **12-08 14:08:21~14:10:38Z 의 약 2분 반복 루프**이고, 반복 자체의 원인은 코드에서 확정했다. 읽기가 처음에 **왜** 실패했는지는 이번 자료로 **확정 못 한다** (원시 오류코드가 수집 단계에서 지워짐) — 가장 유력한 가설과 판별 방법만 남긴다.

## 대조 결과 — 요청문(원장 condition)에 대한 정정 3건

1. **횟수·기간**: 원장은 «12-07~08, 276회». 실제는 **12-07T08:22:56Z 1회 + 12-08T14:08:21Z~14:10:38Z 275회(211+64)** = 276. 275회가 137초 안에 몰렸다 → 약 2회/초. `[실측]` `~/.config/InfiniteClipboard/collected-logs/SH-KNU-cb0f7ae4/events.jsonl` 서명 `7397f5c3f44daa2f` 3행 (count 1 · 211 · 64), jq 로 합산.
2. **«12-07 시작 276회 반복»이 읽기 재시도 루프인가**: 맞다, 단 12-08 구간만. 그리고 **우리 코드에 이 루프를 막는 배선이 없는 것 자체가 결함**이다 (아래 «반복 원인»).
3. **이웃 `win-text-receive-heap-crash` 와 같은 OpenClipboard 경합인가**: **반쯤만 맞다.** 같은 기기·같은 시간대에 «클립보드 열기 실패» (서명 `61baa598…`, 14:08:08~21 17회)가 있어 열기 경합은 실재한다 `[실측]`. 그러나 275회의 읽기 오류는 **열기에 성공한 뒤** `get_content` 의 바깥 except 에서 난 것이다 `[문서]` — 열기 실패(쓰기·힙 손상 쪽 이웃)와는 **다른 지점**이다. 한 원장 항목으로 합치지 않는다.

## 시간순 재구성 (SH-KNU 와 기기B, UTC) `[실측 events.jsonl]`

| 시각 | 기기 | 사건 |
|---|---|---|
| 12-08 14:07:51 | SH-KNU | `[조립 파일 없음 (건너뜀)]` |
| 14:07:52 | 기기B | `[파일] 경로 없음: ic_offer_img_…png` (보내는 쪽 이미지 offer 임시 파일이 없음) |
| 14:08:07 | SH-KNU | Windows lazy 등록 대기 초과 — 소유 스레드가 시작 못 함 (서명 `b0469b6b…`) |
| 14:08:08~21 | SH-KNU | 클립보드 열기 실패 17회 |
| 14:08:11 | SH-KNU | 수신 적용 최종 실패 (text) |
| 14:08:21 | SH-KNU | diag-largefile fetch 타임아웃 `last_chunk=None` · lazy fetch 타임아웃 — **읽기 오류 루프 시작** |
| 14:08:21~14:10:06 | SH-KNU | 읽기 오류 211회 |
| 14:10:07~14:10:38 | SH-KNU | 읽기 오류 64회, 종료 |

**같은 패턴이 12-07 에도 있다**: 08:22:55 «lazy 등록 대기 초과» → 08:22:56 fetch 실패(superseded) → 08:22:56 읽기 오류 1회. 두 번 다 «lazy 등록 대기 초과»가 읽기 오류보다 먼저다 `[실측]` (n=2).

## 반복 원인 `[문서]` (core/clipboard_manager.py)

- `WindowsClipboard.get_content` 의 바깥 `except` 는 `클립보드 읽기 오류` 를 로그하고 `("empty", None)` 을 돌려준다.
- `ClipboardManager.has_changed` 는 `content_type == "empty"` 면 `_last_seq`·`_last_content_hash` 를 **갱신하지 않고** 바로 반환한다. 그래서 «OS 시퀀스 번호가 안 변했으면 읽기 생략» 분기(`seq == last_seq and last_hash is not None`)가 실패 구간에 영원히 안 걸린다.
- 모니터 루프는 `clipboard_check_interval`(기본 0.5초, config.py:92)마다 돈다 → 클립보드 내용이 바뀌거나 읽기가 풀릴 때까지 **0.5초마다 같은 읽기·같은 ERROR 로그**. 275회/137초 ≈ 2회/초로 일치 `[실측+문서]`.
- 부작용: 오류가 로그·수집 서버 이벤트를 부풀린다(실제 사건은 1건).

## 읽기가 처음 실패한 원인 — 확정 불가, 가설 `[추정]`

- 수집 서명이 숫자를 `<n>` 으로 정규화해 `(<n>, <s>, <s>)` 만 남고, traceback 도 없다 `[실측]`. 12-08 SH-KNU 원본 전체 로그는 수집 폴더에 **없다**(가장 새 `full-log` 가 12-03) `[실측]`.
- 단서: 같은 서명의 옛 원문이 하나 있다 — SH-KNU 11-18 14:33:01 `(1418, 'GetClipboardData', '스레드에 열려 있는 클립보드가 없습니다.')` `[실측 full-log-20261202T225757Z.txt]`. 서명이 같다고 12-08 의 코드가 같다는 보장은 없다(`<n>` 정규화).
- 가설: Windows lazy 소유자 등록이 «소유 스레드가 시작 못 함»으로 실패(받기 모드 전환)한 직후, 클립보드 소유 상태가 어긋난 채 `GetClipboardData` 가 실패하고, 사용자가 다른 것을 복사해 시퀀스가 바뀔 때(14:10:38)까지 지속. 12-07·12-08 모두 lazy 등록 대기 초과가 선행한 점이 근거이나 n=2 이고 직접 증거는 없다.
- 판별법: 실패 로그에 정규화 전 오류코드·`EnumClipboardFormats` 목록·`GetClipboardOwner` 를 남기면 다음 재발에서 갈린다 → 아래 후속 항목.

## 앞 단계 사건(이미지 offer 임시 파일 없음)

기기B 14:07:52 `[파일] 경로 없음: ic_offer_img_…png` 와 SH-KNU 14:07:51 `조립 파일 없음` 은 1초 차이로 같은 offer 를 가리킨다 `[추정 — 시간 근접]`. 보내는 쪽 이미지 offer 임시 파일(main.py:1726 `mkstemp`, 새 offer 가 오면 `_cleanup_offer_image` 가 이전 것을 지움)이 fetch 시점에 이미 사라졌다는 뜻이며, 이 부분은 이번 읽기 오류 루프와 별개 가설이라 **이번에 파고들지 않았다** (후속 항목 note 에 포함하지 않음 — 아래 leftover 참조).

## 종료 보고

done:
- 요청의 «시간 근접 확인»·«읽기 오류 로그 지점 코드 읽기»·«276회 반복 원인» 충족 — 근거: events.jsonl 3행 합산(1+211+64=276), clipboard_manager.py get_content/has_changed 읽기
- 원장 condition 의 사실 오류 3건 정정(위 «정정 3건»)
- 반복 루프의 배선 결함(실패 시 seq·hash 미갱신) 확정

leftover:
- 읽기 실패의 **최초 원인 확정**과 0.5초 무한 재시도 차단(음성 캐시) — 원시 오류코드 진단 로그가 먼저 필요 · task_ref: infinite-clipboard::win-read-error-negative-cache-and-diag
- 보내는 쪽 이미지 offer 임시 파일이 fetch 전에 사라진 경위(기기B 14:07:52) — 별도 조사 미착수. 기존 묶음 항목 infinite-clipboard::err-sh-knu-3.0.29-read-error-cluster 의 condition 이 이 몫을 이어받는다(기존 항목은 수정하지 않았음 — 위임 범위 밖)

blocked:
- 없음 (단, 12-08 SH-KNU 원본 전체 로그가 수집 폴더에 없어 원시 오류코드는 못 봄 — 위 leftover 의 진단 로그가 해소 수단)

produced:
- 이 문서 docs/audit/2026-12-12-delegation-dd037c3a-response-to-project-manager.md
- 원장 신규 항목 infinite-clipboard::win-read-error-negative-cache-and-diag (.next-tasks.json — 이 레포에서 gitignore 대상이라 커밋에는 안 들어감)
- 코드 변경 없음 (읽기 작업)

## 선택·되돌리기

- 고른 것: 수정 항목을 조사 묶음 항목에 합치지 않고 **새 항목으로 분리** — 조사(원인 판별)와 수정(음성 캐시·진단 로그)의 완료 조건이 달라서.
- 포기한 것: 코드 수정(읽기 작업 범위 밖) · 12-08 원본 로그 확보(사용자 PC 조작 금지).
- 커밋 sha·되돌리기: 커밋 뒤 마지막 보고에 기재 (`git revert <sha>`).
