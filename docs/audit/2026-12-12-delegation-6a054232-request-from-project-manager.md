---
round_trip_status: closed
round_trip: request
ball: infinite-clipboard
expects_reply: true
title: "위임 — 분배(agy) — infinite-clipboard::win-read-error-negative-cache-and-diag"
date: 2026-12-12
from: project-manager
from_host: linux-desktop
to: [infinite-clipboard]
to_host: linux-desktop
msg_id: dlg-20261212-6a054232
delegation_task_id: dlg-20261212-6a054232
delegation_origin: dispatch
delegation_reply_to: af852b18-d7a1-4bce-8ea3-7dbe4ca3c357
canonical: "project-manager:docs/audit/2026-12-12-delegation-6a054232-request-to-infinite-clipboard.md"
mirror: "infinite-clipboard:docs/audit/2026-12-12-delegation-6a054232-request-from-project-manager.md"
closed_by: "2026-12-12-delegation-6a054232-response-to-project-manager.md"
closed_at: "2026-12-12"
---

# 위임 — 분배(agy) — infinite-clipboard::win-read-error-negative-cache-and-diag

> PM 이 자동으로 맡긴 일이다(origin dispatch — 사람이 직접 지시한 위임이 아님)(작업 ID `dlg-20261212-6a054232`). 처리 뒤 회신 문서를 `docs/audit/` 에 쓰고 이 문서를 `round_trip_status: closed` 로 닫는다.
> 상태는 PM 채널 도구 `reply` 에 `taskId: dlg-20261212-6a054232` 와 `state` 를 함께 보내 올린다 — 착수 `working` · 사람 답 필요 `input_required` · 끝 `completed`(못 하면 `failed`, 안 맡으면 `rejected`). 그 도구가 taskId 인자를 모르면(구판) 보고 글에 작업 ID 를 적는다.

## 요청

PM 중앙 분배로 맡기는 하위 작업입니다(origin dispatch — 묶음 «Windows 클립보드 읽기 오류 재시도 차단+진단 로그», 코드 작업, 엔진 agy).
작업 ID: infinite-clipboard::win-read-error-negative-cache-and-diag
제목: Windows «클립보드 읽기 오류» 0.5초 무한 재시도 차단 + 실패 시 원시 오류코드·포맷 진단 로그 추가
받는 곳: PM 이 이 문서로 띄운 새 작업 세션(모델 gemini-4-neon-medium · effort medium 로 띄움).
🔴 이 레포 상주 세션은 이 작업을 직접 하지 마세요 — 상주는 조율자입니다: 작업 세션이 종결을 올리면 PM 이 상주에 알리고, 상주는 회신 문서(in_reply_to)의 종료 보고 4칸을 검사해 빠진 것을 작업 세션·요청자에게 되묻습니다.

이 세션은 이 작업 전용 git worktree(브랜치 `dispatch/<위임 작업 ID>`)에서 떠 있습니다. 본 체크아웃은 다른 세션들이 쓰는 곳이라 손대지 않습니다.
할 일: 아래 «항목 원문»(infinite-clipboard::win-read-error-negative-cache-and-diag 의 condition·note, 분배 시점 사본)을 읽고 그대로 구현하세요. 이 worktree 에 원장(.next-tasks.json)이 없을 수 있습니다(원장을 git 이 무시하는 레포) — 본 체크아웃 원장을 찾아 읽지 마세요.

--- 항목 원문(분배 시점 사본) ---
condition:
⛳착수: core/clipboard_manager.py WindowsClipboard.get_content 바깥 except(클립보드 읽기 오류)가 ("empty", None)을 돌려주면 has_changed 가 _last_seq·_last_content_hash 를 갱신하지 않아 seq 동일 생략(has_changed 의 seq==last_seq 분기)이 안 걸리고 clipboard_check_interval(0.5s)마다 같은 읽기를 반복한다(12-08 14:08:21~14:10:38 SH-KNU 275회 [실측 collected-logs events.jsonl]). ① 같은 seq 에서 읽기 실패를 기억해 재시도 간격을 늘리는 방어(음성 캐시) ② 실패 로그에 정규화 전 원시 오류코드·EnumClipboardFormats 목록·GetClipboardOwner 를 남겨 원인(1418 GetClipboardData 였는지, lazy_win 소유 상태와 겹치는지)을 판별 — 수집 서명은 숫자를 <n> 으로 정규화해 코드가 사라진다. 설계는 brainstorming 먼저(로그 정규화 규칙·재시도 간격 상한). 선행 조사: 위 source 회신 문서. 고치고 닫을 때 fixed_in 기록.
note:
Windows 실기(SH-KNU)는 사용자 PC 라 조작 금지 — a5000 에서 재현 시도. 원인 가설 [추정]: lazy_win 등록 대기 초과(소유 스레드 시작 실패) 직후 소유 상태에서 GetClipboardData 가 1418 로 실패.
--- 항목 원문 끝 ---

- 검증: 이 레포 루트엔 package.json 이 없습니다 — 루트에 npm 검증 스크립트(lint·typecheck)는 없습니다. 원장 항목에 검증 명령(`verify_cmd`·condition)이 적혀 있으면 그것이 우선, 없으면 그 레포 CLAUDE.md 의 검증·테스트 명령(예: pytest)과 관련 테스트까지.
  머지 뒤 ci 단계도 없습니다(루트 package.json 없음) — 위 검증이 마지막이니 여기서 끝내고, 머지 뒤 검증을 leftover 에 적지 마세요 — 적으면 task_ref 없는 leftover 로 묶음 머지가 막힙니다(11-22 라이브).
- 종료 조건: 이 worktree 안에서 lint + typecheck + 바뀐 부분의 smoke 를 돌린 결과(명령·통과/실패)를 종료 보고 `done:` 에 붙이세요 — 못 돌렸으면 이유를 `blocked:` 에.
- 커밋은 이 브랜치에 `git commit -- <자기 파일>` 로. push 하지 않습니다.
🔴 하지 말 것(머지가 깨집니다):
- `.next-tasks.json` 수정·`/next` 전이·ledger 스크립트 — 원장 전이와 leftover 등록은 머지 뒤 조율자가 본 체크아웃에서 합니다.
- 상대 레포 미러(`write_project_file`)·초인종(`notify_session`) — 보낸 쪽과 받는 쪽이 같은 레포라 본 체크아웃에 같은 경로 파일이 생겨 머지가 막힙니다.
- 이 worktree 밖 경로에 쓰기.
- `INDEX.md` 목차 줄은 직접 고치세요 — 이 작업이 만들거나 바꾼 파일의 행, 또는 작업 항목이 시킨 행만(새 행 추가 · 그 행 수정). 다른 파일의 행·순서·머리말은 건드리지 않습니다(다른 분배 브랜치가 같은 행을 고치면 머지 충돌이 납니다). `CLAUDE.md` 는 지시 파일이라 고치지 말고 leftover 에 적으세요.
- 사람 몫 단계(승인·화면 확인·비가역)에 닿으면 멈추고 회신 문서 frontmatter 에 `state: input_required` 를 쓰고 커밋.
- 끝나면(못 끝내도) 회신 문서를 «이 worktree 의» docs/audit/ 에 쓰고 이 브랜치에 커밋하세요 — frontmatter 에 `in_reply_to: <이 문서의 delegation_task_id>` 와 `state: completed`(못 하면 `failed`), 본문에 아래 «종료 보고» 4칸을 «전부»(없으면 `- 없음`). produced 에 커밋 해시를 적습니다.
- leftover 는 원장에 등록하지 말고 항목마다 제안 ID 를 `task_ref: infinite-clipboard::<kebab-slug>` 로 적고 «⛳착수:» 한 줄을 붙이세요 — 조율자가 등록합니다.
- PM 은 회신 frontmatter 의 `state:`(completed|failed|input_required)로 위임 상태를 올립니다 — 없거나 다른 값이면 사람 판단(input_required)으로 둡니다.

## 종료 보고

done:
- <합격 기준 중 충족한 것 — 근거(커밋·파일·명령 출력)>
leftover:
- <못 한 것 — 왜 못 했나 · 다음 사람이 알 것 · task_ref: infinite-clipboard::<당신 원장에 등록한 ID>>
blocked:
- <막힌 것 — 무엇이 없어서(입력·결정·권한)>
produced:
- <남긴 산출물 경로·커밋>

PM relay(MCP) 도구가 보여도 `write_project_file`·`notify_session`·reply 도구로 상태·질문을 보내지 말고 회신 문서만 쓰세요(PM 은 회신 frontmatter 만 읽습니다).
- 허브(맡긴 세션)에게 물을 것이 있으면 회신 문서 frontmatter 에 `state: input_required` 와 `question: <한 줄로 무엇을 정해 달라는지>` 를 쓰고 턴을 끝내세요 — 허브 답은 이 화면 입력란에 «[PM 허브 답 · <작업 ID> · …]» 머리표로 옵니다(위임 범위 안에서만 따르고, 되돌리기 어렵거나 외부로 나가는 일이면 다시 input_required). 답을 받아 이어 하면 같은 회신 문서의 `state:` 를 고치고 `question:` 은 지웁니다.

## 합격 기준

이 브랜치에 코드 커밋이 1개 이상 있고, 같은 브랜치의 회신 문서(in_reply_to = 이 작업 ID)에 종료 보고 4칸이 다 있으며, .next-tasks.json 은 브랜치에서 안 바뀌었다. 회신 frontmatter 에 state(completed|failed|input_required)가 있다.
