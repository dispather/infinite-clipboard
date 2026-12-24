"""앱 본체 단일 실행 가드 — 설정 폴더의 잠금 파일 하나로 같은 설정의 중복 실행을 막는다.

왜: 신원(peer_id)·로그·이력·전송 상태가 모두 설정 폴더에 있어, 같은 폴더로 앱이 두 개 뜨면
서버가 나중 연결을 «이미 다른 연결에서 사용 중» 으로 계속 거부한다. 2026-12-20~21 Windows
기기 한 대가 이 상태로 11시간 동안 5초마다 재시도해 «ACK 헤더 수신 실패» 7,787건을 남겼다.

왜 PID 파일이 아니라 OS 파일 잠금인가: 프로세스가 어떻게 죽어도(힙 손상·강제 종료) OS 가
잠금을 풀어 주므로 «죽은 앱이 다음 실행을 막는» 일이 없고, PID 재사용 오판도 없다.

잠금을 쓸 수 없는 환경(읽기 전용 폴더, 잠금 미지원 파일시스템)에서는 가드 없이 실행한다 —
중복 실행보다 앱이 아예 안 뜨는 쪽이 더 나쁘다.
"""

from __future__ import annotations

import errno
import logging
import os
import time
from pathlib import Path
from typing import Optional, Tuple

logger = logging.getLogger(__name__)

_LOCK_NAME = "app.lock"
_SIGNAL_NAME = "second_start.request"
_RETRY_SECONDS = 0.2
# 재시작·업데이트 직후엔 앞 프로세스가 막 끝나는 중일 수 있어 이만큼은 기다린다
DEFAULT_WAIT_SECONDS = 5.0

# 다른 프로세스가 잡고 있음을 뜻하는 errno (flock: EWOULDBLOCK, msvcrt: EACCES/EDEADLOCK)
_HELD_ERRNOS = {errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES, errno.EDEADLK}


def _lock_nonblocking(f) -> None:
    """파일에 배타 잠금을 건다. 이미 잡혀 있으면 OSError."""
    if os.name == "nt":
        import msvcrt

        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock(f) -> None:
    """잠금을 명시적으로 푼다 — Windows 는 닫기만 하면 풀리는 시점이 늦을 수 있다."""
    if os.name == "nt":
        import msvcrt

        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(f.fileno(), fcntl.LOCK_UN)


class InstanceLock:
    """설정 폴더당 앱 본체 하나만 실행되게 하는 잠금. UI 창(`--window`)은 대상이 아니다."""

    def __init__(self, config_dir: Optional[Path] = None):
        if config_dir is None:
            from config import _get_config_dir

            config_dir = _get_config_dir()
        self._lock_path = Path(config_dir) / _LOCK_NAME
        self._signal_path = Path(config_dir) / _SIGNAL_NAME
        self._file = None

    def acquire(self, wait_seconds: float = DEFAULT_WAIT_SECONDS) -> bool:
        """잠금을 얻으면 True. 다른 앱이 wait_seconds 넘게 쥐고 있으면 False."""
        try:
            f = open(self._lock_path, "a+b")
        except OSError as e:
            logger.warning(f"[단일 실행] 잠금 파일을 열 수 없어 가드 없이 실행: {e}")
            return True

        deadline = time.monotonic() + wait_seconds
        while True:
            try:
                _lock_nonblocking(f)
                break
            except OSError as e:
                if e.errno not in _HELD_ERRNOS:
                    f.close()
                    logger.warning(f"[단일 실행] 잠금 미지원 환경 — 가드 없이 실행: {e}")
                    return True
                if time.monotonic() >= deadline:
                    f.close()
                    return False
                time.sleep(_RETRY_SECONDS)

        self._file = f
        self.take_second_start()  # 지난 실행이 남긴 신호는 버린다
        return True

    def release(self) -> None:
        """잠금을 놓는다. 재시작이 새 프로세스를 띄우기 전에 불러야 한다. 여러 번 불러도 안전."""
        f, self._file = self._file, None
        if f is None:
            return
        try:
            _unlock(f)
        except OSError as e:
            logger.debug(f"[단일 실행] 잠금 해제 실패(닫을 때 OS 가 푼다): {e}")
        f.close()

    def signal_second_start(self, version: str, program: str) -> None:
        """[두 번째 프로세스] 이미 떠 있는 앱에게 «이 버전·이 실행 파일이 또 떴다» 를 알린다."""
        tmp = self._signal_path.with_name(f"{_SIGNAL_NAME}.{os.getpid()}")
        try:
            tmp.write_text(f"{version}\n{program}", encoding="utf-8")
            os.replace(tmp, self._signal_path)  # 반쯤 쓴 내용을 읽지 않게
        except OSError as e:
            logger.debug(f"[단일 실행] 신호 파일 쓰기 실패: {e}")

    def take_second_start(self) -> Optional[Tuple[str, str]]:
        """[먼저 뜬 앱] 두 번째 실행 신호가 있었으면 지우고 (버전, 실행 파일)을, 없으면 None."""
        try:
            text = self._signal_path.read_text(encoding="utf-8", errors="replace")
            self._signal_path.unlink()
        except OSError:
            return None
        version, _, program = text.partition("\n")
        return version.strip(), program.strip()
