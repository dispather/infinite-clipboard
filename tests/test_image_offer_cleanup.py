"""M5 회귀 — 이미지 offer 임시 스냅샷 삭제가 _outgoing_fetch_lock 없이 실행되던 문제.

2026-07-03 감사 M5: `_cleanup_offer_image`가 진행 중인 `_serve_fetch`(같은 파일을
스트리밍 중) 와 동시에 `os.remove`를 실행할 수 있었다. Windows 는 열려 있는
파일을 삭제하지 못해(OSError 로 조용히 무시됨) temp 파일이 계속 쌓인다. 수정:
`_serve_fetch` 가 잡는 `_outgoing_fetch_lock` 을 `_cleanup_offer_image` 도 잡아
직렬화한다.
"""

import threading
import time

import pytest

from config import AppConfig
from core.protocol import (
    FETCH_FAIL_ERROR, FETCH_FAIL_MISSING, FETCH_FAIL_SUPERSEDED, MSG_TRANSFER_COMPLETE,
    generate_peer_id,
)
from main import InfiniteClipboard


def _make_app():
    return InfiniteClipboard(AppConfig(
        mode="client", auth_key="x" * 32, peer_id=generate_peer_id(),
    ))


def test_cleanup_offer_image_waits_for_outgoing_fetch_lock(tmp_path):
    app = _make_app()
    img = tmp_path / "snap.png"
    img.write_bytes(b"fake png bytes")
    with app._offer_lock:
        app.current_offer = {
            "offer_id": "x", "kind": "image", "_image_temp": str(img),
        }

    # _serve_fetch 가 파일을 스트리밍 중인 상황을 흉내 — 락을 선점
    app._outgoing_fetch_lock.acquire()
    cleanup_done = threading.Event()

    def run_cleanup():
        app._cleanup_offer_image()
        cleanup_done.set()

    t = threading.Thread(target=run_cleanup, daemon=True)
    t.start()
    time.sleep(0.2)
    try:
        assert not cleanup_done.is_set(), (
            "M5 회귀 — cleanup 이 진행 중인 fetch 의 락을 기다리지 않고 실행됨"
        )
        assert img.exists(), "락 보유 중인데 파일이 이미 삭제됨 (Windows 파일-사용-중 삭제 위험)"
    finally:
        app._outgoing_fetch_lock.release()

    t.join(timeout=2)
    assert cleanup_done.is_set(), "락 해제 후에도 cleanup 이 완료되지 않음"
    assert not img.exists(), "락 해제 후에도 파일이 삭제되지 않음"


def test_cleanup_offer_image_noop_when_no_image_offer():
    """이미지 offer 가 아니면(파일 offer 등) 조용히 아무것도 안 해야 한다."""
    app = _make_app()
    with app._offer_lock:
        app.current_offer = {"offer_id": "y", "kind": "file"}
    app._cleanup_offer_image()  # 예외 없이 통과해야 함


def test_cleanup_offer_image_handles_already_missing_file(tmp_path):
    """파일이 이미 없어도(중복 정리 등) 예외를 전파하지 않아야 한다."""
    app = _make_app()
    missing = tmp_path / "already-gone.png"
    with app._offer_lock:
        app.current_offer = {
            "offer_id": "z", "kind": "image", "_image_temp": str(missing),
        }
    app._cleanup_offer_image()  # OSError(FileNotFoundError) 를 삼켜야 함


@pytest.mark.parametrize("kind,reason", [
    ("image", FETCH_FAIL_SUPERSEDED), ("file", FETCH_FAIL_MISSING),
])
def test_fetch_fails_at_once_when_the_source_vanished_while_waiting(tmp_path, kind, reason):
    """2026-12-08 실기: 앞 전송을 기다리는 사이 새 복사가 이미지 스냅샷을 지우면, 파일 없이
    «완료» 만 보내 수신측이 30초 뒤에야 시간 초과로 끝났다. 바로 실패를 알려야 한다."""
    app = _make_app()
    src = tmp_path / "snap.png"
    src.write_bytes(b"fake png bytes")
    offer = {
        "kind": kind, "created_at": time.time(), "file_paths": [str(src)],
        "metadata": app.file_manager.collect_metadata([str(src)]),
    }
    offer["offer_id"] = offer["metadata"].transfer_id
    if kind == "image":
        offer["_image_temp"] = str(src)
    app.current_offer = offer
    sent, failed = [], []
    app._send_msg_to = lambda msg_type, data, peer: sent.append(msg_type)
    app._send_raw_to = lambda raw, peer: True
    app._send_fetch_fail = lambda offer_id, why, peer: failed.append((offer_id, why, peer))
    requester = generate_peer_id()

    with app._outgoing_fetch_lock:  # 앞 전송이 진행 중
        app._handle_clip_fetch({"offer_id": offer["offer_id"], "requester_peer": requester})
        src.unlink()
    deadline = time.time() + 5
    while not failed and MSG_TRANSFER_COMPLETE not in sent and time.time() < deadline:
        time.sleep(0.02)
    assert failed == [(offer["offer_id"], reason, requester)]
    assert sent == []


def test_completion_without_any_file_wakes_the_waiting_fetch(tmp_path):
    """받는 쪽도 파일 없는 «완료» 를 실패로 끝낸다 — 구버전 원본이 보내도 시간 초과까지
    붙여넣기를 붙잡지 않는다."""
    app = _make_app()
    app._staging_dir = lambda: tmp_path
    src = tmp_path / "snap.png"
    src.write_bytes(b"fake png bytes")
    metadata = app.file_manager.collect_metadata([str(src)])
    done = threading.Event()
    app._active_fetch = {
        "offer_id": metadata.transfer_id, "transfer_id": metadata.transfer_id,
        "event": done, "paths": None, "fail": None,
    }
    app.pending_transfers[metadata.transfer_id] = metadata

    app._handle_transfer_complete({"transfer_id": metadata.transfer_id})

    assert done.is_set()
    assert (app._active_fetch["fail"], app._active_fetch["paths"]) == (FETCH_FAIL_ERROR, None)


def test_copy_over_the_size_limit_tells_the_user_and_sends_nothing(tmp_path):
    app = _make_app()
    app._lang = "ko"
    app.file_manager.max_file_size = 4
    src = tmp_path / "big.bin"
    src.write_bytes(b"over the limit")
    shown, sent = [], []
    app._notify = lambda title, message: shown.append((title, message))
    app._send_raw_msg = lambda raw: sent.append(raw)

    assert app._announce_offer([str(src)]) is None

    assert shown == [("너무 커서 공유하지 않았어요",
                      "한 번에 10 GB 까지 공유할 수 있어요 — 나눠서 복사해 주세요")]
    assert sent == []
