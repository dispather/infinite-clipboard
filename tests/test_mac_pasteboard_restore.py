"""macOS NSPasteboard 스냅샷/복원 헬퍼 및 fixture 단위 테스트 (Linux 헤드리스 호환)."""

import sys
import types

import pytest

from tests.conftest import (
    _restore_mac_pasteboard,
    _restore_pasteboard,
    _snapshot_pasteboard,
)


class _FakeNSData:
    """PyObjC NSData 의 dataWithBytes_length_ + bytes() 버퍼 프로토콜 흉내."""

    def __init__(self, raw: bytes):
        self._raw = raw

    def __bytes__(self) -> bytes:
        return self._raw

    @classmethod
    def dataWithBytes_length_(cls, data, n: int):
        return cls(bytes(data[:n]))


class _FakePasteboardItem:
    """NSPasteboardItem 최소 가짜 구현."""

    def __init__(self, data_by_uti=None, failing_utis=None, none_utis=None):
        self.data = dict(data_by_uti or {})
        self._failing = set(failing_utis or ())
        self._nones = set(none_utis or ())

    @classmethod
    def alloc(cls):
        return cls.__new__(cls)

    def init(self):
        self.data = {}
        self._failing = set()
        self._nones = set()
        return self

    def types(self):
        return list(self.data.keys()) + sorted(self._failing | self._nones)

    def dataForType_(self, uti):
        if uti in self._failing:
            raise RuntimeError(f"promised data unavailable for {uti}")
        if uti in self._nones:
            return None
        return self.data.get(uti)

    def setData_forType_(self, ns_data, uti):
        self.data[uti] = ns_data
        return True


class _FakePasteboard:
    """NSPasteboard 최소 가짜 구현."""

    def __init__(self, count=0, items=None):
        self._count = count
        self._items = list(items or [])
        self.clear_calls = 0
        self.write_calls = 0

    def changeCount(self):
        return self._count

    def pasteboardItems(self):
        return list(self._items)

    def clearContents(self):
        self.clear_calls += 1
        self._count += 1
        self._items = []
        return self._count

    def writeObjects_(self, items):
        self.write_calls += 1
        self._items = list(items)
        return True


def test_snapshot_and_restore_empty_pasteboard():
    pb = _FakePasteboard(count=3, items=[])
    snapshot = _snapshot_pasteboard(pb)

    # 테스트가 클립보드를 덮어씀
    pb.clearContents()
    pb.writeObjects_([_FakePasteboardItem({"public.utf8-plain-text": _FakeNSData(b"temp")})])
    assert len(pb.pasteboardItems()) == 1

    restored = _restore_pasteboard(pb, snapshot, _FakePasteboardItem, _FakeNSData)
    assert restored is True
    assert pb.clear_calls == 2
    assert pb.write_calls == 2
    assert pb.pasteboardItems() == []


def test_snapshot_and_restore_text_and_multi_type_item():
    item1 = _FakePasteboardItem({
        "public.utf8-plain-text": _FakeNSData(b"hello"),
        "public.rtf": _FakeNSData(b"{\\rtf1 hello}"),
    })
    item2 = _FakePasteboardItem({
        "public.png": _FakeNSData(b"\x89PNG\r\n\x1a\n"),
    })
    pb = _FakePasteboard(count=10, items=[item1, item2])
    snapshot = _snapshot_pasteboard(pb)

    # 테스트가 다른 항목으로 덮어씀
    pb.clearContents()
    pb.writeObjects_([_FakePasteboardItem({"public.utf8-plain-text": _FakeNSData(b"dirty")})])

    restored = _restore_pasteboard(pb, snapshot, _FakePasteboardItem, _FakeNSData)
    assert restored is True
    items_after = pb.pasteboardItems()
    assert len(items_after) == 2
    assert bytes(items_after[0].dataForType_("public.utf8-plain-text")) == b"hello"
    assert bytes(items_after[0].dataForType_("public.rtf")) == b"{\\rtf1 hello}"
    assert bytes(items_after[1].dataForType_("public.png")) == b"\x89PNG\r\n\x1a\n"


def test_restore_noop_when_change_count_unchanged():
    orig_item = _FakePasteboardItem({"public.utf8-plain-text": _FakeNSData(b"keep-me")})
    pb = _FakePasteboard(count=5, items=[orig_item])
    snapshot = _snapshot_pasteboard(pb)

    restored = _restore_pasteboard(pb, snapshot, _FakePasteboardItem, _FakeNSData)
    assert restored is False
    assert pb.clear_calls == 0
    assert pb.write_calls == 0
    assert len(pb.pasteboardItems()) == 1
    assert bytes(pb.pasteboardItems()[0].dataForType_("public.utf8-plain-text")) == b"keep-me"


def test_snapshot_resilient_to_promised_and_failing_data_for_type():
    mixed_item = _FakePasteboardItem(
        data_by_uti={"public.utf8-plain-text": _FakeNSData(b"ok")},
        failing_utis={"com.apple.promised-file"},
        none_utis={"public.tiff"},
    )
    all_failing_item = _FakePasteboardItem(
        failing_utis={"com.apple.promised-only"},
        none_utis={"public.html"},
    )
    pb = _FakePasteboard(count=7, items=[mixed_item, all_failing_item])

    snapshot = _snapshot_pasteboard(pb)
    before_count, captured = snapshot
    assert before_count == 7
    assert captured == [[("public.utf8-plain-text", b"ok")]]

    pb.clearContents()
    pb.writeObjects_([])
    assert _restore_pasteboard(pb, snapshot, _FakePasteboardItem, _FakeNSData) is True
    restored_items = pb.pasteboardItems()
    assert len(restored_items) == 1
    assert bytes(restored_items[0].dataForType_("public.utf8-plain-text")) == b"ok"


def test_snapshot_resilient_when_pasteboard_items_raises():
    class _BrokenPasteboard(_FakePasteboard):
        def pasteboardItems(self):
            raise RuntimeError("pasteboard unavailable")

    pb = _BrokenPasteboard(count=9)
    before_count, captured = _snapshot_pasteboard(pb)
    assert before_count == 9
    assert captured == []


def test_restore_mac_pasteboard_fixture_darwin_path(monkeypatch):
    orig = _FakePasteboardItem({"public.utf8-plain-text": _FakeNSData(b"original")})
    pb = _FakePasteboard(count=1, items=[orig])

    class _FakeNSPasteboard:
        @staticmethod
        def generalPasteboard():
            return pb

    appkit = types.ModuleType("AppKit")
    appkit.NSPasteboard = _FakeNSPasteboard
    appkit.NSPasteboardItem = _FakePasteboardItem
    foundation = types.ModuleType("Foundation")
    foundation.NSData = _FakeNSData

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setitem(sys.modules, "AppKit", appkit)
    monkeypatch.setitem(sys.modules, "Foundation", foundation)

    gen = _restore_mac_pasteboard.__wrapped__()
    next(gen)
    # 테스트 본문에서 pasteboard 변경
    pb.clearContents()
    pb.writeObjects_([_FakePasteboardItem({"public.utf8-plain-text": _FakeNSData(b"mutated")})])
    with pytest.raises(StopIteration):
        next(gen)

    assert len(pb.pasteboardItems()) == 1
    assert bytes(pb.pasteboardItems()[0].dataForType_("public.utf8-plain-text")) == b"original"
