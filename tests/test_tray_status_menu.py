"""2026-09-28 UX 검토 B1 — TrayApp 이 상태 스냅샷을 아이콘/툴팁/메뉴로 반영하는지.

pystray 는 import 시점에 X11 접속을 시도하므로 헤드리스에선 skip(CI Xvfb 에서 실행).
실제 트레이 아이콘을 띄우지 않고 icon 객체만 가짜로 꽂아 update_icon 배선을 본다.
"""

import os
import sys
import threading
import time
import uuid

import pytest

_SKIP = None
if sys.platform == "linux" and not os.environ.get("DISPLAY"):
    _SKIP = "DISPLAY 없음 (헤드리스) — pystray 가 import 시점에 X11 접속을 시도함"

pytestmark = pytest.mark.skipif(_SKIP is not None, reason=_SKIP or "")

if _SKIP is None:
    from ui import tray as tray_mod


class _FakeIcon:
    def __init__(self):
        self.icon = None
        self.title = ""
        self.menu_updates = 0

    def update_menu(self):
        self.menu_updates += 1


class _App:
    on_state_changed = None
    _lang = "en"

    def __init__(self):
        self.snap = {"mode": "server", "connected": True, "server_host": "", "port": 9999,
                     "peers": [], "startup_error": False, "client_error": "", "active": [],
                     "last_received": None}

    def status_snapshot(self):
        return dict(self.snap)


def _make():
    app = _App()
    tray = tray_mod.TrayApp(app)
    tray.icon = _FakeIcon()
    return app, tray


def test_update_icon_sets_tooltip_and_menu_only_on_change():
    app, tray = _make()
    tray.update_icon()
    assert tray.icon.title == "Infinite Clipboard — Server running — no devices connected"
    assert tray.icon.menu_updates == 1
    tray.update_icon()   # 상태 그대로 → 메뉴 재생성 안 함
    assert tray.icon.menu_updates == 1
    app.snap["peers"] = ["mac-studio"]
    tray.update_icon()
    assert tray.icon.menu_updates == 2
    assert tray._status_lines[1].strip() == "· mac-studio"


def test_busy_badge_image_differs_from_plain_connection_icon():
    app, tray = _make()
    app.snap["peers"] = ["pc"]
    tray.update_icon()
    plain = tray.icon.icon
    app.snap["active"] = [{"filename": "a", "direction": "receive"}]
    tray.update_icon()
    assert tray.icon.icon is not plain
    assert tray.icon.icon is tray_mod.create_icon_image("green", "busy")


def test_menu_items_are_translated_and_status_first():
    app, tray = _make()
    tray.update_icon()
    items = list(tray._menu_items())
    texts = [getattr(i, "text", None) for i in items]
    assert texts[0].startswith("● Server running")
    assert items[0].enabled is False
    assert "Resend Clipboard" in texts
    assert "Clipboard History" in texts and "Quit" in texts


def test_update_menu_items_and_refresh_on_update_change():
    """2026-09-29 자동 업데이트: «업데이트 확인» 은 항상, «업데이트 설치 (vX)» 는 새 버전이 있을 때만.
    업데이트 상태가 바뀌면(상태 줄은 그대로여도) 메뉴를 다시 만든다."""
    app, tray = _make()
    app.snap["update"] = {"version": None, "phase": "idle"}
    tray.update_icon()
    texts = [getattr(i, "text", None) for i in tray._menu_items()]
    assert "Check for Updates" in texts
    assert not any(isinstance(x, str) and x.startswith("Install Update") for x in texts)
    before = tray.icon.menu_updates

    app.snap["update"] = dict(app.snap["update"], version="3.0.99")
    tray.update_icon()
    assert tray.icon.menu_updates == before + 1
    items = list(tray._menu_items())
    install = [i for i in items if getattr(i, "text", "") == "Install Update (v3.0.99)"]
    assert len(install) == 1 and install[0].enabled

    app.snap["update"] = dict(app.snap["update"], phase="downloading")
    tray.update_icon()
    items = list(tray._menu_items())
    dl = [i for i in items if getattr(i, "text", "") == "Downloading Update…"]
    assert len(dl) == 1 and dl[0].enabled is False


# ── pending-receive-tray-signal: 대기 배지 · 메뉴 · 알림 실패 폴백 ──────


def test_pending_badge_image_differs_from_plain_connection_icon():
    app, tray = _make()
    app.snap["peers"] = ["pc"]
    tray.update_icon()
    plain = tray.icon.icon
    app.snap["receivables"] = [
        {"offer_id": "o1", "name": "a.zip", "total_size": 2048, "kind": "file", "created_at": 1.0}
    ]
    tray.update_icon()
    assert tray.icon.icon is not plain
    assert tray.icon.icon is tray_mod.create_icon_image("green", "pending")


def test_receivable_menu_items_refresh_and_click_triggers_receive_offer(monkeypatch):
    app, tray = _make()
    received = []
    done = threading.Event()

    def _receive(oid):
        received.append(oid)
        done.set()

    app.receive_offer = _receive
    tray.update_icon()
    before = tray.icon.menu_updates

    app.snap["receivables"] = [
        {"offer_id": "offer-1", "name": "notes.txt", "total_size": 1024, "kind": "file", "created_at": 2.0}
    ]
    tray.update_icon()
    assert tray.icon.menu_updates == before + 1

    items = list(tray._menu_items())
    texts = [getattr(i, "text", None) for i in items]
    idx = texts.index("Receive: notes.txt (1.0 KB)")
    # 비활성 상태 줄 + 구분선 바로 아래(액션 메뉴 최상단)에 배치
    assert idx > 0 and texts.index("Resend Clipboard") > idx

    items[idx](tray.icon)
    assert done.wait(timeout=2.0), "receive_offer 가 백그라운드 스레드에서 호출되지 않음"
    assert received == ["offer-1"]

    # 5건 초과 시 전송창 열기 요약 항목이 추가되고 클릭 시 transfers 창을 연다
    launched = []
    monkeypatch.setattr(tray, "_launch_window", lambda w: launched.append(w))
    app.snap["receivables"] = [
        {"offer_id": f"o{i}", "name": f"f{i}.bin", "total_size": 10, "kind": "file", "created_at": float(i)}
        for i in range(6)
    ]
    tray.update_icon()
    items = list(tray._menu_items())
    more = [i for i in items if getattr(i, "text", "") == "1 more receivable(s) — Open Transfers"]
    assert len(more) == 1
    more[0](tray.icon)
    assert launched == ["transfers"]


def test_tray_notify_returns_bool_on_success_and_failure(monkeypatch):
    import types
    from core import notify_linux

    monkeypatch.setattr(tray_mod.platform, "system", lambda: "Linux")
    monkeypatch.setattr(notify_linux, "send_plain_notification", lambda *_a, **_k: True)
    assert tray_mod.TrayApp.notify(None, "t", "m") is True

    monkeypatch.setattr(notify_linux, "send_plain_notification", lambda *_a, **_k: False)

    def _boom(**_kw):
        raise NotImplementedError("No usable implementation found!")

    fake_notif = types.SimpleNamespace(notify=_boom)
    monkeypatch.setitem(sys.modules, "plyer.notification", fake_notif)
    monkeypatch.setitem(sys.modules, "plyer", types.SimpleNamespace(notification=fake_notif))
    assert tray_mod.TrayApp.notify(None, "t", "m") is False


def test_status_snapshot_receivables_and_state_change_notifications(tmp_path):
    from config import AppConfig
    from core.protocol import generate_peer_id
    from main import InfiniteClipboard

    app = InfiniteClipboard(AppConfig(
        mode="client", auth_key="x" * 32, peer_id=generate_peer_id(),
    ))
    app._save_transfer_state = lambda *a, **k: None
    events = []
    app.on_state_changed = lambda: events.append("changed")

    peer_a, peer_b = generate_peer_id(), generate_peer_id()
    old_offer = {
        "offer_id": str(uuid.uuid4()), "source_peer": peer_a, "kind": "file",
        "items": [{"name": "old.bin", "size": 10, "hash": ""}],
        "total_size": 10, "created_at": 100.0,
    }
    new_offer = {
        "offer_id": str(uuid.uuid4()), "source_peer": peer_b, "kind": "file",
        "items": [{"name": "new.bin", "size": 2048, "hash": ""}],
        "total_size": 2048, "created_at": 200.0,
    }
    app._add_receivable(old_offer)
    app._add_receivable(new_offer)
    assert len(events) == 2

    recs = app.status_snapshot()["receivables"]
    assert [r["offer_id"] for r in recs] == [new_offer["offer_id"], old_offer["offer_id"]]
    assert recs[0]["name"] == "new.bin" and recs[0]["total_size"] == 2048

    app._mark_receivable_failed(old_offer["offer_id"], "offline")
    assert len(events) == 3

    app._clear_receivable(old_offer["offer_id"])
    assert len(events) == 4
    assert [r["offer_id"] for r in app.status_snapshot()["receivables"]] == [new_offer["offer_id"]]

    # lazy-paste 경로가 같은 발신자의 기존 receivable 을 대체할 때도 알림
    class _OkProvider:
        def is_supported(self, _k):
            return True

        def clear(self):
            pass

        def register_offer(self, _o, _cb):
            return True

    app.config.lazy_paste = True
    app.lazy_provider = _OkProvider()
    app._lazy_provider_inited = True
    app._handle_clip_offer({
        "offer_id": str(uuid.uuid4()), "source_peer": peer_b, "kind": "file",
        "items": [{"name": "lazy.bin", "size": 5, "hash": ""}],
        "total_size": 5, "created_at": 300.0,
    })
    assert len(events) == 5
    assert app.status_snapshot()["receivables"] == []


def test_add_receivable_auto_launches_transfer_window_when_notify_unavailable(monkeypatch):
    from config import AppConfig
    from core.protocol import generate_peer_id
    from main import InfiniteClipboard

    def _offer(peer):
        return {
            "offer_id": str(uuid.uuid4()), "source_peer": peer, "kind": "file",
            "items": [{"name": "doc.pdf", "size": 512, "hash": ""}],
            "total_size": 512, "created_at": time.time(),
        }

    # 1) 알림 성공(True) 시 전송창 자동 오픈 금지
    app_ok = InfiniteClipboard(AppConfig(mode="client", auth_key="x" * 32, peer_id=generate_peer_id()))
    app_ok._save_transfer_state = lambda *a, **k: None
    ok_launches = []
    app_ok._launch_transfer_window = lambda: ok_launches.append("launch")

    class _OkTray:
        def notify(self, _t, _m):
            return True

    app_ok.tray = _OkTray()
    app_ok._add_receivable(_offer(generate_peer_id()))
    assert ok_launches == []
    assert app_ok._fallback_notify_unavailable is False

    # 2) 알림 불가(False) 시 전송창 자동 오픈 + 이후 오퍼도 스팸 없이 바로 오픈
    app_fail = InfiniteClipboard(AppConfig(mode="client", auth_key="x" * 32, peer_id=generate_peer_id()))
    app_fail._save_transfer_state = lambda *a, **k: None
    fail_launches = []
    notify_calls = []
    app_fail._launch_transfer_window = lambda: fail_launches.append("launch")

    class _UnavailableTray:
        def notify(self, t, m):
            notify_calls.append((t, m))
            return False

    app_fail.tray = _UnavailableTray()
    peer = generate_peer_id()
    app_fail._add_receivable(_offer(peer))
    assert len(notify_calls) == 1
    assert len(fail_launches) == 1
    assert app_fail._fallback_notify_unavailable is True
    assert peer not in app_fail._fallback_notified_peers

    app_fail._add_receivable(_offer(generate_peer_id()))
    assert len(notify_calls) == 1, "불가 플래그 이후 _notify 재시도 생략해야 함"
    assert len(fail_launches) == 2
