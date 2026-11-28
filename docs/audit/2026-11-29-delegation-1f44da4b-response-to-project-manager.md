---
round_trip: response
title: "회신 — 위임 dlg-20261129-1f44da4b — Linux pytest 가 실사용 클립보드를 잡지 않게 가드"
date: 2026-11-29
from: infinite-clipboard
to: [project-manager]
in_reply_to: dlg-20261129-1f44da4b
msg_id: resp-20261129-1f44da4b
delegation_task_id: dlg-20261129-1f44da4b
disposition: done-in-reply
ball: none
expects_reply: false
task_ref: infinite-clipboard::linux-tests-pollute-real-clipboard
---

# 회신 — Linux pytest 실 클립보드 가드 (dlg-20261129-1f44da4b)

## 무엇을 했나

코드 커밋 `502592a` + 주석 보정 `d4ecf83` (브랜치 `dispatch/dlg-20261129-1f44da4b`, push 하지 않음). 되돌리려면 `git revert d4ecf83 502592a`.

1. **표시 + 기본 skip.** 실 CLIPBOARD 를 소유하는 세 모듈(`tests/test_lazy_x11.py`, `tests/test_lazy_wayland.py`, `tests/test_lazy_e2e_xvfb.py`)에 `real_clipboard` 마커를 붙였습니다. Linux 에서는 `IC_TEST_REAL_CLIPBOARD=1` 이 없으면 `tests/conftest.py` 의 `pytest_collection_modifyitems` 가 이 테스트들을 skip 합니다.
2. **표시 안 된 테스트용 autouse 가드** (`_no_real_linux_clipboard`). 마커가 없는 테스트도 앱 코드를 거쳐 실 클립보드에 닿을 수 있어서 쓰기 경로를 전부 막았습니다.
   - X11·Wayland lazy provider 를 생성하면 예외가 납니다. 그러면 `get_lazy_provider()` 가 자기 fallback 으로 None 을 돌려주므로 selection 소유가 일어나지 않습니다.
   - `_write_via_subprocess`(wl-copy·xclip·xsel)는 False 를 돌려줍니다. 테스트가 `subprocess.Popen` 을 가짜로 바꿨을 때만 원래 함수로 통과시킵니다.
   - Klipper D-Bus 에 바인드하지 않고(최후 쓰기 폴백인 setClipboardContents 차단), `wl-paste --watch` 도 띄우지 않습니다.
   - 막힌 경로는 모두 헤드리스 실행과 같은 결과를 냅니다.
3. **CI opt-in.** `.github/workflows/test.yml` 의 `linux`(Xvfb) 잡과 `linux-wayland`(headless sway) 잡에 `env: IC_TEST_REAL_CLIPBOARD: '1'` 을 넣었습니다.

**고른 것과 포기한 것.**
- 고른 것: 명시 opt-in 환경변수 하나.
- 포기한 것 ①: «DISPLAY 가 Xvfb 면 자동 허용». 데스크톱 터미널에서 `xvfb-run` 을 실행해도 `WAYLAND_DISPLAY`·`XDG_SESSION_TYPE`·세션 D-Bus 는 그대로 상속됩니다. 앱의 텍스트 쓰기는 DISPLAY 와 상관없이 wl-copy·Klipper 로 가므로, Xvfb 라는 사실만으로는 격리가 되지 않습니다.
- 포기한 것 ②: «테스트가 Xvfb 를 직접 띄우기». CI 가 이미 Xvfb 를 띄워 주고, 로컬 실행법은 conftest 주석에 한 줄로 적어 두었습니다.
- 변수 이름은 OS 중립으로 지어, 맥 형제 항목(mac-tests-restore-pasteboard)이 같은 이름을 다시 쓸 수 있게 했습니다.

## 오염 모집단 특정 — 가드와 다른 방법으로 측정

가드와 별도로 일회용 pytest 플러그인(tripwire)을 만들었습니다. 이 플러그인은 클립보드 쓰기 argv, X11·Wayland provider 생성, Klipper 바인드를 **실행하지 않고 nodeid 만 기록**합니다. 이걸 이 PC 의 실 세션 환경 변수로 가드 전후에 돌렸습니다.

| 실행 | 환경 | 기록 |
|---|---|---|
| 가드 전 | 실 Wayland 세션 전체(Wayland·X11·D-Bus) | 139개 테스트가 실 Klipper D-Bus 에 바인드, X11 provider 생성 5건(test_lazy_x11 4 + 팩토리 테스트 1) |
| 가드 전 | DISPLAY 만(XWayland) — 사고 당시 꼴 | X11 provider 생성 6건(위 5건 + **test_lazy_e2e_xvfb 1**) |
| 가드 후 | 위 두 환경 각각 | **0건 / 0건** [실측] |

근거: 각 환경에서 아래를 실행한 뒤 기록 파일의 줄 수를 셌습니다(가드 후 두 파일 모두 0줄, 가드 전 178·179줄).

```
IC_TRIPWIRE_OUT=<out>.jsonl PYTHONPATH=<tripwire dir> python3 -m pytest -p ic_tripwire -q tests/
wc -l < <out>.jsonl   → 0 (가드 후, 두 환경 모두)
```

측정 범위: 위 0건은 X11 과 Klipper 경로에 대한 실측입니다. 이 환경의 python 에는 pywayland 가 없어서, 가드 전후 모두 `core.lazy_wayland` 가 import 단계에서 실패했습니다. 즉 이번에 Wayland 경로를 닫은 것은 가드가 아니라 ImportError 입니다. pywayland 가 있을 때 WaylandLazyProvider 가 막힌다는 것은 X11 과 같은 패치 루프라서 `[문서]` 근거이며 미실측입니다. 실측을 따로 등록하지 않은 이유는 두 가지입니다. 같은 패치 루프의 X11 쪽은 실측으로 0이 나왔고, Wayland 실 소유 테스트는 마커 때문에 어차피 skip 되기 때문입니다.

- 상주 문서가 `[추정]` 으로 남긴 가짜 PNG 의 출처: `test_lazy_x11.py::test_x11_image_roundtrip`·`test_x11_incr_large_payload` 가 `\x89PNG` 뒤에 임의 바이트를 붙인 «이미지»로 CLIPBOARD 를 소유합니다. 설치본의 «cannot identify image file» 과 형태가 맞습니다. 다만 그 회차를 재현한 것은 아니므로 `[추정 — 형태 일치]` 입니다.
- `e2e.txt` 경로(사고 원문): DISPLAY 만 있는 환경에서는 `get_lazy_provider()` 가 X11 백엔드를 고르고, 실제 X11LazyProvider 가 XWayland 위에서 소유합니다 [실측 — tripwire 기록].

## 종료 보고

done:
- **이 PC 실 세션에서 pytest 전체 1회 → 설치본 로그 «[클립보드] 변경 감지» 0** [실측]
  - 2026-11-29 00:25:13–00:26:23 KST 에 실 Wayland 세션 환경 변수로 tripwire 없이 `pytest tests/` 를 실행했습니다. 결과는 737 passed, 45 skipped 였고, 설치본 로그 추가 줄 0, 그중 «변경 감지» 0 입니다.
  - 설치본 프로세스는 그 시간 내내 떠 있었습니다.
  - 한계: 대조는 읽기 전용으로만 했습니다. 쓰기로 대조하면 설치본이 그 내용을 다른 PC 로 offer 해 이번 사고를 직접 재현하게 되기 때문입니다. 설치본의 감지가 살아 있다는 근거는 같은 프로세스가 시작 직후 «변경 감지» 를 낸 기록 1줄뿐입니다.
- **CI Xvfb 잡에서 해당 테스트 skip 아님**
  - `[문서]`: workflow 를 YAML 로 파싱해 `linux`·`linux-wayland` 두 잡의 `env` 에 `IC_TEST_REAL_CLIPBOARD: '1'` 이 있음을 확인했습니다.
  - `[실측]`: 로컬에서 같은 조건(`env -u WAYLAND_DISPLAY -u XDG_SESSION_TYPE -u DBUS_SESSION_BUS_ADDRESS -u XDG_RUNTIME_DIR IC_TEST_REAL_CLIPBOARD=1 xvfb-run -a`)으로 test_lazy_x11·test_lazy_e2e_xvfb 를 돌려 **5 passed, skip 0** 이었습니다. 이 실행 동안 설치본 로그 추가 0줄입니다.
  - Wayland 테스트 5건은 로컬에 pywayland 가 없어서 각 모듈 자체의 조건으로 skip 됐습니다. CI sway 잡은 이제 opt-in 이 켜져 있어 이전과 같은 조건으로 실행됩니다.
- **pytest green** [실측]
  - 헤드리스: 가드 전후 모두 705 passed, 77 skipped 로 같습니다. 가드가 결과를 바꾸지 않았다는 동치 확인입니다.
  - 실 세션: 가드 전에는 tripwire 가 provider 를 막은 탓에 5 failed 였고, 가드 후에는 737 passed, 45 skipped 입니다.
- 공개 저장소이므로 커밋·주석·이 문서에 기기명·사용자명·홈 경로를 넣지 않았습니다.

leftover:
- 없음

blocked:
- 없음

produced:
- 커밋 `d4ecf83` — conftest 로컬 실행법 주석에 `-u XDG_RUNTIME_DIR` 추가(WAYLAND_DISPLAY 가 없으면 libwayland 가 `$XDG_RUNTIME_DIR/wayland-0` 으로 붙기 때문)
- 커밋 `502592a` — `tests/conftest.py`, `tests/test_lazy_x11.py`, `tests/test_lazy_wayland.py`, `tests/test_lazy_e2e_xvfb.py`, `.github/workflows/test.yml`
- 이 회신 문서(같은 브랜치 다음 커밋)
- `.next-tasks.json` 은 이 브랜치에서 바꾸지 않았습니다.

**무응답 시 기본 동작:** 회신이 필요 없습니다. 조율자가 머지한 뒤 원장 항목을 completed 로 옮기면 끝납니다(재확인 날짜 없음).
