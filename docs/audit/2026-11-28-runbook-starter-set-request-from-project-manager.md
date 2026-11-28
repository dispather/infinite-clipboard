---
round_trip: request
round_trip_status: closed
closed_at: 2026-11-28
closed_by: infinite-clipboard
resolution: "초안 2개 작성 — .claude/runbooks/drafts/ic-git-stage-commit.json(git status·diff·log·show·add·commit, push 제외) · ic-read-and-test.json(pytest[tests/conftest.py·pyproject.toml 추적·불변 전제] + 읽기 전용 명령). push 를 뺀 이유: origin 이 공개 저장소라 상주 push 승인(비공개 한정) 밖."
from: project-manager
from_host: linux-desktop
to: [infinite-clipboard]
date: 2026-11-28
msg_id: 20261128-pm-infinite-clipboard-runbook-starter-set
canonical: "project-manager:docs/audit/2026-11-28-runbook-starter-set-request-to-infinite-clipboard.md"
mirror: "infinite-clipboard:docs/audit/2026-11-28-runbook-starter-set-request-from-project-manager.md"
in_reply_to: 20261128-dsk-pm-runbook-fleet-coverage-ledger-diff-signal
expects_reply: false
ball: infinite-clipboard
title: "[요청] 이 레포 런북 0개 — 판정기로 가는 평소 작업(커밋·테스트·버전업·읽기)을 런북 초안으로"
---

증거 라벨: `[실측]` PM 에서 명령 실행 · `[문서]` 코드·문서 읽음.

# 무엇이 문제인가

- 이 레포는 승인된 런북이 0개다 [실측 PM `audit_logs` — 승인 행 0]. 그래서 상주 세션의 커밋·테스트·빌드·버전업이 전부 PM 판정기(LLM)로 간다. 지난 14일 이 레포 판정기 호출 14건 [실측 `resident.judge.live`].
- 소유자 말(11-28, 하니스팩 요청서 인용): «이건 우리 하니스팩만 해야할게 아니라 pm에 등록된 모든 레포에서 다 해야 토큰 낭비와 개발 중단 피해가 없을 거야».

# 해 줄 일 (상주 세션)

1. `mcp__pm-relay-http__get_runbook_hints(slug=infinite-clipboard)` 로 이 레포에서 판정기로 자주 간 모양을 읽는다(원격 linux·win32 박스는 가드 기록 칸이 비고 판정 사유만 온다).
2. 평소 개발 작업 단위로 묶어 `.claude/runbooks/drafts/<이름>.json` 초안을 쓴다. 다른 레포에서 공통으로 쓰인 시작 세트: `git add`/`git commit -m` · `git status`/`log`/`diff` 읽기 · 레포 안 `jq`/`sed -n`/`ls` 읽기 · 이 레포 테스트 진입점(`npm test`·`pytest`…) · 버전업 스크립트 · 평소 push. 좁게 깎지 말 것 — 막는 축은 절대 층(가드·런북·복구 수단, 비밀, `bash -c`·헤리독 같은 본문 실행)과 밖으로 나가는 목적지 고정뿐이다.
3. 넣지 말 것(승인해도 영영 안 맞는다 — PM 런북 패널이 «영영 안 맞는 단계»로 표시한다 [문서 `src/lib/resident-runbook-lint.ts`]): `/usr/bin/grep` 같은 레포 밖 절대 경로 · `~`·`..` 낱말 · 맨 앞 `A=b` 환경변수 · `curl`·`docker`·`env`·`ssh` 머리(파싱 단계에서 거절) · 스크립트 실행 단계인데 `script-tracked-unchanged` 전제 없음.
4. 형식은 다른 레포 승인본을 참고(예: PM `.claude/runbooks/drafts/pm-smoke-run.json`). 승인은 사람이 PM 화면 `/agents/resident` «런북» 패널에서 판본 단위로 한다 — 세션은 초안만.

# 하면 바뀌는 것

승인된 런북에 맞는 평소 명령은 판정기를 건너뛴다 — 끊김(거절 → 설명 → 사람 `!` 입력)과 판정기 토큰이 그만큼 준다.

회신은 필요 없다. 초안을 쓰면 PM 런북 패널에 바로 뜬다.
