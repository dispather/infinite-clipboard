"""
core/lazy_wayland.py — Wayland lazy clipboard 백엔드 (ext-data-control-v1 data source).

`core.lazy_clipboard.LazyClipboardProvider` 의 Wayland 구현. spikes/lazy-clipboard/
wayland_spike.py 의 검증된 메커니즘(ext_data_control_manager_v1 으로 selection 소유 +
paste 시 컴포지터가 data source 의 `send(mime, fd)` 호출 → 그 안에서 lazy fetch 한
바이트를 fd 로 write)을 프로덕션화한다. `lazy_x11.py` 와 동형 인터페이스.

ext-data-control-v1 은 클립보드 매니저용 프로토콜이라 일반 wl_data_device 와 달리
입력 focus serial 이 필요 없다 — 백그라운드(트레이) 프로세스가 selection 을 소유할 수
있는 lazy clipboard 의 전제다. wl_data_device 였다면 키보드/포인터 focus 가 없는 우리
프로세스는 set_selection 이 거부됐을 것.

스파이크 대비 추가: 실제 파일 매니저 paste 가 요구하는 타깃을 서빙한다.
  - 이미지(kind=image): `image/png` ← FetchedContent.data (PNG 바이트)
  - 파일(kind=file):    `text/uri-list` + `x-special/gnome-copied-files`
                        ← FetchedContent.paths 의 file:// URI

── 스레딩 (pywayland Display 는 thread-safe 아님) ──────────────────────
**모든 Display I/O 는 단일 이벤트 스레드(_loop)에서만** 수행한다 (X11 백엔드와 동일
원칙). register_offer 는 메인 스레드에서 호출되므로 직접 Display 를 만지지 않고 커맨드를
큐(_pending)에 넣고, 이벤트 스레드가 그것을 집어 data source 생성 + set_selection 한다
(결과는 Event 로 동기 반환).

── fetch 는 이벤트 스레드 밖에서 ───────────────────────────────────────
`send` 이벤트마다 작업 스레드(`_serve_send`)가 fetch_callback 을 부르고 fd 에 쓴다.
이벤트 스레드에서 기다리면 그동안 등록이 막히고, 등록을 기다리는 네트워크 수신 스레드가
fetch 청크를 못 읽어 교착한다(함정 #46). 같은 offer 를 여러 요청이 동시에 읽어도 fetch 는
1회다(`_fetch_lock` + 캐시). fetch 가 예외/타임아웃이면 빈 바이트를 내주고 → 붙여넣는 앱은
빈 결과 → main 이 받기 fallback 으로 우회.

규칙 #1: UI 무관. 규칙 #9: stop() 은 종료 race 를 silent 처리.
"""

import logging
import os
import select
import threading
from typing import Optional
from urllib.parse import quote

from core.lazy_clipboard import (
    LazyClipboardProvider, FetchedContent, FetchCallback,
    KIND_FILE, KIND_IMAGE, OwnerThreadCall, OwnerThreadBusy,
    log_fetch_exception,
)

# pywayland + vendored 바인딩 — 부재 시 ImportError → 팩토리가 잡아 None (fallback)
from pywayland.client import Display
from core._wayland_proto.wayland import WlSeat
from core._wayland_proto.ext_data_control_v1 import ExtDataControlManagerV1

logger = logging.getLogger(__name__)

# 서빙 MIME (X11 atom 과 달리 Wayland 는 문자열 그대로)
_MIME_PNG = "image/png"
_MIME_URILIST = "text/uri-list"
_MIME_GNOME = "x-special/gnome-copied-files"

# KDE 클립보드 매니저(Klipper) privacy 힌트. offer 에 포함하면 Klipper 는 이 mime 만 읽어
# 'secret' 인지 확인한 뒤 실제 데이터 mime(uri-list/png)은 **read 하지 않는다** → 매니저의
# 자동 peek 이 lazy fetch(=전송)를 트리거하지 않게 막는다. KeePassXC 가 쓰는 그 힌트.
# 실측: spikes/lazy-clipboard/klipper_hint_probe.py — control=데이터 read 2회 /
# --hint=0회(힌트 mime 만 read) 로 (B 효과) 확정 (2026-06-02, Plasma Wayland).
_MIME_KDE_PW_HINT = "x-kde-passwordManagerHint"
_KDE_PW_HINT_VALUE = b"secret"


def _path_to_uri(path: str) -> str:
    """절대경로 → file:// URI (공백/한글 등 percent-encoding)."""
    return "file://" + quote(os.path.abspath(path))


class WaylandLazyProvider(LazyClipboardProvider):
    """ext-data-control selection 을 소유하고 paste(send) 에 lazy 응답."""

    def __init__(self):
        # Display 연결 — WAYLAND_DISPLAY 미설정/연결 실패 시 예외 (팩토리가 잡음)
        self._dpy = Display()
        self._dpy.connect()

        self._lock = threading.Lock()
        self._offer: Optional[dict] = None
        self._fetch_cb: Optional[FetchCallback] = None
        self._cache: Optional[FetchedContent] = None
        self._fetch_lock = threading.Lock()  # 동시에 들어온 send 들의 fetch 직렬화
        # register_offer 커맨드 큐 (메인 → 이벤트 스레드): (offer, cb, done_event, result)
        self._pending = None
        self._source = None  # 현재 ext_data_control_source_v1 (이벤트 스레드 소유)

        # globals (이벤트 스레드가 바인딩)
        self._seat = None
        self._manager = None
        self._device = None
        self._bind_ok = False

        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # ── LazyClipboardProvider 인터페이스 ──────────────────────────────

    def is_supported(self, kind: str) -> bool:
        return kind in (KIND_FILE, KIND_IMAGE)

    def owns_clipboard(self) -> bool:
        # 활성 offer 가 있으면 우리가 selection 을 소유 중. 컴포지터의 cancelled
        # (다른 source 가 selection 을 가져감 = 로컬 복사)가 _offer 를 비우면 자동 False.
        with self._lock:
            return self._offer is not None

    def register_offer(self, offer: dict, fetch_callback: FetchCallback) -> bool:
        kind = offer.get("kind") if isinstance(offer, dict) else None
        if not self.is_supported(kind):
            return False
        call = OwnerThreadCall(lambda: self._do_register(offer, fetch_callback))
        with self._lock:
            self._pending = call
        self._ensure_thread()
        # 이벤트 스레드가 집지 못한 채 시간이 지나면 취소 — 취소된 등록은 나중에도 실행되지
        # 않는다(과거엔 늦게 실행돼 «받기 목록 + 뒤늦은 클립보드 가로채기» 이중 상태,
        # lazy-register-late-drain). 이미 실행 중이면 끝까지 기다려 실제 결과를 돌려준다.
        try:
            return bool(call.wait(timeout=2.0))
        except OwnerThreadBusy as e:
            logger.warning(f"Wayland lazy: 등록 대기 초과 — 받기 모드로: {e}")
            return False

    def clear(self) -> None:
        # 이벤트 스레드는 계속 돌되 offer=None 이면 send 를 빈 바이트로 응답.
        # (selection 소유는 유지 — paste 는 빈 결과를 즉시 받아 hang 하지 않음)
        with self._lock:
            self._offer = None
            self._fetch_cb = None
            self._cache = None

    def stop(self) -> None:
        self._stop.set()
        t = self._thread
        if t is not None:
            t.join(timeout=1.5)
        try:
            self._dpy.disconnect()
        except Exception:
            pass  # 규칙 #9: 종료 race silent

    # ── 이벤트 스레드 (유일한 Display 사용자) ──────────────────────────

    def _ensure_thread(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="wayland-lazy", daemon=True,
        )
        self._thread.start()

    def _bind_globals(self) -> None:
        """registry roundtrip 으로 wl_seat + ext_data_control_manager_v1 바인딩.

        manager 미광고(구버전/zwlr 전용 컴포지터)면 _bind_ok=False → register_offer
        가 False 반환 → main fallback (크래시 없음).
        """
        state = {"seat": None, "manager": None}
        registry = self._dpy.get_registry()

        def on_global(reg, name, iface, version):
            if iface == "wl_seat":
                state["seat"] = reg.bind(name, WlSeat, min(version, 1))
            elif iface == "ext_data_control_manager_v1":
                state["manager"] = reg.bind(name, ExtDataControlManagerV1, min(version, 1))

        registry.dispatcher["global"] = on_global
        self._dpy.roundtrip()
        self._seat = state["seat"]
        self._manager = state["manager"]
        self._bind_ok = self._seat is not None and self._manager is not None
        if self._bind_ok:
            self._device = self._manager.get_data_device(self._seat)
        else:
            logger.info(
                "Wayland lazy: ext_data_control_manager_v1 미광고 — fallback "
                "(manager=%s seat=%s)",
                self._manager is not None, self._seat is not None,
            )

    def _loop(self) -> None:
        try:
            self._bind_globals()
        except Exception as e:
            logger.warning(f"Wayland lazy: 바인딩 실패 — fallback: {e}")
            # 대기 중인 register_offer 가 타임아웃 없이 풀리도록 결과 False 로 응답
            self._fail_pending()
            return
        fd = self._dpy.get_fd()
        while not self._stop.is_set():
            try:
                self._drain_pending()
                self._dpy.flush()
                r, _, _ = select.select([fd], [], [], 0.05)
                if r:
                    self._dpy.dispatch(block=True)  # 데이터 준비됨 → 읽고 dispatch
            except Exception as e:
                if not self._stop.is_set():
                    logger.debug(f"Wayland lazy 이벤트 처리 무시: {e}")
                else:
                    return

    def _fail_pending(self) -> None:
        """바인딩 실패 시 대기 중 register_offer 커맨드를 ok=False 로 즉시 응답."""
        with self._lock:
            call = self._pending
            self._pending = None
        if call is not None:
            call.run()  # _bind_ok=False 라 _do_register 가 즉시 False

    def _drain_pending(self) -> None:
        """register_offer 커맨드를 이벤트 스레드에서 처리 (Display I/O 격리).

        새 data source 를 만들어 set_selection 한다. 직전 source 는 컴포지터가
        `cancelled` 로 회수 → `_on_cancelled` 가 destroy. supersede race 가드:
        set_selection/roundtrip **전에** self._source 를 새 source 로 교체해, 회수되는
        옛 source 의 cancelled 가 방금 등록한 offer 를 지우지 않게 한다.
        """
        with self._lock:
            call = self._pending
            self._pending = None
        if call is not None:
            call.run()  # 취소된 호출(대기자가 포기)은 건너뜀

    def _do_register(self, offer: dict, cb: FetchCallback) -> bool:
        """새 data source 생성 + set_selection (이벤트 스레드에서만)."""
        if not self._bind_ok:
            return False
        with self._lock:
            self._offer = offer
            self._fetch_cb = cb
            self._cache = None
        try:
            source = self._manager.create_data_source()
            source.dispatcher["send"] = self._on_send
            source.dispatcher["cancelled"] = self._on_cancelled
            for mime in self._mimes_for_kind(offer.get("kind")):
                source.offer(mime)
            # set_selection 전에 현재 source 교체 (cancelled race 가드)
            with self._lock:
                self._source = source
            self._device.set_selection(source)
            self._dpy.roundtrip()
            return True
        except Exception as e:
            logger.warning(f"Wayland lazy: selection 설정 실패: {e}")
            return False

    def _mimes_for_kind(self, kind: str) -> list:
        base = [_MIME_PNG] if kind == KIND_IMAGE else [_MIME_URILIST, _MIME_GNOME]
        # 항상 KDE privacy 힌트를 함께 offer — Klipper 자동 peek 이 데이터 mime 을 읽지
        # 않게 해 paste 전 전송을 차단 (file/image 공통, 메커니즘은 데이터 mime 무관).
        return base + [_MIME_KDE_PW_HINT]

    def _on_cancelled(self, source) -> None:
        # 다른 source 가 selection 을 가져감 (로컬 복사 / 새 offer 가 우리 옛 source 회수).
        # 현재 source 가 회수된 경우에만 offer 상태를 비운다 (새 offer 보호).
        with self._lock:
            if source is self._source:
                self._offer = None
                self._cache = None
                self._source = None
        try:
            source.destroy()
        except Exception:
            pass  # 규칙 #9

    def _cached_for(self, offer: dict) -> Optional[FetchedContent]:
        with self._lock:
            return self._cache if self._offer is offer else None

    def _serialized_for_mime(self, mime: str, offer: Optional[dict],
                             cb: Optional[FetchCallback]) -> Optional[bytes]:
        """요청 mime 에 맞는 바이트 생성 (fetch 1회 캐시). 미지원/실패 시 None."""
        if offer is None or cb is None:
            return None
        # KDE privacy 힌트는 fetch 없이 상수로 응답 — Klipper 가 이걸 읽고 데이터 mime 은
        # 건너뛰므로 lazy fetch(전송)가 트리거되지 않는다 (실측 (B), klipper_hint_probe.py).
        if mime == _MIME_KDE_PW_HINT:
            return _KDE_PW_HINT_VALUE
        kind = offer.get("kind")

        cache = self._cached_for(offer)
        if cache is None:
            # fetch 는 _lock 밖에서 (네트워크 — clear() 를 막지 않도록)
            with self._fetch_lock:
                with self._lock:
                    if self._offer is not offer:
                        return None  # 기다리는 사이 대체·해제됨 — 옛 offer 를 받으러 가지 않는다
                    cache = self._cache  # 앞선 send 가 방금 받아 뒀으면 재사용
                if cache is None:
                    try:
                        cache = cb(offer.get("offer_id"))
                    except Exception as e:
                        log_fetch_exception(logger, "Wayland", "빈 결과", e)
                        return None
                    with self._lock:
                        if self._offer is offer:  # fetch 도중 supersede 안 됐으면 캐시
                            self._cache = cache

        if not isinstance(cache, FetchedContent):
            return None
        if kind == KIND_IMAGE and mime == _MIME_PNG:
            return cache.data
        if kind == KIND_FILE and mime in (_MIME_URILIST, _MIME_GNOME):
            uris = [_path_to_uri(p) for p in cache.paths]
            if mime == _MIME_URILIST:
                return ("\r\n".join(uris) + "\r\n").encode("utf-8")
            # x-special/gnome-copied-files: "copy\n<uri>\n<uri>"
            return ("copy\n" + "\n".join(uris)).encode("utf-8")
        return None

    def _on_send(self, _source, mime, fd) -> None:
        # 진단(3.0.2): send(=누군가 selection 을 읽음) 발생. Wayland 데이터 컨트롤
        # 프로토콜은 요청자 식별 정보를 안 줘서 시각·mime 만 기록 (X11/Windows 는 식별 가능).
        logger.debug(f"[lazy-diag] wayland send: our_pid={os.getpid()} mime={mime} (요청자 식별 불가)")
        # paste 시점에 컴포지터가 이벤트 스레드에서 부른다. fetch 는 그 스레드에서 기다리지
        # 않는다: 등록(_do_register)의 roundtrip 도중에도 불리는데, 그때 register_offer 를
        # 부른 네트워크 수신 스레드는 등록이 끝나길 기다리는 중이라 fetch 가 기다리는 청크를
        # 읽을 스레드가 없다(2026-12 실측 48회 — 2초·12초 멈춘 뒤 받기 모드로 샘, 함정 #46).
        # fd 쓰기는 Display 와 무관해 다른 스레드에서 해도 된다.
        with self._lock:
            offer, cb = self._offer, self._fetch_cb
        if mime == _MIME_KDE_PW_HINT:
            self._serve_send(mime, fd, offer, cb)  # 상수 응답
            return
        threading.Thread(
            target=self._serve_send, args=(mime, fd, offer, cb),
            name="wayland-lazy-send", daemon=True,
        ).start()

    def _serve_send(self, mime, fd, offer, cb) -> None:
        """send 요청 1건에 답한다 — fetch 한 데이터를 fd 에 쓰고 닫는다."""
        # 실패/미지원이면 빈 바이트를 내주고 fd 를 닫는다 → 붙여넣는 앱은 빈 결과
        # → main 이 받기 fallback 으로 우회 (Wayland 는 X11 처럼 요청 거부가 없으므로
        #    "빈 데이터 + close" 가 graceful 동치).
        try:
            data = self._serialized_for_mime(mime, offer, cb)
            if data is None:
                data = b""
            with os.fdopen(fd, "wb") as f:
                # os.fdopen 이 fd 소유권을 인수했으므로 finally 에서 중복 close 금지
                fd = -1
                f.write(data)
        except BrokenPipeError as e:
            logger.info(
                f"Wayland lazy send 파이프 조기 종료(요청자 타임아웃/취소): "
                f"mime={mime} ({e})"
            )
        except Exception as e:
            logger.warning(f"Wayland lazy send 처리 실패: {e}")
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass  # 규칙 #9
