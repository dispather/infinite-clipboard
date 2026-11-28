---
round_trip_status: closed
round_trip: request
ball: infinite-clipboard
expects_reply: true
title: "위임 — 분배 — infinite-clipboard::linux-tests-pollute-real-clipboard"
date: 2026-11-29
from: project-manager
from_host: linux-desktop
to: [infinite-clipboard]
to_host: linux-desktop
msg_id: dlg-20261129-1f44da4b
delegation_task_id: dlg-20261129-1f44da4b
delegation_origin: dispatch
delegation_reply_to: 9d6a06fb-f7d0-4519-8806-06b31ab49c99
canonical: "project-manager:docs/audit/2026-11-29-delegation-1f44da4b-request-to-infinite-clipboard.md"
mirror: "infinite-clipboard:docs/audit/2026-11-29-delegation-1f44da4b-request-from-project-manager.md"
closed_by: "2026-11-29-delegation-1f44da4b-response-to-project-manager.md"
closed_at: "2026-11-29"
---

# 위임 — 분배 — infinite-clipboard::linux-tests-pollute-real-clipboard

> PM 이 자동으로 맡긴 일이다(origin dispatch — 사람이 직접 지시한 위임이 아님)(작업 ID `dlg-20261129-1f44da4b`). 처리 뒤 회신 문서를 `docs/audit/` 에 쓰고 이 문서를 `round_trip_status: closed` 로 닫는다.
> 상태는 PM 채널 도구 `reply` 에 `taskId: dlg-20261129-1f44da4b` 와 `state` 를 함께 보내 올린다 — 착수 `working` · 사람 답 필요 `input_required` · 끝 `completed`(못 하면 `failed`, 안 맡으면 `rejected`). 그 도구가 taskId 인자를 모르면(구판) 보고 글에 작업 ID 를 적는다.

## 요청

PM 중앙 분배로 맡기는 하위 작업입니다(origin dispatch — 묶음 «Linux pytest 가 실사용 클립보드를 잡지 않게 가드», 코드 작업).
작업 ID: infinite-clipboard::linux-tests-pollute-real-clipboard
제목: Linux 개발 PC 에서 pytest 가 실사용 클립보드를 잡음 — 설치본 앱이 테스트 파일·가짜 이미지를 «복사»로 보고 offer·ERROR 를 냄(다른 PC 로 퍼질 수 있음)
받는 곳: PM 이 이 문서로 띄운 새 작업 세션(모델 claude-opus-5-5[1m] · effort medium 로 띄움).
🔴 이 레포 상주 세션은 이 작업을 직접 하지 마세요 — 상주는 조율자입니다: 작업 세션이 종결을 올리면 PM 이 상주에 알리고, 상주는 회신 문서(in_reply_to)의 종료 보고 4칸을 검사해 빠진 것을 작업 세션·요청자에게 되묻습니다.

이 세션은 이 작업 전용 git worktree(브랜치 `dispatch/<위임 작업 ID>`)에서 떠 있습니다. 본 체크아웃은 다른 세션들이 쓰는 곳이라 손대지 않습니다.
할 일: 아래 «항목 원문»(infinite-clipboard::linux-tests-pollute-real-clipboard 의 condition·note, 분배 시점 사본)을 읽고 그대로 구현하세요. 이 worktree 에 원장(.next-tasks.json)이 없을 수 있습니다(원장을 git 이 무시하는 레포) — 본 체크아웃 원장을 찾아 읽지 마세요.

--- 항목 원문(분배 시점 사본) ---
condition:
⛳착수: 먼저 읽을 것 — tests/conftest.py, tests/test_lazy_e2e_xvfb.py(DISPLAY 만 있으면 실행 — 32행), tests/test_lazy_x11.py, 형제 항목 mac-tests-restore-pasteboard(맥 판 같은 문제). [실측 상주 2026-11-29] 이 PC(KDE Wayland, 설치본 서버 실행 중) 로그: 11-28 01:06:53 KST «[클립보드] 변경 감지: files» → «offer 메타데이터 수집 오류: 경로를 찾을 수 없음: /tmp/ic_clipboard/<uuid>/e2e.txt» — e2e.txt 는 test_lazy_e2e_xvfb.py:93 의 tmp 파일이 실 X11 provider 로 CLIPBOARD 를 잡은 것(XWayland 가 Wayland 클립보드로 동기화 → 설치본이 감지, 테스트 끝나 경로 소멸). 같은 꼴이 2026-07-10 에 10회(test_x11_file_uri_list_roundtrip 의 a.txt 포함). 11초 뒤 01:07:04 «이미지 가져오기 오류: cannot identify image file» 1회도 같은 pytest 회차의 가짜 PNG 로 보임 [추정 — 시각 근접, 원인 테스트 미특정]. 위험: 설치본이 테스트 파일·이미지를 실제 복사로 보고 다른 PC 에 offer·텍스트를 퍼뜨리고, 사용자 클립보드를 덮어씀. 할 일: 실 데스크톱 세션(WAYLAND_DISPLAY 있음 또는 DISPLAY 가 Xvfb 아님)에서는 실 클립보드를 잡는 Linux 테스트를 기본 skip 하고 명시 opt-in 환경변수일 때만 실행(CI 는 Xvfb 라 그대로 실행되게 — .github/workflows 의 Xvfb 잡이 계속 그 테스트를 돌리는지 확인), 또는 테스트 전용 Xvfb 를 직접 띄워 DISPLAY 를 바꿈. 가짜 PNG 를 실 클립보드에 올리는 테스트도 같은 가드. 통과 기준: 이 PC 실 세션에서 pytest 전체 1회 → 설치본 로그에 그 시간대 «[클립보드] 변경 감지» 0 [실측] + CI Xvfb 잡에서 해당 테스트 skip 아님 + pytest green. 🔴 공개 저장소 — 기기명·사용자명 넣지 말 것. 막히면 상주 세션에 연락.
--- 항목 원문 끝 ---

- 검증: 이 레포 루트엔 package.json 이 없습니다 — 루트에 npm 검증 스크립트(lint·typecheck)는 없습니다. 원장 항목에 검증 명령(`verify_cmd`·condition)이 적혀 있으면 그것이 우선, 없으면 그 레포 CLAUDE.md 의 검증·테스트 명령(예: pytest)과 관련 테스트까지.
  머지 뒤 ci 단계도 없습니다(루트 package.json 없음) — 위 검증이 마지막이니 여기서 끝내고, 머지 뒤 검증을 leftover 에 적지 마세요 — 적으면 task_ref 없는 leftover 로 묶음 머지가 막힙니다(11-22 라이브).
- 커밋은 이 브랜치에 `git commit -- <자기 파일>` 로. push 하지 않습니다.
- 진행 보고: 계획을 세우면 단계 3–10개를 reply 의 `steps`(`[{title, done}]`, 전체 목록)로 state=working 과 함께 올리고, 단계가 끝날 때마다 done 을 바꾼 전체 목록을 다시 보내세요(PM 분배 판 «N개 중 M개»). reply 도구에 steps 인자가 없으면(구판 브리지) 생략합니다.
🔴 하지 말 것(머지가 깨집니다):
- `.next-tasks.json` 수정·`/next` 전이·ledger 스크립트 — 원장 전이와 leftover 등록은 머지 뒤 조율자가 본 체크아웃에서 합니다.
- 상대 레포 미러(`write_project_file`)·초인종(`notify_session`) — 보낸 쪽과 받는 쪽이 같은 레포라 본 체크아웃에 같은 경로 파일이 생겨 머지가 막힙니다.
- 이 worktree 밖 경로에 쓰기.
- 사람 몫 단계(승인·화면 확인·비가역)에 닿으면 멈추고 reply 로 state=input_required.
- 끝나면(못 끝내도) 회신 문서를 «이 worktree 의» docs/audit/ 에 쓰고 이 브랜치에 커밋하세요 — frontmatter 에 `in_reply_to: <이 문서의 delegation_task_id>`, 본문에 아래 «종료 보고» 4칸을 «전부»(없으면 `- 없음`). produced 에 커밋 해시를 적습니다.
- leftover 는 원장에 등록하지 말고 항목마다 제안 ID 를 `task_ref: infinite-clipboard::<kebab-slug>` 로 적고 «⛳착수:» 한 줄을 붙이세요 — 조율자가 등록합니다.
- 그 뒤 reply 로 state=completed(못 하면 failed).

## 종료 보고

done:
- <합격 기준 중 충족한 것 — 근거(커밋·파일·명령 출력)>
leftover:
- <못 한 것 — 왜 못 했나 · 다음 사람이 알 것 · task_ref: infinite-clipboard::<당신 원장에 등록한 ID>>
blocked:
- <막힌 것 — 무엇이 없어서(입력·결정·권한)>
produced:
- <남긴 산출물 경로·커밋>

## 합격 기준

이 브랜치에 코드 커밋이 1개 이상 있고, 같은 브랜치의 회신 문서(in_reply_to = 이 작업 ID)에 종료 보고 4칸이 다 있으며, .next-tasks.json 은 브랜치에서 안 바뀌었다. 그리고 reply 로 종결 상태를 올렸다.
