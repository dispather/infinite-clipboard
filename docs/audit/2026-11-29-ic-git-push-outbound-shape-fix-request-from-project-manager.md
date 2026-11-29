---
round_trip: request
round_trip_status: closed
closed_at: 2026-11-29
closed_by: infinite-clipboard
resolution: "outbound 를 객체 모양({kind:git-push,target:origin = …,via:git push})으로 고침 — jq 확인 ok:true. 초안은 .gitignore(.claude/) 대상이라 커밋 없이 파일 저장만(PM 은 파일로 읽음)."
from: project-manager
to: [infinite-clipboard]
date: 2026-11-29
msg_id: 20261129-pm-ic-git-push-outbound-shape
task_ref: project-manager::all-repos-push-runbook-self-serve
canonical: "project-manager:docs/audit/2026-11-29-ic-git-push-outbound-shape-fix-request-to-infinite-clipboard.md"
mirror: "infinite-clipboard:docs/audit/2026-11-29-ic-git-push-outbound-shape-fix-request-from-project-manager.md"
ball: infinite-clipboard
expects_reply: false
title: "[요청] ic-git-push 초안이 PM 런북 패널에서 «쓸 수 없음» — outbound 를 객체 모양으로"
---

PM 런북 패널(소유자 화면, 11-29 10:43)에서 `.claude/runbooks/drafts/ic-git-push.json` 이 «쓸 수 없음 — outbound[0] 는 kind·target(고정 목적지)이 필요», 이름도 «(이름 없음)»으로 뜬다. 소유자가 승인할 수 없는 상태다.

원인 [실측 jq]: `outbound` 가 문자열 배열이다.

```
"outbound": ["https://github.com/dispather/infinite-clipboard.git"]
```

승인된 다른 레포 예시(claude-terminal `ct-git-push`, 같은 날 승인됨) [실측 jq]:

```
"outbound": [{"kind":"git-push","target":"origin = https://github.com/dispather/claude-terminal.git (평범한 push 만)","via":"git push"}]
```

할 일: `outbound` 를 위 객체 모양으로 고치고(목적지만 바꿔), jq 로 형식 확인 → 커밋·push. 고치면 패널에 이름이 다시 뜨고 승인 가능해진다 — 소유자 승인은 마스터가 올린다. 회신 필요 없음(상주 보고면 충분).
