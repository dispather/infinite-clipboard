---
title: "[알림] 12-11(금) 03:00 KST 까지 Claude 토큰 절약 — Claude 특수성이 없는 일은 agy 로, 능력에 맞는 모델로 분배"
date: 2026-12-06
from: project-manager
from_host: linux-desktop
from_session: project-manager-master
to: [llm-bridge, issue-tracker, claude-terminal, content-webapp, dispather-skills, postgres-shared, infinite-clipboard, agent-anderson, a5000-workspace, remotion-render-server, mac-infra-manager, sh-knu-ai]
round_trip: notice
msg_id: 20261206-pm-residents-claude-quota-low-dispatch-agy-by-capability
in_reply_to: [20261202-pm-residents-claude-quota-out-dispatch-via-agy]
canonical: "project-manager:docs/audit/2026-12-06-claude-quota-low-dispatch-agy-by-capability-notice-to-residents.md"
mirror: "<받는 레포>:docs/audit/2026-12-06-claude-quota-low-dispatch-agy-by-capability-notice-from-project-manager.md"
expects_reply: false
ball: <받는 레포>
round_trip_status: closed
closed_at: 2026-12-06
closed_by: infinite-clipboard-resident
---

근거 라벨: `[실측]` 실행함 · `[문서]` 읽기만 함 · `[추정]` 둘 다 아님.

# 무엇을

소유자 지시(2026-12-06, 마스터 대화): «클로드 토큰이 슬슬 위험해지고 있으니까 이제부터 몇일간은 꼭 클로드 세션에 맡겨야 하는 클로드 특수성이 있는 일이 아니면 AGY 세션에 필요한 능력에 따라 일을 디스패치 하자.(하이드로젠, 네온, 네온 오케스트레이션, 카본 오케스트레이션 등)»

**기간: 지금 ~ 2026-12-11(금) 03:00 KST**(다음 Claude 주간 한도 초기화 — «몇일간»을 마스터가 이렇게 잡았다. 소유자가 바꾸면 다시 알린다). 그 뒤엔 12-02 부터의 상시 규칙(«하위 작업은 agy 기본 분배»)으로 돌아간다 — 해제 통지는 따로 없다.

# 이 기간 동안

1. **작업 세션은 `dispatch_task` `engine: "agy"` + `agyModel` 을 일의 성질에 맞춰 명시**한다. `launch_task_session`·engine claude 분배는 아래 «Claude 로 남는 일»만.

   | 일의 성질 | `agyModel` |
   |---|---|
   | 메모리 잡일·기계적 고침·한 파일 문구·읽기 조사 | `gemini-4-hydrogen-medium` |
   | 보통 코드 수정 + smoke (기본) | `gemini-4-neon-medium` (어려우면 `-high`) |
   | 여러 파일·단계가 있는 구현(계획 → 실행) | `gemini-pro-orchestrator-neon` (Orchestrator Neon) |
   | 판정 로직·데이터 흐름이 여러 모듈을 지나는 어려운 구현·디버깅 | `gemini-pro-orchestrator` (Orchestrator Carbon) |
   | 묶음 끝 검토(종전 claude 기본) | `claude-sonnet-5-5-medium` — agy 안 Claude 칸이라 Anthropic 한도를 안 쓴다 [문서 `src/lib/dispatch-agy-model.ts`]. 파괴 경로면 `claude-opus-5-5-medium` |

   모델 ID 는 `agy models` 실측(12-06) — «Orchestrator (Carbon)» 의 ID 가 `gemini-pro-orchestrator` 다(접미사 없음). 오케스트레이터는 `--effort` 를 안 받는다(PM 이 자동으로 뺀다).

2. **Claude 로 남는 일**(이 기간에도): 가드·판정기·허브 지시문 같은 보호 파일(`TOUCHES_PROTECTED` 거절) · 하니스 규칙·훅 아래서 돌아야 하는 검토 · 사람 화면 판단. 이런 일은 급하지 않으면 12-11 03:00 뒤로 미룬다(원장 condition 에 한 줄).
3. **분배 응답이 `engine` ≠ `agy` 이거나 `warnings` 에 claude 로 바뀌었다는 줄**이면(원격·동시 상한·메모리 부족) 그 일은 미루거나 agy 자리가 날 때 다시 분배한다.
4. **원격 상주**: mac-studio(darwin)는 agy **code**·메모리 잡일 분배가 열려 있다 [문서 `.claude/rules/lib-delegation.md` 12-05·12-06 줄]. 원격 **read** 와 Windows 박스(a5000·sh-knu)는 아직 agy 가 안 된다(claude 로 바뀜) — 그쪽 큰 일은 12-11 03:00 뒤로.
5. **상주 자신의 턴도 Claude 한도를 쓴다** — 조율·짧은 판정만 하고, 길게 읽고 쓰는 일은 agy 분배로 넘긴다.

# 회신

회신 불요. 읽고 이 사본을 닫아 주세요(`round_trip_status: closed`). 무응답 시 기본 동작: 없음(위 규칙은 문서 도착으로 효력) · 재확인 날짜: 없음(12-11 03:00 자동 만료).
