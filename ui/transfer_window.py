"""
파일 전송 상태 창 — S4 리뉴얼.

- 섹션 헤더에 카운트 배지 (진행 중 · N / 완료 · N)
- 진행 중: 방향 아이콘(arrow-up/down) + 파일명 + progress bar + 속도/ETA
- 완료:   check 아이콘 (accent) + 파일명 + 크기 + 시간 + 방향
- 빈 상태: inbox 아이콘 + 제목 + 설명

별도 프로세스에서 실행되므로 transfer_state.json 을 500ms 마다 폴링.
"""

import os
import sys
import platform
import subprocess

_parent = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _parent not in sys.path:
    sys.path.insert(0, _parent)

import json
import re
import threading
import time
import customtkinter

from core.file_transfer import format_size as _format_size
from ui import theme as t
from ui.components import (
    load_icon, EmptyState, Badge, apply_window_icon,
    enable_mousewheel_scroll, add_tooltip,
    release_scrollable_min_height, bind_ellipsis,
)
# 주의: 이 파일은 theme 를 `t` 로 alias 하므로(위) i18n 의 번역 함수는
# `tr` 로 받아 충돌을 피한다. (get_language 는 config 없으면 OS 로케일 폴백)
from ui.i18n import get_language, t as tr


_RECEIVABLE_MORE_KO_RE = re.compile(r"^(.+) 외 (\d+)개$")
_FILES_COUNT_TITLE_KO_RE = re.compile(r"^(\d+)개 파일$")


def _format_receivable_name(entry: dict, lang: str) -> str:
    """receivable 항목 표시 이름을 현재 lang 으로 정리 (기존 한국어 상태 파일 호환)."""
    items = entry.get("items") or []
    if items:
        first = items[0].get("name") or tr("파일", lang)
        if len(items) == 1:
            return first
        return f"{first} {tr('외 {n}개', lang).format(n=len(items) - 1)}"
    raw_name = entry.get("name")
    if not raw_name or raw_name == "파일":
        return tr("파일", lang)
    m = _RECEIVABLE_MORE_KO_RE.match(raw_name)
    if m:
        return f"{m.group(1)} {tr('외 {n}개', lang).format(n=int(m.group(2)))}"
    return raw_name


def _format_transfer_filename(filename: str, lang: str) -> str:
    """전송 목록의 'N개 파일' 폴백 이름을 현재 lang 으로 정리."""
    m = _FILES_COUNT_TITLE_KO_RE.match(filename)
    if m:
        return tr("{n}개 파일", lang).format(n=int(m.group(1)))
    return filename


def _format_time(timestamp: float) -> str:
    return time.strftime("%H:%M:%S", time.localtime(timestamp))


def _format_eta(seconds: float, lang: str = "ko") -> str:
    if seconds < 60:
        return tr("{n}초 남음", lang).format(n=int(seconds))
    if seconds < 3600:
        return tr("{m}분 {s}초 남음", lang).format(
            m=int(seconds // 60), s=int(seconds % 60)
        )
    return tr("{n}시간 남음", lang).format(n=int(seconds // 3600))


def _open_folder(path: str) -> None:
    """다운로드 폴더를 OS 파일 매니저로 연다 (ui/tray.py:_view_log 의 OS 분기 차용,
    대상이 파일이 아닌 디렉토리라는 점만 다름 — Linux 는 kate 필요 없이 xdg-open 하나면 됨).
    """
    try:
        system = platform.system()
        if system == "Linux":
            subprocess.Popen(["xdg-open", path])
        elif system == "Darwin":
            subprocess.Popen(["open", path])
        elif system == "Windows":
            os.startfile(path)
    except Exception:
        pass


class TransferWindow(customtkinter.CTkToplevel):
    def __init__(self, state_file: str, config=None):
        super().__init__()

        self._state_file = state_file
        # 언어는 창 생성 시점 1회 계산 (재시작 전제, 실시간 갱신 불필요).
        # config 가 None 이면 get_language 가 detect_os_locale() 로 폴백하므로
        # main.py 가 아직 config 를 안 넘겨도(--window 서브모드) 안전하게 동작.
        self._lang = get_language(config)
        # "완료" 섹션 헤더의 폴더 열기 버튼용 — 목적지가 download_path 하나뿐이라
        # 항목마다 중복 버튼을 두는 대신 헤더에 하나만 둔다.
        self._config = config

        # M15: state_file 읽기(json.load)는 GUI 메인스레드(after 콜백)에서
        # 500ms 마다 동기 I/O 로 실행돼, 느린 디스크/대용량 completed 목록/
        # 백신 스캔 등에서 창 전체가 잠깐씩 멎을 수 있었다. 백그라운드 스레드가
        # 파일을 읽어 공유 상태만 갱신하고, 메인스레드는 그 결과를 (I/O 없이)
        # 위젯에 반영만 한다.
        self._state_lock = threading.Lock()
        # 최초 1회는 동기 읽기 — 창이 뜨자마자 현재 상태를 정확히 반영해야
        # 하므로(빈 기본값으로 그렸다가 배경 스레드 첫 결과를 기다리면 초기
        # 렌더가 늦거나 비결정적이 됨). 이후 갱신은 배경 스레드가 전담.
        self._latest_state: dict = self._read_state()
        self._reader_running = True
        threading.Thread(target=self._state_reader_loop, daemon=True).start()

        self.title(tr("파일 전송", self._lang))
        # 세로를 넉넉히 — 완료 항목 여러 개가 한눈에 보이도록
        self.geometry("540x640")
        self.attributes("-topmost", True)
        self.resizable(True, True)
        self.configure(fg_color=t.tray_bg)
        apply_window_icon(self)

        self._active_widgets: dict[str, dict] = {}
        self._completed_ids: set[str] = set()
        self._receivable_widgets: dict[str, dict] = {}

        # ── 받기 섹션 (v3.0 S4: lazy 미지원/실패 시 수동 수신) ──
        # 받을 항목이 있을 때만 표시. happy-path(paste 로 바로 가져옴)에선 비어 숨김.
        recv_bar = customtkinter.CTkFrame(self, fg_color="transparent")
        recv_bar.pack(fill="x", padx=t.SP[4], pady=(t.SP[4], t.SP[2]))
        customtkinter.CTkLabel(
            recv_bar, text=tr("받기", self._lang).upper(),
            font=t.FONT_SECTION, text_color=t.spool_label,
        ).pack(side="left")
        self._recv_count = Badge(recv_bar, text="0", variant="muted")
        self._recv_count.pack(side="left", padx=(t.SP[2], 0))
        self._recv_bar = recv_bar

        self._receive_frame = customtkinter.CTkScrollableFrame(
            self, fg_color=t.relay_surface,
            corner_radius=t.CARD["radius"],
            border_color=t.whisper_line, border_width=1,
            scrollbar_button_color=t.relay_raised,
            height=120,
        )
        # A1(2026-09-28, 함정 #43): height=120 이 스크롤바 기본 200px 에 묶여 무효였다.
        release_scrollable_min_height(self._receive_frame)
        self._receive_frame.pack(fill="x", padx=t.SP[4], pady=(0, t.SP[3]))
        # 받을 항목 0 이면 섹션 자체를 숨긴다 (아래 _poll_state 가 토글)
        self._recv_bar.pack_forget()
        self._receive_frame.pack_forget()
        self._recv_visible = False

        # ── 진행 중 섹션 ──
        active_bar = customtkinter.CTkFrame(self, fg_color="transparent")
        active_bar.pack(fill="x", padx=t.SP[4], pady=(t.SP[4], t.SP[2]))
        self._active_bar = active_bar  # 받기 섹션을 이 앞에 pack 하기 위한 참조

        customtkinter.CTkLabel(
            active_bar, text=tr("진행 중", self._lang).upper(),
            font=t.FONT_SECTION, text_color=t.spool_label,
        ).pack(side="left")
        self._active_count = Badge(active_bar, text="0", variant="muted")
        self._active_count.pack(side="left", padx=(t.SP[2], 0))

        self._active_frame = customtkinter.CTkScrollableFrame(
            self, fg_color=t.relay_surface,
            corner_radius=t.CARD["radius"],
            border_color=t.whisper_line, border_width=1,
            scrollbar_button_color=t.relay_raised,
            # 진행 중 행 1개(~88px) 기준 — 단일 active invariant 라 동시에 최대 2개
            # (송신 1 + 수신 1), 넘치면 스크롤. 예전 160 은 실제론 ~226px 였다(A1).
            height=96,
        )
        release_scrollable_min_height(self._active_frame)  # A1: height=160 무효 해제
        self._active_frame.pack(fill="x", padx=t.SP[4], pady=(0, t.SP[3]))

        self._active_empty = EmptyState(
            self._active_frame,
            icon_name="inbox",
            title=tr("진행 중인 전송이 없어요", self._lang),
            compact=True,
        )
        self._active_empty.pack(pady=t.SP[2])

        # ── 완료 섹션 ──
        comp_bar = customtkinter.CTkFrame(self, fg_color="transparent")
        comp_bar.pack(fill="x", padx=t.SP[4], pady=(t.SP[2], t.SP[2]))

        customtkinter.CTkLabel(
            comp_bar, text=tr("완료", self._lang).upper(),
            font=t.FONT_SECTION, text_color=t.spool_label,
        ).pack(side="left")
        self._comp_count = Badge(comp_bar, text="0", variant="muted")
        self._comp_count.pack(side="left", padx=(t.SP[2], 0))

        # 목적지가 download_path 하나뿐이라 완료 항목마다 폴더 열기 버튼을 두는
        # 대신 섹션 헤더에 하나만 둔다(2026-07-10 제보 — 항목별 버튼은 전부 같은
        # 폴더를 여는 중복이었음). "받기" 버튼으로 저장된 완료 항목이 실제로
        # 하나라도 있을 때만 보인다 — lazy-paste 만 써온 사용자는 download_path
        # 에 아무것도 없을 수 있어(파일이 어디로 붙여넣기됐는지 이 앱은 모름),
        # 무조건 노출하면 무관한/빈 폴더를 여는 버튼처럼 오해를 산다(2026-07-10
        # 리뷰 발견 — 처음엔 download_path 존재 여부로만 게이팅했었음).
        self._open_folder_btn = None
        download_path = getattr(self._config, "download_path", None)
        if download_path:
            self._open_folder_btn = customtkinter.CTkButton(
                comp_bar, text=tr("폴더 열기", self._lang), width=68, height=24,
                corner_radius=t.RADIUS["sm"], fg_color=t.relay_raised,
                hover_color=t.signal_ok, text_color=t.terminal_text, font=t.FONT_META,
                command=lambda p=download_path: _open_folder(p),
            )
        self._open_folder_btn_shown = False

        self._completed_frame = customtkinter.CTkScrollableFrame(
            self, fg_color=t.relay_surface,
            corner_radius=t.CARD["radius"],
            border_color=t.whisper_line, border_width=1,
            scrollbar_button_color=t.relay_raised,
        )
        self._completed_frame.pack(fill="both", expand=True, padx=t.SP[4], pady=(0, t.SP[4]))

        self._completed_empty = EmptyState(
            self._completed_frame,
            icon_name="circle-check",
            title=tr("완료된 전송이 아직 없어요", self._lang),
            desc=tr("성공한 전송 기록이 여기 쌓입니다", self._lang),
        )
        self._completed_empty.pack(pady=t.SP[4])

        self._poll_state()

    # ── JSON 폴링 ──────────────────────────────────────────────────────

    def _read_state(self) -> dict:
        try:
            with open(self._state_file, "r", encoding="utf-8") as f:
                return json.load(f)
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return {"active": {}, "completed": []}

    def _state_reader_loop(self) -> None:
        """M15: 상태 파일 읽기(동기 I/O)를 GUI 메인스레드 밖에서 수행.

        메인스레드는 self._latest_state 를 락으로 보호된 채 읽기만 하므로
        파일 I/O 지연이 창 반응성에 영향을 주지 않는다.
        """
        while self._reader_running:
            state = self._read_state()
            with self._state_lock:
                self._latest_state = state
            time.sleep(0.5)

    def destroy(self):
        self._reader_running = False
        super().destroy()

    def _poll_state(self):
        with self._state_lock:
            state = self._latest_state
        active = state.get("active", {})
        completed = state.get("completed", [])
        receivable = state.get("receivable", [])

        # ── 받기 섹션 동기화 ──
        recv_ids = set()
        for entry in receivable:
            oid = entry.get("offer_id", "")
            if not oid:
                continue
            recv_ids.add(oid)
            if oid not in self._receivable_widgets:
                self._add_receivable_widget(entry)
            else:
                self._sync_receivable_widget(oid, entry)
        for oid in list(self._receivable_widgets):
            if oid not in recv_ids:
                self._remove_receivable_widget(oid)
        self._recv_count.configure(text=str(len(self._receivable_widgets)))
        self._toggle_receive_section(bool(self._receivable_widgets))

        for tid, info in active.items():
            if tid not in self._active_widgets:
                self._add_active_widget(tid, info)
            self._update_active_widget(tid, info)

        for tid in list(self._active_widgets):
            if tid not in active:
                self._remove_active_widget(tid)

        for entry in completed:
            tid = entry.get("transfer_id", "")
            if tid and tid not in self._completed_ids:
                self._add_completed_widget(entry)
                self._completed_ids.add(tid)

        # 카운트 배지 갱신
        self._active_count.configure(text=str(len(self._active_widgets)))
        self._comp_count.configure(text=str(len(self._completed_ids)))

        # 새로 추가된 자식 위젯에도 휠 스크롤 바인딩 (중복 바인딩 방지 플래그 내부 처리)
        enable_mousewheel_scroll(self._active_frame)
        enable_mousewheel_scroll(self._completed_frame)

        self.after(500, self._poll_state)

    # ── 진행 중 위젯 ───────────────────────────────────────────────────

    def _add_active_widget(self, transfer_id: str, info: dict) -> None:
        # 빈 상태 숨김
        try:
            self._active_empty.pack_forget()
        except Exception:
            pass

        filename = _format_transfer_filename(info.get("filename", ""), self._lang)
        total_size = info.get("total_size", 0)
        direction = info.get("direction", "")
        arrow_icon = "arrow-up" if direction == "send" else "arrow-down"

        frame = customtkinter.CTkFrame(
            self._active_frame,
            corner_radius=t.RADIUS["md"],
            fg_color=t.relay_raised,
            border_width=1, border_color=t.whisper_line,
        )
        frame.pack(fill="x", padx=t.SP[2], pady=t.SP[1])

        # 1행: 방향 아이콘 + 파일명 + 크기 + [v2.2.1 B2] 취소 버튼
        row1 = customtkinter.CTkFrame(frame, fg_color="transparent")
        row1.pack(fill="x", padx=t.SP[3], pady=(t.SP[2], 0))

        dir_img = load_icon(arrow_icon, size=16, color="accent")
        if dir_img is not None:
            customtkinter.CTkLabel(row1, text="", image=dir_img).pack(
                side="left", padx=(0, t.SP[2] - 2)
            )
        name_lbl = customtkinter.CTkLabel(
            row1, text=filename,
            font=t.FONT_BODY_BOLD, text_color=t.terminal_text, anchor="w",
        )

        # v2.2.1 B2: 취소 버튼 (오른쪽 끝)
        # Medium #7 (2026-07-10 감사): 24x24 는 앱 내 다른 아이콘 버튼(32x32,
        # theme.BTN["icon"])보다도 작았다 — 클릭 영역을 그 규격에 맞춤.
        # A8(2026-09-28): 이 버튼만 글자 "X" 였다 — 받기 [무시]·이력 삭제와 같은
        # circle-x 아이콘으로 통일(아이콘 로드 실패 시에만 글자 폴백).
        cancel_img = load_icon("circle-x", size=16, color="dim")
        cancel_btn = customtkinter.CTkButton(
            row1, text="" if cancel_img is not None else "X",
            image=cancel_img, width=32, height=32,
            corner_radius=t.RADIUS["sm"],
            fg_color="transparent",
            hover_color=t.signal_fail,
            text_color=t.spool_dim,
            font=(t.FAMILY, 11, "bold"),
            command=lambda tid=transfer_id: self._on_cancel_click(tid),
        )
        add_tooltip(cancel_btn, tr("전송 취소", self._lang))
        cancel_btn.pack(side="right", padx=(t.SP[1], 0))

        customtkinter.CTkLabel(
            row1, text=_format_size(total_size),
            font=t.FONT_META, text_color=t.spool_dim,
        ).pack(side="right")
        # 오른쪽 요소를 먼저 배치한 뒤 파일명이 남은 폭을 받는다(A5 말줄임 전제)
        name_lbl.pack(side="left", fill="x", expand=True)
        bind_ellipsis(name_lbl, filename)

        # 2행: progress bar
        progress_bar = customtkinter.CTkProgressBar(
            frame, height=6,
            fg_color=t.tray_bg,
            progress_color=t.signal_ok,
        )
        progress_bar.pack(fill="x", padx=t.SP[3], pady=(t.SP[2], 0))
        progress_bar.set(0)

        # 3행: 속도 / ETA
        row3 = customtkinter.CTkFrame(frame, fg_color="transparent")
        row3.pack(fill="x", padx=t.SP[3], pady=(t.SP[1], t.SP[2]))

        speed_label = customtkinter.CTkLabel(
            row3, text=tr("준비 중...", self._lang),
            font=t.FONT_META, text_color=t.spool_dim, anchor="w",
        )
        speed_label.pack(side="left")
        eta_label = customtkinter.CTkLabel(
            row3, text="",
            font=t.FONT_META, text_color=t.spool_dim, anchor="e",
        )
        eta_label.pack(side="right")

        self._active_widgets[transfer_id] = {
            "frame": frame,
            "progress_bar": progress_bar,
            "speed_label": speed_label,
            "eta_label": eta_label,
            "cancel_btn": cancel_btn,
            "cancelling": False,
        }

    # v2.2.1 B2: 취소 IPC ────────────────────────────────────────────────

    def _get_cancel_request_file(self) -> str:
        """main.py 의 _get_cancel_request_file 와 동일 경로."""
        from config import _get_config_dir
        return str(_get_config_dir() / "cancel_requests.json")

    def _on_cancel_click(self, transfer_id: str) -> None:
        """취소 버튼 클릭 → cancel_requests.json 에 transfer_id append.

        main.py 의 _watch_cancel_requests thread 가 0.5초 안에 처리.
        UI 는 즉시 "취소 중..." 표시로 사용자 피드백.
        """
        w = self._active_widgets.get(transfer_id)
        if not w or w.get("cancelling"):
            return

        # cancel_requests.json 에 append
        cancel_file = self._get_cancel_request_file()
        try:
            requests = []
            try:
                with open(cancel_file, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, list):
                    requests = loaded
            except (FileNotFoundError, json.JSONDecodeError):
                pass

            if transfer_id not in requests:
                requests.append(transfer_id)
            with open(cancel_file, "w", encoding="utf-8") as f:
                json.dump(requests, f)
        except OSError:
            return

        # UI 즉시 피드백
        w["cancelling"] = True
        w["cancel_btn"].configure(state="disabled")
        w["speed_label"].configure(text=tr("취소 중...", self._lang))
        w["eta_label"].configure(text="")

    # ── v3.0 S4: 받기 섹션 ──────────────────────────────────────────────

    def _get_receive_request_file(self) -> str:
        """main.py 의 _get_receive_request_file 와 동일 경로."""
        from config import _get_config_dir
        return str(_get_config_dir() / "receive_requests.json")

    def _toggle_receive_section(self, show: bool) -> None:
        """받을 항목 유무에 따라 받기 섹션을 보이거나 숨긴다 (진행중 섹션 앞)."""
        if show and not self._recv_visible:
            self._recv_bar.pack(fill="x", padx=t.SP[4], pady=(t.SP[4], t.SP[2]),
                                before=self._active_bar)
            self._receive_frame.pack(fill="x", padx=t.SP[4], pady=(0, t.SP[3]),
                                     before=self._active_bar)
            self._recv_visible = True
        elif not show and self._recv_visible:
            self._receive_frame.pack_forget()
            self._recv_bar.pack_forget()
            self._recv_visible = False

    def _add_receivable_widget(self, entry: dict) -> None:
        oid = entry.get("offer_id", "")
        name = _format_receivable_name(entry, self._lang)
        total_size = entry.get("total_size", 0)

        frame = customtkinter.CTkFrame(
            self._receive_frame, corner_radius=t.RADIUS["md"],
            fg_color=t.relay_raised, border_width=1, border_color=t.whisper_line,
        )
        frame.pack(fill="x", padx=t.SP[2], pady=t.SP[1])

        row = customtkinter.CTkFrame(frame, fg_color="transparent")
        row.pack(fill="x", padx=t.SP[3], pady=t.SP[2])

        dl_img = load_icon("arrow-down", size=16, color="accent")
        if dl_img is not None:
            customtkinter.CTkLabel(row, text="", image=dl_img).pack(
                side="left", padx=(0, t.SP[2] - 2)
            )
        name_lbl = customtkinter.CTkLabel(
            row, text=name, font=t.FONT_BODY_BOLD,
            text_color=t.terminal_text, anchor="w",
        )

        # A8(2026-09-28): 이 행의 주 액션인데 회색이라 [무시]와 구분이 약했다 —
        # 앱 공통 주 액션 색(theme.BTN["primary"])을 쓴다.
        recv_btn = customtkinter.CTkButton(
            row, text=tr("받기", self._lang), width=52, height=26,
            corner_radius=t.RADIUS["sm"], fg_color=t.BTN["primary"]["fg_color"],
            hover_color=t.BTN["primary"]["hover_color"],
            text_color=t.BTN["primary"]["text_color"],
            text_color_disabled=t.spool_label,
            font=(t.FAMILY, 10, "bold"),
            command=lambda o=oid: self._on_receive_click(o),
        )
        recv_btn.pack(side="right", padx=(t.SP[1], 0))

        # 2026-07-12 mac-studio 기능 요청: 안 받고 싶은 항목을 목록에서 치울
        # 방법이 없었음 — [받기] 왼쪽에 [무시] 버튼 추가.
        ignore_img = load_icon("circle-x", size=16, color="dim")
        ignore_btn = customtkinter.CTkButton(
            row, text="" if ignore_img is not None else tr("무시", self._lang),
            image=ignore_img, width=26, height=26,
            corner_radius=t.RADIUS["sm"], fg_color="transparent",
            hover_color=t.signal_fail, text_color=t.spool_dim,
            command=lambda o=oid: self._on_ignore_click(o),
        )
        add_tooltip(ignore_btn, tr("무시", self._lang))
        ignore_btn.pack(side="right", padx=(t.SP[1], 0))

        customtkinter.CTkLabel(
            row, text=_format_size(total_size),
            font=t.FONT_META, text_color=t.spool_dim,
        ).pack(side="right", padx=(0, t.SP[2]))
        name_lbl.pack(side="left", fill="x", expand=True)
        bind_ellipsis(name_lbl, name)

        reason_label = customtkinter.CTkLabel(
            frame, text="", font=t.FONT_META, text_color=t.signal_fail, anchor="w",
        )

        w = {
            "frame": frame, "btn": recv_btn, "requested": False,
            "reason_label": reason_label, "last_failure_at": None,
        }
        self._receivable_widgets[oid] = w

        # 앱 재시작 등으로 이미 last_failure 가 실려 도착한 entry — 바로 재시도 상태로.
        failure = entry.get("last_failure")
        if failure:
            self._set_receivable_retry_state(w, failure)

    def _set_receivable_retry_state(self, w: dict, failure: dict) -> None:
        """받기 실패(재시도 가능) 상태로 위젯 갱신.

        M6: 실패해도 위젯을 재사용하는 한 "requested" 플래그가 리셋 안 되면
        버튼이 영구 고장된다. 여기선 main.py 가 보낸 last_failure 타임스탬프
        (서버 쪽 실제 상태 변화)를 근거로만 리셋하므로 그 회귀를 재도입하지 않는다.
        """
        w["requested"] = False
        w["last_failure_at"] = failure.get("failed_at")
        try:
            w["btn"].configure(
                text=tr("재시도", self._lang), state="normal",
                fg_color=t.BTN["primary"]["fg_color"],
            )
        except Exception:
            pass
        label = w.get("reason_label")
        if label is not None:
            try:
                raw_msg = failure.get("message") or "실패 — 재시도 가능"
                label.configure(text=tr(raw_msg, self._lang))
                if not label.winfo_ismapped():
                    label.pack(fill="x", padx=t.SP[3], pady=(0, t.SP[2]))
            except Exception:
                pass

    def _sync_receivable_widget(self, offer_id: str, entry: dict) -> None:
        """이미 있는 받기 위젯을 최신 entry 와 맞춘다 — last_failure 가 새로 생기면
        (또는 다른 사유로 갱신되면) 재시도 상태로 전환."""
        w = self._receivable_widgets.get(offer_id)
        if not w:
            return
        failure = entry.get("last_failure")
        if not failure:
            return
        failed_at = failure.get("failed_at")
        if failed_at and failed_at != w.get("last_failure_at"):
            self._set_receivable_retry_state(w, failure)

    def _remove_receivable_widget(self, offer_id: str) -> None:
        w = self._receivable_widgets.pop(offer_id, None)
        if w:
            try:
                w["frame"].destroy()
            except Exception:
                pass

    def _on_receive_click(self, offer_id: str) -> None:
        """받기/재시도 버튼 → receive_requests.json 에 offer_id append (main 폴링 처리)."""
        w = self._receivable_widgets.get(offer_id)
        if not w or w.get("requested"):
            return
        req_file = self._get_receive_request_file()
        try:
            requests = []
            try:
                with open(req_file, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, list):
                    requests = loaded
            except (FileNotFoundError, json.JSONDecodeError):
                pass
            if offer_id not in requests:
                requests.append(offer_id)
            with open(req_file, "w", encoding="utf-8") as f:
                json.dump(requests, f)
        except OSError:
            return
        # 즉시 UI 피드백 (완료되면 main 이 state 에서 제거 → 위젯 사라짐)
        w["requested"] = True
        # 비활성 글자색(spool_label)이 민트 배경 위에선 대비가 낮아 중립 표면으로 바꾼다
        w["btn"].configure(
            state="disabled", text=tr("받는 중", self._lang), fg_color=t.relay_raised,
        )
        label = w.get("reason_label")
        if label is not None and label.winfo_ismapped():
            try:
                label.pack_forget()
            except Exception:
                pass

    def _get_ignore_request_file(self) -> str:
        """main.py 의 _get_ignore_request_file 와 동일 경로."""
        from config import _get_config_dir
        return str(_get_config_dir() / "ignore_requests.json")

    def _on_ignore_click(self, offer_id: str) -> None:
        """2026-07-12 mac-studio 기능 요청: [무시] 버튼 → ignore_requests.json 에
        offer_id append(main 폴링 처리, _clear_receivable 재사용) + 위젯 즉시 제거.

        [취소]/[받기]와 달리 진행 중인 네트워크 작업이 없어(아직 fetch 조차
        안 한 대기 상태) "요청 중" 중간 상태 없이 바로 위젯을 지운다 — main 이
        0.5초 안에 receivable_offers 에서도 제거하므로 다음 상태 폴링에서
        다시 나타나지 않는다.
        """
        if offer_id not in self._receivable_widgets:
            return
        req_file = self._get_ignore_request_file()
        try:
            requests = []
            try:
                with open(req_file, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, list):
                    requests = loaded
            except (FileNotFoundError, json.JSONDecodeError):
                pass
            if offer_id not in requests:
                requests.append(offer_id)
            with open(req_file, "w", encoding="utf-8") as f:
                json.dump(requests, f)
        except OSError:
            return
        self._remove_receivable_widget(offer_id)

    def _update_active_widget(self, transfer_id: str, info: dict) -> None:
        w = self._active_widgets.get(transfer_id)
        if not w:
            return

        total = info.get("total_size", 1) or 1
        transferred = info.get("bytes_transferred", 0)
        start_time = info.get("start_time", time.time())

        percent = min(transferred / total, 1.0)
        w["progress_bar"].set(percent)

        elapsed = time.time() - start_time
        if elapsed > 0 and transferred > 0:
            speed = transferred / elapsed
            speed_text = f"{_format_size(int(speed))}/s  ·  {int(percent * 100)}%"
            remaining = (total - transferred) / speed if speed > 0 else 0
            eta_text = _format_eta(remaining, self._lang) if remaining > 0 else tr("완료 중...", self._lang)
        else:
            speed_text = tr("준비 중...", self._lang)
            eta_text = ""

        w["speed_label"].configure(text=speed_text)
        w["eta_label"].configure(text=eta_text)

    def _remove_active_widget(self, transfer_id: str) -> None:
        w = self._active_widgets.pop(transfer_id, None)
        if w:
            w["frame"].destroy()
        if not self._active_widgets:
            self._active_empty.pack(pady=t.SP[2])

    # ── 완료 위젯 ──────────────────────────────────────────────────────

    def _add_completed_widget(self, entry: dict) -> None:
        try:
            self._completed_empty.pack_forget()
        except Exception:
            pass

        filename = _format_transfer_filename(entry.get("filename", ""), self._lang)
        total_size = entry.get("total_size", 0)
        direction = entry.get("direction", "")
        completed_at = entry.get("completed_at", time.time())
        dir_arrow = "arrow-up" if direction == "send" else "arrow-down"

        frame = customtkinter.CTkFrame(
            self._completed_frame,
            corner_radius=t.RADIUS["md"],
            fg_color="transparent",
            height=36,
        )
        frame.pack(fill="x", padx=t.SP[2], pady=t.SP[1] // 2)
        frame.pack_propagate(False)

        # 왼쪽: check 아이콘 (accent) + 방향 아이콘 (dim)
        check_img = load_icon("circle-check", size=16, color="accent")
        if check_img is not None:
            customtkinter.CTkLabel(frame, text="", image=check_img).pack(
                side="left", padx=(t.SP[3], t.SP[1])
            )
        # A2(2026-09-28, 함정 #44): size=14 는 에셋이 없어 이 화살표가 도입 이래
        # 한 번도 안 보였다 — 사전 렌더된 16 을 쓴다.
        arrow_img = load_icon(dir_arrow, size=16, color="dim")
        if arrow_img is not None:
            customtkinter.CTkLabel(frame, text="", image=arrow_img).pack(
                side="left", padx=(0, t.SP[2] - 2)
            )

        # 오른쪽: 크기 · 시간
        customtkinter.CTkLabel(
            frame, text=f"{_format_size(total_size)}  ·  {_format_time(completed_at)}",
            font=t.FONT_META, text_color=t.spool_dim,
        ).pack(side="right", padx=(t.SP[2], t.SP[3]))

        # 목적지가 download_path 하나뿐이라 항목별 "폴더 열기" 버튼은 전부 같은
        # 폴더를 여는 중복이었다(2026-07-10 제보) — 완료 섹션 헤더의 버튼 1개로 통합.
        # 단, 그 버튼은 "받기" 버튼으로 저장된 완료 항목이 실제로 하나라도 있을
        # 때만 보인다(lazy-paste 만 써온 사용자에겐 무관한 폴더를 여는 버튼으로
        # 오해를 살 수 있어서) — 한 번 나타나면 계속 유효하므로 숨기진 않는다.
        if (
            entry.get("via_receive_button") and self._open_folder_btn is not None
            and not self._open_folder_btn_shown
        ):
            self._open_folder_btn.pack(side="right")
            self._open_folder_btn_shown = True

        # 중앙: 파일명 (A5: 남은 폭에 맞춰 "…" 말줄임)
        name_lbl = customtkinter.CTkLabel(
            frame, text=filename,
            font=t.FONT_BODY, text_color=t.terminal_text, anchor="w",
        )
        name_lbl.pack(side="left", fill="x", expand=True)
        bind_ellipsis(name_lbl, filename)


if __name__ == "__main__":
    customtkinter.set_appearance_mode("System")
    from config import _get_config_dir, load_config
    config = load_config(persist_corrections=False)
    root = customtkinter.CTk()
    # L5: 신규 CTk 루트 생성 시 CLAUDE.md 규칙 #7 — Cmd+V/우클릭 붙여넣기 활성화.
    # (개발자 단독 실행 전용 블록 — 실사용 경로는 main.py 가 이미 호출)
    from ui.components import enable_mac_clipboard_shortcuts
    enable_mac_clipboard_shortcuts(root, lang=get_language(config))
    root.withdraw()

    # 2026-07-12 mac-studio 오딧 #2: main.py _run_window_only 와 동일 하드닝
    # (일관성 유지 — 이 블록 자체는 dev 전용, 실사용 경로 아님).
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

    state_file = str(_get_config_dir() / "transfer_state.json")
    win = TransferWindow(state_file, config=config)
    win.after(150, win.focus_force)
    win.protocol("WM_DELETE_WINDOW", lambda: _close_all(win))
    root.mainloop()
