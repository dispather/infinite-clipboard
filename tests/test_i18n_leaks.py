"""2026-09-28 UX 검토 A-2 — 영어 모드 한국어 누출 방지 회귀 테스트 (헤드리스).

main.py(FAIL_REASON_INFO · 알림 동사 · 임시 정리 · 외 N개 · 서버 시작 실패 · 미리보기),
ui/components.py(macOS 편집/우클릭 메뉴 8종), ui/history_window.py(이력 미리보기 재생성),
ui/transfer_window.py(레거시 한국어 상태 정규화), ui/i18n.py(Tailscale 미연결 등)가
lang="en" 에서 한글을 포함하지 않는지 검증한다.
"""

import errno
import os
import re
import socket
import sys
import types

import pytest

from config import AppConfig
from core.protocol import generate_peer_id
import main as main_mod
from main import (
    FAIL_REASON_INFO,
    InfiniteClipboard,
    _fail_reason_info,
    _format_overflow_names,
)
from ui.history_window import _prepare_preview
from ui.i18n import t
from ui.transfer_window import _format_receivable_name, _format_transfer_filename

HANGUL = re.compile(r"[가-힣]")


def _en_app(**over):
    cfg = AppConfig(
        mode="client",
        language="en",
        auth_key="x" * 32,
        peer_id=generate_peer_id(),
        **over,
    )
    return InfiniteClipboard(cfg)


# ── FAIL_REASON_INFO 14종 ────────────────────────────────────────────────


@pytest.mark.parametrize("reason", list(FAIL_REASON_INFO.keys()))
def test_fail_reason_info_english_has_no_korean(reason):
    msg, _retryable = _fail_reason_info(reason, "en")
    assert msg and not HANGUL.search(msg), f"{reason}: {msg!r}"


@pytest.mark.parametrize("reason", list(FAIL_REASON_INFO.keys()))
def test_receive_failure_records_and_notifies_english(reason):
    app = _en_app()
    notified = []
    app._notify = lambda title, body: notified.append((title, body))
    app._save_transfer_state = lambda force=False: None
    offer_id = f"offer-{reason}"
    with app._offer_lock:
        app.receivable_offers[offer_id] = {
            "offer_id": offer_id,
            "source_peer": generate_peer_id(),
            "name": "report.pdf",
            "kind": "file",
            "total_size": 100,
            "created_at": 0.0,
        }

    app._handle_receive_failure(offer_id, "report.pdf", reason)

    assert len(notified) == 1
    title, body = notified[0]
    assert not HANGUL.search(title), title
    assert not HANGUL.search(body), body

    with app._offer_lock:
        entry = app.receivable_offers.get(offer_id)
    if entry is not None:
        msg = entry["last_failure"]["message"]
        assert msg and not HANGUL.search(msg), msg
        # transfer_window 렌더 경로에서도 한글이 남지 않아야 한다
        assert not HANGUL.search(t(msg, "en"))


def test_transfer_window_translates_legacy_korean_failure_message():
    for _reason, (raw_msg, _retryable) in FAIL_REASON_INFO.items():
        translated = t(raw_msg, "en")
        assert translated and not HANGUL.search(translated), raw_msg
    fallback = t("실패 — 재시도 가능", "en")
    assert fallback and not HANGUL.search(fallback), fallback


# ── 전송 알림 동사 4종 ─────────────────────────────────────────────────


@pytest.mark.parametrize("direction,action", [
    ("send", "start"),
    ("send", "complete"),
    ("receive", "start"),
    ("receive", "complete"),
])
def test_notify_transfer_english_has_no_korean(monkeypatch, direction, action):
    app = _en_app()
    captured = []

    class _ImmediateThread:
        def __init__(self, target=None, **_kw):
            self._target = target

        def start(self):
            if self._target:
                self._target()

    fake_plyer = types.SimpleNamespace(
        notification=types.SimpleNamespace(
            notify=lambda **kw: captured.append((kw["title"], kw["message"]))
        )
    )
    monkeypatch.setattr(main_mod.threading, "Thread", _ImmediateThread)
    monkeypatch.setitem(sys.modules, "plyer", fake_plyer)

    app._notify_transfer(action, "archive.zip", 20 * 1024 * 1024, direction)

    assert len(captured) == 1
    title, msg = captured[0]
    assert not HANGUL.search(title), title
    assert not HANGUL.search(msg), msg


# ── 임시 정리 알림 3종 ──────────────────────────────────────────────────


@pytest.mark.parametrize("cleanup_result", [(0, 0), (3, 4096)])
def test_cleanup_staging_english_has_no_korean(monkeypatch, tmp_path, cleanup_result):
    app = _en_app()
    notified = []
    app.tray = types.SimpleNamespace(notify=lambda title, body: notified.append((title, body)))
    monkeypatch.setattr(app, "_staging_dir", lambda: tmp_path)

    import core.file_transfer as ft
    monkeypatch.setattr(ft, "cleanup_staging_dir", lambda *_a, **_kw: cleanup_result)

    app._cleanup_staging(notify=True)

    assert len(notified) == 1
    title, body = notified[0]
    assert not HANGUL.search(title), title
    assert not HANGUL.search(body), body


# ── 외 N개 / N개 파일 / 서버 시작 실패 / Tailscale 미연결 ────────────────


@pytest.mark.parametrize("offer", [
    None,
    {"items": []},
    {"items": [{"name": ""}]},
    {"items": [{"name": "a.txt"}]},
    {"items": [{"name": "a.txt"}, {"name": "b.txt"}, {"name": "c.txt"}]},
])
def test_offer_display_name_english_has_no_korean(offer):
    name = InfiniteClipboard._offer_display_name(offer, "en")
    assert name and not HANGUL.search(name), name


def test_overflow_names_english_has_no_korean():
    out = _format_overflow_names(["a.txt", "b.txt", "c.txt", "d.txt", "e.txt"], "en")
    assert "+2 more" in out and not HANGUL.search(out), out


def test_transfer_window_legacy_korean_names_normalized_in_english():
    assert _format_receivable_name({"name": "파일"}, "en") == "File"
    assert _format_receivable_name({"name": "a.txt 외 2개"}, "en") == "a.txt +2 more"
    assert _format_receivable_name(
        {"name": "a.txt 외 1개", "items": [{"name": "a.txt"}, {"name": "b.txt"}]}, "en"
    ) == "a.txt +1 more"
    assert _format_transfer_filename("3개 파일", "en") == "3 files"
    assert not HANGUL.search(t("{n}개 파일", "en").format(n=3))


def test_server_startup_error_english_has_no_korean(tmp_path):
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    port = blocker.getsockname()[1]

    app = InfiniteClipboard(AppConfig(
        mode="server",
        language="en",
        port=port,
        auth_key="conflict-test-shared-secret-key-0123456789",
        peer_id=generate_peer_id(),
        download_path=str(tmp_path / "dl"),
        tailscale_trust=False,
        bind_address="127.0.0.1",
    ))
    try:
        app._start_server()
        assert app._startup_error is not None
        assert str(port) in app._startup_error
        assert app._startup_error.startswith(f"Server failed to start: port {port}")
        # OS strerror 는 앱 언어가 아니라 호스트 LC_MESSAGES 를 따르므로 제외하고 템플릿 누출만 검사
        cleaned = app._startup_error.replace(os.strerror(errno.EADDRINUSE), "")
        assert not HANGUL.search(cleaned), app._startup_error
    finally:
        app.stop()
        blocker.close()


def test_tailscale_disconnected_english_has_no_korean():
    label = t("Tailscale 미연결", "en")
    assert label != "Tailscale 미연결"
    assert not HANGUL.search(label), label


# ── 이력 미리보기 (_make_preview + _prepare_preview) ─────────────────────


@pytest.mark.parametrize("ctype,content", [
    ("image", b"png"),
    ("files", ["a.txt", "b.txt", "c.txt"]),
    ("files", "single"),
    ("unknown", None),
])
def test_make_preview_english_has_no_korean(ctype, content):
    out = InfiniteClipboard._make_preview(ctype, content, lang="en")
    assert out and not HANGUL.search(out), out


@pytest.mark.parametrize("entry,expected_en,expected_ko", [
    ({"type": "image", "content": "[image]", "preview": "[이미지]"}, "[Image]", "[이미지]"),
    ({"type": "files", "content": "[files]", "preview": "[파일 3개]"}, "[3 files]", "[파일 3개]"),
    ({"type": "files", "content": "[files]", "preview": "[파일]"}, "[File]", "[파일]"),
    ({"type": "other", "content": "[other]", "preview": "[알 수 없음]"}, "[Unknown]", "[알 수 없음]"),
    # 영어 모드에서 저장된 항목을 한국어 모드로 열 때도 복원돼야 한다
    ({"type": "files", "content": "[files]", "preview": "[4 files]", "file_count": 4}, "[4 files]", "[파일 4개]"),
    ({"type": "files", "content": "[files]", "preview": "[4 files]"}, "[4 files]", "[파일 4개]"),
])
def test_prepare_preview_regenerates_for_target_language(entry, expected_en, expected_ko):
    en_out = _prepare_preview(entry, "en")
    ko_out = _prepare_preview(entry, "ko")
    assert en_out == expected_en and not HANGUL.search(en_out), en_out
    assert ko_out == expected_ko, ko_out


# ── ui/components.py macOS 편집/우클릭 메뉴 8종 ───────────────────────────


def test_mac_clipboard_menus_english_has_no_korean(monkeypatch):
    from ui import components

    captured_labels = []
    context_callbacks = {}

    class _FakeMenu:
        def __init__(self, *_a, **_kw):
            pass

        def add_command(self, **kw):
            captured_labels.append(kw["label"])

        def add_separator(self):
            pass

        def add_cascade(self, **kw):
            captured_labels.append(kw["label"])

        def tk_popup(self, *_a):
            pass

        def grab_release(self):
            pass

    class _FakeRoot:
        def configure(self, **_kw):
            pass

        def bind_class(self, cls, seq, fn):
            if seq == "<Button-2>":
                context_callbacks[cls] = fn

    fake_tk = types.SimpleNamespace(Menu=_FakeMenu)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setitem(sys.modules, "tkinter", fake_tk)

    root = _FakeRoot()
    components.enable_mac_clipboard_shortcuts(root, lang="en")
    # 우클릭 컨텍스트 메뉴 콜백도 실행해 3개 항목 라벨까지 모두 수집
    fake_event = types.SimpleNamespace(
        widget=types.SimpleNamespace(event_generate=lambda *_a: None),
        x_root=0,
        y_root=0,
    )
    context_callbacks["Entry"](fake_event)

    assert len(captured_labels) == 8, captured_labels
    assert all(not HANGUL.search(lbl) for lbl in captured_labels), captured_labels
    assert captured_labels == ["Cut", "Copy", "Paste", "Select All", "Edit", "Cut", "Copy", "Paste"]
