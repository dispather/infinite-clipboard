"""
크로스 플랫폼 클립보드 관리 모듈
Windows, macOS, Linux 지원

핵심 기능:
- 클립보드 변경 감지 (해시 비교)
- 텍스트/이미지/파일 읽기·쓰기
- OS별 핸들러 자동 선택 (팩토리 패턴)
"""

import io
import os
import base64
import hashlib
import platform
import subprocess
import threading
import time
from typing import Any, List, Optional, Tuple
from PIL import Image
import logging

logger = logging.getLogger(__name__)

# 현재 OS 확인
SYSTEM = platform.system()  # 'Windows', 'Darwin' (macOS), 'Linux'

# Windows 클립보드는 프로세스 단일 소유 — 한 시점에 한 윈도우만 OpenClipboard 가능.
# 같은 프로세스의 두 사용자, 즉 ① 변경 폴링 모니터(WindowsClipboardHandler) 와
# ② lazy provider(core.lazy_win, paste 시 클립보드 소유)가 동시에 OpenClipboard 하면
# ERROR_ACCESS_DENIED(5) 로 한쪽이 실패한다. 이 프로세스 전역 락으로 둘을 직렬화한다
# (lazy_win 이 이 객체를 import 해 공유). 외부 앱과의 경합은 락으로 못 막으므로 양쪽
# 모두 OpenClipboard 재시도(backoff)도 병행한다. 비-Windows 에선 생성만 되고 미사용.
WINDOWS_CLIPBOARD_LOCK = threading.Lock()


def _decode_clipboard_bytes(data: bytes) -> str:
    """클립보드 바이트를 가능한 인코딩으로 복원.

    RDP(Windows 원격 접속) 세션이 CP949/CP1252/UTF-16 으로 텍스트를
    주입하는 경우가 있어 UTF-8 strict 만 믿으면 무한 디코드 에러 루프.
    BOM 검사 우선, 그 다음 인코딩 체인 순회, 최종 폴백은 replace.
    """
    if not data:
        return ""
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        try:
            return data.decode("utf-16")
        except UnicodeDecodeError:
            pass
    for enc in ("utf-8", "utf-16", "cp949", "cp1252"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _note_files_detected(handler, files: List[str]) -> None:
    """«파일/폴더 클립보드 감지» INFO 를 목록이 바뀔 때 1회만 남긴다.

    폴링(약 0.5초)마다 같은 목록을 다시 읽으므로 매번 남기면 22초에 44줄이 쌓여
    5MB 로그 순환이 진단에 필요한 앞 로그를 밀어낸다(2026-09 실측).
    """
    key = tuple(files)
    if key != getattr(handler, "_last_logged_files", None):
        handler._last_logged_files = key
        logger.info(f"파일/폴더 클립보드 감지: {len(files)}개 항목")


def _forget_files_detected(handler) -> None:
    """클립보드가 파일이 아닌 내용으로 바뀌면 기억을 지운다 — 같은 파일을 다시 복사하면 다시 1줄."""
    handler._last_logged_files = None


def _decode_image_once(handler, raw, label: str = "이미지 가져오기 오류") -> Optional[Image.Image]:
    """이미지 바이트를 해석한다. 해석에 실패한 내용은 기억해 두고 같은 내용이면 다시 해석하지 않는다.

    폴링마다 getter 가 같은 깨진 이미지를 다시 해석해 ERROR 를 반복하던 문제(맥 실측
    30초 56줄)를 막는다 — has_changed 의 해시 기록은 getter 호출 이후라 여기서 막아야 한다.
    Image.open 은 지연 해석이라 load() 까지 불러 실패를 이 자리에서 잡는다.
    """
    digest = hashlib.sha256(raw).digest()
    if digest == getattr(handler, "_bad_image_digest", None):
        return None
    try:
        image = Image.open(io.BytesIO(raw))
        image.load()
    except Exception as e:
        handler._bad_image_digest = digest
        logger.error(f"{label}: {e}")
        return None
    handler._bad_image_digest = None
    return image


def _image_to_png_bytes(image: Image.Image) -> bytes:
    """Encode a clipboard image as PNG bytes.

    Pillow 13 removed saving mode "I" (32-bit int) as PNG — up to 12.x it silently
    clipped to 16 bits with a DeprecationWarning. Such images can come from e.g. a
    32-bit grayscale TIFF on the macOS pasteboard. Convert to "I;16" first to keep the
    12.x result (clip to 16 bits) instead of raising OSError and dropping the copy.
    """
    if image.mode == "I":
        image = image.convert("I;16")
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def png_to_dib_bytes(png_bytes: bytes) -> bytes:
    """PNG 바이트를 Windows CF_DIB(BITMAPFILEHEADER 14바이트 제거 BMP)로 변환한다.

    투명 채널이 포함된 이미지(RGBA, LA, 투명 팔레트 P)는 검정 배경으로 뭉개지지
    않도록 흰 배경(255, 255, 255)에 합성한 뒤 RGB 로 변환한다.
    """
    image = Image.open(io.BytesIO(png_bytes))
    if image.mode in ("RGBA", "LA") or (
        image.mode == "P" and "transparency" in image.info
    ):
        rgba = image.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[3])
        rgb = bg
    else:
        rgb = image.convert("RGB")
    output = io.BytesIO()
    rgb.save(output, "BMP")
    return output.getvalue()[14:]  # BMP 파일 헤더 14바이트 제거


# 수신 클립보드 반영 후 로컬 모니터가 이를 새 복사로 오인해 재발신하지 않도록
# 기다리는 유예 창(초) — 외부 subprocess(wl-copy/pbcopy) 완료 시점 기준으로 적용한다.
WRITE_IGNORE_SECONDS = 0.8

# OS 클립보드 시퀀스 번호가 올라갔을 때 같은 내용 재복사로 간주해 재발신할 최소 간격(초).
# 일부 앱이 단일 Ctrl+C 로 클립보드 포맷을 2회 연속 기록하는 중복 이벤트를 거른다.
RECOPY_COOLDOWN_SECONDS = 1.5

# 같은 OS 시퀀스 번호에서 클립보드 읽기가 실패했을 때 재시도 간격(초) — 지수 백오프 + 상한.
# 실패가 이어져도 0.5초 무한 재시도·오류 폭주를 막고, 시퀀스 변경·쓰기·성공 시 즉시 초기화한다.
READ_ERROR_BACKOFF_INITIAL = 2.0
READ_ERROR_BACKOFF_FACTOR = 2.0
READ_ERROR_BACKOFF_MAX = 30.0


class ClipboardManager:
    """크로스 플랫폼 클립보드를 관리하는 클래스 (OS 분기 팩토리)"""

    def __init__(self):
        self._state_lock = threading.RLock()
        self._write_gen: int = 0
        self._last_content_hash: Optional[str] = None
        self._last_seq: Optional[int] = None
        self._last_change_at: float = 0.0
        # 자기 자신의 변경으로 인한 재전송 방지 (타임스탬프 기반)
        self._ignore_until: float = 0.0
        # 같은 seq 에서 읽기 실패 시 지수 백오프(음성 캐시)
        self._read_error_seq: Optional[int] = None
        self._read_error_count: int = 0
        self._read_error_until: float = 0.0

        # OS별 클립보드 핸들러 초기화
        if SYSTEM == "Windows":
            self._handler = WindowsClipboard()
        elif SYSTEM == "Darwin":
            self._handler = MacClipboard()
        else:
            self._handler = LinuxClipboard()

    def _read_seq(self) -> Optional[int]:
        """OS 핸들러의 클립보드 시퀀스/변경 카운터를 안전하게 조회."""
        getter = getattr(self._handler, "get_sequence_number", None)
        if getter is None:
            return None
        try:
            return getter()
        except Exception:
            return None

    def _clear_read_error_locked(self) -> None:
        """읽기 실패 음성 캐시를 초기화한다 (호출자는 _state_lock 을 쥐고 있어야 함)."""
        self._read_error_seq = None
        self._read_error_count = 0
        self._read_error_until = 0.0

    def invalidate_last_hash(self) -> None:
        """직전 전송 실패 시 해시/시퀀스 기록을 비워 다음 폴링·재연결 뒤 재시도하게 한다."""
        with self._state_lock:
            self._last_content_hash = None
            self._last_seq = None
            self._clear_read_error_locked()

    def get_clipboard_content(self) -> Tuple[str, Any]:
        """
        클립보드 내용을 가져옵니다.

        Returns:
            Tuple[str, Any]: (타입, 데이터)
            - 타입: 'text', 'image', 'files', 'empty'
            - 데이터: 텍스트 문자열, 이미지는 **raw PNG bytes**(base64 아님 —
              2026-07-11 capture-only 최적화: 유일한 소비자(main.py 의 lazy
              이미지 offer 스냅샷)가 로컬 파일 쓰기만 하므로 base64
              encode/decode 왕복이 순수 오버헤드였음), 파일 경로 리스트.
              set_clipboard_content() 는 비대칭 — 여전히 base64 str 을 받는다
              (네트워크로 받은 base64 JSON 페이로드를 그대로 넘기는 경로용,
              현재 v3.0 에선 이미지가 lazy-only 라 사실상 미사용이지만 대칭
              깨졌다고 임의로 바꾸지 않음 — set 쪽은 이 최적화 범위 밖).
        """
        return self._handler.get_content()

    def get_clipboard_files(self) -> Optional[List[str]]:
        """
        클립보드의 파일/폴더 목록을 반환합니다.
        파일뿐 아니라 폴더 경로도 포함됩니다.

        Returns:
            Optional[List[str]]: 파일/폴더 경로 리스트, 없으면 None
        """
        if hasattr(self._handler, "get_files"):
            return self._handler.get_files()
        return None

    def set_clipboard_content(self, content_type: str, data: Any) -> bool:
        """
        클립보드에 내용을 설정합니다.

        Args:
            content_type: 'text', 'image', 'files'
            data: 텍스트 문자열, base64 인코딩된 이미지, 파일 경로 리스트

        Returns:
            bool: 성공 여부
        """
        with self._state_lock:
            self._write_gen += 1
            start_gen = self._write_gen
            # 외부 도구(wl-copy 등, 최대 5초) 실행 중에 모니터가 반쪽 상태를 읽지 않게 선보호
            self._ignore_until = time.monotonic() + 5.5

        success = False
        try:
            success = self._handler.set_content(content_type, data)
        finally:
            seq = self._read_seq() if success else None
            content_hash = self._calculate_hash(content_type, data) if success else None
            with self._state_lock:
                self._write_gen += 1
                if success:
                    self._last_content_hash = content_hash
                    self._last_seq = seq
                    self._clear_read_error_locked()
                    # 쓰기 완료 시점 기준으로 유예 창 재설정 (도구 지연으로 에코가 새는 것 차단)
                    self._ignore_until = time.monotonic() + WRITE_IGNORE_SECONDS
                elif self._write_gen == start_gen + 1:
                    # 실패 시 _last_content_hash 는 그대로 두어 기존 로컬 값이 역발신되지 않게 보호
                    # (동시 쓰기가 시작되지 않았을 때만 유예 창 초기화)
                    self._ignore_until = 0.0

        return success

    def has_changed(self) -> Tuple[bool, str, Any]:
        """
        클립보드 내용이 변경되었는지 확인합니다.

        Returns:
            Tuple[bool, str, Any]: (변경됨, 타입, 데이터)
        """
        now = time.monotonic()
        with self._state_lock:
            gen = self._write_gen
            ignore_until = self._ignore_until
            last_seq = self._last_seq
            last_hash = self._last_content_hash
            read_error_seq = self._read_error_seq
            read_error_until = self._read_error_until

        if now < ignore_until:
            # 유예 구간: D-Bus/watch 버퍼만 드레인하되, 일시적 "empty" 나 지연 전 옛
            # 캐시로 _last_content_hash 를 덮어쓰지 않는다 (덮어쓰면 만료 직후 에코 발생).
            content_type, data = self.get_clipboard_content()
            seq = self._read_seq()
            with self._state_lock:
                if self._write_gen != gen:
                    return (False, "", None)
                if seq is not None:
                    self._last_seq = seq
                if self._last_content_hash is None and content_type != "empty" and data is not None:
                    self._last_content_hash = self._calculate_hash(content_type, data)
            return (False, "", None)

        seq = self._read_seq()
        if (
            seq is not None
            and last_seq is not None
            and seq == last_seq
            and last_hash is not None
        ):
            # OS 시퀀스 번호가 변하지 않았으면 무거운 클립보드 읽기/PNG 재인코딩 생략
            return (False, "", None)

        if (
            seq is not None
            and read_error_seq is not None
            and seq == read_error_seq
            and now < read_error_until
        ):
            # 같은 시퀀스에서 직전 읽기가 실패함 — 백오프 만료 전까지 재시도 생략
            return (False, "", None)

        content_type, data = self.get_clipboard_content()
        read_failed = bool(getattr(self._handler, "_last_read_failed", False))

        if content_type == "empty":
            if read_failed and seq is not None:
                with self._state_lock:
                    if self._write_gen == gen:
                        if self._read_error_seq == seq:
                            self._read_error_count += 1
                        else:
                            self._read_error_seq = seq
                            self._read_error_count = 1
                        delay = min(
                            READ_ERROR_BACKOFF_INITIAL
                            * (READ_ERROR_BACKOFF_FACTOR ** (self._read_error_count - 1)),
                            READ_ERROR_BACKOFF_MAX,
                        )
                        self._read_error_until = now + delay
            elif not read_failed:
                with self._state_lock:
                    if self._write_gen == gen and self._read_error_seq is not None:
                        self._clear_read_error_locked()
            return (False, "", None)

        current_hash = self._calculate_hash(content_type, data)

        with self._state_lock:
            if self._write_gen != gen:
                # OS 클립보드를 읽는 동안 set_clipboard_content 가 실행됨 → stale 읽기 폐기
                return (False, "", None)

            if self._read_error_seq is not None:
                self._clear_read_error_locked()

            if current_hash != self._last_content_hash:
                self._last_content_hash = current_hash
                self._last_seq = seq
                self._last_change_at = now
                return (True, content_type, data)

            if seq is not None:
                if self._last_seq is not None and seq != self._last_seq:
                    self._last_seq = seq
                    if now - self._last_change_at >= RECOPY_COOLDOWN_SECONDS:
                        # 같은 텍스트/파일이라도 사용자가 명시적으로 다시 복사함
                        self._last_change_at = now
                        return (True, content_type, data)
                elif self._last_seq is None:
                    self._last_seq = seq

        return (False, "", None)

    def _calculate_hash(self, content_type: str, data: Any) -> Optional[str]:
        """데이터의 해시를 계산합니다."""
        if data is None:
            return None

        # 이미지는 raw PNG bytes (2026-07-11 capture-only 최적화) — str(bytes)
        # 는 non-printable 바이트를 \xNN 으로 이스케이프해 base64 문자열보다도
        # 커지므로, prefix 만 str 로 만들고 나머지는 바이트 그대로 이어붙인다.
        if isinstance(data, (bytes, bytearray)):
            prefix = f"{content_type}:".encode("utf-8")
            return hashlib.md5(prefix + bytes(data)).hexdigest()

        import json
        if isinstance(data, (list, dict)):
            serialized = json.dumps(data, sort_keys=True, ensure_ascii=False)
        else:
            serialized = str(data)
        content = f"{content_type}:{serialized}"
        return hashlib.md5(content.encode("utf-8", errors="ignore")).hexdigest()


# ---------------------------------------------------------------------------
# Windows 클립보드 핸들러
# ---------------------------------------------------------------------------

_WIN_STD_FORMAT_NAMES = {
    1: "CF_TEXT",
    2: "CF_BITMAP",
    7: "CF_OEMTEXT",
    8: "CF_DIB",
    13: "CF_UNICODETEXT",
    15: "CF_HDROP",
    17: "CF_DIBV5",
}

_WIN_NAMED_FORMAT_ALIASES = {
    "PNG": "PNG",
    "Preferred DropEffect": "DropEffect",
}


def _extract_win_error_info(exc: Exception) -> Tuple[Optional[int], Optional[str]]:
    """pywintypes.error / OSError 등에서 원시 Win32 오류코드와 API 함수명을 추출한다."""
    winerr = getattr(exc, "winerror", None)
    func = getattr(exc, "funcname", None)
    args = getattr(exc, "args", ())
    if winerr is None and len(args) >= 1 and isinstance(args[0], int):
        winerr = args[0]
    if func is None and len(args) >= 2 and isinstance(args[1], str):
        func = args[1]
    if isinstance(func, str):
        # 공백·따옴표 없는 식별자만 유지(수집 서명 head 보존용)
        func = "".join(ch for ch in func if ch.isalnum() or ch == "_") or None
    return winerr, func


class WindowsClipboard:
    """Windows 클립보드 핸들러 (win32clipboard 사용)"""

    def __init__(self):
        import win32clipboard
        import win32con
        import time

        self.win32clipboard = win32clipboard
        self.win32con = win32con
        self.time = time
        self._clipboard_open = False
        self._last_read_failed = False
        self._max_retries = 5
        self._retry_delay = 0.1  # 100ms

    def _open_clipboard(self) -> bool:
        """클립보드를 안전하게 열기 (공유 락 + 재시도 포함).

        WINDOWS_CLIPBOARD_LOCK 으로 lazy provider 와의 내부 경합을 직렬화하고, 그 안에서
        OpenClipboard 를 재시도해 외부 앱 경합(ERROR_ACCESS_DENIED)도 견딘다. 성공하면
        락을 쥔 채 True 를 반환 — 호출자는 반드시 짝지어 `_close_clipboard()` 로 해제해야
        한다(전 호출부가 try/finally 로 보장). 전부 실패하면 락을 풀고 False.
        """
        WINDOWS_CLIPBOARD_LOCK.acquire()
        for i in range(self._max_retries):
            try:
                self.win32clipboard.OpenClipboard()
                self._clipboard_open = True
                return True
            except Exception as e:
                if i < self._max_retries - 1:
                    self.time.sleep(self._retry_delay)
                else:
                    logger.warning(
                        f"클립보드 열기 실패 (재시도 {self._max_retries}회): {e}"
                    )
        WINDOWS_CLIPBOARD_LOCK.release()  # 전 재시도 실패 — 열지 못했으니 락 해제
        return False

    def _close_clipboard(self):
        """클립보드를 안전하게 닫기 + 공유 락 해제 (열기에 성공했을 때만)."""
        if self._clipboard_open:
            try:
                self.win32clipboard.CloseClipboard()
            except Exception:
                pass
            finally:
                self._clipboard_open = False
                WINDOWS_CLIPBOARD_LOCK.release()

    def get_files(self) -> Optional[List[str]]:
        """
        클립보드의 파일/폴더 목록을 반환합니다.
        CF_HDROP 형식을 사용하며, 파일과 폴더 모두 포함됩니다.
        """
        if not self._open_clipboard():
            return None

        try:
            CF_HDROP = 15
            if self.win32clipboard.IsClipboardFormatAvailable(CF_HDROP):
                try:
                    data = self.win32clipboard.GetClipboardData(CF_HDROP)
                    if data:
                        # data는 파일/폴더 경로 튜플 (폴더도 포함됨)
                        return list(data)
                except Exception:
                    pass
            return None
        except Exception:
            return None
        finally:
            self._close_clipboard()

    def _classify_owner_hwnd(self, hwnd: Any) -> Tuple[str, str]:
        """GetClipboardOwner() 반환 HWND 를 none / self(우리 프로세스) / other / hwnd 로 분류."""
        if not hwnd:
            return ("none", "0")
        try:
            hwnd_int = int(hwnd)
        except (TypeError, ValueError):
            return ("hwnd", str(hwnd))
        raw = f"0x{hwnd_int:x}"
        pid: Optional[int] = None
        pid_getter = getattr(self, "_get_window_pid", None)
        if pid_getter is not None:
            try:
                pid = pid_getter(hwnd_int)
            except Exception:
                pid = None
        else:
            try:
                import ctypes
                if hasattr(ctypes, "windll"):
                    pid_val = ctypes.c_ulong(0)
                    ctypes.windll.user32.GetWindowThreadProcessId(
                        ctypes.c_void_p(hwnd_int), ctypes.byref(pid_val)
                    )
                    if pid_val.value:
                        pid = int(pid_val.value)
            except Exception:
                pid = None
        if pid is not None:
            return ("self" if pid == os.getpid() else "other", raw)
        return ("hwnd", raw)

    def _collect_clipboard_formats_diag(self) -> str:
        """현재 열린 클립보드의 포맷 목록을 EnumClipboardFormats 로 요약한다."""
        enum_fn = getattr(self.win32clipboard, "EnumClipboardFormats", None)
        if enum_fn is None:
            return "na"
        name_fn = getattr(self.win32clipboard, "GetClipboardFormatName", None)
        labels: List[str] = []
        seen = set()
        fmt = 0
        try:
            for _ in range(64):
                fmt = enum_fn(fmt)
                if not fmt or fmt in seen:
                    break
                seen.add(fmt)
                label = _WIN_STD_FORMAT_NAMES.get(fmt)
                if label is None and fmt >= 0xC000 and name_fn is not None:
                    try:
                        raw_name = name_fn(fmt)
                        label = _WIN_NAMED_FORMAT_ALIASES.get(raw_name)
                    except Exception:
                        label = None
                labels.append(label if label is not None else str(fmt))
        except Exception as fmt_exc:
            fmt_winerr, _ = _extract_win_error_info(fmt_exc)
            if fmt_winerr is not None:
                return f"err(winerr={fmt_winerr})"
            return "err"
        if not labels:
            return "none"
        if len(labels) > 8:
            return ",".join(labels[:8]) + f"+{len(labels) - 8}"
        return ",".join(labels)

    def _format_clipboard_diag(self, exc: Exception) -> str:
        """클립보드 읽기 실패 시 원시 오류코드·API·소유자·포맷 목록을 한 줄 진단으로 조합."""
        winerr, func = _extract_win_error_info(exc)
        parts = [f"winerr={winerr if winerr is not None else 'none'}"]
        if func:
            parts.append(f"func={func}")
        owner_fn = getattr(self.win32clipboard, "GetClipboardOwner", None)
        if owner_fn is None:
            parts.append("owner=na")
        else:
            try:
                owner_kind, owner_raw = self._classify_owner_hwnd(owner_fn())
                parts.append(f"owner={owner_kind}({owner_raw})")
            except Exception:
                parts.append("owner=err")
        parts.append(f"formats={self._collect_clipboard_formats_diag()}")
        return " ".join(parts)

    def get_content(self) -> Tuple[str, Any]:
        self._last_read_failed = False
        if not self._open_clipboard():
            self._last_read_failed = True
            return ("empty", None)

        hdrop_failed = False
        try:
            # 파일/폴더 확인 (CF_HDROP)
            CF_HDROP = 15
            if self.win32clipboard.IsClipboardFormatAvailable(CF_HDROP):
                try:
                    data = self.win32clipboard.GetClipboardData(CF_HDROP)
                    if data:
                        files = list(data)
                        if files:
                            _note_files_detected(self, files)
                            return ("files", files)
                except Exception as e:
                    hdrop_failed = True
                    diag = self._format_clipboard_diag(e)
                    logger.error(f"파일 클립보드 읽기 오류 [{diag}]: {e}", exc_info=True)
            _forget_files_detected(self)

            # 텍스트 확인
            if self.win32clipboard.IsClipboardFormatAvailable(
                self.win32con.CF_UNICODETEXT
            ):
                data = self.win32clipboard.GetClipboardData(
                    self.win32con.CF_UNICODETEXT
                )
                return ("text", data)

            # 이미지 확인 (DIB 형식)
            if self.win32clipboard.IsClipboardFormatAvailable(self.win32con.CF_DIB):
                data = self.win32clipboard.GetClipboardData(self.win32con.CF_DIB)
                image = self._dib_to_image(data)
                if image:
                    return ("image", _image_to_png_bytes(image))

            self._last_read_failed = hdrop_failed
            return ("empty", None)

        except Exception as e:
            self._last_read_failed = True
            diag = self._format_clipboard_diag(e)
            logger.error(f"클립보드 읽기 오류 [{diag}]: {e}", exc_info=True)
            return ("empty", None)
        finally:
            self._close_clipboard()

    def set_content(self, content_type: str, data: Any) -> bool:
        if not self._open_clipboard():
            return False

        try:
            self.win32clipboard.EmptyClipboard()

            if content_type == "text":
                # SetClipboardData(CF_UNICODETEXT, str) 금지 — pywin32 ≤312 는 인자를 먼저
                # 핸들로 해석해 숫자로만 된 텍스트('18621312165' 등)를 가짜 HGLOBAL 로 넘긴다
                # → 오류 또는 힙 손상(0xc0000374)으로 조용히 사망(pywin32 #2132, 수정 #2819 은
                # 2026-10-30 병합·미배포). a5000 06~10월 5회 사망의 원인 후보
                # (win-text-receive-heap-crash). SetClipboardText 는 항상 새 버퍼를 할당한다.
                self.win32clipboard.SetClipboardText(
                    data, self.win32con.CF_UNICODETEXT
                )
                # v2.2 R1 privacy: INFO 로그에선 길이만, content 는 DEBUG 만
                logger.info(f"텍스트 클립보드 설정: {len(data)}자")

            elif content_type == "image":
                image_data = base64.b64decode(data)
                bmp_data = png_to_dib_bytes(image_data)

                self.win32clipboard.SetClipboardData(self.win32con.CF_DIB, bmp_data)
                logger.info("이미지 클립보드 설정 완료")

            elif content_type == "files":
                self._set_files_to_clipboard(data)

            return True

        except Exception as e:
            logger.error(f"클립보드 설정 오류: {e}")
            return False
        finally:
            self._close_clipboard()

    def _set_files_to_clipboard(self, file_paths: List[str]) -> bool:
        """파일/폴더 목록을 클립보드에 설정 (CF_HDROP)"""
        try:
            import struct

            CF_HDROP = 15

            # DROPFILES 구조체 생성
            # DROPFILES 구조: 20바이트 헤더 + 파일 경로들 (널 종료, 더블 널로 끝)
            files_str = "\0".join(file_paths) + "\0\0"
            files_bytes = files_str.encode("utf-16-le")

            # DROPFILES 헤더 (20바이트)
            # pFiles: 파일 목록 시작 오프셋 (20)
            # pt.x, pt.y: 드롭 위치 (0, 0)
            # fNC: 비클라이언트 영역 여부 (0)
            # fWide: 유니코드 여부 (1)
            header = struct.pack("<IIIii", 20, 0, 0, 0, 1)

            dropfiles = header + files_bytes

            self.win32clipboard.SetClipboardData(CF_HDROP, dropfiles)
            logger.info(f"파일/폴더 클립보드 설정: {len(file_paths)}개 항목")
            return True

        except Exception as e:
            logger.error(f"파일 클립보드 설정 오류: {e}")
            return False

    def get_sequence_number(self) -> Optional[int]:
        """Windows 클립보드 시퀀스 번호를 반환 (OpenClipboard 불필요)."""
        fn = getattr(self.win32clipboard, "GetClipboardSequenceNumber", None)
        if fn is None:
            return None
        try:
            seq = int(fn())
            return seq if seq > 0 else None
        except Exception:
            return None

    def _dib_to_image(self, dib_data: bytes) -> Optional[Image.Image]:
        """DIB(Device Independent Bitmap) 데이터를 PIL Image로 변환"""
        try:
            bmp_header = (
                b"BM"
                + (len(dib_data) + 14).to_bytes(4, "little")
                + b"\x00\x00\x00\x00"
                + b"\x36\x00\x00\x00"
            )
            bmp_data = bmp_header + dib_data
        except Exception as e:
            logger.error(f"DIB 변환 오류: {e}")
            return None
        return _decode_image_once(self, bmp_data, label="DIB 변환 오류")


# ---------------------------------------------------------------------------
# macOS 클립보드 핸들러
# ---------------------------------------------------------------------------

def _clean_env():
    """macOS 번들 환경용 subprocess env.

    - MallocStackLogging 경고 억제
    - LANG/LC_CTYPE 주입: LaunchServices 는 GUI .app 에 locale 을 주입하지 않아
      pbcopy 가 'C' locale 로 떨어지면 한글 UTF-8 바이트를 전부 버린다
      (utf8 타입에 빈 문자열만 등록되어 Linux→Mac 붙여넣기 실패).
    """
    env = os.environ.copy()
    env.pop("MallocStackLogging", None)
    env.pop("MallocStackLoggingNoCompact", None)
    env.setdefault("LANG", "en_US.UTF-8")
    env.setdefault("LC_CTYPE", "UTF-8")
    return env


def _write_via_subprocess(cmd: List[str], payload: bytes, env=None,
                           timeout: float = 5.0) -> bool:
    """C7: 클립보드 쓰기 subprocess 공통 실행 — returncode 확인 + timeout 가드.

    과거엔 pbcopy/wl-copy/xclip/xsel/uri-list 쓰기 경로가 모두
    `process.communicate()` 결과와 무관하게 무조건 True 를 반환해, 문서화된
    폴백 체인(wl-copy→xclip/xsel→Klipper)이 실제로는 절대 타지 않는 죽은
    코드였다. 이 헬퍼가 실패(비정상 종료/타임아웃)를 정확히 알려야 호출부가
    다음 폴백으로 넘어갈 수 있다.

    Returns:
        bool: 프로세스가 정상 종료(returncode == 0)했으면 True.
    """
    process = subprocess.Popen(cmd, stdin=subprocess.PIPE, env=env)
    try:
        process.communicate(payload, timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate()
        logger.warning(f"{cmd[0]} 쓰기 타임아웃")
        return False
    if process.returncode != 0:
        logger.warning(f"{cmd[0]} 쓰기 실패 (returncode={process.returncode})")
        return False
    return True


class MacClipboard:
    """macOS 클립보드 핸들러 (pbcopy/pbpaste 및 PyObjC 사용)"""

    def get_files(self) -> Optional[List[str]]:
        """
        macOS 클립보드에서 파일/폴더 경로 목록을 반환합니다.
        NSPasteboard의 filenames 타입을 사용합니다.
        """
        try:
            from AppKit import NSPasteboard, NSFilenamesPboardType

            pasteboard = NSPasteboard.generalPasteboard()
            file_urls = pasteboard.propertyListForType_(NSFilenamesPboardType)
            if file_urls:
                # 파일과 폴더 경로 모두 포함됨
                return list(file_urls)
        except ImportError:
            # PyObjC가 없으면 osascript로 대체
            try:
                script = """
                    try
                        set theFiles to the clipboard as «class furl»
                        return POSIX path of theFiles
                    on error
                        return ""
                    end try
                """
                result = subprocess.run(
                    ["osascript", "-e", script],
                    capture_output=True, text=True, timeout=3, env=_clean_env()
                )
                if result.returncode == 0 and result.stdout.strip():
                    path = result.stdout.strip()
                    if path:
                        return [path]
            except subprocess.TimeoutExpired as e:
                logger.warning(f"macOS 파일 목록 조회 타임아웃: {e}")
            except Exception as e:
                logger.error(f"macOS 파일 목록 가져오기 오류: {e}")
        except Exception as e:
            logger.error(f"macOS 파일 목록 가져오기 오류: {e}")

        return None

    def get_content(self) -> Tuple[str, Any]:
        try:
            # 파일/폴더 확인 먼저
            files = self.get_files()
            if files:
                _note_files_detected(self, files)
                return ("files", files)
            _forget_files_detected(self)

            # 이미지 확인 (PyObjC 사용)
            image = self._get_image_from_clipboard()
            if image:
                return ("image", _image_to_png_bytes(image))

            # 텍스트 확인 (pbpaste 사용) — 바이트로 읽고 인코딩 자동 탐지
            # RDP 세션이 CP949/CP1252/UTF-16 을 주입하는 경우 대비
            result = subprocess.run(
                ["pbpaste"], capture_output=True, timeout=3, env=_clean_env()
            )
            if result.returncode == 0 and result.stdout:
                return ("text", _decode_clipboard_bytes(result.stdout))

            return ("empty", None)

        except subprocess.TimeoutExpired as e:
            logger.warning(f"pbpaste 타임아웃: {e}")
            return ("empty", None)
        except Exception as e:
            logger.error(f"클립보드 읽기 오류: {e}")
            return ("empty", None)

    def set_content(self, content_type: str, data: Any) -> bool:
        try:
            if content_type == "text":
                if not _write_via_subprocess(["pbcopy"], data.encode("utf-8"), env=_clean_env()):
                    return False
                # v2.2 R1 privacy: INFO 로그에선 길이만, content 는 DEBUG 만
                logger.info(f"텍스트 클립보드 설정: {len(data)}자")
                return True

            elif content_type == "image":
                return self._set_image_to_clipboard(data)

            elif content_type == "files":
                return self._set_files_to_clipboard(data)

        except Exception as e:
            logger.error(f"클립보드 설정 오류: {e}")
            return False

        return False

    def _set_files_to_clipboard(self, file_paths: List[str]) -> bool:
        """macOS 클립보드에 파일 경로 설정 (NSPasteboard)"""
        try:
            from AppKit import NSPasteboard, NSFilenamesPboardType
            pasteboard = NSPasteboard.generalPasteboard()
            pasteboard.clearContents()
            pasteboard.setPropertyList_forType_(file_paths, NSFilenamesPboardType)
            logger.info(f"파일 클립보드 설정: {len(file_paths)}개 항목")
            return True
        except ImportError:
            # PyObjC 없으면 osascript 폴백 — 단일 파일만 지원
            try:
                if file_paths:
                    safe_path = file_paths[0].replace('\\', '\\\\').replace('"', '\\"')
                    script = f'set the clipboard to (POSIX file "{safe_path}")'
                    subprocess.run(["osascript", "-e", script], check=True, timeout=5, env=_clean_env())
                    logger.info("파일 클립보드 설정 (osascript, 단일 파일)")
                    return True
            except subprocess.TimeoutExpired as e:
                logger.warning(f"osascript 파일 설정 타임아웃: {e}")
            except Exception as e:
                logger.error(f"osascript 파일 설정 오류: {e}")
        except Exception as e:
            logger.error(f"파일 클립보드 설정 오류: {e}")
        return False

    def _get_image_from_clipboard(self) -> Optional[Image.Image]:
        """macOS 클립보드에서 이미지 가져오기"""
        try:
            from AppKit import NSPasteboard, NSPasteboardTypePNG, NSPasteboardTypeTIFF

            pasteboard = NSPasteboard.generalPasteboard()

            # PNG 먼저 시도
            png_data = pasteboard.dataForType_(NSPasteboardTypePNG)
            if png_data:
                return _decode_image_once(self, png_data.bytes())

            # TIFF 시도
            tiff_data = pasteboard.dataForType_(NSPasteboardTypeTIFF)
            if tiff_data:
                return _decode_image_once(self, tiff_data.bytes())

        except ImportError:
            # PyObjC가 없으면 osascript 사용
            temp_path = None
            try:
                import tempfile

                with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
                    temp_path = f.name

                script = f"""
                    set theFile to POSIX file "{temp_path}"
                    try
                        set imgData to the clipboard as «class PNGf»
                        set fileRef to open for access theFile with write permission
                        write imgData to fileRef
                        close access fileRef
                        return "success"
                    on error
                        return "no image"
                    end try
                """

                result = subprocess.run(
                    ["osascript", "-e", script],
                    capture_output=True, text=True, timeout=3, env=_clean_env()
                )

                if result.stdout.strip() == "success" and os.path.exists(temp_path):
                    with open(temp_path, "rb") as f:
                        raw = f.read()
                    return _decode_image_once(self, raw, label="osascript 이미지 가져오기 오류")

            except subprocess.TimeoutExpired as e:
                logger.warning(f"osascript 이미지 가져오기 타임아웃: {e}")
            except Exception as e:
                logger.error(f"osascript 이미지 가져오기 오류: {e}")
            finally:
                if temp_path and os.path.exists(temp_path):
                    try:
                        os.unlink(temp_path)
                    except OSError:
                        pass

        except Exception as e:
            logger.error(f"이미지 가져오기 오류: {e}")

        return None

    def get_sequence_number(self) -> Optional[int]:
        """macOS NSPasteboard changeCount 를 반환."""
        try:
            from AppKit import NSPasteboard
            return int(NSPasteboard.generalPasteboard().changeCount())
        except Exception:
            return None

    def _set_image_to_clipboard(self, data: str) -> bool:
        """macOS 클립보드에 이미지 설정"""
        try:
            from AppKit import NSPasteboard, NSPasteboardTypePNG, NSData

            image_bytes = base64.b64decode(data)
            ns_data = NSData.dataWithBytes_length_(image_bytes, len(image_bytes))

            pasteboard = NSPasteboard.generalPasteboard()
            pasteboard.clearContents()
            pasteboard.setData_forType_(ns_data, NSPasteboardTypePNG)

            logger.info("이미지 클립보드 설정 완료")
            return True

        except ImportError:
            # PyObjC가 없으면 osascript 사용
            temp_path = None
            try:
                import tempfile

                image_bytes = base64.b64decode(data)
                image = Image.open(io.BytesIO(image_bytes))

                with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
                    f.write(_image_to_png_bytes(image))
                    temp_path = f.name

                script = f"""
                    set theFile to POSIX file "{temp_path}"
                    set theImage to read theFile as «class PNGf»
                    set the clipboard to theImage
                """

                subprocess.run(
                    ["osascript", "-e", script], check=True, timeout=5, env=_clean_env()
                )

                logger.info("이미지 클립보드 설정 완료 (osascript)")
                return True

            except subprocess.TimeoutExpired as e:
                logger.warning(f"osascript 이미지 설정 타임아웃: {e}")
                return False
            except Exception as e:
                logger.error(f"osascript 이미지 설정 오류: {e}")
                return False
            finally:
                if temp_path and os.path.exists(temp_path):
                    try:
                        os.unlink(temp_path)
                    except OSError:
                        pass

        except Exception as e:
            logger.error(f"이미지 설정 오류: {e}")
            return False


# ---------------------------------------------------------------------------
# Linux 클립보드 핸들러
# ---------------------------------------------------------------------------

class LinuxClipboard:
    """
    Linux 클립보드 핸들러

    변경 감지 전략 (우선순위):
    1. KDE Klipper D-Bus 시그널 (subprocess 0건, 이벤트 기반)
    2. wl-paste --watch (Wayland, 장기 실행 프로세스 1개, 이벤트 기반)
    3. 폴링 (X11 폴백, 주기적 subprocess 호출)

    wl-paste --watch 모드에서는 변경이 감지될 때만 콘텐츠를 읽으므로
    subprocess 호출이 최소화되고 커서 깜빡임/IME 간섭이 없다.
    """

    def __init__(self):
        self.session_type = os.environ.get("XDG_SESSION_TYPE", "").lower()
        self.is_wayland = self.session_type == "wayland"
        self.tool: Optional[str] = None

        # Klipper D-Bus 사용 가능 여부 (KDE Plasma)
        self._klipper_iface = None
        self._klipper_change_detected = False
        self._klipper_cached_content: Tuple[str, Any] = ("empty", None)
        self._glib_ctx = None  # GLib MainContext (시그널 수동 처리용)

        # wl-paste --watch 프로세스
        self._watch_proc: Optional[subprocess.Popen] = None
        self._watch_change_detected = False
        self._watch_cached_content: Tuple[str, Any] = ("empty", None)
        self._watch_thread: Optional[Any] = None
        self._change_seq: int = 0

        # Klipper D-Bus 초기화 시도 (KDE Plasma Wayland)
        if self.is_wayland:
            self._init_klipper_dbus()

        # Klipper가 안 되면 CLI 도구 탐색
        if not self._klipper_iface:
            self._init_cli_tools()

        # wl-paste를 찾았으면 wl-copy도 있다고 가정
        self._use_wl = self.tool == "wl-paste"

        # Klipper D-Bus가 없는 Wayland 환경에서 wl-paste --watch 시작
        if not self._klipper_iface and self._use_wl:
            self._start_watch()

        logger.info(
            f"Linux 클립보드 초기화: 세션={self.session_type or 'unknown'}, "
            f"도구={'klipper-dbus' if self._klipper_iface else ('wl-paste-watch' if self._watch_proc else self.tool)}, "
            f"wayland모드={self._use_wl}"
        )

    def _init_klipper_dbus(self):
        """KDE Klipper D-Bus 연결 + 시그널 구독 (GLib MainLoop 없음)

        별도 GLib MainLoop 스레드를 만들면 pystray의 Gtk 루프와 충돌하여
        CPU 스핀(199%)과 메모리 손상이 발생한다.
        대신 MainContext.iteration(False)으로 폴링 시점에 시그널을 수동 처리한다.
        트레이 모드에서는 pystray의 Gtk 루프가 시그널을 자동 처리해준다.
        """
        try:
            import dbus
            from dbus.mainloop.glib import DBusGMainLoop
            from gi.repository import GLib

            DBusGMainLoop(set_as_default=True)
            bus = dbus.SessionBus()
            try:
                klipper = bus.get_object(
                    "org.kde.klipper", "/klipper", follow_name_owner_changes=True
                )
            except TypeError:
                klipper = bus.get_object("org.kde.klipper", "/klipper")
            self._klipper_iface = dbus.Interface(
                klipper, "org.kde.klipper.klipper"
            )

            # 연결 테스트
            self._klipper_iface.getClipboardContents()

            # 변경 시그널 구독
            bus.add_signal_receiver(
                self._on_klipper_changed,
                signal_name="clipboardHistoryUpdated",
                dbus_interface="org.kde.klipper.klipper",
            )

            # GLib MainContext 참조 저장 (수동 iteration용)
            self._glib_ctx = GLib.MainContext.default()

            # 첫 읽기는 수행
            self._klipper_change_detected = True

            # wl-copy/wl-paste도 이미지/파일 전송용으로 확인
            import shutil
            if shutil.which("wl-paste"):
                self.tool = "wl-paste"
            else:
                self.tool = None

            logger.info("Klipper D-Bus 연결 성공 (시그널 + 수동 iteration 모드)")

        except Exception as e:
            logger.info(f"Klipper D-Bus 사용 불가 ({e}), CLI 도구로 전환")
            self._klipper_iface = None

    def _on_klipper_changed(self):
        """Klipper 클립보드 변경 D-Bus 시그널 핸들러"""
        self._change_seq += 1
        self._klipper_change_detected = True

    def get_sequence_number(self) -> Optional[int]:
        """이벤트 기반 백엔드(klipper-dbus/wl-paste-watch)의 변경 카운터."""
        if self._klipper_iface:
            # --no-tray 모드에서도 seq 비교 전에 D-Bus 시그널을 드레인해 _change_seq 갱신 보장
            self._drain_dbus_signals()
            return self._change_seq
        if self._watch_proc:
            return self._change_seq
        return None

    def _drain_dbus_signals(self):
        """대기 중인 D-Bus 시그널을 처리한다 (non-blocking)."""
        if self._glib_ctx:
            # 대기 중인 이벤트를 모두 처리 (최대 10회로 제한)
            for _ in range(10):
                if not self._glib_ctx.iteration(False):
                    break

    def _init_cli_tools(self):
        """xclip/xsel/wl-paste CLI 도구 탐색"""
        if self.is_wayland:
            search_order = ["wl-paste", "xclip", "xsel"]
        else:
            search_order = ["xclip", "xsel"]

        for tool in search_order:
            try:
                subprocess.run(
                    [tool, "--version"], capture_output=True, timeout=5
                )
                self.tool = tool
                break
            except FileNotFoundError:
                continue
            except Exception:
                import shutil
                if shutil.which(tool):
                    self.tool = tool
                    break
                continue

        if not self.tool and not self._klipper_iface:
            import shutil
            pkg = "wl-clipboard" if self.is_wayland else "xclip"
            if shutil.which("pacman"):
                install_cmd = f"sudo pacman -S {pkg}"
            elif shutil.which("apt"):
                install_cmd = f"sudo apt install {pkg}"
            elif shutil.which("dnf"):
                install_cmd = f"sudo dnf install {pkg}"
            else:
                install_cmd = f"패키지 매니저로 {pkg}을 설치하세요"

            raise SystemExit(
                f"\n[오류] 클립보드 도구가 없습니다.\n"
                f"  세션 타입: {self.session_type or '알 수 없음'}\n"
                f"  설치 명령어: {install_cmd}\n"
            )

    def _start_watch(self):
        """wl-paste --watch 프로세스를 시작하여 클립보드 변경을 이벤트로 감지한다.

        --watch 모드는 클립보드가 변경될 때마다 지정한 명령을 실행한다.
        여기서는 'cat'을 실행하여 stdout으로 변경 알림을 받는다.
        변경이 감지되면 _watch_change_detected 플래그를 설정하고,
        get_content()에서 실제 콘텐츠를 읽는다.
        """
        import threading

        try:
            # --watch는 변경 시마다 명령을 실행. 'echo'로 변경 알림만 받음
            self._watch_proc = subprocess.Popen(
                ["wl-paste", "--watch", "echo", "CHANGED"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
            )

            proc = self._watch_proc

            def _reader():
                """stdout을 읽으며 변경 이벤트를 감지하는 백그라운드 스레드"""
                try:
                    while self._watch_proc is proc and proc.poll() is None:
                        line = proc.stdout.readline()
                        if line:
                            self._change_seq += 1
                            self._watch_change_detected = True
                        else:
                            # stdout EOF — 프로세스 종료됨
                            break
                except Exception:
                    pass
                finally:
                    if self._watch_proc is proc:
                        # 비정상 종료 시 _watch_proc 을 비워 get_content() 가 직접 폴링으로 폴백하게 한다
                        self._watch_proc = None
                        logger.warning(
                            "wl-paste --watch 프로세스 종료 감지 — 직접 폴링 모드로 전환"
                        )

            self._watch_thread = threading.Thread(target=_reader, daemon=True)
            self._watch_thread.start()
            # 첫 실행 시 현재 클립보드 읽기
            self._watch_change_detected = True
            logger.info("wl-paste --watch 프로세스 시작 (이벤트 기반 변경 감지)")

        except Exception as e:
            logger.warning(f"wl-paste --watch 시작 실패, 폴링 모드로 전환: {e}")
            self._watch_proc = None

    def cleanup(self):
        """리소스 정리"""
        proc = self._watch_proc
        self._watch_proc = None
        if proc:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    # ── 읽기 ──────────────────────────────────────────────────────────

    def get_files(self) -> Optional[List[str]]:
        """클립보드에서 파일/폴더 URI 목록을 반환한다."""
        try:
            if self.tool == "wl-paste":
                result = subprocess.run(
                    ["wl-paste", "-t", "text/uri-list"],
                    capture_output=True, text=True, timeout=5,
                )
            elif self.tool == "xclip":
                result = subprocess.run(
                    ["xclip", "-selection", "clipboard", "-t", "text/uri-list", "-o"],
                    capture_output=True, text=True, timeout=5,
                )
            else:
                return None

            if result.returncode == 0 and result.stdout.strip():
                import urllib.parse
                paths = []
                for line in result.stdout.strip().splitlines():
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    if line.startswith("file://"):
                        path = urllib.parse.unquote(
                            urllib.parse.urlparse(line).path
                        )
                        paths.append(path)
                if paths:
                    return paths
        except Exception as e:
            logger.error(f"파일 목록 가져오기 오류: {e}")
        return None

    def _get_image_from_clipboard(self) -> Optional[Image.Image]:
        """클립보드에서 이미지 가져오기"""
        try:
            if self.tool == "wl-paste":
                result = subprocess.run(
                    ["wl-paste", "-t", "image/png"],
                    capture_output=True, timeout=5,
                )
            elif self.tool == "xclip":
                result = subprocess.run(
                    ["xclip", "-selection", "clipboard", "-t", "image/png", "-o"],
                    capture_output=True, timeout=5,
                )
            else:
                return None
            if result.returncode == 0 and result.stdout:
                return _decode_image_once(self, result.stdout)
        except Exception as e:
            logger.error(f"이미지 가져오기 오류: {e}")
        return None

    def _xclip_targets(self) -> Optional[set]:
        """M2: xclip 이 현재 제공 가능한 TARGETS(mime type) 목록을 한 번만 조회.

        X11 폴백 폴링(watch 없음)은 유휴 상태에서도 매 폴링(기본 0.5초)마다
        files→image→text 순서로 최대 3개 subprocess 를 시도했다. 대부분의 폴링은
        "변화 없음"이라 이 중 최소 2개는 항상 헛수고(대상이 없어 빈 결과만 받음)
        였다.

        트레이드오프(리뷰에서 지적됨, 의도된 설계): TARGETS 조회는 항상
        subprocess 1개를 추가로 쓰므로, "파일이 클립보드에 계속 남아있는"
        이 앱의 핵심 시나리오는 오히려 1→2 로 늘어난다. 대신 "텍스트 복사/
        유휴"(일반 클립보드 동기화에서 압도적으로 흔한 케이스) 는 3→2 로
        줄어든다. 즉 모든 경우에 더 나은 건 아니고, 실사용 분포(텍스트 >
        파일 > 이미지 가정)에서 평균적으로 더 낫다는 판단 — 파일 전송이
        압도적으로 잦은 환경이라면 이 트레이드오프가 역전될 수 있다.

        리뷰 발견: 조회 자체가 실패(timeout/예외/비정상 종료)했을 때 빈 set()
        을 반환하면, 호출부가 "정말로 아무 타입도 없음"과 구분을 못 해 실제로
        파일/이미지가 있는데도 두 읽기를 모두 건너뛰고 조용히 놓쳤다(다음
        폴링에 자연 회복되지만, 그 사이 복사가 유실됨). 조회 실패는 None 으로
        구분해, 호출부가 "모르겠으니 둘 다 시도"로 안전하게 폴백하게 한다.

        Returns:
            Optional[set]: 정상 조회된 타겟 집합(비어있을 수 있음 — 진짜 없음),
                또는 조회 자체가 실패했으면 None(불확실 — 폴백 트리거).
        """
        try:
            result = subprocess.run(
                ["xclip", "-selection", "clipboard", "-t", "TARGETS", "-o"],
                capture_output=True, text=True, timeout=5,
            )
            if result.returncode == 0:
                return {line.strip() for line in result.stdout.splitlines() if line.strip()}
            logger.debug(f"TARGETS 조회 rc={result.returncode} — 순차 시도로 폴백")
            return None
        except Exception as e:
            logger.debug(f"TARGETS 조회 실패 (기존 순차 시도로 폴백): {e}")
            return None

    def _read_content_via_cli(self) -> Tuple[str, Any]:
        """subprocess로 클립보드 내용을 읽는다 (이미지/파일 포함)."""
        try:
            if self.tool == "xclip":
                # M2: TARGETS 로 실제 있는 타입만 시도 — 없으면 해당 subprocess 생략.
                # 리뷰 발견: targets 가 None(조회 자체 실패)이면 "타입 없음"과
                # 혼동하지 않고 안전하게 기존 순차 시도(둘 다 True)로 폴백한다.
                targets = self._xclip_targets()
                if targets is None:
                    has_files = has_image = True
                else:
                    has_files = "text/uri-list" in targets
                    has_image = "image/png" in targets
            else:
                # wl-paste(대개 --watch 이벤트 기반)/xsel(get_files/이미지 자체가
                # 이미 tool 불일치로 subprocess 없이 None) 은 기존 순차 시도 유지 —
                # 변경 시 회귀 위험 대비 최소 범위로 유지.
                has_files = has_image = True

            files = self.get_files() if has_files else None
            if files:
                return ("files", files)

            image = self._get_image_from_clipboard() if has_image else None
            if image:
                return ("image", _image_to_png_bytes(image))

            # 바이트로 읽고 인코딩 자동 탐지 — RDP/Windows 원격 주입 대비
            if self.tool == "wl-paste":
                result = subprocess.run(
                    ["wl-paste", "--no-newline"],
                    capture_output=True, timeout=5,
                )
            elif self.tool == "xclip":
                result = subprocess.run(
                    ["xclip", "-selection", "clipboard", "-o"],
                    capture_output=True, timeout=5,
                )
            elif self.tool == "xsel":
                result = subprocess.run(
                    ["xsel", "--clipboard", "--output"],
                    capture_output=True, timeout=5,
                )
            else:
                return ("empty", None)

            if result.returncode == 0 and result.stdout:
                return ("text", _decode_clipboard_bytes(result.stdout))
            return ("empty", None)
        except Exception as e:
            logger.error(f"클립보드 읽기 오류: {e}")
            return ("empty", None)

    def get_content(self) -> Tuple[str, Any]:
        """
        클립보드 내용을 반환한다.

        Klipper D-Bus 모드: 시그널이 올 때만 읽기. 평상시 호출 0건.
        wl-paste --watch 모드: 변경 이벤트가 올 때만 읽기. 평상시 호출 0건.
        폴링 모드 (X11): 매번 subprocess로 읽기.
        """
        if self._klipper_iface:
            # 대기 중인 D-Bus 시그널 처리 (--no-tray 모드에서 필수)
            self._drain_dbus_signals()

            # D-Bus 모드: 변경 시그널이 올 때만 실제 읽기
            if not self._klipper_change_detected:
                return self._klipper_cached_content

            self._klipper_change_detected = False
            try:
                # 텍스트는 D-Bus로 직접 (subprocess 0건)
                text = str(self._klipper_iface.getClipboardContents())

                # 이미지/파일은 wl-paste로 (변경 시에만)
                if self.tool:
                    files = self.get_files()
                    if files:
                        self._klipper_cached_content = ("files", files)
                        return self._klipper_cached_content

                    image = self._get_image_from_clipboard()
                    if image:
                        self._klipper_cached_content = ("image", _image_to_png_bytes(image))
                        return self._klipper_cached_content

                if text:
                    self._klipper_cached_content = ("text", text)
                else:
                    self._klipper_cached_content = ("empty", None)

            except Exception as e:
                logger.error(f"Klipper D-Bus 읽기 오류: {e}")

            return self._klipper_cached_content

        elif self._watch_proc:
            # wl-paste --watch 모드: 변경 이벤트가 올 때만 실제 읽기
            if not self._watch_change_detected:
                return self._watch_cached_content

            self._watch_change_detected = False
            self._watch_cached_content = self._read_content_via_cli()
            return self._watch_cached_content

        else:
            # 폴링 모드 (X11 또는 --watch 미지원)
            return self._read_content_via_cli()

    # ── 쓰기 ──────────────────────────────────────────────────────────

    def _sync_text_cache(self, text: str) -> None:
        """텍스트 쓰기 직후 이벤트 기반 캐시를 새 값으로 맞춰 지연 에코를 막는다."""
        if self._klipper_iface:
            self._klipper_cached_content = ("text", text)
            self._klipper_change_detected = False
        if self._watch_proc:
            self._watch_cached_content = ("text", text)
            self._watch_change_detected = False

    def set_content(self, content_type: str, data: Any) -> bool:
        try:
            if content_type == "text":
                # Wayland/Plasma 에서 Klipper D-Bus setClipboardContents 는
                # Klipper 히스토리에는 들어가지만 실제 active 클립보드에는 반영
                # 안 되는 알려진 동작. 따라서 **wl-copy 를 1순위 쓰기 경로로**
                # 사용하고 Klipper D-Bus 는 최후 폴백으로만 유지.
                import shutil as _sh

                # 1순위: wl-copy (Wayland 표준)
                # privacy: 로그엔 길이·종류만 — 본문(앞부분 미리보기 포함)은 어느 레벨에도 쓰지 않는다
                if _sh.which("wl-copy"):
                    if _write_via_subprocess(["wl-copy"], data.encode("utf-8")):
                        self._sync_text_cache(data)
                        logger.info(f"텍스트 클립보드 설정 (wl-copy): {len(data)}자")
                        return True
                    logger.warning("wl-copy 실패, 다음 도구 시도")

                # 2순위: X11 tools
                if self.tool == "xclip":
                    cmd = ["xclip", "-selection", "clipboard"]
                elif self.tool == "xsel":
                    cmd = ["xsel", "--clipboard", "--input"]
                else:
                    cmd = None

                if cmd is not None:
                    if _write_via_subprocess(cmd, data.encode("utf-8")):
                        self._sync_text_cache(data)
                        logger.info(f"텍스트 클립보드 설정 ({cmd[0]}): {len(data)}자")
                        return True
                    logger.warning(f"{cmd[0]} 실패, Klipper D-Bus 폴백 시도")

                # 최후 폴백: Klipper D-Bus (히스토리에만 들어갈 수 있음)
                if self._klipper_iface:
                    self._klipper_iface.setClipboardContents(data)
                    self._sync_text_cache(data)
                    logger.info("텍스트 클립보드 설정 (Klipper D-Bus 폴백)")
                    return True

                return False

            elif content_type == "image":
                return self._set_image_to_clipboard(data)

            elif content_type == "files":
                return self._set_files_to_clipboard(data)

        except Exception as e:
            logger.error(f"클립보드 설정 오류: {e}")
            return False
        return False

    def _set_files_to_clipboard(self, file_paths: List[str]) -> bool:
        """클립보드에 파일 경로를 text/uri-list로 설정"""
        try:
            import urllib.parse
            uri_list = "\n".join(
                "file://" + urllib.parse.quote(p, safe="/:")
                for p in file_paths
            ) + "\n"

            if self.tool == "wl-paste" or self._use_wl:
                cmd = ["wl-copy", "-t", "text/uri-list"]
            elif self.tool == "xclip":
                cmd = ["xclip", "-selection", "clipboard", "-t", "text/uri-list"]
            else:
                return False

            if not _write_via_subprocess(cmd, uri_list.encode("utf-8")):
                return False
            logger.info(f"파일 클립보드 설정: {len(file_paths)}개 항목")
            return True
        except Exception as e:
            logger.error(f"파일 클립보드 설정 오류: {e}")
            return False

    def _set_image_to_clipboard(self, data: str) -> bool:
        """클립보드에 이미지 설정"""
        try:
            image_bytes = base64.b64decode(data)
            if self.tool == "wl-paste":
                cmd = ["wl-copy", "-t", "image/png"]
            elif self.tool == "xclip":
                cmd = ["xclip", "-selection", "clipboard", "-t", "image/png"]
            else:
                return False

            if not _write_via_subprocess(cmd, image_bytes):
                return False
            logger.info("이미지 클립보드 설정 완료")
            return True
        except Exception as e:
            logger.error(f"이미지 설정 오류: {e}")
        return False
