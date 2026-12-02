"""app.stop() 락·단일 실행 보장 + 재시작 시 창 중복 가드 + Windows 툴팁 길이 하드닝 테스트."""

import logging
import os
import subprocess
import sys
import threading
import time

from config import AppConfig
from core.protocol import generate_peer_id
from main import InfiniteClipboard
from ui import tray_status, window_guard


def _make_app() -> InfiniteClipboard:
    return InfiniteClipboard(
        AppConfig(
            mode="client",
            auth_key="x" * 32,
            peer_id=generate_peer_id(),
            language="ko",
        )
    )


class _StubNetwork:
    def __init__(self, delay: float = 0.0, on_enter=None):
        self.delay = delay
        self.on_enter = on_enter
        self.calls = 0
        self.finished_at = None

    def stop(self):
        self.calls += 1
        if self.on_enter is not None:
            self.on_enter()
        if self.delay > 0:
            time.sleep(self.delay)
        self.finished_at = time.monotonic()


def test_stop_called_twice_concurrent(monkeypatch, caplog):
    """두 스레드가 동시에 app.stop() 을 호출해도 실제 정리는 1회만 실행되고 2번째 호출자는 완료까지 대기."""
    app = _make_app()
    entered_server_stop = threading.Event()
    server_stub = _StubNetwork(delay=0.15, on_enter=entered_server_stop.set)
    client_stub = _StubNetwork()
    app.server = server_stub
    app.client = client_stub

    close_calls = 0

    def fake_close_windows():
        nonlocal close_calls
        close_calls += 1

    monkeypatch.setattr(app, "_close_windows", fake_close_windows)

    done_times = {}

    def call_stop(key: str):
        app.stop()
        done_times[key] = time.monotonic()

    with caplog.at_level(logging.INFO, logger="infinite-clipboard"):
        t1 = threading.Thread(target=call_stop, args=("first",))
        t1.start()
        assert entered_server_stop.wait(timeout=2.0), "첫 stop() 이 server.stop() 에 진입하지 못함"

        # 첫 stop() 이 server.stop() 에서 대기 중일 때 두 번째 stop() 진입
        t2 = threading.Thread(target=call_stop, args=("second",))
        t2.start()

        t1.join(timeout=3.0)
        t2.join(timeout=3.0)

    assert not t1.is_alive() and not t2.is_alive()
    assert server_stub.calls == 1
    assert client_stub.calls == 1
    assert close_calls == 1
    assert server_stub.finished_at is not None
    assert done_times["first"] >= server_stub.finished_at
    assert done_times["second"] >= server_stub.finished_at

    stop_logs = [r for r in caplog.records if r.message == "Infinite Clipboard 종료"]
    assert len(stop_logs) == 1


def test_stop_called_twice_sequential(monkeypatch, caplog):
    """tray._quit() → finally: app.stop() 순차 2회 호출에서도 정리는 1회만 실행된다."""
    app = _make_app()
    server_stub = _StubNetwork()
    client_stub = _StubNetwork()
    app.server = server_stub
    app.client = client_stub

    close_calls = 0

    def fake_close_windows():
        nonlocal close_calls
        close_calls += 1

    monkeypatch.setattr(app, "_close_windows", fake_close_windows)

    with caplog.at_level(logging.INFO, logger="infinite-clipboard"):
        # tray._quit() 이후 main() 의 finally 에서 한 번 더 호출되는 패턴
        app.stop()
        app.stop()

    assert server_stub.calls == 1
    assert client_stub.calls == 1
    assert close_calls == 1
    stop_logs = [r for r in caplog.records if r.message == "Infinite Clipboard 종료"]
    assert len(stop_logs) == 1


def test_start_resets_stopped_flag_for_reuse(monkeypatch):
    """동일 인스턴스를 stop() 후 start() 로 재시작하면 다음 stop() 이 정상 실행된다."""
    app = _make_app()
    server_stub = _StubNetwork()
    app.server = server_stub
    monkeypatch.setattr(app, "_close_windows", lambda: None)

    app.stop()
    assert server_stub.calls == 1

    # start() 의 네트워크/백그라운드 스레드 부수효과만 끄고 _stopped 리셋 확인
    monkeypatch.setattr(app, "_restore_receivables", lambda: None)
    monkeypatch.setattr(app, "_restore_clipboard_history", lambda: None)
    monkeypatch.setattr(app, "_cleanup_staging", lambda notify=False: None)
    monkeypatch.setattr(app, "_start_client", lambda: None)
    monkeypatch.setattr(app, "_start_error_collection", lambda: None)
    monkeypatch.setattr(app, "_monitor_clipboard", lambda: None)
    monkeypatch.setattr(app, "_watch_cancel_requests", lambda: None)
    monkeypatch.setattr(app, "_watch_receive_requests", lambda: None)
    monkeypatch.setattr(app, "_watch_history_delete_requests", lambda: None)
    monkeypatch.setattr(app, "_watch_ignore_requests", lambda: None)
    app.config.auto_update_check = False

    app.start()
    app.stop()
    assert server_stub.calls == 2


# ── ui/window_guard.py 단위 테스트 ────────────────────────────────────


def test_window_guard_live_pid():
    window_guard.write_window_pid("transfers", os.getpid())
    assert window_guard.has_live_window("transfers") is True
    assert window_guard.window_pid_file("transfers").exists()


def test_window_guard_dead_pid_cleans_stale_file():
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=5.0)
    dead_pid = proc.pid

    pid_file = window_guard.window_pid_file("transfers")
    pid_file.write_text(str(dead_pid), encoding="utf-8")

    assert window_guard.has_live_window("transfers") is False
    assert not pid_file.exists()


def test_window_guard_corrupt_pid_file_cleans_up():
    pid_file = window_guard.window_pid_file("transfers")
    pid_file.write_text("not-a-pid\n", encoding="utf-8")

    assert window_guard.has_live_window("transfers") is False
    assert not pid_file.exists()


def test_window_guard_remove_ignores_other_pid():
    my_pid = os.getpid()
    window_guard.write_window_pid("transfers", my_pid)
    pid_file = window_guard.window_pid_file("transfers")

    window_guard.remove_window_pid("transfers", my_pid + 99999)
    assert pid_file.exists()
    assert pid_file.read_text(encoding="utf-8").strip() == str(my_pid)

    window_guard.remove_window_pid("transfers", my_pid)
    assert not pid_file.exists()


# ── --no-tray _launch_transfer_window 가드 ────────────────────────────


def test_launch_transfer_window_no_tray_skips_when_live_pid_exists(monkeypatch):
    app = _make_app()
    app.tray = None
    app.running = True

    window_guard.write_window_pid("transfers", os.getpid())

    calls = []
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: calls.append((cmd, kw)))

    app._launch_transfer_window()
    time.sleep(0.1)
    assert calls == []


def test_launch_transfer_window_no_tray_records_pid_on_spawn(monkeypatch):
    app = _make_app()
    app.tray = None
    app.running = True

    class _FakeProc:
        pid = 424242

        def terminate(self):
            pass

    calls = []

    def fake_popen(cmd, **kw):
        calls.append((cmd, kw))
        return _FakeProc()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    app._launch_transfer_window()
    deadline = time.time() + 2.0
    while time.time() < deadline and not window_guard.window_pid_file("transfers").exists():
        time.sleep(0.02)

    assert len(calls) == 1
    assert window_guard.window_pid_file("transfers").read_text(encoding="utf-8").strip() == "424242"


# ── Windows 툴팁 상한 절삭 ─────────────────────────────────────────────


def test_fit_tooltip_for_os():
    long_text = "Infinite Clipboard — " + ("a" * 150)
    assert len(long_text) > 127

    fitted_win = tray_status.fit_tooltip_for_os(long_text, "Windows")
    assert len(fitted_win) == 127
    assert fitted_win.endswith("…")

    exact_127 = "x" * 127
    assert tray_status.fit_tooltip_for_os(exact_127, "Windows") == exact_127

    short_text = "Infinite Clipboard — 대기"
    assert tray_status.fit_tooltip_for_os(short_text, "Windows") == short_text

    assert tray_status.fit_tooltip_for_os(long_text, "Linux") == long_text
    assert tray_status.fit_tooltip_for_os(long_text, "Darwin") == long_text
