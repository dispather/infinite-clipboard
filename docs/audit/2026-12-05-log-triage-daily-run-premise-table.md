| 주장 (condition 인용) | 실측 명령 | 실측 결과 | 일치 | 판정 |
|---|---|---|---|---|
| R-06 "이 항목은 auto_start + due_date 2026-12-05 로 하루 1회 도래" | `date +%F` + `jq` due_date | 2026-12-05 / due=2026-12-05 / auto=true | ✅ | — |
| R-01 "scripts/log_triage.py 가 있고 uv 로 돌아간다" | `ls scripts/log_triage.py; which uv` | 26288B 존재 · ~/.local/bin/uv | ✅ | — |
| R-01 "원장 편집은 git 추적 시에만 커밋" | `git ls-files --error-unmatch .next-tasks.json` | rc=1 (미추적) → 파일 저장만, git add 안 함 | ✅ | — |
