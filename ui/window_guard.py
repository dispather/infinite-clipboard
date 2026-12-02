"""프로세스 간 UI 창 중복 실행 가드 — 경량 PID 파일 유틸리티.

`ui/tray.py` 는 import 시점에 X11 접속을 시도하므로 헤드리스 테스트/환경에서
import 에 실패할 수 있다. 창 PID 확인/기록은 pystray/Tk 의존이 없는 이 모듈로
분리해 `main.py` 와 `ui/tray.py`, 헤드리스 단위 테스트가 공통으로 사용한다.
"""

from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path

logger = logging.getLogger("infinite-clipboard.window_guard")

# Windows OpenProcess 권한(PROCESS_QUERY_LIMITED_INFORMATION) 및 살아있는 종료 코드
_WIN_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_WIN_STILL_ACTIVE = 259


def window_pid_file(window_type: str) -> Path:
    """창 종류별 PID 파일 경로를 반환한다.

    `tests/conftest.py` 의 `config._get_config_dir` 패치가 자동 적용되도록
    호출 시점에 지연 임포트한다.
    """
    from config import _get_config_dir

    return _get_config_dir() / f"window_{window_type}.pid"


def _unlink_quiet(path: Path) -> None:
    """PID 파일 삭제 실패는 무시한다 (경쟁 삭제·권한 등)."""
    try:
        path.unlink()
    except OSError:
        pass


def is_pid_alive(pid: int) -> bool:
    """주어진 PID 프로세스가 아직 살아있는지 확인한다."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False

    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(
                _WIN_PROCESS_QUERY_LIMITED_INFORMATION, False, pid,
            )
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return False
                return exit_code.value == _WIN_STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            # ctypes 호출 자체가 불가능한 특수 환경에선 os.kill 폴백
            pass

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # 다른 권한 소유 프로세스가 살아있을 때 POSIX 에서 발생
        return True
    except OSError:
        return False
    return True


def has_live_window(window_type: str) -> bool:
    """해당 창 프로세스가 이미 살아있으면 True, 죽었거나 깨진 PID 파일은 정리 후 False."""
    path = window_pid_file(window_type)
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return False
    except OSError:
        _unlink_quiet(path)
        return False

    try:
        pid = int(raw)
    except ValueError:
        _unlink_quiet(path)
        return False

    if is_pid_alive(pid):
        return True

    _unlink_quiet(path)
    return False


def write_window_pid(window_type: str, pid: int) -> None:
    """살아있는 창 프로세스의 PID 를 임시 파일 + os.replace 로 원자적 기록한다."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return
    path = window_pid_file(window_type)
    tmp = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(
            dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp",
        )
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(str(pid))
        os.replace(tmp, path)
        tmp = None
    except OSError as e:
        logger.debug(f"[창 가드] PID 파일 기록 실패 ({window_type}): {e}")
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def remove_window_pid(window_type: str, expected_pid: int) -> None:
    """파일의 PID 가 expected_pid 와 같을 때만 삭제해 다른 창 프로세스 PID 덮어삭제를 막는다."""
    if isinstance(expected_pid, bool) or not isinstance(expected_pid, int) or expected_pid <= 0:
        return
    path = window_pid_file(window_type)
    try:
        pid = int(path.read_text(encoding="utf-8").strip())
    except (FileNotFoundError, OSError, ValueError):
        return
    if pid == expected_pid:
        _unlink_quiet(path)
