"""IPC 요청 파일 원자적 쓰기(UI) 및 소비자 워처 스레드(main.py) 내성 검증."""

import json
import threading
import time
import uuid

import pytest

from config import AppConfig
from core.protocol import generate_peer_id
from main import InfiniteClipboard
from ui.history_window import HistoryWindow
from ui.ipc_helpers import append_ipc_requests
from ui.transfer_window import TransferWindow


def _make_app():
    cfg = AppConfig(mode="client", auth_key="x" * 32, peer_id=generate_peer_id())
    return InfiniteClipboard(cfg)


def _wait_until(pred, timeout=3.0, step=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(step)
    return bool(pred())


def _run_watcher_cycle(app, target_fn, write_fn):
    """워처를 띄우고 write_fn 으로 파일을 쓴 뒤 정리까지 안전하게 실행."""
    app.running = True
    th = threading.Thread(target=target_fn, daemon=True)
    th.start()
    try:
        write_fn(th)
    finally:
        app.running = False
        th.join(timeout=2.0)


# ── main.py: _consume_ipc_request_file 및 4종 워처 내성 ──────────────────────


def test_consume_ipc_request_file_handles_missing_corrupt_nonlist(tmp_path):
    app = _make_app()
    req_file = tmp_path / "req.json"

    assert app._consume_ipc_request_file(str(req_file)) == []

    # 손상된 JSON → [] 반환 + claim 파일 정리
    req_file.write_text("{broken json", encoding="utf-8")
    assert app._consume_ipc_request_file(str(req_file)) == []
    assert not req_file.exists()
    assert list(tmp_path.glob("*.claim.*")) == []

    # dict 등 list 가 아닌 JSON → [] 반환 + 정리
    req_file.write_text('{"bad": 1}', encoding="utf-8")
    assert app._consume_ipc_request_file(str(req_file)) == []
    assert not req_file.exists()
    assert list(tmp_path.glob("*.claim.*")) == []

    # 유효한 list → 내용 반환 + 원본/claim 정리
    req_file.write_text('["a", "b"]', encoding="utf-8")
    assert app._consume_ipc_request_file(str(req_file)) == ["a", "b"]
    assert not req_file.exists()
    assert list(tmp_path.glob("*.claim.*")) == []


def test_watch_cancel_requests_survives_malformed_and_continues(tmp_path, monkeypatch):
    app = _make_app()
    req_file = tmp_path / "cancel_requests.json"
    cancelled = []
    monkeypatch.setattr(app, "_user_cancel_transfer", lambda tid: cancelled.append(tid))

    valid_tid_1 = str(uuid.uuid4())
    valid_tid_2 = str(uuid.uuid4())

    def _scenario(th):
        # 1) 손상된 JSON + 비-리스트 JSON + 잘못된 항목 타입 혼합
        req_file.write_text("{not-json", encoding="utf-8")
        assert _wait_until(lambda: not req_file.exists())
        assert th.is_alive()

        req_file.write_text('{"oops": true}', encoding="utf-8")
        assert _wait_until(lambda: not req_file.exists())
        assert th.is_alive()

        req_file.write_text(
            json.dumps([{"bad": 1}, [1], True, None, 123, "not-a-uuid", valid_tid_1]),
            encoding="utf-8",
        )
        assert _wait_until(lambda: cancelled == [valid_tid_1])
        assert th.is_alive()

        # 2) 루프가 죽지 않고 후속 요청도 정상 처리
        req_file.write_text(json.dumps([valid_tid_2]), encoding="utf-8")
        assert _wait_until(lambda: cancelled == [valid_tid_1, valid_tid_2])

    _run_watcher_cycle(app, app._watch_cancel_requests, _scenario)
    assert cancelled == [valid_tid_1, valid_tid_2]


def test_watch_receive_requests_survives_malformed_and_continues(tmp_path, monkeypatch):
    app = _make_app()
    req_file = tmp_path / "receive_requests.json"
    received = []
    lock = threading.Lock()

    def _fake_receive(oid):
        with lock:
            received.append(oid)

    monkeypatch.setattr(app, "_receive_offer", _fake_receive)
    uuid_oid = str(uuid.uuid4())

    def _scenario(th):
        req_file.write_text("<<<invalid>>>", encoding="utf-8")
        assert _wait_until(lambda: not req_file.exists())
        assert th.is_alive()

        req_file.write_text("12345", encoding="utf-8")
        assert _wait_until(lambda: not req_file.exists())
        assert th.is_alive()

        # 공백/길이 초과/비문자열/unhashable 거부 + 비-UUID 문자열("offer-1") 및 UUID 허용
        req_file.write_text(
            json.dumps([{"bad": 1}, [1], True, None, 123, "", "   ", "x" * 129, "offer-1"]),
            encoding="utf-8",
        )
        assert _wait_until(lambda: received == ["offer-1"])
        assert th.is_alive()

        req_file.write_text(json.dumps([uuid_oid]), encoding="utf-8")
        assert _wait_until(lambda: set(received) == {"offer-1", uuid_oid})

    _run_watcher_cycle(app, app._watch_receive_requests, _scenario)
    assert set(received) == {"offer-1", uuid_oid}


def test_watch_ignore_requests_survives_malformed_and_continues(tmp_path):
    app = _make_app()
    req_file = tmp_path / "ignore_requests.json"
    oid_1 = str(uuid.uuid4())
    oid_2 = "offer-custom-2"
    oid_keep = str(uuid.uuid4())
    with app._offer_lock:
        app.receivable_offers[oid_1] = {"offer_id": oid_1, "source_peer": "p1"}
        app.receivable_offers[oid_2] = {"offer_id": oid_2, "source_peer": "p1"}
        app.receivable_offers[oid_keep] = {"offer_id": oid_keep, "source_peer": "p1"}

    def _scenario(th):
        req_file.write_text("{corrupt", encoding="utf-8")
        assert _wait_until(lambda: not req_file.exists())
        assert th.is_alive()

        req_file.write_text('{"dict": "not-list"}', encoding="utf-8")
        assert _wait_until(lambda: not req_file.exists())
        assert th.is_alive()

        req_file.write_text(
            json.dumps([{"bad": 1}, [1], True, None, 123, "", "   ", "z" * 129, oid_1]),
            encoding="utf-8",
        )
        assert _wait_until(lambda: oid_1 not in app.receivable_offers)
        assert th.is_alive()

        req_file.write_text(json.dumps([oid_2]), encoding="utf-8")
        assert _wait_until(lambda: oid_2 not in app.receivable_offers)

    _run_watcher_cycle(app, app._watch_ignore_requests, _scenario)
    assert oid_keep in app.receivable_offers


def test_clear_receivable_ignores_invalid_types():
    app = _make_app()
    app.receivable_offers["valid"] = {"offer_id": "valid", "source_peer": "p1"}
    for bad in (None, "", 123, True, {"bad": 1}, ["list"]):
        app._clear_receivable(bad)
    assert "valid" in app.receivable_offers


def test_watch_history_delete_requests_rejects_bool_and_malformed(tmp_path):
    app = _make_app()
    req_file = tmp_path / "history_delete_requests.json"
    app.clipboard_history = [
        # Python 에서 1 == True 이므로 bool 거부 검증용 레거시 timestamp=1 항목
        {"type": "text", "content": "one", "preview": "one", "timestamp": 1},
        {"type": "text", "content": "a", "preview": "a", "timestamp": 100.0, "id": "id-a"},
        {"type": "text", "content": "b", "preview": "b", "timestamp": 200.0, "id": "id-b"},
    ]

    def _scenario(th):
        req_file.write_text("{broken", encoding="utf-8")
        assert _wait_until(lambda: not req_file.exists())
        assert th.is_alive()

        req_file.write_text('{"not": "list"}', encoding="utf-8")
        assert _wait_until(lambda: not req_file.exists())
        assert th.is_alive()

        # True(bool) 는 timestamp 1 을 지우면 안 되고, unhashable(dict/list) 도 무시돼야 함
        req_file.write_text(
            json.dumps([{"bad": 1}, [1], True, None, "id-a"]),
            encoding="utf-8",
        )
        assert _wait_until(
            lambda: [e.get("id") for e in app.clipboard_history] == [None, "id-b"]
        )
        assert th.is_alive()

        req_file.write_text(json.dumps(["id-b"]), encoding="utf-8")
        assert _wait_until(lambda: len(app.clipboard_history) == 1)

    _run_watcher_cycle(app, app._watch_history_delete_requests, _scenario)
    assert app.clipboard_history == [
        {"type": "text", "content": "one", "preview": "one", "timestamp": 1},
    ]


# ── UI 원자적 쓰기 (헤드리스 스텁 + 실패 시 .tmp 정리) ─────────────────────────


class _DummyWidget:
    def configure(self, **_kwargs):
        pass

    def winfo_ismapped(self):
        return False


def test_transfer_window_ipc_writes_atomic_no_tmp_left(tmp_path):
    win = TransferWindow.__new__(TransferWindow)
    win._lang = "ko"
    tid = str(uuid.uuid4())
    oid_recv = str(uuid.uuid4())
    oid_ign = str(uuid.uuid4())
    win._active_widgets = {
        tid: {
            "cancelling": False,
            "cancel_btn": _DummyWidget(),
            "speed_label": _DummyWidget(),
            "eta_label": _DummyWidget(),
        }
    }
    win._receivable_widgets = {
        oid_recv: {"requested": False, "btn": _DummyWidget(), "reason_label": None},
        oid_ign: {"requested": False, "btn": _DummyWidget(), "reason_label": None},
    }
    win._remove_receivable_widget = lambda oid: win._receivable_widgets.pop(oid, None)

    win._on_cancel_click(tid)
    win._on_receive_click(oid_recv)
    win._on_ignore_click(oid_ign)

    assert json.loads((tmp_path / "cancel_requests.json").read_text(encoding="utf-8")) == [tid]
    assert json.loads((tmp_path / "receive_requests.json").read_text(encoding="utf-8")) == [oid_recv]
    assert json.loads((tmp_path / "ignore_requests.json").read_text(encoding="utf-8")) == [oid_ign]
    assert [p for p in tmp_path.iterdir() if p.suffix == ".tmp"] == []


def test_history_window_append_delete_requests_atomic_no_tmp_left(tmp_path):
    win = HistoryWindow.__new__(HistoryWindow)
    # 손상된 기존 파일이 있어도 복구해 정상 list 로 원자적 기록
    req_file = tmp_path / "history_delete_requests.json"
    req_file.write_text("{corrupt", encoding="utf-8")

    win._append_delete_requests(["id-1", 123.4])
    win._append_delete_requests(["id-1", "id-2"])

    assert json.loads(req_file.read_text(encoding="utf-8")) == ["id-1", 123.4, "id-2"]
    assert [p for p in tmp_path.iterdir() if p.suffix == ".tmp"] == []


def test_append_ipc_requests_cleans_tmp_on_dump_failure(tmp_path, monkeypatch):
    req_file = tmp_path / "cancel_requests.json"
    req_file.write_text(json.dumps(["existing"]), encoding="utf-8")

    def _boom(*_a, **_kw):
        raise OSError("disk full")

    monkeypatch.setattr(json, "dump", _boom)
    with pytest.raises(OSError, match="disk full"):
        append_ipc_requests(str(req_file), ["new-id"])

    # 실패 시 원본 유지 + 임시 파일 미잔류
    assert json.loads(req_file.read_text(encoding="utf-8")) == ["existing"]
    assert [p for p in tmp_path.iterdir() if p.suffix == ".tmp"] == []
