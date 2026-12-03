"""옵션 1 복사 즉시성·신뢰성 5대 수리 회귀 테스트.

Windows CI(xxhash + pillow + pywin32) 에서도 그대로 실행되도록
customtkinter/pystray 를 모듈 최상단에서 import 하지 않는다.
"""

import io
import time
import uuid

import pytest
from PIL import Image

from config import AppConfig
from core import clipboard_manager as cm

_REAL_LINUX_START_WATCH = cm.LinuxClipboard._start_watch
from core.lazy_clipboard import is_windows_user_paste_requester
from core.protocol import CLIP_OFFER_KIND_IMAGE, generate_peer_id
from main import (
    HARD_PEEK_GRACE_SECONDS,
    InfiniteClipboard,
    _GracePeek,
    _canonical_image_hash,
)


def _make_app(mode: str = "client") -> InfiniteClipboard:
    return InfiniteClipboard(AppConfig(
        mode=mode,
        server_host="127.0.0.1",
        auth_key="x" * 32,
        peer_id=generate_peer_id(),
        tailscale_trust=False,
    ))


def _make_png(color=(10, 120, 220), size=(8, 8)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color=color).save(buf, format="PNG")
    return buf.getvalue()


class _FakeHandler:
    """에코·시퀀스·재시도 테스트용 경량 클립보드 핸들러."""

    def __init__(self):
        self.content = ("empty", None)
        self.seq = 1
        self.set_results = []
        self.writes = []

    def get_content(self):
        return self.content

    def get_sequence_number(self):
        return self.seq

    def set_content(self, content_type, data):
        if self.set_results:
            ok = self.set_results.pop(0)
            if not ok:
                return False
        self.writes.append((content_type, data))
        self.content = (content_type, data)
        self.seq += 1
        return True


def test_ignore_window_empty_or_stale_cache_does_not_cause_echo(monkeypatch):
    """수신 set_clipboard_content 직후 _ignore_until 동안 일시적으로 empty/옛 캐시가
    읽히더라도 _last_content_hash 가 오염돼 만료 직후 역발신 에코를 내면 안 된다."""
    fake_clock = {"t": 100.0}
    monkeypatch.setattr(cm.time, "monotonic", lambda: fake_clock["t"])

    mgr = cm.ClipboardManager()
    handler = _FakeHandler()
    handler.content = ("text", "old-local")
    mgr._handler = handler

    assert mgr.set_clipboard_content("text", "incoming-remote") is True

    # 유예 구간 동안 핸들러가 일시적으로 empty 또는 옛 캐시를 반환하는 상황 모사
    handler.content = ("empty", None)
    assert mgr.has_changed() == (False, "", None)

    handler.content = ("text", "stale-klipper-cache")
    assert mgr.has_changed() == (False, "", None)

    # 유예 만료 후 실제 수신 텍스트가 읽혀도 에코로 재발신되면 안 됨
    fake_clock["t"] += cm.WRITE_IGNORE_SECONDS + 0.2
    handler.content = ("text", "incoming-remote")
    assert mgr.has_changed() == (False, "", None)


def test_same_content_recopy_detected_when_sequence_advances_after_cooldown(monkeypatch):
    """같은 텍스트를 사용자가 명시적으로 다시 Ctrl+C 해 OS 시퀀스 번호가 올라가면
    쿨다운 이후에는 재발신해야 하고, 쿨다운 이내 연속 시퀀스 증가는 무시해야 한다."""
    fake_clock = {"t": 200.0}
    monkeypatch.setattr(cm.time, "monotonic", lambda: fake_clock["t"])

    mgr = cm.ClipboardManager()
    handler = _FakeHandler()
    handler.content = ("text", "hello-same")
    mgr._handler = handler

    assert mgr.has_changed() == (True, "text", "hello-same")
    assert mgr.has_changed() == (False, "", None)

    # 쿨다운(RECOPY_COOLDOWN_SECONDS) 이내 시퀀스 증가는 이중 기록으로 보고 무시
    fake_clock["t"] += 0.3
    handler.seq += 1
    assert mgr.has_changed() == (False, "", None)

    # 쿨다운 이후 시퀀스 증가는 사용자의 명시적 재복사로 인정
    fake_clock["t"] += cm.RECOPY_COOLDOWN_SECONDS + 0.1
    handler.seq += 1
    assert mgr.has_changed() == (True, "text", "hello-same")


def test_receive_write_failure_retries_in_background_and_blocks_reverse_echo(tmp_path, monkeypatch):
    """OpenClipboard 경합 등으로 수신 즉시 쓰기가 실패하면 백그라운드에서 재시도해
    최종 반영하고, 재시도 대기 중에는 로컬 옛 텍스트를 거꾸로 발신하지 않아야 한다."""
    app = _make_app("client")
    monkeypatch.setattr(app, "_get_history_file", lambda: str(tmp_path / "hist.json"))
    handler = _FakeHandler()
    handler.content = ("text", "old-local-text")
    handler.set_results = [False, False, True]  # 2회 실패 후 3회째 성공
    app.clipboard._handler = handler
    app.clipboard._last_content_hash = app.clipboard._calculate_hash("text", "old-local-text")

    sent = []
    monkeypatch.setattr(app, "_is_network_active", lambda: True)
    monkeypatch.setattr(app, "_send_clipboard", lambda ct, c: sent.append((ct, c)) or True)
    monkeypatch.setattr("main.CLIP_WRITE_RETRY_INTERVAL_SECONDS", 0.02)

    app.running = True
    try:
        app._handle_clipboard_received({"content_type": "text", "content": "remote-text"})
        # 재시도 대기 중에는 로컬 옛 내용이 절대 발신되면 안 됨
        assert app._has_pending_clip_write() is True
        if app._is_network_active() and not app._lazy_owns_clipboard() and not app._has_pending_clip_write():
            app.clipboard.has_changed()
        assert sent == []

        deadline = time.monotonic() + 2.0
        while app._has_pending_clip_write() and time.monotonic() < deadline:
            time.sleep(0.02)

        assert app._has_pending_clip_write() is False
        assert handler.content == ("text", "remote-text")
        assert len(app.clipboard_history) == 1
        assert app.clipboard_history[0]["content"] == "remote-text"
    finally:
        app.stop()


def test_send_failure_invalidates_last_hash_so_reconnect_resends(monkeypatch):
    """클라이언트 연결 끊김 등으로 _send_clipboard 가 False 를 반환하면 직전 해시를
    무효화해 다음 연결 복구 폴링에서 같은 텍스트가 다시 전송돼야 한다."""
    import main

    app = _make_app("client")
    handler = _FakeHandler()
    handler.content = ("text", "copied-during-drop")
    app.clipboard._handler = handler

    send_outcomes = [False, True]
    sent_payloads = []

    def fake_send(ct, c):
        ok = send_outcomes.pop(0)
        if ok:
            sent_payloads.append((ct, c))
        return ok

    monkeypatch.setattr(app, "_is_network_active", lambda: True)
    monkeypatch.setattr(app, "_send_clipboard", fake_send)
    monkeypatch.setattr(app, "_add_to_history", lambda *a: None)

    ticks = {"n": 0}

    def stop_after_two(_interval):
        ticks["n"] += 1
        if ticks["n"] >= 2:
            app.running = False

    monkeypatch.setattr(main.time, "sleep", stop_after_two)
    app.running = True
    app._monitor_clipboard()

    assert sent_payloads == [("text", "copied-during-drop")]


def test_windows_user_paste_requester_classification_and_quick_paste(tmp_path, monkeypatch):
    """Win+V(CLIPBRDWNDCLASS)·자기 PID·백그라운드 explorer.exe 는 peek 으로 차단하고,
    포그라운드 앱 또는 OpenClipboard(NULL) 사용자 붙여넣기는 0.35s~2.0s 구간에서 허용한다."""
    import platform as platform_module

    # 순수 판정 함수 검증
    assert is_windows_user_paste_requester(100, 1, 100, "AnyClass", "app.exe", 100) is False
    assert is_windows_user_paste_requester(100, 1, 200, "CLIPBRDWNDCLASS", "explorer.exe", 200) is False
    assert is_windows_user_paste_requester(100, 1, 200, "CabinetWClass", "C:\\Windows\\explorer.exe", 300) is False
    assert is_windows_user_paste_requester(100, 1, 200, "CabinetWClass", "C:\\Windows\\explorer.exe", 200) is True
    assert is_windows_user_paste_requester(100, 0, None, "", "", None) is True

    # _provider_fetch 통합 검증
    monkeypatch.setattr(platform_module, "system", lambda: "Windows")
    app = _make_app("client")
    app.config.fetch_grace_seconds = 2.0
    oid = str(uuid.uuid4())
    fetched = []
    monkeypatch.setattr(app, "_fetch_offer", lambda o: fetched.append(o) or "ok")

    class _Provider:
        def __init__(self, user_paste):
            self.user_paste = user_paste

        def is_likely_user_paste(self):
            return self.user_paste

    # 1) 0.35초 미만은 user_paste=True 여도 무조건 GracePeek 차단
    app.lazy_provider = _Provider(True)
    with app._offer_lock:
        app.received_offers[oid] = {
            "offer_id": oid, "kind": "image", "source_peer": generate_peer_id(),
            "_registered_at": time.time() - (HARD_PEEK_GRACE_SECONDS / 2),
        }
    with pytest.raises(_GracePeek):
        app._provider_fetch(oid)

    # 2) 1.5초 시점 + 백그라운드 peek(False) → 여전히 GracePeek 차단
    app.lazy_provider = _Provider(False)
    with app._offer_lock:
        app.received_offers[oid]["_registered_at"] = time.time() - 1.5
    with pytest.raises(_GracePeek):
        app._provider_fetch(oid)

    # 3) 1.5초 시점 + 실제 사용자 붙여넣기(True) → 즉시 fetch 허용
    app.lazy_provider = _Provider(True)
    assert app._provider_fetch(oid) == "ok"
    assert fetched == [oid]


def test_image_pixel_digest_suppresses_recompressed_remote_echo(monkeypatch):
    """원격 이미지가 OS 클라우드 클립보드/RDP 를 거쳐 다른 압축 바이트(예: BMP 경유 PNG)로
    로컬에 다시 나타나도, 동일 픽셀 해시로 인식해 10초 내 반사 offer 를 막아야 한다."""
    app = _make_app("client")
    png_orig = _make_png(color=(42, 160, 90), size=(6, 6))

    # BMP 경유 재인코딩으로 바이트 표현이 다른 동일 픽셀 PNG 생성
    bmp_buf = io.BytesIO()
    Image.open(io.BytesIO(png_orig)).convert("RGB").save(bmp_buf, format="BMP")
    re_buf = io.BytesIO()
    Image.open(io.BytesIO(bmp_buf.getvalue())).save(re_buf, format="PNG", compress_level=1)
    png_recompressed = re_buf.getvalue()

    assert _canonical_image_hash(png_orig) == _canonical_image_hash(png_recompressed)

    sent_raw = []
    monkeypatch.setattr(app, "_send_raw_msg", lambda raw: sent_raw.append(raw) or True)

    with app._offer_lock:
        app.received_offers["remote-1"] = {
            "offer_id": "remote-1",
            "source_peer": generate_peer_id(),
            "kind": CLIP_OFFER_KIND_IMAGE,
            "items": [{"name": "clipboard.png", "size": len(png_orig), "hash": _canonical_image_hash(png_orig)}],
            "total_size": len(png_orig),
            "created_at": time.time(),
            "_registered_at": time.time(),
        }

    # 자동 감지 경로(force=False)는 반사 억제
    assert app._announce_image_offer(png_recompressed) is None
    assert sent_raw == []

    # 사용자가 트레이에서 수동 "클립보드 다시 보내기"(force=True) 시에는 발신 허용
    assert app._announce_image_offer(png_recompressed, force=True) is True
    assert len(sent_raw) == 1


def test_resend_current_clipboard_handles_active_empty_and_offline(monkeypatch):
    """트레이 수동 '클립보드 다시 보내기' 가 활성/빈 클립보드/미연결 분기를 정확히 탄다."""
    app = _make_app("client")
    handler = _FakeHandler()
    app.clipboard._handler = handler

    notices = []
    monkeypatch.setattr(app, "_notify", lambda title, msg: notices.append((title, msg)))
    sent = []
    monkeypatch.setattr(app, "_send_clipboard", lambda ct, c: sent.append((ct, c)) or True)

    # 1) 빈 클립보드
    assert app.resend_current_clipboard() is False
    assert len(notices) == 1

    # 2) 내용 있지만 네트워크 미연결
    handler.content = ("text", "manual-resend")
    monkeypatch.setattr(app, "_is_network_active", lambda: False)
    assert app.resend_current_clipboard() is False
    assert len(notices) == 2

    # 3) 네트워크 활성 → 강제 재발신 성공
    monkeypatch.setattr(app, "_is_network_active", lambda: True)
    assert app.resend_current_clipboard() is True
    assert sent == [("text", "manual-resend")]


# ── 추가 신뢰성·성능 감사 회귀 테스트 (Bugs #1~#9 + #13) ────────────────────


def _make_linux_handler(monkeypatch, tool="xclip"):
    monkeypatch.setattr(cm.LinuxClipboard, "_init_klipper_dbus", lambda self: None)
    monkeypatch.setattr(cm.LinuxClipboard, "_init_cli_tools", lambda self: setattr(self, "tool", tool))
    monkeypatch.setattr(cm.LinuxClipboard, "_start_watch", lambda self: None)
    return cm.LinuxClipboard()


def test_linux_get_sequence_number_not_shadowed_by_macos_method(monkeypatch):
    """Bug #3: LinuxClipboard.get_sequence_number 가 macOS 중복 메서드로 덮여있지 않아야 함."""
    handler = _make_linux_handler(monkeypatch)
    assert handler.get_sequence_number() is None

    handler._watch_proc = object()
    handler._change_seq = 7
    assert handler.get_sequence_number() == 7

    # Klipper D-Bus + _glib_ctx 모드에서도 get_sequence_number 호출 시 D-Bus 시그널을 드레인
    handler._watch_proc = None
    handler._klipper_iface = object()

    class _FakeGlibCtx:
        def __init__(self):
            self.calls = 0

        def iteration(self, may_block):
            self.calls += 1
            if self.calls == 1:
                handler._on_klipper_changed()
                return True
            return False

    handler._glib_ctx = _FakeGlibCtx()
    assert handler.get_sequence_number() == 8


def test_has_changed_discards_stale_read_on_concurrent_set_clipboard(monkeypatch):
    """Bug #2: has_changed() 가 OS 클립보드를 읽는 동안 set_clipboard_content() 가
    실행되면 stale 읽기를 폐기하고 _last_content_hash 를 덮어쓰지 않아야 한다."""
    import threading

    mgr = cm.ClipboardManager()
    entered_read = threading.Event()
    release_read = threading.Event()

    class _SlowRaceHandler:
        def __init__(self):
            self.seq = 1

        def get_sequence_number(self):
            return self.seq

        def get_content(self):
            entered_read.set()
            release_read.wait(timeout=2.0)
            return ("text", "stale-local")

        def set_content(self, ct, data):
            self.seq += 1
            return True

    mgr._handler = _SlowRaceHandler()

    result_box = []
    t = threading.Thread(target=lambda: result_box.append(mgr.has_changed()), daemon=True)
    t.start()
    assert entered_read.wait(timeout=2.0)

    assert mgr.set_clipboard_content("text", "remote-new") is True
    expected_hash = mgr._calculate_hash("text", "remote-new")

    release_read.set()
    t.join(timeout=2.0)

    assert result_box == [(False, "", None)]
    assert mgr._last_content_hash == expected_hash


def test_has_changed_skips_get_content_when_seq_unchanged(monkeypatch):
    """Bug #4: OS 시퀀스 번호가 변하지 않았고 _last_content_hash 가 있으면
    get_clipboard_content() 를 건너뛰고 즉시 (False, '', None) 반환."""
    fake_clock = {"t": 300.0}
    monkeypatch.setattr(cm.time, "monotonic", lambda: fake_clock["t"])

    mgr = cm.ClipboardManager()
    handler = _FakeHandler()
    handler.content = ("text", "cached-item")
    read_calls = {"n": 0}
    orig_get = handler.get_content

    def counting_get():
        read_calls["n"] += 1
        return orig_get()

    handler.get_content = counting_get
    mgr._handler = handler

    # 초기 읽기(last_hash is None)는 읽어야 함
    assert mgr.has_changed() == (True, "text", "cached-item")
    assert read_calls["n"] == 1

    # seq 동일 → get_content 호출 없이 건너뜀
    assert mgr.has_changed() == (False, "", None)
    assert mgr.has_changed() == (False, "", None)
    assert read_calls["n"] == 1

    # invalidate_last_hash 후에는 다시 읽어야 함
    mgr.invalidate_last_hash()
    assert mgr.has_changed() == (True, "text", "cached-item")
    assert read_calls["n"] == 2

    # 시퀀스 없음(None, X11 폴백)일 때는 매번 읽어야 함
    handler.get_sequence_number = lambda: None
    mgr.invalidate_last_hash()
    assert mgr.has_changed() == (True, "text", "cached-item")
    assert mgr.has_changed() == (False, "", None)
    assert read_calls["n"] == 4


def test_mac_clipboard_subprocess_timeouts_return_safe_fallbacks(monkeypatch, caplog):
    """Bug #5: MacClipboard 의 osascript / pbpaste 호출이 timeout 을 전달하고
    TimeoutExpired 시 경고 로그 후 안전한 폴백을 반환해야 한다."""
    import builtins
    import logging
    import subprocess

    caplog.set_level(logging.WARNING, logger="core.clipboard_manager")
    real_import = builtins.__import__

    def no_appkit(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "AppKit":
            raise ImportError("no AppKit in test")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", no_appkit)

    seen_timeouts = []

    def timeout_run(cmd, **kwargs):
        seen_timeouts.append((cmd[0], kwargs.get("timeout")))
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout"))

    monkeypatch.setattr(subprocess, "run", timeout_run)

    mac = cm.MacClipboard()
    assert mac.get_files() is None
    assert mac.get_content() == ("empty", None)
    assert mac._get_image_from_clipboard() is None
    import base64
    buf = io.BytesIO()
    Image.new("RGB", (2, 2), color=(1, 2, 3)).save(buf, format="PNG")
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    assert mac._set_image_to_clipboard(b64) is False

    # 읽기 3초, 쓰기 5초 타임아웃 전달 확인
    assert ("osascript", 3) in seen_timeouts
    assert ("pbpaste", 3) in seen_timeouts
    assert ("osascript", 5) in seen_timeouts
    assert any("타임아웃" in r.getMessage() for r in caplog.records)


def test_linux_watch_exit_clears_watch_proc_and_falls_back_to_polling(monkeypatch, caplog):
    """Bug #6: wl-paste --watch 프로세스가 비정상 종료하면 _watch_proc 을 None 으로
    정리해 직접 폴링 모드로 자동 전환되어야 한다."""
    import logging
    import subprocess

    caplog.set_level(logging.WARNING, logger="core.clipboard_manager")

    class _DyingStdout:
        def __init__(self):
            self._lines = ["CHANGED\n", ""]

        def readline(self):
            if self._lines:
                return self._lines.pop(0)
            return ""

    class _DyingWatchProc:
        def __init__(self):
            self.stdout = _DyingStdout()
            self._polls = 0

        def poll(self):
            self._polls += 1
            return None if self._polls <= 1 else 1

    handler = _make_linux_handler(monkeypatch, tool="wl-paste")
    handler._watch_cached_content = ("text", "stale-cached")
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: _DyingWatchProc())
    monkeypatch.setattr(handler, "_read_content_via_cli", lambda: ("text", "fresh-polled"))

    _REAL_LINUX_START_WATCH(handler)
    handler._watch_thread.join(timeout=2.0)

    assert handler._watch_proc is None
    assert handler.get_sequence_number() is None
    assert handler.get_content() == ("text", "fresh-polled")
    assert any("wl-paste --watch" in r.getMessage() for r in caplog.records)


def test_windows_lazy_do_register_pumps_messages_avoiding_abba_deadlock(monkeypatch):
    """Bug #1: _do_register 가 WINDOWS_CLIPBOARD_LOCK 대기 중 Win32 메시지를
    펌핑해 동시 EmptyClipboard() → WM_DESTROYCLIPBOARD AB-BA 교착을 피해야 한다."""
    import ctypes
    import sys
    import threading
    import types

    loaded_here = "core.lazy_win" not in sys.modules
    saved_modules = {k: sys.modules.get(k) for k in ("win32clipboard", "win32con", "win32gui")}
    had_windll = hasattr(ctypes, "windll")

    try:
        if loaded_here:
            fake_w32clip = types.SimpleNamespace(
                RegisterClipboardFormat=lambda name: 49152 if name == "PNG" else 49153,
                OpenClipboard=lambda hwnd=None: None,
                EmptyClipboard=lambda: None,
                CloseClipboard=lambda: None,
            )
            fake_w32con = types.SimpleNamespace(
                WM_APP=0x8000,
                WM_RENDERFORMAT=0x0305,
                WM_RENDERALLFORMATS=0x0306,
                WM_DESTROYCLIPBOARD=0x0307,
                WM_DESTROY=0x0002,
                WM_CLOSE=0x0010,
                CF_HDROP=15,
                CF_DIB=8,
                HWND_MESSAGE=-3,
            )
            fake_w32gui = types.SimpleNamespace(
                PumpWaitingMessages=lambda: 0,
                PostMessage=lambda *a: None,
                PostQuitMessage=lambda *a: None,
                DefWindowProc=lambda *a: 0,
                UnregisterClass=lambda *a: None,
            )
            sys.modules["win32clipboard"] = fake_w32clip
            sys.modules["win32con"] = fake_w32con
            sys.modules["win32gui"] = fake_w32gui
            if not had_windll:
                fake_fn = types.SimpleNamespace(restype=None, argtypes=None)
                fake_k32 = types.SimpleNamespace(
                    GlobalAlloc=lambda f, s: 1,
                    GlobalLock=lambda h: 1,
                    GlobalUnlock=lambda h: None,
                )
                fake_u32 = types.SimpleNamespace(
                    SetClipboardData=lambda fmt, h: 1,
                    GetOpenClipboardWindow=types.SimpleNamespace(restype=None),
                    GetForegroundWindow=types.SimpleNamespace(restype=None),
                )
                ctypes.windll = types.SimpleNamespace(kernel32=fake_k32, user32=fake_u32)

        import core.lazy_win as lw

        prov = lw.WindowsLazyProvider()
        prov._hwnd = 12345
        prov._offer = {"offer_id": "old", "kind": "image"}

        destroy_processed = threading.Event()
        pump_calls = {"n": 0}

        def fake_pump():
            pump_calls["n"] += 1
            if not destroy_processed.is_set():
                # 네트워크 스레드의 EmptyClipboard() 가 보낸 WM_DESTROYCLIPBOARD 시뮬레이션
                prov._wndproc(prov._hwnd, lw.win32con.WM_DESTROYCLIPBOARD, 0, 0)
                destroy_processed.set()
            return 0

        monkeypatch.setattr(lw.win32gui, "PumpWaitingMessages", fake_pump)
        monkeypatch.setattr(lw.win32clipboard, "OpenClipboard", lambda hwnd=None: None)
        monkeypatch.setattr(lw.win32clipboard, "EmptyClipboard", lambda: None)
        monkeypatch.setattr(lw.win32clipboard, "CloseClipboard", lambda: None)
        monkeypatch.setattr(lw._u32, "SetClipboardData", lambda fmt, h: 1)

        # 다른 스레드가 WINDOWS_CLIPBOARD_LOCK 을 쥔 채 WM_DESTROYCLIPBOARD 처리를 기다리는 AB-BA 상황
        lock_acquired_by_other = threading.Event()

        def other_thread():
            cm.WINDOWS_CLIPBOARD_LOCK.acquire()
            try:
                lock_acquired_by_other.set()
                assert destroy_processed.wait(timeout=1.5), "메시지 펌프 미동작 → AB-BA 교착!"
            finally:
                cm.WINDOWS_CLIPBOARD_LOCK.release()

        t = threading.Thread(target=other_thread, daemon=True)
        t.start()
        assert lock_acquired_by_other.wait(timeout=1.0)

        new_offer = {"offer_id": "new", "kind": "image"}
        assert prov._do_register(new_offer, lambda oid: None) is True
        t.join(timeout=1.0)
        assert pump_calls["n"] >= 1
        assert prov._offer is new_offer
    finally:
        if loaded_here:
            sys.modules.pop("core.lazy_win", None)
            for k, v in saved_modules.items():
                if v is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = v
            if not had_windll and hasattr(ctypes, "windll"):
                delattr(ctypes, "windll")


def test_handle_clipboard_received_clears_lazy_provider_before_write(tmp_path, monkeypatch):
    """Bug #9: 원격 텍스트 수신 시 lazy_provider 가 클립보드를 소유 중이면 쓰기 전에 clear() 호출."""
    app = _make_app("client")
    monkeypatch.setattr(app, "_get_history_file", lambda: str(tmp_path / "hist.json"))
    order = []

    class _FakeLazy:
        def __init__(self):
            self.owned = True

        def owns_clipboard(self):
            return self.owned

        def clear(self):
            order.append("lazy_clear")
            self.owned = False

    handler = _FakeHandler()

    def spy_set(ct, data):
        order.append(("set_content", ct, data))
        return True

    handler.set_content = spy_set
    app.clipboard._handler = handler
    app.lazy_provider = _FakeLazy()

    app._handle_clipboard_received({"content_type": "text", "content": "remote-text"})

    assert app.lazy_provider.owned is False
    assert order == ["lazy_clear", ("set_content", "text", "remote-text")]


def test_retry_race_pending_set_before_history_and_stale_retry_cannot_overwrite_newer(tmp_path, monkeypatch):
    """Bug #13: (a) 실패 시 _add_to_history 전에 _pending_clip_write 등록,
    (b) 재시도 대기 중 새 텍스트가 도착하면 옛 텍스트 재시도가 새 텍스트를 덮어쓰지 않아야 함."""
    import threading

    app = _make_app("client")
    monkeypatch.setattr(app, "_get_history_file", lambda: str(tmp_path / "hist.json"))
    monkeypatch.setattr("main.CLIP_WRITE_RETRY_INTERVAL_SECONDS", 0.01)

    pending_at_history = []
    orig_add_history = app._add_to_history

    def spy_history(ct, c):
        pending_at_history.append((c, app._has_pending_clip_write()))
        return orig_add_history(ct, c)

    monkeypatch.setattr(app, "_add_to_history", spy_history)

    first_retry_entered = threading.Event()
    allow_first_retry_return = threading.Event()
    writes = []
    call_idx = {"n": 0}

    class _RaceHandler:
        def get_sequence_number(self):
            return 1

        def set_content(self, ct, data):
            call_idx["n"] += 1
            n = call_idx["n"]
            if n == 1:
                return False  # text1 즉시 쓰기 실패 → 백그라운드 재시도 큐잉
            if n == 2:
                # 재시도 스레드가 text1 쓰기에 진입한 상태에서 잠시 멈춰 text2 수신과 경합 유도
                first_retry_entered.set()
                allow_first_retry_return.wait(timeout=2.0)
                writes.append(data)
                return True
            writes.append(data)
            return True

    app.clipboard._handler = _RaceHandler()
    app.running = True
    try:
        app._handle_clipboard_received({"content_type": "text", "content": "text-1"})
        assert pending_at_history == [("text-1", True)]

        assert first_retry_entered.wait(timeout=2.0)
        # text-1 재시도가 write lock 안에서 진행 중일 때 text-2 도착
        t2 = threading.Thread(
            target=lambda: app._handle_clipboard_received({"content_type": "text", "content": "text-2"}),
            daemon=True,
        )
        t2.start()
        time.sleep(0.05)  # t2 가 apply_lock 대기 상태에 들어가도록
        allow_first_retry_return.set()
        t2.join(timeout=2.0)

        deadline = time.monotonic() + 2.0
        while app._has_pending_clip_write() and time.monotonic() < deadline:
            time.sleep(0.01)

        # 직렬화로 인해 반드시 text-2 가 마지막(최종 클립보드 상태)이어야 함
        assert writes[-1] == "text-2", f"옛 텍스트가 새 텍스트를 덮어씀: {writes}"
    finally:
        allow_first_retry_return.set()
        app.stop()


def test_recv_all_mid_frame_timeout_closes_connection_without_ping(caplog):
    """Bug #7: 4바이트 헤더 소비 후 또는 부분 수신 중 socket.timeout 이 발생하면
    MSG_PING 을 보내며 루프를 계속하지 않고 연결을 즉시 끊어야 한다."""
    import logging
    import socket as sock_mod
    import struct
    from core import network as net

    caplog.set_level(logging.WARNING, logger="core.network")

    # 1) 부분 수신(pos > 0) 중 timeout → MidFrameTimeoutError
    class _PartialTimeoutSock:
        def __init__(self):
            self.calls = 0

        def recv(self, n):
            self.calls += 1
            if self.calls == 1:
                return b"ab"  # 4바이트 중 2바이트만 수신
            raise sock_mod.timeout("stalled")

    with pytest.raises(net.MidFrameTimeoutError):
        net._recv_all(_PartialTimeoutSock(), 4)

    # 2) 헤더(4바이트)는 다 읽고 페이로드 첫 recv 에서 timeout(pos == 0) → PING 전송 없이 연결 종료
    class _PayloadTimeoutSock:
        def __init__(self):
            self.step = 0
            self.sent = []
            self.closed = False

        def recv(self, n):
            self.step += 1
            if self.step == 1:
                return struct.pack(">I", 128)  # 4바이트 헤더
            raise sock_mod.timeout("payload timeout")

        def sendall(self, data):
            self.sent.append(data)

        def shutdown(self, how):
            pass

        def close(self):
            self.closed = True

    sock = _PayloadTimeoutSock()
    client = net.NetworkClient("127.0.0.1", 1, "k", "dev")
    client.running = True
    client.connected = True
    client.socket = sock

    client._receive()

    assert client.connected is False
    assert client.socket is None
    assert sock.closed is True
    assert sock.sent == []  # PING 보내지 않음


def test_half_open_missed_pings_closes_client_and_server_sockets(caplog):
    """Bug #8: keepalive PING 에 연속 2회 무응답이면 half-open 연결을 즉시 끊고
    NetworkClient 소켓 fd 를 닫아 누수를 막아야 한다. 또한 PONG 수신 시 카운터가 초기화돼야 한다."""
    import logging
    import socket as sock_mod
    import struct
    from core import network as net
    from core.protocol import Protocol, MSG_PONG

    caplog.set_level(logging.WARNING, logger="core.network")

    class _IdleTimeoutSock:
        def __init__(self, responses=None):
            self.responses = list(responses or [])
            self.sent = []
            self.closed = False

        def recv(self, n):
            if self.responses:
                item = self.responses.pop(0)
                if isinstance(item, BaseException):
                    raise item
                return item
            raise sock_mod.timeout("idle")

        def sendall(self, data):
            self.sent.append(data)

        def shutdown(self, how):
            pass

        def close(self):
            self.closed = True

    proto = Protocol("k")
    pong_frame = proto.create_message(MSG_PONG)
    pong_hdr, pong_body = pong_frame[:4], pong_frame[4:]

    # 1) timeout 1회 → PING 1회 → PONG 수신 → 카운터 리셋 → 다시 2회 무응답 후 3번째 timeout 에 종료
    sock = _IdleTimeoutSock([
        sock_mod.timeout("t1"),
        pong_hdr,
        pong_body,
        sock_mod.timeout("t2"),
        sock_mod.timeout("t3"),
        sock_mod.timeout("t4"),
    ])
    client = net.NetworkClient("127.0.0.1", 1, "k", "dev")
    client.running = True
    client.connected = True
    client.socket = sock
    disconnected = []
    client.on_disconnected = lambda reason="": disconnected.append(True)

    client._receive()  # t1 → PING #1, missed=1
    assert client.connected is True and client._missed_pings == 1
    client._receive()  # PONG → missed=0
    assert client.connected is True and client._missed_pings == 0
    client._receive()  # t2 → PING #2, missed=1
    assert client.connected is True and client._missed_pings == 1
    client._receive()  # t3 → PING #3, missed=2
    assert client.connected is True and client._missed_pings == 2
    client._receive()  # t4 → missed>=2 → half-open 종료 + fd 닫기
    assert client.connected is False
    assert client.socket is None
    assert sock.closed is True
    assert len(sock.sent) == 3
    assert len(disconnected) == 1

    # 2) 서버 측 _handle_client 도 half-open 무응답 시 즉시 연결을 정리해야 함
    server_sock, peer_sock = sock_mod.socketpair()
    server = net.NetworkServer(port=0, auth_key="k", tailscale_trust=False, bind_address="127.0.0.1")
    server.running = True
    server_sock.settimeout(0.05)

    import threading
    t = threading.Thread(target=server._handle_client, args=(server_sock, ("127.0.0.1", 9999)), daemon=True)
    t.start()
    try:
        # 핸드셰이크 완료 (challenge 읽고 response 보내고 ack 읽기)
        peer_sock.settimeout(2.0)
        ch_hdr = peer_sock.recv(4)
        ch_len = struct.unpack(">I", ch_hdr)[0]
        ch = proto.parse_message(net._recv_all(peer_sock, ch_len))
        s_nonce = ch["data"]["server_nonce"]
        from core.protocol import generate_nonce, compute_handshake_hmac
        c_nonce = generate_nonce()
        hmac_val = compute_handshake_hmac("k", s_nonce, c_nonce)
        peer_sock.sendall(proto.create_handshake_response(c_nonce, "ghost", hmac_val, generate_peer_id()))
        ack_hdr = peer_sock.recv(4)
        ack_len = struct.unpack(">I", ack_hdr)[0]
        net._recv_all(peer_sock, ack_len)

        # 이후 peer_sock 이 PING 에 전혀 응답하지 않으면 3회 타임아웃(~0.15s) 내에 서버 스레드가 종료해야 함
        t.join(timeout=2.0)
        assert not t.is_alive(), "서버가 half-open 연결을 2회 무응답 후 끊지 않음"
        assert len(server.clients) == 0
    finally:
        server.running = False
        try:
            peer_sock.close()
        except OSError:
            pass

