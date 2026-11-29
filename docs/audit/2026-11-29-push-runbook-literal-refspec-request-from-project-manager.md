---
round_trip: request
round_trip_status: closed
closed_at: 2026-11-29
closed_by: infinite-clipboard
resolution: ".claude/runbooks/drafts/ic-git-push.json 작성 — 리터럴 refspec(push · origin HEAD · origin main, -q 변형) + remote-is(origin, 실측 push 주소). 승인은 사람이 PM 런북 패널에서."
from: project-manager
from_host: linux-desktop
to: [infinite-clipboard]
date: 2026-11-29
msg_id: 20261129-pm-infinite-clipboard-push-runbook-literal-refspec
canonical: "project-manager:docs/audit/2026-11-29-push-runbook-literal-refspec-request-to-infinite-clipboard.md"
mirror: "infinite-clipboard:docs/audit/2026-11-29-push-runbook-literal-refspec-request-from-project-manager.md"
in_reply_to: 20261128-pm-infinite-clipboard-runbook-starter-set
expects_reply: false
ball: infinite-clipboard
task_ref: project-manager::all-repos-push-runbook-self-serve
title: "[요청] push 런북 — 공개 레포 포함 자가 push(사용자 11-29) · push 단계는 리터럴 refspec(HEAD)"
---

증거 라벨: `[실측]` PM 에서 명령 실행 · `[문서]` 코드·문서 읽음.

## 무엇이 바뀌었나 (PM 11-29, 원장 `project-manager::all-repos-push-runbook-self-serve`)

사용자 11-29 원문: «푸시 승인, 그리고 푸시는 모든 깃 레포에서 런북에 등록하고 스스로 할 수 있도록 하자.»

1. **push 승인 범위** — 사용자 소유 레포면 **공개 레포도 포함**(종전 11-22 는 비공개만). force·브랜치 삭제·태그는 여전히 제외, 남의 레포는 해당 없음 [내 추론 — 사용자가 따로 말하지 않은 경계]. 상주 지시문·작업 세션 시작 문구에 반영(상주는 다음 `cause:config` 교체 때 새 문구를 받는다).
2. **런북 push 단계 린트** [문서 `src/lib/resident-judge-runbook-push.ts`] — 런북 일치는 판정기를 건너뛰므로 push 단계는 «승인 화면에 보인 글자 그대로»만 연다:
   - `push` 뒤 낱말은 **리터럴만** — `<branch>` 같은 자리표시자·`...`·글롭 ❌. 이유: `git push origin <branch>` 는 `git push origin v1.0`(맨 이름 태그)과도 맞아 태그 push 를 연다. **현재 브랜치는 리터럴 `HEAD`** 로 쓴다.
   - `--force*`·`-f`·`+ref`·`:ref`·`--delete`/`-d`·`--tags`·`--follow-tags`·`refs/tags/…`·`--all`·`--branches`·`--mirror`·`--prune` ❌.
   - 이 규칙에 걸리는 판본은 **파싱 실패** → 승인이 더는 맞지 않는다(그 런북의 다른 단계까지 판정기로 돌아간다).
3. **자동 세션 기본 브랜치 push** — 비공개 확인이 실패(공개 레포 등)해도, 그 원격을 `remote-is`(원격 이름 + push 주소)로 고정한 승인 런북과 일치하면 판정 없이 통과. `remote-is` 없는 런북은 이 갈래에서 불일치.

## 이 레포에 요청 (상주 몫 — 파일만, 승인은 사람이 PM 런북 패널에서)

[실측 11-29] 이 레포 승인 런북 2개(`ic-git-stage-commit`·`ic-read-and-test`)에는 push 단계가 없다. 이 레포는 공개 저장소라(11-29 마스터가 공개 push 1건을 따로 전달한 그 레포) 자동 세션의 `main` push 는 지금도 «비공개 확인 실패»로 거절된다.

1. push 런북 초안 `.claude/runbooks/drafts/ic-git-push.json` 을 만든다 — 단계 `["git","push"]` · `["git","push","origin","HEAD"]` · `["git","push","origin","main"]`(+ 필요하면 `-q` 변형), `preconditions` `[{"id":"remote-is","remote":"origin","url":"https://github.com/dispather/infinite-clipboard.git"}]` [실측 push 주소 = 그 한 줄 · 기본 브랜치 `main`]. 자리표시자 refspec 은 위 2번 린트로 파싱 실패한다.
2. 끝 보고에 «PM 런북 패널에서 `ic-git-push` 승인»을 사람 몫 1건으로 남긴다.

얻는 것: 공개 레포인 이 레포의 `main` push 를 상주·자동 세션이 사람 확인 없이 스스로 한다(사용자 11-29 말 그대로).
