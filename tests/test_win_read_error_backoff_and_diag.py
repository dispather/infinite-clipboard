"""Windows 클립보드 읽기 오류 — 음성 캐시(지수 백오프) + 진단 로그·서명 정규화 회귀 테스트.

대상 항목: infinite-clipboard::win-read-error-negative-cache-and-diag
- ① 같은 seq 에서 읽기 실패를 기억해 재시도 간격을 지수 백오프(2s→4s→8s→16s→30s 상한)로 늘림.
  시퀀스 변경·쓰기 성공·읽기 성공·invalidate 시 즉시 초기화.
- ② WindowsClipboard.get_content 실패 로그에 원시 오류코드(winerr)·API(func)·
  GetClipboardOwner 분류(self/other/none)·EnumClipboardFormats 목록 + exc_info(traceback) 를 남김.
- ③ core/error_events.normalize_head 가 winerr=<1..5자리> 를 보존해 수집 서명에서도
  오류코드(예: 1418 vs 5)가 사라지지 않고 별도 서명으로 갈린다.
"""

import logging
import os
import threading
import types

import pytest

from core import clipboard_manager as cm
from core import error_events as ee


class _FakePyWinError(Exception):
    """pywintypes.error 형태 (winerror, funcname, strerror) 모사."""

    def __init__(self, winerror, funcname, strerror="win32 error"):
        super().__init__(winerror, funcname, strerror)
        self.winerror = winerror
        self.funcname = funcname
        self.strerror = strerror


class _FakeWin32Clipboard:
    def __init__(
        self,
        *,
        available=(),
        data_by_fmt=None,
        raise_on_get=None,
        open_raises=None,
        formats=(),
        format_names=None,
        enum_raises=None,
        owner=0,
        seq=10,
    ):
        self.available = set(available)
        self.data_by_fmt = dict(data_by_fmt or {})
        self.raise_on_get = raise_on_get
        self.open_raises = open_raises
        self.formats = list(formats)
        self.format_names = dict(format_names or {})
        self.enum_raises = enum_raises
        self.owner = owner
        self.seq = seq
        self.open_calls = 0
        self.close_calls = 0

    def OpenClipboard(self):
        self.open_calls += 1
        if self.open_raises is not None:
            raise self.open_raises

    def CloseClipboard(self):
        self.close_calls += 1

    def IsClipboardFormatAvailable(self, fmt):
        return fmt in self.available

    def GetClipboardData(self, fmt):
        if callable(self.raise_on_get):
            self.raise_on_get(fmt)
        elif self.raise_on_get is not None:
            raise self.raise_on_get
        return self.data_by_fmt.get(fmt)

    def EnumClipboardFormats(self, prev_fmt):
        if self.enum_raises is not None:
            raise self.enum_raises
        if prev_fmt == 0:
            return self.formats[0] if self.formats else 0
        try:
            idx = self.formats.index(prev_fmt)
        except ValueError:
            return 0
        return self.formats[idx + 1] if idx + 1 < len(self.formats) else 0

    def GetClipboardFormatName(self, fmt):
        if fmt not in self.format_names:
            raise OSError("unknown format")
        return self.format_names[fmt]

    def GetClipboardOwner(self):
        return self.owner

    def GetClipboardSequenceNumber(self):
        return self.seq


def _make_win_handler(fake_api: _FakeWin32Clipboard, *, pid_map=None) -> cm.WindowsClipboard:
    h = cm.WindowsClipboard.__new__(cm.WindowsClipboard)
    h.win32clipboard = fake_api
    h.win32con = types.SimpleNamespace(CF_UNICODETEXT=13, CF_DIB=8)
    h.time = types.SimpleNamespace(sleep=lambda _s: None)
    h._clipboard_open = False
    h._last_read_failed = False
    h._max_retries = 1
    h._retry_delay = 0.0
    if pid_map is not None:
        h._get_window_pid = lambda hwnd: pid_map.get(hwnd)
    return h


# ── ① 음성 캐시 (지수 백오프 + 상한 + 즉시 해제) ────────────────────────


def test_same_seq_read_error_backs_off_exponentially_and_caps(monkeypatch):
    """같은 seq 에서 0.5초 간격 폴링이 137초 이어져도 275회가 아니라 백오프 스케줄대로만 호출."""
    clock = {"t": 1000.0}
    monkeypatch.setattr(cm.time, "monotonic", lambda: clock["t"])

    api = _FakeWin32Clipboard(
        available=[13],
        raise_on_get=_FakePyWinError(1418, "GetClipboardData", "스레드에 열려 있는 클립보드가 없습니다."),
        seq=42,
    )
    handler = _make_win_handler(api)
    mgr = cm.ClipboardManager()
    mgr._handler = handler

    attempt_times = []
    orig_get = handler.get_content

    def counting_get():
        attempt_times.append(round(clock["t"] - 1000.0, 2))
        return orig_get()

    handler.get_content = counting_get

    # 137초 동안 0.5초마다 폴링 (SH-KNU 275회 사건 재현 창)
    for _ in range(275):
        assert mgr.has_changed() == (False, "", None)
        clock["t"] += 0.5

    # 2s → +4s(6) → +8s(14) → +16s(30) → +30s(60) → +30s(90) → +30s(120) = 7회
    assert attempt_times == [0.0, 2.0, 6.0, 14.0, 30.0, 60.0, 90.0, 120.0]
    assert len(attempt_times) == 8


def test_negative_cache_resets_immediately_on_seq_change(monkeypatch):
    """백오프 대기 중이라도 OS seq 가 바뀌면 지연 없이 즉시 새 클립보드를 읽는다."""
    clock = {"t": 500.0}
    monkeypatch.setattr(cm.time, "monotonic", lambda: clock["t"])

    api = _FakeWin32Clipboard(
        available=[13],
        raise_on_get=_FakePyWinError(1418, "GetClipboardData"),
        seq=10,
    )
    handler = _make_win_handler(api)
    mgr = cm.ClipboardManager()
    mgr._handler = handler

    assert mgr.has_changed() == (False, "", None)
    assert api.open_calls == 1

    # 0.5초 뒤 같은 seq → 백오프 중이라 읽기 생략
    clock["t"] += 0.5
    assert mgr.has_changed() == (False, "", None)
    assert api.open_calls == 1

    # 사용자가 새 텍스트 복사 → seq 증가 → 0.5초 뒤 즉시 읽기 성공
    api.seq = 11
    api.raise_on_get = None
    api.data_by_fmt[13] = "fresh-copy"
    clock["t"] += 0.5
    assert mgr.has_changed() == (True, "text", "fresh-copy")
    assert api.open_calls == 2
    assert mgr._read_error_seq is None


def test_negative_cache_clears_on_recovery_and_invalidate(monkeypatch):
    """같은 seq 에서도 백오프 만료 뒤 읽기가 성공하면 캐시가 비워지고, invalidate 도 캐시를 비운다."""
    clock = {"t": 200.0}
    monkeypatch.setattr(cm.time, "monotonic", lambda: clock["t"])

    api = _FakeWin32Clipboard(
        available=[13],
        raise_on_get=_FakePyWinError(1418, "GetClipboardData"),
        seq=7,
    )
    handler = _make_win_handler(api)
    mgr = cm.ClipboardManager()
    mgr._handler = handler

    # 1차 실패 → 2초 백오프
    assert mgr.has_changed() == (False, "", None)
    assert mgr._read_error_seq == 7
    assert mgr._read_error_count == 1

    # invalidate_last_hash → 백오프 즉시 해제
    mgr.invalidate_last_hash()
    assert mgr._read_error_seq is None
    assert mgr._read_error_count == 0

    # 다시 실패 후 백오프 만료 시점에 일시 오류 해소
    assert mgr.has_changed() == (False, "", None)
    clock["t"] += cm.READ_ERROR_BACKOFF_INITIAL
    api.raise_on_get = None
    api.data_by_fmt[13] = "recovered"
    assert mgr.has_changed() == (True, "text", "recovered")
    assert mgr._read_error_seq is None


def test_negative_cache_clears_when_open_clipboard_fails(monkeypatch):
    """OpenClipboard 실패도 _last_read_failed=True 로 음성 캐시에 걸려 0.5초 폭주를 막는다."""
    clock = {"t": 300.0}
    monkeypatch.setattr(cm.time, "monotonic", lambda: clock["t"])

    api = _FakeWin32Clipboard(
        open_raises=_FakePyWinError(5, "OpenClipboard", "액세스가 거부되었습니다."),
        seq=55,
    )
    handler = _make_win_handler(api)
    mgr = cm.ClipboardManager()
    mgr._handler = handler

    assert mgr.has_changed() == (False, "", None)
    assert handler._last_read_failed is True
    assert api.open_calls == 1

    # 1.5초 동안은 생략
    clock["t"] += 1.5
    assert mgr.has_changed() == (False, "", None)
    assert api.open_calls == 1

    # 2.0초 경과 후 재시도
    clock["t"] += 0.5
    assert mgr.has_changed() == (False, "", None)
    assert api.open_calls == 2


def test_legitimately_empty_clipboard_does_not_set_read_error_backoff(monkeypatch):
    """읽기 오류 없이 단순히 지원 포맷이 비어 있는 경우엔 음성 캐시를 세우지 않는다."""
    clock = {"t": 400.0}
    monkeypatch.setattr(cm.time, "monotonic", lambda: clock["t"])

    api = _FakeWin32Clipboard(available=[], seq=88)
    handler = _make_win_handler(api)
    mgr = cm.ClipboardManager()
    mgr._handler = handler

    assert mgr.has_changed() == (False, "", None)
    assert handler._last_read_failed is False
    assert mgr._read_error_seq is None


def test_concurrent_set_clipboard_prevents_stale_read_error_poisoning(monkeypatch):
    """get_content 실패 도중 set_clipboard_content 가 완료되면 stale 실패로 음성 캐시를 오염시키지 않는다."""
    clock = {"t": 600.0}
    monkeypatch.setattr(cm.time, "monotonic", lambda: clock["t"])

    mgr = cm.ClipboardManager()
    entered = threading.Event()
    release = threading.Event()

    class _RacingHandler:
        def __init__(self):
            self.seq = 20
            self._last_read_failed = False

        def get_sequence_number(self):
            return self.seq

        def get_content(self):
            entered.set()
            release.wait(timeout=2.0)
            self._last_read_failed = True
            return ("empty", None)

        def set_content(self, content_type, data):
            self.seq += 1
            return True

    mgr._handler = _RacingHandler()
    t = threading.Thread(target=mgr.has_changed, daemon=True)
    t.start()
    assert entered.wait(timeout=2.0)
    assert mgr.set_clipboard_content("text", "incoming") is True
    release.set()
    t.join(timeout=2.0)

    assert mgr._read_error_seq is None
    assert mgr._read_error_count == 0


# ── ② 실패 진단 로그 (winerr · func · owner · formats · traceback) ──────


def test_windows_read_error_logs_raw_code_owner_formats_and_traceback(caplog):
    """outer except 에서 winerr·func·owner(self/other/none)·formats·exc_info 가 모두 남는다."""
    caplog.set_level(logging.ERROR, logger="core.clipboard_manager")

    api = _FakeWin32Clipboard(
        available=[8],
        raise_on_get=_FakePyWinError(1418, "GetClipboardData", "스레드에 열려 있는 클립보드가 없습니다."),
        formats=[8, 49161, 49162, 49999],
        format_names={49161: "PNG", 49162: "Preferred DropEffect"},
        owner=0x1A2B3C,
    )
    handler = _make_win_handler(api, pid_map={0x1A2B3C: os.getpid()})

    assert handler.get_content() == ("empty", None)
    assert handler._last_read_failed is True
    assert api.close_calls == 1

    errs = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errs) == 1
    msg = errs[0].getMessage()
    assert "클립보드 읽기 오류" in msg
    assert "winerr=1418" in msg
    assert "func=GetClipboardData" in msg
    assert "owner=self(0x1a2b3c)" in msg
    assert "formats=CF_DIB,PNG,DropEffect,49999" in msg
    assert errs[0].exc_info is not None


def test_windows_read_error_handles_enum_failure_and_other_or_none_owner(caplog):
    """클립보드가 이미 닫혀 EnumClipboardFormats 도 1418 로 실패해도 로깅이 깨지지 않는다."""
    caplog.set_level(logging.ERROR, logger="core.clipboard_manager")

    api = _FakeWin32Clipboard(
        available=[13],
        raise_on_get=_FakePyWinError(1418, "GetClipboardData"),
        enum_raises=_FakePyWinError(1418, "EnumClipboardFormats"),
        owner=0xBEEF,
    )
    handler = _make_win_handler(api, pid_map={0xBEEF: os.getpid() + 9999})
    assert handler.get_content() == ("empty", None)

    msg = caplog.records[-1].getMessage()
    assert "winerr=1418" in msg
    assert "owner=other(0xbeef)" in msg
    assert "formats=err(winerr=1418)" in msg

    # owner=0 → owner=none(0)
    api.owner = 0
    api.enum_raises = None
    api.formats = []
    assert handler.get_content() == ("empty", None)
    msg2 = caplog.records[-1].getMessage()
    assert "owner=none(0)" in msg2
    assert "formats=none" in msg2


def test_hdrop_read_error_logs_diag_and_marks_read_failed_when_empty(caplog):
    """CF_HDROP 읽기 실패 후 텍스트/이미지도 없으면 진단 로그 + _last_read_failed=True."""
    caplog.set_level(logging.ERROR, logger="core.clipboard_manager")

    api = _FakeWin32Clipboard(
        available=[15],
        raise_on_get=_FakePyWinError(1418, "GetClipboardData"),
        formats=[15, 49162],
        format_names={49162: "Preferred DropEffect"},
        owner=0x4444,
    )
    handler = _make_win_handler(api, pid_map={0x4444: os.getpid()})
    assert handler.get_content() == ("empty", None)
    assert handler._last_read_failed is True

    msg = caplog.records[-1].getMessage()
    assert "파일 클립보드 읽기 오류" in msg
    assert "winerr=1418" in msg
    assert "owner=self(0x4444)" in msg
    assert "formats=CF_HDROP,DropEffect" in msg


# ── ③ 수집 서명 정규화 (winerr 보존 + 다른 코드 분리 + traceback 수집) ──


def test_normalize_head_preserves_winerr_and_separates_error_codes():
    """normalize_head 는 winerr=<code>·func·owner 분류·표준 포맷명을 보존하고 핸들 숫자만 지운다."""
    m_1418_a = (
        "클립보드 읽기 오류 [winerr=1418 func=GetClipboardData owner=self(0x1a2b3c) "
        "formats=CF_DIB,PNG,49901]: (1418, 'GetClipboardData', '스레드에 열려 있는 클립보드가 없습니다.')"
    )
    m_1418_b = (
        "클립보드 읽기 오류 [winerr=1418 func=GetClipboardData owner=self(0x998877) "
        "formats=CF_DIB,PNG,51234]: (1418, 'GetClipboardData', '스레드에 열려 있는 클립보드가 없습니다.')"
    )
    m_5 = (
        "클립보드 읽기 오류 [winerr=5 func=GetClipboardData owner=other(0x1a2b3c) "
        "formats=CF_UNICODETEXT]: (5, 'GetClipboardData', '액세스가 거부되었습니다.')"
    )

    h_a = ee.normalize_head(m_1418_a)
    h_b = ee.normalize_head(m_1418_b)
    h_5 = ee.normalize_head(m_5)

    assert "winerr=1418" in h_a
    assert "func=GetClipboardData" in h_a
    assert "owner=self(" in h_a
    assert "formats=CF_DIB,PNG,<n>" in h_a
    # 서로 다른 HWND·등록포맷 ID 를 가진 같은 1418 사건은 같은 서명으로 합산
    assert h_a == h_b
    assert ee.make_signature("ERROR", "core.clipboard_manager", h_a) == ee.make_signature(
        "ERROR", "core.clipboard_manager", h_b
    )

    # 다른 winerr 코드는 다른 서명으로 분리
    assert "winerr=5" in h_5
    assert ee.make_signature("ERROR", "core.clipboard_manager", h_a) != ee.make_signature(
        "ERROR", "core.clipboard_manager", h_5
    )

    # 따옴표 안의 winerr=999 는 여전히 <s> 로 가려짐(본문 유출 방지)
    assert ee.normalize_head("text 'winerr=999' done") == "text <s> done"


def test_error_event_collector_records_winerr_head_and_traceback(tmp_path):
    """WindowsClipboard.get_content 오류가 ErrorEventCollector 에 winerr 포함 head + traceback 으로 적재."""
    collector = ee.ErrorEventCollector(tmp_path / "outbox.jsonl", "3.0.29")
    log = logging.getLogger("core.clipboard_manager")
    log.addHandler(collector)
    try:
        api = _FakeWin32Clipboard(
            available=[13],
            raise_on_get=_FakePyWinError(1418, "GetClipboardData", "no open clipboard"),
            formats=[13],
            owner=0x1234,
        )
        handler = _make_win_handler(api, pid_map={0x1234: os.getpid()})
        handler.get_content()
    finally:
        log.removeHandler(collector)

    assert collector.flush_pending() == 1
    batch = collector.take_batch()
    assert len(batch) == 1
    ev = batch[0]
    assert "winerr=1418" in ev["head"]
    assert "func=GetClipboardData" in ev["head"]
    assert "owner=self(" in ev["head"]
    assert "formats=CF_UNICODETEXT" in ev["head"]
    assert ev["traceback"] and "GetClipboardData" in ev["traceback"] and "1418" in ev["traceback"]
