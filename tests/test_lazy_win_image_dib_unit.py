"""Windows lazy 이미지 CF_DIB 변환 및 지연 등록·렌더링 단위 테스트 (Linux/macOS/Windows 공통)."""

import ctypes
import io
import struct
import sys
import types

from PIL import Image

from core.clipboard_manager import png_to_dib_bytes
from core.lazy_clipboard import FetchedContent, KIND_IMAGE


def _encode_png(image: Image.Image) -> bytes:
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def test_png_to_dib_bytes_rgb_and_rgba():
    """RGB / RGBA(투명→흰 배경 합성) / L(그레이스케일) PNG 가 유효한 CF_DIB 로 변환되어야 한다."""
    # 1) RGB
    rgb_img = Image.new("RGB", (4, 3), (12, 34, 56))
    dib_rgb = png_to_dib_bytes(_encode_png(rgb_img))
    header_size, width, height = struct.unpack("<Iii", dib_rgb[:12])
    assert header_size == 40
    assert (width, height) == (4, 3)

    # 14바이트 BITMAPFILEHEADER 복원 시 Pillow 로 정상 디코드 + 픽셀 일치
    file_size = 14 + len(dib_rgb)
    # 24bpp DIB 는 파일 헤더 14 + info 헤더 40 = 오프셋 54
    bmp_header = struct.pack("<2sIHHI", b"BM", file_size, 0, 0, 54)
    decoded = Image.open(io.BytesIO(bmp_header + dib_rgb))
    assert decoded.size == (4, 3)
    assert decoded.getpixel((0, 0)) == (12, 34, 56)

    # 2) RGBA — 완전 투명 픽셀은 검정이 아닌 흰 배경(255, 255, 255)으로 합성
    rgba_img = Image.new("RGBA", (2, 2), (0, 0, 0, 0))
    rgba_img.putpixel((1, 1), (200, 10, 20, 255))
    dib_rgba = png_to_dib_bytes(_encode_png(rgba_img))
    header_size2, w2, h2 = struct.unpack("<Iii", dib_rgba[:12])
    assert header_size2 == 40
    assert (w2, h2) == (2, 2)
    bmp_rgba = struct.pack("<2sIHHI", b"BM", 14 + len(dib_rgba), 0, 0, 54) + dib_rgba
    dec_rgba = Image.open(io.BytesIO(bmp_rgba))
    assert dec_rgba.getpixel((0, 0)) == (255, 255, 255)
    assert dec_rgba.getpixel((1, 1)) == (200, 10, 20)

    # 3) L (그레이스케일)
    gray_img = Image.new("L", (3, 2), 128)
    dib_gray = png_to_dib_bytes(_encode_png(gray_img))
    header_size3, w3, h3 = struct.unpack("<Iii", dib_gray[:12])
    assert header_size3 == 40
    assert (w3, h3) == (3, 2)


def test_lazy_win_registers_and_renders_png_and_cf_dib(monkeypatch):
    """WindowsLazyProvider 가 이미지 offer 에 PNG 와 CF_DIB 를 함께 등록·렌더하고,
    연속 WM_RENDERFORMAT 시 fetch 는 1회만 호출되어야 한다."""
    loaded_here = "core.lazy_win" not in sys.modules
    saved_modules = {k: sys.modules.get(k) for k in ("win32clipboard", "win32con", "win32gui")}
    had_windll = hasattr(ctypes, "windll")

    try:
        if loaded_here:
            fake_w32clip = types.SimpleNamespace(
                RegisterClipboardFormat=lambda name: 49152 if name == "PNG" else 49153,
                OpenClipboard=lambda hwnd=None: None,
                EmptyClipboard=lambda: None,
                CloseClipboard=lambda: None,
            )
            fake_w32con = types.SimpleNamespace(
                WM_APP=0x8000,
                WM_RENDERFORMAT=0x0305,
                WM_RENDERALLFORMATS=0x0306,
                WM_DESTROYCLIPBOARD=0x0307,
                WM_DESTROY=0x0002,
                WM_CLOSE=0x0010,
                CF_HDROP=15,
                CF_DIB=8,
                HWND_MESSAGE=-3,
            )
            fake_w32gui = types.SimpleNamespace(
                PumpWaitingMessages=lambda: 0,
                PostMessage=lambda *a: None,
                PostQuitMessage=lambda *a: None,
                DefWindowProc=lambda *a: 0,
                UnregisterClass=lambda *a: None,
            )
            sys.modules["win32clipboard"] = fake_w32clip
            sys.modules["win32con"] = fake_w32con
            sys.modules["win32gui"] = fake_w32gui
            if not had_windll:
                fake_k32 = types.SimpleNamespace(
                    GlobalAlloc=types.SimpleNamespace(restype=None, argtypes=None),
                    GlobalLock=types.SimpleNamespace(restype=None, argtypes=None),
                    GlobalUnlock=types.SimpleNamespace(argtypes=None),
                )
                fake_u32 = types.SimpleNamespace(
                    SetClipboardData=types.SimpleNamespace(restype=None, argtypes=None),
                    GetOpenClipboardWindow=types.SimpleNamespace(restype=None),
                    GetForegroundWindow=types.SimpleNamespace(restype=None),
                )
                ctypes.windll = types.SimpleNamespace(kernel32=fake_k32, user32=fake_u32)

        import core.lazy_win as lw

        prov = lw.WindowsLazyProvider()
        prov._hwnd = 98765

        # 1) _formats_for_kind: PNG + CF_DIB 동시 포함
        fmts = prov._formats_for_kind(KIND_IMAGE)
        assert lw._FMT_PNG in fmts
        assert lw.win32con.CF_DIB in fmts
        assert len(fmts) == 2

        # 2) _do_register 시 두 포맷 모두 NULL 지연 등록
        registered_fmts = []
        monkeypatch.setattr(lw.win32gui, "PumpWaitingMessages", lambda: 0)
        monkeypatch.setattr(lw.win32clipboard, "OpenClipboard", lambda hwnd=None: None)
        monkeypatch.setattr(lw.win32clipboard, "EmptyClipboard", lambda: None)
        monkeypatch.setattr(lw.win32clipboard, "CloseClipboard", lambda: None)
        monkeypatch.setattr(
            lw._u32,
            "SetClipboardData",
            lambda fmt, h: registered_fmts.append((fmt, h)) or 1,
        )

        png = _encode_png(Image.new("RGBA", (3, 2), (10, 20, 30, 255)))
        fetch_calls = []

        def fake_fetch(oid):
            fetch_calls.append(oid)
            return FetchedContent(kind=KIND_IMAGE, data=png)

        offer = {"offer_id": "img-offer-1", "kind": KIND_IMAGE}
        assert prov._do_register(offer, fake_fetch) is True
        assert registered_fmts == [
            (lw._FMT_PNG, None),
            (lw.win32con.CF_DIB, None),
        ]

        # 3) _render: PNG 먼저, 이후 CF_DIB 연속 요청 시 fetch 는 1회만 호출
        rendered = {}
        monkeypatch.setattr(lw, "_hglobal", lambda data: data)
        monkeypatch.setattr(
            lw._u32,
            "SetClipboardData",
            lambda fmt, payload: rendered.__setitem__(fmt, payload) or 1,
        )
        monkeypatch.setattr(prov, "_inspect_requester", lambda fmt: True)

        prov._render(lw._FMT_PNG)
        prov._render(lw.win32con.CF_DIB)

        assert fetch_calls == ["img-offer-1"]
        assert rendered[lw._FMT_PNG] == png
        dib_payload = rendered[lw.win32con.CF_DIB]
        assert dib_payload == png_to_dib_bytes(png)
        header_size, w, h = struct.unpack("<Iii", dib_payload[:12])
        assert header_size == 40
        assert (w, h) == (3, 2)
    finally:
        if loaded_here:
            sys.modules.pop("core.lazy_win", None)
            for k, v in saved_modules.items():
                if v is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = v
            if not had_windll and hasattr(ctypes, "windll"):
                delattr(ctypes, "windll")
