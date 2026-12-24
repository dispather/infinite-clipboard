"""core/lazy_wayland.py send 처리 단위 테스트 (헤드리스 환경 포함 실행)."""

import importlib
import logging
import os
import sys
import threading
import time
import types

import pytest


@pytest.fixture
def lazy_wayland_mod(monkeypatch):
    """pywayland 미설치(.venv 등) 환경에서도 core.lazy_wayland._on_send 를 격리 로드."""
    try:
        mod = importlib.import_module("core.lazy_wayland")
    except ModuleNotFoundError:
        pywayland_pkg = types.ModuleType("pywayland")
        pywayland_client = types.ModuleType("pywayland.client")
        pywayland_client.Display = object

        proto_pkg = types.ModuleType("core._wayland_proto")
        proto_wayland = types.ModuleType("core._wayland_proto.wayland")
        proto_wayland.WlSeat = object
        proto_ext = types.ModuleType("core._wayland_proto.ext_data_control_v1")
        proto_ext.ExtDataControlManagerV1 = object

        monkeypatch.setitem(sys.modules, "pywayland", pywayland_pkg)
        monkeypatch.setitem(sys.modules, "pywayland.client", pywayland_client)
        monkeypatch.setitem(sys.modules, "core._wayland_proto", proto_pkg)
        monkeypatch.setitem(sys.modules, "core._wayland_proto.wayland", proto_wayland)
        monkeypatch.setitem(sys.modules, "core._wayland_proto.ext_data_control_v1", proto_ext)
        monkeypatch.delitem(sys.modules, "core.lazy_wayland", raising=False)
        mod = importlib.import_module("core.lazy_wayland")
        try:
            yield mod
        finally:
            sys.modules.pop("core.lazy_wayland", None)
        return
    yield mod


def _bare_provider(lazy_wayland, data: bytes = b"file:///tmp/a.txt\r\n"):
    """Display 연결 없이 _on_send 만 테스트하기 위한 최소 인스턴스 생성."""
    prov = lazy_wayland.WaylandLazyProvider.__new__(lazy_wayland.WaylandLazyProvider)
    prov._lock = threading.Lock()
    prov._offer = {"offer_id": "test-offer", "kind": "file"}
    prov._fetch_cb = lambda _oid: None
    prov._cache = None
    prov._serialized_for_mime = lambda _mime, _offer, _cb: data
    return prov


def test_wayland_on_send_broken_pipe_logs_info_without_double_close(
    lazy_wayland_mod, caplog, monkeypatch,
):
    """요청자가 파이프를 먼저 닫아 BrokenPipeError 가 발생해도 예외 전파 없이 INFO 로 기록하고
    os.fdopen 이 이미 닫은 fd 를 finally 에서 중복 os.close 하지 않아야 한다."""
    prov = _bare_provider(lazy_wayland_mod, b"x" * (128 * 1024))
    r_fd, w_fd = os.pipe()
    os.close(r_fd)  # read 쪽 즉시 닫아 write 시 BrokenPipeError 유발

    close_calls = []
    real_close = os.close

    def _spy_close(fd):
        close_calls.append(fd)
        return real_close(fd)

    monkeypatch.setattr(lazy_wayland_mod.os, "close", _spy_close)
    caplog.set_level(logging.INFO, logger=lazy_wayland_mod.logger.name)

    prov._serve_send("text/uri-list", w_fd, prov._offer, prov._fetch_cb)

    assert close_calls == [], f"os.fdopen 소유 fd 를 중복 os.close 함: {close_calls}"
    assert any(
        r.levelno == logging.INFO and "파이프 조기 종료" in r.getMessage()
        for r in caplog.records
    )
    assert not any(r.levelno >= logging.WARNING for r in caplog.records)


def test_wayland_on_send_normal_pipe_writes_data_and_closes_once(lazy_wayland_mod):
    """정상 파이프에서는 payload 를 전부 쓰고 fd 가 1회 닫혀야 한다."""
    payload = b"file:///tmp/hello.txt\r\n"
    prov = _bare_provider(lazy_wayland_mod, payload)
    r_fd, w_fd = os.pipe()

    prov._serve_send("text/uri-list", w_fd, prov._offer, prov._fetch_cb)

    with os.fdopen(r_fd, "rb") as rf:
        assert rf.read() == payload
    # w_fd 는 이미 닫혔으므로 os.fstat 시 EBADF 여야 함
    with pytest.raises(OSError):
        os.fstat(w_fd)


def test_wayland_on_send_closes_fd_when_serialization_raises(lazy_wayland_mod, caplog):
    """os.fdopen 진입 전 _serialized_for_mime 에서 예외가 나면 finally 가 fd 를 1회 닫고
    WARNING 로그를 남겨야 한다."""
    prov = _bare_provider(lazy_wayland_mod)

    def _boom(_mime, _offer, _cb):
        raise RuntimeError("serialization boom")

    prov._serialized_for_mime = _boom
    r_fd, w_fd = os.pipe()
    os.close(r_fd)

    caplog.set_level(logging.WARNING, logger=lazy_wayland_mod.logger.name)
    prov._serve_send("text/uri-list", w_fd, prov._offer, prov._fetch_cb)

    assert any(
        r.levelno == logging.WARNING and "Wayland lazy send 처리 실패" in r.getMessage()
        for r in caplog.records
    )
    with pytest.raises(OSError):
        os.fstat(w_fd)


# ── 등록 ↔ fetch 교착 (함정 #46, 2026-12 Linux 로그 48회) ─────────────────


class _FakeSource:
    def __init__(self):
        self.dispatcher = {}

    def offer(self, _mime):
        pass

    def destroy(self):
        pass


class _FakeDisplay:
    """등록 roundtrip 도중 곧바로 send 가 오는 상황(셸이 새 selection 을 즉시 읽음)."""

    def __init__(self, prov, write_fds):
        self.prov, self.write_fds = prov, write_fds

    def roundtrip(self):
        source = self.prov._source
        for fd in self.write_fds:
            source.dispatcher["send"](source, "image/png", fd)


def _registering_provider(lazy_wayland, write_fds):
    prov = _bare_provider(lazy_wayland)
    del prov._serialized_for_mime  # 실제 구현 사용
    prov._fetch_lock = threading.Lock()
    prov._bind_ok = True
    prov._source = None
    prov._pending = None
    prov._manager = types.SimpleNamespace(create_data_source=_FakeSource)
    prov._device = types.SimpleNamespace(set_selection=lambda _source: None)
    prov._dpy = _FakeDisplay(prov, write_fds)
    prov._ensure_thread = lambda: threading.Thread(
        target=prov._drain_pending, daemon=True).start()
    return prov


def _read_all(fd):
    with os.fdopen(fd, "rb") as f:
        return f.read()


def test_register_returns_while_an_immediate_read_waits_for_network_data(lazy_wayland_mod):
    """register_offer 를 부른 스레드가 곧 청크를 받을 스레드다 — 등록이 fetch 를 기다리면
    아무도 청크를 못 읽어 시간 초과(12초)까지 멈춘다."""
    r_fd, w_fd = os.pipe()
    prov = _registering_provider(lazy_wayland_mod, [w_fd])
    arrived = threading.Event()

    def fetch(_offer_id):
        assert arrived.wait(20), "네트워크 스레드가 등록에 묶여 데이터가 안 옴"
        return lazy_wayland_mod.FetchedContent(kind="image", data=b"PNG")

    started = time.monotonic()
    assert prov.register_offer({"offer_id": "o1", "kind": "image"}, fetch) is True
    assert time.monotonic() - started < 1.5
    arrived.set()  # 등록이 끝나야 네트워크 스레드가 청크를 읽는다
    assert _read_all(r_fd) == b"PNG"


def test_read_waiting_behind_another_fetch_skips_a_replaced_offer(lazy_wayland_mod):
    """앞선 fetch 를 기다리는 동안 새 offer 로 바뀌면 옛 것을 받으러 가지 않는다
    (main 이 «받기 실패» 알림을 띄운다)."""
    prov = _registering_provider(lazy_wayland_mod, [])
    old = {"offer_id": "old", "kind": "image"}
    prov._offer = old
    calls = []
    prov._fetch_lock.acquire()  # 앞선 fetch 진행 중
    r_fd, w_fd = os.pipe()
    worker = threading.Thread(
        target=prov._serve_send, args=("image/png", w_fd, old, calls.append), daemon=True)
    worker.start()
    time.sleep(0.1)
    with prov._lock:
        prov._offer = {"offer_id": "new", "kind": "image"}
    prov._fetch_lock.release()
    assert _read_all(r_fd) == b""
    assert calls == []


def test_concurrent_reads_of_one_offer_fetch_once(lazy_wayland_mod):
    pipes = [os.pipe() for _ in range(3)]
    prov = _registering_provider(lazy_wayland_mod, [w for _, w in pipes])
    calls = []

    def fetch(offer_id):
        calls.append(offer_id)
        time.sleep(0.2)
        return lazy_wayland_mod.FetchedContent(kind="image", data=b"PNG")

    assert prov.register_offer({"offer_id": "o1", "kind": "image"}, fetch) is True
    assert [_read_all(r) for r, _ in pipes] == [b"PNG"] * 3
    assert calls == ["o1"]
