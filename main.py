"""
Infinite Clipboard v2 — 메인 엔트리포인트

core 모듈 조립: config → Network → ClipboardManager → 이벤트 연결
"""

import sys
import os
import io
import hashlib
import time
import argparse
import logging
import threading
import platform
import base64
import tempfile
import uuid
import json  # v3.0 S4: 모듈 레벨 (watch 폴링 스레드들이 사용 — 함수별 로컬 import 통일)
from pathlib import Path
from typing import Optional

# Linux(특히 KDE Plasma Wayland)에서 pystray가 Xorg 백엔드를 선택하면
# StatusNotifierItem과 통합되지 않아 메뉴가 동작하지 않는다.
# GI AppIndicator 바인딩이 있으면 그쪽을 우선한다.
if sys.platform.startswith("linux") and "PYSTRAY_BACKEND" not in os.environ:
    try:
        import gi
        for _ver_name in ("AyatanaAppIndicator3", "AppIndicator3"):
            try:
                gi.require_version(_ver_name, "0.1")
                __import__(f"gi.repository.{_ver_name}")
                os.environ["PYSTRAY_BACKEND"] = "appindicator"
                break
            except (ValueError, ImportError):
                continue
    except ImportError:
        pass

from config import AppConfig, load_config, save_config, get_last_config_warning
from core.protocol import (
    MSG_CLIPBOARD, MSG_PING, MSG_PONG,
    MSG_FILE_READY, MSG_FILE_START,
    MSG_FILE_CHUNK, MSG_FILE_END, MSG_FILE_ACK,
    MSG_FILE_CANCEL, MSG_FILE_CANCEL_ACK, MSG_FILE_ERROR,
    CANCEL_ACK_ROLE_SENDER, CANCEL_ACK_ROLE_RECEIVER, CANCEL_ACK_ROLE_NONE,
    CANCEL_ACK_STATUS_OK, CANCEL_ACK_STATUS_UNKNOWN,
    MSG_TRANSFER_COMPLETE,
    # v3.0 lazy clipboard 메시지 + fetch 실패 사유
    MSG_CLIP_OFFER, MSG_CLIP_FETCH, MSG_CLIP_FETCH_FAIL,
    CLIP_OFFER_KIND_FILE, CLIP_OFFER_KIND_IMAGE,
    FETCH_FAIL_SUPERSEDED, FETCH_FAIL_EXPIRED, FETCH_FAIL_MISSING,
    FETCH_FAIL_OFFLINE, FETCH_FAIL_ERROR,
    # 에러 로그(d1) — 서버 종착 메시지(중계 안 함)
    MSG_ERROR_EVENTS, MSG_LOG_REQUEST, MSG_LOG_BUNDLE,
)
from core import error_events
from core.network import NetworkServer, NetworkClient
from core.protocol import Protocol
from core.clipboard_manager import ClipboardManager
from core.file_transfer import (
    FileTransferManager, TransferSizeExceeded, FileMetadata, CheckpointManager, Checkpoint,
    format_size, CHUNK_SIZE,
)
from core.privacy import detect_sensitive_kind
# v3.0 lazy provider (OS 별 백엔드 팩토리 — 헤드리스/미지원 시 None graceful)
from core.lazy_clipboard import (
    get_lazy_provider, FetchedContent, KIND_FILE, KIND_IMAGE, GracePeek,
    detect_backend, BACKEND_WAYLAND,
)
from core.actionable_notify import get_actionable_notifier
from core import updater
from core.single_instance import InstanceLock
from ui import window_guard
from ui.i18n import get_language, t

# 로깅 설정 — 콘솔 + 파일 이중 출력
from config import LOG_FILE, CRASH_LOG_FILE

# 로그 레벨 기준: ERROR 는 «고쳐야 할 것»(우리 코드·설정·환경의 결함)만.
# 피어의 정상 끊김·사용자 입력 거절(크기 초과 등)처럼 예상된 사건은 INFO/WARNING.
# 이유: ERROR 가 잡음으로 묻히면(2026-11 실측 ERROR 의 3/4 이 피어 끊김) 진짜 결함을 못 찾는다.

# faulthandler 대상 파일 — 프로세스가 끝날 때까지 열어 둬야 한다(닫히면 크래시 때 쓸 fd 가 없다)
_crash_log_handle = None


def _install_crash_capture(crash_path) -> None:
    """크래시·미처리 예외를 로그에 남긴다.

    - faulthandler: 네이티브 크래시(segfault·힙 손상 등)의 파이썬 스택을 crash_path 에 append.
      창 모드 PyInstaller 번들은 sys.stderr 가 None 이라 기본 대상으로는 아무 데도 안 남는다.
    - sys.excepthook / threading.excepthook: 미처리 예외를 logger.critical(트레이스백 포함)로.
      스레드 예외의 기본 동작은 stderr 출력뿐이라 창 모드에선 흔적 없이 사라진다.
    """
    global _crash_log_handle
    import faulthandler

    try:
        if _crash_log_handle is None or _crash_log_handle.closed:
            _crash_log_handle = open(str(crash_path), "a", encoding="utf-8")
        faulthandler.enable(file=_crash_log_handle, all_threads=True)
    except (OSError, ValueError, RuntimeError) as e:
        logging.getLogger("infinite-clipboard").warning(f"crash.log 설정 실패: {e}")

    crash_logger = logging.getLogger("infinite-clipboard.crash")

    def _excepthook(exc_type, exc_value, exc_tb):
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        crash_logger.critical(
            "미처리 예외 (메인 스레드)", exc_info=(exc_type, exc_value, exc_tb)
        )

    def _thread_excepthook(args):
        if args.exc_type is SystemExit:
            return
        name = args.thread.name if args.thread is not None else "?"
        crash_logger.critical(
            f"미처리 예외 (스레드 {name})",
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )

    sys.excepthook = _excepthook
    threading.excepthook = _thread_excepthook


def _setup_logging(debug=False, purge_legacy=False):
    """로깅 초기화: 콘솔(INFO) + 파일(DEBUG)

    purge_legacy: 메인 서비스 프로세스만 True — 옛 버전이 남긴 클립보드 preview 줄을
    파일 핸들러를 붙이기 «전»에 1회 지운다(`--window` 서브프로세스는 하지 않는다).
    """
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.DEBUG)

    purge = None
    if purge_legacy:
        try:
            purge = error_events.purge_legacy_preview_logs(Path(LOG_FILE))
        except Exception as e:  # 정리 실패가 시작을 막으면 안 된다
            purge = {"error": type(e).__name__}

    fmt = logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")

    # 파일 핸들러 — 항상 DEBUG 레벨, 최대 5MB 로테이션
    # 회전 때 새로 만드는 파일도 0o600 (RotatingFileHandler 기본은 umask 644 — 수집 전제)
    file_handler = error_events.make_secure_rotating_handler(
        str(LOG_FILE), maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8",
    )
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(fmt)
    root_logger.addHandler(file_handler)

    # v2.2 R1: POSIX 0o600 권한. log 에 클립보드 길이/타입/peer IP 등 metadata 포함.
    # multi-user 시스템에서 다른 사용자의 정보 노출 차단. Windows 는 user ACL 기본.
    if os.name == "posix":
        try:
            import os as _os
            _os.chmod(str(LOG_FILE), 0o600)
        except OSError:
            pass

    # 콘솔 핸들러 — --debug면 DEBUG, 아니면 INFO
    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.DEBUG if debug else logging.INFO)
    console_handler.setFormatter(fmt)
    root_logger.addHandler(console_handler)

    # 크래시·미처리 예외 기록 — `--window` UI 서브프로세스도 main() 의 이 호출을 탄다
    _install_crash_capture(CRASH_LOG_FILE)
    if os.name == "posix":
        try:
            os.chmod(str(CRASH_LOG_FILE), 0o600)
        except OSError:
            pass

    # 핸들러가 붙은 뒤에 결과를 남긴다 — 줄 수·파일 이름만(지운 내용은 절대 쓰지 않는다)
    if purge is not None and not purge.get("skipped"):
        _log = logging.getLogger("infinite-clipboard")
        if "error" in purge:
            _log.warning(f"[로그 정리] 옛 클립보드 미리보기 줄 정리 실패: {purge['error']}")
        else:
            if purge["preview"]:
                _log.info(f"[로그 정리] 옛 클립보드 미리보기 줄 {purge['preview']}개"
                          f"(+연속 줄 {purge['cont']}개)를 로그 {purge['files']}개에서 지웠습니다")
            if purge["check_failed"]:
                _log.warning(f"[로그 정리] 검산 불일치로 건드리지 않은 로그: "
                             f"{', '.join(purge['check_failed'])}")
            if purge["io_failed"]:
                _log.warning(f"[로그 정리] 읽기/쓰기 실패(다음 시작에 재시도): "
                             f"{', '.join(purge['io_failed'])}")

logger = logging.getLogger("infinite-clipboard")


class _GracePeek(GracePeek):
    """v3.0.3 타이밍 가드 — 등록 직후 grace 안의 read(OS 셸/DE 의 즉시 peek)를 나타낸다.

    _provider_fetch 가 던지면 provider 는 빈 결과를 내주고(전송 안 함), 진짜 paste(grace
    후)는 다시 콜백을 호출해 정상 전송된다. 일반 fetch 실패와 구분해 알림을 띄우지 않는다.
    core.lazy_clipboard.GracePeek 의 하위 — provider 는 이것을 실패 WARNING 이 아닌 INFO 로 남긴다.
    """


class FetchFailure(Exception):
    """_fetch_offer 실패 시 원인 코드(reason)를 담아 던진다 (이어받기 재시도 UI 용).

    reason 은 FAIL_REASON_INFO 의 키와 일치 — 네트워크 FETCH_FAIL 5종(core.protocol)
    이거나, 로컬 전용 사유(unknown_offer/no_space/timeout/fetch_empty/save_error) 중 하나.
    """

    def __init__(self, reason: str, detail: str = ""):
        self.reason = reason
        super().__init__(detail or reason)


# 받기(_receive_offer) 실패 원인 → (사용자 메시지, 재시도 가능 여부).
# terminal(False): 같은 offer_id 로 재시도해도 동일하게 실패할 게 확실 — receivable
#   목록에서 제거(기존 M6 동작 그대로). retryable(True): 일시적 원인으로 간주 —
#   receivable 엔트리를 살려두고 전송창에 "재시도" 버튼을 남긴다.
FAIL_REASON_INFO = {
    FETCH_FAIL_SUPERSEDED: ("원본에서 새로 복사됨 — 이전 파일은 받을 수 없음", False),
    FETCH_FAIL_EXPIRED: ("전송 유효시간 만료 — 원본에서 다시 복사해주세요", False),
    FETCH_FAIL_MISSING: ("원본 파일이 삭제/이동됨", False),
    "unknown_offer": ("전송 정보가 만료됨 — 원본에서 다시 복사해주세요", False),
    FETCH_FAIL_OFFLINE: ("원본 PC 연결 끊김", True),
    FETCH_FAIL_ERROR: ("전송 중 오류 발생", True),
    "cancelled": ("전송이 취소됨", True),
    "chunk_hash_mismatch": ("데이터 손상 감지", True),
    "assemble_failed": ("파일 조립 실패", True),
    "source_error": ("원본 측 오류", True),
    "timeout": ("응답 시간 초과", True),
    "no_space": ("저장 공간 부족", True),
    "save_error": ("저장 중 오류(권한/디스크)", True),
    "fetch_empty": ("알 수 없는 오류", True),
}


def _fail_reason_info(reason: str, lang: str) -> tuple[str, bool]:
    """실패 사유 코드를 lang 에 맞는 사용자 메시지와 재시도 가능 여부로 변환."""
    raw_message, retryable = FAIL_REASON_INFO.get(reason, FAIL_REASON_INFO["error"])
    return t(raw_message, lang), retryable


def _format_overflow_names(items: list[str], lang: str, limit: int = 3) -> str:
    """최대 limit 개 이름을 나열하고 초과분은 '외 N개' 로 줄인다."""
    names = ", ".join(items[:limit])
    if len(items) > limit:
        names += f" {t('외 {n}개', lang).format(n=len(items) - limit)}"
    return names

# 수신 클립보드 쓰기 실패(Windows OpenClipboard 외부 앱 점유 등) 시 백그라운드 재시도 설정
CLIP_WRITE_RETRY_WINDOW_SECONDS = 3.0
CLIP_WRITE_RETRY_INTERVAL_SECONDS = 0.25

# Windows 사용자 붙여넣기 식별 시에도 OS 즉시 훅(등록 직후 0.35초 내)은 차단하는 최소 하한
HARD_PEEK_GRACE_SECONDS = 0.35

# 소용량 파일/이미지(5MB 이하)는 등록 직후 grace 를 생략해 빠른 Ctrl+C→Ctrl+V 1회 성공 보장.
# _NOTIFY_SIZE_THRESHOLD(10MB) 미만이라 OS 자동 peek 이 먼저 읽더라도 전송창 팝업/알림이 뜨지 않는다.
SMALL_FILE_GRACE_BYPASS_BYTES = 5 * 1024 * 1024
# 종료 정리가 이보다 오래 걸리면(어딘가 멈춤) 단일 실행 잠금을 먼저 놓는다
STOP_LOCK_RELEASE_SECONDS = 10.0

# Wayland(ext-data-control-v1)는 요청자 식별이 불가하고 대용량 전송 중 파이프 타임아웃
# (BrokenPipeError / Errno 32) 및 포커스 peek 자동전송 위험이 크므로, 5 MiB 초과 또는 크기
# 미상 offer 는 lazy 등록을 생략하고 명시 '받기' 모드로 자동 전환한다(2026-12-03 실기 반영).
WAYLAND_LAZY_MAX_BYTES = SMALL_FILE_GRACE_BYPASS_BYTES

# 방금 받은 원격 이미지가 클라우드 클립보드/RDP 로 재압축돼 로컬 복사로 돌아오는 반사 억제 창(초)
OFFER_ECHO_SUPPRESS_SECONDS = 10.0

# 같은 파일/이미지 복사가 짧은 시간 내 2회 감지돼 이전 offer 를 supersede 하는 것을 막는 디바운스(초)
SAME_OFFER_DEBOUNCE_SECONDS = 1.5


def _canonical_image_hash(png_bytes: bytes) -> str:
    """이미지 바이트의 픽셀 기준 SHA-256 다이제스트(67자, 프로토콜 상한 128자 이내).

    OS/클라우드 클립보드 재인코딩으로 PNG 바이트 크기가 달라져도 동일 픽셀이면 같은 값을 낸다.
    디코딩 불가 바이트는 raw SHA-256 으로 폴백한다.
    """
    try:
        from PIL import Image

        with Image.open(io.BytesIO(png_bytes)) as img:
            rgba = img.convert("RGBA")
            h = hashlib.sha256()
            h.update(f"{rgba.width}x{rgba.height}:".encode("ascii"))
            h.update(rgba.tobytes())
            return "px:" + h.hexdigest()
    except Exception:
        return "raw:" + hashlib.sha256(png_bytes).hexdigest()


class InfiniteClipboard:
    """앱 핵심 로직 — 네트워크 + 클립보드 + 파일전송 조립"""

    def __init__(self, config: AppConfig):
        self.config = config
        # 트레이는 장수 프로세스 — 언어를 앱 시작 시점 1회만 계산해 보관(재시작 전제).
        self._lang = get_language(self.config)
        self.running = False
        self._stop_lock = threading.Lock()
        self._stopped = False
        self._restart_requested = False
        # 2026-09-29 자동 업데이트(core/updater.py): 앱 종료 «후» 실행할 설치 helper 명령.
        # 설정 재시작(_restart_requested)과 같은 자리 — main() 끝 — 에서 소비한다.
        self._post_exit = None
        # 단일 실행 잠금(main() 이 채움) — stop() 이 정리를 마치고 놓는다
        self.instance_lock = None
        self.update_available = None          # core.updater.UpdateInfo | None
        # "idle" | "downloading" — 중복 클릭 가드. idle 복귀의 소유자는 _prepare_update_and_exit
        self._update_phase = "idle"
        self._update_lock = threading.Lock()  # phase 판정·전이에만 짧게 쥔다
        self._releases_url = updater.RELEASES_API

        # 프로토콜 (바이너리 청크 생성용)
        self.protocol = Protocol(config.auth_key)

        # 클립보드 매니저
        self.clipboard = ClipboardManager()

        # 파일 전송 매니저
        self.file_manager = FileTransferManager(
            download_path=config.download_path,
            max_file_size_gb=config.max_file_size_gb,
        )
        self.checkpoint_manager = CheckpointManager()

        # 파일 전송 상태 (스레드 안전: _transfers_lock으로 보호)
        self.pending_transfers = {}   # {transfer_id: FileMetadata} 수신 대기
        self.outgoing_files = {}      # {transfer_id: (metadata, [abs_path])} 발신 대기
        self._transfers_lock = threading.Lock()
        self._cancelled_transfers = set()  # 중단 요청된 transfer_id
        self._relay_failed_tids = set()  # [서버] 중계 실패를 발신자에게 이미 알린 transfer_id

        # 전송 진행 상태 (TransferWindow JSON 공유용, _progress_lock으로 보호)
        self._transfer_progress = {}   # {transfer_id: {filename, total_size, bytes_transferred, direction, start_time}}
        self._completed_transfers = [] # [{transfer_id, filename, total_size, direction, completed_at}]
        self._progress_lock = threading.Lock()
        self._last_state_save = 0.0    # 마지막 상태 저장 시각 (스로틀링용)

        # 클립보드 이력 (최근 N개). H2: 로컬 클립보드 모니터 스레드와 네트워크
        # 수신 스레드가 동시에 mutate 할 수 있어 락으로 보호.
        self.clipboard_history = []
        self._history_lock = threading.Lock()

        # 네트워크 (모드에 따라 서버 또는 클라이언트)
        self.server = None
        self.client = None

        # 상태
        self.connected = False
        self.connected_clients = 0
        # C3/C4: 트레이가 아직 없는 시점(app.start() 는 TrayApp 생성 전 호출됨)에
        # 발생한 시작 실패를 main() 이 tray 준비 후 한 번에 notify 할 수 있게 보관.
        self._startup_error = None
        # v3.0: peer 레지스트리 (targeted relay 라우팅의 기반, Task 3 가 사용).
        # 서버 모드: {peer_id: name} 연결된 클라이언트들. 클라이언트 모드: 서버
        # peer_id 는 self.client.server_peer_id 에 보관되므로 여기선 비워 둔다.
        self.peers = {}
        # 2026-09-28 UX 검토 B5: 마지막으로 받은 파일 {name, size, at} — 문턱 미만
        # 자동 수신은 전송창 팝업도 OS 알림도 없어 "도착했나" 를 알 방법이 없었다.
        # 트레이 메뉴 상태 줄 + "방금 받음" 배지가 이 값을 읽는다(ui/tray_status.py).
        self.last_received = None

        # ── v3.0 S2c lazy 오케스트레이션 ────────────────────────────────
        # [source 측] 현재 내가 제공 중인 offer (copy 시점 경로/메타만 보관, 데이터 X).
        #   {offer_id, kind, metadata, file_paths, created_at}. 새 복사가 supersede.
        self.current_offer = None
        self._offer_lock = threading.Lock()
        # [source 측] 동시 outgoing fetch 응답 직렬화 — invariant (A) 글로벌 큐.
        # 함정 #1(paste-order race) 회귀 위험 0: 한 시점 1개 전송만.
        self._outgoing_fetch_lock = threading.Lock()
        # [receiver 측] 등록한 offer 들 {offer_id: offer dict}. paste 시 fetch 에 사용.
        self.received_offers = {}
        # [receiver 측] «받기» 로 클립보드에 넣은 이미지의 픽셀 해시·시각 — 모니터가 이를
        # 새 로컬 복사로 보고 되돌려 보내는 것을 막는다 (_offer_lock 으로 보호)
        self._applied_image_hashes = frozenset()
        self._applied_image_at = 0.0
        # [receiver 측] S4 받기 fallback — lazy 미지원/등록 실패 offer {offer_id: info}.
        # 사용자가 전송창 "받기" 버튼으로 download_path 에 수동 수신. _offer_lock 으로 보호.
        self.receivable_offers = {}
        # [receiver 측] OS lazy provider (첫 offer 수신 시 lazy-init). 미지원/헤드리스 None.
        self.lazy_provider = None
        self._lazy_provider_inited = False
        # lazy provider 교체(clear→register_offer) 중 owns_clipboard() 일시 False 구간과
        # _monitor_clipboard 의 has_changed() 실행 중 교체 완료 레이스를 막는 가드.
        self._lazy_replace_lock = threading.Lock()
        self._lazy_replacing = 0
        self._lazy_replace_gen = 0
        # [receiver 측] 알림 "받기" 액션 버튼 백엔드 (첫 receivable offer 시 lazy-init).
        # 미지원/헤드리스면 None — 기존 plyer 기반 _notify() 로 폴백.
        self.actionable_notifier = None
        self._actionable_notifier_inited = False
        # [receiver 측] 액션 알림 없이 plyer/tray 일반 «받기» 알림을 이미 띄운 발신자.
        # 그 발신자의 받을 항목이 남아 있는 동안 새 offer(대체)는 일반 알림을 또 띄우지
        # 않는다 — 추적·닫기 불가 알림이 offer 마다 쌓이던 것(linux-notify-pileup ④).
        self._fallback_notified_peers: set = set()
        # OS 일반 알림까지 불가한 환경인지 기록 — 불가 시 다음 offer 부터 로그 스팸 없이
        # 전송 창을 바로 띄운다.
        self._fallback_notify_unavailable = False
        # [receiver 측] 알림의 "받기"와 전송창의 "받기"가 서로 다른 트리거(같은
        # offer 를 동시에 겨냥 가능)라 in-flight 중복 수신을 막는 가드.
        self._receiving_offer_ids: set = set()
        # [receiver 측] 진행 중 fetch 1개 (invariant A — 직렬화). _fetch_lock 으로 보호.
        #   {offer_id, transfer_id, event: Event, paths: [..]|None, fail: reason|None}
        self._active_fetch = None
        self._fetch_lock = threading.Lock()  # fetch 동작 직렬화 (한 번에 1개)
        # _active_fetch 필드 접근 가드 — 네트워크 스레드(시그널)와 fetch 스레드(대기)가
        # 공유하므로 _fetch_lock(=fetch 가 점유 중) 과 별개 짧은 락으로 보호 (deadlock 회피).
        self._active_fetch_lock = threading.Lock()
        # [receiver 측] 리뷰 발견: H7 의 _source_peer_for_transfer 가 received_offers
        # (offer_id 1개만 유지하는 supersede 캐시) 를 조회했는데, 무관한 다른 peer 의
        # 새 offer 가 broadcast 되기만 해도 그 캐시가 통째로 교체돼 진행 중이던 전송의
        # source_peer 조회가 실패했다(→ MSG_FILE_ERROR 가 broadcast 로 새서 H7 이 막던
        # 정보 노출이 재현). offer 수명과 무관하게 transfer_id 별로 source_peer 를
        # 별도 보관 — _transfers_lock 으로 보호(다른 전송 상태 dict 와 동일 락 재사용).
        self._transfer_source_peers = {}

        # 상태 변경 콜백 (UI 갱신용, TrayApp에서 설정)
        self.on_state_changed = None
        # 트레이 핸들 (main() 에서 TrayApp 생성 후 주입). v2.3 audit P2 cleanup
        # 알림 송출에 사용. headless / 테스트 환경에선 None 이므로 가드 필요.
        self.tray = None
        # 트레이 없이(콘솔 모드) 띄운 창 프로세스 — 종료 때 닫는다(stop → _close_windows)
        self._fallback_window_procs = []
        # 에러 로그(d1) — collect_error_logs 가 켜졌을 때만 생성(_start_error_collection)
        self._error_collector = None
        self._error_service = None
        self._error_store = None
        self._log_requests = error_events.LogRequestTracker()
        # None = 아직 응답한 적 없음. 0.0 으로 두면 monotonic 이 «부팅 뒤 경과»라
        # 켜진 지 60초 안 된 PC 가 첫 요청까지 무시한다(CI 새 러너에서 실측 2026-11-28).
        self._last_log_response = None
        # 수신 클립보드 쓰기 실패 시 백그라운드 재시도 상태 (재시도 중 모니터 역전송 차단)
        self._clip_write_lock = threading.Lock()
        self._clip_write_seq = 0
        self._pending_clip_write = None
        self._clip_retry_worker_alive = False

    def start(self):
        """앱 시작"""
        with self._stop_lock:
            self._stopped = False
        self.running = True

        # 재시작 전 받을 파일 목록 — 네트워크·IPC 폴러보다 먼저(함정 #51)
        self._restore_receivables()

        # 재시작 전 클립보드 이력 — 첫 새 항목이 파일을 덮기 «전»에 (history-lost-on-restart)
        self._restore_clipboard_history()

        # v2.3 audit P2: staging TTL cleanup (시작 시 1회).
        # 진행 중 transfer 는 temp_dir 에 있고 staging 에는 완료 파일만 들어가므로
        # 시작 시 1회로 충분 — 주기 스레드 불필요. 사용자가 즉시 정리하려면
        # 트레이 메뉴 "Cleanup Staging" 사용.
        self._cleanup_staging(notify=False)

        if self.config.mode == "server":
            self._start_server()
        else:
            self._start_client()

        # 에러 로그(d1) 자동 수집 — 옵트인. start() 는 메인 서비스 프로세스만 탄다
        # (`--window` UI 서브프로세스는 InfiniteClipboard 를 만들지 않음 → outbox 경합 없음)
        self._start_error_collection()

        # 클립보드 모니터링 시작
        monitor_thread = threading.Thread(target=self._monitor_clipboard, daemon=True)
        monitor_thread.start()

        # v2.2.1 B2: TransferWindow cancel 버튼 IPC 폴링
        cancel_thread = threading.Thread(target=self._watch_cancel_requests, daemon=True)
        cancel_thread.start()

        # v3.0 S4: TransferWindow "받기" 버튼 IPC 폴링 (lazy fallback 수동 수신)
        receive_thread = threading.Thread(target=self._watch_receive_requests, daemon=True)
        receive_thread.start()

        # 2026-07-12 mac-studio 기능 요청: HistoryWindow 삭제/전체지우기 IPC 폴링
        history_delete_thread = threading.Thread(
            target=self._watch_history_delete_requests, daemon=True
        )
        history_delete_thread.start()

        # 2026-07-12 mac-studio 기능 요청: TransferWindow "받을 파일" 목록 무시 버튼 IPC 폴링
        ignore_thread = threading.Thread(target=self._watch_ignore_requests, daemon=True)
        ignore_thread.start()

        # 2026-09-29 자동 업데이트 확인 (시작 30초 후 + 24시간마다). 꺼져 있어도
        # 트레이 «업데이트 확인» 수동 확인은 동작한다.
        if self.config.auto_update_check:
            threading.Thread(target=self._update_check_loop, daemon=True).start()

        logger.info("Infinite Clipboard 동작 시작")

    def _staging_dir(self) -> Path:
        """OS 임시 디렉토리 안의 staging 폴더 경로 (paste 가능 임시 저장소).

        0o700: 다중 사용자 시스템에서 다른 사용자 읽기 차단.
        호출처는 _handle_transfer_complete + _cleanup_staging 두 곳.
        """
        staging = Path(tempfile.gettempdir()) / "ic_clipboard"
        staging.mkdir(parents=True, exist_ok=True, mode=0o700)
        return staging

    def _cleanup_staging(self, notify: bool = False) -> None:
        """v2.3 audit P2: staging 디렉토리 mtime TTL 만료 항목 삭제.

        Args:
            notify: True 면 트레이 OS 알림 표시 (사용자 액션). False 면 silent
                (앱 시작 시 자동 호출).
        """
        from core.file_transfer import cleanup_staging_dir, format_size
        try:
            staging = self._staging_dir()
            deleted, freed = cleanup_staging_dir(
                staging, self.config.staging_ttl_hours,
            )
            if notify and self.tray:
                if deleted == 0:
                    self.tray.notify(
                        t("임시 파일 정리", self._lang),
                        t("정리할 항목이 없습니다.", self._lang),
                    )
                else:
                    self.tray.notify(
                        t("임시 파일 정리", self._lang),
                        t("{deleted}개 삭제 · {size} 회수", self._lang).format(
                            deleted=deleted, size=format_size(freed),
                        ),
                    )
        except Exception as e:
            logger.warning(f"staging cleanup 실패: {e}")

    def stop(self):
        """앱 종료"""
        with self._stop_lock:
            if self._stopped:
                return
            self._stopped = True
            self.running = False
            if self.instance_lock is not None:
                # 정리가 멈춰 프로세스가 남더라도 다음 실행까지 막지는 않게
                release_timer = threading.Timer(
                    STOP_LOCK_RELEASE_SECONDS, self.instance_lock.release)
                release_timer.daemon = True
                release_timer.start()
            with self._clip_write_lock:
                self._pending_clip_write = None
            if self._error_service is not None:
                self._error_service.stop()
            if self._error_collector is not None:
                logging.getLogger().removeHandler(self._error_collector)
            if hasattr(self.clipboard, 'cleanup'):
                self.clipboard.cleanup()
            # v3.0: lazy provider 백엔드 스레드 정리 (규칙 #9 silent)
            if self.lazy_provider is not None:
                try:
                    self.lazy_provider.stop()
                except Exception:
                    pass
            # 알림 액션 버튼 백엔드 정리 (규칙 #14 silent)
            if self.actionable_notifier is not None:
                try:
                    self.actionable_notifier.stop()
                except Exception:
                    pass
            # v3.0 S3: 이미지 offer 스냅샷 temp 정리
            self._cleanup_offer_image()
            self._close_windows()
            if self.server:
                self.server.stop()
            if self.client:
                self.client.stop()
            if self.instance_lock is not None:
                # 서버 포트를 닫은 «뒤» — 먼저 놓으면 새로 뜬 앱이 포트를 못 연다
                self.instance_lock.release()
            logger.info("Infinite Clipboard 종료")

    def _close_windows(self):
        """띄운 UI 창 프로세스를 닫는다 — 트레이 «종료»·업데이트·설정 재시작 공통(stop 경유).

        창은 start_new_session 독립 프로세스라 메인이 끝나도 옛 버전 코드로 남는다. macOS 는
        같은 번들 ID 의 남은 창 때문에 업데이트 helper 의 open 이 새 앱을 띄우지 않았다
        (2026-10-01 mac 실기). 두 번 불려도 된다(트레이 «종료» → main finally).
        """
        procs = list(self._fallback_window_procs)
        self._fallback_window_procs.clear()
        if self.tray is not None:
            try:
                procs += self.tray.take_window_procs()
            except Exception as e:  # noqa: BLE001
                logger.debug(f"창 프로세스 목록 실패: {e}")
        _terminate_window_procs(procs)

    # ── 서버 모드 ──────────────────────────────────────────────────────

    def _start_server(self):
        """서버 모드로 시작"""
        self.server = NetworkServer(
            port=self.config.port,
            auth_key=self.config.auth_key,
            tailscale_trust=self.config.tailscale_trust,
            bind_address=self.config.bind_address,
            peer_id=self.config.peer_id,
        )

        self.server.on_client_connected = self._on_server_client_connected
        self.server.on_client_disconnected = self._on_server_client_disconnected
        self.server.on_message_received = self._on_server_message

        # C3: bind 실패(포트 충돌 등)를 감싸지 않으면 tray 가 생기기도 전에
        # 무음으로 전체 크래시(windowed 빌드는 콘솔이 없어 로그도 안 보임).
        try:
            self.server.start()
            self.connected = True
        except OSError as e:
            logger.error(f"서버 시작 실패 (포트 {self.config.port}): {e}")
            self.server = None
            self.connected = False
            self._startup_error = t(
                "서버 시작 실패: 포트 {port}을(를) 사용할 수 없습니다 ({error}). "
                "다른 프로그램이 포트를 사용 중이거나 권한이 없을 수 있습니다. "
                "설정에서 포트를 변경해보세요.",
                self._lang,
            ).format(port=self.config.port, error=e)
        # 실제 bind IP 는 NetworkServer.start() 가 로깅 (Tailscale 자동 / 0.0.0.0)

    def _on_server_client_connected(self, sock, address, name, peer_id):
        """클라이언트 연결 이벤트 (v3.0: peer_id 레지스트리 기록)"""
        with self.server.clients_lock:
            self.connected_clients = len(self.server.clients)
        self.peers[peer_id] = name
        logger.info(
            f"[서버] 클라이언트 연결: {name} peer={peer_id[:8]}… "
            f"({self.connected_clients}대)"
        )
        self._notify_state_changed()

    def _on_server_client_disconnected(self, sock, address, name, peer_id):
        """클라이언트 연결 해제 이벤트 (v3.0: 레지스트리에서 제거)"""
        with self.server.clients_lock:
            self.connected_clients = len(self.server.clients)
        self.peers.pop(peer_id, None)
        logger.info(
            f"[서버] 클라이언트 해제: {name} peer={peer_id[:8]}… "
            f"({self.connected_clients}대)"
        )
        self._fail_active_fetch_on_disconnect(peer_id)
        self._notify_state_changed()

    def _verify_sender_identity(self, sock, data, field_name) -> bool:
        """서버: JSON 메시지의 자기신고 identity 필드가 handshake 로 확인된 소켓
        peer_id 와 일치하는지 검증한다 (C1 — 위조된 requester_peer/source_peer 로
        다른 peer 를 사칭하는 것 차단). 불일치/누락 시 False (호출자가 drop)."""
        claimed = data.get(field_name) if isinstance(data, dict) else None
        with self.server.clients_lock:
            actual = self.server.clients.get(sock, {}).get("peer_id")
        return bool(claimed) and claimed == actual

    def _server_route(self, msg_type, data, sock, local_handler):
        """v3.0 JSON 메시지 라우팅: receiver_peer 있으면 그 peer 1 소켓에만 중계.

        - receiver_peer == 내 peer_id → 내가 최종 대상, 로컬 처리만 (중계 안 함)
        - receiver_peer == 다른 peer → relay only (로컬 처리 안 함)
        - receiver_peer 없음("") → 로컬 처리 + broadcast (eager 호환)
        폴더 규칙 #3: 바이너리 chunk 는 별도(_raw) 경로, 이건 JSON 메시지용.

        Returns:
            Optional[bool]: relay-only 경로에서 send_to_peer 의 성공 여부
                (M7 — 호출자가 대상 부재를 감지해 반응할 수 있게). 로컬 처리/
                broadcast 경로는 판단할 대상이 없어 None.
        """
        receiver = data.get("receiver_peer") if isinstance(data, dict) else None
        if receiver:
            if receiver == self.config.peer_id:
                if local_handler:
                    local_handler(data)
                return None
            else:
                return self.server.send_to_peer(receiver, msg_type, data)
        else:
            if local_handler:
                local_handler(data)
            self.server.broadcast(msg_type, data, exclude_sock=sock)
            return None

    def _notify_relay_failure(self, sock, data):
        """[서버 중계] 청크를 수신자에게 못 넘겼으면 발신자에게 FILE_ERROR 를 1회 보낸다.

        과거엔 send_raw_to_peer 의 False 를 버려, 수신자가 끊긴 뒤에도 발신자는 파일
        나머지를 계속 보냈고(서버 로그 «peer 없음 — drop» 수십 줄) 그동안
        _outgoing_fetch_lock 을 쥔 채라 다른 PC 의 «받기» 가 줄을 섰다
        (server-relay-hol-blocking). 발신자의 _handle_file_error_received 가
        cancel_outgoing → chunk_callback 의 InterruptedError 로 전송을 멈춘다.
        """
        transfer_id = data.get("transfer_id") if isinstance(data, dict) else None
        if not transfer_id or transfer_id in self._relay_failed_tids:
            return
        if len(self._relay_failed_tids) > 256:
            self._relay_failed_tids.clear()
        self._relay_failed_tids.add(transfer_id)
        logger.warning(
            f"[파일] 중계 실패 — 수신자 "
            f"{str(data.get('receiver_peer', ''))[:8]}… 연결 없음, 발신자에게 중단 알림: "
            f"{transfer_id}"
        )
        self.server.send_to(sock, MSG_FILE_ERROR, {
            "transfer_id": transfer_id,
            "error": "relay_failed: receiver disconnected",
        })

    def _on_server_message(self, sock, message):
        """서버: 클라이언트로부터 메시지 수신"""
        msg_type = message.get("type")
        data = message.get("data")

        if msg_type == MSG_CLIPBOARD:
            self._handle_clipboard_received(data)
            # 다른 클라이언트에 브로드캐스트
            self.server.broadcast(MSG_CLIPBOARD, data, exclude_sock=sock)

        # ── v3.0 lazy clipboard ──
        elif msg_type == MSG_CLIP_OFFER:
            # C1: source_peer 자기신고가 실제 소켓 identity 와 일치하는지 검증
            if not self._verify_sender_identity(sock, data, "source_peer"):
                logger.warning(f"[보안] MSG_CLIP_OFFER source_peer 위조 의심 — drop ({sock})")
            else:
                # copy 알림 — 로컬 처리(서버도 receiver 일 수 있음) + broadcast
                self._handle_clip_offer(data)
                self.server.broadcast(MSG_CLIP_OFFER, data, exclude_sock=sock)

        elif msg_type == MSG_CLIP_FETCH:
            # C1: requester_peer 자기신고가 실제 소켓 identity 와 일치하는지 검증
            # (위조 시 다른 peer 를 사칭해 그 peer 에게 원치 않는 파일/클립보드
            # 강제 전송을 유발할 수 있었음 — 감사 Critical #1)
            if not self._verify_sender_identity(sock, data, "requester_peer"):
                logger.warning(f"[보안] MSG_CLIP_FETCH requester_peer 위조 의심 — drop ({sock})")
            else:
                # paste 요청 — receiver_peer(=source) 로 routed
                relayed = self._server_route(MSG_CLIP_FETCH, data, sock, self._handle_clip_fetch)
                if relayed is False:
                    # M7: send_to_peer 반환값을 버리면 source 가 오프라인일 때
                    # requester 는 응답을 영원히 못 받고 최대 600초(하드 타임아웃)
                    # 대기한다. FETCH_FAIL_OFFLINE 으로 즉시 알린다.
                    parsed = self.protocol.parse_clip_fetch(data)
                    if parsed:
                        self._send_fetch_fail(
                            parsed["offer_id"], FETCH_FAIL_OFFLINE, parsed["requester_peer"],
                        )

        elif msg_type == MSG_CLIP_FETCH_FAIL:
            # fetch 실패 — receiver_peer(=requester) 로 routed
            self._server_route(MSG_CLIP_FETCH_FAIL, data, sock, self._handle_clip_fetch_fail)

        elif msg_type == MSG_FILE_READY:
            # v3.0: fetch 응답의 일부로 requester 에게만 targeted (receiver_peer 라우팅)
            self._server_route(MSG_FILE_READY, data, sock, self._handle_file_ready)

        elif msg_type == MSG_FILE_CHUNK:
            # v3.0 targeted relay: receiver_peer 가 있으면 그 peer 1 소켓에만 중계.
            #   - receiver_peer == 내 peer_id  → 내가 최종 수신자, 로컬 처리 (중계 안 함)
            #   - receiver_peer == 다른 peer   → relay only (로컬 처리 안 함)
            #   - receiver_peer 없음("")       → eager 호환: 로컬 처리 + broadcast
            raw = message.get("_raw")
            receiver_peer = data.get("receiver_peer") if isinstance(data, dict) else None
            if receiver_peer:
                if receiver_peer == self.config.peer_id:
                    self._handle_file_chunk(data)
                elif raw:
                    if not self.server.send_raw_to_peer(receiver_peer, raw):
                        self._notify_relay_failure(sock, data)
                else:
                    # raw 부재(드문 경로) — 재직렬화해서 targeted 전송
                    if not self.server.send_to_peer(receiver_peer, msg_type, data):
                        self._notify_relay_failure(sock, data)
            else:
                self._handle_file_chunk(data)
                # 원본 와이어 바이트로 중계 (재직렬화 방지, 바이너리 프레임 유지)
                if raw:
                    self.server.broadcast_raw(raw, exclude_sock=sock)
                else:
                    self.server.broadcast(msg_type, data, exclude_sock=sock)

        elif msg_type == MSG_FILE_END:
            self._server_route(msg_type, data, sock, self._handle_file_end)

        elif msg_type == MSG_TRANSFER_COMPLETE:
            self._server_route(msg_type, data, sock, self._handle_transfer_complete)

        elif msg_type == MSG_FILE_ERROR:
            self._server_route(msg_type, data, sock, self._handle_file_error_received)

        elif msg_type == MSG_FILE_CANCEL:
            # v2.1: 자체 처리 + broadcast (서버도 송수신 당사자일 수 있음)
            self._handle_file_cancel(data)
            self.server.broadcast(msg_type, data, exclude_sock=sock)

        elif msg_type == MSG_FILE_CANCEL_ACK:
            # v2.3.1: cancel ack — 자체 처리 (originator 가 서버일 수 있음) + broadcast
            self._handle_file_cancel_ack(data)
            self.server.broadcast(msg_type, data, exclude_sock=sock)

        elif msg_type == MSG_FILE_START:
            # v3.0: receiver_peer 있으면 targeted (수신 측은 START 핸들러 없음 → local=None)
            self._server_route(msg_type, data, sock, None)

        elif msg_type == MSG_FILE_ACK:
            self.server.broadcast(msg_type, data, exclude_sock=sock)

        # ── 에러 로그(d1): 셋 다 서버 종착 — broadcast·relay 하지 않는다(규칙 7) ──
        elif msg_type == MSG_ERROR_EVENTS:
            self._handle_error_events(sock, data)

        elif msg_type == MSG_LOG_BUNDLE:
            self._handle_log_bundle(sock, data)

        elif msg_type == MSG_LOG_REQUEST:
            # 요청은 서버만 낸다 — 클라이언트가 보낸 요청은 무시(다른 PC 로그를 끌어가는 것 차단)
            logger.debug("[에러 로그] 클라이언트가 보낸 log_request 무시")

        elif msg_type == MSG_PING:
            self.server.send_to(sock, MSG_PONG)

    # ── 클라이언트 모드 ────────────────────────────────────────────────

    def _start_client(self):
        """클라이언트 모드로 시작"""
        self.client = NetworkClient(
            host=self.config.server_host,
            port=self.config.port,
            auth_key=self.config.auth_key,
            device_name=self.config.device_name,
            peer_id=self.config.peer_id,
        )

        self.client.on_connected = self._on_client_connected
        self.client.on_disconnected = self._on_client_disconnected
        self.client.on_message_received = self._on_client_message
        # B1: 첫 연결 실패(키 불일치·거부 등)는 on_disconnected 가 안 불리므로
        # 사유 변경을 따로 받아 트레이 상태 줄을 갱신한다.
        self.client.on_error_changed = self._notify_state_changed

        self.client.start()

    def _on_client_connected(self):
        """서버 연결 성공 (v3.0: 학습한 서버 peer_id 로깅)"""
        self.connected = True
        server_peer = getattr(self.client, "server_peer_id", "")
        logger.info(
            f"[클라이언트] 서버 연결 성공 "
            f"(server_peer={server_peer[:8]}… my_peer={self.config.peer_id[:8]}…)"
        )
        # 오프라인 동안 쌓인 오류 사건을 재접속 직후 보낸다
        if self._error_service is not None:
            self._error_service.kick()
        self._notify_state_changed()

    def _on_client_disconnected(self, reason: str = ""):
        """서버 연결 끊김

        M9: handshake 단계에서 프로토콜 버전 불일치(hard break)로 끊긴 거라면
        사용자에게 구체적으로 알린다 — 과거엔 이 상세 사유가 로그에만 남고
        UI/알림은 "연결 끊김"이라는 일반 문구뿐이라, 다른 PC 가 구버전이라
        영영 동기화가 안 되는 상황을 사용자가 원인조차 알 수 없었다.
        """
        self.connected = False
        logger.info(f"[클라이언트] 서버 연결 끊김{f' ({reason})' if reason else ''}")
        # 원본은 서버 너머에 있으므로 서버 연결이 끊기면 진행 중 fetch 는 끝난 것이다.
        self._fail_active_fetch_on_disconnect()
        if "version mismatch" in reason or "hard break" in reason:
            self._notify(
                t("버전 불일치로 연결 실패", self._lang),
                t(
                    "상대 PC 의 Infinite Clipboard 버전이 다릅니다 — 양쪽 모두 "
                    "최신 버전으로 업그레이드하세요",
                    self._lang,
                ),
            )
        self._notify_state_changed()

    def _on_client_message(self, message):
        """클라이언트: 서버로부터 메시지 수신"""
        msg_type = message.get("type")
        data = message.get("data")

        if msg_type == MSG_CLIPBOARD:
            self._handle_clipboard_received(data)

        # ── v3.0 lazy clipboard (서버가 나에게 routed/broadcast) ──
        elif msg_type == MSG_CLIP_OFFER:
            self._handle_clip_offer(data)

        elif msg_type == MSG_CLIP_FETCH:
            # 내가 source — 서버가 fetch 를 나에게 중계
            self._handle_clip_fetch(data)

        elif msg_type == MSG_CLIP_FETCH_FAIL:
            self._handle_clip_fetch_fail(data)

        elif msg_type == MSG_FILE_READY:
            self._handle_file_ready(data)

        elif msg_type == MSG_FILE_CHUNK:
            self._handle_file_chunk(data)

        elif msg_type == MSG_FILE_END:
            self._handle_file_end(data)

        elif msg_type == MSG_TRANSFER_COMPLETE:
            self._handle_transfer_complete(data)

        elif msg_type == MSG_FILE_ERROR:
            self._handle_file_error_received(data)

        elif msg_type == MSG_FILE_CANCEL:
            self._handle_file_cancel(data)

        elif msg_type == MSG_FILE_CANCEL_ACK:
            self._handle_file_cancel_ack(data)

        elif msg_type == MSG_LOG_REQUEST:
            # 서버 PC 사람이 «연결된 PC 전체 로그 요청» 을 눌렀다 — 별도 스레드(파일 읽기·압축)
            threading.Thread(target=self._handle_log_request, args=(data,), daemon=True).start()

        elif msg_type == MSG_PING:
            self.client.send(MSG_PONG)

    # ── 에러 로그 (d1): 자동 수집 · 진단 묶음 · 전체 로그 요청 ─────────────
    # 정본 설명·events.jsonl 스키마: core/error_events.py 모듈 docstring.

    @staticmethod
    def log_dir() -> Path:
        """로그·crash.log·collected-logs 가 있는 설정 폴더."""
        return Path(LOG_FILE).parent

    def _error_redactor(self):
        return error_events.Redactor(secrets=[self.config.auth_key])

    def _start_error_collection(self) -> None:
        """collect_error_logs 가 켜졌으면 수집기(루트 로거 핸들러)와 주기 전송 스레드를 세운다."""
        if not self.config.collect_error_logs or self._error_service is not None:
            return
        from version import __version__
        d = self.log_dir()
        self._error_collector = error_events.ErrorEventCollector(
            d / "error-events-outbox.jsonl", __version__, self._error_redactor(),
        )
        logging.getLogger().addHandler(self._error_collector)
        kwargs = {}
        if self.config.mode == "server":
            self._error_store = error_events.CollectedLogStore(d / "collected-logs")
            kwargs = {"store": self._error_store, "self_device": self.config.device_name,
                      "self_peer": self.config.peer_id}
        else:
            kwargs = {"send_fn": self._send_error_events}
        self._error_service = error_events.ErrorCollectionService(
            self._error_collector, crash_path=Path(CRASH_LOG_FILE),
            state_path=d / "error-events-state.json", **kwargs,
        )
        self._error_service.start()
        logger.info(f"[에러 로그] 오류 사건 수집 켜짐 ({self.config.mode})")

    def _send_error_events(self, events) -> bool:
        """[클라이언트] 사건 묶음을 서버로. 성공 여부는 send_raw(bool) — send() 는 늘 None."""
        client = self.client
        if client is None or not self.connected:
            return False
        raw = self.protocol.create_message(MSG_ERROR_EVENTS, {"events": events})
        return client.send_raw(raw)

    def _peer_identity(self, sock):
        """서버: 핸드셰이크로 확인된 (기기 이름, peer_id). payload 자기신고는 쓰지 않는다."""
        with self.server.clients_lock:
            info = dict(self.server.clients.get(sock, {}))
        return info.get("name", ""), info.get("peer_id", "")

    def _handle_error_events(self, sock, data) -> None:
        """[서버] MSG_ERROR_EVENTS — 서버도 옵트인이어야 저장. 중계 안 함."""
        if self._error_store is None:
            logger.debug("[에러 로그] 수집 꺼짐 — 받은 오류 사건 버림")
            return
        name, peer_id = self._peer_identity(sock)
        if not peer_id:
            return
        events = error_events.validate_events(data)
        if not events:
            return
        try:
            n = self._error_store.append(name, peer_id, events)
            logger.debug(f"[에러 로그] {name} 사건 {n}건 저장")
        except OSError as e:
            logger.debug(f"[에러 로그] 저장 실패: {e}")

    def _handle_log_bundle(self, sock, data) -> None:
        """[서버] MSG_LOG_BUNDLE — 진행 중 요청의 응답만 저장."""
        name, peer_id = self._peer_identity(sock)
        if not peer_id or not isinstance(data, dict):
            return
        declined = bool(data.get("declined"))
        saved_path = None
        if not declined and self._error_store is not None:
            try:
                saved_path = self._error_store.save_log_bundle(name, peer_id, data)
            except OSError as e:
                logger.debug(f"[에러 로그] 전체 로그 저장 실패: {e}")
        self._log_requests.on_response(
            data.get("request_id"), peer_id, saved=saved_path is not None, declined=declined,
        )

    def _handle_log_request(self, data) -> None:
        """[클라이언트] 서버의 전체 로그 요청 — 이 PC 도 옵트인일 때만 보낸다(아니면 declined)."""
        if not isinstance(data, dict) or not isinstance(data.get("request_id"), str):
            return
        request_id = data["request_id"][:64]
        now = time.monotonic()
        if (self._last_log_response is not None
                and now - self._last_log_response < error_events.LOG_RESPONSE_MIN_INTERVAL):
            return
        self._last_log_response = now
        payload = {"request_id": request_id}
        if not self.config.collect_error_logs:
            payload["declined"] = True
        else:
            try:
                body = error_events.build_log_tail(
                    Path(LOG_FILE), Path(CRASH_LOG_FILE), self._error_redactor(),
                )
                payload["gz_b64"] = error_events.encode_log_bundle(body)
            except OSError as e:
                logger.debug(f"[에러 로그] 전체 로그 묶기 실패: {e}")
                payload["declined"] = True
        if self.client is not None:
            self.client.send_raw(self.protocol.create_message(MSG_LOG_BUNDLE, payload))

    def request_peer_logs(self, timeout: float = error_events.LOG_REQUEST_TIMEOUT) -> dict:
        """[서버, 트레이] 연결된 PC 들에 전체 로그를 요청하고 timeout 뒤 결과를 알린다(블로킹)."""
        if self.config.mode != "server" or self.server is None:
            return {"error": "not_server"}
        if self._error_store is None:
            self._notify(t("전체 로그 요청", self._lang),
                         t("설정에서 «오류 기록을 서버 PC 에 모으기» 를 먼저 켜세요", self._lang))
            return {"error": "collect_off"}
        request_id = uuid.uuid4().hex
        peers = dict(self.peers)
        if not self._log_requests.begin(request_id, peers):
            return {"error": "busy"}
        self.server.broadcast(MSG_LOG_REQUEST, {"request_id": request_id})
        result = self._log_requests.wait(timeout)
        self._notify(
            t("전체 로그 요청", self._lang),
            t("받음 {saved}대 · 수집 꺼짐 {declined}대 · 응답 없음 {none}대(옛 버전이거나 끊김)",
              self._lang).format(saved=len(result["saved"]), declined=len(result["declined"]),
                                 none=len(result["no_answer"])),
        )
        logger.info(
            f"[에러 로그] 전체 로그 요청 결과: 받음 {len(result['saved'])} · "
            f"거절 {len(result['declined'])} · 응답 없음 {len(result['no_answer'])}"
        )
        return result

    def export_diagnostic_bundle(self):
        """[트레이] 진단 묶음 zip 을 다운로드 폴더에 만든다. Returns: 경로 또는 None."""
        from version import __version__
        try:
            path = error_events.write_diagnostic_bundle(
                Path(self.config.download_path), Path(LOG_FILE), Path(CRASH_LOG_FILE),
                self.config, __version__, self._error_redactor(),
            )
        except OSError as e:
            logger.warning(f"[에러 로그] 진단 묶음 만들기 실패: {e}")
            self._notify(t("진단 묶음 내보내기", self._lang), t("만들지 못했어요", self._lang))
            return None
        self._notify(t("진단 묶음 내보내기", self._lang), str(path))
        return path

    # ── 클립보드 처리 ──────────────────────────────────────────────────

    def _get_lazy_replace_gen(self) -> int:
        with self._lazy_replace_lock:
            return self._lazy_replace_gen

    def _lazy_owns_clipboard(self) -> bool:
        """받는 PC 에서 lazy provider 가 현재 클립보드를 원격 offer placeholder 로 소유
        중이면 True → 모니터는 이번 폴링에서 클립보드 읽기를 건너뛴다.

        이유: 우리가 등록한 lazy placeholder 를 "로컬 복사" 로 오인하면 ① has_changed 의
        클립보드 읽기가 우리 자신의 paste-render(WM_RENDERFORMAT / SelectionRequest /
        send / provideDataForType)를 유발해 paste 도 안 했는데 네트워크 fetch 하고,
        ② 받은 staging 경로로 offer 를 재broadcast 하는 self-loop 가 생긴다. 사용자가
        로컬에서 새로 복사하면 OS 가 소유권을 회수 → provider 가 False 반환 → 정상 재개.
        """
        with self._lazy_replace_lock:
            if self._lazy_replacing > 0:
                return True
        prov = self.lazy_provider
        if prov is None:
            return False
        try:
            return bool(prov.owns_clipboard())
        except Exception:
            return False

    def _monitor_clipboard(self):
        """클립보드 변경 폴링 루프"""
        while self.running:
            try:
                # actionable notifier 가 자체 이벤트 루프를 수동으로 돌려야 하는
                # 백엔드(예: Linux D-Bus)면 여기서 드레인 — 별도 스레드로 못 띄우는
                # 이유는 core/notify_linux.py 모듈 docstring 참조 (GLib landmine).
                if self.actionable_notifier is not None:
                    try:
                        self.actionable_notifier.pump()
                    except Exception:
                        pass
                # lazy provider 가 클립보드를 소유 중이면(원격 offer placeholder) self-loop
                # 방지를 위해 읽기 skip — 사용자 로컬 복사 시 소유권 회수되어 자동 재개.
                # 수신 클립보드 재시도 대기 중에도 옛 로컬 내용 역발신을 막기 위해 skip.
                if (self._is_network_active()
                        and not self._lazy_owns_clipboard()
                        and not self._has_pending_clip_write()):
                    lazy_gen_before = self._get_lazy_replace_gen()
                    changed, content_type, content = self.clipboard.has_changed()

                    if changed and content is not None:
                        if (self._lazy_owns_clipboard()
                                or self._get_lazy_replace_gen() != lazy_gen_before
                                or self._has_pending_clip_write()):
                            logger.debug(
                                f"[클립보드] lazy 교체/수신 적용 중 변경 감지 폐기: {content_type}"
                            )
                        else:
                            logger.info(f"[클립보드] 변경 감지: {content_type}")
                            if content_type == "files":
                                # v3.0 S2c: eager 전송 대신 offer broadcast (paste 시점 fetch).
                                sent_ok = self._announce_offer(content)
                            elif content_type == "image":
                                # v3.0 S3: 이미지도 lazy — raw bytes 임시 스냅샷 → offer
                                sent_ok = self._announce_image_offer(content)
                            else:
                                # 텍스트만 inline 전송 (작고 즉시성 중요)
                                sent_ok = self._send_clipboard(content_type, content)
                            if sent_ok is False:
                                self.clipboard.invalidate_last_hash()
                            if sent_ok is not None:
                                self._add_to_history(content_type, content)

            except Exception as e:
                logger.error(f"클립보드 모니터링 오류: {e}")

            time.sleep(self.config.clipboard_check_interval)

    def _has_pending_clip_write(self) -> bool:
        """수신된 클립보드 반영을 백그라운드에서 재시도 중이면 True."""
        with self._clip_write_lock:
            return self._pending_clip_write is not None

    def _retry_clipboard_write_loop(self) -> None:
        """수신 클립보드 쓰기 실패(OpenClipboard 경합 등) 시 짧게 재시도한다."""
        try:
            while self.running:
                with self._clip_write_lock:
                    task = self._pending_clip_write
                    apply_lock = getattr(self, "_clip_apply_lock", None)
                    if apply_lock is None:
                        apply_lock = threading.Lock()
                        self._clip_apply_lock = apply_lock
                if task is None:
                    return
                if time.monotonic() > task["deadline"]:
                    with self._clip_write_lock:
                        if (self._pending_clip_write is not None
                                and self._pending_clip_write["seq"] == task["seq"]):
                            self._pending_clip_write = None
                    logger.warning(
                        f"[클립보드] 수신 적용 최종 실패 "
                        f"({CLIP_WRITE_RETRY_WINDOW_SECONDS:.1f}s 재시도 초과): "
                        f"{task['content_type']}"
                    )
                    return
                superseded = False
                ok = False
                with apply_lock:
                    # 쓰기 직전 최신 seq 인지 재확인 — 더 새 수신이 있으면 옛 텍스트 덮어쓰기 차단
                    with self._clip_write_lock:
                        if (self._clip_write_seq != task["seq"]
                                or self._pending_clip_write is None
                                or self._pending_clip_write["seq"] != task["seq"]):
                            superseded = True
                    if not superseded:
                        if self.lazy_provider is not None:
                            try:
                                if self.lazy_provider.owns_clipboard():
                                    self.lazy_provider.clear()
                            except Exception as e:
                                logger.debug(f"lazy_provider 정리 중 무시된 오류: {e}")
                        ok = self.clipboard.set_clipboard_content(
                            task["content_type"], task["content"]
                        )
                if superseded:
                    continue
                if ok:
                    with self._clip_write_lock:
                        if (self._pending_clip_write is not None
                                and self._pending_clip_write["seq"] == task["seq"]):
                            self._pending_clip_write = None
                            logger.info(
                                f"[클립보드] 수신 재시도 적용 성공: {task['content_type']}"
                            )
                            return
                    continue
                time.sleep(CLIP_WRITE_RETRY_INTERVAL_SECONDS)
        finally:
            with self._clip_write_lock:
                self._clip_retry_worker_alive = False
                if self.running and self._pending_clip_write is not None:
                    self._clip_retry_worker_alive = True
                    threading.Thread(
                        target=self._retry_clipboard_write_loop,
                        daemon=True,
                        name="ic-clip-write-retry",
                    ).start()

    def _send_clipboard(self, content_type, content) -> bool:
        """클립보드 내용을 네트워크로 전송"""
        data = {"content_type": content_type, "content": content}

        if self.config.mode == "server" and self.server:
            self.server.broadcast(MSG_CLIPBOARD, data)
            return self.connected_clients > 0
        elif self.config.mode == "client" and self.client:
            return bool(self.client.send(MSG_CLIPBOARD, data))
        return False

    def resend_current_clipboard(self) -> bool:
        """[트레이] 현재 로컬 클립보드 내용을 연결된 기기로 즉시 다시 보낸다."""
        if self._lazy_owns_clipboard():
            self._notify(
                t("클립보드 다시 보내기", self._lang),
                t("보낼 로컬 클립보드 내용이 없습니다", self._lang),
            )
            return False
        content_type, content = self.clipboard.get_clipboard_content()
        if content_type == "empty" or content is None:
            self._notify(
                t("클립보드 다시 보내기", self._lang),
                t("보낼 로컬 클립보드 내용이 없습니다", self._lang),
            )
            return False
        if not self._is_network_active():
            self._notify(
                t("클립보드 다시 보내기", self._lang),
                t("연결된 기기가 없습니다", self._lang),
            )
            return False
        if content_type == "files":
            ok = bool(self._announce_offer(content, force=True))
        elif content_type == "image":
            ok = bool(self._announce_image_offer(content, force=True))
        else:
            ok = self._send_clipboard(content_type, content)
        if ok:
            self.clipboard._last_content_hash = self.clipboard._calculate_hash(
                content_type, content
            )
            seq = self.clipboard._read_seq()
            if seq is not None:
                self.clipboard._last_seq = seq
            logger.info(f"[클립보드] 수동 다시 보내기 완료: {content_type}")
        return ok

    def _apply_received_clipboard(self, content_type, content) -> bool:
        """원격에서 받은 내용을 로컬 클립보드에 넣는다 (텍스트 수신·이미지 «받기» 공용).

        가장 최근 요청만 반영하고, 쓰기에 실패하면 백그라운드에서 짧게 재시도한다.
        Returns: 지금 바로 들어갔으면 True (재시도로 넘겼거나 더 새 수신에 밀리면 False).
        """
        with self._clip_write_lock:
            self._clip_write_seq += 1
            seq = self._clip_write_seq
            self._pending_clip_write = None
            apply_lock = getattr(self, "_clip_apply_lock", None)
            if apply_lock is None:
                apply_lock = threading.Lock()
                self._clip_apply_lock = apply_lock

        ok = False
        with apply_lock:
            with self._clip_write_lock:
                superseded = self._clip_write_seq != seq
            if not superseded:
                # 원격 내용 반영 전 기존 lazy file/image 클립보드 소유권 해제
                if self.lazy_provider is not None:
                    try:
                        if self.lazy_provider.owns_clipboard():
                            self.lazy_provider.clear()
                    except Exception as e:
                        logger.debug(f"lazy_provider 정리 중 무시된 오류: {e}")

                ok = self.clipboard.set_clipboard_content(content_type, content)
                if not ok and self.running:
                    with self._clip_write_lock:
                        if self._clip_write_seq == seq:
                            logger.info(
                                f"[클립보드] 수신 즉시 적용 보류 — 백그라운드 재시도 시작 ({content_type})"
                            )
                            self._pending_clip_write = {
                                "seq": seq,
                                "content_type": content_type,
                                "content": content,
                                "deadline": time.monotonic() + CLIP_WRITE_RETRY_WINDOW_SECONDS,
                            }
                            if not self._clip_retry_worker_alive:
                                self._clip_retry_worker_alive = True
                                threading.Thread(
                                    target=self._retry_clipboard_write_loop,
                                    daemon=True,
                                    name="ic-clip-write-retry",
                                ).start()
        return ok

    def _handle_clipboard_received(self, data):
        """수신된 클립보드 데이터 처리"""
        if not data:
            return

        content_type = data.get("content_type")
        content = data.get("content")

        if content_type and content is not None:
            logger.info(f"[클립보드] 수신: {content_type}")
            self._apply_received_clipboard(content_type, content)

            # _pending_clip_write 등록 이후에 히스토리 저장 — 저장 중 모니터가 옛 클립보드를 역발신하지 않게
            self._add_to_history(content_type, content)

    def _add_to_history(self, content_type, content, offer_id: Optional[str] = None):
        """클립보드 이력에 추가 + 파일에 저장.

        v2.2 R1: history_privacy_mode 가 ON 이고 텍스트가 민감 패턴
        (JWT, AWS key, PEM 등) 을 포함하면 history 저장 skip.
        클립보드 동기화 자체는 영향 없음.
        """
        if (self.config.history_privacy_mode
                and content_type == "text"
                and isinstance(content, str)):
            kind = detect_sensitive_kind(content)
            if kind:
                logger.info(
                    f"[history] 민감 패턴({kind}) 감지로 저장 skip: {len(content)}자"
                )
                return

        entry = {
            "type": content_type,
            "content": content if content_type == "text" else f"[{content_type}]",
            "preview": self._make_preview(content_type, content, lang=self._lang),
            "timestamp": time.time(),
            # 코드 리뷰(2026-07-12, 커밋 49758a0 후속): timestamp 만으로 삭제
            # 대상을 특정하면 두 항목이 같은 time.time() 값을 가질 때(Windows
            # 타이머 해상도 등) 삭제가 동일 timestamp 의 다른 항목까지 함께
            # 지워버린다. 안정적 unique id 를 별도로 부여해 삭제는 반드시
            # id 로만 매칭한다(_watch_history_delete_requests 참조).
            "id": uuid.uuid4().hex,
        }
        if content_type == "files" and isinstance(content, list):
            entry["file_count"] = len(content)
            file_names = self._extract_file_names(content, limit=5)
            if file_names:
                entry["file_names"] = file_names
        if offer_id:
            entry["offer_id"] = offer_id
        # H2: 로컬 모니터 스레드(_monitor_clipboard)와 네트워크 수신 스레드가
        # 동시에 호출할 수 있어 mutate+trim+저장을 한 크리티컬 섹션으로 묶는다.
        # 안 그러면 두 insert 사이에 length 체크가 끼어들어 trim 이 틀어지거나,
        # 파일 쓰기 도중 리스트가 바뀌어 json.dump 가 일관되지 않은 스냅샷을 볼 수 있다.
        with self._history_lock:
            # 2026-09-28 UX 검토 A4: 이력 창이 이제 파일 변경을 실시간 반영하므로,
            # 이력 항목 클릭(재복사) → 모니터가 그 값을 새 복사로 감지 → 같은 텍스트가
            # 맨 위에 중복으로 쌓이는 게 눈앞에서 보이게 됐다. 같은 텍스트는 새로 쌓지
            # 않고 기존 항목을 지워 맨 위로 올린다(최근 사용 순서 유지).
            if content_type == "text":
                self.clipboard_history = [
                    e for e in self.clipboard_history
                    if not (e.get("type") == "text" and e.get("content") == content)
                ]
            elif offer_id:
                # 같은 원격 offer 를 lazy-paste 와 받기 버튼 등으로 다시 수신해도
                # 중복 항목을 쌓지 않고 최신 수신 시점으로 맨 위로 올린다.
                self.clipboard_history = [
                    e for e in self.clipboard_history
                    if e.get("offer_id") != offer_id
                ]
            self.clipboard_history.insert(0, entry)
            if len(self.clipboard_history) > self.config.clipboard_history_size:
                self.clipboard_history.pop()
            self._save_history_file()

    def _restore_clipboard_history(self) -> None:
        """시작 때 clipboard_history.json 을 메모리 이력으로 복원.

        과거엔 self.clipboard_history = [] 로 시작해 재시작(설정 저장·자동 업데이트)
        뒤 첫 새 항목이 파일을 그 1개로 덮었다(a5000 실측 30,890 B → 428 B). 이력 창은
        파일을 직접 읽는 뷰라 메인 메모리가 곧 파일의 원본이어야 한다.
        history_privacy_mode 는 «민감 패턴만 저장 안 함»(core/privacy.py) — 복원과 무관.
        손상 파일은 로더가 .corrupt-<ts> 로 백업하고 빈 목록을 준다.
        """
        loaded, _corrupted = _load_clipboard_history_file(
            Path(self._get_history_file()))
        entries = [e for e in loaded if isinstance(e, dict) and e.get("type")]
        limit = max(0, int(self.config.clipboard_history_size))
        with self._history_lock:
            # 시작 전에 이미 들어온 항목(드묾)이 있으면 그게 더 최신 — 앞에 둔다
            self.clipboard_history = (self.clipboard_history + entries)[:limit]
        if entries:
            logger.info(f"[history] 이전 이력 {len(entries)}개 복원 (상한 {limit})")

    def _save_history_file(self):
        """이력을 JSON 파일에 저장 (별도 프로세스 History 창 공유용, 원자적 쓰기).

        v2.2 R1: POSIX 0o600 권한 적용. history 에는 텍스트 클립보드 내용이
        그대로 들어갈 수 있어 (multi-user 시스템에서) 다른 사용자 읽기 차단.
        Windows 는 user 폴더 ACL 기본이라 별도 처리 불필요.

        H2: 호출자(_add_to_history)가 이미 self._history_lock 을 보유한 상태에서
        호출해야 한다 — self.clipboard_history 를 락 없이 읽지 않기 위함.
        """
        try:
            import json
            import tempfile
            history_file = self._get_history_file()
            dir_name = os.path.dirname(history_file)
            fd, tmp_path = tempfile.mkstemp(dir=dir_name, suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(self.clipboard_history, f, ensure_ascii=False)
                # POSIX 권한 (Windows 는 무시)
                if os.name == "posix":
                    try:
                        os.chmod(tmp_path, 0o600)
                    except OSError:
                        pass
                os.replace(tmp_path, history_file)
            except Exception:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
                raise
        except Exception as e:
            logger.error(f"이력 파일 저장 오류: {e}")

    @staticmethod
    def _get_history_file():
        """이력 파일 경로"""
        from config import _get_config_dir
        return str(_get_config_dir() / "clipboard_history.json")

    @staticmethod
    def _extract_file_names(paths, limit: Optional[int] = None) -> list:
        """경로 목록에서 OS 무관 파일/폴더 basename 목록을 추출한다."""
        if not isinstance(paths, list):
            return []
        names = []
        for p in paths:
            if not isinstance(p, str):
                continue
            cleaned = p.rstrip("/\\")
            if not cleaned:
                continue
            base = cleaned.replace("\\", "/").rsplit("/", 1)[-1]
            if base:
                names.append(base)
                if limit is not None and len(names) >= limit:
                    break
        return names

    @staticmethod
    def _make_preview(content_type, content, lang: str = "ko"):
        """이력 미리보기 텍스트 생성"""
        if content_type == "text":
            return content[:80] + "..." if len(content) > 80 else content
        elif content_type == "image":
            return t("[이미지]", lang)
        elif content_type == "files":
            if isinstance(content, list):
                names = InfiniteClipboard._extract_file_names(content, limit=1)
                if names:
                    if len(content) <= 1:
                        return names[0]
                    return f"{names[0]} {t('외 {n}개', lang).format(n=len(content) - 1)}"
                return t("[파일 {n}개]", lang).format(n=len(content))
            return t("[파일]", lang)
        return t("[알 수 없음]", lang)

    def _record_fetched_to_history(self, offer_id: str, fetched) -> None:
        """원격 lazy-paste / 받기 완료 시 수신된 파일·이미지를 이력에 기록한다."""
        if not isinstance(fetched, FetchedContent):
            return
        if fetched.kind == KIND_IMAGE:
            self._add_to_history("image", fetched.data, offer_id=offer_id)
        elif fetched.kind == KIND_FILE and fetched.paths:
            self._add_to_history("files", list(fetched.paths), offer_id=offer_id)

    # ── 파일 전송 처리 ────────────────────────────────────────────────

    def _handle_file_error_received(self, data):
        """FILE_ERROR 수신 → 송신 중인 전송 중단"""
        transfer_id = data.get("transfer_id")
        if transfer_id:
            self._cancelled_transfers.add(transfer_id)
            # v2.1: manager active state 도 함께 동기화 (transfer_id 일치 시에만 set)
            self.file_manager.cancel_outgoing(transfer_id, reason="error")
            logger.info(f"[파일] 전송 중단 요청 수신: {transfer_id}")
            # C2: 이 전송을 기다리는 _active_fetch 가 있으면 즉시 깨움 (최대 600초
            # hang 방지 — 진행 도중 실패는 이 레거시 FILE_ERROR 경로로만 보고됨)
            self._signal_fetch(transfer_id, fail=data.get("error", "source_error"))

    def _handle_file_cancel(self, data):
        """MSG_FILE_CANCEL 수신 → 송수신 양쪽 cleanup.

        검증 실패 (잘못된 transfer_id 형식 / unknown reason) 시 silent ignore.
        매칭되는 active transfer 가 없어도 silent ignore (이미 정리됨).

        v2.3.1: cleanup 끝나면 MSG_FILE_CANCEL_ACK 송출 — originator UI 가
        "취소 중..." 상태를 정확한 시점에 정리할 수 있게 함. broadcast 라
        originator 가 받으면 의미 있고, 자기 자신이 받으면 silent ignore.
        """
        parsed = Protocol.parse_file_cancel(data)
        if parsed is None:
            return  # 검증 실패 → silent drop
        transfer_id = parsed["transfer_id"]
        reason = parsed["reason"]
        logger.info(f"[파일] CANCEL 수신: {transfer_id} (reason={reason})")

        # 송신 측 정리 — 워커 stop 신호 + state 정리
        cancelled_out = self.file_manager.cancel_outgoing(transfer_id, reason=reason)
        if cancelled_out is not None:
            self._cancelled_transfers.add(transfer_id)
            with self._transfers_lock:
                self.outgoing_files.pop(transfer_id, None)
            self._cancel_transfer_tracking(transfer_id)

        # 수신 측 정리 — 임시 디렉토리 + pending state
        cancelled_in = self.file_manager.cancel_incoming(transfer_id, reason=reason)
        if cancelled_in is not None:
            self.file_manager.cleanup_incoming_artifacts(transfer_id)
            self.file_manager.end_incoming(transfer_id)
            with self._transfers_lock:
                self.pending_transfers.pop(transfer_id, None)
            self._cancel_transfer_tracking(transfer_id)
            # C2: 진행 중이던 fetch 를 취소로 즉시 깨움 (hang 방지)
            self._signal_fetch(transfer_id, fail="cancelled")

        # v2.3.1 ack — 어떤 role 로 cleanup 했는지 originator 에게 통지.
        if cancelled_out is not None:
            role, status = CANCEL_ACK_ROLE_SENDER, CANCEL_ACK_STATUS_OK
        elif cancelled_in is not None:
            role, status = CANCEL_ACK_ROLE_RECEIVER, CANCEL_ACK_STATUS_OK
        else:
            role, status = CANCEL_ACK_ROLE_NONE, CANCEL_ACK_STATUS_UNKNOWN
        try:
            ack_wire = self.protocol.create_file_cancel_ack(transfer_id, role, status)
            self._send_raw_msg(ack_wire)
        except ValueError as e:
            # transfer_id 형식 검증은 parse_file_cancel 에서 통과했으므로 여기 도달 안 함
            logger.warning(f"[파일] cancel_ack 송출 실패: {e}")

    def _handle_file_cancel_ack(self, data):
        """MSG_FILE_CANCEL_ACK 수신 — peer 의 cleanup 완료 신호 (v2.3.1).

        UI 는 transfer_state.json 폴링으로 transfer 가 사라지면 행을 자동 제거하므로
        여기서는 logger 만. 향후 timeout/retry 정책 도입 시 확장 지점.
        검증 실패 / 자기 자신이 보낸 ack / unknown transfer_id 모두 silent.
        """
        parsed = Protocol.parse_file_cancel_ack(data)
        if parsed is None:
            return
        logger.info(
            f"[파일] CANCEL_ACK 수신: {parsed['transfer_id']} "
            f"(peer role={parsed['role']} status={parsed['status']})"
        )

    def _send_msg(self, msg_type, data=None):
        """메시지 전송 헬퍼"""
        if self.config.mode == "server" and self.server:
            self.server.broadcast(msg_type, data)
        elif self.config.mode == "client" and self.client:
            self.client.send(msg_type, data)

    def _send_raw_msg(self, raw_bytes) -> bool:
        """이미 직렬화된 메시지 전송 헬퍼 (바이너리 프레임용)"""
        if self.config.mode == "server" and self.server:
            self.server.broadcast_raw(raw_bytes)
            return self.connected_clients > 0
        elif self.config.mode == "client" and self.client:
            return bool(self.client.send_raw(raw_bytes))
        return False

    # ── v3.0 S2c: targeted 전송 헬퍼 (한 peer 에게만) ──────────────────
    # 서버 모드: peer 소켓에 직접. 클라이언트 모드: 서버로 보내면 서버가 data/meta 의
    # receiver_peer 로 라우팅 (Task 3 의 _server_route). 폴더 규칙 #3 데이터 흐름.

    def _send_msg_to(self, msg_type, data, receiver_peer):
        """JSON 메시지를 receiver_peer 에게만 (data 에 receiver_peer 동봉돼 있어야 함)."""
        ok = True
        if self.config.mode == "server" and self.server:
            ok = self.server.send_to_peer(receiver_peer, msg_type, data)
        elif self.config.mode == "client" and self.client:
            ok = self.client.send(msg_type, data)
        if ok is False:
            # [diag-largefile] 가설 B — targeted relay 실패가 호출부에서 삼켜지는지 확인.
            # 동작은 그대로(raise/취소 없음). 재발 로그에서 이 줄이 보이면 source 는
            # 계속 보냈다고 믿지만 requester 는 일부 프레임을 못 받아 timeout 될 수 있다.
            # NetworkClient.send()는 반환값이 None이므로, False를 명시 반환하는
            # 서버 targeted relay 경로만 진단한다.
            logger.warning(
                f"[diag-largefile] targeted JSON 전송 실패(drop 가능): "
                f"type={msg_type} receiver={receiver_peer[:8]}…"
            )

    def _send_raw_to(self, raw_bytes, receiver_peer) -> bool:
        """직렬화된(raw) 메시지를 receiver_peer 에게만 (meta 에 receiver_peer 동봉).

        Returns: 전송 성공 여부(서버=대상 소켓 송신, 클라이언트=서버로 송신).
        """
        ok = True
        if self.config.mode == "server" and self.server:
            ok = self.server.send_raw_to_peer(receiver_peer, raw_bytes)
        elif self.config.mode == "client" and self.client:
            ok = self.client.send_raw(raw_bytes)
        if ok is False:
            # [diag-largefile] 가설 B — 바이너리 chunk relay 실패가 silently drop 되는지 확인.
            # raw_bytes는 BINARY_MARKER+meta+payload 프레임이라 길이만 남긴다(경로 노출 최소화).
            logger.warning(
                f"[diag-largefile] targeted raw 전송 실패(drop 가능): "
                f"receiver={receiver_peer[:8]}… bytes={len(raw_bytes):,}"
            )
        return ok is not False

    # ── v3.0 S2c: lazy offer/fetch 오케스트레이션 ──────────────────────

    def _announce_offer(self, file_paths, force: bool = False):
        """[source] 파일 복사 감지 → 경로/메타만 보관 + MSG_CLIP_OFFER broadcast.

        eager 전송 안 함. 데이터는 다른 PC 가 paste(fetch) 하는 시점에만 흐른다.
        새 복사는 이전 offer 를 supersede (offer_id 불일치 → 옛 fetch 는 superseded 거부).
        """
        self._cleanup_offer_image()  # 이전 offer 가 이미지였으면 스냅샷 temp 정리
        try:
            metadata = self.file_manager.collect_metadata(file_paths)
        except TransferSizeExceeded as e:
            logger.warning(f"offer 메타데이터 수집 거절: {e}")
            # 알리지 않으면 다른 PC 에 아무것도 안 오는 까닭을 몰라 복사를 되풀이하게 된다
            self._notify(
                t("너무 커서 공유하지 않았어요", self._lang),
                t("한 번에 {limit} GB 까지 공유할 수 있어요 — 나눠서 복사해 주세요", self._lang)
                .format(limit=self.config.max_file_size_gb),
            )
            return None
        except Exception as e:
            logger.error(f"offer 메타데이터 수집 오류: {e}")
            return None
        # offer_id == metadata.transfer_id (둘 다 UUID v4) → offer↔transfer 자연 연결
        offer_id = metadata.transfer_id
        items = [
            {"name": os.path.basename(f["path"]) or f["path"],
             "size": int(f.get("size", 0)), "hash": ""}
            for f in metadata.files
        ]
        created_at = time.time()
        with self._offer_lock:
            self.current_offer = {
                "offer_id": offer_id, "kind": CLIP_OFFER_KIND_FILE,
                "metadata": metadata, "file_paths": file_paths,
                "created_at": created_at,
            }
        try:
            raw = self.protocol.create_clip_offer(
                offer_id, self.config.peer_id, CLIP_OFFER_KIND_FILE,
                items, int(metadata.total_size), created_at,
            )
        except Exception as e:
            logger.error(f"offer 생성 오류: {e}")
            return False
        sent = self._send_raw_msg(raw)  # broadcast (receiver_peer 없음)
        logger.info(
            f"[offer] 알림: {metadata.file_count}개 "
            f"({format_size(metadata.total_size)}) offer={offer_id[:8]}…"
        )
        return sent

    def _offer_image_dir(self):
        """source 측 이미지 offer 스냅샷 임시 디렉토리 (paste 전까지 바이트 보관)."""
        d = Path(tempfile.gettempdir()) / "ic_offer_images"
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
        return d

    def _cleanup_offer_image(self):
        """현재 offer 가 이미지면 그 스냅샷 temp 파일 삭제 (supersede/종료 시).

        M5: 삭제를 _outgoing_fetch_lock 없이 하면, 마침 다른 peer 가 이 offer 를
        paste 해 _serve_fetch(같은 락을 잡고 파일을 스트리밍)가 진행 중일 때
        동시에 os.remove 가 실행될 수 있다. Windows 는 열려 있는 파일을 삭제
        못해(PermissionError, OSError 로 잡혀 조용히 무시됨) temp 파일이 계속
        쌓인다. 같은 락을 잡아 _serve_fetch 가 끝난 뒤에만 삭제되도록 직렬화.
        """
        with self._offer_lock:
            prev = self.current_offer
        if prev and prev.get("_image_temp"):
            with self._outgoing_fetch_lock:
                try:
                    os.remove(prev["_image_temp"])
                except OSError as e:
                    logger.debug(f"이미지 offer 스냅샷 삭제 실패 (무시): {e}")

    def _announce_image_offer(self, png_bytes, force: bool = False):
        """[source] 이미지 복사 → 바이트를 임시 파일로 스냅샷 + MSG_CLIP_OFFER(kind=image).

        파일과 달리 클립보드 이미지는 디스크 경로가 없으므로, copy 시점에 바이트를
        임시 파일로 떠 두고(다른 PC 가 paste 할 때 그 파일을 단일-파일 전송으로 보냄).
        네트워크 전송은 paste 시점에만 발생(0바이트 copy 유지).

        2026-07-11 capture-only 최적화: `ClipboardManager.get_clipboard_content()`
        가 이제 이미지를 raw PNG bytes 로 반환(과거엔 base64 str → 여기서 다시
        decode, 로컬 파일 쓰기만 하는 경로에 순수 왕복 오버헤드였음). 네트워크로는
        절대 안 나가므로(offer 는 메타만 broadcast) base64 를 거칠 이유가 없다.
        """
        if not png_bytes:
            return None
        img_hash = _canonical_image_hash(png_bytes)
        if not force:
            now = time.time()
            with self._offer_lock:
                for ro in self.received_offers.values():
                    if ro.get("kind") != CLIP_OFFER_KIND_IMAGE:
                        continue
                    if (now - ro.get("_registered_at", 0)) >= OFFER_ECHO_SUPPRESS_SECONDS:
                        continue
                    ritems = ro.get("items") or []
                    if ritems and ritems[0].get("hash") == img_hash:
                        logger.info(
                            "[offer] 방금 수신한 원격 이미지와 동일 픽셀 감지 — 반사 offer 생략"
                        )
                        return None
                if (img_hash in self._applied_image_hashes
                        and (now - self._applied_image_at) < OFFER_ECHO_SUPPRESS_SECONDS):
                    logger.info("[offer] «받기» 로 넣은 이미지 감지 — 반사 offer 생략")
                    return None
                prev = self.current_offer
                if (prev and prev.get("kind") == CLIP_OFFER_KIND_IMAGE
                        and prev.get("_content_sig") == img_hash
                        and (now - prev.get("created_at", 0)) < SAME_OFFER_DEBOUNCE_SECONDS):
                    logger.debug("[offer] 동일 이미지 초단기 중복 감지 — 발신 생략")
                    return None
        self._cleanup_offer_image()  # 이전 이미지 offer 스냅샷 정리
        try:
            tmp_dir = self._offer_image_dir()
            fd, tmp_path = tempfile.mkstemp(prefix="ic_offer_img_", suffix=".png", dir=tmp_dir)
            with os.fdopen(fd, "wb") as f:
                f.write(png_bytes)
        except Exception as e:
            logger.error(f"이미지 스냅샷 오류: {e}")
            return False
        try:
            metadata = self.file_manager.collect_metadata([tmp_path])
        except Exception as e:
            logger.error(f"이미지 offer 메타데이터 오류: {e}")
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            return False
        offer_id = metadata.transfer_id
        items = [{"name": "clipboard.png", "size": len(png_bytes), "hash": img_hash}]
        created_at = time.time()
        with self._offer_lock:
            self.current_offer = {
                "offer_id": offer_id, "kind": CLIP_OFFER_KIND_IMAGE,
                "metadata": metadata, "file_paths": [tmp_path],
                "created_at": created_at, "_image_temp": tmp_path,
                "_content_sig": img_hash,
            }
        try:
            raw = self.protocol.create_clip_offer(
                offer_id, self.config.peer_id, CLIP_OFFER_KIND_IMAGE,
                items, len(png_bytes), created_at,
            )
        except Exception as e:
            logger.error(f"이미지 offer 생성 오류: {e}")
            return False
        sent = self._send_raw_msg(raw)  # broadcast
        logger.info(
            f"[offer] 이미지 알림: {format_size(len(png_bytes))} offer={offer_id[:8]}…"
        )
        return sent

    def _ensure_lazy_provider(self):
        """[receiver] 첫 offer 수신 시 OS lazy provider 1회 생성 (없으면 None=fallback)."""
        if not self._lazy_provider_inited:
            self._lazy_provider_inited = True
            try:
                self.lazy_provider = get_lazy_provider()
            except Exception as e:
                logger.warning(f"lazy provider 생성 실패 — fallback: {e}")
                self.lazy_provider = None
            if self.lazy_provider is None:
                logger.info("[offer] lazy provider 없음 (헤드리스/미지원) — 받기 fallback 대상")
        return self.lazy_provider

    def _ensure_actionable_notifier(self):
        """[receiver] 첫 receivable offer 시 액션 알림 백엔드를 백그라운드로 lazy-init.

        `_add_receivable`→`_handle_clip_offer` 는 그 피어 연결의 네트워크 메시지
        처리 스레드에서 호출된다. `get_actionable_notifier()` 생성 자체를 이
        스레드에서 기다리면, macOS 백엔드(core/notify_mac.py)의 비동기 알림 권한
        요청이 최대 5초(+사용자가 권한 팝업에 응답하는 시간) 그 스레드를 막아
        같은 피어의 후속 메시지 처리가 지연된다(2026-07-10 리뷰 발견). 그래서
        생성은 별도 스레드에 위임하고, 아직 준비 전이면 이번 호출은 None(=기존
        plyer 알림 폴백)으로 처리 — 다음 offer 부터는 준비된 인스턴스를 즉시 재사용.
        """
        if not self._actionable_notifier_inited:
            self._actionable_notifier_inited = True

            def _init():
                try:
                    self.actionable_notifier = get_actionable_notifier()
                except Exception as e:
                    logger.warning(f"actionable notifier 생성 실패 — 일반 알림으로 폴백: {e}")
                    self.actionable_notifier = None
            threading.Thread(target=_init, daemon=True).start()
            return None
        return self.actionable_notifier

    def _handle_clip_offer(self, data):
        """[receiver] MSG_CLIP_OFFER 수신 → lazy provider 에 등록 (paste 시 fetch)."""
        offer = self.protocol.parse_clip_offer(data)
        if offer is None:
            return
        # 자기 자신의 offer 는 무시 (broadcast 가 되돌아온 경우)
        if offer["source_peer"] == self.config.peer_id:
            return
        offer_id = offer["offer_id"]
        source_peer = offer["source_peer"]
        with self._offer_lock:
            # 새 offer 는 같은 발신자(source_peer)의 이전 offer 만 supersede — 무관한
            # 다른 발신자의 대기 항목이 통째로 사라지는 버그(2026-07-10 제보) 수정.
            # _registered_at: fetch grace 기준 시각. 등록(클립보드 placeholder) 직전에
            # 박아두면 그 직후 OS 셸의 즉시 peek 까지 grace 안에 들어와 차단된다(race 없음).
            offer["_registered_at"] = time.time()
            self.received_offers = {
                oid: o for oid, o in self.received_offers.items()
                if o.get("source_peer") != source_peer
            }
            self.received_offers[offer_id] = offer
            # 같은 발신자의 이전 받기 fallback 잔여만 정리 (supersede)
            stale_receivable = {
                oid for oid, o in self.receivable_offers.items()
                if o.get("source_peer") == source_peer
            }
            for oid in stale_receivable:
                self.receivable_offers.pop(oid, None)
            old_receivable = bool(stale_receivable)
        for oid in sorted(stale_receivable):
            # 파일명은 넣지 않는다(stale-receivable-clear-log) — 대체 사실만.
            logger.info(
                f"[offer] 이전 받기 항목 대체: old={oid[:8]}… new={offer_id[:8]}… "
                f"peer={source_peer[:8]}…"
            )
        # v3.0.5: 기본은 명시적 '받기' 모드 — 받는 PC 가 클립보드를 소유하지 않으므로
        # 클립보드 매니저/파일인식 앱의 자동 read 가 paste 없이 전송을 트리거하지 못한다
        # (함정 #28: Wayland 는 peek vs paste 구분 신호가 없어 paste-트리거 lazy 가 샘).
        # config.lazy_paste=True 면 자동 peek 없는 환경 한정 기존 paste-트리거 lazy 등록.
        #
        # 2026-07-12 mac-studio 오딧(eager-fetch-tradeoff) + NotebookLM 55소스 딥
        # 리서치로 확정(함정 #40): macOS `NSPasteboardItem` provider 콜백은 파라미터에
        # 호출자 정보가 전혀 없어 "진짜 paste" vs "Finder 자동 peek"을 구분할 공개 API가
        # 없다(NSFilePromiseProvider/Receiver 도 드래그앤드롭 전용이라 적용 불가 — 크래시
        # 남, Stack Overflow #79653316). grace=0(함정 #38)이라 macOS 는 사실상 매 offer
        # 를 즉시 fetch — 대용량 파일이 이 경로로 새면 대역폭 낭비 + 전송창이 사용자가
        # paste 하지도 않았는데 뜬다(_NOTIFY_SIZE_THRESHOLD 이상 receive 시 auto-popup).
        # 완전한 해결책은 없다고 결론(design 판단, A안 채택) — macOS 는
        # config.lazy_size_threshold_mb(기본 100MB, 설정창에서 사용자가 직접 조절)
        # 이상이면 lazy 등록 자체를 생략하고 명시 '받기' 모드로 강제 폴백해 대역폭/전송창
        # 노출을 막는다. 그 미만 파일은 여전히 복사만 해도 자동 수신됨(설정창 경고 참조).
        # 2026-07-12 mac-studio 실사용 피드백: 하드코딩 10MB(_NOTIFY_SIZE_THRESHOLD,
        # 원래는 전송창 auto-popup 임계값)가 너무 자주 걸려 불편하다 해서 별도
        # 설정 가능 필드로 분리 — 문턱을 올리면 10MB~문턱 구간 파일도 전송창이
        # 자동으로 뜰 수 있음(트레이드오프를 사용자가 명시적으로 감수, 강제 아님).
        raw_total_size = offer.get("total_size")
        has_valid_size = (
            isinstance(raw_total_size, (int, float))
            and not isinstance(raw_total_size, bool)
            and raw_total_size >= 0
        )
        lazy_threshold_bytes = (
            getattr(self.config, "lazy_size_threshold_mb", 100) * 1024 * 1024
        )
        macos_large_file = (
            platform.system() == "Darwin"
            and offer.get("total_size", 0) >= lazy_threshold_bytes
        )
        wayland_large_file = (
            detect_backend() == BACKEND_WAYLAND
            and (not has_valid_size or raw_total_size > WAYLAND_LAZY_MAX_BYTES)
        )
        lazy_paste_enabled = bool(getattr(self.config, "lazy_paste", False))
        ok = False
        if lazy_paste_enabled and not macos_large_file and not wayland_large_file:
            provider = self._ensure_lazy_provider()
            if provider is not None and provider.is_supported(offer["kind"]):
                with self._lazy_replace_lock:
                    self._lazy_replacing += 1
                    self._lazy_replace_gen += 1
                try:
                    provider.clear()  # 이전 등록 해제 (supersede)
                    ok = provider.register_offer(offer, self._provider_fetch)
                except Exception as e:
                    logger.warning(f"offer 등록 실패 — 받기 모드로: {e}")
                    ok = False
                finally:
                    with self._lazy_replace_lock:
                        self._lazy_replacing -= 1
                        if ok:
                            self._lazy_replace_gen += 1
        elif lazy_paste_enabled and wayland_large_file:
            if has_valid_size:
                logger.info(
                    f"[offer] Wayland 대용량({format_size(int(raw_total_size))} > "
                    f"{format_size(WAYLAND_LAZY_MAX_BYTES)}) — 받기 모드로 전환: "
                    f"offer={offer_id[:8]}…"
                )
            else:
                logger.info(
                    f"[offer] Wayland 크기 미상(total_size={raw_total_size!r}) — "
                    f"받기 모드로 전환: offer={offer_id[:8]}…"
                )
        if ok:
            # opt-in lazy paste — Ctrl+V 로 바로 가져옴. 알림 무음 (Gate S4).
            logger.info(f"[offer] 수신·등록(OK, lazy-paste): offer={offer_id[:8]}… peer={source_peer[:8]}…")
            if old_receivable:
                self._save_transfer_state(force=True)  # 옛 받기 목록 비움 반영
                # 받기 알림이 새로 뜨지 않으니(교체 없음) 옛 «받기» 알림은 직접 회수.
                # 네트워크 수신 스레드에서 D-Bus 타임아웃(2s) 등으로 직후 fetch 패킷
                # 수신을 막지 않도록 백그라운드로 위임한다.
                self._withdraw_receivable_notifications_async(stale_receivable)
                self._fallback_notified_peers.discard(source_peer)
                self._notify_state_changed()
        else:
            # 받기 모드 폴백(macos_large_file / wayland_large_file / 미지원 kind / 등록 실패 등):
            # 이전 소용량 lazy offer·캐시가 provider 에 남아 있으면 Ctrl+V 시 구 파일이
            # 붙여넣어지므로, 이미 초기화된 provider 가 있을 때만 안전하게 정리한다.
            if self.lazy_provider is not None:
                try:
                    self.lazy_provider.clear()
                except Exception as e:
                    logger.debug(f"받기 모드 전환 중 lazy_provider 정리 무시된 오류: {e}")
            # 기본 경로 — 명시적 '받기' (알림 + 전송창 받기 행). 자동 전송 없음.
            self._add_receivable(offer)
            logger.info(f"[offer] 수신(받기 모드): offer={offer_id[:8]}… peer={source_peer[:8]}…")

    def _fetch_timeout(self, total_size: int) -> float:
        """fetch 하드 타임아웃 (Rec 2). 크기 비례 + 하한/상한."""
        return max(30.0, min(600.0, total_size / (256 * 1024)))

    def _load_resume_for_offer(self, offer_id, offer):
        """[receiver] 이 offer 에 대한 이전 체크포인트가 있으면 이어받기 힌트로 변환.

        transfer_id == offer_id 라 같은 offer 를 재fetch 하면 이전 시도의
        체크포인트(core.file_transfer.CheckpointManager)를 그대로 조회할 수
        있다. 체크포인트가 가리키는 파일이 지금 offer 의 파일 목록과 어긋나면
        (오퍼가 그 사이 바뀌었거나 stale) 안전하게 무시하고 처음부터 fetch한다
        — 부분 적용은 하지 않는다.
        """
        try:
            checkpoint = self.checkpoint_manager.load(offer_id)
        except Exception:
            return None
        if checkpoint is None:
            return None
        # offer["items"]["name"] 은 표시용 basename 뿐(_announce_offer 참조,
        # 폴더 전송은 하위 경로를 포함하는 rel path 라 basename 비교로 대조).
        offer_basenames = {item.get("name") for item in (offer.get("items") or [])}
        candidates = list(checkpoint.completed_files)
        if checkpoint.current_file:
            candidates.append(checkpoint.current_file)
        if not candidates or not all(
            os.path.basename(c) in offer_basenames for c in candidates
        ):
            return None
        return {
            "completed_files": checkpoint.completed_files,
            "current_file": checkpoint.current_file,
            "last_chunk_index": checkpoint.last_chunk_index,
        }

    def _fetch_offer(self, offer_id):
        """[receiver] lazy provider 콜백 — paste 시점 **동기** fetch.

        FetchedContent(kind=file, paths=[스테이징 경로]) 반환, 실패 시 예외(→provider
        가 빈 결과 처리 → 받기 fallback). invariant (A): 한 시점 1개 fetch (_fetch_lock).
        """
        with self._fetch_lock:
            with self._offer_lock:
                offer = self.received_offers.get(offer_id)
            if offer is None:
                raise FetchFailure("unknown_offer", f"알 수 없는 offer: {offer_id}")
            source_peer = offer["source_peer"]
            # 리뷰 발견: received_offers 는 최신 offer 1개만 유지하는 supersede
            # 캐시라, 이 fetch 가 끝나기 전에 다른 offer(다른 peer 포함)가 도착
            # 하면 evict 된다. transfer_id(==offer_id) 별로 source_peer 를 별도
            # 보관해 이 fetch 진행 중엔 H7 타겟 라우팅이 항상 조회 가능하게 함.
            with self._transfers_lock:
                self._transfer_source_peers[offer_id] = source_peer
            total = int(offer.get("total_size", 0))
            # Rec 3: requester 가 fetch 전에 저장 공간 검사 (실제 저장 위치 근사)
            if not self.file_manager.check_disk_space(total):
                raise FetchFailure("no_space", "저장 공간 부족")
            event = threading.Event()
            with self._active_fetch_lock:
                self._active_fetch = {
                    "offer_id": offer_id, "transfer_id": offer_id,
                    "event": event, "paths": None, "fail": None,
                    # [diag-largefile] timeout 로그에서 마지막 수신 진행 상황을 남기기 위한 필드.
                    "last_chunk_index": None, "last_chunk_file": None,
                }
            try:
                resume = self._load_resume_for_offer(offer_id, offer)
                raw = self.protocol.create_clip_fetch(
                    offer_id, self.config.peer_id, receiver_peer=source_peer,
                    resume=resume,
                )
                if not self._send_raw_to(raw, source_peer):
                    # 연결이 없으면 응답이 올 길이 없다 — 하드 타임아웃까지 기다리지 않는다.
                    raise FetchFailure(FETCH_FAIL_OFFLINE, "원본 PC 로 fetch 요청을 보내지 못함")
                timeout = self._fetch_timeout(total)
                if not event.wait(timeout=timeout):
                    # [diag-largefile] 가설 C — 타임아웃 실패의 성격 판별.
                    # 마지막으로 수신한 chunk 진행 상황을 함께 남긴다:
                    #   last_chunk 가 계속 늘던 중이면 → 정상 전송인데 timeout 이
                    #     너무 빡빡한 것(가설 C). _fetch_timeout 의 256KB/s 가정 재검토.
                    #   last_chunk 가 None/정체면 → 프레임이 아예 안 옴(가설 A/B:
                    #     스트림 desync 또는 relay silent drop). 위 diag 로그와 대조.
                    with self._active_fetch_lock:
                        af = self._active_fetch or {}
                        last_idx = af.get("last_chunk_index")
                        last_file = af.get("last_chunk_file")
                    logger.warning(
                        f"[diag-largefile] fetch 타임아웃 — offer={offer_id[:8]}… "
                        f"total={total:,}B timeout={timeout:.0f}s "
                        f"last_chunk={last_idx} file={last_file!r} "
                        "(last_chunk 증가중이면 가설 C=타임아웃 과소, "
                        "None/정체면 가설 A/B=프레임 미수신)"
                    )
                    raise FetchFailure("timeout", f"fetch 타임아웃 ({timeout:.0f}s)")
                with self._active_fetch_lock:
                    af = self._active_fetch or {}
                    fail = af.get("fail")
                    paths = af.get("paths")
                if fail:
                    raise FetchFailure(fail, f"fetch 실패: {fail}")
                if not paths:
                    raise FetchFailure("fetch_empty", "fetch 결과 없음")
                # v3.0 S3: 이미지는 조립된 단일 파일을 바이트로 읽어 data 로 반환
                # (provider 가 image/png 으로 OS 클립보드에 제공). 파일은 paths 그대로.
                if offer.get("kind") == CLIP_OFFER_KIND_IMAGE:
                    with open(paths[0], "rb") as f:
                        return FetchedContent(kind=KIND_IMAGE, data=f.read())
                return FetchedContent(kind=KIND_FILE, paths=list(paths))
            finally:
                with self._active_fetch_lock:
                    self._active_fetch = None

    def _fail_active_fetch_on_disconnect(self, peer_id=None) -> None:
        """[receiver] 연결이 끊기면 진행 중 fetch 를 즉시 실패시킨다(FETCH_FAIL_OFFLINE).

        끊긴 연결로는 청크가 다시 오지 않는데 알리지 않으면 fetch 는 하드 타임아웃(최대
        600s)까지 기다린다 — macOS 는 그동안 메인 스레드가 paste 콜백 안에 묶인다
        (2026-09-28 mac 실기: 재연결 뒤 두 번째 fetch 가 청크 0개로 256s 대기).
        peer_id 가 주어지면(서버 모드) 그 peer 가 원본인 fetch 만 실패시킨다.
        연결 플래그를 먼저 내린 뒤 불러야 한다 — fetch 쪽은 요청 송신 실패로 같은 상황을
        잡으므로(`_fetch_offer`) 둘 사이에 신호가 빠지지 않는다.
        """
        with self._active_fetch_lock:
            af = self._active_fetch
            transfer_id = af.get("transfer_id") if af else None
        if not transfer_id:
            return
        if peer_id is not None:
            with self._transfers_lock:
                source_peer = self._transfer_source_peers.get(transfer_id, "")
            if source_peer != peer_id:
                return
        if self._signal_fetch(transfer_id, fail=FETCH_FAIL_OFFLINE):
            logger.info(f"[fetch] 연결 끊김 — 진행 중 fetch 실패 처리 offer={transfer_id[:8]}…")

    def _signal_fetch(self, transfer_id, paths=None, fail=None) -> bool:
        """[receiver] 진행 중 fetch 에 결과/실패 전달 + 대기 해제. 매칭 시 True."""
        with self._active_fetch_lock:
            af = self._active_fetch
            if af is None or af.get("transfer_id") != transfer_id:
                return False
            if fail is not None:
                af["fail"] = af.get("fail") or fail  # 먼저 온 사유가 더 구체적이다
            else:
                af["paths"] = paths
            af["event"].set()
            return True

    def _source_peer_for_transfer(self, transfer_id) -> str:
        """[receiver] H7: transfer_id(==offer_id)로 이 전송의 source peer 조회.

        MSG_FILE_ERROR 를 broadcast 하면 무관한 피어에게 전송 실패 상세(파일 경로 등)
        가 노출된다 — 그 peer 에게만 targeted 전송하기 위해 조회한다.

        리뷰 발견: 원래 received_offers(offer_id 1개만 유지하는 supersede 캐시)
        를 봤는데, 무관한 다른 peer 의 새 offer 가 broadcast 되기만 해도 그
        캐시가 통째로 교체돼 이 전송의 source_peer 조회가 실패했다(→ 실패 시
        broadcast 로 새서 H7 이 막던 정보 노출이 재현). _fetch_offer 가 채우는
        transfer_id 전용 `_transfer_source_peers` 를 우선 조회하고, 없으면
        received_offers 로 폴백한다(예: "받기" 흐름 등 다른 경로 대비).
        둘 다 없으면 빈 문자열(호출부가 broadcast 로 graceful degrade)."""
        with self._transfers_lock:
            source_peer = self._transfer_source_peers.get(transfer_id, "")
        if source_peer:
            return source_peer
        with self._offer_lock:
            offer = self.received_offers.get(transfer_id)
        return offer.get("source_peer", "") if offer else ""

    def _handle_clip_fetch(self, data):
        """[source] MSG_CLIP_FETCH 수신 → offer 검증 후 requester 에게만 전송 시작."""
        parsed = self.protocol.parse_clip_fetch(data)
        if parsed is None:
            return
        offer_id = parsed["offer_id"]
        requester = parsed["requester_peer"]
        with self._offer_lock:
            offer = self.current_offer
        if offer is None or offer.get("offer_id") != offer_id:
            self._send_fetch_fail(offer_id, FETCH_FAIL_SUPERSEDED, requester)
            return
        if time.time() - offer["created_at"] > self.config.offer_ttl_hours * 3600:
            self._send_fetch_fail(offer_id, FETCH_FAIL_EXPIRED, requester)
            return
        if not all(os.path.exists(p) for p in offer["file_paths"]):
            self._send_fetch_fail(offer_id, FETCH_FAIL_MISSING, requester)
            return
        resume = parsed.get("resume") or {}
        threading.Thread(
            target=self._serve_fetch, args=(offer, requester, resume), daemon=True,
        ).start()

    def _serve_fetch(self, offer, requester, resume=None):
        """[source] fetch 응답 — requester 에게만 FILE_READY + 파일 전송. (A) 직렬화.

        resume: receiver 가 보낸 이어받기 힌트(completed_files/current_file/
        last_chunk_index) — 없으면 처음부터(기존과 동일).
        """
        resume = resume or {}
        with self._outgoing_fetch_lock:  # invariant (A): 한 시점 1개 outgoing
            offer_id = offer["offer_id"]
            try:
                metadata = offer["metadata"]
                file_paths = offer["file_paths"]
                # 앞 전송이 끝나길 기다리는 사이 새 복사가 이미지 스냅샷을 지웠을 수 있다
                # (_cleanup_offer_image 도 이 락을 잡는다). 그대로 보내면 파일 없이 «완료» 만
                # 가서 수신측이 시간 초과까지 기다린다 — 즉시 실패를 알린다.
                if not all(os.path.exists(p) for p in file_paths):
                    # 이미지 스냅샷은 새 복사로 교체될 때만 지워진다
                    reason = FETCH_FAIL_SUPERSEDED if offer.get("_image_temp") else FETCH_FAIL_MISSING
                    logger.info(f"[fetch] 대기 중 원본이 사라짐: offer={offer_id[:8]}… reason={reason}")
                    self._send_fetch_fail(offer_id, reason, requester)
                    return
                # 수신측 pending 등록용 FILE_READY (targeted, receiver_peer 동봉)
                ready = metadata.to_dict()
                ready["receiver_peer"] = requester
                self._send_msg_to(MSG_FILE_READY, ready, requester)
                # active outgoing state (직렬화돼 supersede 발생 안 함)
                self.file_manager.begin_outgoing(metadata, file_paths)
                with self._transfers_lock:
                    self.outgoing_files[offer_id] = (metadata, file_paths)
                self._send_files(
                    offer_id, metadata, file_paths, receiver_peer=requester,
                    completed_files=set(resume.get("completed_files") or []),
                    resume_file=resume.get("current_file", ""),
                    resume_chunk_index=max(0, resume.get("last_chunk_index", -1) + 1),
                )
            except Exception as e:
                logger.error(f"[fetch] 응답 오류: {e}")
                self._send_fetch_fail(offer_id, FETCH_FAIL_ERROR, requester)

    def _send_fetch_fail(self, offer_id, reason, requester):
        """[source] requester 에게만 MSG_CLIP_FETCH_FAIL."""
        try:
            raw = self.protocol.create_clip_fetch_fail(
                offer_id, reason, receiver_peer=requester,
            )
            self._send_raw_to(raw, requester)
            logger.info(f"[fetch] 거부({reason}) → {requester[:8]}… offer={offer_id[:8]}…")
        except Exception as e:
            logger.warning(f"FETCH_FAIL 송출 실패: {e}")

    def _handle_clip_fetch_fail(self, data):
        """[receiver] MSG_CLIP_FETCH_FAIL 수신 → 진행 중 fetch 실패 처리."""
        parsed = self.protocol.parse_clip_fetch_fail(data)
        if parsed is None:
            return
        self._signal_fetch(parsed["offer_id"], fail=parsed["reason"])

    # ── v3.0 S4: 받기 fallback (lazy 미지원/실패 시 수동 수신) ──────────

    def _provider_fetch(self, offer_id):
        """provider 콜백용 래퍼 — paste 실패 시 알림 후 re-raise(provider 가 빈 결과).

        클립보드는 보존된다(provider 가 아무것도 안 내주면 OS 는 이전 내용 유지). Gate S4.

        **v3.0.3 타이밍 가드**: 등록 직후 `fetch_grace_seconds` 안에 들어온 read 는 OS 셸
        (Windows explorer.exe)/DE 의 즉시 peek 으로 간주해 fetch 하지 않는다(GracePeek 으로
        조용히 빈 결과 → 전송 안 함). 진짜 paste 는 항상 grace 보다 한참 뒤라 정상 전송된다.
        provider 의 1회 캐시는 GracePeek 시 채워지지 않으므로(예외=미캐시) 이후 진짜 paste 가
        다시 콜백을 호출한다. grace=0 이면 가드 끔(eager). (받기 버튼은 _fetch_offer 직접
        호출이라 grace 무관 — 명시적 수신은 즉시.)

        **소용량 예외(`SMALL_FILE_GRACE_BYPASS_BYTES`, 5 MiB 이하)**:
        크기가 0 이상 5 MiB 이하인 파일/이미지는 grace 안이라도 즉시 허용한다. Linux Wayland
        등 호출자 식별이 없는 환경에서 2.0s 고정 대기가 로컬처럼 빠른 Ctrl+C→Ctrl+V 1회를
        씹히게 하는 체감 문제를 막기 위함이며, 전송창 자동 팝업 임계값(`_NOTIFY_SIZE_THRESHOLD`,
        10 MB) 미만이라 자동 peek 이 먼저 읽더라도 알림/전송창 없이 캐시만 채워진다.
        `total_size` 가 누락된 경우에는 보수적으로 기존 grace 를 유지한다.

        **macOS 는 이 가드에서 항상 제외된다(함정 #38, 2026-07-11 mac-studio 실기 확정)**:
        `NSPasteboardItem` 의 data provider 콜백은 pasteboard 세대(generation)당 정확히
        1회만 온다 — grace 가 그 유일한 호출을 거부하면 offer 가 영구적으로 죽고(재시도
        콜백이 다시 안 옴), Windows/Linux 전제인 "자동 peek 과 진짜 paste 는 별개 이벤트"가
        macOS 엔 성립하지 않는다(grace=2.0 3/3 실패 → grace=0 5/5 성공, 다양한 크기/발신
        OS 로 실측, 스퓨리어스 재전송 부작용 없음). Windows(함정 #27)/Linux(함정 #28) 쪽
        grace 로직은 그대로 유지 — 거긴 자동 peek 이 진짜 별개 이벤트라 grace 가 여전히
        유효하다.
        """
        grace = float(getattr(self.config, "fetch_grace_seconds", 0) or 0)
        if platform.system() == "Darwin":
            grace = 0
        if grace > 0:
            with self._offer_lock:
                offer = self.received_offers.get(offer_id)
                reg_at = offer.get("_registered_at", 0) if offer else 0
                total_size = offer.get("total_size") if offer else None
            elapsed = time.time() - reg_at if reg_at else grace
            if reg_at and elapsed < grace:
                is_small_offer = (
                    isinstance(total_size, (int, float))
                    and not isinstance(total_size, bool)
                    and 0 <= total_size <= SMALL_FILE_GRACE_BYPASS_BYTES
                )
                if is_small_offer:
                    logger.info(
                        f"[offer] 소용량 grace 생략 즉시 허용 "
                        f"({format_size(int(total_size))} <= {format_size(SMALL_FILE_GRACE_BYPASS_BYTES)}, "
                        f"{elapsed:.2f}s < {grace:.1f}s) offer={offer_id[:8]}…"
                    )
                else:
                    is_user_paste = (
                        elapsed >= HARD_PEEK_GRACE_SECONDS
                        and self.lazy_provider is not None
                        and getattr(self.lazy_provider, "is_likely_user_paste", lambda: False)()
                    )
                    if is_user_paste:
                        logger.info(
                            f"[offer] grace 구간 내 사용자 붙여넣기 허용 "
                            f"({elapsed:.2f}s < {grace:.1f}s) offer={offer_id[:8]}…"
                        )
                    else:
                        logger.info(
                            f"[offer] grace peek 무시 ({elapsed:.2f}s < {grace:.1f}s) "
                            f"— 전송 안 함 offer={offer_id[:8]}…"
                        )
                        raise _GracePeek(offer_id)
        try:
            fetched = self._fetch_offer(offer_id)
        except _GracePeek:
            raise  # 가드 — 알림 없이 provider 가 빈 결과 처리
        except Exception:
            with self._offer_lock:
                offer = self.received_offers.get(offer_id)
            name = self._offer_display_name(offer, self._lang) if offer else t("파일", self._lang)
            self._notify(
                t("받기 실패", self._lang),
                t("{name} — 원본에서 받을 수 없음 (클립보드 유지)", self._lang).format(name=name),
            )
            raise
        self._record_fetched_to_history(offer_id, fetched)
        return fetched

    @staticmethod
    def _offer_display_name(offer, lang: str = "ko") -> str:
        """offer items → 표시 이름 ('a.txt' 또는 'a.txt 외 2개')."""
        if not offer:
            return t("파일", lang)
        items = offer.get("items") or []
        if not items:
            return t("파일", lang)
        first = items[0].get("name") or t("파일", lang)
        if len(items) == 1:
            return first
        return f"{first} {t('외 {n}개', lang).format(n=len(items) - 1)}"

    @staticmethod
    def _receivable_entry(offer, name) -> dict:
        """receivable_offers 항목 — transfer_state.json 으로 창에 보이고 재시작 때 복원 원천.

        items 는 창이 안 쓰지만 복원 뒤 이어받기(_load_resume_for_offer)용으로 같이 남긴다.
        """
        return {
            "offer_id": offer["offer_id"],
            "source_peer": offer["source_peer"],
            "name": name,
            "kind": offer["kind"],
            "total_size": int(offer.get("total_size", 0)),
            "created_at": offer.get("created_at", time.time()),
            "items": offer.get("items") or [],
        }

    def _add_receivable(self, offer) -> None:
        """받기 fallback 대상 등록 + 알림 + 전송창 갱신용 상태 저장."""
        name = self._offer_display_name(offer, self._lang)
        with self._offer_lock:
            self.receivable_offers[offer["offer_id"]] = self._receivable_entry(offer, name)
        self._save_transfer_state(force=True)
        self._notify_state_changed()

        offer_id = offer["offer_id"]
        source_peer = offer["source_peer"]
        title = t("파일 받기", self._lang)
        notifier = self._ensure_actionable_notifier()
        shown = False
        if notifier is not None:
            try:
                shown = notifier.notify_receivable(
                    offer_id, title,
                    t("{name} ({size})", self._lang).format(
                        name=name, size=format_size(int(offer.get("total_size", 0))),
                    ),
                    t("받기", self._lang), t("무시", self._lang),
                    on_receive=lambda oid=offer_id: threading.Thread(
                        target=self._receive_offer, args=(oid,), daemon=True,
                    ).start(),
                    # 발신자별 슬롯 — 같은 발신자의 새 offer 는 옛 알림을 교체한다.
                    slot=source_peer,
                )
            except Exception as e:
                logger.warning(f"actionable 알림 실패 — 일반 알림으로 폴백: {e}")
                shown = False
        if shown:
            self._fallback_notified_peers.discard(source_peer)
            return
        # 폴백 — OS 알림 자체가 불가한 환경이면 전송 창을 자동으로 띄워 신호 전달.
        if self._fallback_notify_unavailable:
            self._launch_transfer_window()
            return
        # 액션 버튼 없는 일반 알림 — 같은 발신자 연속은 1건만(전송창이 최신 목록).
        with self._offer_lock:
            already = source_peer in self._fallback_notified_peers
        if already:
            logger.debug(f"[offer] 일반 받기 알림 생략 — 같은 발신자 미수신 항목 있음: peer={source_peer[:8]}…")
            return
        notified = self._notify(
            title,
            t("{name} — 전송 창에서 [받기]", self._lang).format(name=name),
        )
        if notified is False:
            # 알림이 실제로 실패했으므로 이 발신자를 '이미 알림' 집합에 넣지 않고
            # 이후 오퍼도 전송 창 자동 표시로 보완한다.
            self._fallback_notify_unavailable = True
            self._launch_transfer_window()
            return
        with self._offer_lock:
            self._fallback_notified_peers.add(source_peer)

    def _withdraw_receivable_notification(self, offer_id) -> None:
        """그 offer 의 «받기» 알림 회수 — 백엔드 미초기화/미구현이면 no-op (크래시 금지)."""
        notifier = self.actionable_notifier
        if notifier is None:
            return
        try:
            notifier.withdraw(offer_id)
        except Exception as e:
            logger.debug(f"받기 알림 회수 실패(무시): offer={offer_id[:8]}… {e}")

    def _withdraw_receivable_notifications_async(self, offer_ids) -> None:
        """네트워크 수신 스레드에서 옛 «받기» 알림 회수를 백그라운드 스레드로 위임.

        D-Bus CloseNotification 지연(2s 타임아웃)이나 느린 백엔드가 직후 lazy fetch
        패킷 수신을 막지 않도록 호출 스레드를 즉시 반환한다.
        """
        if self.actionable_notifier is None or not offer_ids:
            return
        ids = list(offer_ids)

        def _worker():
            for oid in ids:
                self._withdraw_receivable_notification(oid)

        threading.Thread(
            target=_worker, daemon=True, name="ic-notify-withdraw",
        ).start()

    def _restore_receivables(self) -> None:
        """재시작 전 «받을 파일» 목록 복원 — 그 «뒤»에 상태 파일을 한 번 쓴다 (함정 #51).

        receivable_offers 는 메모리뿐이라 재시작(설정 저장·업데이트)마다 사라졌고, 전송창은
        시작 때 다시 쓰이지 않은 transfer_state.json 의 옛 목록을 계속 보여 줬다(받기 →
        unknown_offer). 받기(_fetch_offer)는 offer 의 source_peer·total_size 만 쓰므로 요약
        항목으로 복원된다 — 3.0.16 이하가 쓴 항목엔 items 가 없어 이어받기 없이 처음부터.
        발신자가 그 사이 재시작·재복사했으면 받기 때 superseded 로 정리된다(M6).
        start() 맨 앞에서 부른다 — 받기 IPC 폴러가 먼저 돌면 남아 있던 받기 요청이
        unknown_offer(terminal)로 실패하며 복원할 항목을 지운다.
        """
        import json
        entries = []
        try:
            with open(self._get_transfer_state_file(), encoding="utf-8") as f:
                state = json.load(f)
            if isinstance(state, dict) and isinstance(state.get("receivable"), list):
                entries = state["receivable"]
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            logger.warning(f"[받기] 이전 목록 읽기 실패 — 복원 안 함: {e}")
        ttl = self.config.offer_ttl_hours * 3600
        now = time.time()
        restored = dropped = 0
        with self._offer_lock:
            for entry in entries:
                offer = self.protocol.parse_clip_offer(entry, require_items=False)
                if (offer is None or offer["source_peer"] == self.config.peer_id
                        or now - offer["created_at"] > ttl):
                    dropped += 1
                    continue
                name = entry.get("name")
                if offer.get("items") or not isinstance(name, str) or not name or name == "파일":
                    name = self._offer_display_name(offer, self._lang)
                self.received_offers[offer["offer_id"]] = offer
                self.receivable_offers[offer["offer_id"]] = self._receivable_entry(offer, name)
                restored += 1
        # 복원 «뒤» — 먼저 쓰면 복원 원천을 덮는다. 창의 받기 개수 = 받을 수 있는 개수(N5)
        self._save_transfer_state(force=True)
        self._notify_state_changed()
        if restored or dropped:
            logger.info(f"[받기] 재시작 전 목록 복원: {restored}개 (버림 {dropped}개 — 만료·형식 오류)")

    def _clear_receivable(self, offer_id) -> None:
        """받음(알림·전송창 어느 쪽이든)·terminal 실패로 항목 제거 + 그 알림 회수."""
        if not isinstance(offer_id, str) or not offer_id:
            return
        with self._offer_lock:
            existed = self.receivable_offers.pop(offer_id, None)
            if existed:
                peer = existed.get("source_peer")
                if not any(o.get("source_peer") == peer for o in self.receivable_offers.values()):
                    self._fallback_notified_peers.discard(peer)
        self._withdraw_receivable_notification(offer_id)
        if existed:
            self._save_transfer_state(force=True)
            self._notify_state_changed()

    def _mark_receivable_failed(self, offer_id, reason) -> None:
        """받기 실패(재시도 가능) — receivable 목록에서 지우지 않고 사유만 기록.

        M6 은 실패 시 무조건 clear 해 위젯의 requested 플래그가 리셋 안 되는
        문제를 고쳤다(_handle_receive_failure 의 terminal 분기는 그 동작 그대로
        유지). retryable 원인은 대신 entry 를 살려두고 last_failure 타임스탬프를
        남긴다 — 전송창이 이 타임스탬프 변화를 보고 requested 를 명시적으로
        리셋해 "재시도" 버튼을 다시 활성화한다(M6 재발 없이 재시도 허용).
        """
        message, _retryable = _fail_reason_info(reason, self._lang)
        with self._offer_lock:
            entry = self.receivable_offers.get(offer_id)
            if entry is None:
                return
            entry["last_failure"] = {
                "reason": reason, "message": message, "failed_at": time.time(),
            }
        self._save_transfer_state(force=True)
        self._notify_state_changed()

    def _handle_receive_failure(self, offer_id, name, reason) -> None:
        """[받기] 실패 분기 — terminal 은 목록 제거, retryable 은 재시도 가능하게 보존."""
        message, retryable = _fail_reason_info(reason, self._lang)
        logger.warning(f"[받기] 실패: offer={offer_id[:8]}… reason={reason} retryable={retryable}")
        if retryable:
            self._mark_receivable_failed(offer_id, reason)
            self._notify(
                t("받기 실패", self._lang),
                t("{name} — {message} (재시도 가능)", self._lang).format(name=name, message=message),
            )
        else:
            self._clear_receivable(offer_id)
            self._notify(
                t("받기 실패", self._lang),
                t("{name} — {message}", self._lang).format(name=name, message=message),
            )

    def _annotate_completed_transfer(self, transfer_id, **fields) -> None:
        """완료 목록의 기존 엔트리에 필드 추가 (예: 받기 버튼 저장 경로).

        _finish_transfer 가 만드는 엔트리는 fetch 완료 시점 기준이라 아직
        로컬 저장 위치를 모른다 — _receive_offer 가 download_path 복사에
        성공한 뒤 사후 보강한다. entry 가 20건 cap 으로 이미 evict 됐으면
        조용히 무시(폴더 열기 버튼만 안 뜨는 낮은 영향).
        """
        updated = False
        with self._progress_lock:
            for entry in self._completed_transfers:
                if entry.get("transfer_id") == transfer_id:
                    entry.update(fields)
                    updated = True
                    break
        if updated:
            self._save_transfer_state(force=True)

    def _notify(self, title, message) -> bool:
        """일반 OS 알림 (크기 무관). tray 우선, 없으면 plyer (비동기).

        M12: 두 경로 모두 실패하면 사용자는 "받기 실패"/"덮어쓰기 실패"/
        "버전 불일치" 같은 중요한 알림을 영영 못 본다. tray 실패는 완전
        무로그, plyer 최종 실패도 DEBUG(기본 콘솔엔 안 보임)에 묻혀 이
        상황 자체를 아무도 눈치챌 수 없었다. tray 실패는 최소 DEBUG 로,
        양쪽 다 실패하면 WARNING(기본 콘솔에 보임)으로 올린다.
        tray.notify 가 False 를 반환하면 OS 알림이 불가함을 뜻하므로 False 반환.
        """
        tray = self.tray
        if tray is not None:
            notify_fn = getattr(tray, "notify", None)
            if notify_fn is not None:
                try:
                    res = notify_fn(title, message)
                    return False if res is False else True
                except Exception as e:
                    logger.debug(f"tray 알림 실패, plyer 로 폴백: {e}")

        def _do():
            try:
                from plyer import notification
                notification.notify(
                    title=title, message=message, timeout=5,
                    app_name="Infinite Clipboard",
                )
            except Exception as e:
                self._fallback_notify_unavailable = True
                logger.warning(
                    f"알림 전송 완전 실패(tray+plyer 둘 다) — 사용자가 '{title}' "
                    f"알림을 못 봤을 수 있음: {e}"
                )

        threading.Thread(target=_do, daemon=True).start()
        return True

    def receive_offer(self, offer_id: str) -> None:
        """트레이 메뉴 등 외부 UI 트리거용 공개 수신 진입점."""
        self._receive_offer(offer_id)

    def _receive_offer(self, offer_id) -> None:
        """[받기 버튼] offer 를 fetch 해 download_path 에 저장 (provider 무관 수동 수신).

        이미지는 저장하면서 로컬 클립보드에도 넣는다(바로 붙여넣기용).

        알림의 "받기" 액션 버튼과 전송 창의 "받기" 버튼은 서로 다른 트리거라
        (하나는 이 프로세스 내 콜백, 하나는 별도 프로세스의 IPC 폴링) 같은
        offer 를 동시에 겨냥할 수 있다 — 사용자가 알림과 전송 창을 둘 다 보고
        양쪽에서 누르는 건 흔한 시나리오다. in-flight 가드로 중복 네트워크
        fetch + 중복 파일 쓰기를 막는다.
        """
        with self._offer_lock:
            if offer_id in self._receiving_offer_ids:
                logger.debug(f"[받기] 이미 처리 중 — 중복 트리거 무시: offer={offer_id[:8]}…")
                return
            self._receiving_offer_ids.add(offer_id)
        try:
            self._receive_offer_impl(offer_id)
        finally:
            with self._offer_lock:
                self._receiving_offer_ids.discard(offer_id)

    @staticmethod
    def _save_received_image(dest_dir, png_bytes: bytes) -> Path:
        """«받기» 로 받은 이미지를 새 파일로 저장한다 (기존 파일은 덮어쓰지 않음).

        보낸 쪽 이름은 늘 clipboard.png 라 그대로 쓰면 매번 충돌한다 — 받은 시각을 붙인다.
        """
        stem = time.strftime("clipboard_%Y%m%d_%H%M%S")
        n = 0
        while True:
            target = Path(dest_dir) / (f"{stem} ({n}).png" if n else f"{stem}.png")
            try:
                f = open(target, "xb")
            except FileExistsError:
                n += 1
                continue
            try:
                with f:
                    f.write(png_bytes)
            except OSError:
                target.unlink(missing_ok=True)
                raise
            return target

    def _put_received_image_on_clipboard(self, png_bytes: bytes) -> bool:
        """«받기» 로 받은 이미지를 로컬 클립보드에 넣는다. 바로 들어갔으면 True."""
        hashes = {_canonical_image_hash(png_bytes)}
        try:
            # Windows 는 투명 이미지를 흰 배경에 합성해 넣는다 — 되읽은 픽셀도 같은 것으로 본다
            from PIL import Image

            with Image.open(io.BytesIO(png_bytes)) as img:
                rgba = img.convert("RGBA")
            if rgba.getextrema()[3][0] < 255:
                flat = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                flat.alpha_composite(rgba)
                buf = io.BytesIO()
                flat.save(buf, "PNG")
                hashes.add(_canonical_image_hash(buf.getvalue()))
        except Exception as e:
            logger.debug(f"[받기] 이미지 합성 해시 생략: {e}")
        with self._offer_lock:
            self._applied_image_hashes = frozenset(hashes)
            self._applied_image_at = time.time()
        return self._apply_received_clipboard(
            "image", base64.b64encode(png_bytes).decode("ascii"))

    def _receive_offer_impl(self, offer_id) -> None:
        with self._offer_lock:
            info = self.receivable_offers.get(offer_id)
        raw_name = info.get("name") if info else None
        name = t("파일", self._lang) if not raw_name or raw_name == "파일" else raw_name
        try:
            fetched = self._fetch_offer(offer_id)  # staging 경로 (메커니즘 재사용)
        except FetchFailure as e:
            self._handle_receive_failure(offer_id, name, e.reason)
            return
        except Exception as e:
            # _fetch_offer 가 FetchFailure 로 감싸지 않은 미분류 예외(네트워크 전송 등) —
            # 일시적일 가능성이 높다고 보고 retryable 로 취급.
            logger.warning(f"[받기] fetch 실패(미분류): {e}")
            self._handle_receive_failure(offer_id, name, "error")
            return

        import shutil
        dest_dir = self.config.download_path
        is_image = getattr(fetched, "kind", None) == KIND_IMAGE
        saved = 0
        failed_overwrites: list = []
        try:
            os.makedirs(dest_dir, exist_ok=True)
            if is_image:
                # 이미지는 paths 없이 data(PNG 바이트)로 온다
                self._save_received_image(dest_dir, fetched.data)
                saved = 1
            for p in fetched.paths:
                base = os.path.basename(p.rstrip("/\\")) or "received"
                target = Path(dest_dir) / base
                is_dir = os.path.isdir(p)
                # fetch 는 항상 transfer_id 전용 staging 하위 폴더에서 원래 이름
                # 그대로 오므로(2026-07-10 수정), 여기서 처음으로 "실제 목적지에
                # 동명 파일이 있는가"를 확인한다. 충돌이 실제로 있을 때만 해시를
                # 계산해 dedup short-circuit(동일 내용이면 재수신을 조용히 재사용
                # — audit #10 과 동일한 보호를 이 목적지에도 적용) 을 시도하고,
                # 그 다음 config.file_conflict_policy 4-정책으로 넘어간다(기존
                # restore_folder 가 쓰는 메서드 재사용, 새 로직 작성 안 함).
                # 폴더는 단일 해시로 dedup 판단이 안 되므로 정책 분기만 적용.
                if target.exists():
                    expected_size = expected_hash = None
                    if not is_dir:
                        try:
                            expected_size = os.path.getsize(p)
                            expected_hash = self.file_manager._compute_file_hash(Path(p))
                        except OSError:
                            expected_size = expected_hash = None
                    resolved = self.file_manager._resolve_conflict(
                        target, expected_size, expected_hash,
                        self.config.file_conflict_policy, offer_id, failed_overwrites,
                    )
                    if resolved is None:
                        continue  # dedup 일치 또는 skip 정책 — 기존 파일 그대로 둠
                else:
                    resolved = target
                if is_dir:
                    shutil.copytree(p, str(resolved), dirs_exist_ok=(resolved == target))
                else:
                    shutil.copy2(p, str(resolved))
                saved += 1
        except Exception as e:
            logger.error(f"[받기] 저장 실패: {e}")
            # fetch 자체는 성공했으니 offer_id 는 여전히 유효 — save_error 는
            # retryable 로 분류되어 receivable 목록에 남는다(재시도는 재fetch
            # 부터 처음부터 다시, 스테이징 바이트 재사용 안 함 — 단순성 우선).
            self._handle_receive_failure(offer_id, name, "save_error")
            return

        if failed_overwrites:
            names = _format_overflow_names(failed_overwrites, self._lang)
            self._notify(
                t("덮어쓰기 실패", self._lang),
                t(
                    "{names} — 기존 파일 유지됨 (교체 안 됨, 사용 중이거나 권한 문제)",
                    self._lang,
                ).format(names=names),
            )

        on_clipboard = is_image and self._put_received_image_on_clipboard(fetched.data)

        self._clear_receivable(offer_id)
        self._annotate_completed_transfer(
            offer_id, path=dest_dir, saved_dir=dest_dir, via_receive_button=True,
        )
        self._record_fetched_to_history(offer_id, fetched)
        if on_clipboard:
            message = t("{name} — 클립보드에 넣고 {dest_dir} 에도 저장함", self._lang)
        elif saved:
            message = t("{name} — {saved}개 → {dest_dir}", self._lang)
        else:
            message = t("{name} — 새로 저장한 파일 없음, 기존 파일 유지 ({dest_dir})", self._lang)
        self._notify(
            t("받기 완료", self._lang),
            message.format(name=name, saved=saved, dest_dir=dest_dir),
        )
        logger.info(
            f"[받기] 완료: {saved}개 → {dest_dir}"
            + (f" (클립보드 {'반영' if on_clipboard else '바로 반영 못 함'})" if is_image else "")
        )

    def _consume_ipc_request_file(self, req_file: str) -> list:
        """IPC 요청 파일을 원자적으로 선점(claim)해 목록을 읽고 임시 파일을 정리한다."""
        claim_path = f"{req_file}.claim.{os.getpid()}.{time.monotonic_ns()}"
        try:
            os.replace(req_file, claim_path)
        except FileNotFoundError:
            return []
        except OSError as e:
            logger.warning(f"IPC 요청 파일 선점 실패 ({req_file}): {e}")
            return []

        try:
            with open(claim_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, list):
                logger.warning(
                    f"IPC 요청 파일 형식 오류 ({req_file}): list 기대, {type(data).__name__}"
                )
                return []
            return data
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError, OSError) as e:
            logger.warning(f"IPC 요청 파일 읽기/파싱 실패 ({req_file}): {e}")
            return []
        finally:
            try:
                os.unlink(claim_path)
            except OSError:
                pass

    @staticmethod
    def _get_receive_request_file():
        """TransferWindow 의 받기 버튼이 offer_id append 하는 파일."""
        from config import _get_config_dir
        return str(_get_config_dir() / "receive_requests.json")

    def _watch_receive_requests(self):
        """별도 프로세스 TransferWindow 받기 버튼 폴링 → _receive_offer (per-request 스레드)."""
        req_file = self._get_receive_request_file()
        while self.running:
            try:
                requests = self._consume_ipc_request_file(req_file)
                for oid in requests:
                    if not (isinstance(oid, str) and bool(oid.strip()) and len(oid) <= 128):
                        logger.warning(f"receive request 잘못된 offer_id 무시: {oid!r}")
                        continue
                    # fetch 는 블로킹 → per-request 스레드
                    threading.Thread(
                        target=self._receive_offer, args=(oid,), daemon=True,
                    ).start()
            except Exception as e:
                logger.warning(f"receive request 폴링 오류: {e}", exc_info=True)
            time.sleep(0.5)

    @staticmethod
    def _get_history_delete_request_file():
        """HistoryWindow 의 삭제/전체지우기 버튼이 timestamp append 하는 파일.

        2026-07-12 mac-studio 기능 요청: HistoryWindow 는 별도 프로세스의 읽기 전용
        뷰(2026-09-28 A4 부터 파일 mtime 을 폴링해 변경을 반영)라 clipboard_history.json
        을 직접 수정하면 메인 프로세스의 인메모리 self.clipboard_history 가 다음 클립보드
        변경 시 _save_history_file() 로 덮어써서 삭제가 무효화된다. 그래서 cancel_
        requests.json/receive_requests.json 과 동일한 IPC 로 메인 프로세스에 위임.
        """
        from config import _get_config_dir
        return str(_get_config_dir() / "history_delete_requests.json")

    def _watch_history_delete_requests(self):
        """별도 프로세스 HistoryWindow 삭제 버튼 폴링 → clipboard_history 에서 제거.

        코드 리뷰(2026-07-12, 커밋 49758a0 후속): 각 항목은 이제 안정적 unique id
        (uuid4 hex 문자열, `_add_to_history` 참조)를 가진다. 요청 목록엔 id(str)가
        오는 게 정상이지만, id 부여 이전에 이미 저장된 레거시 항목은 id 가 없어
        UI 가 대신 timestamp(float) 를 보낸다(`_on_delete_click` 참조) — 그 경우만
        예외적으로 timestamp 매칭으로 폴백한다. id 가 있는 항목은 반드시 id 로만
        매칭해, 두 항목이 같은 time.time() 값을 가져도(Windows 타이머 해상도 등)
        서로 다른 항목이 함께 삭제되는 일이 없다. fetch 같은 블로킹 작업이 없으
        므로 receive 와 달리 per-request 스레드 없이 동기 처리로 충분하다.
        """
        req_file = self._get_history_delete_request_file()
        while self.running:
            try:
                requests = self._consume_ipc_request_file(req_file)
                if requests:
                    target_ids = set()
                    target_timestamps = set()
                    for r in requests:
                        if isinstance(r, str):
                            target_ids.add(r)
                        elif isinstance(r, (int, float)) and not isinstance(r, bool):
                            target_timestamps.add(r)
                        else:
                            logger.warning(f"history delete request 잘못된 키 무시: {r!r}")
                    if target_ids or target_timestamps:
                        with self._history_lock:
                            before = len(self.clipboard_history)
                            self.clipboard_history = [
                                e for e in self.clipboard_history
                                if not (
                                    e.get("id") in target_ids
                                    if e.get("id") is not None
                                    else e.get("timestamp") in target_timestamps
                                )
                            ]
                            removed = before - len(self.clipboard_history)
                            if removed:
                                self._save_history_file()
                        if removed:
                            logger.info(f"[히스토리] {removed}개 항목 삭제됨")
            except Exception as e:
                logger.warning(f"history delete request 폴링 오류: {e}", exc_info=True)
            time.sleep(0.5)

    @staticmethod
    def _get_ignore_request_file():
        """TransferWindow "받을 파일" 목록의 [무시] 버튼이 offer_id append 하는 파일.

        2026-07-12 mac-studio 기능 요청. 기존 _remove_receivable_widget(UI 측
        즉시 갱신)과 _clear_receivable(서버 측 receivable_offers 제거 + 상태 저장)
        가 이미 있어 이 둘을 잇는 IPC만 추가한다 — cancel_requests.json 과 동일한
        read-append-write 패턴.
        """
        from config import _get_config_dir
        return str(_get_config_dir() / "ignore_requests.json")

    def _watch_ignore_requests(self):
        """별도 프로세스 TransferWindow 의 [무시] 버튼 폴링 → receivable_offers 에서 제거.

        _clear_receivable 자체가 이미 락 보호 + 상태 저장을 하므로(fetch 같은
        블로킹 작업도 없음) receive 와 달리 per-request 스레드 없이 동기 처리로
        충분하다."""
        req_file = self._get_ignore_request_file()
        while self.running:
            try:
                requests = self._consume_ipc_request_file(req_file)
                for offer_id in requests:
                    if not (isinstance(offer_id, str) and bool(offer_id.strip()) and len(offer_id) <= 128):
                        logger.warning(f"ignore request 잘못된 offer_id 무시: {offer_id!r}")
                        continue
                    self._clear_receivable(offer_id)
            except Exception as e:
                logger.warning(f"ignore request 폴링 오류: {e}", exc_info=True)
            time.sleep(0.5)

    def _send_file_ready(self, file_paths):
        """파일 복사 감지 → 메타데이터 수집 → FILE_READY 전송

        v2.1: 단일 active outgoing invariant 강제. 기존 transfer 가 있으면
        cancel 송출 + 워커 stop 신호 후 새 transfer 시작.
        """
        try:
            metadata = self.file_manager.collect_metadata(file_paths)
        except TransferSizeExceeded as e:
            logger.warning(f"파일 메타데이터 수집 거절: {e}")
            return
        except Exception as e:
            logger.error(f"파일 메타데이터 수집 오류: {e}")
            return

        # v2.1 invariant: 기존 active outgoing 이 있으면 supersede
        _new_active, superseded = self.file_manager.begin_outgoing(metadata, file_paths)
        if superseded is not None:
            logger.info(
                f"[파일] 기존 송신 중단 (superseded): {superseded.transfer_id} "
                f"→ {metadata.transfer_id}"
            )
            # 워커 stop 신호 (워커는 _cancelled_transfers polling 중)
            self._cancelled_transfers.add(superseded.transfer_id)
            # 수신측 cleanup 신호 송출 (검증 실패 시 raise → 무시)
            try:
                self._send_msg(MSG_FILE_CANCEL, {
                    "transfer_id": superseded.transfer_id,
                    "reason": "superseded",
                })
            except Exception as e:
                logger.error(f"superseded cancel 송출 실패: {e}")
            # 로컬 outgoing state 정리 — 워커 finally 가 또 정리하지만 idempotent
            with self._transfers_lock:
                self.outgoing_files.pop(superseded.transfer_id, None)
            self._cancel_transfer_tracking(superseded.transfer_id)

        with self._transfers_lock:
            self.outgoing_files[metadata.transfer_id] = (metadata, file_paths)
        self._send_msg(MSG_FILE_READY, metadata.to_dict())

        # 전송 상태 추적 시작 (송신)
        display_name = metadata.root_name or t("{n}개 파일", self._lang).format(n=metadata.file_count)
        self._track_transfer(metadata.transfer_id, display_name, metadata.total_size, "send")

        logger.info(
            f"[파일] 전송 준비: {metadata.file_count}개, "
            f"{format_size(metadata.total_size)}"
        )

    def _handle_file_ready(self, data):
        """FILE_READY 수신 → 수신 pending 등록 (v3.0: 자동 전송 요청 없음).

        v3.0 S2c: FILE_READY 는 source 의 fetch 응답(_serve_fetch) 일부로 requester
        에게만 온다. 여기선 pending_transfers 등록 + 디스크 검사만 하고, 전송은 곧
        이어질 FILE_START/CHUNK 가 진행한다. eager 자동 REQUEST 는 제거됨.
        v2.1: 단일 active incoming invariant 강제 (기존 incoming supersede + cleanup).
        """
        try:
            metadata = FileMetadata.from_dict(data)

            # v2.1 invariant: 기존 active incoming 이 있으면 supersede
            _new_active, superseded = self.file_manager.begin_incoming(metadata)
            if superseded is not None:
                logger.info(
                    f"[파일] 기존 수신 중단 (superseded): {superseded.transfer_id} "
                    f"→ {metadata.transfer_id}"
                )
                self.file_manager.cleanup_incoming_artifacts(superseded.transfer_id)
                with self._transfers_lock:
                    self.pending_transfers.pop(superseded.transfer_id, None)
                self._cancel_transfer_tracking(superseded.transfer_id)

            with self._transfers_lock:
                self.pending_transfers[metadata.transfer_id] = metadata

            if not self.file_manager.check_disk_space(metadata.total_size):
                logger.warning(f"[파일] 디스크 공간 부족: {metadata.transfer_id}")
                # H5: 여기서 pending_transfers/active incoming 슬롯을 정리하지
                # 않으면, source 는 이 실패를 모른 채 chunk 를 계속 보내고 그
                # "방치된" 전송이 나중에 조립 완료되어 사용자가 이미 실패 알림을
                # 본 뒤에도 클립보드를 무단으로 덮어쓴다 (_handle_file_cancel 의
                # incoming cleanup 과 동일 패턴 + source 에게 CANCEL 통지).
                self.file_manager.cancel_incoming(metadata.transfer_id, reason="disk_full")
                self.file_manager.cleanup_incoming_artifacts(metadata.transfer_id)
                self.file_manager.end_incoming(metadata.transfer_id)
                with self._transfers_lock:
                    self.pending_transfers.pop(metadata.transfer_id, None)
                # source_peer 조회는 _cancel_transfer_tracking(아래에서
                # _transfer_source_peers 를 정리함) 보다 반드시 먼저 — 순서가
                # 바뀌면 조회할 때 이미 지워진 뒤라 매번 broadcast 로 샌다.
                cancel_data = {"transfer_id": metadata.transfer_id, "reason": "error"}
                source_peer = self._source_peer_for_transfer(metadata.transfer_id)
                self._cancel_transfer_tracking(metadata.transfer_id)
                if source_peer:
                    cancel_data["receiver_peer"] = source_peer
                    self._send_msg_to(MSG_FILE_CANCEL, cancel_data, source_peer)
                else:
                    self._send_msg(MSG_FILE_CANCEL, cancel_data)
                # v3.0: 진행 중 fetch 가 있으면 실패 신호 → 받기 fallback (Task 8)
                self._signal_fetch(metadata.transfer_id, fail=FETCH_FAIL_ERROR)
                return

            # 전송 상태 추적 시작 (수신)
            display_name = metadata.root_name or t("{n}개 파일", self._lang).format(n=metadata.file_count)
            self._track_transfer(metadata.transfer_id, display_name, metadata.total_size, "receive")

            # v3.0 S2c: 전송은 source 의 fetch 응답(_serve_fetch)이 구동한다.
            # 여기선 수신 pending 등록만 (chunk 수신 준비). FILE_READY 는 이제
            # fetch 응답의 일부로 requester 에게만 targeted 온다. 이어받기는
            # MSG_CLIP_FETCH 의 resume 필드로 처리(_load_resume_for_offer 참조).
            logger.info(
                f"[파일] 수신 준비(lazy): {metadata.file_count}개, "
                f"{format_size(metadata.total_size)}"
            )
        except Exception as e:
            logger.error(f"FILE_READY 처리 오류: {e}")

    def _send_files(self, transfer_id, metadata, file_paths, completed_files=None,
                    receiver_peer="", resume_file="", resume_chunk_index=0):
        """파일 전송 실행 (별도 스레드에서 호출)

        v3.0: receiver_peer 가 있으면 chunk meta 에 동봉 → 서버가 그 peer 에게만
        중계 (lazy fetch 응답). 빈 문자열이면 eager broadcast (현행 호환).
        Task 6 의 fetch 핸들러가 requester peer_id 를 주입한다.

        resume_file/resume_chunk_index: 이어받기 — resume_file 과 일치하는
        파일은 resume_chunk_index 부터만 청크를 보낸다(그 앞은 receiver 가
        이전 시도에서 이미 받아 체크포인트로 확인된 상태).
        """
        completed_files = completed_files or set()
        bytes_sent = 0  # 전체 전송 바이트 누적

        # 이미 완료된 파일의 바이트를 초기값에 반영
        for f in metadata.files:
            if f["path"] in completed_files:
                bytes_sent += f["size"]
            elif f["path"] == resume_file:
                bytes_sent += min(resume_chunk_index * CHUNK_SIZE, f["size"])

        try:
            for file_idx, file_entry in enumerate(metadata.files):
                # 중단 체크
                if transfer_id in self._cancelled_transfers:
                    logger.info(f"[파일] 전송 중단됨: {transfer_id}")
                    break

                rel_path = file_entry["path"]

                # 이어받기: 이미 완료된 파일은 건너뛰기
                if rel_path in completed_files:
                    logger.info(f"[파일] 이어받기 건너뛰기: {rel_path}")
                    continue

                abs_path = self._resolve_abs_path(metadata, file_paths, rel_path)
                if not abs_path or not os.path.exists(abs_path):
                    logger.error(f"[파일] 경로 없음: {rel_path}")
                    continue

                # FILE_START (v3.0: receiver_peer 있으면 targeted)
                start_data = {
                    "transfer_id": transfer_id,
                    "file_path": rel_path,
                    "file_index": file_idx,
                    "file_size": file_entry["size"],
                }
                if receiver_peer:
                    start_data["receiver_peer"] = receiver_peer
                    self._send_msg_to(MSG_FILE_START, start_data, receiver_peer)
                else:
                    self._send_msg(MSG_FILE_START, start_data)

                # FILE_CHUNK × N (바이너리 프레임 + 진행률 추적)
                def chunk_callback(chunk_index, chunk_data, chunk_hash,
                                   _tid=transfer_id, _rel=rel_path,
                                   _rcv=receiver_peer):
                    nonlocal bytes_sent
                    if _tid in self._cancelled_transfers:
                        raise InterruptedError("전송 중단 요청")
                    raw = self.protocol.create_binary_chunk(
                        _tid, _rel, chunk_index, chunk_data, chunk_hash,
                        receiver_peer=_rcv,
                    )
                    if _rcv:
                        if not self._send_raw_to(raw, _rcv):
                            # 수신자 연결이 끊김(서버=라우팅 표에서 빠짐, 클라이언트=서버
                            # 연결 끊김) — 나머지 청크를 허공에 보내며 outgoing 슬롯을
                            # 붙잡지 않게 즉시 중단(server-relay-hol-blocking)
                            raise ConnectionError(f"수신자 {_rcv[:8]}… 연결 끊김 — 전송 중단")
                    else:
                        self._send_raw_msg(raw)
                    bytes_sent += len(chunk_data)
                    self._update_transfer_bytes(_tid, bytes_sent)

                start_chunk_index = resume_chunk_index if rel_path == resume_file else 0
                sha256 = self.file_manager.send_file(
                    abs_path, chunk_callback, start_chunk_index=start_chunk_index,
                )

                # FILE_END (v3.0: receiver_peer 있으면 targeted)
                end_data = {
                    "transfer_id": transfer_id,
                    "file_path": rel_path,
                    "sha256": sha256,
                }
                if receiver_peer:
                    end_data["receiver_peer"] = receiver_peer
                    self._send_msg_to(MSG_FILE_END, end_data, receiver_peer)
                else:
                    self._send_msg(MSG_FILE_END, end_data)
            else:
                # for 루프가 break 없이 완료된 경우만 TRANSFER_COMPLETE
                complete_data = {"transfer_id": transfer_id}
                if receiver_peer:
                    complete_data["receiver_peer"] = receiver_peer
                    self._send_msg_to(MSG_TRANSFER_COMPLETE, complete_data, receiver_peer)
                else:
                    self._send_msg(MSG_TRANSFER_COMPLETE, complete_data)
                with self._transfers_lock:
                    self.outgoing_files.pop(transfer_id, None)
                self._finish_transfer(transfer_id)
                logger.info(f"[파일] 전송 완료: {transfer_id}")
                return

            # break로 빠져나온 경우 (중단)
            with self._transfers_lock:
                self.outgoing_files.pop(transfer_id, None)
            self._cancel_transfer_tracking(transfer_id)

        except InterruptedError:
            logger.info(f"[파일] 전송 중단 완료: {transfer_id}")
            with self._transfers_lock:
                self.outgoing_files.pop(transfer_id, None)
            self._cancel_transfer_tracking(transfer_id)
        except Exception as e:
            logger.error(f"파일 전송 오류: {e}")
            with self._transfers_lock:
                self.outgoing_files.pop(transfer_id, None)
            self._cancel_transfer_tracking(transfer_id)
            # H7: MSG_FILE_ERROR 는 이 전송의 상대(receiver_peer)에게만 targeted —
            # broadcast 하면 무관 피어에게 전송 실패 상세(파일 경로 등)가 노출된다.
            error_data = {"transfer_id": transfer_id, "error": str(e)}
            if receiver_peer:
                error_data["receiver_peer"] = receiver_peer
                self._send_msg_to(MSG_FILE_ERROR, error_data, receiver_peer)
            else:
                self._send_msg(MSG_FILE_ERROR, error_data)
        finally:
            self._cancelled_transfers.discard(transfer_id)
            # v2.1: manager active state 정리 (transfer_id 매칭 시에만)
            self.file_manager.end_outgoing(transfer_id)

    def _handle_file_chunk(self, data):
        """FILE_CHUNK 수신 → 청크 저장 및 해시 검증 (불일치 시 전송 중단)"""
        transfer_id = data.get("transfer_id")
        with self._transfers_lock:
            if transfer_id not in self.pending_transfers:
                return

        # 바이너리 프레임이면 binary_data 직접 사용, 아니면 base64 디코딩 폴백
        if "binary_data" in data:
            chunk_data = data["binary_data"]
        else:
            chunk_data = base64.b64decode(data.get("data", ""))
        success = self.file_manager.receive_chunk(
            transfer_id,
            data.get("file_path"),
            data.get("chunk_index"),
            chunk_data,
            data.get("hash", ""),
        )
        if success:
            chunk_index = data.get("chunk_index", 0)
            file_path = data.get("file_path", "")

            # [diag-largefile] 가설 C — fetch timeout 시 마지막 수신 진행 상황 판별용.
            # 로그는 timeout 지점에서만 남기고, 청크마다 상태만 갱신한다(대용량 로그 폭주 방지).
            with self._active_fetch_lock:
                af = self._active_fetch
                if af and af.get("transfer_id") == transfer_id:
                    af["last_chunk_index"] = chunk_index
                    af["last_chunk_file"] = file_path

            # 10청크(~10MB)마다 체크포인트 갱신 (이어받기용)
            if chunk_index > 0 and chunk_index % 10 == 0:
                checkpoint = self.checkpoint_manager.load(transfer_id) or Checkpoint(
                    transfer_id=transfer_id
                )
                checkpoint.current_file = file_path
                checkpoint.last_chunk_index = chunk_index
                self.checkpoint_manager.save(checkpoint)

            # 수신 진행률 업데이트
            with self._progress_lock:
                info = self._transfer_progress.get(transfer_id)
                if info:
                    info["bytes_transferred"] = info.get("bytes_transferred", 0) + len(chunk_data)
            self._save_transfer_state()  # 스로틀링 적용
        else:
            logger.error(
                f"[파일] 청크 해시 불일치 → 전송 중단: "
                f"{data.get('file_path')}#{data.get('chunk_index')}"
            )
            # H7: source peer 에게만 targeted (broadcast 시 무관 피어에 상세 노출).
            # 조회는 _cancel_transfer_tracking(_transfer_source_peers 를 정리함)
            # 보다 반드시 먼저 — 순서가 바뀌면 매번 broadcast 로 샌다.
            error_data = {
                "transfer_id": transfer_id,
                "error": f"청크 해시 불일치: {data.get('file_path')}#{data.get('chunk_index')}",
            }
            source_peer = self._source_peer_for_transfer(transfer_id)
            self._cancel_transfer_tracking(transfer_id)
            if source_peer:
                error_data["receiver_peer"] = source_peer
                self._send_msg_to(MSG_FILE_ERROR, error_data, source_peer)
            else:
                self._send_msg(MSG_FILE_ERROR, error_data)
            with self._transfers_lock:
                self.pending_transfers.pop(transfer_id, None)
            # C2: 이 전송을 기다리는 _active_fetch 가 있으면 즉시 깨움 (hang 방지)
            self._signal_fetch(transfer_id, fail="chunk_hash_mismatch")

    def _handle_file_end(self, data):
        """FILE_END 수신 → 파일 조립 및 SHA-256 검증"""
        transfer_id = data.get("transfer_id")
        with self._transfers_lock:
            if transfer_id not in self.pending_transfers:
                return

        file_path = data.get("file_path")
        sha256 = data.get("sha256", "")

        success = self.file_manager.assemble_file(transfer_id, file_path, sha256)
        if success:
            logger.info(f"[파일] 조립 완료: {file_path}")
            checkpoint = self.checkpoint_manager.load(transfer_id) or Checkpoint(
                transfer_id=transfer_id
            )
            checkpoint.completed_files.append(file_path)
            checkpoint.completed_hashes[file_path] = sha256
            self.checkpoint_manager.save(checkpoint)
            # v2.3 audit #10: metadata 의 file_entry 에 SHA-256 주입.
            # restore_folder 시점에 dedup short-circuit 비교용으로 사용.
            # 송신측 metadata 는 빈 hash 로 오므로 수신측이 FILE_END 시점에 채움.
            with self._transfers_lock:
                md = self.pending_transfers.get(transfer_id)
                if md:
                    for entry in md.files:
                        if entry.get("path") == file_path:
                            entry["hash"] = sha256
                            break
        else:
            logger.error(f"[파일] 조립 실패 → 전송 중단: {file_path}")
            # H7: source peer 에게만 targeted (broadcast 시 무관 피어에 상세 노출).
            # 조회는 _cancel_transfer_tracking(_transfer_source_peers 를 정리함)
            # 보다 반드시 먼저 — 순서가 바뀌면 매번 broadcast 로 샌다.
            error_data = {
                "transfer_id": transfer_id,
                "error": f"파일 조립 실패: {file_path}",
            }
            source_peer = self._source_peer_for_transfer(transfer_id)
            self._cancel_transfer_tracking(transfer_id)
            if source_peer:
                error_data["receiver_peer"] = source_peer
                self._send_msg_to(MSG_FILE_ERROR, error_data, source_peer)
            else:
                self._send_msg(MSG_FILE_ERROR, error_data)
            # C2: 이 전송을 기다리는 _active_fetch 가 있으면 즉시 깨움 (hang 방지)
            self._signal_fetch(transfer_id, fail="assemble_failed")
            with self._transfers_lock:
                self.pending_transfers.pop(transfer_id, None)

    def _handle_transfer_complete(self, data):
        """TRANSFER_COMPLETE 수신 → 임시 디렉토리에 복원 → 클립보드에 파일 URI 설정"""
        transfer_id = data.get("transfer_id")
        with self._transfers_lock:
            metadata = self.pending_transfers.get(transfer_id)
        if not metadata:
            return

        try:
            # 임시 디렉토리에 복원 (사용자가 붙여넣기할 때 파일 관리자가 복사/이동).
            # transfer_id 전용 하위 폴더에 격리 — 과거엔 모든 transfer 가 공용
            # staging_dir 에 바로 풀려서, 예전에 받은 동명 파일이 남아있으면(정리
            # 주기는 staging_ttl_hours) 실제 목적지(download_path)엔 동명 파일이
            # 없는데도 여기서 먼저 "(1)" 접미어가 붙어버렸다(2026-07-10 제보).
            # transfer_id 는 FileMetadata.from_dict 이 UUID v4 형식으로 이미 검증한
            # 값이라 path 컴포넌트로 안전하다. cleanup_staging_dir 는 staging_dir
            # 최상위 항목(이제 transfer_id 폴더)의 mtime 을 보고 통째로 정리하므로
            # 코드 변경 없이 그대로 동작.
            # v2.3 audit #10: conflict_policy 전달 — 동일 파일명 재수신 시
            # SHA-256 dedup short-circuit + 4 정책 분기. 사용자 사고 (numbering 누적) 차단.
            staging_dir = self._staging_dir() / transfer_id
            restored_paths, failed_overwrites = self.file_manager.restore_folder(
                transfer_id, metadata, dest_dir=staging_dir,
                conflict_policy=self.config.file_conflict_policy,
            )
            self._finish_transfer(transfer_id, saved_dir=str(staging_dir))
            logger.info(f"[파일] 전체 완료, 임시 저장: {len(restored_paths)}개 파일")

            # H8: overwrite 정책을 선택했는데 기존 파일 unlink 실패로 skip 강등된
            # 경우, 사용자는 자신의 파일이 교체됐다고 오인할 수 있어 명시적으로 알린다.
            if failed_overwrites:
                names = _format_overflow_names(failed_overwrites, self._lang)
                self._notify(
                    t("덮어쓰기 실패", self._lang),
                    t(
                        "{names} — 기존 파일 유지됨 (교체 안 됨, 사용 중이거나 권한 문제)",
                        self._lang,
                    ).format(names=names),
                )

            if restored_paths:
                # 폴더 전송이면 폴더 경로를, 파일이면 개별 경로를 클립보드에 설정
                if metadata.transfer_type == "folder" and metadata.root_name:
                    folder_path = str(staging_dir / metadata.root_name)
                    clipboard_paths = [folder_path]
                else:
                    clipboard_paths = restored_paths
                # v3.0 S2c: lazy fetch 가 진행 중이면 그 fetch 에 경로를 넘긴다 — OS
                # 클립보드 set 은 provider 가 paste 시점에 수행하므로 여기서 직접 set 안 함.
                # C1 방어심층화: 매칭되는 fetch 가 없으면 이 전송을 요청한 적이 없다는
                # 뜻이므로(정상 흐름은 "받기"/lazy-paste 모두 _fetch_offer 를 거쳐 미리
                # _active_fetch 를 채워둔다) 더 이상 클립보드에 직접 set 하지 않는다 —
                # 과거엔 여기가 위조된 requester_peer 로 동의 없는 clipboard 강제 주입을
                # 허용하는 지점이었다.
                if not self._signal_fetch(transfer_id, paths=clipboard_paths):
                    logger.warning(
                        f"[보안] 대응하는 fetch 없이 TRANSFER_COMPLETE 수신 — "
                        f"clipboard 미설정 (transfer={transfer_id})"
                    )
            else:
                # 파일 없이 «완료» 만 온 경우(보내는 쪽이 원본을 잃음) — 시간 초과까지
                # 붙여넣기를 붙잡지 않게 바로 실패로 끝낸다
                self._signal_fetch(transfer_id, fail=FETCH_FAIL_ERROR)
        finally:
            # 예외 발생 시에도 반드시 정리
            self.checkpoint_manager.delete(transfer_id)
            # v2.1: manager active state 정리 (transfer_id 매칭 시에만)
            self.file_manager.end_incoming(transfer_id)
            with self._transfers_lock:
                self.pending_transfers.pop(transfer_id, None)
                self._transfer_source_peers.pop(transfer_id, None)

    @staticmethod
    def _resolve_abs_path(metadata, file_paths, rel_path):
        """메타데이터 상대경로 → 실제 절대경로 변환

        path_map이 있으면 직접 매핑 조회 (basename 충돌 방지).
        없으면 기존 폴백 로직 사용.
        """
        # path_map 우선 조회 (collect_metadata에서 구축)
        if metadata.path_map:
            return metadata.path_map.get(rel_path)

        # 폴백: path_map이 없는 경우 (수신 측에서는 사용되지 않음)
        if metadata.transfer_type == "file":
            return file_paths[0]
        elif metadata.transfer_type == "folder":
            base = os.path.dirname(file_paths[0])
            return os.path.join(base, rel_path)
        else:
            for p in file_paths:
                if os.path.isdir(p):
                    candidate = os.path.join(os.path.dirname(p), rel_path)
                    if os.path.exists(candidate):
                        return candidate
                elif os.path.basename(p) == os.path.basename(rel_path):
                    return p
            return None

    # ── 전송 상태 추적 (TransferWindow 연동) ──────────────────────────

    @staticmethod
    def _get_transfer_state_file():
        """전송 상태 파일 경로"""
        from config import _get_config_dir
        return str(_get_config_dir() / "transfer_state.json")

    def _save_transfer_state(self, force=False):
        """전송 상태를 JSON 파일로 저장 (TransferWindow 폴링용)

        스로틀링: force=False이면 마지막 저장 후 0.5초 이내 호출은 무시.
        시작/완료/취소 등 중요 이벤트에서는 force=True로 즉시 저장.
        원자적 쓰기: 임시 파일에 쓰고 os.replace()로 교체.
        """
        now = time.time()
        if not force and (now - self._last_state_save) < 0.5:
            return

        try:
            import json
            import tempfile
            with self._progress_lock:
                state = {
                    "active": dict(self._transfer_progress),
                    "completed": self._completed_transfers[-20:],
                }
            # v3.0 S4: 받기 fallback 대상 (전송창이 "받기" 행으로 표시)
            with self._offer_lock:
                state["receivable"] = list(self.receivable_offers.values())

            state_file = self._get_transfer_state_file()
            # 원자적 쓰기: 임시 파일 → os.replace
            dir_name = os.path.dirname(state_file)
            fd, tmp_path = tempfile.mkstemp(dir=dir_name, suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(state, f, ensure_ascii=False)
                os.replace(tmp_path, state_file)
            except Exception:
                # 임시 파일 정리
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
                raise

            self._last_state_save = now
        except Exception as e:
            logger.error(f"전송 상태 저장 오류: {e}")

    def _track_transfer(self, transfer_id, filename, total_size, direction):
        """전송 시작 시 진행 상태 등록"""
        with self._progress_lock:
            self._transfer_progress[transfer_id] = {
                "filename": filename,
                "total_size": total_size,
                "bytes_transferred": 0,
                "direction": direction,
                "start_time": time.time(),
            }
        self._save_transfer_state(force=True)
        # v2.2.1 B1: 큰 파일만 OS 알림
        self._notify_transfer("start", filename, total_size, direction)
        # v2.2.1 B3: 트레이 amber 갱신
        self._notify_state_changed()
        # v2.2.1 B3: 큰 파일 수신 시작 시 transfer_window 자동 표시
        if direction == "receive" and total_size >= self._NOTIFY_SIZE_THRESHOLD:
            self._launch_transfer_window()

    def _launch_transfer_window(self):
        """v2.2.1 B3: TransferWindow 를 별도 프로세스로 띄운다.

        2026-07-12 mac-studio 오딧 #1: tray 가 있으면(트레이 모드) TrayApp
        ._launch_window('transfers') 로 위임 — 트레이 메뉴 클릭과 이 자동
        팝업이 겹쳐도 TrayApp 이 가진 중복 spawn 가드(_window_procs)를 그대로
        재사용해 창이 2개 뜨지 않는다. --no-tray 모드는 self.tray 가 None 이라
        window_guard.has_live_window("transfers") 로 재시작 등 기존 창 프로세스
        유무만 확인한 뒤 단독 spawn 한다.
        """
        if self.tray is not None:
            self.tray._launch_window("transfers")
            return
        if window_guard.has_live_window("transfers"):
            logger.debug("[전송창] transfers 창 프로세스가 이미 살아있어 재실행 생략")
            return
        import subprocess
        try:
            if getattr(sys, "frozen", False):
                cmd = [sys.executable, "--window", "transfers"]
            else:
                main_py = os.path.abspath(__file__)
                cmd = [sys.executable, main_py, "--window", "transfers"]
            def _spawn():
                proc = subprocess.Popen(cmd, start_new_session=True)
                if self.running:
                    self._fallback_window_procs.append(proc)
                    pid = getattr(proc, "pid", None)
                    if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
                        window_guard.write_window_pid("transfers", pid)
                else:   # 종료 중에 떴다 — 남기지 않는다
                    proc.terminate()

            threading.Thread(target=_spawn, daemon=True).start()
        except Exception as e:
            logger.debug(f"transfer_window 자동 표시 실패: {e}")

    # v2.2.1 B1: 임계값 — 이 미만은 알림 skip (작은 파일 spam 방지)
    _NOTIFY_SIZE_THRESHOLD = 10 * 1024 * 1024  # 10 MB

    def _notify_transfer(self, action, filename, total_size, direction):
        """v2.2.1 B1: plyer 로 OS 알림 (큰 파일만, 비동기 — UI 블로킹 회피).

        Args:
            action: "start" 또는 "complete"
            filename: 파일/폴더 이름
            total_size: 바이트 수
            direction: "send" 또는 "receive"
        """
        if total_size < self._NOTIFY_SIZE_THRESHOLD:
            return

        from core.file_transfer import format_size
        size_str = format_size(total_size)

        verb = {
            ("send", "start"): "전송 시작",
            ("send", "complete"): "전송 완료",
            ("receive", "start"): "수신 시작",
            ("receive", "complete"): "수신 완료",
        }.get((direction, action))
        if not verb:
            return
        message = f"{t(verb, self._lang)}: {filename} ({size_str})"

        def _do_notify():
            try:
                from plyer import notification
                notification.notify(
                    title="Infinite Clipboard",
                    message=message,
                    timeout=4,
                    app_name="Infinite Clipboard",
                )
            except Exception as e:
                # plyer 가 환경에 따라 (Linux dbus 미설치 등) 실패 가능 — 무시
                logger.debug(f"알림 실패 (무시): {e}")

        threading.Thread(target=_do_notify, daemon=True).start()

    def _update_transfer_bytes(self, transfer_id, bytes_transferred):
        """전송 진행률 업데이트 (스로틀링 적용)"""
        with self._progress_lock:
            info = self._transfer_progress.get(transfer_id)
            if info:
                info["bytes_transferred"] = bytes_transferred
        self._save_transfer_state()  # 스로틀링: 0.5초 이내이면 무시

    def _finish_transfer(self, transfer_id, saved_dir=None):
        """전송 완료 처리 → 활성에서 제거, 완료 목록에 추가"""
        finished_info = None
        with self._progress_lock:
            info = self._transfer_progress.pop(transfer_id, None)
            if info:
                completed_entry = {
                    "transfer_id": transfer_id,
                    "filename": info["filename"],
                    "total_size": info["total_size"],
                    "direction": info["direction"],
                    "completed_at": time.time(),
                }
                if saved_dir:
                    completed_entry["saved_dir"] = str(saved_dir)
                self._completed_transfers.append(completed_entry)
                if len(self._completed_transfers) > 20:
                    self._completed_transfers = self._completed_transfers[-20:]
                finished_info = info
                if info["direction"] == "receive":
                    # B5: 모든 수신 경로(paste·자동 peek·이미지·[받기])가 여기로 모인다
                    # (_handle_transfer_complete). 크기 무관 — 작은 파일일수록 신호가 없었다.
                    self.last_received = {
                        "name": info["filename"], "size": info["total_size"],
                        "at": time.time(),
                    }
        self._save_transfer_state(force=True)
        # v2.2.1 B1: 완료 알림
        if finished_info:
            self._notify_transfer(
                "complete", finished_info["filename"],
                finished_info["total_size"], finished_info["direction"],
            )
        # v2.2.1 B3: active transfer 0 → 트레이 green 으로 복귀
        self._notify_state_changed()

    # v2.2.1 B2: UI cancel IPC ──────────────────────────────────────────

    @staticmethod
    def _get_cancel_request_file():
        """TransferWindow 의 cancel 버튼이 transfer_id append 하는 파일."""
        from config import _get_config_dir
        return str(_get_config_dir() / "cancel_requests.json")

    def _watch_cancel_requests(self):
        """별도 프로세스 TransferWindow 의 cancel 버튼 클릭 폴링.

        TransferWindow 가 cancel_requests.json 에 transfer_id 리스트로 append.
        본 thread 가 0.5초마다 폴링해 _user_cancel_transfer 호출 후 파일 정리.
        """
        from core.protocol import is_valid_transfer_id

        cancel_file = self._get_cancel_request_file()
        while self.running:
            try:
                requests = self._consume_ipc_request_file(cancel_file)
                for tid in requests:
                    if not (isinstance(tid, str) and is_valid_transfer_id(tid)):
                        logger.warning(f"cancel request 잘못된 transfer_id 무시: {tid!r}")
                        continue
                    self._user_cancel_transfer(tid)
            except Exception as e:
                logger.warning(f"cancel request 폴링 오류: {e}", exc_info=True)
            time.sleep(0.5)

    def _user_cancel_transfer(self, transfer_id):
        """v2.2.1 B2: 사용자 UI cancel — peer 에 송출 + 자기 cleanup."""
        from core.protocol import is_valid_transfer_id
        if not is_valid_transfer_id(transfer_id):
            return

        logger.info(f"[UI] 사용자 cancel 요청: {transfer_id}")

        # peer 에 cancel 송출 (검증 실패 시 ValueError 무시)
        try:
            self._send_msg(MSG_FILE_CANCEL, {"transfer_id": transfer_id, "reason": "user"})
        except Exception as e:
            logger.error(f"cancel 송출 실패: {e}")

        # 자기 송수신 양쪽 cleanup — _handle_file_cancel 재사용
        self._handle_file_cancel({"transfer_id": transfer_id, "reason": "user"})

    def _cancel_transfer_tracking(self, transfer_id):
        """전송 에러/취소 시 추적 제거 + 임시 파일 정리"""
        with self._progress_lock:
            self._transfer_progress.pop(transfer_id, None)
        with self._transfers_lock:
            self._transfer_source_peers.pop(transfer_id, None)
        self._save_transfer_state(force=True)
        # v2.2.1 B3: 트레이 갱신
        self._notify_state_changed()
        # 임시 청크 디렉토리 정리
        from core.file_transfer import get_temp_dir
        temp_dir = get_temp_dir(transfer_id)
        if temp_dir.exists():
            import shutil
            shutil.rmtree(temp_dir, ignore_errors=True)
            logger.info(f"[파일] 임시 디렉토리 삭제: {temp_dir}")

    def status_snapshot(self) -> dict:
        """트레이 상태 표시용 스냅샷(2026-09-28 UX 검토 B1/B2/B5).

        ui/tray_status.py 의 순수 함수가 이 dict 만 보고 아이콘/메뉴/툴팁을 만든다 —
        UI 가 InfiniteClipboard 내부 필드를 직접 읽지 않게 하는 경계.
        """
        with self._progress_lock:
            active = [
                {"filename": i.get("filename", ""), "direction": i.get("direction", "")}
                for i in self._transfer_progress.values()
            ]
        with self._offer_lock:
            receivables = sorted(
                (
                    {
                        "offer_id": o.get("offer_id", ""),
                        "name": o.get("name", o.get("filename", "")),
                        "total_size": int(o.get("total_size", 0)),
                        "kind": o.get("kind", "file"),
                        "created_at": float(o.get("created_at", 0.0)),
                    }
                    for o in self.receivable_offers.values()
                ),
                key=lambda item: item["created_at"],
                reverse=True,
            )
        client = self.client
        return {
            "mode": self.config.mode,
            "connected": bool(self.connected),
            "server_host": self.config.server_host,
            "port": self.config.port,
            # 서버 모드에서만 채워짐({peer_id: name}) — 복사본으로 넘긴다
            "peers": sorted(dict(self.peers).values()),
            "startup_error": bool(self._startup_error),
            "client_error": getattr(client, "last_error", "") if client else "",
            "active": active,
            "receivables": receivables,
            "last_received": dict(self.last_received) if self.last_received else None,
            "update": {
                "version": self.update_available.version if self.update_available else None,
                "phase": self._update_phase,
            },
        }

    # ── 자동 업데이트 (2026-09-29, core/updater.py) ───────────────────────

    # UpdateError.reason → 사용자 문구 (한국어 원문 — t() 로 번역)
    _UPDATE_FAIL_TEXT = {
        "network": "네트워크 연결 실패",
        "rate_limited": "GitHub 요청 한도 초과 — 잠시 후 다시",
        "bad_response": "서버 응답 이상",
    }
    def check_for_update(self, manual: bool = False):
        """GitHub 릴리스 확인 → self.update_available 갱신 → 트레이 메뉴 갱신.

        자동 확인(manual=False): 실패는 로그만, 새 버전은 버전당 알림 1회(notified_version).
        수동 확인(트레이 «업데이트 확인»): 결과를 항상 알림으로 알린다.
        """
        from version import __version__
        try:
            releases = updater.fetch_releases(self._releases_url)
        except updater.UpdateError as e:
            logger.info(f"[업데이트] 확인 실패({'수동' if manual else '자동'}): {e}")
            if manual:
                reason = t(self._UPDATE_FAIL_TEXT.get(e.reason, "서버 응답 이상"), self._lang)
                self._notify(t("업데이트", self._lang),
                             t("업데이트 확인 실패: {reason}", self._lang).format(reason=reason))
            return None

        info = updater.pick_update(releases, __version__, platform.system(), platform.machine())
        state = updater.update_state(last_check_at=time.time())
        self.update_available = info
        if info is None:
            logger.info(f"[업데이트] 최신 버전 (v{__version__})")
            if manual:
                self._notify(t("업데이트", self._lang),
                             t("최신 버전입니다 (v{version})", self._lang).format(version=__version__))
        else:
            logger.info(f"[업데이트] 새 버전 v{info.version} — {info.asset_name}")
            if manual or state.get("notified_version") != info.version:
                self._notify(t("업데이트", self._lang),
                             t("새 버전 v{version} 이 있습니다 — 트레이 메뉴에서 설치",
                               self._lang).format(version=info.version))
                updater.update_state(notified_version=info.version)
        self._notify_state_changed()
        return info

    def _update_check_loop(self):
        """시작 FIRST_CHECK_DELAY_SECONDS 뒤 1회, 이후 CHECK_INTERVAL_SECONDS 마다 (데몬 스레드)."""
        next_at = time.time() + updater.FIRST_CHECK_DELAY_SECONDS
        while self.running:
            if time.time() >= next_at:
                try:
                    self.check_for_update(manual=False)
                except Exception as e:   # 확인 실패가 앱을 죽이지 않게
                    logger.warning(f"[업데이트] 자동 확인 중 예외: {e}")
                next_at = time.time() + updater.CHECK_INTERVAL_SECONDS
            time.sleep(1)

    def request_update_install(self):
        """트레이 «업데이트 설치 (vX)» 콜백 — 즉시 반환, 다운로드는 별도 스레드.

        가드(설계 «가드와 그 수명»):
          - 진행 중(phase != idle) → 무시 (중복 클릭)
          - 전송 진행 중 → 거부 + 알림 (전송은 스스로 끝남 — 매 클릭 판정)
        받을 파일은 막지 않는다 — 재시작 뒤 복원된다(_restore_receivables, 함정 #51).
        """
        import shutil
        import webbrowser
        info = self.update_available
        if info is None:
            return
        notice = None
        start = False
        with self._update_lock:
            if self._update_phase != "idle":
                return
            with self._progress_lock:
                busy = bool(self._transfer_progress)
            if busy:
                notice = t("전송 중에는 업데이트할 수 없습니다 — 끝난 뒤 다시 누르세요", self._lang)
            else:
                mode = updater.install_mode(
                    platform.system(), sys.executable,
                    frozen=bool(getattr(sys, "frozen", False)),
                    env=dict(os.environ), which=shutil.which,
                )
                if mode == "page":
                    logger.info(f"[업데이트] 자가 설치 불가 환경 — 릴리스 페이지 열기: {info.html_url}")
                    webbrowser.open(info.html_url)
                    return
                self._update_phase = "downloading"
                start = True
                notice = t("v{version} 다운로드 중 — 끝나면 앱이 재시작됩니다",
                           self._lang).format(version=info.version)
        if notice:
            self._notify(t("업데이트", self._lang), notice)
        self._notify_state_changed()
        if start:
            threading.Thread(target=self._prepare_update_and_exit, args=(info, mode),
                             daemon=True).start()

    def _prepare_update_and_exit(self, info, mode):
        """다운로드·sha256 대조·(mac) 새 번들 준비 → 종료 후 명령 예약 → 앱 정지.

        파일 교체는 하지 않는다 — 앱이 종료된 «뒤» helper 가 한다(main() 끝의 _post_exit).
        실패하면 앱은 계속 실행되고 phase 가 idle 로 돌아가 재시도할 수 있다.
        """
        import shutil
        import webbrowser
        system = platform.system()
        workdir = Path(tempfile.mkdtemp(prefix="ic_update_"))
        try:
            asset = updater.download_verified(info, workdir)
            if system == "Darwin":
                updater.prepare_mac_bundle(asset, updater.app_bundle_path(sys.executable))
                try:
                    asset.unlink()   # 번들은 <target>.new 로 복사됨 — DMG 는 더 필요 없음
                except OSError:
                    pass
            cmd = updater.post_exit_command(
                system, mode, os.getpid(), asset, executable=sys.executable,
                log_path=Path(LOG_FILE).parent / "update-helper.log", workdir=workdir,
            )
        except Exception as e:
            reason = getattr(e, "reason", "error")
            logger.warning(f"[업데이트] 준비 실패 ({reason}): {e}")
            shutil.rmtree(workdir, ignore_errors=True)
            if reason == "corrupt":
                msg = t("다운로드 파일을 확인할 수 없어 설치를 중단했습니다", self._lang)
            elif reason in self._UPDATE_FAIL_TEXT:
                msg = t("업데이트 확인 실패: {reason}", self._lang).format(
                    reason=t(self._UPDATE_FAIL_TEXT[reason], self._lang))
            else:   # unverifiable / prepare / 예상 밖 — 수동 설치로 안내
                msg = t("업데이트 준비 실패 — 릴리스 페이지를 엽니다", self._lang)
                webbrowser.open(info.html_url)
            with self._update_lock:
                self._update_phase = "idle"
            self._notify(t("업데이트", self._lang), msg)
            self._notify_state_changed()
            return

        # 내구 기록을 먼저 — 재시작 후 검증(_consume_update_result)의 근거
        updater.update_state(installing_version=info.version)
        self._post_exit = cmd
        logger.info(f"[업데이트] v{info.version} 준비 완료 — 앱 종료 후 설치: {cmd[0]}")
        tray = self.tray
        if tray is not None:
            # macOS: pystray stop 은 AppKit 호출 — 메인 run loop 로 넘긴다.
            # tray.run() 이 돌아오면 main() 의 finally 가 app.stop() 을 부른다.
            tray._on_ui_thread(tray.stop)
        else:
            self.stop()

    def _notify_state_changed(self):
        """상태 변경 시 UI 콜백 호출"""
        if self.on_state_changed:
            try:
                self.on_state_changed()
            except Exception as e:
                logger.error(f"상태 변경 콜백 오류: {e}")

    def _is_network_active(self):
        """네트워크가 활성 상태인지 확인 (전송 대상이 있을 때만 True)"""
        if self.config.mode == "server":
            return self.connected and self.connected_clients > 0
        else:
            return self.connected


def _program_path() -> str:
    """재시작하면 다시 실행될 앱의 경로 — 같은 설치본인지 비교하는 용도."""
    return os.path.realpath(sys.executable if getattr(sys, "frozen", False) else __file__)


def _watch_config_for_restart(app, tray=None):
    """설정 파일 변경 감지 → 앱 재시작 트리거 (데몬 스레드)

    앱을 또 실행한 신호도 여기서 받는다. 두 번째 프로세스는 창 없이 바로 끝나므로 «이미 실행
    중» 을 알린다. 같은 설치본이 더 새 버전으로 실행됐으면(업데이트 설치 중 구버전을 먼저
    다시 띄운 경우) 재시작해 디스크의 새 버전으로 바뀐다. 다른 경로의 앱이면 재시작해도
    자기 버전이 다시 뜰 뿐이라 알리기만 한다.
    """
    from config import CONFIG_FILE
    from version import __version__

    def restart():
        app._restart_requested = True
        if tray:
            tray.stop()
        app.stop()

    try:
        last_mtime = CONFIG_FILE.stat().st_mtime if CONFIG_FILE.exists() else 0
    except OSError:
        last_mtime = 0

    while app.running:
        time.sleep(2)
        started = app.instance_lock.take_second_start() if app.instance_lock else None
        if started is not None:
            version, program = started
            theirs, ours = updater.parse_version(version), updater.parse_version(__version__)
            if theirs and ours and theirs > ours and program == _program_path():
                logger.info(f"[단일 실행] 더 새 버전 v{version} 실행 감지 — 재시작")
                restart()
                break
            app._notify(
                t("이미 실행 중이에요", app._lang),
                t("Infinite Clipboard 는 트레이 아이콘에서 쓸 수 있어요", app._lang),
            )
        try:
            if CONFIG_FILE.exists():
                current_mtime = CONFIG_FILE.stat().st_mtime
                if current_mtime > last_mtime:
                    logger.info("[설정] 변경 감지, 재시작 예약")
                    restart()
                    break
        except OSError:
            pass


def _load_clipboard_history_file(history_file) -> tuple:
    """clipboard_history.json 을 읽어 (history: list, corrupted: bool) 반환.

    M13: 과거엔 `except Exception: pass` 로 완전히 무음이라, 사용자는 이력이
    손상돼서 비어있는 건지 원래 없는 건지 구분할 수 없었다. config.py C4 와
    동일 패턴(백업 + 로그) 으로 흔적을 남기고, corrupted 플래그로 UI 가 구분되는
    메시지를 보여줄 수 있게 한다.
    """
    import json
    import shutil

    if not history_file.exists():
        return [], False

    try:
        with open(history_file, "r", encoding="utf-8") as hf:
            loaded = json.load(hf)
        if not isinstance(loaded, list):
            raise ValueError(f"unexpected history format: {type(loaded).__name__}")
        return loaded, False
    except (json.JSONDecodeError, OSError, ValueError) as e:
        logger.warning(f"[history] clipboard_history.json 손상 — 초기화: {e}")
        try:
            backup_path = history_file.with_name(
                f"{history_file.name}.corrupt-{int(time.time())}"
            )
            shutil.copy2(history_file, backup_path)
            logger.info(f"[history] 손상된 이력 파일 백업: {backup_path}")
        except OSError as backup_err:
            logger.error(f"[history] 손상 파일 백업 실패: {backup_err}")
        return [], True


def _check_notify_mac() -> None:
    """진단 전용 (2026-07-11) — macOS 알림 액션 버튼 백엔드가 **이 프로세스의
    실제 번들 신원**에서 알림 권한을 받는지 확인한다.

    `UNUserNotificationCenter`(core/notify_mac.py)는 요청하는 프로세스의
    실행 경로/서명/Info.plist 로 신원을 판단하므로, 이 체크는 반드시
    PyInstaller 로 빌드+서명된 `.app` 안의 실제 실행 파일로 돌려야 의미가
    있다 — `python main.py --check-notify-mac` 처럼 개발 venv 로 돌리면
    무서명 python3 프로세스 신원이라 늘 미승인으로 나온다(기대된 동작,
    core/notify_mac.py 모듈 docstring 참조).

    표준출력에 `NOTIFY_MAC_CHECK: <unsupported|ok|failed>` 한 줄을 남기고
    그에 맞는 종료 코드(0=ok, 1=unsupported/failed)로 끝난다 — CI 로그에서
    grep 하기 쉽게.

    macOS 가 아니면 `get_actionable_notifier()`가 그 플랫폼의(엉뚱한) 백엔드를
    반환할 수 있으므로 — 예를 들어 Linux 에서 이 플래그를 잘못 실행하면
    실제 D-Bus 알림이 나갈 수 있다 — 플랫폼을 먼저 확인해 조용히 막는다.
    """
    if platform.system() != "Darwin":
        print("NOTIFY_MAC_CHECK: unsupported (not macOS)")
        sys.exit(1)

    from core.actionable_notify import get_actionable_notifier

    notifier = get_actionable_notifier()
    if notifier is None or not notifier.is_supported():
        print("NOTIFY_MAC_CHECK: unsupported")
        sys.exit(1)
    ok = notifier.notify_receivable(
        "diag-check", "Infinite Clipboard 진단",
        "알림 권한/실제 표시 확인용 테스트 — 무시해도 됩니다",
        "받기", "무시", lambda: None,
    )
    # 알림이 실제로 화면에 그려질 시간을 잠깐 준다 (표시 자체는 비동기).
    time.sleep(2)
    notifier.stop()
    print(f"NOTIFY_MAC_CHECK: {'ok' if ok else 'failed'}")
    sys.exit(0 if ok else 1)


def _run_window_only(window_type: str) -> None:
    """트레이 메뉴가 자기 자신을 `--window <type>` 으로 재호출했을 때의 경로.

    서버/클라이언트 네트워크 로직을 실행하지 않고 UI 창 하나만 띄운다.
    창이 닫히면 프로세스 종료. PyInstaller 번들에서도 동일 바이너리가
    `sys.executable` 이므로 이 방식이 이식성 있다.
    """
    import customtkinter
    from config import load_config

    # 리뷰 발견: 이 짧게 사는 창 프로세스가 메인 프로세스와 거의 동시에
    # load_config() 를 호출하면(둘 다 교정이 필요한 상태일 때) 각자 다른
    # 랜덤 auth_key/peer_id 로 저장을 시도해 레이스가 난다. 자동교정 저장은
    # 오래 사는 메인 프로세스에게만 맡긴다.
    config = load_config(persist_corrections=False)

    customtkinter.set_appearance_mode("System")
    root = customtkinter.CTk()
    from ui.components import enable_mac_clipboard_shortcuts
    enable_mac_clipboard_shortcuts(root, lang=get_language(config))
    root.withdraw()

    # 2026-07-12 mac-studio 오딧 #2(미확정 리드): macOS 위젯 초기화를 위해
    # 이 캐리어 root 를 한 번 보였다가 다시 숨기는데, 기존엔 deiconify 와
    # withdraw 가 서로 독립된 두 after 타이머(50ms 간격)에 의존해 WM 이
    # deiconify 를 실제로 처리하기 전에 withdraw 가 먼저 스케줄될 race 여지가
    # 있었다(빈 정사각형 창이 안 숨겨진 채 남는 증상으로 의심). deiconify 직후
    # update_idletasks() 로 이벤트 루프가 map 을 실제로 처리하도록 강제한
    # 뒤에야 withdraw 를 스케줄 — Cmd+V 위젯 초기화 목적(가시성/geometry)은
    # 그대로 두고 타이밍 구조만 견고화. macOS 실기 미검증(이 개발 세션은
    # DISPLAY 없음) — mac-studio 재현 시 재확인 요청.
    def _flash_for_macos_init():
        root.deiconify()
        root.update_idletasks()
        root.after(50, root.withdraw)
    root.after(50, _flash_for_macos_init)

    def _close_all(win=None):
        try:
            if win:
                win.destroy()
        except Exception:
            pass
        try:
            root.quit()
            root.destroy()
        except Exception:
            pass
        sys.exit(0)

    win = None
    if window_type == "settings":
        from ui.settings_window import SettingsWindow
        win = SettingsWindow(config)
    elif window_type == "history":
        from config import _get_config_dir
        from core.clipboard_manager import ClipboardManager
        from ui.history_window import HistoryWindow
        history_file = _get_config_dir() / "clipboard_history.json"
        history, corrupted = _load_clipboard_history_file(history_file)
        cm = ClipboardManager()
        win = HistoryWindow(history, cm, corrupted=corrupted, config=config,
                            history_file=history_file)
    elif window_type == "transfers":
        from config import _get_config_dir
        from ui.transfer_window import TransferWindow
        state_file = str(_get_config_dir() / "transfer_state.json")
        win = TransferWindow(state_file, config=config)
    elif window_type == "about":
        from ui.about_window import AboutWindow
        win = AboutWindow(config=config)

    if win is None:
        sys.exit(1)

    win.after(150, win.focus_force)
    win.protocol("WM_DELETE_WINDOW", lambda: _close_all(win))
    # _close_all 의 sys.exit(0) 에서도 PID 파일이 정리되도록 finally 로 감싼다.
    window_guard.write_window_pid(window_type, os.getpid())
    try:
        root.mainloop()
    finally:
        window_guard.remove_window_pid(window_type, os.getpid())


def _terminate_window_procs(procs, timeout: float = 1.0) -> None:
    """창 프로세스들에 종료 신호 → 합쳐서 timeout 안에 안 끝나면 강제 종료. 예외는 삼킨다(종료 경로)."""
    import subprocess
    live = []
    for p in procs:
        try:
            if p.poll() is None:
                p.terminate()
                live.append(p)
        except Exception:  # noqa: BLE001
            pass
    deadline = time.monotonic() + timeout
    for p in live:
        try:
            p.wait(max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            try:
                p.kill()
            except Exception:  # noqa: BLE001
                pass
        except Exception:  # noqa: BLE001
            pass
    if live:
        logger.info(f"UI 창 프로세스 {len(live)}개 닫음")


def _consume_update_result(lang):
    """재시작 후 검증 — 직전 실행이 업데이트를 예약했으면(installing_version) 결과 문구 1회.

    helper 는 설치 성공·실패와 무관하게 앱을 다시 띄우므로, 지금 버전이 목표 버전과
    같은지로 성공을 판정한다. 필드는 읽는 즉시 지운다(알림 1회).
    """
    from version import __version__
    target = updater.load_state().get("installing_version")
    if not target:
        return None
    updater.update_state(installing_version=None)
    if target == __version__:
        logger.info(f"[업데이트] v{target} 설치 확인")
        return t("v{version} 로 업데이트됐습니다", lang).format(version=target)
    log_path = Path(LOG_FILE).parent / "update-helper.log"
    logger.warning(f"[업데이트] v{target} 설치 안 됨 (현재 v{__version__}) — {log_path}")
    return t("업데이트가 설치되지 않았습니다 (로그: {path})", lang).format(path=log_path)


def main():
    """메인 함수"""
    from version import __version__, __app_name__
    parser = argparse.ArgumentParser(description=f"{__app_name__} v{__version__}")
    parser.add_argument("--version", action="version",
                        version=f"{__app_name__} {__version__}")
    parser.add_argument("--mode", choices=["server", "client"], help="실행 모드")
    parser.add_argument("--host", help="서버 IP (클라이언트 모드)")
    parser.add_argument("--port", type=int, help="포트 번호")
    # --key는 제거됨 — 프로세스 목록(ps/Task Manager)에서 노출되므로
    # 인증 키는 settings.json에서만 읽는다.
    parser.add_argument("--no-tray", action="store_true", help="트레이 없이 콘솔 모드")
    parser.add_argument("--debug", action="store_true", help="디버그 모드 (상세 로그)")
    # 내부용: 트레이가 자기 자신을 재호출해 UI 창만 띄울 때 사용
    parser.add_argument("--window", choices=["settings", "history", "transfers", "about"],
                        help=argparse.SUPPRESS)
    # 진단 전용 (2026-07-11): 빌드+서명된 .app 안에서 macOS 알림 권한이 실제로
    # 승인되는지 확인 — 반드시 프로즌 실행 파일로 돌려야 의미 있음(_check_notify_mac 참조)
    parser.add_argument("--check-notify-mac", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    # 로깅 초기화
    _setup_logging(debug=args.debug, purge_legacy=not args.window)

    if args.check_notify_mac:
        _check_notify_mac()
        return

    # UI 창 전용 서브 모드 — 서버/클라이언트 초기화 없이 조기 반환
    if args.window:
        _run_window_only(args.window)
        return

    # 같은 설정으로 앱이 두 개 뜨면 둘이 같은 peer_id 로 서버에 붙으려 해 하나가 계속
    # 거부된다(core/single_instance.py). 설정 로드·네트워크 시작보다 먼저 막는다.
    instance_lock = InstanceLock()
    if not instance_lock.acquire():
        logger.info("이미 실행 중 — 이 프로세스는 종료합니다")
        instance_lock.signal_second_start(__version__, _program_path())
        return

    # 설정 로드
    config = load_config()
    # C3/C4: tray 가 생기기 전에 발생한 시작 경고(설정 손상/서버 바인드 실패)를
    # 모아뒀다가 tray 준비 후 한 번에 notify.
    startup_warnings = []
    if get_last_config_warning():
        startup_warnings.append(get_last_config_warning())

    # CLI 인자로 설정 오버라이드
    if args.mode:
        config.mode = args.mode
    if args.host:
        config.server_host = args.host
    if args.port:
        config.port = args.port

    logger.info(f"{__app_name__} v{__version__} 시작")
    logger.info(f"모드: {config.mode} | 기기: {config.device_name}")
    logger.info(f"OS: {platform.system()} {platform.release()}")
    logger.info(f"로그 파일: {LOG_FILE}")

    # 앱 시작
    app = InfiniteClipboard(config)
    app.instance_lock = instance_lock
    app.start()
    if app._startup_error:
        startup_warnings.append(app._startup_error)
    update_result = _consume_update_result(app._lang)
    if update_result:
        startup_warnings.append(update_result)

    if args.no_tray:
        # 설정 변경 감시 시작
        threading.Thread(
            target=_watch_config_for_restart, args=(app,), daemon=True
        ).start()

        # 콘솔 모드 — Ctrl+C로 종료
        try:
            while app.running:
                time.sleep(1)
        except KeyboardInterrupt:
            logger.info("종료 요청 (Ctrl+C)")
        finally:
            app.stop()
    else:
        # 트레이 모드 — 시스템 트레이에서 실행 (블로킹)
        from ui.tray import TrayApp
        tray = TrayApp(app)
        # v2.3 audit P2: 양방향 link — app._cleanup_staging 이 tray.notify 호출.
        app.tray = tray

        # C3/C4: tray 준비 완료 — 시작 단계에서 쌓인 경고를 이제 notify
        for warning in startup_warnings:
            tray.notify("Infinite Clipboard", warning)

        # 설정 변경 감시 시작
        threading.Thread(
            target=_watch_config_for_restart, args=(app, tray), daemon=True
        ).start()

        try:
            tray.run()
        except KeyboardInterrupt:
            logger.info("종료 요청 (Ctrl+C)")
        finally:
            app.stop()

    # 2026-09-29 자동 업데이트: 앱이 멈춘 «뒤» 설치 helper 실행(파일 교체·재실행은 helper 몫).
    # helper 를 못 띄우면 설정 재시작 경로로 대체 — 앱이 꺼진 채 남지 않게(재시작 후 검증이
    # «설치되지 않았습니다» 로 알린다).
    if app._post_exit:
        logger.info(f"[업데이트] 종료 후 설치 helper 실행: {app._post_exit}")
        try:
            updater.spawn_post_exit(app._post_exit, platform.system())
        except Exception as e:
            logger.error(f"[업데이트] helper 실행 실패 — 재시작으로 대체: {e}")
            app._restart_requested = True
        else:
            sys.exit(0)

    # 재시작 요청 시 새 프로세스 시작 후 현재 프로세스 종료
    if app._restart_requested:
        logger.info("[설정] 앱 재시작 실행")
        import subprocess
        if getattr(sys, "frozen", False):
            # PyInstaller 번들: sys.executable 이 바이너리이고 sys.argv[0] 도
            # 같은 바이너리 경로라, sys.argv 를 그대로 추가하면 바이너리 경로가
            # positional 인자로 한 번 더 들어가 argparse 가 SystemExit(2) 로 즉사한다.
            # argv[1:] (실제 사용자 인자)만 전달해야 한다.
            cmd = [sys.executable] + sys.argv[1:]
        else:
            # 개발 모드: python + main.py + 인자
            cmd = [sys.executable] + sys.argv
        subprocess.Popen(cmd, start_new_session=True)
        sys.exit(0)


if __name__ == "__main__":
    main()
