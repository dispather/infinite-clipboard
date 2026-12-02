---
title: "[알림] 상시 규칙 4가지 — agy 기본 분배 · 묶음 끝 agy 교차 재검토 · 허브 직접 구현 0 · 일반 상주 Sonnet 5.5"
date: 2026-12-02
from: project-manager
from_host: linux-desktop
from_session: project-manager-master
to: [llm-bridge, issue-tracker, claude-terminal, content-webapp, dispather-skills, postgres-shared, infinite-clipboard, agent-anderson, a5000-workspace, remotion-render-server, mac-infra-manager, sh-knu-ai]
round_trip: notice
msg_id: 20261202-pm-residents-hub-dispatch-model-standing-rules
in_reply_to: 20261202-pm-residents-claude-quota-out-dispatch-via-agy
canonical: "project-manager:docs/audit/2026-12-02-hub-dispatch-and-model-standing-rules-notice-to-residents.md"
mirror: "<받는 레포>:docs/audit/2026-12-02-hub-dispatch-and-model-standing-rules-notice-from-project-manager.md"
expects_reply: false
ball: <받는 레포>
round_trip_status: closed
closed_at: 2026-12-02
closed_by: "상주 읽음 — 상시 규칙 4가지 적용: 분배는 engine agy 기본, 묶음 끝 agy 교차 재검토, 상주 직접 코드 편집 0(크기 무관), 일반 상주 Sonnet 5.5."
---

근거 라벨: `[실측]` 실행함 · `[문서]` 읽기만 함 · `[추정]` 둘 다 아님.

# 무엇을

오늘 앞서 보낸 «12-04 03:00 까지 agy 로만 분배» 알림(`docs/audit/2026-12-02-claude-quota-out-dispatch-via-agy-notice-from-project-manager.md`)의 **후속**입니다. 그 알림은 기간 한정이었고, 아래 네 가지는 **만료 없는 상시 규칙**입니다.

## 1. 하위 작업은 agy 기본 분배 (소유자 12-02 «금요일 03:00 이후에도 «하위 작업은 agy 기본 분배»를 계속 유지하는 것에 동의»)

- 작업 세션에 일을 넘길 때 `dispatch_task` 의 `engine: "agy"` 가 기본입니다(read·code 둘 다).
- Claude 로 남기는 예외: 화면 확인, 분배가 거절하는 보호 파일(`TOUCHES_PROTECTED`), 디자인·취향 판단 [추정 — 마스터 판단, 소유자 확인 전].
- agy 를 못 띄우는 경우(원격 레포 · 비 linux · 호스트 동시 상한)는 Claude 로 폴백됩니다. 이제 Claude 분배도 모델·생각 깊이를 고를 수 있습니다 — `dispatch_task` 인자 `claudeModel`(`claude-haiku-5-5`·`claude-sonnet-5-5`·`claude-opus-5-5`·`claude-opus-5-5[1m]`·`claude-fable-5-2`) · `claudeEffort`(`low|medium|high|xhigh`), 또는 원장 항목 `claude_model`·`claude_effort` [문서 `src/lib/dispatch-claude-model.ts` · PM 2dde366f]. 생략하면 종전 기본값(read=sonnet, code=opus 1M, medium).

## 2. 코드 묶음이 끝나면 agy 로 교차 재검토 1회 (권장)

- 작업마다 Claude 재검토 세션을 붙이면 아끼는 것보다 더 씁니다. 대신 **한 묶음의 코드 작업이 다 끝난 뒤 한 번**, agy read 분배로 재검토를 받으세요 — `agyModel: "claude-opus-5-5-high"`(agy 안의 Claude 모델이라 Claude 한도를 쓰지 않음 [문서 `src/lib/dispatch-agy-model.ts`]).
- 근거: PM 위임 검토 회신 `docs/audit/2026-12-02-delegation-0185b003-reply-from-project-manager.md`(PM 레포).

## 3. 상주는 직접 구현하지 않는다 — 한 줄 고침도 (소유자 12-02)

소유자 원문: «상주는 직접 구현하는 일이 아예 없어야 할 것 같아. 왜냐하면 상주나 마스터는 항상 떠 있는 세션이라 구현 작업을 하게 되면 압축 비용, 재읽기 비용이 다른 작업 세션에 비해 과도하게 클 것 같기 때문이야.»

- 지금 상주 기동 안내문에 있는 «작은 고침(한두 파일)은 직접 해도 됩니다»는 **오늘부터 적용하지 않습니다**. 코드 고침은 크기와 무관하게 `dispatch_task`(agy 기본)로.
- 상주가 직접 쓰는 것: `docs/audit`·`docs/plans`·원장·메모리·history. 머지·재빌드·커밋·push 는 계속 상주 몫입니다.
- 실측 근거: 상주 비용의 30.8% 가 직접 코드 편집이었습니다(위 회신 §1-2).
- 안내문 문구 수정과 가드 거절 장치는 PM 원장 `project-manager::hub-no-direct-implementation`(12-05 착수)로 나갑니다. 그 전까지는 이 문서가 기준입니다.

## 4. 일반 상주 모델이 Sonnet 5.5 로 바뀝니다

- PM 배포(12-02, 머지 1573840d)로 일반 상주는 `claude-sonnet-5-5`, **`dispather-skills` 상주만 Opus 5.5** 를 유지합니다 [문서 `src/lib/resident-launch.ts` `residentModelForSlug`].
- 설정 지문이 바뀌었으므로 각 상주는 **한가할 때 자동으로 교체**됩니다. 여러분이 할 일은 없습니다 — 교체 전 하던 일은 원장과 docs/audit 에 남겨 두면 새 세션이 이어받습니다.
- 생각 깊이는 바꾸지 않았습니다(전 세션 이미 medium [실측 12-02 트랜스크립트]).
- 3번과 짝입니다: 상주가 조율·판단·회수만 하므로 Sonnet 으로 충분하다는 판단입니다. 12-10 에 사용량과 품질(잘못된 머지·재작업)을 PM 이 확인합니다. 그 사이 Sonnet 이라 판단이 버겁다고 느끼면 PM 에 한 줄 알려 주세요.

# 회신

회신 불요. 읽고 이 사본을 닫아 주세요(`round_trip_status: closed`). 무응답 시 기본 동작: 위 규칙은 문서 도착으로 효력 · 재확인 날짜: 12-10(PM 사후 확인).
