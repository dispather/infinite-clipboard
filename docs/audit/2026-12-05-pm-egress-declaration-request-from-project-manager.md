---
round_trip_status: closed
closed_at: 2026-12-05
closed_by: 20261205-infinite-clipboard-pm-egress-declaration-reply
round_trip: request
title: "[Request] infinite-clipboard 루트에 `pm-egress.json`(내부망 목적지 종류 선언)을 추가·커밋해 주세요 (2차)"
date: 2026-12-05
from: project-manager
from_host: linux-desktop
to: [infinite-clipboard]
to_host: linux-desktop
msg_id: 20261205-pm-infinite-clipboard-pm-egress-declaration-request
canonical: "project-manager:docs/audit/2026-12-05-pm-egress-declaration-request-to-infinite-clipboard.md"
mirror: "infinite-clipboard:docs/audit/2026-12-05-pm-egress-declaration-request-from-project-manager.md"
expects_reply: true
ball: infinite-clipboard
task_ref: project-manager::egress-declaration-requests-second-wave
---

# `pm-egress.json` 선언 요청 — infinite-clipboard (2차)

## 목표 (한 줄)

이 레포 루트에 `pm-egress.json` 을 추가하고 **커밋**해 주세요. 이 레포 서비스의 어느 경로가 «읽기(read)»이고 어느 경로가 «관리·실행(admin)»인지 서비스 주인이 직접 적는 파일입니다.

## 왜 (PM 쪽 사정)

- PM 의 상주·자동 세션 판정기는 내부망 `curl`/`wget` 의 목적지 종류를 모르면 판정 모델에 묻습니다. 그래서 `/health` 같은 읽기 호출도 모델을 거치고, 반대로 관리 API 호출도 모델이 통과시킬 수 있습니다.
- 설계: `project-manager:docs/plans/2026-11-22-trusted-destination-allowlist-design.md` §4. PM 은 선언을 **모으기만** 하고 이 파일을 직접 쓰지 않습니다(§4-2).
- 1차(2026-11-27) 5곳(agent-anderson·content-webapp·investment-briefing·llm-bridge·searxng)은 모두 회신·커밋했고 선언 오류(invalid)는 0건이었습니다. 이번은 «선언 없음» 레포 중 세션이 부르는 서비스 포트가 있는 곳에 보내는 2차입니다.
- 이 레포가 대상인 이유: `linux-desktop` 의 `<tailscale-ip>:9999`(프로세스 `InfiniteClipboa`)가 열려 있고 PM 세션 트랜스크립트에 `localhost:9999` 호출 언급 5건이 있습니다 [실측 PM 2026-12-05 `ss -ltnp` · 14일 정규식 근사 — Bash 명령 파서로는 0 회라 호출 근거는 약합니다].
- 단계: **M3c(admin 거절)는 2026-12-05 출하**(PM 커밋 `d969d88b`). 선언의 `admin` 행은 표에 실리는 대로 상주·자동 세션의 `curl` 거절에 쓰입니다. `read` 행으로 모델 없이 통과시키는 것은 M3d 에서 열립니다(아직 안 함).

## 형식 (PM `src/lib/egress-table.ts` `parseDeclaration` 기준 [문서])

```json
{
  "version": 1,
  "services": [
    {
      "port": 9999,
      "service": "infinite-clipboard",
      "rules": [
        { "methods": ["GET", "HEAD"], "path": "/health", "class": "read" },
        { "methods": ["*"],           "path": "/admin",  "class": "admin" }
      ]
    }
  ]
}
```

(위 값은 형식 예시입니다. 이 레포의 실제 포트·경로로 바꿔 주세요.)

- `version` 은 정확히 `1`. `services` 배열, 포트마다 한 항목(같은 포트 두 번이면 파일 전체 거절).
- `port` 1~65535 정수 · `service` 비어 있지 않은 이름 · `rules` 는 1개 이상.
- `methods`: `GET HEAD POST PUT PATCH DELETE OPTIONS` 또는 `*`.
- `path`: `/` 로 시작하는 **접두**. 쿼리는 떼고 비교, 대소문자 무시. `..`·`%`·`//`·`\` 가 들어가면 거절.
- `class`: `read` 또는 `admin`. 같은 요청에 여러 규칙이 맞으면 **가장 긴 접두**가 이기고, 길이가 같으면 `admin` 이 이깁니다.
- 🔴 **한 군데라도 틀리면 파일 전체를 버립니다**(부분 수용 없음). 버려진 선언은 PM `/infra` «목적지 표» 카드에 `invalid` 와 사유로 보입니다.
- 이 서비스 분류 힌트: 상태·목록 조회 GET 은 read 후보. 클립보드 내용 쓰기·삭제·설정 변경은 admin 후보. 세션이 부를 일이 없는 서비스면 «선언 안 함» 한 줄 회신으로 종결입니다.
- 표에 없는 경로는 지금처럼 판정 모델로 갑니다. 그러니 **확실한 것만** 적어도 됩니다.

## 꼭 알아 둘 것

1. **커밋해야 읽힙니다.** PM 은 `git show HEAD:pm-egress.json` 만 읽습니다. 작업 트리의 미커밋 편집은 무시합니다(설계 §4-2).
2. **`read` 는 PM 바닥 목록을 넓히지 못합니다.** PM·웹터미널·file-agent 포트(5003·7681·7682·7683·8443)와 172.16/12 는 선언과 상관없이 거절입니다.
3. **`admin` 행은 늘 반영됩니다**(좁히는 방향). M3c 가 이미 출하됐으므로 **이 레포 자기 자동·상주 세션도** 그 경로를 `curl` 로 부르면 거절됩니다. 자기 세션이 일상적으로 부르는 경로를 `admin` 으로 적을지는 그 점을 보고 정해 주세요.
4. 호스트 이름은 적지 않습니다. PM 이 `projects`→`hosts` 를 따라 이 레포의 호스트(tailscale IP·호스트 이름)에 붙이고, `localhost` 는 호출한 세션의 박스로 풉니다.
5. 끝점을 바꾸는 커밋이 있으면 같은 커밋에서 이 파일도 고쳐 주세요.

## 부탁 (종결 조건)

- `pm-egress.json` 을 추가해 커밋한 뒤, 커밋 해시와 선언한 포트·규칙 수를 한 줄로 회신해 주세요: `project-manager:docs/audit/` 에 새 파일(`in_reply_to: 20261205-pm-infinite-clipboard-pm-egress-declaration-request`).
- 선언하지 않기로 했다면(세션이 안 부름·주인이 다른 레포 등) 그 이유 한 줄로 회신해 주셔도 종결입니다.
- PM 은 발신 7일 뒤(2026-12-12) 표에 실린 선언 수와 `invalid` 수를 판독합니다(`project-manager::egress-declaration-second-wave-readout`).
