"""v3.0 S2c: lazy offer/fetch 오케스트레이션 loopback 통합 테스트.

실제 localhost 소켓으로 server + client InfiniteClipboard 를 띄우고, OS 클립보드/GUI
없이 lazy 흐름 전체를 검증한다:
  copy(_announce_offer) → MSG_CLIP_OFFER → client 등록 → paste(fetch_callback 호출)
  → MSG_CLIP_FETCH → source 가 FILE_READY/CHUNK/END/COMPLETE 를 requester 에게만
  targeted 전송 → client 조립 → FetchedContent(paths) 반환.

이 개발 환경은 헤드리스라 OS provider round-trip 은 못 돌리지만(각 백엔드 CI 가 담당),
**오케스트레이션 로직(라우팅·offer 상태·fetch 대기·eager 제거)** 은 stub provider 로
종단 검증한다. provider 는 fetch_callback 을 캡처만 하고, 테스트가 paste 처럼 호출한다.
"""

import json
import logging
import os
import socket
import threading
import time
import uuid

import pytest

from config import AppConfig
from core.protocol import generate_peer_id
from main import FetchFailure, InfiniteClipboard


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _wait_until(predicate, timeout: float = 4.0, interval: float = 0.02) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


_KEY = "loopback-shared-secret-key-0123456789ab"  # 강한 키 (자동 업그레이드 회피)


class _StubProvider:
    """OS 등록 대신 fetch_callback 을 캡처하는 lazy provider 더미.

    register_offer 가 (offer, fetch_callback) 을 보관하면, 테스트가 paste 를 흉내내
    fetch_callback(offer_id) 를 직접 호출한다(= OS 가 paste 시점에 부르는 것과 동치).
    """

    def __init__(self):
        self.captured = None
        self.cleared = 0

    def is_supported(self, kind):
        return kind in ("file", "image")

    def register_offer(self, offer, fetch_callback):
        self.captured = (offer, fetch_callback)
        return True

    def owns_clipboard(self):
        # 핸들러 단위 테스트는 모니터 루프를 안 돌리므로 항상 False (소유 추적 불필요).
        return False

    def clear(self):
        self.cleared += 1

    def stop(self):
        pass


def _make_app(mode, port, download_path, lazy_paste=True) -> InfiniteClipboard:
    download_path.mkdir(parents=True, exist_ok=True)
    cfg = AppConfig(
        mode=mode,
        server_host="127.0.0.1",
        port=port,
        auth_key=_KEY,
        peer_id=generate_peer_id(),
        download_path=str(download_path),
        tailscale_trust=False,
        bind_address="127.0.0.1",
        # 테스트는 paste 를 즉시 시뮬레이션(fetch_cb 직접 호출)하므로 grace 끔(eager).
        # 타이밍 가드 자체는 test_provider_fetch_grace_gate 가 별도 검증.
        fetch_grace_seconds=0,
        # v3.0.5: lazy round-trip 테스트는 opt-in lazy 경로(lazy_paste=True)를 검증한다.
        # 기본(False) '받기' 모드는 test_offer_default_receive_mode 가 별도 검증.
        lazy_paste=lazy_paste,
    )
    return InfiniteClipboard(cfg)


def _setup_pair(tmp_path):
    """연결된 server+client 쌍. 양쪽에 stub provider 설치.

    반환: (server_app, client_app, server_stub, client_stub). source 가 누구냐에
    따라 receiver 쪽 stub 의 captured 를 본다 (server 복사→client_stub, 반대→server_stub).
    """
    port = _free_port()
    server_app = _make_app("server", port, tmp_path / "srv_dl")
    client_app = _make_app("client", port, tmp_path / "cli_dl")

    server_stub, client_stub = _StubProvider(), _StubProvider()
    server_app.lazy_provider = server_stub
    server_app._lazy_provider_inited = True
    client_app.lazy_provider = client_stub
    client_app._lazy_provider_inited = True

    server_app._start_server()
    client_app._start_client()

    assert _wait_until(lambda: client_app.client and client_app.client.connected), \
        "client 가 연결되지 않음"
    assert _wait_until(lambda: len(server_app.peers) == 1), \
        "server 가 client peer 를 학습하지 못함"
    return server_app, client_app, server_stub, client_stub


def test_lazy_file_roundtrip_loopback(tmp_path):
    """copy→offer→(paste)fetch→targeted 전송→조립 종단. eager 자동전송 없음 확인."""
    src = tmp_path / "src"
    src.mkdir()
    f1 = src / "a.txt"; f1.write_bytes(b"hello-A " * 2000)       # ~16KB
    f2 = src / "b.bin"; f2.write_bytes(bytes(range(256)) * 300)  # ~76KB
    file_paths = [str(f1), str(f2)]

    server_app, client_app, _server_stub, stub = _setup_pair(tmp_path)
    try:
        # 1. source(서버) 복사 → offer broadcast (eager 전송 안 함)
        server_app._announce_offer(file_paths)

        # 2. client 가 offer 수신 + stub 에 등록 (paste 전엔 전송 0)
        assert _wait_until(lambda: stub.captured is not None, timeout=4.0), \
            "client 가 offer 를 등록하지 못함"
        offer, fetch_cb = stub.captured
        assert offer["kind"] == "file"
        assert offer["source_peer"] == server_app.config.peer_id
        # 아직 아무 파일도 수신 안 됨 (lazy — paste 전)
        with client_app._transfers_lock:
            assert len(client_app.pending_transfers) == 0

        # 3. paste 흉내 — fetch_callback 호출 (전송 완료까지 블록)
        fetched = fetch_cb(offer["offer_id"])

        # 4. 검증 — 조립된 파일 내용이 원본과 일치
        assert fetched.kind == "file"
        assert len(fetched.paths) == 2, f"paths={fetched.paths}"
        for p in fetched.paths:
            assert os.path.exists(p), f"스테이징 파일 없음: {p}"
        got = sorted(open(p, "rb").read() for p in fetched.paths)
        want = sorted([f1.read_bytes(), f2.read_bytes()])
        assert got == want, "조립된 내용이 원본과 불일치"
    finally:
        client_app.stop()
        server_app.stop()


def test_offer_default_receive_mode(tmp_path):
    """v3.0.5 기본 동작: lazy_paste=False 면 offer 가 lazy provider 에 등록되지 않고
    (클립보드 미소유 → 매니저/앱의 자동 read 가 전송을 트리거할 수 없음) 받기 목록에 들어간다.
    '받기'(_receive_offer)로만 download_path 에 수신된다."""
    src = tmp_path / "src"; src.mkdir()
    # 파일명은 test_lazy_file_roundtrip_loopback 의 "a.txt" 와 겹치면 실제 OS
    # 임시 staging 디렉토리(/tmp/ic_clipboard, 테스트 간 공유되는 고정 경로)에서
    # rename_with_counter 정책이 발동해 "a (1).txt" 로 저장되고, 아래 dest 단언이
    # 실행 순서에 따라 flaky 하게 실패한다 (감사 세션 중 발견, C1~C7과는 무관).
    f1 = src / "receive-mode.txt"; f1.write_bytes(b"hello-receive " * 1000)  # ~13KB

    port = _free_port()
    server_app = _make_app("server", port, tmp_path / "srv_dl")  # 송신측 (lazy_paste 무관)
    client_app = _make_app("client", port, tmp_path / "cli_dl", lazy_paste=False)
    server_stub, client_stub = _StubProvider(), _StubProvider()
    server_app.lazy_provider = server_stub
    server_app._lazy_provider_inited = True
    client_app.lazy_provider = client_stub
    client_app._lazy_provider_inited = True
    server_app._start_server()
    client_app._start_client()
    try:
        assert _wait_until(lambda: client_app.client and client_app.client.connected)
        assert _wait_until(lambda: len(server_app.peers) == 1)

        server_app._announce_offer([str(f1)])

        # 받기 목록엔 들어오되, provider 에는 등록되지 않아야 한다 (자동전송 원천 차단)
        assert _wait_until(lambda: len(client_app.receivable_offers) == 1, timeout=4.0), \
            "offer 가 받기 목록에 안 들어옴"
        assert client_stub.captured is None, "받기 모드인데 provider 등록됨 (자동전송 위험)"

        # '받기' 실행 → download_path 저장 + 목록 비워짐
        offer_id = next(iter(client_app.receivable_offers))
        client_app._receive_offer(offer_id)
        dest = os.path.join(client_app.config.download_path, "receive-mode.txt")
        assert os.path.exists(dest), f"받기 저장 안 됨: {dest}"
        assert open(dest, "rb").read() == f1.read_bytes()
        assert len(client_app.receivable_offers) == 0
    finally:
        client_app.stop()
        server_app.stop()


def test_lazy_image_roundtrip_loopback(tmp_path):
    """이미지 복사(raw PNG bytes)→offer(kind=image)→fetch→FetchedContent.data 바이트 일치 (S3).

    2026-07-11: ClipboardManager.get_clipboard_content() 가 이미지를 raw bytes 로
    반환하도록 바뀌어(capture-only 최적화), _announce_image_offer 도 더 이상
    base64 str 을 받지 않는다 — 여기서도 그대로 bytes 를 넘긴다.
    """
    png = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 200  # ~51KB 임의 바이너리

    server_app, client_app, _server_stub, stub = _setup_pair(tmp_path)
    try:
        # source(서버) 이미지 복사 → offer broadcast (kind=image)
        server_app._announce_image_offer(png)
        assert _wait_until(lambda: stub.captured is not None, timeout=4.0), \
            "이미지 offer 등록 안 됨"
        offer, fetch_cb = stub.captured
        assert offer["kind"] == "image"

        # paste 흉내 — fetch → 이미지는 data 로 반환 (paths 아님)
        fetched = fetch_cb(offer["offer_id"])
        assert fetched.kind == "image"
        assert fetched.data == png, f"이미지 바이트 불일치: got={len(fetched.data)} want={len(png)}"
        assert not fetched.paths
    finally:
        client_app.stop()
        server_app.stop()


def test_lazy_fetch_missing_files_graceful(tmp_path):
    """offer 후 원본 삭제 → fetch 시 source 가 FETCH_FAIL(missing) → fetch 예외(→fallback)."""
    src = tmp_path / "src"
    src.mkdir()
    f1 = src / "gone.txt"; f1.write_bytes(b"temporary")
    file_paths = [str(f1)]

    server_app, client_app, _server_stub, stub = _setup_pair(tmp_path)
    try:
        server_app._announce_offer(file_paths)
        assert _wait_until(lambda: stub.captured is not None, timeout=4.0)
        offer, fetch_cb = stub.captured

        # 원본 삭제 → source 의 _handle_clip_fetch 가 missing 으로 거부
        f1.unlink()

        with pytest.raises(FetchFailure) as exc:
            fetch_cb(offer["offer_id"])
        # FETCH_FAIL 사유가 전달됐는지 (missing) — graceful 실패
        assert "missing" in str(exc.value).lower() or "fail" in str(exc.value).lower()
    finally:
        client_app.stop()
        server_app.stop()


def test_lazy_unknown_offer_raises(tmp_path):
    """등록 안 된 offer_id fetch → 즉시 예외 (provider fallback 신호)."""
    server_app, client_app, _server_stub, _client_stub = _setup_pair(tmp_path)
    try:
        import uuid
        with pytest.raises(FetchFailure):
            client_app._fetch_offer(str(uuid.uuid4()))
    finally:
        client_app.stop()
        server_app.stop()


def test_lazy_receive_fallback_to_download_path(tmp_path):
    """lazy provider 없음(헤드리스/미지원) → offer 가 receivable 로 → 받기→download_path 저장.

    Gate S4: 미지원 환경에서 사용성 확보. happy-path 가 아니므로 receivable 등록됨.
    """
    src = tmp_path / "fsrc"
    src.mkdir()
    f1 = src / "report.txt"; f1.write_bytes(b"fallback-content " * 1000)
    file_paths = [str(f1)]

    server_app, client_app, _server_stub, _client_stub = _setup_pair(tmp_path)
    try:
        # client 에 lazy provider 없음 강제 (이미 _inited=True 라 None 유지)
        client_app.lazy_provider = None

        server_app._announce_offer(file_paths)
        # 미지원 → 받기 fallback 으로 등록 (provider 등록 안 됨)
        assert _wait_until(
            lambda: client_app.config.peer_id and bool(client_app.receivable_offers),
            timeout=4.0,
        ), "receivable 로 등록되지 않음"
        offer_id = next(iter(client_app.receivable_offers))

        # 받기 실행 (전송창 버튼 → IPC → _receive_offer 와 동일 경로)
        dl = client_app.config.download_path
        client_app._receive_offer(offer_id)

        # download_path 에 저장됐고 내용 일치 + receivable 비워짐
        saved = os.path.join(dl, "report.txt")
        assert os.path.exists(saved), f"download_path 에 저장 안 됨: {os.listdir(dl)}"
        assert open(saved, "rb").read() == f1.read_bytes()
        assert not client_app.receivable_offers, "받기 후 receivable 비워져야"
    finally:
        client_app.stop()
        server_app.stop()


def test_lazy_happy_path_no_receivable(tmp_path):
    """provider 등록 OK(happy-path) → receivable 비어있음 (Gate S4: 무음, 받기 행 없음)."""
    src = tmp_path / "hsrc"
    src.mkdir()
    f1 = src / "x.txt"; f1.write_bytes(b"happy")
    server_app, client_app, _server_stub, client_stub = _setup_pair(tmp_path)
    try:
        server_app._announce_offer([str(f1)])
        assert _wait_until(lambda: client_stub.captured is not None, timeout=4.0)
        # provider 가 등록을 수락(stub 은 True) → 받기 fallback 불필요
        assert not client_app.receivable_offers, "happy-path 에선 receivable 0 이어야"
    finally:
        client_app.stop()
        server_app.stop()


def test_lazy_file_roundtrip_reverse(tmp_path):
    """역방향: client 복사 → server paste. 다른 라우팅 분기 검증.

    client._announce_offer → 서버로 OFFER → server 등록(stub) → server paste(fetch)
    → CLIP_FETCH 가 client(source)로 routed → client 가 server 에게 targeted 전송 →
    server 조립. (_server_route receiver==self, client targeted send 경로 커버.)
    """
    src = tmp_path / "csrc"
    src.mkdir()
    f1 = src / "doc.txt"; f1.write_bytes(b"reverse-direction " * 1500)
    file_paths = [str(f1)]

    server_app, client_app, server_stub, _client_stub = _setup_pair(tmp_path)
    try:
        # client 가 source
        client_app._announce_offer(file_paths)
        assert _wait_until(lambda: server_stub.captured is not None, timeout=4.0), \
            "server 가 client 의 offer 를 등록하지 못함"
        offer, fetch_cb = server_stub.captured
        assert offer["source_peer"] == client_app.config.peer_id

        fetched = fetch_cb(offer["offer_id"])
        assert fetched.kind == "file"
        assert len(fetched.paths) == 1
        assert open(fetched.paths[0], "rb").read() == f1.read_bytes()
    finally:
        client_app.stop()
        server_app.stop()


def test_lazy_owns_clipboard_guard(tmp_path):
    """모니터 self-loop 가드: provider 없으면 False, 있으면 provider 값, 예외는 False.

    받는 PC 에서 lazy provider 가 클립보드를 소유 중이면 모니터가 읽기를 건너뛰어야
    한다(self-fetch/재broadcast 방지). 이 헬퍼가 그 판단의 단일 진입점.
    """
    app = _make_app("server", _free_port(), tmp_path / "dl")

    # ① provider 없음 → False (lazy 미지원/헤드리스 — 기존 동작 유지)
    app.lazy_provider = None
    assert app._lazy_owns_clipboard() is False

    # ② provider.owns_clipboard() 값을 그대로 반영
    class _Owns:
        def __init__(self, v): self.v = v
        def owns_clipboard(self): return self.v
    app.lazy_provider = _Owns(True)
    assert app._lazy_owns_clipboard() is True
    app.lazy_provider = _Owns(False)
    assert app._lazy_owns_clipboard() is False

    # ③ provider 가 예외를 던져도 모니터는 죽지 않고 False (안전 기본값)
    class _Boom:
        def owns_clipboard(self): raise RuntimeError("boom")
    app.lazy_provider = _Boom()
    assert app._lazy_owns_clipboard() is False


def test_provider_fetch_grace_gate(tmp_path, monkeypatch):
    """v3.0.3 타이밍 가드: 등록 직후 grace 안의 read 는 _GracePeek(전송 안 함),
    grace 후/끔(0) 은 정상 fetch. OS 셸의 즉시 peek 으로 인한 복사 즉시 전송 차단.

    2026-07-12 mac-studio 실기 발견: 이 테스트는 platform.system() 을 patch 안 해서
    CI(Linux Xvfb) 에선 우연히 통과하지만 **실제 macOS 에서 돌리면 항상 FAIL**한다 —
    `_provider_fetch` 의 macOS 분기(함정 #38)가 `fetch_grace_seconds` 값과 무관하게
    grace 를 0 으로 강제해서 ① 단계가 `_GracePeek` 을 던지지 않는다. 이 테스트는
    범용 grace 메커니즘 검증이 목적이라(macOS 예외는 `test_provider_fetch_grace_
    bypassed_on_macos` 가 별도로 커버) 비-macOS 로 고정한다."""
    import platform as platform_module
    from main import _GracePeek

    monkeypatch.setattr(platform_module, "system", lambda: "Linux")
    app = _make_app("server", _free_port(), tmp_path / "dl")
    app.config.fetch_grace_seconds = 2.0
    oid = "grace-test-offer"
    with app._offer_lock:
        app.received_offers = {oid: {
            "offer_id": oid, "kind": "file", "source_peer": "a" * 32,
            "_registered_at": time.time(),  # 방금 등록 (grace 안)
        }}
    called = {"fetch": 0}
    monkeypatch.setattr(app, "_fetch_offer", lambda o: called.__setitem__("fetch", called["fetch"] + 1))

    # ① grace 안의 read = 셸 peek → GracePeek, _fetch_offer 호출 안 함
    with pytest.raises(_GracePeek):
        app._provider_fetch(oid)
    assert called["fetch"] == 0, "grace peek 인데 전송이 일어남"

    # ② grace 지난 뒤(=진짜 paste) → 정상 fetch
    with app._offer_lock:
        app.received_offers[oid]["_registered_at"] = time.time() - 5.0
    app._provider_fetch(oid)
    assert called["fetch"] == 1, "grace 후엔 전송돼야 함"

    # ③ grace=0 → 가드 끔(eager), 등록 직후라도 즉시 fetch
    app.config.fetch_grace_seconds = 0
    with app._offer_lock:
        app.received_offers[oid]["_registered_at"] = time.time()
    app._provider_fetch(oid)
    assert called["fetch"] == 2, "grace=0 이면 즉시 전송돼야 함"


def test_provider_fetch_grace_bypassed_on_macos(tmp_path, monkeypatch):
    """함정 #38 (2026-07-11, mac-studio 실기 확정): NSPasteboardItem 의 data provider
    콜백은 pasteboard 세대당 정확히 1회만 온다 — grace 가 그 유일한 호출을 거부하면
    offer 가 영구적으로 죽는다(Windows/Linux 전제인 "peek≠paste"가 macOS 엔 불성립).
    macOS 에서는 config.fetch_grace_seconds 값과 무관하게 등록 직후라도 즉시 fetch."""
    import platform as platform_module
    from main import _GracePeek

    monkeypatch.setattr(platform_module, "system", lambda: "Darwin")

    app = _make_app("server", _free_port(), tmp_path / "dl")
    app.config.fetch_grace_seconds = 2.0  # macOS 아니었으면 GracePeek 을 던졌을 값
    oid = "grace-macos-test-offer"
    with app._offer_lock:
        app.received_offers = {oid: {
            "offer_id": oid, "kind": "file", "source_peer": "a" * 32,
            "_registered_at": time.time(),  # 방금 등록 (grace 안 — 다른 OS 라면 GracePeek)
        }}
    called = {"fetch": 0}
    monkeypatch.setattr(app, "_fetch_offer", lambda o: called.__setitem__("fetch", called["fetch"] + 1))

    try:
        app._provider_fetch(oid)
    except _GracePeek:
        pytest.fail("macOS 는 grace 를 타면 안 됨 — offer 가 영구적으로 죽는 함정 #38 재현")
    assert called["fetch"] == 1, "macOS 는 등록 직후라도 즉시 fetch 해야 함"


def test_provider_fetch_small_file_bypasses_grace(tmp_path, monkeypatch):
    """소용량 파일/이미지(5 MiB 이하)는 grace 구간 안에서도 즉시 fetch 허용,
    임계값 초과 대용량 및 total_size 누락은 기존 grace 게이트 유지."""
    import platform as platform_module
    from main import _GracePeek, SMALL_FILE_GRACE_BYPASS_BYTES, HARD_PEEK_GRACE_SECONDS

    app = _make_app("server", _free_port(), tmp_path / "dl")
    app.config.fetch_grace_seconds = 2.0
    fetched = []
    monkeypatch.setattr(app, "_fetch_offer", lambda o: fetched.append(o) or "ok")

    def _put_offer(oid, kind, total_size, age_sec):
        with app._offer_lock:
            entry = {
                "offer_id": oid,
                "kind": kind,
                "source_peer": "a" * 32,
                "_registered_at": time.time() - age_sec,
            }
            if total_size is not ...:
                entry["total_size"] = total_size
            app.received_offers[oid] = entry

    # 1) Linux Wayland 등 (elapsed = 0.02s): 39.9 KB, 0 B, 정확히 5 MiB 는 즉시 허용
    monkeypatch.setattr(platform_module, "system", lambda: "Linux")
    for idx, size in enumerate((39_900, 0, SMALL_FILE_GRACE_BYPASS_BYTES)):
        oid = f"small-linux-{idx}"
        _put_offer(oid, "file", size, 0.02)
        assert app._provider_fetch(oid) == "ok"
        assert fetched[-1] == oid

    # 2) 임계값 + 1 B: grace 내엔 _GracePeek, grace 후엔 정상 fetch
    over_oid = "over-threshold"
    _put_offer(over_oid, "file", SMALL_FILE_GRACE_BYPASS_BYTES + 1, 0.02)
    with pytest.raises(_GracePeek):
        app._provider_fetch(over_oid)
    _put_offer(over_oid, "file", SMALL_FILE_GRACE_BYPASS_BYTES + 1, 2.5)
    assert app._provider_fetch(over_oid) == "ok"

    # 3) 소용량 이미지 (512 KB): Linux 및 Windows (< HARD_PEEK_GRACE_SECONDS 포함) 모두 즉시 허용
    for os_name in ("Linux", "Windows"):
        monkeypatch.setattr(platform_module, "system", lambda name=os_name: name)
        img_oid = f"small-img-{os_name}"
        _put_offer(img_oid, "image", 512_000, 0.02)
        assert app._provider_fetch(img_oid) == "ok"

    # 4) Windows 대용량 파일 (20 MiB): HARD_PEEK_GRACE_SECONDS 미만 차단, 1.0s + user_paste 분기 유지
    class _Provider:
        def __init__(self, user_paste):
            self._user_paste = user_paste

        def is_likely_user_paste(self):
            return self._user_paste

    monkeypatch.setattr(platform_module, "system", lambda: "Windows")
    win_large = "win-large"
    app.lazy_provider = _Provider(True)
    _put_offer(win_large, "file", 20 * 1024 * 1024, HARD_PEEK_GRACE_SECONDS / 2)
    with pytest.raises(_GracePeek):
        app._provider_fetch(win_large)

    app.lazy_provider = _Provider(False)
    _put_offer(win_large, "file", 20 * 1024 * 1024, 1.0)
    with pytest.raises(_GracePeek):
        app._provider_fetch(win_large)

    app.lazy_provider = _Provider(True)
    assert app._provider_fetch(win_large) == "ok"

    # 5) total_size 누락(None 또는 키 없음): 보수적으로 기존 grace 유지
    monkeypatch.setattr(platform_module, "system", lambda: "Linux")
    for idx, missing in enumerate((None, ...)):
        miss_oid = f"missing-size-{idx}"
        _put_offer(miss_oid, "file", missing, 0.02)
        with pytest.raises(_GracePeek):
            app._provider_fetch(miss_oid)


def test_offer_macos_large_file_forces_receive_mode(tmp_path, monkeypatch):
    """2026-07-12 함정 #40 (mac-studio eager-fetch-tradeoff + NotebookLM 리서치,
    design 판단 A안): macOS 는 provideDataForType: 콜백에 호출자 정보가 없어
    '진짜 paste' 와 'Finder 자동 peek' 을 구분할 공개 API가 없다(NSFilePromiseProvider
    도 드래그앤드롭 전용이라 적용 불가). grace=0(함정 #38)이라 macOS 는 사실상 매
    offer 를 peek 이든 진짜 paste 든 즉시 fetch 하므로, config.lazy_size_threshold_mb
    (2026-07-12: 하드코딩 10MB 대신 사용자 설정 가능, 기본 100MB) 이상은 lazy 등록
    자체를 생략하고 명시 '받기' 모드로 강제 폴백해 대역폭 낭비와 (사용자가 paste
    하지도 않았는데 뜨는) 전송창 노출을 막는다."""
    import platform as platform_module

    monkeypatch.setattr(platform_module, "system", lambda: "Darwin")

    app = _make_app("client", _free_port(), tmp_path / "dl", lazy_paste=True)
    app.config.lazy_size_threshold_mb = 10  # 테스트에선 default(100MB) 대신 작게
    stub = _StubProvider()
    app.lazy_provider = stub
    app._lazy_provider_inited = True

    big_offer = {
        "offer_id": str(uuid.uuid4()),
        "source_peer": generate_peer_id(),
        "kind": "file",
        "items": [{"name": "big.bin", "size": 11_000_000, "hash": ""}],
        "total_size": 11_000_000,  # >= lazy_size_threshold_mb(10) * 1024 * 1024
        "created_at": time.time(),
    }
    app._handle_clip_offer(big_offer)

    assert stub.captured is None, \
        "대용량 offer 인데 macOS 에서 lazy provider 에 등록됨 (대역폭/전송창 노출 위험)"
    assert len(app.receivable_offers) == 1, "대용량 offer 가 받기 목록에 안 들어옴"

    # 대조군: 같은 조건(macOS, lazy_paste=True)에서도 임계값 미만 파일은 기존대로
    # provider 에 등록돼야 한다 (이번 수정이 macOS lazy 전체를 죽이면 안 됨).
    small_offer = {
        "offer_id": str(uuid.uuid4()),
        "source_peer": generate_peer_id(),
        "kind": "file",
        "items": [{"name": "small.bin", "size": 1024, "hash": ""}],
        "total_size": 1024,
        "created_at": time.time(),
    }
    app._handle_clip_offer(small_offer)
    assert stub.captured is not None, "임계값 미만 offer 인데 provider 등록이 생략됨"
    assert stub.captured[0]["offer_id"] == small_offer["offer_id"]


def test_offer_macos_threshold_uses_configured_value(tmp_path, monkeypatch):
    """2026-07-12 mac-studio 실사용 피드백: 10MB 하드코딩이 너무 자주 걸려 불편
    하다고 해서 config.lazy_size_threshold_mb 로 분리했다. 기본값(100MB)이 실제로
    _handle_clip_offer 의 게이트에 반영되는지, 문턱을 바꾸면 그 값을 따르는지 확인."""
    import platform as platform_module

    monkeypatch.setattr(platform_module, "system", lambda: "Darwin")

    app = _make_app("client", _free_port(), tmp_path / "dl", lazy_paste=True)
    assert app.config.lazy_size_threshold_mb == 100, "기본값이 100MB 가 아님"
    stub = _StubProvider()
    app.lazy_provider = stub
    app._lazy_provider_inited = True

    # 기본값(100MB) 미만인 50MB — 여전히 lazy 등록돼야 함(과거 10MB 하드코딩이면 폴백됐을 크기)
    mid_offer = {
        "offer_id": str(uuid.uuid4()),
        "source_peer": generate_peer_id(),
        "kind": "file",
        "items": [{"name": "mid.bin", "size": 50 * 1024 * 1024, "hash": ""}],
        "total_size": 50 * 1024 * 1024,
        "created_at": time.time(),
    }
    app._handle_clip_offer(mid_offer)
    assert stub.captured is not None, "기본 100MB 문턱 미만인데 받기 폴백됨"

    # 문턱을 5MB 로 낮추면 같은 50MB offer 가 이제는 폴백돼야 함
    app.config.lazy_size_threshold_mb = 5
    stub.captured = None
    another_offer = {
        "offer_id": str(uuid.uuid4()),
        "source_peer": generate_peer_id(),
        "kind": "file",
        "items": [{"name": "mid2.bin", "size": 50 * 1024 * 1024, "hash": ""}],
        "total_size": 50 * 1024 * 1024,
        "created_at": time.time(),
    }
    app._handle_clip_offer(another_offer)
    assert stub.captured is None, "문턱을 5MB 로 낮췄는데 50MB offer 가 여전히 lazy 등록됨"
    assert another_offer["offer_id"] in app.receivable_offers


def test_watch_ignore_requests_clears_receivable(tmp_path):
    """2026-07-12 mac-studio 기능 요청: 전송창 "받을 파일" 목록에 무시 버튼이
    없어서 안 받고 싶은 offer 를 치울 방법이 없었다. ui/transfer_window.py
    _on_ignore_click 이 ignore_requests.json 에 offer_id 를 append 하면,
    main.py _watch_ignore_requests 가 폴링해 기존 _clear_receivable 을 재사용해
    제거해야 한다(cancel_requests.json/receive_requests.json 과 동일 IPC 패턴)."""
    app = _make_app("client", _free_port(), tmp_path / "dl")
    offer_a = {
        "offer_id": str(uuid.uuid4()), "source_peer": generate_peer_id(),
        "kind": "file", "total_size": 1024, "created_at": time.time(),
        "items": [{"name": "a.bin", "size": 1024, "hash": ""}],
    }
    offer_b = {
        "offer_id": str(uuid.uuid4()), "source_peer": generate_peer_id(),
        "kind": "file", "total_size": 2048, "created_at": time.time(),
        "items": [{"name": "b.bin", "size": 2048, "hash": ""}],
    }
    app._add_receivable(offer_a)
    app._add_receivable(offer_b)
    assert len(app.receivable_offers) == 2

    req_file = app._get_ignore_request_file()
    with open(req_file, "w", encoding="utf-8") as f:
        json.dump([offer_a["offer_id"]], f)

    app.running = True
    th = threading.Thread(target=app._watch_ignore_requests, daemon=True)
    th.start()
    try:
        deadline = time.time() + 3.0
        while time.time() < deadline and offer_a["offer_id"] in app.receivable_offers:
            time.sleep(0.05)
    finally:
        app.running = False
        th.join(timeout=2.0)

    assert offer_a["offer_id"] not in app.receivable_offers, "무시한 offer 가 여전히 목록에 남음"
    assert offer_b["offer_id"] in app.receivable_offers, "무시 안 한 다른 offer 까지 지워짐"


def test_spoofed_requester_peer_is_dropped(tmp_path, caplog):
    """감사 Critical #1: MSG_CLIP_FETCH 의 requester_peer 자기신고가 실제 소켓
    identity 와 다르면 서버가 drop 해야 한다. 과거엔 검증 없이 라우팅되어, 인증된
    peer 가 다른 peer 를 사칭해 그 peer 에게 원치 않는 파일 전송/클립보드 강제
    주입을 유발할 수 있었다 (v3.0.5 '받기 명시적 동의' 설계의 프로토콜 계층 우회)."""
    src = tmp_path / "src"
    src.mkdir()
    f1 = src / "secret.txt"
    f1.write_bytes(b"top-secret-data")

    server_app, client_app, _server_stub, stub = _setup_pair(tmp_path)
    try:
        server_app._announce_offer([str(f1)])
        assert _wait_until(lambda: stub.captured is not None, timeout=4.0)
        offer, _fetch_cb = stub.captured

        # client 는 실제로는 자신의 진짜 peer_id 로만 handshake 했다 — 여기서
        # 전혀 다른(연결한 적도 없는) peer_id 를 자기신고해 스푸핑을 흉내낸다.
        forged_peer = generate_peer_id()
        assert forged_peer != client_app.config.peer_id
        raw = client_app.protocol.create_clip_fetch(
            offer["offer_id"], forged_peer, receiver_peer=offer["source_peer"],
        )
        caplog.set_level(logging.WARNING, logger="infinite-clipboard")
        client_app._send_raw_to(raw, offer["source_peer"])

        # 서버(source)가 위조를 감지해 drop 로그를 남겨야 함
        assert _wait_until(
            lambda: any(
                "MSG_CLIP_FETCH requester_peer 위조" in r.getMessage()
                for r in caplog.records
            ),
            timeout=2.0,
        ), "스푸핑 감지 로그가 없음 — 검증이 우회됐을 수 있음"

        # 어느 쪽도 실제 전송을 시작하지 않아야 함
        time.sleep(0.3)
        with client_app._transfers_lock:
            assert len(client_app.pending_transfers) == 0
        with server_app._transfers_lock:
            assert len(server_app.outgoing_files) == 0
    finally:
        client_app.stop()
        server_app.stop()


def test_chunk_hash_mismatch_wakes_fetch_immediately():
    """감사 Critical #2: 전송 도중 청크 해시 불일치 시 _signal_fetch(fail=...) 가
    호출되어 대기 중인 fetch 가 즉시 깨어나야 한다. 과거엔 이 실패가 레거시
    MSG_FILE_ERROR 로만 보고되고 _active_fetch 를 깨우지 않아, 받기 버튼을 누른
    쪽이 최대 600초(하드 타임아웃) 동안 무진행률로 멎어 있었다."""
    app = InfiniteClipboard(AppConfig(
        mode="client", auth_key="x" * 32, peer_id=generate_peer_id(),
    ))
    transfer_id = str(uuid.uuid4())
    event = threading.Event()
    app._active_fetch = {
        "offer_id": transfer_id, "transfer_id": transfer_id,
        "event": event, "paths": None, "fail": None,
    }
    with app._transfers_lock:
        app.pending_transfers[transfer_id] = object()  # 존재만 하면 early-return 통과

    app._handle_file_chunk({
        "transfer_id": transfer_id,
        "file_path": "x.bin",
        "chunk_index": 0,
        "binary_data": b"corrupted-bytes",
        "hash": "0" * 16,  # 실제 xxHash64 와 고의로 불일치
    })

    assert event.is_set(), "청크 해시 불일치가 대기 중인 fetch 를 깨우지 못함 (hang 가능)"
    assert app._active_fetch["fail"] == "chunk_hash_mismatch"


def test_assemble_failure_wakes_fetch_immediately():
    """감사 Critical #2: 조립(SHA-256) 실패도 동일하게 _signal_fetch(fail=...) 로
    즉시 깨워야 한다."""
    app = InfiniteClipboard(AppConfig(
        mode="client", auth_key="x" * 32, peer_id=generate_peer_id(),
    ))
    transfer_id = str(uuid.uuid4())
    event = threading.Event()
    app._active_fetch = {
        "offer_id": transfer_id, "transfer_id": transfer_id,
        "event": event, "paths": None, "fail": None,
    }
    with app._transfers_lock:
        app.pending_transfers[transfer_id] = object()

    # assemble_file 이 존재하지 않는 조립 파일에 대해 False 를 반환하도록 유도
    app._handle_file_end({
        "transfer_id": transfer_id,
        "file_path": "never-received.bin",
        "sha256": "0" * 64,
    })

    assert event.is_set(), "조립 실패가 대기 중인 fetch 를 깨우지 못함 (hang 가능)"
    assert app._active_fetch["fail"] == "assemble_failed"


def test_offer_wayland_large_file_forces_receive_mode(tmp_path, monkeypatch):
    """2026-12-03 실기 반영: Linux Wayland(BACKEND_WAYLAND)에서 lazy_paste=True 일 때
    WAYLAND_LAZY_MAX_BYTES(5 MiB) 초과 또는 크기 미상 offer 는 lazy 등록을 건너뛰고
    명시 '받기' 모드로 자동 전환되어야 한다(Errno 32 타임아웃/포커스 peek 전송 방지).
    반면 5 MiB 이하 소용량은 기존처럼 lazy provider 에 등록돼야 한다."""
    import main as main_module
    from main import WAYLAND_LAZY_MAX_BYTES
    from core.lazy_clipboard import BACKEND_WAYLAND

    monkeypatch.setattr(main_module, "detect_backend", lambda: BACKEND_WAYLAND)

    app = _make_app("client", _free_port(), tmp_path / "dl", lazy_paste=True)
    assert app.config.lazy_size_threshold_mb == 100  # macOS 문턱과 독립 동작 확인
    stub = _StubProvider()
    app.lazy_provider = stub
    app._lazy_provider_inited = True

    def _offer(kind, total_size):
        o = {
            "offer_id": str(uuid.uuid4()),
            "source_peer": generate_peer_id(),
            "kind": kind,
            "items": [{"name": "item.bin", "size": 1024, "hash": ""}],
            "created_at": time.time(),
        }
        if total_size is not ...:
            o["total_size"] = total_size
        return o

    # 1) 5 MiB 이하 경계(0, 39.9 KB, 정확히 5 MiB) → lazy 등록 유지
    for sz in (0, 39_900, WAYLAND_LAZY_MAX_BYTES):
        stub.captured = None
        app.receivable_offers.clear()
        small = _offer("file", sz)
        app._handle_clip_offer(small)
        assert stub.captured is not None, f"Wayland 소용량({sz}B)이 받기 폴백됨"
        assert stub.captured[0]["offer_id"] == small["offer_id"]
        assert len(app.receivable_offers) == 0

    # 2) 5 MiB 초과(5 MiB + 1B, 실기 실패 20.9 MB, 122.2 MB) + 이미지 초과 → 받기 전환
    for kind, sz in (
        ("file", WAYLAND_LAZY_MAX_BYTES + 1),
        ("file", 20_900_000),
        ("file", 122_200_000),
        ("image", WAYLAND_LAZY_MAX_BYTES + 1024),
    ):
        stub.captured = None
        app.receivable_offers.clear()
        big = _offer(kind, sz)
        app._handle_clip_offer(big)
        assert stub.captured is None, f"Wayland 대용량({kind}, {sz}B)이 lazy 등록됨"
        assert big["offer_id"] in app.receivable_offers

    # 3) total_size 누락/음수/bool (parse_clip_offer 이후 방어 분기) → 보수적으로 받기 전환
    monkeypatch.setattr(app.protocol, "parse_clip_offer", lambda d: d)
    for bad in (..., -1, True):
        stub.captured = None
        app.receivable_offers.clear()
        weird = _offer("file", bad)
        app._handle_clip_offer(weird)
        assert stub.captured is None, f"Wayland 크기 미상({bad!r})이 lazy 등록됨"
        assert weird["offer_id"] in app.receivable_offers


def test_offer_non_wayland_not_capped_by_wayland_limit(tmp_path, monkeypatch):
    """X11 및 Windows 는 Wayland 5 MiB 폴백 상한을 적용받지 않아야 한다(회귀 방지)."""
    import main as main_module
    from core.lazy_clipboard import BACKEND_X11, BACKEND_WINDOWS

    for backend, sys_name in ((BACKEND_X11, "Linux"), (BACKEND_WINDOWS, "Windows")):
        monkeypatch.setattr(main_module, "detect_backend", lambda b=backend: b)
        monkeypatch.setattr(main_module.platform, "system", lambda s=sys_name: s)

        app = _make_app("client", _free_port(), tmp_path / f"dl_{backend}", lazy_paste=True)
        stub = _StubProvider()
        app.lazy_provider = stub
        app._lazy_provider_inited = True

        offer = {
            "offer_id": str(uuid.uuid4()),
            "source_peer": generate_peer_id(),
            "kind": "file",
            "items": [{"name": "mid.bin", "size": 20_900_000, "hash": ""}],
            "total_size": 20_900_000,
            "created_at": time.time(),
        }
        app._handle_clip_offer(offer)
        assert stub.captured is not None, f"{backend} 환경에서 20.9 MB 가 받기 폴백됨"
        assert len(app.receivable_offers) == 0


def test_offer_large_file_fallback_clears_previous_lazy_provider(tmp_path, monkeypatch):
    """소용량 lazy offer 등록 후 대용량 받기 폴백 시 이전 lazy provider 가 clear() 되어야 한다.

    (a) Wayland(BACKEND_WAYLAND): 소용량 등록 후 대용량 수신 시 stub.clear() 호출 + clear() 예외 무해.
    (b) macOS(Darwin / BACKEND_MACOS): 소용량 등록 후 lazy_size_threshold_mb 이상 수신 시 clear() 호출.
    (c) lazy_provider 미초기화(None) 상태: _ensure_lazy_provider() 를 불필요하게 호출하지 않음.
    """
    import main as main_module
    from main import WAYLAND_LAZY_MAX_BYTES
    from core.lazy_clipboard import BACKEND_MACOS, BACKEND_WAYLAND

    def _offer(total_size):
        return {
            "offer_id": str(uuid.uuid4()),
            "source_peer": generate_peer_id(),
            "kind": "file",
            "items": [{"name": "item.bin", "size": total_size, "hash": ""}],
            "total_size": total_size,
            "created_at": time.time(),
        }

    # (a) Wayland: 소용량(100 KB) 등록 → 대용량(20.9 MB) 폴백 시 clear() 호출
    monkeypatch.setattr(main_module, "detect_backend", lambda: BACKEND_WAYLAND)
    monkeypatch.setattr(main_module.platform, "system", lambda: "Linux")
    app = _make_app("client", _free_port(), tmp_path / "dl_wl", lazy_paste=True)
    stub = _StubProvider()
    app.lazy_provider = stub
    app._lazy_provider_inited = True

    small = _offer(100 * 1024)
    app._handle_clip_offer(small)
    assert stub.cleared == 1
    assert stub.captured[0]["offer_id"] == small["offer_id"]

    big = _offer(20_900_000)
    assert big["total_size"] > WAYLAND_LAZY_MAX_BYTES
    app._handle_clip_offer(big)
    assert stub.cleared == 2
    assert big["offer_id"] in app.receivable_offers

    # clear() 가 예외를 던져도 받기 목록 등록은 정상 완료되어야 함
    def _broken_clear():
        raise RuntimeError("clear boom")

    monkeypatch.setattr(stub, "clear", _broken_clear)
    big2 = _offer(25_000_000)
    app._handle_clip_offer(big2)
    assert big2["offer_id"] in app.receivable_offers

    # (b) macOS: 소용량(1 MB) 등록 → threshold(100 MB) 이상(120 MB) 폴백 시 clear() 호출
    monkeypatch.setattr(main_module, "detect_backend", lambda: BACKEND_MACOS)
    monkeypatch.setattr(main_module.platform, "system", lambda: "Darwin")
    mac_app = _make_app("client", _free_port(), tmp_path / "dl_mac", lazy_paste=True)
    mac_stub = _StubProvider()
    mac_app.lazy_provider = mac_stub
    mac_app._lazy_provider_inited = True

    mac_small = _offer(1 * 1024 * 1024)
    mac_app._handle_clip_offer(mac_small)
    assert mac_stub.cleared == 1
    assert mac_stub.captured[0]["offer_id"] == mac_small["offer_id"]

    mac_big = _offer(120 * 1024 * 1024)
    mac_app._handle_clip_offer(mac_big)
    assert mac_stub.cleared == 2
    assert mac_big["offer_id"] in mac_app.receivable_offers

    # (c) lazy_provider 가 아직 초기화되지 않은 상태에서는 _ensure_lazy_provider() 를 부르지 않음
    monkeypatch.setattr(main_module, "detect_backend", lambda: BACKEND_WAYLAND)
    monkeypatch.setattr(main_module.platform, "system", lambda: "Linux")
    cold_app = _make_app("client", _free_port(), tmp_path / "dl_cold", lazy_paste=True)
    assert cold_app.lazy_provider is None
    assert cold_app._lazy_provider_inited is False
    called = []
    monkeypatch.setattr(cold_app, "_ensure_lazy_provider", lambda: called.append(True))

    cold_big = _offer(20_900_000)
    cold_app._handle_clip_offer(cold_big)
    assert called == []
    assert cold_app.lazy_provider is None
    assert cold_big["offer_id"] in cold_app.receivable_offers


def test_lazy_owns_clipboard_stays_true_during_clear_to_register_replace(tmp_path, monkeypatch):
    """provider.clear()→register_offer() 교체 구간에서 provider.owns_clipboard() 가 일시 False 여도
    app._lazy_owns_clipboard() 는 True 를 유지하고, 완료·실패·예외 뒤에는 실제 상태로 복구된다."""
    import main as main_module
    from core.lazy_clipboard import BACKEND_WAYLAND

    monkeypatch.setattr(main_module, "detect_backend", lambda: BACKEND_WAYLAND)
    monkeypatch.setattr(main_module.platform, "system", lambda: "Linux")

    app = _make_app("client", _free_port(), tmp_path / "dl_replace", lazy_paste=True)

    class _BlockingReplaceProvider:
        def __init__(self):
            self.owned = True
            self.mode = "ok"
            self.entered = threading.Event()
            self.release = threading.Event()

        def is_supported(self, kind):
            return kind in ("file", "image")

        def owns_clipboard(self):
            return self.owned

        def clear(self):
            self.owned = False

        def register_offer(self, _offer, _cb):
            self.entered.set()
            self.release.wait(timeout=3.0)
            if self.mode == "raise":
                raise RuntimeError("register boom")
            if self.mode == "ok":
                self.owned = True
                return True
            self.owned = False
            return False

    provider = _BlockingReplaceProvider()
    app.lazy_provider = provider
    app._lazy_provider_inited = True

    def _offer():
        return {
            "offer_id": str(uuid.uuid4()),
            "source_peer": generate_peer_id(),
            "kind": "file",
            "items": [{"name": "a.png", "size": 1024, "hash": ""}],
            "total_size": 1024,
            "created_at": time.time(),
        }

    # 1) 교체 중 owns_clipboard()=False 여도 _lazy_owns_clipboard()=True, 성공 후 True
    t = threading.Thread(target=app._handle_clip_offer, args=(_offer(),))
    t.start()
    assert provider.entered.wait(timeout=2.0)
    assert provider.owns_clipboard() is False
    assert app._lazy_owns_clipboard() is True
    provider.release.set()
    t.join(timeout=2.0)
    assert app._lazy_owns_clipboard() is True

    # 2) 등록 실패(False) 시 finally 에서 가드 해제되어 False
    provider.mode = "fail"
    provider.entered.clear()
    provider.release.clear()
    t = threading.Thread(target=app._handle_clip_offer, args=(_offer(),))
    t.start()
    assert provider.entered.wait(timeout=2.0)
    assert app._lazy_owns_clipboard() is True
    provider.release.set()
    t.join(timeout=2.0)
    assert app._lazy_owns_clipboard() is False

    # 3) 등록 예외 시에도 finally 에서 가드 해제되어 False
    provider.mode = "raise"
    provider.entered.clear()
    provider.release.clear()
    t = threading.Thread(target=app._handle_clip_offer, args=(_offer(),))
    t.start()
    assert provider.entered.wait(timeout=2.0)
    assert app._lazy_owns_clipboard() is True
    provider.release.set()
    t.join(timeout=2.0)
    assert app._lazy_owns_clipboard() is False


def test_monitor_clipboard_discards_text_detected_during_lazy_replace(tmp_path, monkeypatch, caplog):
    """_monitor_clipboard 의 has_changed() 실행 중 lazy 교체가 일어나면 그 변경 감지를 폐기하고,
    교체 없는 정상 로컬 복사는 정상 전송한다(양성 대조)."""
    import main as main_module
    from core.lazy_clipboard import BACKEND_WAYLAND

    monkeypatch.setattr(main_module, "detect_backend", lambda: BACKEND_WAYLAND)
    monkeypatch.setattr(main_module.platform, "system", lambda: "Linux")

    app = _make_app("client", _free_port(), tmp_path / "dl_mon", lazy_paste=True)
    app.config.clipboard_check_interval = 0.01
    app.running = True
    stub = _StubProvider()
    app.lazy_provider = stub
    app._lazy_provider_inited = True

    app._is_network_active = lambda: True
    sent = []
    history = []
    invalidated = []
    app._send_clipboard = lambda ctype, content: sent.append((ctype, content)) or True
    app._add_to_history = lambda ctype, content: history.append((ctype, content))
    app.clipboard.invalidate_last_hash = lambda: invalidated.append(True)

    small_offer = {
        "offer_id": str(uuid.uuid4()),
        "source_peer": generate_peer_id(),
        "kind": "file",
        "items": [{"name": "a.png", "size": 1024, "hash": ""}],
        "total_size": 1024,
        "created_at": time.time(),
    }

    calls = {"n": 0}

    def _has_changed():
        calls["n"] += 1
        if calls["n"] == 1:
            # has_changed() 수행 도중 lazy offer 등록이 끼어듦
            app._handle_clip_offer(small_offer)
            return (True, "text", "stale-clipboard-text")
        app.running = False
        return (True, "text", "fresh-local-text")

    app.clipboard.has_changed = _has_changed

    with caplog.at_level(logging.INFO, logger="infinite-clipboard"):
        app._monitor_clipboard()

    assert calls["n"] == 2
    assert sent == [("text", "fresh-local-text")]
    assert history == [("text", "fresh-local-text")]
    assert invalidated == []
    detect_logs = [
        r.getMessage() for r in caplog.records
        if "[클립보드] 변경 감지: text" in r.getMessage()
    ]
    assert len(detect_logs) == 1
