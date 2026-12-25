"""«받기» 로 받은 이미지가 클립보드·download_path 어디에도 남지 않던 결함 회귀 (2026-12-25).

`_fetch_offer` 는 이미지를 `FetchedContent(kind=image, data=PNG)` 로 paths 없이 돌려주는데
`_receive_offer_impl` 은 paths 만 저장해, 전송은 끝났는데 «0개 받기 완료» 로 끝났다(v3.0.0~3.0.29).
"""

import base64
import io
from pathlib import Path

import pytest
from PIL import Image

from config import AppConfig
from core.lazy_clipboard import KIND_FILE, KIND_IMAGE, FetchedContent
from core.protocol import generate_peer_id
from main import InfiniteClipboard

OFFER = "offer-img"


def _png(color=(20, 90, 160), mode="RGB"):
    buf = io.BytesIO()
    Image.new(mode, (8, 6), color).save(buf, "PNG")
    return buf.getvalue()


@pytest.fixture
def app(tmp_path, monkeypatch):
    app = InfiniteClipboard(AppConfig(
        mode="client", auth_key="x" * 32, peer_id=generate_peer_id(),
    ))
    app._lang = "ko"
    app.config.download_path = str(tmp_path / "downloads")
    monkeypatch.setattr(app, "_get_history_file", lambda: str(tmp_path / "history.json"))
    app.writes, app.notes = [], []
    monkeypatch.setattr(
        app.clipboard, "set_clipboard_content",
        lambda kind, data: app.writes.append((kind, data)) or True)
    monkeypatch.setattr(app, "_notify", lambda title, msg, *a, **k: app.notes.append((title, msg)))
    return app


def _receive(app, fetched, name="clipboard.png"):
    app.receivable_offers[OFFER] = {"offer_id": OFFER, "name": name, "kind": fetched.kind}
    app._fetch_offer = lambda oid: fetched
    app._receive_offer(OFFER)


def _saved(app):
    return sorted(Path(app.config.download_path).iterdir())


def test_received_image_is_saved_and_put_on_clipboard(app):
    png = _png()
    _receive(app, FetchedContent(kind=KIND_IMAGE, data=png))

    files = _saved(app)
    assert [f.read_bytes() for f in files] == [png]
    assert files[0].name.startswith("clipboard_") and files[0].suffix == ".png"
    assert app.writes == [("image", base64.b64encode(png).decode("ascii"))]
    assert OFFER not in app.receivable_offers
    title, msg = app.notes[-1]
    assert title == "받기 완료" and "클립보드에 넣고" in msg and "0개" not in msg


def test_two_images_in_the_same_second_keep_both_files(app, monkeypatch):
    monkeypatch.setattr("main.time.strftime", lambda *_a: "clipboard_20261225_120000")
    first, second = _png(), _png((200, 10, 10))
    _receive(app, FetchedContent(kind=KIND_IMAGE, data=first))
    _receive(app, FetchedContent(kind=KIND_IMAGE, data=second))
    assert {f.read_bytes() for f in _saved(app)} == {first, second}


def test_clipboard_failure_still_reports_the_saved_file(app, monkeypatch):
    monkeypatch.setattr(app.clipboard, "set_clipboard_content", lambda *_a: False)
    _receive(app, FetchedContent(kind=KIND_IMAGE, data=_png()))
    assert len(_saved(app)) == 1
    msg = app.notes[-1][1]
    assert "1개" in msg and "클립보드" not in msg


def test_save_failure_keeps_offer_for_retry_and_leaves_clipboard_alone(app, monkeypatch):
    def _boom(*_a):
        raise OSError("disk full")
    monkeypatch.setattr(app, "_save_received_image", _boom, raising=False)
    _receive(app, FetchedContent(kind=KIND_IMAGE, data=_png()))
    assert app.receivable_offers[OFFER]["last_failure"]["reason"] == "save_error"
    assert app.writes == []


@pytest.mark.parametrize("transparent", [False, True])
def test_received_image_is_not_offered_back(app, monkeypatch, transparent):
    """모니터가 방금 넣은 이미지를 읽어도(Windows 는 흰 배경 합성본) 되돌려 보내지 않는다."""
    png = _png((255, 0, 0, 100), "RGBA") if transparent else _png()
    _receive(app, FetchedContent(kind=KIND_IMAGE, data=png))

    offered = []

    def _collect(paths):
        offered.append(paths)
        raise RuntimeError("여기까지 오면 offer 를 만들려는 것")
    monkeypatch.setattr(app.file_manager, "collect_metadata", _collect)

    # Windows 되읽기와 같은 픽셀: 흰 배경에 합성한 RGB
    with Image.open(io.BytesIO(png)) as img:
        rgba = img.convert("RGBA")
    white = Image.new("RGB", rgba.size, (255, 255, 255))
    white.paste(rgba, mask=rgba.split()[3])
    flat = io.BytesIO()
    white.save(flat, "PNG")

    assert app._announce_image_offer(png) is None
    assert app._announce_image_offer(flat.getvalue()) is None
    assert offered == []

    # 양성 대조: 다른 그림은 막지 않는다
    app._announce_image_offer(_png((1, 2, 3)))
    assert len(offered) == 1


def test_file_receive_does_not_touch_clipboard(app, tmp_path):
    src = tmp_path / "memo.txt"
    src.write_text("memo", encoding="utf-8")
    _receive(app, FetchedContent(kind=KIND_FILE, paths=[str(src)]), name="memo.txt")
    assert [f.name for f in _saved(app)] == ["memo.txt"]
    assert app.writes == []
    assert "1개" in app.notes[-1][1]


def test_receiving_the_same_file_again_does_not_say_zero(app, tmp_path):
    src = tmp_path / "memo.txt"
    src.write_text("memo", encoding="utf-8")
    for _ in range(2):
        _receive(app, FetchedContent(kind=KIND_FILE, paths=[str(src)]), name="memo.txt")
    assert [f.name for f in _saved(app)] == ["memo.txt"]
    assert "기존 파일 유지" in app.notes[-1][1] and "0개" not in app.notes[-1][1]
