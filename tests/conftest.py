"""pytest 공통 설정 — 프로젝트 루트를 sys.path에 추가."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


# ── Linux: keep tests off the developer's real desktop clipboard ──────────────
#
# 2026-11-29: on a Linux desktop with the installed app running, a plain `pytest`
# took the real clipboard — test_lazy_e2e_xvfb's tmp e2e.txt and test_lazy_x11's
# fake PNG were owned through X11 (XWayland syncs that into the Wayland clipboard),
# the installed app saw them as real copies ("[클립보드] 변경 감지: files" → offer
# error on a vanished tmp path; "cannot identify image file"), and could offer
# them to other PCs while overwriting what the user had copied.
#
# Rule: on Linux the real clipboard is off-limits unless the run opts in with
# IC_TEST_REAL_CLIPBOARD=1. CI sets it (Xvfb / headless sway are throwaway
# displays). Do NOT auto-allow "DISPLAY is Xvfb": `xvfb-run` started from a
# desktop terminal still inherits WAYLAND_DISPLAY / XDG_SESSION_TYPE / the session
# D-Bus, and the app's text write goes to wl-copy or Klipper regardless of DISPLAY.
# To run the real-clipboard tests locally, use a session with no desktop
# clipboard: `env -u WAYLAND_DISPLAY -u XDG_SESSION_TYPE -u DBUS_SESSION_BUS_ADDRESS
# -u XDG_RUNTIME_DIR IC_TEST_REAL_CLIPBOARD=1 xvfb-run -a python -m pytest tests/`.
# XDG_RUNTIME_DIR must go too: with WAYLAND_DISPLAY unset, libwayland (wl-copy)
# falls back to $XDG_RUNTIME_DIR/wayland-0, which is the real compositor on many
# desktops.
REAL_CLIPBOARD_OPT_IN = "IC_TEST_REAL_CLIPBOARD"


def _real_clipboard_allowed() -> bool:
    if sys.platform != "linux":
        # macOS has its own sibling guard item; Windows tests are CI-only.
        return True
    return os.environ.get(REAL_CLIPBOARD_OPT_IN) == "1"


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "real_clipboard: owns or writes the real OS clipboard; on Linux skipped "
        f"unless {REAL_CLIPBOARD_OPT_IN}=1 (set in CI)",
    )


def pytest_collection_modifyitems(config, items):
    if _real_clipboard_allowed():
        return
    skip = pytest.mark.skip(
        reason=f"real clipboard test — skipped on Linux unless {REAL_CLIPBOARD_OPT_IN}=1 "
        "(CI sets it; locally run it on a throwaway display, see tests/conftest.py)"
    )
    for item in items:
        if item.get_closest_marker("real_clipboard"):
            item.add_marker(skip)


# Captured at import: a test that monkeypatches subprocess.Popen with a fake has
# opted into a fake, so the write wrapper below lets that call through.
_REAL_POPEN = subprocess.Popen


@pytest.fixture(autouse=True)
def _no_real_linux_clipboard(monkeypatch):
    """Unmarked tests must not reach the real clipboard either (Linux, no opt-in).

    Every Linux path that can put something on the desktop clipboard is closed
    here, and each closed path behaves the way a headless run already does (the
    suite is green headless, so no test depends on these succeeding):
      - X11 / Wayland lazy provider construction raises → get_lazy_provider()
        returns None (its own fallback), so no selection is ever owned;
      - core.clipboard_manager._write_via_subprocess (wl-copy / xclip / xsel)
        returns False unless the test replaced subprocess.Popen with a fake;
      - LinuxClipboard never binds Klipper D-Bus (setClipboardContents is the
        last write fallback) and never starts `wl-paste --watch` on the user's
        clipboard.
    Tests that patch these themselves still win (their monkeypatch runs later).
    """
    if _real_clipboard_allowed():
        return

    def _blocked_provider_init(self, *_a, **_k):
        raise RuntimeError(
            f"real clipboard provider blocked in tests (set {REAL_CLIPBOARD_OPT_IN}=1)"
        )

    for modname, clsname in (("core.lazy_x11", "X11LazyProvider"),
                             ("core.lazy_wayland", "WaylandLazyProvider")):
        try:
            mod = __import__(modname, fromlist=[clsname])
        except Exception:
            continue  # backend deps missing → factory already returns None
        monkeypatch.setattr(getattr(mod, clsname), "__init__", _blocked_provider_init)

    try:
        from core import clipboard_manager as cm
    except ImportError:
        return
    real_write = cm._write_via_subprocess

    def _guarded_write(cmd, payload, env=None, timeout=5.0):
        if subprocess.Popen is _REAL_POPEN:
            return False  # would hit the real clipboard tool
        return real_write(cmd, payload, env=env, timeout=timeout)

    monkeypatch.setattr(cm, "_write_via_subprocess", _guarded_write)
    monkeypatch.setattr(cm.LinuxClipboard, "_init_klipper_dbus", lambda self: None)
    monkeypatch.setattr(cm.LinuxClipboard, "_start_watch", lambda self: None)


@pytest.fixture(autouse=True)
def _isolate_config_dir(monkeypatch, tmp_path):
    """테스트가 실제 사용자의 `~/.config/InfiniteClipboard/`(또는 OS별 등가 경로)를
    건드리지 않도록 격리.

    `InfiniteClipboard(AppConfig(...))`를 직접 생성하는 테스트(예:
    test_receive_offer_retry.py)는 `CheckpointManager()`(core/file_transfer.py:1171)와
    `_save_transfer_state`(main.py) 등이 `config._get_config_dir()`를 거쳐 실제 앱
    설정 디렉토리에 즉시 파일을 쓴다. 이 리포는 실제로 실행 중인 데몬이 있고 그
    디렉토리의 `transfer_state.json`에 사용자가 아직 받지 않은 실제 receivable
    offer 가 들어있을 수 있다 — 격리 없이 테스트를 돌리면 그 상태를 덮어써 사라지게
    할 위험이 있다. `main.py`/`core/file_transfer.py` 모두 `from config import
    _get_config_dir`를 호출 시점에 지연 임포트하므로, 모듈 속성 하나만 patch 하면
    양쪽 경로가 전부 격리된다.
    """
    import config
    monkeypatch.setattr(config, "_get_config_dir", lambda: tmp_path)


@pytest.fixture(autouse=True)
def _no_real_desktop_notifications(monkeypatch):
    """테스트가 실제 OS 알림(notify-send/gdbus)을 띄우지 않도록 plyer 를 무음화.

    2026-07-04 발견: `main.InfiniteClipboard._notify`는 tray 없으면(테스트에서
    `self.tray`는 항상 기본값 None) `plyer.notification.notify(...)`로 폴백하는데,
    이건 실제로 subprocess(notify-send/gdbus)를 실행해 개발자 데스크톱에 진짜 팝업을
    띄운다. `_receive_offer`/`_provider_fetch` 를 반복 호출하는 테스트(특히
    test_receive_offer_retry.py 21건)가 세션당 수십 개의 실제 알림을 띄우는 부작용을
    일으켰다. tests/test_notify_fallback.py 처럼 개별 테스트가 plyer 자체를 명시적으로
    monkeypatch 하는 경우엔 그 테스트 함수 안의 patch 가 이 기본값을 그대로 덮어써
    정상 동작한다(monkeypatch 는 LIFO 로 되돌아가므로 서로 간섭 없음).
    """
    # 🔴 `import plyer.notification` 은 쓰지 말 것 — plyer 의 notification 은 하위 모듈이 아니라
    # `plyer/__init__.py` 의 Proxy 속성이라 그 import 는 항상 ModuleNotFoundError 다.
    # 예전 코드가 그렇게 써서 이 fixture 가 늘 조용히 빠졌고, pytest 1회마다 실제 알림
    # 약 60개가 개발자 데스크톱에 쌓였다(2026-11-28 실측, 사용자 스크린샷).
    try:
        import plyer
    except ImportError:
        return
    monkeypatch.setattr(plyer.notification, "notify", lambda **_kwargs: None, raising=False)


@pytest.fixture(autouse=True)
def _no_real_plain_dbus_notifications(monkeypatch):
    """TrayApp.notify on Linux sends plain notifications through
    core.notify_linux.send_plain_notification (Gio D-Bus) before plyer — stub it to
    «failed» so tests fall through to the muted plyer above instead of popping a
    real desktop notification. tests/test_tray_plain_notify_linux.py calls the real
    function it captured at import time, with a fake `gi`.
    """
    try:
        from core import notify_linux
    except ImportError:
        return
    monkeypatch.setattr(notify_linux, "send_plain_notification", lambda *_a, **_k: False)


@pytest.fixture(autouse=True)
def _no_real_actionable_notifications(monkeypatch):
    """테스트가 실제 액션 버튼 알림(D-Bus Notify 등)을 띄우지 않도록 기본 비활성화.

    `_add_receivable`(main.py)이 `_ensure_actionable_notifier()`를 통해
    `get_actionable_notifier()`를 호출하는데, 이 Linux 개발 환경엔 실제 세션
    D-Bus 가 연결돼(`core/notify_linux.py`) 진짜 "받기"/"무시" 버튼 알림을
    개발자 데스크톱에 띄운다 — plyer 를 무음화한 `_no_real_desktop_notifications`
    와 같은 이유로 기본은 미지원(None)으로 되돌려 기존 plyer 폴백 경로만 타게
    한다. main.py 가 `from core.actionable_notify import get_actionable_notifier`
    로 이름을 자기 네임스페이스에 바인딩해두므로, 원본 모듈이 아니라 `main`
    모듈의 바인딩을 patch 해야 실제로 적용된다. actionable 백엔드 자체를
    테스트하려는 케이스는 `app.actionable_notifier`/`app._actionable_notifier_inited`
    를 직접 주입해(tests/test_lazy_orchestration.py 의 `_StubProvider` 패턴과
    동일) 이 기본값을 우회한다.

    `main` 임포트는 `core.file_transfer`(xxhash) / `core.clipboard_manager`
    (Pillow) 를 끌어오는 무거운 체인이다 — CI 의 windows/macos 잡처럼
    `core.lazy_win`/`core.lazy_mac` 만 테스트하려고 최소 의존성만 설치한
    환경(2026-07-10 CI 회귀로 실측)에서는 `import main` 자체가 실패한다.
    그 경우 애초에 그 테스트들이 `main`을 쓰지 않는다는 뜻이므로(수집은
    이미 성공했고, 이 fixture 는 setup 시점에만 실행됨) 조용히 아무 것도
    안 하고 넘어간다 — `_no_real_desktop_notifications`의 plyer ImportError
    처리와 동일한 방어 패턴.
    """
    try:
        import main
    except ImportError:
        return
    monkeypatch.setattr(main, "get_actionable_notifier", lambda: None)


@pytest.fixture(autouse=True)
def _no_real_update_check(monkeypatch):
    """2026-09-29 자동 업데이트: InfiniteClipboard.start() 가 띄우는 확인 스레드가 테스트 중
    실제 GitHub 에 요청하지 않게 첫 확인 지연을 사실상 무한으로. 확인 로직 테스트는
    check_for_update() 를 직접 호출한다(tests/test_update_orchestration.py)."""
    from core import updater
    monkeypatch.setattr(updater, "FIRST_CHECK_DELAY_SECONDS", 10 ** 9)


def _snapshot_pasteboard(pb):
    """macOS NSPasteboard 의 changeCount 와 각 item 의 (uti, bytes) 목록을 캡처한다."""
    before_count = pb.changeCount()
    captured_items = []
    try:
        pb_items = pb.pasteboardItems() or []
    except Exception:
        pb_items = []
    for item in pb_items:
        pairs = []
        try:
            utis = item.types() or []
        except Exception:
            utis = []
        for uti in utis:
            try:
                ns_data = item.dataForType_(uti)
                if ns_data is not None:
                    pairs.append((str(uti), bytes(ns_data)))
            except Exception:
                continue
        if pairs:
            captured_items.append(pairs)
    return before_count, captured_items


def _restore_pasteboard(pb, snapshot, item_cls, data_cls) -> bool:
    """changeCount 가 바뀐 경우에만 스냅샷으로 NSPasteboard 를 복원한다."""
    before_count, captured_items = snapshot
    if pb.changeCount() == before_count:
        return False
    pb.clearContents()
    rebuilt = []
    for pairs in captured_items:
        item = item_cls.alloc().init()
        has_data = False
        for uti, raw in pairs:
            ns_data = data_cls.dataWithBytes_length_(raw, len(raw))
            if ns_data is not None:
                item.setData_forType_(ns_data, uti)
                has_data = True
        if has_data:
            rebuilt.append(item)
    pb.writeObjects_(rebuilt)
    return True


@pytest.fixture(autouse=True)
def _restore_mac_pasteboard():
    """macOS 테스트 실행 전후에 실제 NSPasteboard 내용을 보존·복원한다."""
    if sys.platform != "darwin":
        yield
        return
    try:
        from AppKit import NSPasteboard, NSPasteboardItem
        from Foundation import NSData
    except ImportError:
        yield
        return

    try:
        pb = NSPasteboard.generalPasteboard()
        if pb is None:
            yield
            return
        snapshot = _snapshot_pasteboard(pb)
    except Exception:
        yield
        return
    yield
    try:
        _restore_pasteboard(pb, snapshot, NSPasteboardItem, NSData)
    except Exception:
        pass
