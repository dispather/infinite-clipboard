"""core/lazy_wayland.py _on_send 단위 테스트 (헤드리스 환경 포함 실행)."""

import importlib
import logging
import os
import sys
import threading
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
    prov._serialized_for_mime = lambda _mime: data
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

    prov._on_send(None, "text/uri-list", w_fd)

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

    prov._on_send(None, "text/uri-list", w_fd)

    with os.fdopen(r_fd, "rb") as rf:
        assert rf.read() == payload
    # w_fd 는 이미 닫혔으므로 os.fstat 시 EBADF 여야 함
    with pytest.raises(OSError):
        os.fstat(w_fd)


def test_wayland_on_send_closes_fd_when_serialization_raises(lazy_wayland_mod, caplog):
    """os.fdopen 진입 전 _serialized_for_mime 에서 예외가 나면 finally 가 fd 를 1회 닫고
    WARNING 로그를 남겨야 한다."""
    prov = _bare_provider(lazy_wayland_mod)

    def _boom(_mime):
        raise RuntimeError("serialization boom")

    prov._serialized_for_mime = _boom
    r_fd, w_fd = os.pipe()
    os.close(r_fd)

    caplog.set_level(logging.WARNING, logger=lazy_wayland_mod.logger.name)
    prov._on_send(None, "text/uri-list", w_fd)

    assert any(
        r.levelno == logging.WARNING and "Wayland lazy send 처리 실패" in r.getMessage()
        for r in caplog.records
    )
    with pytest.raises(OSError):
        os.fstat(w_fd)
