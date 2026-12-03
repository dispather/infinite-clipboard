"""
Infinite Clipboard 설정 창 — S4 리뉴얼 (Terminal Calm 방향성).

Refactoring UI 7원칙 + Design Craft + Interface Micro-Details 적용:
- 3섹션 그룹핑 (연결 / 받기 / 일반) + 서버 모드 전용 입력값 카드
- Whisper borders (rgba alpha 0.06) 로 깊이 표현
- Signature: 상태색이 앱 전체를 물들임 (Tailscale 상태 dot + 피어 선택 버튼 색)
- 한국어 라벨 통일 및 내부 용어 제거
"""

import os
import sys

# 별도 프로세스로 실행될 때 부모 디렉토리(infinite-clipboard/)를 모듈 경로에 추가
_parent_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _parent_dir not in sys.path:
    sys.path.insert(0, _parent_dir)

import platform
import shutil
import subprocess
import threading
from typing import Optional
import customtkinter

from config import AppConfig, save_config
from core.lazy_clipboard import BACKEND_WAYLAND, detect_backend
from ui import theme as t
# 주의: 위에서 theme 을 `t` 로 import 했으므로, i18n 의 t() 는 `tr` 로 별칭한다
# (동일 이름이면 theme 모듈이 shadowing 되어 t.SP/t.tray_bg 등이 전부 깨진다).
from ui.i18n import get_language, t as tr
from ui.components import (
    SectionCard, SectionHeader, FormRow,
    PrimaryButton, SecondaryButton, IconButton, Badge,
    load_icon, apply_window_icon, enable_mousewheel_scroll, bind_focus_ring,
    measure_text_width,
)

customtkinter.set_appearance_mode("dark")
customtkinter.set_default_color_theme("blue")


def _native_directory_dialog(parent=None, initial_dir=None, lang="ko") -> str:
    """OS 네이티브 디렉토리 선택 대화상자."""
    system = platform.system()

    if system == "Linux" and shutil.which("kdialog"):
        cmd = ["kdialog", "--getexistingdirectory", initial_dir or os.path.expanduser("~")]
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            if result.returncode == 0 and result.stdout.strip():
                return result.stdout.strip()
        except Exception:
            pass
        return ""

    if system == "Linux" and shutil.which("zenity"):
        cmd = ["zenity", "--file-selection", "--directory"]
        if initial_dir:
            cmd.append(f"--filename={initial_dir}/")
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            if result.returncode == 0 and result.stdout.strip():
                return result.stdout.strip()
        except Exception:
            pass
        return ""

    from tkinter import filedialog
    return filedialog.askdirectory(
        title=tr("저장 경로 선택", lang), initialdir=initial_dir,
    ) or ""


def _detect_tailscale_ip() -> str:
    try:
        from core.tailscale import get_tailscale_ip
        return get_tailscale_ip() or ""
    except Exception:
        return ""


def _detect_tailscale_peers() -> list[dict]:
    try:
        from core.tailscale import get_tailscale_peers
        return get_tailscale_peers()
    except Exception:
        return []


class SettingsWindow(customtkinter.CTkToplevel):
    """설정 창 — 연결 / 받기 / 일반 3섹션 그룹핑."""

    _MODE_TO_KR = {"server": "서버", "client": "클라이언트"}
    _MODE_TO_EN = {"서버": "server", "클라이언트": "client"}
    # v2.2 R2: bind_address 매핑 (config 값 ↔ UI 라벨)
    _BIND_TO_KR = {"": "Tailscale 자동", "0.0.0.0": "모든 인터페이스"}
    _BIND_TO_EN = {"Tailscale 자동": "", "모든 인터페이스": "0.0.0.0"}
    # v2.3 audit #10: 충돌 정책 매핑. 한국어 라벨은 사용자가 직관적으로 선택.
    # 영어 키는 config.py 의 VALID_FILE_CONFLICT_POLICIES 와 동일.
    _POLICY_TO_KR = {
        "overwrite": "덮어쓰기",
        "skip": "건너뛰기",
        "rename_with_timestamp": "시점 추가",
        "rename_with_counter": "번호 추가",
    }
    _POLICY_TO_EN = {v: k for k, v in _POLICY_TO_KR.items()}
    _POLICY_ORDER = ["덮어쓰기", "건너뛰기", "시점 추가", "번호 추가"]
    # A7(2026-09-28): 폼 라벨 전체(한국어 원문 키). 가장 넓은 번역 라벨 폭으로
    # 모든 FormRow 의 라벨 열을 맞춘다 — 영어는 80px 고정을 넘어 행마다 입력 열이 어긋났다.
    _FORM_LABELS = [
        "모드", "호스트", "포트", "접속 허용 범위", "인증 키",
        "저장 경로", "충돌 처리", "임시 파일 보관", "자동 받기 크기 제한",
        "기기 이름", "언어",
    ]
    # 설명 캡션 줄바꿈 폭(기본 창 500px 의 카드 안쪽 폭 기준) — 예전엔 wraplength 가
    # 없어 긴 영어 캡션이 오른쪽에서 잘렸다("…Transfers windo").
    _CAPTION_WRAP = 380

    def __init__(self, config: AppConfig, on_save_callback=None):
        super().__init__()

        self._config = config
        self._on_save_callback = on_save_callback
        # 언어는 창 수명 동안 고정 — 한 번 계산해 전 위젯에서 재사용
        # (언어 전환은 재시작 전제, 실시간 갱신 불필요).
        self._lang = get_language(config)
        # H3: Tailscale CLI 조회는 후보가 여러 개면 각 5초 timeout 이 누적돼 최대
        # 10초(macOS)까지 걸릴 수 있다. 창 생성을 막지 않도록 백그라운드 스레드로
        # 조회하고, 메인 스레드는 after() 폴링으로 결과를 받아 위젯을 갱신한다
        # (Tk 는 스레드 안전하지 않음 — transfer_window.py 의 상태파일 폴링과
        # 동일하게, 백그라운드 스레드는 위젯을 직접 건드리지 않는다).
        self._tailscale_ip = ""
        self._tailscale_peers: list[dict] = []
        self._tailscale_ip_ready = False
        self._peer_picker_open = False
        self._peers_refresh_seq = 0
        self._peers_refresh_result = None
        self._peer_buttons: list = []
        self._copy_after_ids: dict[str, str] = {}
        threading.Thread(target=self._detect_tailscale_bg, daemon=True).start()

        self.title(f"Infinite Clipboard · {tr('설정', self._lang)}")
        # Critical 감사(2026-07-10): 이전엔 950px 고정 + resizable(False,False) +
        # 스크롤 없는 CTkFrame 이라, 세로 해상도가 낮은 화면(예: 1366x768 노트북)
        # 에서 저장 버튼까지 도달 불가능했다. 컨테이너를 CTkScrollableFrame 으로
        # 바꾸고 창을 리사이즈 가능하게 열어, 화면이 작아도 스크롤로 전 섹션에
        # 도달 가능하게 한다. 버튼 바는 여전히 스크롤 밖(하단 고정)이라 항상 보임.
        self.geometry("500x700")
        self.minsize(420, 320)
        self.resizable(True, True)
        self.attributes("-topmost", True)
        self.configure(fg_color=t.tray_bg)
        apply_window_icon(self)
        self._label_width = min(
            FormRow.LABEL_WIDTH_MAX,
            max(
                FormRow.LABEL_WIDTH,
                measure_text_width(self, t.FONT_LABEL, [tr(k, self._lang) for k in self._FORM_LABELS]) + 4,
            ),
        )

        # ── 하단 버튼 바 (스크롤 바깥 고정) ─────────────────────────
        # 스크롤 영역 안에 넣으면 사용자가 저장 버튼을 찾으려 스크롤해야 해서 UX 불리.
        # pack(side="bottom") 으로 먼저 배치 → 스크롤 컨테이너가 나머지 공간 차지.
        btn_bar = customtkinter.CTkFrame(
            self, fg_color=t.tray_bg,
            border_color=t.whisper_line, border_width=0,
        )
        btn_bar.pack(side="bottom", fill="x", padx=t.SP[4], pady=(t.SP[2], t.SP[4]))

        PrimaryButton(btn_bar, text=tr("저장하고 재시작", self._lang), command=self._save).pack(
            side="right"
        )
        SecondaryButton(btn_bar, text=tr("취소", self._lang), command=self.destroy).pack(
            side="right", padx=(0, t.SP[2])
        )

        # ── 섹션 컨테이너 ────────────────────────────────────────────
        # Critical 감사(2026-07-10): CTkScrollableFrame 으로 전환 — 낮은 세로
        # 해상도 화면에서도 4섹션 전부에 스크롤로 도달 가능. 버튼 바는 위에서
        # 이미 self 에 직접 pack(side="bottom") 했으므로 스크롤 영역 밖에 고정.
        container = customtkinter.CTkScrollableFrame(self, fg_color="transparent")
        container.pack(fill="both", expand=True, padx=t.SP[4], pady=(t.SP[4], 0))
        self._container = container

        # ── 헤더: 창 제목 + Tailscale 상태 인디케이터 ──
        header = customtkinter.CTkFrame(container, fg_color="transparent")
        header.pack(fill="x", pady=(0, t.SP[4]))
        customtkinter.CTkLabel(
            header, text=tr("설정", self._lang),
            font=t.FONT_HEADING,
            text_color=t.terminal_text,
            anchor="w",
        ).pack(side="left")

        # H3: 초기엔 "확인 중" — 조회가 끝나면 _poll_tailscale_result 가 갱신
        self._ts_badge = Badge(header, text=tr("Tailscale 확인 중…", self._lang), variant="muted")
        self._ts_badge.pack(side="right")

        # ── 섹션 1. 연결 (모드·호스트·포트·접속 허용·인증) ──
        self._sec_conn = SectionCard(container)
        self._sec_conn.pack(fill="x", pady=(0, t.SP[3]))
        self._build_section_connection(self._sec_conn, config)

        # ── 서버 모드 전용: 다른 PC 입력값 카드 ──
        self._pairing_card = SectionCard(container)
        self._build_server_pairing_card(self._pairing_card, config)

        # ── 섹션 2. 받기 (저장 경로·충돌·보관·자동 받기) ──
        self._sec_receive = SectionCard(container)
        self._sec_receive.pack(fill="x", pady=(0, t.SP[3]))
        self._build_section_receive(self._sec_receive, config)

        # ── 섹션 3. 일반 (기기 이름·언어·자동 실행·업데이트·오류 기록) ──
        self._sec_general = SectionCard(container)
        self._sec_general.pack(fill="x", pady=(0, t.SP[4]))
        self._build_section_general(self._sec_general, config)

        # 초기 모드 상태 반영 (표시값과 동일하게 번역된 라벨로 호출)
        self._on_mode_changed(
            tr(self._MODE_TO_KR.get(config.mode, "클라이언트"), self._lang)
        )

        # 함정 #10: CTkScrollableFrame 은 canvas 위에서만 기본으로 휠이 먹으므로
        # 자식 위젯 트리 전체에 재귀 바인딩 필요 (창이 작아져 스크롤이 실제로
        # 필요해졌을 때 휠로도 이동 가능하도록).
        enable_mousewheel_scroll(container)

        # H3: 위젯 구성이 끝난 뒤 폴링 시작 (백그라운드 스레드는 이미 위에서 시작됨)
        self.after(100, self._poll_tailscale_result)

    def _detect_tailscale_bg(self) -> None:
        """백그라운드 스레드 — Tk 위젯을 직접 건드리지 않고 결과만 저장."""
        self._tailscale_ip = _detect_tailscale_ip()
        self._tailscale_peers = _detect_tailscale_peers()
        self._tailscale_ip_ready = True

    def _poll_tailscale_result(self) -> None:
        """메인 스레드 폴링 — 백그라운드 조회가 끝나면 배지/버튼/카드를 갱신."""
        if not self.winfo_exists():
            return
        if not self._tailscale_ip_ready:
            self.after(150, self._poll_tailscale_result)
            return

        self._apply_tailscale_state()

    def _apply_tailscale_state(self) -> None:
        """조회된 Tailscale IP/피어 결과를 헤더 배지, 피어 버튼, 서버 카드에 반영."""
        ip = self._tailscale_ip
        # 리뷰 발견: Badge._VARIANTS(private) 를 직접 읽는 대신 공개 메서드 사용
        # — Badge 내부 색상표가 바뀌어도 이 호출부는 영향받지 않음.
        self._ts_badge.set_variant(
            "ok" if ip else "muted",
            text=f"● Tailscale {ip}" if ip else tr("Tailscale 미연결", self._lang),
        )
        # 피어 선택 버튼 — 서버 모드로 전환돼 disabled 상태면 그대로 둔다
        # (_on_mode_changed 의 disabled 색을 덮어쓰지 않기 위함)
        if self._peer_btn.cget("state") != "disabled":
            has_peers = bool(self._tailscale_peers)
            self._peer_btn.configure(
                fg_color=t.signal_ok if has_peers else t.relay_raised,
                hover_color=t.signal_ok_hi if has_peers else t.whisper_line_hi,
                text_color=t.tray_bg if has_peers else t.terminal_text,
            )
        self._refresh_pairing_card()
        if self._peer_picker_open:
            self._render_peer_list()

    # ─── 섹션 빌더 ──────────────────────────────────────────────────

    def _build_section_connection(self, parent, config):
        inner = self._section_inner(parent)
        conn_header = customtkinter.CTkFrame(inner, fg_color="transparent")
        conn_header.pack(fill="x", pady=(0, t.SP[3]))
        SectionHeader(conn_header, title=tr("연결", self._lang)).pack(side="left")
        self._auth_copy_feedback = customtkinter.CTkLabel(
            conn_header, text="", font=t.FONT_META, text_color=t.signal_ok,
        )
        self._auth_copy_feedback.pack(side="right")

        # 모드 — 표시값은 번역, 내부 로직은 _MODE_TO_KR/EN(한국어 키) 유지
        initial_mode = self._MODE_TO_KR.get(config.mode, "클라이언트")
        self._mode_var = customtkinter.StringVar(value=tr(initial_mode, self._lang))
        row_mode = FormRow(inner, tr("모드", self._lang), label_width=self._label_width)
        self._mode_seg = customtkinter.CTkSegmentedButton(
            row_mode, values=[tr("서버", self._lang), tr("클라이언트", self._lang)],
            variable=self._mode_var, command=self._on_mode_changed,
            height=30,
            selected_color=t.signal_ok,
            selected_hover_color=t.signal_ok_hi,
            unselected_color=t.relay_raised,
            unselected_hover_color=t.whisper_line_hi,
            text_color=t.terminal_text,
            text_color_disabled=t.spool_mute,
            font=(t.FAMILY, 12, "bold"),
        )
        self._mode_seg.pack(side="left", fill="x", expand=True)
        row_mode.pack(fill="x", pady=(0, t.SP[2]))

        # 호스트 (클라이언트 모드) — B3/A3: 자기 PC IP 자동 기입 제거, 피어 선택기 제공
        self._conn_inner = inner
        self._row_host = FormRow(inner, tr("호스트", self._lang), label_width=self._label_width)
        self._host_entry = self._make_entry(
            self._row_host,
            placeholder_text=tr("서버 PC 주소 (예: 100.64.0.1)", self._lang),
        )
        self._host_entry.pack(side="left", fill="x", expand=True, padx=(0, t.SP[1]))
        self._host_entry.insert(0, config.server_host)
        peer_btn_text = tr("피어 선택", self._lang)
        peer_btn_w = max(78, measure_text_width(self, (t.FAMILY, 11, "bold"), [peer_btn_text]) + 20)
        self._peer_btn = customtkinter.CTkButton(
            self._row_host, text=peer_btn_text, width=peer_btn_w, height=32,
            corner_radius=t.RADIUS["md"],
            fg_color=t.relay_raised,
            hover_color=t.whisper_line_hi,
            border_color=t.whisper_line_hi,
            border_width=1,
            text_color=t.terminal_text,
            text_color_disabled=t.spool_mute,
            font=(t.FAMILY, 11, "bold"),
            command=self._toggle_peer_picker,
        )
        self._peer_btn.pack(side="left")
        self._row_host.pack(fill="x", pady=(0, t.SP[2]))

        # 인라인 피어 선택 패널 ("피어 선택" 클릭 시 _row_host 바로 아래에 표시)
        self._peer_panel = customtkinter.CTkFrame(
            inner, fg_color=t.tray_bg, corner_radius=t.RADIUS["md"],
            border_color=t.whisper_line, border_width=1,
        )

        # 포트 — 조용히 키 입력을 막는 validate="key" 대신 인라인 검증으로 오류 표시
        self._row_port = FormRow(inner, tr("포트", self._lang), label_width=self._label_width)
        self._port_entry = self._make_entry(self._row_port)
        self._port_entry.pack(side="left", fill="x", expand=True)
        self._port_entry.insert(0, str(config.port))
        self._port_entry.bind("<KeyRelease>", self._on_port_changed, add="+")
        self._port_entry.bind("<FocusOut>", self._on_port_changed, add="+")
        self._row_port.pack(fill="x", pady=(0, t.SP[2]))

        self._port_error_label = customtkinter.CTkLabel(
            inner, text="", font=t.FONT_META, text_color=t.signal_fail,
            anchor="w",
            wraplength=max(220, self._CAPTION_WRAP - self._label_width - t.SP[3]),
            justify="left",
        )

        # v2.2 R2: 서버 접속 허용 범위 (서버 모드 전용 — 클라이언트 모드에서는 완전히 숨김)
        # "" → Tailscale 자동 (미감지 시 0.0.0.0 fallback) / "0.0.0.0" → 모든 인터페이스
        initial_bind = self._BIND_TO_KR.get(config.bind_address, "Tailscale 자동")
        self._bind_var = customtkinter.StringVar(value=tr(initial_bind, self._lang))
        self._row_bind = FormRow(inner, tr("접속 허용 범위", self._lang), label_width=self._label_width)
        self._bind_seg = customtkinter.CTkSegmentedButton(
            self._row_bind, values=[tr("Tailscale 자동", self._lang), tr("모든 인터페이스", self._lang)],
            variable=self._bind_var,
            height=30,
            selected_color=t.signal_ok,
            selected_hover_color=t.signal_ok_hi,
            unselected_color=t.relay_raised,
            unselected_hover_color=t.whisper_line_hi,
            text_color=t.terminal_text,
            text_color_disabled=t.spool_mute,
            font=(t.FAMILY, 11, "bold"),
            command=self._update_bind_warning,
        )
        self._bind_seg.pack(side="left", fill="x", expand=True)

        # M1: "모든 인터페이스" 선택 시 평문 프로토콜 스니핑 위험을 opt-in
        # 시점에 바로 보여준다 (로그만으로는 사용자가 결정 전에 못 봄).
        self._bind_warning = customtkinter.CTkLabel(
            inner, text=tr("⚠ 프로토콜은 평문 — 같은 물리 LAN 의 제3자가 스니핑 가능", self._lang),
            font=t.FONT_META, text_color=t.signal_wait, anchor="w",
            wraplength=self._CAPTION_WRAP, justify="left",
        )

        # 인증 키 + 눈 아이콘 버튼 + 복사 버튼
        self._row_key = FormRow(inner, tr("인증 키", self._lang), label_width=self._label_width)
        self._auth_entry = self._make_entry(self._row_key, font=t.FONT_MONO)
        self._auth_entry.pack(side="left", fill="x", expand=True, padx=(0, t.SP[1]))
        self._auth_entry.insert(0, config.auth_key)
        self._auth_entry.configure(show="•")
        self._auth_entry.bind("<KeyRelease>", lambda _e=None: self._refresh_pairing_card(), add="+")
        self._auth_entry.bind("<FocusOut>", lambda _e=None: self._refresh_pairing_card(), add="+")
        self._pin_visible = False
        self._eye_btn = IconButton(
            self._row_key, icon_name="eye",
            command=self._toggle_pin_visibility,
            tooltip=tr("인증 키 표시/숨기기", self._lang),
        )
        self._eye_btn.pack(side="left", padx=(0, t.SP[1]))
        self._copy_key_btn = IconButton(
            self._row_key, icon_name="copy",
            command=self._copy_auth_key,
            tooltip=tr("인증 키 복사", self._lang),
        )
        self._copy_key_btn.pack(side="left")
        self._row_key.pack(fill="x", pady=(0, t.SP[2]))

        # M4: 과거 라벨 "Tailscale 자동 인증"은 이 설정이 실제로는 인증을
        # 우회/완화하지 않는데도(HMAC 은 항상 필수) 그렇게 암시해 혼동을 줬다.
        # 실제 효과는 접속 peer 가 Tailscale IP 대역이면 로그 한 줄을 남기는
        # 것뿐 — 라벨/캡션으로 정확히 표기.
        self._trust_var = customtkinter.BooleanVar(value=config.tailscale_trust)
        trust_row = customtkinter.CTkFrame(inner, fg_color="transparent")
        icon_lbl = load_icon("shield-check", size=16, color="dim")
        if icon_lbl is not None:
            customtkinter.CTkLabel(trust_row, text="", image=icon_lbl).pack(side="left", padx=(0, t.SP[2] - 2))
        customtkinter.CTkSwitch(
            trust_row,
            text=tr("Tailscale 피어 로그 표시", self._lang),
            variable=self._trust_var, onvalue=True, offvalue=False,
            text_color=t.terminal_text,
            font=t.FONT_BODY,
            progress_color=t.signal_ok,
            button_color=t.terminal_text,
            button_hover_color=t.ZINC[50],
            fg_color=t.relay_raised,
        ).pack(side="left", fill="x", expand=True)
        trust_row.pack(fill="x")
        customtkinter.CTkLabel(
            inner, text=tr("인증에는 영향 없음 — HMAC 은 항상 필수", self._lang),
            font=t.FONT_META, text_color=t.spool_dim, anchor="w",
            wraplength=self._CAPTION_WRAP, justify="left",
        ).pack(fill="x")

    def _build_server_pairing_card(self, parent, config) -> None:
        """서버 모드 전용 — 다른 PC(클라이언트)에 입력해야 할 값을 한눈에 보고 복사."""
        inner = self._section_inner(parent)

        header = customtkinter.CTkFrame(inner, fg_color="transparent")
        header.pack(fill="x", pady=(0, t.SP[1]))
        SectionHeader(header, title=tr("다른 PC 입력값", self._lang)).pack(side="left")

        self._pairing_copy_feedback = customtkinter.CTkLabel(
            header, text="", font=t.FONT_META, text_color=t.signal_ok,
        )
        self._pairing_copy_feedback.pack(side="right", padx=(t.SP[2], 0))

        self._copy_all_btn = SecondaryButton(
            header, text=tr("전체 복사", self._lang),
            command=self._copy_all_pairing_info,
            width=84,
        )
        self._copy_all_btn.pack(side="right")

        customtkinter.CTkLabel(
            inner,
            text=tr("다른 PC를 클라이언트 모드로 설정할 때 아래 값을 입력하세요", self._lang),
            font=t.FONT_META, text_color=t.spool_dim, anchor="w",
            wraplength=self._CAPTION_WRAP, justify="left",
        ).pack(fill="x", pady=(0, t.SP[2]))

        # 호스트 (이 서버 PC의 Tailscale IP)
        row_srv_ip = FormRow(inner, tr("호스트", self._lang), label_width=self._label_width)
        self._srv_ip_label = customtkinter.CTkLabel(
            row_srv_ip, text=tr("Tailscale 확인 중…", self._lang),
            font=t.FONT_MONO, text_color=t.spool_dim, anchor="w",
        )
        self._srv_ip_label.pack(side="left", fill="x", expand=True, padx=(0, t.SP[1]))
        self._srv_ip_copy_btn = IconButton(
            row_srv_ip, icon_name="copy",
            command=self._copy_server_ip,
            tooltip=tr("호스트 주소 복사", self._lang),
        )
        self._srv_ip_copy_btn.pack(side="left")
        row_srv_ip.pack(fill="x", pady=(0, t.SP[1]))

        # 포트
        row_srv_port = FormRow(inner, tr("포트", self._lang), label_width=self._label_width)
        self._srv_port_label = customtkinter.CTkLabel(
            row_srv_port, text=str(config.port),
            font=t.FONT_MONO, text_color=t.terminal_text, anchor="w",
        )
        self._srv_port_label.pack(side="left", fill="x", expand=True, padx=(0, t.SP[1]))
        self._srv_port_copy_btn = IconButton(
            row_srv_port, icon_name="copy",
            command=self._copy_server_port,
            tooltip=tr("포트 복사", self._lang),
        )
        self._srv_port_copy_btn.pack(side="left")
        row_srv_port.pack(fill="x", pady=(0, t.SP[1]))

        # 인증 키
        row_srv_key = FormRow(inner, tr("인증 키", self._lang), label_width=self._label_width)
        self._srv_key_label = customtkinter.CTkLabel(
            row_srv_key, text=config.auth_key,
            font=t.FONT_MONO, text_color=t.terminal_text, anchor="w",
            wraplength=230, justify="left",
        )
        self._srv_key_label.pack(side="left", fill="x", expand=True, padx=(0, t.SP[1]))
        self._srv_key_copy_btn = IconButton(
            row_srv_key, icon_name="copy",
            command=self._copy_auth_key_from_card,
            tooltip=tr("인증 키 복사", self._lang),
        )
        self._srv_key_copy_btn.pack(side="left")
        row_srv_key.pack(fill="x")

    def _build_section_receive(self, parent, config):
        inner = self._section_inner(parent)
        SectionHeader(inner, title=tr("받기", self._lang)).pack(fill="x", pady=(0, t.SP[3]))

        # 저장 경로 + 폴더 아이콘 버튼
        row_path = FormRow(inner, tr("저장 경로", self._lang), label_width=self._label_width)
        self._path_entry = self._make_entry(row_path)
        self._path_entry.pack(side="left", fill="x", expand=True, padx=(0, t.SP[1]))
        self._path_entry.insert(0, config.download_path)
        IconButton(
            row_path, icon_name="folder-open",
            command=self._browse_directory,
            tooltip=tr("폴더 선택", self._lang),
        ).pack(side="left")
        row_path.pack(fill="x", pady=(0, t.SP[2]))

        # v2.3 audit #10: 충돌 처리 정책 — 동일 파일명 재수신 시 동작.
        # SHA-256 dedup 이 우선 적용되어 같은 파일은 정책 무관 자동 skip.
        initial_policy = self._POLICY_TO_KR.get(config.file_conflict_policy, "번호 추가")
        self._policy_var = customtkinter.StringVar(value=tr(initial_policy, self._lang))
        row_policy = FormRow(inner, tr("충돌 처리", self._lang), label_width=self._label_width)
        self._policy_seg = customtkinter.CTkSegmentedButton(
            row_policy,
            values=[tr(p, self._lang) for p in self._POLICY_ORDER],
            variable=self._policy_var,
            height=30,
            selected_color=t.signal_ok,
            selected_hover_color=t.signal_ok_hi,
            unselected_color=t.relay_raised,
            unselected_hover_color=t.whisper_line_hi,
            text_color=t.terminal_text,
            text_color_disabled=t.spool_mute,
            font=(t.FAMILY, 11, "bold"),
        )
        self._policy_seg.pack(side="left", fill="x", expand=True)
        row_policy.pack(fill="x", pady=(0, t.SP[2]))

        # v2.3 audit P2: 임시 파일 보관 시간(staging TTL) + 즉시 정리 버튼 + 인라인 검증.
        self._row_ttl = FormRow(inner, tr("임시 파일 보관", self._lang), label_width=self._label_width)
        self._ttl_entry = self._make_entry(self._row_ttl, font=t.FONT_MONO)
        self._ttl_entry.configure(width=70)
        self._ttl_entry.pack(side="left", padx=(0, t.SP[1]))
        self._ttl_entry.insert(0, str(config.staging_ttl_hours))
        self._ttl_entry.bind("<KeyRelease>", self._on_ttl_changed, add="+")
        self._ttl_entry.bind("<FocusOut>", self._on_ttl_changed, add="+")
        customtkinter.CTkLabel(
            self._row_ttl, text=tr("시간", self._lang),
            font=t.FONT_LABEL,
            text_color=t.spool_label,
        ).pack(side="left", padx=(0, t.SP[2]))
        clean_text = tr("지금 정리", self._lang)
        clean_btn_w = max(84, measure_text_width(self, (t.FAMILY, 12, "normal"), [clean_text]) + 24)
        SecondaryButton(
            self._row_ttl, text=clean_text, width=clean_btn_w,
            command=self._cleanup_staging_now,
        ).pack(side="right")
        self._row_ttl.pack(fill="x", pady=(0, t.SP[2]))

        self._ttl_error_label = customtkinter.CTkLabel(
            inner, text="", font=t.FONT_META, text_color=t.signal_fail,
            anchor="w",
            wraplength=max(220, self._CAPTION_WRAP - self._label_width - t.SP[3]),
            justify="left",
        )

        # 2026-07-12 mac-studio 오딧 #3: lazy_paste 스위치.
        # ON=붙여넣기 시 자동 받기, OFF(기본값)=전송창 [받기] 버튼으로만 수신 — 함정 #28 참조.
        self._lazy_paste_var = customtkinter.BooleanVar(value=config.lazy_paste)
        lazy_row = customtkinter.CTkFrame(inner, fg_color="transparent")
        lazy_icon = load_icon("inbox", size=16, color="dim")
        if lazy_icon is not None:
            customtkinter.CTkLabel(lazy_row, text="", image=lazy_icon).pack(side="left", padx=(0, t.SP[2] - 2))
        customtkinter.CTkSwitch(
            lazy_row, text=tr("붙여넣기 시 자동 받기", self._lang),
            variable=self._lazy_paste_var, onvalue=True, offvalue=False,
            text_color=t.terminal_text,
            font=t.FONT_BODY,
            progress_color=t.signal_ok,
            button_color=t.terminal_text,
            button_hover_color=t.ZINC[50],
            fg_color=t.relay_raised,
        ).pack(side="left", fill="x", expand=True)
        lazy_row.pack(fill="x")
        is_darwin = platform.system() == "Darwin"
        is_wayland = (not is_darwin) and (detect_backend() == BACKEND_WAYLAND)

        customtkinter.CTkLabel(
            inner, text=tr("켜면 붙여넣기 시 자동 수신, 끄면 전송창 [받기] 버튼으로만 수신", self._lang),
            font=t.FONT_META, text_color=t.spool_dim, anchor="w",
            wraplength=self._CAPTION_WRAP, justify="left",
        ).pack(fill="x", pady=(0, t.SP[2]) if (is_darwin or is_wayland) else (0, 0))

        if is_darwin:
            # 2026-07-12 함정 #40: macOS 는 진짜 paste 와 Finder 자동 peek 을 구분할
            # 공개 API가 없어 이 스위치를 켜면 다른 기기에서 복사만 해도 자동 수신된다.
            customtkinter.CTkLabel(
                inner, text=tr(
                    "macOS 주의: 다른 기기가 복사만 해도(Mac에서 붙여넣지 않아도) "
                    "아래 크기 미만 파일은 자동 수신됩니다 — macOS API 제약(플랫폼 한계)",
                    self._lang,
                ),
                font=t.FONT_META, text_color=t.signal_wait, anchor="w",
                wraplength=self._CAPTION_WRAP, justify="left",
            ).pack(fill="x", pady=(0, t.SP[2]))

            # 2026-07-12 mac-studio 실사용 피드백: 사용자가 자동 받기 크기 제한을 정함(기본 100MB).
            self._row_lazy_threshold = FormRow(
                inner, tr("자동 받기 크기 제한", self._lang), label_width=self._label_width,
            )
            self._lazy_threshold_entry = self._make_entry(self._row_lazy_threshold, font=t.FONT_MONO)
            self._lazy_threshold_entry.configure(width=70)
            self._lazy_threshold_entry.pack(side="left", padx=(0, t.SP[1]))
            self._lazy_threshold_entry.insert(0, str(config.lazy_size_threshold_mb))
            self._lazy_threshold_entry.bind(
                "<KeyRelease>", lambda _e=None: self._validate_threshold_field(), add="+",
            )
            self._lazy_threshold_entry.bind(
                "<FocusOut>", lambda _e=None: self._validate_threshold_field(), add="+",
            )
            customtkinter.CTkLabel(
                self._row_lazy_threshold, text=tr("MB 이상은 [받기]로 전환", self._lang),
                font=t.FONT_LABEL, text_color=t.spool_label,
            ).pack(side="left", padx=(0, t.SP[3]))
            self._row_lazy_threshold.pack(fill="x")

            self._lazy_threshold_error_label = customtkinter.CTkLabel(
                inner, text="", font=t.FONT_META, text_color=t.signal_fail,
                anchor="w",
                wraplength=max(220, self._CAPTION_WRAP - self._label_width - t.SP[3]),
                justify="left",
            )
        elif is_wayland:
            # 2026-12-03: Wayland 컴포지터는 대용량 lazy 파이프 전송 중 타임아웃(EPIPE)이
            # 발생할 수 있어 5 MiB 초과 파일·이미지는 자동으로 명시 [받기] 모드로 전환된다.
            self._wayland_lazy_notice_label = customtkinter.CTkLabel(
                inner, text=tr(
                    "Wayland 안내: 5 MiB를 초과하는 파일·이미지는 파이프 타임아웃 방지를 위해 "
                    "자동으로 [받기] 모드로 전환됩니다",
                    self._lang,
                ),
                font=t.FONT_META, text_color=t.signal_wait, anchor="w",
                wraplength=self._CAPTION_WRAP, justify="left",
            )
            self._wayland_lazy_notice_label.pack(fill="x", pady=(0, 0))

    def _build_section_general(self, parent, config):
        from core.autostart import (
            is_enabled as _autostart_is_enabled,
            is_supported as _autostart_is_supported,
        )
        inner = self._section_inner(parent)
        SectionHeader(inner, title=tr("일반", self._lang)).pack(fill="x", pady=(0, t.SP[3]))

        # 기기 이름
        row_name = FormRow(inner, tr("기기 이름", self._lang), label_width=self._label_width)
        self._name_entry = self._make_entry(row_name)
        self._name_entry.pack(side="left", fill="x", expand=True)
        self._name_entry.insert(0, config.device_name)
        row_name.pack(fill="x", pady=(0, t.SP[2]))

        # 언어 선택 — 재시작 시 전 창/트레이/알림에 적용. 언어명(autonym)은
        # 현재 언어와 무관하게 항상 그대로 표기하므로 tr() 로 감싸지 않는다.
        row_lang = FormRow(inner, tr("언어", self._lang), label_width=self._label_width)
        self._lang_var = customtkinter.StringVar(
            value="English" if self._lang == "en" else "한국어"
        )
        customtkinter.CTkOptionMenu(
            row_lang, values=["한국어", "English"], variable=self._lang_var,
            height=30,
            corner_radius=t.RADIUS["md"],
            fg_color=t.relay_raised,
            button_color=t.relay_raised,
            button_hover_color=t.whisper_line_hi,
            text_color=t.terminal_text,
            font=(t.FAMILY, 12, "bold"),
        ).pack(side="left", fill="x", expand=True)
        row_lang.pack(fill="x")
        customtkinter.CTkLabel(
            inner, text=tr("재시작 후 적용됩니다", self._lang),
            font=t.FONT_META, text_color=t.spool_dim, anchor="w",
            wraplength=self._CAPTION_WRAP, justify="left",
        ).pack(fill="x", pady=(t.SP[1], t.SP[2]))

        # OS 시작 시 자동 실행
        self._autostart_var = customtkinter.BooleanVar(
            value=_autostart_is_enabled() if _autostart_is_supported() else False,
        )
        row = customtkinter.CTkFrame(inner, fg_color="transparent")
        img = load_icon("power", size=16, color="dim")
        if img is not None:
            customtkinter.CTkLabel(row, text="", image=img).pack(side="left", padx=(0, t.SP[2] - 2))
        sw = customtkinter.CTkSwitch(
            row, text=tr("OS 시작 시 자동 실행", self._lang),
            variable=self._autostart_var, onvalue=True, offvalue=False,
            text_color=t.terminal_text,
            font=t.FONT_BODY,
            progress_color=t.signal_ok,
            fg_color=t.relay_raised,
        )
        sw.pack(side="left", fill="x", expand=True)
        if not _autostart_is_supported():
            sw.configure(state="disabled")
        row.pack(fill="x")

        # 2026-09-29 자동 업데이트: 새 버전 자동 확인(시작 30초 후 + 24시간마다).
        # 꺼도 트레이 «업데이트 확인» 으로 수동 확인·설치는 된다.
        self._auto_update_var = customtkinter.BooleanVar(value=self._config.auto_update_check)
        row_upd = customtkinter.CTkFrame(inner, fg_color="transparent")
        upd_img = load_icon("arrow-down", size=16, color="dim")
        if upd_img is not None:
            customtkinter.CTkLabel(row_upd, text="", image=upd_img).pack(side="left", padx=(0, t.SP[2] - 2))
        customtkinter.CTkSwitch(
            row_upd, text=tr("업데이트 자동 확인", self._lang),
            variable=self._auto_update_var, onvalue=True, offvalue=False,
            text_color=t.terminal_text,
            font=t.FONT_BODY,
            progress_color=t.signal_ok,
            fg_color=t.relay_raised,
        ).pack(side="left", fill="x", expand=True)
        row_upd.pack(fill="x", pady=(t.SP[2], 0))

        # 2026-11-27 에러 로그(d1): 오류 사건 자동 수집 — 기본 꺼짐(옵트인). 보내는 PC·서버 PC
        # 양쪽 다 켜야 모인다. 앱 연결 밖(인터넷·개발자)으로는 안 나간다.
        self._collect_logs_var = customtkinter.BooleanVar(value=self._config.collect_error_logs)
        row_col = customtkinter.CTkFrame(inner, fg_color="transparent")
        col_img = load_icon("file-text", size=16, color="dim")
        if col_img is not None:
            customtkinter.CTkLabel(row_col, text="", image=col_img).pack(side="left", padx=(0, t.SP[2] - 2))
        customtkinter.CTkSwitch(
            row_col, text=tr("내 기기들의 오류 기록을 서버 PC 에 모으기", self._lang),
            variable=self._collect_logs_var, onvalue=True, offvalue=False,
            text_color=t.terminal_text,
            font=t.FONT_BODY,
            progress_color=t.signal_ok,
            fg_color=t.relay_raised,
        ).pack(side="left", fill="x", expand=True)
        row_col.pack(fill="x", pady=(t.SP[2], 0))

    # ─── 헬퍼 ──────────────────────────────────────────────────

    def _cleanup_staging_now(self) -> None:
        """v2.3 audit P2: "지금 정리" 버튼 콜백.

        settings 창은 별도 프로세스이므로 main 프로세스 상태와 무관하게 직접
        cleanup_staging_dir 호출. 입력값이 유효하지 않으면 인라인 오류를 띄우고 중단한다.
        """
        ttl = self._validate_ttl_field()
        if ttl is None:
            self._ttl_entry.focus_set()
            return
        from tkinter import messagebox
        try:
            from core.file_transfer import cleanup_staging_dir, format_size
            import tempfile
            from pathlib import Path
            staging = Path(tempfile.gettempdir()) / "ic_clipboard"
            deleted, freed = cleanup_staging_dir(staging, ttl)
            if deleted == 0:
                messagebox.showinfo(
                    tr("임시 파일 정리", self._lang),
                    tr("정리할 항목이 없습니다.", self._lang),
                )
            else:
                messagebox.showinfo(
                    tr("임시 파일 정리", self._lang),
                    tr("{deleted}개 항목 삭제\n{size} 회수", self._lang).format(
                        deleted=deleted, size=format_size(freed),
                    ),
                )
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning(f"cleanup 실패: {e}")
            messagebox.showerror(
                tr("임시 파일 정리", self._lang),
                tr("정리 실패: {e}", self._lang).format(e=e),
            )

    def _section_inner(self, card):
        """SectionCard 내부에 여백 있는 프레임을 만들고 반환."""
        inner = customtkinter.CTkFrame(card, fg_color="transparent")
        inner.pack(fill="both", expand=True,
                   padx=t.CARD["padding"][0], pady=t.CARD["padding"][1])
        return inner

    def _make_entry(self, parent, font=None, **kwargs):
        entry = customtkinter.CTkEntry(
            parent,
            height=t.INPUT["height"],
            corner_radius=t.INPUT["radius"],
            fg_color=t.INPUT["fg_color"],
            border_color=t.INPUT["border_color"],
            border_width=t.INPUT["border_width"],
            text_color=t.INPUT["text_color"],
            placeholder_text_color=t.INPUT["placeholder_color"],
            font=font or t.FONT_BODY,
            **kwargs,
        )
        # High #3 (2026-07-10 감사): border_color_focus 토큰이 정의만 되고
        # 미배선이라 Tab 이동 시 포커스 위치가 안 보였다 — 여기서 실제 배선.
        bind_focus_ring(entry, t.INPUT["border_color"], t.INPUT["border_color_focus"])
        return entry

    # ─── 동작 ──────────────────────────────────────────────────

    def _on_mode_changed(self, selected: str) -> None:
        # selected 는 번역된 표시 라벨 — 번역된 "서버" 와 비교
        if selected == tr("서버", self._lang):
            self._host_entry.configure(state="disabled", fg_color=t.tray_bg)
            self._peer_btn.configure(
                state="disabled", fg_color=t.tray_bg, text_color=t.spool_mute,
            )
            self._hide_peer_picker()
            # v2.2 R2: 서버 모드일 때만 접속 허용 범위 행 + 경고 + 다른 PC 입력값 카드 표시
            self._bind_seg.configure(state="normal")
            if self._row_bind.winfo_manager() != "pack":
                self._row_bind.pack(fill="x", pady=(0, t.SP[2]), before=self._row_key)
            self._update_bind_warning(self._bind_var.get())
            self._refresh_pairing_card()
            self._pairing_card.pack(fill="x", pady=(0, t.SP[3]), after=self._sec_conn)
        else:
            self._host_entry.configure(state="normal", fg_color=t.INPUT["fg_color"])
            has_peers = bool(self._tailscale_peers)
            self._peer_btn.configure(
                state="normal",
                fg_color=t.signal_ok if has_peers else t.relay_raised,
                hover_color=t.signal_ok_hi if has_peers else t.whisper_line_hi,
                text_color=t.tray_bg if has_peers else t.terminal_text,
            )
            # 클라이언트 모드: 서버 전용 접속 허용 범위 행·경고 + 입력값 카드 완전 숨김
            self._bind_warning.pack_forget()
            self._row_bind.pack_forget()
            self._pairing_card.pack_forget()

    def _update_bind_warning(self, selected: str) -> None:
        """M1: 서버 모드에서 "모든 인터페이스" 선택 시에만 평문 프로토콜 경고 캡션 표시."""
        is_server = self._mode_var.get() == tr("서버", self._lang)
        if is_server and selected == tr("모든 인터페이스", self._lang):
            self._row_bind.pack_configure(pady=(0, t.SP[1]))
            self._bind_warning.pack(fill="x", pady=(0, t.SP[2]), after=self._row_bind)
        else:
            self._bind_warning.pack_forget()
            if self._row_bind.winfo_manager() == "pack":
                self._row_bind.pack_configure(pady=(0, t.SP[2]))

    def _toggle_peer_picker(self) -> None:
        """피어 선택 패널을 열거나 닫는다. 열 때 백그라운드에서 피어 목록을 새로 고친다."""
        if self._peer_btn.cget("state") == "disabled":
            return
        if self._peer_picker_open:
            self._hide_peer_picker()
        else:
            self._open_peer_picker()

    def _open_peer_picker(self) -> None:
        self._peer_picker_open = True
        self._peer_panel.pack(fill="x", pady=(0, t.SP[2]), after=self._row_host)
        if self._tailscale_ip_ready:
            self._render_peer_list()
        else:
            self._render_peer_loading()
        self._refresh_peers_async()

    def _hide_peer_picker(self) -> None:
        self._peer_picker_open = False
        self._peer_panel.pack_forget()

    def _refresh_peers_async(self) -> None:
        """H3: Tailscale CLI 조회는 최대 수 초 걸릴 수 있어 백그라운드 스레드 + 폴링으로 처리."""
        self._peers_refresh_seq += 1
        seq = self._peers_refresh_seq
        threading.Thread(
            target=self._refresh_peers_bg, args=(seq,), daemon=True,
        ).start()
        self.after(100, lambda s=seq: self._poll_peers_refresh(s))

    def _refresh_peers_bg(self, seq: int) -> None:
        ip = _detect_tailscale_ip()
        peers = _detect_tailscale_peers()
        self._peers_refresh_result = (seq, ip, peers)

    def _poll_peers_refresh(self, seq: int) -> None:
        if not self.winfo_exists() or seq != self._peers_refresh_seq:
            return
        res = self._peers_refresh_result
        if res is None or res[0] != seq:
            self.after(100, lambda s=seq: self._poll_peers_refresh(s))
            return
        _, ip, peers = res
        self._tailscale_ip = ip
        self._tailscale_peers = peers
        self._tailscale_ip_ready = True
        self._apply_tailscale_state()

    def _clear_peer_panel(self) -> None:
        for child in self._peer_panel.winfo_children():
            child.destroy()
        self._peer_buttons = []

    def _render_peer_loading(self) -> None:
        self._clear_peer_panel()
        box = customtkinter.CTkFrame(self._peer_panel, fg_color="transparent")
        box.pack(fill="x", padx=t.SP[2], pady=t.SP[2])
        customtkinter.CTkLabel(
            box, text=tr("Tailscale 피어 조회 중…", self._lang),
            font=t.FONT_META, text_color=t.spool_dim, anchor="w",
        ).pack(fill="x")

    def _render_peer_list(self) -> None:
        self._clear_peer_panel()
        box = customtkinter.CTkFrame(self._peer_panel, fg_color="transparent")
        box.pack(fill="x", padx=t.SP[2], pady=t.SP[2])

        top = customtkinter.CTkFrame(box, fg_color="transparent")
        top.pack(fill="x", pady=(0, t.SP[1]))
        customtkinter.CTkLabel(
            top, text=tr("같은 Tailscale 계정의 PC 선택", self._lang),
            font=t.FONT_META, text_color=t.spool_label, anchor="w",
        ).pack(side="left")
        customtkinter.CTkButton(
            top, text=tr("닫기", self._lang),
            width=48, height=22,
            corner_radius=t.BTN["ghost"]["radius"],
            fg_color=t.BTN["ghost"]["fg_color"],
            hover_color=t.BTN["ghost"]["hover_color"],
            text_color=t.BTN["ghost"]["text_color"],
            font=t.FONT_META,
            command=self._hide_peer_picker,
        ).pack(side="right")

        if not self._tailscale_peers:
            msg = (
                tr(
                    "연결 가능한 다른 Tailscale 피어가 없습니다. 서버 PC에서 Tailscale이 실행 중인지 확인하세요.",
                    self._lang,
                )
                if self._tailscale_ip
                else tr(
                    "Tailscale에 연결되어 있지 않습니다. Tailscale을 켜거나 서버 IP를 직접 입력하세요.",
                    self._lang,
                )
            )
            customtkinter.CTkLabel(
                box, text=msg,
                font=t.FONT_META,
                text_color=t.spool_dim if self._tailscale_ip else t.signal_wait,
                anchor="w", wraplength=self._CAPTION_WRAP - t.SP[4], justify="left",
            ).pack(fill="x", pady=(t.SP[1], 0))
            return

        for peer in self._tailscale_peers:
            online = bool(peer.get("online", False))
            name = peer.get("name", "")
            ip = peer.get("ip", "")
            if online:
                label_text = f"●  {name}  ·  {ip}"
            else:
                label_text = f"○  {name}  ·  {ip} ({tr('오프라인', self._lang)})"
            btn = customtkinter.CTkButton(
                box,
                text=label_text,
                height=28,
                corner_radius=t.RADIUS["sm"],
                fg_color="transparent",
                hover_color=t.hover_surface,
                text_color=t.terminal_text if online else t.spool_dim,
                font=t.FONT_BODY if online else t.FONT_META,
                anchor="w",
                command=lambda p=peer: self._select_peer(p),
            )
            btn.pack(fill="x", pady=1)
            self._peer_buttons.append(btn)

        enable_mousewheel_scroll(self._container)

    def _select_peer(self, peer: dict) -> None:
        """선택한 피어의 Tailscale IP를 호스트 입력칸에 채우고 패널을 닫는다."""
        ip = (peer.get("ip") or "").strip()
        if not ip:
            return
        if self._host_entry.cget("state") != "disabled":
            self._host_entry.delete(0, "end")
            self._host_entry.insert(0, ip)
        self._hide_peer_picker()

    def _refresh_pairing_card(self) -> None:
        """서버 모드 「다른 PC 입력값」 카드 표시 값을 최신 상태와 맞춘다."""
        if not hasattr(self, "_srv_ip_label"):
            return
        if not self._tailscale_ip_ready:
            self._srv_ip_label.configure(
                text=tr("Tailscale 확인 중…", self._lang), text_color=t.spool_dim,
            )
            self._srv_ip_copy_btn.configure(state="disabled")
        elif self._tailscale_ip:
            self._srv_ip_label.configure(
                text=self._tailscale_ip, text_color=t.signal_ok,
            )
            self._srv_ip_copy_btn.configure(state="normal")
        else:
            self._srv_ip_label.configure(
                text=tr("Tailscale 미연결", self._lang), text_color=t.signal_wait,
            )
            self._srv_ip_copy_btn.configure(state="disabled")

        valid_port = self._parse_int_in_range(self._port_entry.get(), 1, 65535)
        self._srv_port_label.configure(text=str(valid_port) if valid_port is not None else "-")
        self._srv_port_copy_btn.configure(state="normal" if valid_port is not None else "disabled")

        key_val = self._auth_entry.get()
        self._srv_key_label.configure(text=key_val if key_val else "-")
        self._srv_key_copy_btn.configure(state="normal" if key_val else "disabled")

    def _copy_to_clipboard(self, text: str) -> bool:
        """텍스트를 OS 클립보드에 복사한다."""
        if not text:
            return False
        try:
            self.clipboard_clear()
            self.clipboard_append(text)
            self.update_idletasks()
            return True
        except Exception:
            return False

    def _show_copy_feedback(
        self,
        btn=None,
        feedback_label=None,
        token_key: str = "auth",
        feedback_key: Optional[str] = None,
    ) -> None:
        """복사 완료 시각 피드백(아이콘 전환 + '복사됨' 안내)을 잠깐 표시한 뒤 복원."""
        if btn is not None:
            prev_id = self._copy_after_ids.pop(token_key, None)
            if prev_id is not None:
                try:
                    self.after_cancel(prev_id)
                except Exception:
                    pass
            btn.configure(
                image=load_icon("circle-check", size=20, color="accent"),
                fg_color=t.badge_bg_ok,
            )

            def _reset_btn(b=btn, k=token_key):
                if not self.winfo_exists():
                    return
                b.configure(
                    image=load_icon("copy", size=20, color="text"),
                    fg_color=t.BTN["icon"]["fg_color"],
                )
                self._copy_after_ids.pop(k, None)

            self._copy_after_ids[token_key] = self.after(1500, _reset_btn)

        if feedback_label is not None:
            fkey = feedback_key or f"{token_key}_label"
            prev_fid = self._copy_after_ids.pop(fkey, None)
            if prev_fid is not None:
                try:
                    self.after_cancel(prev_fid)
                except Exception:
                    pass
            feedback_label.configure(text=tr("복사됨", self._lang))

            def _reset_label(lbl=feedback_label, k=fkey):
                if not self.winfo_exists():
                    return
                lbl.configure(text="")
                self._copy_after_ids.pop(k, None)

            self._copy_after_ids[fkey] = self.after(1500, _reset_label)

    def _copy_auth_key(self) -> None:
        if self._copy_to_clipboard(self._auth_entry.get()):
            self._show_copy_feedback(
                btn=self._copy_key_btn,
                feedback_label=self._auth_copy_feedback,
                token_key="auth",
            )

    def _copy_server_ip(self) -> None:
        if self._tailscale_ip and self._copy_to_clipboard(self._tailscale_ip):
            self._show_copy_feedback(
                btn=self._srv_ip_copy_btn,
                feedback_label=self._pairing_copy_feedback,
                token_key="card_ip",
                feedback_key="card_feedback",
            )

    def _copy_server_port(self) -> None:
        port_val = self._port_entry.get().strip() or str(self._config.port)
        if self._copy_to_clipboard(port_val):
            self._show_copy_feedback(
                btn=self._srv_port_copy_btn,
                feedback_label=self._pairing_copy_feedback,
                token_key="card_port",
                feedback_key="card_feedback",
            )

    def _copy_auth_key_from_card(self) -> None:
        if self._copy_to_clipboard(self._auth_entry.get()):
            self._show_copy_feedback(
                btn=self._srv_key_copy_btn,
                feedback_label=self._pairing_copy_feedback,
                token_key="card_key",
                feedback_key="card_feedback",
            )

    def _copy_all_pairing_info(self) -> None:
        ip_val = self._tailscale_ip or tr("Tailscale 미연결", self._lang)
        port_val = self._port_entry.get().strip() or str(self._config.port)
        key_val = self._auth_entry.get()
        summary = (
            f"{tr('호스트', self._lang)}: {ip_val}\n"
            f"{tr('포트', self._lang)}: {port_val}\n"
            f"{tr('인증 키', self._lang)}: {key_val}"
        )
        if self._copy_to_clipboard(summary):
            self._show_copy_feedback(
                btn=None,
                feedback_label=self._pairing_copy_feedback,
                token_key="card_all",
                feedback_key="card_feedback",
            )

    def _toggle_pin_visibility(self) -> None:
        self._pin_visible = not self._pin_visible
        if self._pin_visible:
            self._auth_entry.configure(show="")
            self._eye_btn.configure(image=load_icon("eye-off", size=20, color="text"))
        else:
            self._auth_entry.configure(show="•")
            self._eye_btn.configure(image=load_icon("eye", size=20, color="text"))

    def _browse_directory(self) -> None:
        self.withdraw()
        directory = _native_directory_dialog(
            initial_dir=self._path_entry.get(), lang=self._lang,
        )
        self.deiconify()
        self.attributes("-topmost", True)
        self.lift()
        self.focus_force()
        if directory:
            self._path_entry.delete(0, "end")
            self._path_entry.insert(0, directory)

    @staticmethod
    def _parse_int_in_range(raw: str, min_val: int, max_val: int):
        """ASCII 정수 문자열을 파싱하고 [min_val, max_val] 범위를 검사한다."""
        text = raw.strip()
        if not text or not text.isascii() or not text.isdigit():
            return None
        val = int(text)
        if not (min_val <= val <= max_val):
            return None
        return val

    def _set_field_error(
        self,
        entry,
        error_label,
        after_widget,
        row_widget,
        error_msg: str,
        restore_pady: int = 2,
    ) -> None:
        """입력 필드의 인라인 오류 라벨과 테두리 색을 갱신한다."""
        if error_msg:
            error_label.configure(text=error_msg)
            row_widget.pack_configure(pady=(0, t.SP[1]))
            if error_label.winfo_manager() != "pack":
                error_label.pack(
                    fill="x",
                    padx=(self._label_width + t.SP[3], 0),
                    pady=(0, t.SP[restore_pady]),
                    after=after_widget,
                )
            entry.configure(border_color=t.signal_fail)
        else:
            error_label.configure(text="")
            if error_label.winfo_manager() == "pack":
                error_label.pack_forget()
            row_widget.pack_configure(pady=(0, t.SP[restore_pady]))
            focused = False
            try:
                inner_entry = getattr(entry, "_entry", entry)
                focused = self.focus_get() in (entry, inner_entry)
            except Exception:
                focused = False
            entry.configure(
                border_color=t.INPUT["border_color_focus"] if focused else t.INPUT["border_color"]
            )

    def _validate_port_field(self):
        val = self._parse_int_in_range(self._port_entry.get(), 1, 65535)
        msg = "" if val is not None else tr("1~65535 사이의 정수를 입력하세요", self._lang)
        self._set_field_error(
            self._port_entry, self._port_error_label, self._row_port, self._row_port, msg,
        )
        return val

    def _validate_ttl_field(self):
        val = self._parse_int_in_range(self._ttl_entry.get(), 1, 720)
        msg = "" if val is not None else tr("1~720 사이의 정수를 입력하세요", self._lang)
        self._set_field_error(
            self._ttl_entry, self._ttl_error_label, self._row_ttl, self._row_ttl, msg,
        )
        return val

    def _validate_threshold_field(self):
        if not hasattr(self, "_lazy_threshold_entry"):
            return self._config.lazy_size_threshold_mb
        val = self._parse_int_in_range(self._lazy_threshold_entry.get(), 1, 10240)
        msg = "" if val is not None else tr("1~10240 사이의 정수를 입력하세요", self._lang)
        self._set_field_error(
            self._lazy_threshold_entry,
            self._lazy_threshold_error_label,
            self._row_lazy_threshold,
            self._row_lazy_threshold,
            msg,
            restore_pady=0,
        )
        return val

    def _on_port_changed(self, _e=None) -> None:
        self._validate_port_field()
        self._refresh_pairing_card()

    def _on_ttl_changed(self, _e=None) -> None:
        self._validate_ttl_field()

    def _save(self) -> None:
        # 저장 전 모든 보이는 숫자 입력값 검증 — 오류가 있으면 인라인 문구 표시 후 저장 차단
        port_val = self._validate_port_field()
        ttl_val = self._validate_ttl_field()
        threshold_val = self._validate_threshold_field()
        if port_val is None or ttl_val is None or threshold_val is None:
            if port_val is None:
                self._port_entry.focus_set()
            elif ttl_val is None:
                self._ttl_entry.focus_set()
            elif hasattr(self, "_lazy_threshold_entry"):
                self._lazy_threshold_entry.focus_set()
            return

        # 표시값(번역됨) → 한국어 키 역매핑. _MODE_TO_EN/_BIND_TO_EN/_POLICY_TO_EN
        # (한국어 키 → config 값) 은 SSOT 로 그대로 재사용한다.
        mode_disp_to_kr = {tr(kr, self._lang): kr for kr in self._MODE_TO_EN}
        mode_kr = mode_disp_to_kr.get(self._mode_var.get(), "클라이언트")
        self._config.mode = self._MODE_TO_EN.get(mode_kr, "client")

        host_val = self._host_entry.get().strip()
        if host_val:
            self._config.server_host = host_val

        self._config.port = port_val

        self._config.auth_key = self._auth_entry.get()
        self._config.tailscale_trust = self._trust_var.get()
        self._config.device_name = self._name_entry.get().strip()
        self._config.download_path = self._path_entry.get().strip()
        # v2.2 R2: bind 주소 (Server 모드 전용 — client 모드면 사용자 의도 보존)
        if self._config.mode == "server":
            bind_disp_to_kr = {tr(kr, self._lang): kr for kr in self._BIND_TO_EN}
            bind_kr = bind_disp_to_kr.get(self._bind_var.get(), "Tailscale 자동")
            self._config.bind_address = self._BIND_TO_EN.get(bind_kr, "")
        # v2.3 audit #10: 충돌 정책. 잘못된 라벨이면 default 유지.
        policy_disp_to_kr = {tr(kr, self._lang): kr for kr in self._POLICY_TO_EN}
        policy_kr = policy_disp_to_kr.get(self._policy_var.get(), "")
        self._config.file_conflict_policy = self._POLICY_TO_EN.get(
            policy_kr, "rename_with_counter",
        )
        self._config.staging_ttl_hours = ttl_val

        # 2026-07-12 mac-studio 오딧 #3: lazy_paste 스위치 반영
        self._config.lazy_paste = bool(self._lazy_paste_var.get())
        # 2026-09-29 자동 업데이트 확인 스위치
        self._config.auto_update_check = bool(self._auto_update_var.get())
        # 2026-11-27 에러 로그(d1) 옵트인
        self._config.collect_error_logs = bool(self._collect_logs_var.get())

        # 2026-07-12: 자동 받기 크기 제한(macOS 전용 위젯 — Darwin 아니면 속성 자체가 없음)
        if hasattr(self, "_lazy_threshold_entry"):
            self._config.lazy_size_threshold_mb = threshold_val

        # 언어 — 재시작 시 전 UI 에 적용 ("English"/"한국어" autonym → en/ko)
        self._config.language = "en" if self._lang_var.get() == "English" else "ko"

        # 자동 시작 토글 반영 (실패해도 설정 저장은 진행). save_config «앞»에 둔다 — 설정 파일이
        # 바뀌면 메인이 재시작하면서 이 창 프로세스를 닫으므로(main._close_windows, 함정 #50)
        # 설정 저장이 이 창의 마지막 부작용이어야 한다.
        try:
            from core.autostart import set_enabled as _autostart_set
            _autostart_set(bool(self._autostart_var.get()))
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning(f"자동 시작 설정 실패: {e}")

        save_config(self._config)

        if self._on_save_callback:
            self._on_save_callback(self._config)

        self.destroy()


if __name__ == "__main__":
    customtkinter.set_appearance_mode("System")
    root = customtkinter.CTk()
    # L5: 신규 CTk 루트 생성 시 CLAUDE.md 규칙 #7 — Cmd+V/우클릭 붙여넣기 활성화.
    # (개발자 단독 실행 전용 블록 — 실사용 경로는 main.py 가 이미 호출)
    from ui.components import enable_mac_clipboard_shortcuts
    enable_mac_clipboard_shortcuts(root)
    root.withdraw()
    root.after(50, root.deiconify)
    root.after(100, root.withdraw)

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

    from config import load_config
    config = load_config()
    win = SettingsWindow(config)
    win.after(150, win.focus_force)
    win.protocol("WM_DELETE_WINDOW", lambda: _close_all(win))
    root.mainloop()
