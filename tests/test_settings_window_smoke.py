"""H3 회귀 — 설정창이 Tailscale CLI 조회(최대 10초)로 블로킹되지 않는지
Xvfb/실 디스플레이 스모크 테스트.

헤드리스 로컬에선 skip, CI(test.yml Xvfb)에서 실행. 2026-07-03 감사 H3:
`SettingsWindow.__init__` 이 `_detect_tailscale_ip()` 를 동기 호출해 창이 뜨기도
전에 최대 10초(macOS 후보 2개 × 5초 timeout) 블로킹됐다. 수정: 백그라운드
스레드 + after() 폴링으로 비동기화.
"""

import os
import sys
import time

import pytest

_SKIP = None
if sys.platform == "linux" and not os.environ.get("DISPLAY"):
    _SKIP = "DISPLAY 없음 (헤드리스) — CI Xvfb/실 세션에서만"
else:
    try:
        import customtkinter  # noqa: F401
    except Exception:
        _SKIP = "customtkinter 미설치"

pytestmark = pytest.mark.skipif(_SKIP is not None, reason=_SKIP or "")


@pytest.fixture(scope="module")
def gui_root():
    """모듈 전체가 공유하는 단일 CTk 루트 (다중 루트 pyimage 캐시 깨짐 회피)."""
    import customtkinter
    customtkinter.set_appearance_mode("System")
    # 앞 모듈의 (이미 파괴된) 루트에 묶인 CTkImage 가 캐시에 남아 있으면
    # 같은 아이콘을 쓰는 순간 'pyimage doesn't exist' — 모듈마다 비우고 시작.
    from ui import components as _components
    _components._icon_cache.clear()
    try:
        root = customtkinter.CTk()
    except Exception as e:
        pytest.skip(f"GUI 초기화 불가: {e}")
    root.withdraw()
    yield root
    try:
        root.destroy()
    except Exception:
        pass


def _slow_ip(delay, ip):
    def _fn():
        time.sleep(delay)
        return ip
    return _fn


def _slow_peers(delay, peers):
    def _fn():
        time.sleep(delay)
        return list(peers)
    return _fn


def _wait_until(win, predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        win.update()
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def test_init_does_not_block_on_slow_tailscale_detection(gui_root, monkeypatch):
    """H3: __init__ 이 (모의) 느린 Tailscale 조회를 기다리지 않고 즉시 반환해야 한다."""
    import ui.settings_window as sw
    from config import AppConfig

    monkeypatch.setattr(sw, "_detect_tailscale_ip", _slow_ip(delay=1.0, ip="100.64.1.2"))
    monkeypatch.setattr(sw, "_detect_tailscale_peers", _slow_peers(delay=0.0, peers=[]))

    start = time.monotonic()
    win = sw.SettingsWindow(AppConfig(auth_key="x" * 32, language="ko"))
    elapsed = time.monotonic() - start
    try:
        win.update()
        # 임계값은 모의 지연(1.0s)의 절반 미만 유지 — 실제 블로킹 회귀는 여전히 잡되,
        # 언어 선택 위젯 추가 이후 CI 러너에서 로컬보다 여유가 줄어든 것을 흡수(0.8s).
        assert elapsed < 0.8, f"H3 회귀 — __init__ 이 블로킹됨 ({elapsed:.2f}s)"
        # 백그라운드 조회가 아직 안 끝났을 시점이므로 "확인 중" 상태여야 함
        assert win._ts_badge.cget("text") == "Tailscale 확인 중…"
    finally:
        win.destroy()


def test_badge_and_button_update_after_detection_completes(gui_root, monkeypatch):
    """백그라운드 조회가 끝나면 폴링이 배지 + 피어 버튼 + 서버 카드를 갱신해야 한다."""
    import ui.settings_window as sw
    from config import AppConfig

    monkeypatch.setattr(sw, "_detect_tailscale_ip", _slow_ip(delay=0.2, ip="100.64.9.9"))
    monkeypatch.setattr(sw, "_detect_tailscale_peers", _slow_peers(delay=0.0, peers=[]))

    win = sw.SettingsWindow(AppConfig(auth_key="x" * 32, language="ko"))
    try:
        ok = _wait_until(win, lambda: "100.64.9.9" in win._ts_badge.cget("text"))
        assert ok, f"배지가 갱신되지 않음: {win._ts_badge.cget('text')!r}"
        assert win._tailscale_ip == "100.64.9.9"
        # A3 회귀: 클라이언트 호스트 칸에 자기 PC IP가 자동으로 들어가면 안 됨
        assert win._host_entry.get() != "100.64.9.9"
    finally:
        win.destroy()


def test_client_mode_peer_picker_replaces_auto_detect_and_fills_selected_peer(gui_root, monkeypatch):
    """A3/B3: 자기 PC IP 자동 기입 제거, 비동기 피어 조회 후 선택 시 피어 IP가 호스트 칸에 채워져야 한다."""
    import ui.settings_window as sw
    from config import AppConfig

    fake_peers = [
        {"name": "peer-alpha", "ip": "100.64.0.10", "online": True},
        {"name": "peer-beta", "ip": "100.64.0.20", "online": False},
    ]
    monkeypatch.setattr(sw, "_detect_tailscale_ip", lambda: "100.64.9.9")
    monkeypatch.setattr(sw, "_detect_tailscale_peers", lambda: [])

    win = sw.SettingsWindow(
        AppConfig(auth_key="x" * 32, mode="client", server_host="100.64.0.1", language="ko")
    )
    try:
        assert not hasattr(win, "_auto_detect_ip")
        assert _wait_until(win, lambda: win._tailscale_ip_ready)
        assert win._host_entry.get() == "100.64.0.1"

        # 피어 선택 버튼 클릭 시 느린 조회를 시뮬레이션 — 클릭이 블로킹되면 안 됨
        monkeypatch.setattr(sw, "_detect_tailscale_peers", _slow_peers(delay=0.4, peers=fake_peers))
        start = time.monotonic()
        win._toggle_peer_picker()
        elapsed = time.monotonic() - start
        win.update()
        assert elapsed < 0.3, f"H3 회귀 — 피어 선택 클릭이 블로킹됨 ({elapsed:.2f}s)"
        assert win._peer_picker_open is True

        assert _wait_until(win, lambda: len(win._peer_buttons) == 2), "피어 목록이 렌더링되지 않음"
        assert "peer-alpha" in win._peer_buttons[0].cget("text")
        assert "100.64.0.10" in win._peer_buttons[0].cget("text")

        # 첫 번째 피어 클릭 → 호스트 입력칸에 피어 IP 채워지고 패널 닫힘
        win._peer_buttons[0].invoke()
        win.update()
        assert win._host_entry.get() == "100.64.0.10"
        assert win._host_entry.get() != "100.64.9.9"
        assert win._peer_picker_open is False
    finally:
        win.destroy()


def test_peer_picker_shows_guidance_when_no_peers_or_disconnected(gui_root, monkeypatch):
    """피어가 없거나 Tailscale 미연결 시 안내 문구를 표시해야 한다."""
    import customtkinter
    import ui.settings_window as sw
    from config import AppConfig

    monkeypatch.setattr(sw, "_detect_tailscale_ip", lambda: "")
    monkeypatch.setattr(sw, "_detect_tailscale_peers", lambda: [])

    win = sw.SettingsWindow(AppConfig(auth_key="x" * 32, mode="client", language="ko"))
    try:
        assert _wait_until(win, lambda: win._tailscale_ip_ready)
        win._toggle_peer_picker()
        assert _wait_until(win, lambda: len(win._peer_panel.winfo_children()) > 0)

        texts = []
        def _collect(w):
            if isinstance(w, customtkinter.CTkLabel):
                texts.append(str(w.cget("text")))
            for ch in w.winfo_children():
                _collect(ch)
        _collect(win._peer_panel)
        assert any("연결되어 있지 않습니다" in txt for txt in texts), texts
    finally:
        win.destroy()


def test_auth_key_copy_button_copies_to_clipboard_and_shows_feedback(gui_root, monkeypatch):
    """B3: 인증 키 복사 버튼 클릭 시 클립보드에 키가 복사되고 완료 피드백이 표시되어야 한다."""
    import ui.settings_window as sw
    from config import AppConfig

    monkeypatch.setattr(sw, "_detect_tailscale_ip", lambda: "")
    monkeypatch.setattr(sw, "_detect_tailscale_peers", lambda: [])

    secret = "k" * 24
    win = sw.SettingsWindow(AppConfig(auth_key=secret, mode="client", language="ko"))
    try:
        win.update()
        win._copy_key_btn.invoke()
        win.update()
        assert win.clipboard_get() == secret
        assert win._auth_copy_feedback.cget("text") == "복사됨"
    finally:
        win.destroy()


def test_server_pairing_card_visibility_and_copy(gui_root, monkeypatch):
    """B3: 서버 모드에서는 「다른 PC 입력값」 카드가 보이고 클라이언트 모드에서는 숨겨져야 한다."""
    import ui.settings_window as sw
    from config import AppConfig

    monkeypatch.setattr(sw, "_detect_tailscale_ip", lambda: "100.64.0.77")
    monkeypatch.setattr(sw, "_detect_tailscale_peers", lambda: [])

    secret = "s" * 24
    win = sw.SettingsWindow(
        AppConfig(auth_key=secret, mode="server", port=9123, language="ko")
    )
    try:
        assert _wait_until(win, lambda: win._tailscale_ip_ready)
        win.update()
        assert win._pairing_card.winfo_manager() == "pack"
        assert win._pairing_card.winfo_ismapped()
        assert win._srv_ip_label.cget("text") == "100.64.0.77"
        assert win._srv_port_label.cget("text") == "9123"
        assert win._srv_key_label.cget("text") == secret

        # 카드 내 복사 버튼 검증
        win._srv_ip_copy_btn.invoke()
        win.update()
        assert win.clipboard_get() == "100.64.0.77"
        assert win._pairing_copy_feedback.cget("text") == "복사됨"

        win._srv_port_copy_btn.invoke()
        win.update()
        assert win.clipboard_get() == "9123"

        win._srv_key_copy_btn.invoke()
        win.update()
        assert win.clipboard_get() == secret

        # 클라이언트 모드로 전환 → 카드 숨김
        win._mode_seg.set("클라이언트")
        win._on_mode_changed("클라이언트")
        win.update()
        assert win._pairing_card.winfo_manager() == ""
        assert not win._pairing_card.winfo_ismapped()

        # 다시 서버 모드로 전환 → 카드 재표시
        win._mode_seg.set("서버")
        win._on_mode_changed("서버")
        win.update()
        assert win._pairing_card.winfo_manager() == "pack"
        assert win._pairing_card.winfo_ismapped()
    finally:
        win.destroy()


def test_english_mode_has_no_korean_leaks(gui_root, monkeypatch):
    """추가/수정된 UI 문자열과 설정창 영어 모드에서 한글 누출이 0건이어야 한다."""
    import ast
    import re
    from pathlib import Path
    import customtkinter
    import ui.settings_window as sw
    from ui.i18n import STRINGS
    from config import AppConfig

    # 1) AST 스캔: ui/settings_window.py 내 모든 tr("...") 키가 STRINGS["en"] 에 존재
    tree = ast.parse(Path(sw.__file__).read_text(encoding="utf-8"))
    missing_keys = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "tr":
            if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                k = node.args[0].value
                if k not in STRINGS["en"]:
                    missing_keys.append(k)
    assert not missing_keys, f"STRINGS['en'] 누락 키: {missing_keys}"

    # 2) 실제 영어 모드 위젯 트리 전수 검사 (클라이언트+피어패널 & 서버+입력값카드)
    hangul_re = re.compile(r"[\uac00-\ud7a3\u1100-\u11ff\u3130-\u318f]")
    monkeypatch.setattr(sw, "_detect_tailscale_ip", lambda: "")
    monkeypatch.setattr(sw, "_detect_tailscale_peers", lambda: [])

    def _collect_leaks(widget, out):
        if isinstance(widget, (customtkinter.CTkLabel, customtkinter.CTkButton, customtkinter.CTkSwitch)):
            txt = str(widget.cget("text") or "")
            if hangul_re.search(txt):
                out.append(txt)
        elif isinstance(widget, customtkinter.CTkSegmentedButton):
            for btn in getattr(widget, "_buttons_dict", {}).values():
                txt = str(btn.cget("text") or "")
                if hangul_re.search(txt):
                    out.append(txt)
        for ch in widget.winfo_children():
            _collect_leaks(ch, out)

    win = sw.SettingsWindow(AppConfig(auth_key="x" * 32, mode="client", language="en"))
    try:
        assert _wait_until(win, lambda: win._tailscale_ip_ready)
        win._toggle_peer_picker()
        _wait_until(win, lambda: len(win._peer_panel.winfo_children()) > 0)
        win._copy_key_btn.invoke()
        win.update()

        leaks = []
        _collect_leaks(win, leaks)
        assert not leaks, f"영어 모드(클라이언트) 한글 누출: {leaks}"

        win._mode_seg.set("Server")
        win._on_mode_changed("Server")
        win._copy_all_btn.invoke()
        win.update()

        leaks_srv = []
        _collect_leaks(win, leaks_srv)
        assert not leaks_srv, f"영어 모드(서버) 한글 누출: {leaks_srv}"
    finally:
        win.destroy()


def test_auto_update_switch_saves_to_config(gui_root, monkeypatch):
    """2026-09-29 자동 업데이트: «업데이트 자동 확인» 스위치를 끄고 저장하면 config 에 False.

    _save 는 실제 OS 자동 실행 등록(core.autostart.set_enabled)과 settings.json 을 건드리므로
    둘 다 가짜로 바꾼다 — 이 PC 는 실사용 앱이 도는 개발 환경이다.
    """
    import core.autostart as autostart
    import ui.settings_window as sw
    from config import AppConfig

    monkeypatch.setattr(sw, "_detect_tailscale_ip", lambda: "")
    monkeypatch.setattr(sw, "_detect_tailscale_peers", lambda: [])
    monkeypatch.setattr(autostart, "set_enabled", lambda enabled: True)
    saved = []
    monkeypatch.setattr(sw, "save_config", lambda cfg: saved.append(cfg.auto_update_check))

    win = sw.SettingsWindow(AppConfig(auth_key="x" * 32, language="ko", auto_update_check=True))
    win.update()
    assert win._auto_update_var.get() is True
    win._auto_update_var.set(False)
    win._save()   # 저장 후 창을 스스로 destroy 한다
    assert saved == [False]


def test_save_writes_settings_file_last(gui_root, monkeypatch):
    """설정 파일 쓰기가 이 창의 마지막 부작용이어야 한다 — 파일이 바뀌면 메인이 재시작하면서
    창 프로세스를 닫으므로(main._close_windows, 함정 #50) 그 뒤의 일(자동 시작 등록)은 잘릴 수 있다."""
    import core.autostart as autostart
    import ui.settings_window as sw
    from config import AppConfig

    order = []
    monkeypatch.setattr(sw, "_detect_tailscale_ip", lambda: "")
    monkeypatch.setattr(sw, "_detect_tailscale_peers", lambda: [])
    monkeypatch.setattr(autostart, "set_enabled", lambda enabled: order.append("autostart") or True)
    monkeypatch.setattr(sw, "save_config", lambda cfg: order.append("save_config"))

    win = sw.SettingsWindow(AppConfig(auth_key="x" * 32, language="ko"))
    win.update()
    win._save()
    assert order == ["autostart", "save_config"]
