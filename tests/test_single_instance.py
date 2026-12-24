"""앱 본체 단일 실행 가드(core/single_instance.py)와 main() 연결.

2026-12-20~21: Windows 기기 한 대에서 앱이 두 개 떠 같은 peer_id 로 서버에 붙으려 했고,
거부당한 쪽이 11시간 동안 5초마다 재시도했다.
"""

import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import main
from config import AppConfig
from core import single_instance
from core.protocol import generate_peer_id
from core.single_instance import InstanceLock
from version import __version__

ROOT = Path(__file__).resolve().parent.parent

# 잠금을 쥐고 «ready» 를 찍은 뒤 stdin 이 닫힐 때까지 버틴다
_HOLDER = """
import sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from core.single_instance import InstanceLock
lock = InstanceLock(Path(sys.argv[2]))
print("ready" if lock.acquire(0) else "held", flush=True)
sys.stdin.read()
"""


@pytest.fixture
def holder(tmp_path):
    p = subprocess.Popen(
        [sys.executable, "-c", _HOLDER, str(ROOT), str(tmp_path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8",
    )
    assert p.stdout.readline().strip() == "ready"
    yield p
    if p.poll() is None:
        p.kill()
    p.wait(timeout=10)
    p.stdin.close()
    p.stdout.close()


def test_second_process_is_refused_and_killed_holder_frees_the_lock(holder, tmp_path):
    lock = InstanceLock(tmp_path)
    assert lock.acquire(0) is False
    holder.kill()  # 비정상 종료 — 정리 코드가 돌지 않아도 다음 실행이 막히면 안 된다
    holder.wait(timeout=10)
    assert lock.acquire(5) is True
    lock.release()


def test_acquire_waits_for_the_previous_process_to_finish(holder, tmp_path):
    """설정 재시작·업데이트: 앞 프로세스가 끝나는 중이면 기다렸다가 이어받는다."""
    threading.Timer(0.5, holder.kill).start()
    started = time.monotonic()
    lock = InstanceLock(tmp_path)
    assert lock.acquire(10) is True
    assert time.monotonic() - started >= 0.3
    lock.release()


def test_release_lets_the_next_one_in_and_is_idempotent(tmp_path):
    first, second = InstanceLock(tmp_path), InstanceLock(tmp_path)
    assert first.acquire(0) is True
    first.release()
    first.release()
    assert second.acquire(0) is True
    second.release()


def test_other_config_dir_is_independent(holder, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    lock = InstanceLock(other)
    assert lock.acquire(0) is True
    lock.release()


def test_unsupported_lock_runs_without_guard(tmp_path, monkeypatch):
    def _unsupported(f):
        raise OSError(95, "Operation not supported")

    monkeypatch.setattr(single_instance, "_lock_nonblocking", _unsupported)
    assert InstanceLock(tmp_path).acquire(0) is True


def test_unopenable_lock_file_runs_without_guard(tmp_path):
    assert InstanceLock(tmp_path / "missing-dir").acquire(0) is True


def test_second_start_signal_is_taken_once_and_stale_one_is_dropped(tmp_path):
    running, second = InstanceLock(tmp_path), InstanceLock(tmp_path)
    second.signal_second_start("3.0.1", "/opt/app")  # 지난 실행이 남긴 신호
    assert running.acquire(0) is True
    assert running.take_second_start() is None
    second.signal_second_start("3.0.2", "/opt/app")
    assert running.take_second_start() == ("3.0.2", "/opt/app")
    assert running.take_second_start() is None
    assert [p.name for p in tmp_path.iterdir()] == ["app.lock"]  # 임시 파일을 남기지 않는다
    running.release()


# ── main() 연결 ──────────────────────────────────────────────────────


def test_main_exits_without_starting_the_app_when_already_running(holder, tmp_path, monkeypatch):
    monkeypatch.setattr(main, "InstanceLock", lambda: InstanceLock(tmp_path))
    monkeypatch.setattr(InstanceLock.acquire, "__defaults__", (0,))
    monkeypatch.setattr(main, "_setup_logging", lambda **kw: None)
    monkeypatch.setattr(sys, "argv", ["main.py", "--no-tray"])
    monkeypatch.setattr(main, "load_config", lambda: pytest.fail("설정을 읽기 전에 끝나야 한다"))
    monkeypatch.setattr(main, "InfiniteClipboard", lambda c: pytest.fail("앱이 시작됨"))
    main.main()
    assert InstanceLock(tmp_path).take_second_start() == (__version__, main._program_path())


_SAME = main._program_path()


@pytest.mark.parametrize("version,program,shown,restarted", [
    (__version__, _SAME, ["이미 실행 중이에요"], False),
    ("0.0.1", _SAME, ["이미 실행 중이에요"], False),
    ("999.0.0", _SAME, [], True),  # 업데이트 설치 중 구버전을 먼저 다시 띄운 경우
    # 다른 경로의 새 버전 — 재시작해도 옛 버전이 다시 뜰 뿐이라 끊지 않고 알리기만 한다
    ("999.0.0", "/another/copy", ["이미 실행 중이에요"], False),
])
def test_running_app_reacts_to_a_second_start(
    tmp_path, monkeypatch, version, program, shown, restarted,
):
    lock = InstanceLock(tmp_path)
    assert lock.acquire(0) is True
    lock.signal_second_start(version, program)

    class App:
        running = True
        _lang = "ko"
        _restart_requested = False
        instance_lock = lock

        def __init__(self):
            self.shown = []

        def _notify(self, title, message):
            self.shown.append(title)
            self.running = False

        def stop(self):
            self.running = False

    app = App()
    monkeypatch.setattr(main.time, "sleep", lambda s: None)
    main._watch_config_for_restart(app)
    assert (app.shown, app._restart_requested) == (shown, restarted)
    lock.release()


def _app_with_lock(tmp_path):
    app = main.InfiniteClipboard(AppConfig(
        mode="client", auth_key="x" * 32, peer_id=generate_peer_id()))
    app.instance_lock = InstanceLock(tmp_path)
    assert app.instance_lock.acquire(0) is True
    return app


def test_stop_releases_the_lock_only_after_the_server_port_is_closed(tmp_path):
    app = _app_with_lock(tmp_path)
    held_while_closing = []

    class Server:
        def stop(self):
            held_while_closing.append(not InstanceLock(tmp_path).acquire(0))

    app.server = Server()
    app.stop()
    assert held_while_closing == [True]
    nxt = InstanceLock(tmp_path)
    assert nxt.acquire(0) is True
    nxt.release()


def test_hung_cleanup_does_not_block_the_next_start(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "STOP_LOCK_RELEASE_SECONDS", 0.2)
    app = _app_with_lock(tmp_path)
    hang = threading.Event()

    class Server:
        def stop(self):
            hang.wait(20)

    app.server = Server()
    stopping = threading.Thread(target=app.stop, daemon=True)
    stopping.start()
    nxt = InstanceLock(tmp_path)
    assert nxt.acquire(5) is True
    assert stopping.is_alive()
    nxt.release()
    hang.set()
    stopping.join(5)
