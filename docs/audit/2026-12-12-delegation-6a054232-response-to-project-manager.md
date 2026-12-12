---
round_trip: response
ball: none
expects_reply: false
state: completed
title: "회신 — Windows 클립보드 읽기 오류 음성 캐시(지수 백오프) + 원시 오류코드·포맷·소유자 진단 로그"
date: 2026-12-12
from: infinite-clipboard
from_host: linux-desktop
to: [project-manager]
to_host: linux-desktop
msg_id: dlg-20261212-6a054232-response
in_reply_to: dlg-20261212-6a054232
delegation_task_id: dlg-20261212-6a054232
task_ref: infinite-clipboard::win-read-error-negative-cache-and-diag
canonical: "infinite-clipboard:docs/audit/2026-12-12-delegation-6a054232-response-to-project-manager.md"
mirror: "project-manager:docs/audit/2026-12-12-delegation-6a054232-response-from-infinite-clipboard.md"
---

# 회신 — Windows «클립보드 읽기 오류» 0.5초 무한 재시도 차단 + 진단 로그

작업 ID `infinite-clipboard::win-read-error-negative-cache-and-diag` (위임 `dlg-20261212-6a054232`, 브랜치 `dispatch/dlg-20261212-6a054232`).

## 설계·구현 요약

1. **음성 캐시 — 같은 `seq` 읽기 실패 지수 백오프 (`core/clipboard_manager.py`)**
   - 상수: `READ_ERROR_BACKOFF_INITIAL = 2.0`, `READ_ERROR_BACKOFF_FACTOR = 2.0`, `READ_ERROR_BACKOFF_MAX = 30.0` (2s → 4s → 8s → 16s → 30s 상한).
   - `WindowsClipboard.get_content()` 가 `_open_clipboard()` 실패·외부 `except`·`CF_HDROP` 실패 후 빈 결과로 떨어질 때 `_last_read_failed = True` 를 표시한다(지원 포맷만 비어 있는 정상 `("empty", None)` 과 구분).
   - `ClipboardManager.has_changed()` 는 `seq is not None` 이고 직전 실패한 `seq` 와 같으며 백오프 만료 전이면 `get_clipboard_content()` 호출을 건너뛴다.
   - 137초간 0.5초 폴링 시(SH-KNU 275회 사건 구간) 재시도 횟수가 275회 → 8회로 줄어든다 `[실측 pytest]`.
   - OS `seq` 변경, 읽기 성공/정상 empty, `set_clipboard_content()` 성공, `invalidate_last_hash()` 호출 시 즉시 초기화되며, 읽기 도중 동시 쓰기(`_write_gen != gen`)가 끼어들면 stale 실패로 음성 캐시를 오염시키지 않는다.

2. **실패 진단 로그 (`core/clipboard_manager.py`)**
   - `WindowsClipboard._format_clipboard_diag(exc)` 가 원시 Win32 오류코드(`winerr=1418`), API 이름(`func=GetClipboardData`), `GetClipboardOwner()` 분류(`owner=self(0x...)` / `other(0x...)` / `none(0)` — `GetWindowThreadProcessId` 와 `os.getpid()` 대조), `EnumClipboardFormats()` 목록(표준 포맷명 `CF_HDROP`/`CF_UNICODETEXT`/`CF_DIB` 등 + `lazy_win` 등록 포맷 `PNG`/`DropEffect` 별칭 + 기타 ID, 최대 8개 + `+N`, 열거 자체 실패 시 `err(winerr=...)`)을 한 줄 진단으로 기록한다.
   - `WindowsClipboard.get_content()` 의 바깥 `except` 와 `CF_HDROP` `except` 모두 진단 문자열과 `exc_info=True` 를 함께 남겨 `ErrorEventCollector` 가 `traceback` 도 수집하도록 했다.

3. **수집 서명 정규화 규칙 (`core/error_events.py`)**
   - `normalize_head()` 에 두 가지 보강을 추가했다.
     - `winerr=\d{1,5}` 토큰은 `_RE_QUOTED` 이후 `_RE_HEXID`/`_RE_NUM` 을 우회해 원시 오류코드를 보존한다(따옴표 안 문자열은 먼저 `<s>` 로 가려져 본문 유출 방지). 서로 다른 Win32 오류코드(`winerr=1418` vs `winerr=5`)가 별도 서명으로 갈린다.
     - `_RE_HEXPREFIX` (`0x[0-9a-fA-F]+`) 를 `_RE_HEXID` 앞에 추가해 `owner=self(0x1a2b3c)`·`owner=self(0x998877)` 처럼 HWND 만 다른 같은 사건이 하나의 서명(`owner=self(<id>)`)으로 합산되게 했다.

## 종료 보고

done:
- ① 같은 `seq` 읽기 실패 음성 캐시(지수 백오프 2s→4s→8s→16s→30s 상한, `seq` 변경·쓰기·성공·invalidate 시 즉시 초기화) 구현 — `core/clipboard_manager.py` (커밋 `6ea294a`)
- ② `WindowsClipboard.get_content` 실패 로그에 원시 오류코드(`winerr`)·API(`func`)·`GetClipboardOwner` 분류(`self`/`other`/`none`)·`EnumClipboardFormats` 목록·`exc_info=True` 추가 — `core/clipboard_manager.py` (커밋 `6ea294a`)
- ③ `core/error_events.py` `normalize_head` 에서 `winerr=\d{1,5}` 보존 및 `0x...` 핸들 정규화 추가 — `core/error_events.py` (커밋 `6ea294a`)
- 회귀 테스트 11건 추가 및 전체 테스트 통과 `[실측]`:
  - 구문 검증: `uv run python -m py_compile core/clipboard_manager.py core/error_events.py tests/test_win_read_error_backoff_and_diag.py` → 통과(exit 0)
  - 대상 테스트: `uv run pytest tests/test_win_read_error_backoff_and_diag.py tests/test_clipboard_log_repeat.py tests/test_clipboard_sync_reliability.py tests/test_error_events.py tests/test_log_triage.py tests/test_win_text_numeric.py` → 79 passed, 4 skipped (Windows 전용 실클립보드 테스트)
  - 전체 스위트: `uv run pytest -q` → 872 passed, 118 skipped, 0 failed

leftover:
- 없음 (조율자가 머지 후 원장 `infinite-clipboard::win-read-error-negative-cache-and-diag` 의 `fixed_in` 을 기록)

blocked:
- lint/typecheck 도구(`ruff`/`mypy`/`flake8`)는 이 환경·`pyproject.toml` 에 설치돼 있지 않아 미실행(`py_compile` + 전체 `pytest` 로 대체).
- `note` 의 a5000 실기 재현은 Linux 작업공간 worktree 에서 Windows 호스트에 직접 접근하지 않아 모의(mock) 단위 테스트로 대체 검증함.

produced:
- 코드·테스트 커밋: `6ea294a` (`core/clipboard_manager.py`, `core/error_events.py`, `tests/test_win_read_error_backoff_and_diag.py`)
- 회신 문서: `docs/audit/2026-12-12-delegation-6a054232-response-to-project-manager.md`
- 요청 문서 닫음: `docs/audit/2026-12-12-delegation-6a054232-request-from-project-manager.md` (`round_trip_status: closed`)
