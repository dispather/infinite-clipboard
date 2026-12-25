"""UI 문자열 번역 — 한국어 원문이 SSOT, 영어 매핑만 딕셔너리로 보관.

새 UI 문자열 추가 시 STRINGS["en"]에 항목을 안 넣어도 t()가 원문(한국어)을
그대로 반환한다 — KeyError로 죽지 않음. 로그 메시지·코드 주석은 이 모듈의
대상이 아니다(CLAUDE.md 정책, 한국어 유지).
"""

import locale
import os
import platform

SUPPORTED_LANGUAGES = ("ko", "en")

STRINGS: dict[str, dict[str, str]] = {
    "en": {
        # ui/settings_window.py
        "설정": "Settings",
        "저장하고 재시작": "Save & Restart",
        "취소": "Cancel",
        "저장 경로 선택": "Select Save Folder",
        "Tailscale 확인 중…": "Checking Tailscale…",
        "Tailscale 미연결": "Tailscale not connected",
        "연결": "Connection",
        "모드": "Mode",
        "서버": "Server",
        "클라이언트": "Client",
        "호스트": "Host",
        "서버 PC 주소 (예: 100.64.0.1)": "Server PC address (e.g. 100.64.0.1)",
        "피어 선택": "Select Peer",
        "Tailscale 피어 조회 중…": "Loading Tailscale peers…",
        "같은 Tailscale 계정의 PC 선택": "Select a PC on your Tailscale network",
        "오프라인": "offline",
        "Tailscale에 연결되어 있지 않습니다. Tailscale을 켜거나 서버 IP를 직접 입력하세요.": (
            "Tailscale is not connected. Start Tailscale or enter the server IP manually."
        ),
        "연결 가능한 다른 Tailscale 피어가 없습니다. 서버 PC에서 Tailscale이 실행 중인지 확인하세요.": (
            "No other Tailscale peers found. Make sure Tailscale is running on the server PC."
        ),
        "다른 PC 입력값": "Other PC Setup",
        "전체 복사": "Copy All",
        "다른 PC를 클라이언트 모드로 설정할 때 아래 값을 입력하세요": (
            "Enter these values when configuring another PC in Client mode"
        ),
        "호스트 주소 복사": "Copy host address",
        "포트 복사": "Copy port",
        "포트": "Port",
        "1~65535 사이의 정수를 입력하세요": "Enter an integer between 1 and 65535",
        "접속 허용 범위": "Access Scope",
        "Tailscale 자동": "Tailscale Auto",
        "모든 인터페이스": "All Interfaces",
        "⚠ 프로토콜은 평문 — 같은 물리 LAN 의 제3자가 스니핑 가능": (
            "⚠ Protocol is plaintext — a third party on the same physical LAN can sniff it"
        ),
        "인증 키": "Auth Key",
        "인증 키 표시/숨기기": "Show/hide auth key",
        "인증 키 복사": "Copy auth key",
        "복사됨": "Copied",
        "Tailscale 피어 로그 표시": "Show Tailscale peer logs",
        "인증에는 영향 없음 — HMAC 은 항상 필수": "No effect on authentication — HMAC is always required",
        "저장 경로": "Save Path",
        "폴더 선택": "Select Folder",
        "충돌 처리": "Conflict Handling",
        "덮어쓰기": "Overwrite",
        "건너뛰기": "Skip",
        # 4분할 버튼 폭에 맞춘 짧은 표기(2026-09-28 A7 — "Add Timestamp" 는 잘렸다)
        "시점 추가": "Timestamp",
        "번호 추가": "Number",
        "임시 파일 보관": "Keep Temp Files",
        "시간": "hours",
        "지금 정리": "Clean Now",
        "1~720 사이의 정수를 입력하세요": "Enter an integer between 1 and 720",
        "붙여넣기 시 자동 받기": "Auto-receive on paste",
        "macOS 주의: 다른 기기가 복사만 해도(Mac에서 붙여넣지 않아도) "
        "아래 크기 미만 파일은 자동 수신됩니다 — macOS API 제약(플랫폼 한계)": (
            "macOS caveat: files under the size limit below auto-receive when "
            "another device copies them (even without pasting on this Mac) "
            "— a macOS API limitation"
        ),
        "Wayland 안내: 5 MiB를 초과하는 파일·이미지는 파이프 타임아웃 방지를 위해 "
        "자동으로 [받기] 모드로 전환됩니다": (
            "Wayland note: files and images over 5 MiB automatically switch to "
            "[Receive] mode to prevent pipe timeouts"
        ),
        "자동 받기 크기 제한": "Auto-receive Limit",
        "MB 이상은 [받기]로 전환": "MB+ switches to [Receive]",
        "1~10240 사이의 정수를 입력하세요": "Enter an integer between 1 and 10240",
        "켜면 붙여넣기 시 자동 수신, 끄면 전송창 [받기] 버튼으로만 수신": (
            "When on, files auto-receive on paste; when off, use [Receive] "
            "in the Transfers window"
        ),
        "일반": "General",
        "기기 이름": "Device Name",
        "언어": "Language",
        "재시작 후 적용됩니다": "Applies after restart",
        "OS 시작 시 자동 실행": "Launch at OS startup",
        "임시 파일 정리": "Clean Up Temp Files",
        "정리할 항목이 없습니다.": "Nothing to clean up.",
        "{deleted}개 항목 삭제\n{size} 회수": "{deleted} items deleted\n{size} reclaimed",
        "정리 실패: {e}": "Cleanup failed: {e}",

        # ui/history_window.py
        "방금": "just now",
        "{n}초 전": "{n}s ago",
        "{n}분 전": "{n}m ago",
        "{n}시간 전": "{n}h ago",
        "{n}일 전": "{n}d ago",
        "클립보드 이력": "Clipboard History",
        "이력": "History",
        "텍스트 항목을 클릭하면 다시 복사됩니다": "Click a text item to copy it again",
        "이력 파일이 손상되어 초기화됐어요": "History file was corrupted and reset",
        "기존 파일은 clipboard_history.json.corrupt-* 로 백업됨": (
            "Old file backed up as clipboard_history.json.corrupt-*"
        ),
        "이력이 비어 있어요": "History is empty",
        "어느 PC에서든 복사하면 여기 쌓입니다": "Copy on any PC and it shows up here",
        "전체 지우기": "Clear all",
        "삭제": "Delete",
        "클립보드 히스토리를 모두 지울까요? 되돌릴 수 없습니다.": (
            "Clear all clipboard history? This cannot be undone."
        ),

        # ui/transfer_window.py
        "파일 전송": "Transfers",
        "받기": "Receive",
        "진행 중": "In Progress",
        "완료": "Done",
        "진행 중인 전송이 없어요": "No transfers in progress",
        "파일을 다른 PC에서 복사하면 여기 표시됩니다": "Files copied on another PC will appear here",
        "완료된 전송이 아직 없어요": "No completed transfers yet",
        "성공한 전송 기록이 여기 쌓입니다": "Successful transfers will appear here",
        "전송 취소": "Cancel transfer",
        "준비 중...": "Preparing...",
        "취소 중...": "Cancelling...",
        "파일": "File",
        "받는 중": "Receiving",
        "재시도": "Retry",
        "실패 — 재시도 가능": "Failed — retry available",
        "완료 중...": "Finishing...",
        "폴더 열기": "Open Folder",
        "{n}초 남음": "{n}s left",
        "{m}분 {s}초 남음": "{m}m {s}s left",
        "{n}시간 남음": "{n}h left",

        # ui/about_window.py
        "정보": "About",
        "Tailscale LAN 클립보드/파일 공유": "Real-time clipboard & file sharing over Tailscale LAN",
        "닫기": "Close",

        # ui/tray.py 메뉴 + ui/tray_status.py 상태 줄 (2026-09-28 UX 검토 B1)
        "클립보드 다시 보내기": "Resend Clipboard",
        "보낼 로컬 클립보드 내용이 없습니다": "No local clipboard content to send",
        "연결된 기기가 없습니다": "No connected devices",
        "로그 보기": "View Log",
        # 에러 로그(d1) — ui/tray.py · ui/settings_window.py · main.py 알림
        "로그 폴더 열기": "Open Log Folder",
        "진단 묶음 내보내기": "Export Diagnostics",
        "연결된 PC 전체 로그 요청": "Request Full Logs from Connected PCs",
        "내 기기들의 오류 기록을 서버 PC 에 모으기": "Collect my devices' error records on the server PC",
        "전체 로그 요청": "Full Log Request",
        "설정에서 «오류 기록을 서버 PC 에 모으기» 를 먼저 켜세요": (
            "Turn on \u201cCollect error records on the server PC\u201d in Settings first"
        ),
        "받음 {saved}대 · 수집 꺼짐 {declined}대 · 응답 없음 {none}대(옛 버전이거나 끊김)": (
            "Received {saved} · collection off {declined} · no answer {none} "
            "(older version or disconnected)"
        ),
        "만들지 못했어요": "Could not create it",
        "종료": "Quit",
        "✕ 서버 시작 실패 — 포트 {port} 사용 불가": "✕ Server failed to start — port {port} unavailable",
        "● 서버 실행 중 — 기기 {n}대 연결": "● Server running — {n} device(s) connected",
        "외 {n}대": "{n} more",
        "● 서버 실행 중 — 연결된 기기 없음": "● Server running — no devices connected",
        "● 서버에 연결됨 — {host}": "● Connected to server — {host}",
        "○ 서버에 연결 안 됨 — {host}:{port}": "○ Not connected to server — {host}:{port}",
        "연결 시도 중…": "Connecting…",
        "버전이 달라요 — 양쪽 모두 최신 버전으로 업데이트하세요": (
            "Version mismatch — update both PCs to the latest version"
        ),
        "인증 키가 서버와 다를 수 있어요": "Auth key may not match the server",
        "서버가 연결을 거부했어요 — 서버 PC 에서 앱이 실행 중인지 확인하세요": (
            "Server refused the connection — check the app is running on the server PC"
        ),
        "서버에 닿지 않아요 — 주소와 Tailscale 연결을 확인하세요": (
            "Can't reach the server — check the address and Tailscale"
        ),
        "연결에 실패했어요 — 로그 보기에서 확인하세요": "Connection failed — see View Log",
        "↑ 보내는 중: {name}": "↑ Sending: {name}",
        "↓ 받는 중: {name}": "↓ Receiving: {name}",
        "외 {n}건": "+{n} more",
        "최근 받음: {name} ({size}) · {time}": "Last received: {name} ({size}) · {time}",
        "받을 파일: {name} ({size}) — 받기": "Receive: {name} ({size})",
        "받을 파일 외 {n}건 — 전송 창 열기": "{n} more receivable(s) — Open Transfers",

        # main.py (_notify)
        "버전 불일치로 연결 실패": "Connection Failed: Version Mismatch",
        "이미 실행 중이에요": "Already Running",
        "Infinite Clipboard 는 트레이 아이콘에서 쓸 수 있어요": (
            "Use Infinite Clipboard from its tray icon"
        ),
        "너무 커서 공유하지 않았어요": "Too Large to Share",
        "한 번에 {limit} GB 까지 공유할 수 있어요 — 나눠서 복사해 주세요": (
            "You can share up to {limit} GB at a time. Copy it in smaller parts"
        ),
        "받기 실패": "Receive Failed",
        "파일 받기": "Receive File",
        "받기 완료": "Received",
        "덮어쓰기 실패": "Overwrite Failed",
        "상대 PC 의 Infinite Clipboard 버전이 다릅니다 — 양쪽 모두 최신 버전으로 업그레이드하세요": (
            "The other PC is running a different version of Infinite Clipboard — "
            "upgrade both to the latest version"
        ),
        "{name} — 원본에서 받을 수 없음 (클립보드 유지)": "{name} — couldn't fetch from source (clipboard kept)",
        "{name} — 전송 창에서 [받기]": "{name} — use [Receive] in the Transfers window",
        # core/actionable_notify.py 백엔드가 있으면 알림 자체에 받기/무시 버튼이
        # 붙으므로, 위와 달리 전송 창을 언급하지 않는 본문.
        "{name} ({size})": "{name} ({size})",
        "무시": "Dismiss",
        "{name} — {message} (재시도 가능)": "{name} — {message} (retryable)",
        "{name} — {message}": "{name} — {message}",
        "{name} — {saved}개 → {dest_dir}": "{name} — {saved} item(s) → {dest_dir}",
        "{name} — 클립보드에 넣고 {dest_dir} 에도 저장함": (
            "{name} — copied to clipboard and saved to {dest_dir}"
        ),
        "{name} — 새로 저장한 파일 없음, 기존 파일 유지 ({dest_dir})": (
            "{name} — nothing new saved, existing files kept ({dest_dir})"
        ),
        "{names} — 기존 파일 유지됨 (교체 안 됨, 사용 중이거나 권한 문제)": (
            "{names} — existing files kept (not replaced; in use or permission issue)"
        ),

        # 2026-09-29 자동 업데이트 — ui/tray.py 메뉴, ui/tray_status.py, main.py 알림, 설정창
        "업데이트 확인": "Check for Updates",
        "업데이트 설치 (v{version})": "Install Update (v{version})",
        "업데이트 다운로드 중…": "Downloading Update…",
        "업데이트 자동 확인": "Check for updates automatically",
        "업데이트": "Update",
        "새 버전 v{version} 이 있습니다 — 트레이 메뉴에서 설치": (
            "Version v{version} is available — install it from the tray menu"
        ),
        "최신 버전입니다 (v{version})": "You're up to date (v{version})",
        "업데이트 확인 실패: {reason}": "Update check failed: {reason}",
        "네트워크 연결 실패": "network error",
        "GitHub 요청 한도 초과 — 잠시 후 다시": "GitHub rate limit — try again later",
        "서버 응답 이상": "unexpected server response",
        "전송 중에는 업데이트할 수 없습니다 — 끝난 뒤 다시 누르세요": (
            "Can't update during a transfer — try again when it finishes"
        ),
        "v{version} 다운로드 중 — 끝나면 앱이 재시작됩니다": (
            "Downloading v{version} — the app will restart when it's done"
        ),
        "다운로드 파일을 확인할 수 없어 설치를 중단했습니다": "Couldn't verify the download — update cancelled",
        "업데이트 준비 실패 — 릴리스 페이지를 엽니다": "Update preparation failed — opening the release page",
        "v{version} 로 업데이트됐습니다": "Updated to v{version}",
        "업데이트가 설치되지 않았습니다 (로그: {path})": "The update was not installed (log: {path})",

        # ui/components.py (macOS 편집 메뉴 / 우클릭 메뉴)
        "편집": "Edit",
        "잘라내기": "Cut",
        "복사": "Copy",
        "붙여넣기": "Paste",
        "전체 선택": "Select All",

        # ui/history_window.py / main.py (_make_preview)
        "[이미지]": "[Image]",
        "[파일 {n}개]": "[{n} files]",
        "[파일]": "[File]",
        "[알 수 없음]": "[Unknown]",

        # main.py (임시 정리 · 서버 시작 실패 · 파일 표시 · 전송 알림 · FAIL_REASON_INFO)
        "{deleted}개 삭제 · {size} 회수": "{deleted} deleted · {size} reclaimed",
        "서버 시작 실패: 포트 {port}을(를) 사용할 수 없습니다 ({error}). "
        "다른 프로그램이 포트를 사용 중이거나 권한이 없을 수 있습니다. "
        "설정에서 포트를 변경해보세요.": (
            "Server failed to start: port {port} is unavailable ({error}). "
            "Another app may be using it or permission is denied. "
            "Try changing the port in Settings."
        ),
        "외 {n}개": "+{n} more",
        "{n}개 파일": "{n} files",
        "전송 시작": "Sending",
        "전송 완료": "Sent",
        "수신 시작": "Receiving",
        "수신 완료": "Received",
        "원본에서 새로 복사됨 — 이전 파일은 받을 수 없음": (
            "Copied again on source — previous file unavailable"
        ),
        "전송 유효시간 만료 — 원본에서 다시 복사해주세요": (
            "Transfer expired — copy again on the source PC"
        ),
        "원본 파일이 삭제/이동됨": "Source file was deleted or moved",
        "전송 정보가 만료됨 — 원본에서 다시 복사해주세요": (
            "Transfer info expired — copy again on the source PC"
        ),
        "원본 PC 연결 끊김": "Source PC disconnected",
        "전송 중 오류 발생": "Transfer error",
        "전송이 취소됨": "Transfer cancelled",
        "데이터 손상 감지": "Data corruption detected",
        "파일 조립 실패": "Failed to assemble file",
        "원본 측 오류": "Source PC error",
        "응답 시간 초과": "Timed out",
        "저장 공간 부족": "Not enough disk space",
        "저장 중 오류(권한/디스크)": "Save error (permission or disk)",
        "알 수 없는 오류": "Unknown error",
    },
}


def detect_os_locale() -> str:
    """OS UI 언어를 "ko"/"en" 으로 매핑. 실패 시 "en" 폴백.

    macOS 는 .app 번들로 실행되면 LaunchServices 가 LANG/LC_CTYPE 환경변수를
    주입하지 않는다(core/clipboard_manager.py 의 pbcopy 한글 소실 버그와 동일
    원인 — CLAUDE.md 함정 #14). 그래서 macOS 는 `defaults read -g AppleLocale`
    로 시스템 로케일을 직접 조회하고, 그 외 OS 는 locale 모듈을 쓴다.
    """
    try:
        if platform.system() == "Darwin":
            import subprocess

            result = subprocess.run(
                ["defaults", "read", "-g", "AppleLocale"],
                capture_output=True,
                text=True,
                timeout=2,
            )
            value = result.stdout.strip()
        else:
            locale.setlocale(locale.LC_ALL, "")
            value = locale.getlocale()[0] or os.environ.get("LANG", "")
        return "ko" if (value or "").lower().startswith("ko") else "en"
    except Exception:
        return "en"


def get_language(config) -> str:
    """config.language 가 비어있으면 OS 자동감지, 아니면 그 값(검증은
    config._validate_and_clamp 가 이미 수행했다고 가정)."""
    lang = getattr(config, "language", "") or ""
    if lang in SUPPORTED_LANGUAGES:
        return lang
    return detect_os_locale()


def t(text: str, lang: str) -> str:
    """한국어 원문 text 를 lang 으로 번역. 매핑 없으면 원문 그대로 반환."""
    if lang == "ko":
        return text
    return STRINGS.get(lang, {}).get(text, text)
