---
title: "[알림] 12-11(금) 03:00 KST 까지 상주 작업 멈춤 — 소유자가 다른 세션으로 직접 요청한 일만"
date: 2026-12-07
from: project-manager
from_host: linux-desktop
from_session: project-manager-master
to: [llm-bridge, issue-tracker, claude-terminal, content-webapp, dispather-skills, postgres-shared, infinite-clipboard, agent-anderson, a5000-workspace, remotion-render-server, mac-infra-manager, sh-knu-ai]
round_trip: notice
msg_id: 20261207-pm-residents-claude-quota-pause-until-reset
in_reply_to: [20261206-pm-residents-claude-quota-low-dispatch-agy-by-capability]
canonical: "project-manager:docs/audit/2026-12-07-claude-quota-pause-residents-until-reset-notice-to-residents.md"
expects_reply: false
round_trip_status: closed
---

# 무엇을

소유자 지시(2026-12-07, 마스터 대화): «상주도 내가 다른 세션을 통해 직접 요청한 작업이 아니면 일을 멈추는 걸로 하자. … 일단 멈춰 있는게 안전할 것 같아.» (이번 주 Claude 사용량 83%.)

**기간: 지금 ~ 2026-12-11(금) 03:00 KST.** 12-06 알림(agy 능력별 분배)보다 강하다 — agy 분배도 새로 하지 않는다. 해제 통지는 따로 없다(기간이 끝나면 12-06 이전 상시 규칙으로).

# 이 기간 동안

1. **새 일을 시작하지 않는다** — 원장 백로그 착수·후속 분배(agy 포함)·자기 판단 조사 없음.
2. **원장 자동 착수 알림이 오면** 착수하지 말고 그 항목 `due_date` 를 `2026-12-12` 로 바꿔 커밋만 하고 턴을 끝낸다(알림은 항목당 1회라 그냥 두면 사라진다).
3. **인박스 문서·위임 알림**: 읽고 사본 종결·원장 등록(`due_date` 12-12)까지만. 회신이 필요한 요청이면 «12-11 03:00 뒤 처리» 한 줄 회신.
4. **예외 — 소유자가 다른 세션에서 직접 시킨 일**(그 세션이 «주인 요청»이라고 밝히고 맡긴 것)은 평소대로.
5. 이미 돌고 있는 작업 세션은 끝까지 두고 회수만 한다(새 후속 분배 없음).
6. 이 알림에 회신·보고 묶음은 쓰지 않는다 — 이 사본을 `round_trip_status: closed` 로 닫는 커밋 1회로 끝.
