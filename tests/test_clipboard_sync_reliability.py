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
