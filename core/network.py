"""
서버/클라이언트 네트워크 계층

TCP 소켓 기반 서버·클라이언트 구현.
Protocol 모듈을 사용하여 메시지 생성/파싱, 3-step mutual HMAC 핸드셰이크 인증
수행(v2.2 R3 hard break — 폐기된 단일 SHA-256 핸드셰이크를 대체).
콜백 패턴으로 상위 계층에 이벤트 전달.
"""

import errno
import socket
import threading
import time
import logging
from collections import deque
from typing import Dict, Any, Optional, Callable

from core.protocol import (
    Protocol, MSG_PING, MSG_PONG,
    MSG_HANDSHAKE_CHALLENGE, MSG_HANDSHAKE_RESPONSE, MSG_HANDSHAKE_ACK,
    PROTOCOL_VERSION,
    generate_nonce, compute_handshake_hmac, verify_handshake_hmac,
    generate_peer_id, is_valid_peer_id,
)

logger = logging.getLogger(__name__)


# ── 모듈 레벨 상수/헬퍼 ──────────────────────────────────────────────────

# 단일 메시지 최대 크기 (32MB) — v3.0 부터 파일 청크는 base64 없이 원시 바이너리
# 프레임(marker+meta_len+meta+raw bytes)으로 전송돼(Protocol.create_binary_chunk),
# 1MB 청크의 정상 최대는 메타 JSON 몇백 바이트를 더한 ~1MB 수준. 32MB 상한은
# 비정상 패킷(버그/악의적)으로 인한 메모리 폭발 방어용 상한.
MAX_MESSAGE_SIZE = 32 * 1024 * 1024

# 동시 연결(accept~_handle_client 스레드 종료 전) 상한 — LAN 환경에서 실사용
# 기기 수(수 대~십수 대)보다 넉넉하되, handshake 를 완료하지 않고 연결만 열어
# 스레드/fd 를 고갈시키는 slow-loris 류 공격을 차단 (H6).
MAX_PENDING_CONNECTIONS = 32

# 피어가 연결을 닫아 생기는 정상 끊김의 errno — ECONNRESET·EPIPE·ECONNABORTED·ENOTCONN
# 과 Windows WSA 대응값(10054 reset · 10053 aborted · 10058 shutdown 후 송수신).
_PEER_DISCONNECT_ERRNOS = {
    errno.ECONNRESET, errno.EPIPE, errno.ECONNABORTED, errno.ENOTCONN,
    10053, 10054, 10058,
}


class PeerClosed(ConnectionError):
    """수신 도중 상대가 연결을 닫음(EOF) — 정상 끊김의 한 형태."""


class MidFrameTimeoutError(ConnectionError):
    """프레임 경계가 아닌 도중(헤더 일부 또는 페이로드 수신 중) 발생한 소켓 타임아웃."""


def is_peer_disconnect(exc: BaseException) -> bool:
    """피어 쪽 정상 끊김(재부팅·앱 종료·네트워크 전환)이면 True.

    로그 레벨 기준(main.py 상단): 끊김은 «고쳐야 할 것»이 아니라 INFO 다 — ERROR 에 섞이면
    진짜 결함이 묻힌다(2026-11 실측 ERROR 163건 중 121건이 ECONNRESET).
    """
    if isinstance(exc, (PeerClosed, ConnectionResetError, BrokenPipeError, ConnectionAbortedError)):
        return True
    if isinstance(exc, OSError):
        code = getattr(exc, "winerror", None) or exc.errno
        return code in _PEER_DISCONNECT_ERRNOS
    return False

# 클라이언트 소켓 수신 타임아웃 — 이 시간 동안 아무것도 안 오면 PING 을 보낸다.
# 양쪽 다 PING 을 받으면 PONG 으로 답하므로, 살아 있는 연결은 이 주기 + 왕복
# 시간보다 오래 조용할 수 없다.
CLIENT_RECV_TIMEOUT = 30

# 같은 peer_id 의 기존 연결이 이 시간 넘게 아무것도 안 보냈으면 끊긴 연결(half-open)
# 로 보고 새 연결로 교체한다(H1 의 예외). 네트워크가 끊기면 서버 쪽 옛 소켓은 PING
# 이 커널 버퍼에 들어가 «성공»하므로 TCP 재전송 한도(Linux 약 15분)까지 안 닫히고,
# 그동안 같은 PC 의 재접속이 5초마다 거부됐다(2026-07~10 서버 로그 12회).
# PING 주기의 2배 — 살아 있는 연결은 여기에 닿지 않아 H1(살아 있는 중복 거부)은 유지.
STALE_PEER_SECONDS = 2 * CLIENT_RECV_TIMEOUT

# 동일 peer_id 재접속 시 기존 연결(STALE_PEER_SECONDS 이내)이 실제로 살아있는지
# MSG_PING 으로 능동 확인하는 대기 상한(초). 정상 연결은 수 ms 내 PONG 응답하고,
# half-open 유령 소켓은 이 시간 내 무응답이므로 60초 블랙아웃 없이 즉시 교체한다.
DUPLICATE_PEER_PROBE_SECONDS = 1.5

# 서버 → 클라이언트 송신은 소켓마다 전용 writer 스레드(_PeerWriter)가 맡는다. 과거엔
# 송신 «호출자» 스레드(다른 발신자의 수신 처리 스레드, broadcast 루프)가 직접 sendall
# 해서, 소켓을 안 읽는 수신자 한 대가 그 호출자를 소켓 타임아웃(30초)까지 붙잡았다
# (head-of-line 차단 — 2026-09-29 a5000 «받기» 32초 무반응, server-relay-hol-blocking).
#
# 큐 상한: targeted 송신(send_to_peer/send_raw_to_peer — lazy 청크 스트림)은 이 바이트
# 상한에서 대기해 발신자에게 TCP 역압을 그대로 전한다(서버 메모리가 파일 크기만큼
# 부풀지 않게). broadcast·PING/PONG 은 기다리지 않는다 — 한 수신자 때문에 루프가 멈추면
# 안 되므로. 그 경우 큐가 상한을 넘을 수 있으나 정지 판정으로 끊기면 비워진다.
SEND_QUEUE_MAX_BYTES = 8 * 1024 * 1024

# 송신 «진행»(소켓이 바이트를 받아 간 시점)이 이 시간 넘게 없으면 그 수신자를 끊는다.
# 느리지만 읽고 있는 수신자는 진행이 계속 갱신되므로 끊지 않는다(진행량 기준).
# 큐가 차서 대기 중인 발신자는 최대 이 시간만 막힌다 — 소켓 타임아웃(30초)보다 짧게.
SEND_STALL_SECONDS = 15


class _PeerWriter:
    """소켓 하나의 핸드셰이크 이후 송신을 전부 맡는 writer 스레드 + 바이트 상한 큐.

    한 소켓에 쓰는 스레드가 이것 하나뿐이라 프레임이 섞이지 않는다(옛 소켓별 write
    lock 의 역할). 죽으면(송신 오류·정지 판정·kill) 큐를 비우고 소켓을 shutdown 해
    수신 스레드를 깨우고, 이후 enqueue 는 즉시 False.
    """

    def __init__(self, sock: socket.socket, label: str,
                 on_dead: Optional[Callable[["_PeerWriter", str], None]] = None):
        self.sock = sock
        self.label = label
        self._on_dead = on_dead
        self._q: "deque[bytes]" = deque()
        self._bytes = 0
        self._cv = threading.Condition()
        self._dead = False
        self.dead_reason = ""
        self._last_progress = time.monotonic()
        self._thread = threading.Thread(
            target=self._run, daemon=True, name=f"ic-writer-{label}",
        )
        self._thread.start()

    @property
    def dead(self) -> bool:
        return self._dead

    @property
    def queued_bytes(self) -> int:
        return self._bytes

    def enqueue(self, data: bytes, block: bool) -> bool:
        """송신 큐에 넣는다. block=True 면 바이트 상한에서 진행을 기다린다(역압).

        Returns: 큐에 넣었으면 True, writer 가 죽었(거나 대기 중 정지 판정)으면 False.
        """
        dead_reason = None
        with self._cv:
            if self._dead:
                return False
            if self.sock.fileno() < 0:
                # 이미 닫힌 소켓 — 넣어 봐야 writer 가 나중에 실패할 뿐. 동기 False 로
                # 호출자(M7 FETCH_FAIL_OFFLINE 등)가 바로 반응하게.
                dead_reason = self._kill_locked("소켓 닫힘")
            else:
                if self._bytes == 0:
                    # 비어 있던 큐 — 정지 판정 기준점을 지금으로(오래 조용했던 연결을
                    # 첫 송신에서 «진행 없음»으로 오판하지 않게)
                    self._last_progress = time.monotonic()
                if block:
                    while (not self._dead and self._bytes > 0
                           and self._bytes + len(data) > SEND_QUEUE_MAX_BYTES):
                        idle = time.monotonic() - self._last_progress
                        if idle >= SEND_STALL_SECONDS:
                            dead_reason = self._kill_locked(
                                f"송신 정지 {idle:.0f}초 (큐 {self._bytes:,} B)")
                            break
                        self._cv.wait(min(SEND_STALL_SECONDS - idle, 0.5))
                if not self._dead:
                    self._q.append(data)
                    self._bytes += len(data)
                    self._cv.notify_all()
                    return True
        if dead_reason is not None:
            self._finish_kill(dead_reason)
        return False

    def kill(self, reason: str) -> None:
        """writer 를 멈추고 소켓을 shutdown. 멱등."""
        with self._cv:
            if self._dead:
                return
            reason = self._kill_locked(reason)
        self._finish_kill(reason)

    def _kill_locked(self, reason: str) -> str:
        self._dead = True
        self.dead_reason = reason
        self._q.clear()
        self._bytes = 0
        self._cv.notify_all()
        return reason

    def _finish_kill(self, reason: str) -> None:
        # 락 밖에서: shutdown 은 막혀 있던 writer 의 send 와 수신 스레드의 recv 를 깨운다
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        if self._on_dead:
            try:
                self._on_dead(self, reason)
            except Exception as e:
                logger.error(f"writer on_dead 콜백 오류 ({self.label}): {e}")

    def _run(self) -> None:
        while True:
            with self._cv:
                while not self._q and not self._dead:
                    self._cv.wait()
                if self._dead:
                    return
                data = self._q[0]
            try:
                view = memoryview(data)
                while view:
                    # 타임아웃 모드 소켓: 쓸 자리가 생길 때까지 최대 소켓 타임아웃 대기 후
                    # 넣을 수 있는 만큼만 보낸다 — 부분 송신마다 진행 시각 갱신
                    n = self.sock.send(view)
                    view = view[n:]
                    self._last_progress = time.monotonic()
            except Exception as e:
                self.kill(f"송신 오류: {e}")
                return
            with self._cv:
                if self._q and self._q[0] is data:
                    self._q.popleft()
                    self._bytes -= len(data)
                self._cv.notify_all()


def _recv_all(sock: socket.socket, length: int) -> bytes:
    """
    지정된 길이만큼 데이터를 완전히 수신합니다.

    65536바이트 청크 단위로 루프하며, 연결이 끊기면 빈 바이트를 반환합니다.
    MAX_MESSAGE_SIZE를 초과하면 ValueError를 발생시킵니다.

    Args:
        sock: 수신할 소켓
        length: 수신할 총 바이트 수

    Returns:
        bytes: 수신된 데이터 (length 미만이면 연결 끊김)

    Raises:
        ValueError: length가 MAX_MESSAGE_SIZE를 초과할 때
    """
    if length > MAX_MESSAGE_SIZE:
        raise ValueError(
            f"메시지 크기({length:,} bytes)가 상한({MAX_MESSAGE_SIZE:,} bytes)을 초과"
        )

    buf = bytearray(length)
    pos = 0
    while pos < length:
        try:
            chunk = sock.recv(min(length - pos, 65536))
        except socket.timeout as e:
            # [diag-largefile] mid-frame recv 타임아웃 desync 방지:
            # 이미 프레임 일부를 소비한 상태(pos > 0)에서 타임아웃이 나면, 상위 루프가
            # PING 을 보내고 계속 읽으면 남은 본문이 다음 4바이트 헤더로 오독된다.
            # MidFrameTimeoutError 를 올려 연결을 즉시 끊고 재연결하도록 한다.
            # pos == 0 은 헤더 대기 중 정상 keepalive 타임아웃 경로로 그대로 raise.
            if pos > 0:
                logger.warning(
                    "[diag-largefile] mid-frame recv 타임아웃 — 부분 수신 "
                    f"{pos:,}/{length:,} bytes 후 스톨. 스트림 desync 방지를 위해 연결 종료."
                )
                raise MidFrameTimeoutError(
                    f"프레임 중간 수신 타임아웃 ({pos:,}/{length:,} bytes)"
                ) from e
            raise
        if not chunk:
            break
        buf[pos:pos + len(chunk)] = chunk
        pos += len(chunk)
    return bytes(buf[:pos])


# ── 서버 ────────────────────────────────────────────────────────────────

class NetworkServer:
    """
    TCP 네트워크 서버

    클라이언트 연결을 수락하고, 핸드셰이크 인증 후 메시지를 수신/전송합니다.
    Tailscale 네트워크(100.64.0.0/10)에서 접속하면 인증을 건너뛸 수 있습니다.
    콜백을 통해 상위 계층에 이벤트를 전달합니다.
    """

    def __init__(
        self,
        port: int,
        auth_key: str,
        tailscale_trust: bool = True,
        bind_address: str = "",
        peer_id: str = "",
    ):
        """
        서버 인스턴스를 초기화합니다.

        Args:
            port: 바인드할 포트 번호
            auth_key: 클라이언트 인증에 사용할 공유 키
            tailscale_trust: M4 — 인증을 우회/완화하지 않는다(HMAC 은 항상
                필수). True 면 접속 peer 가 Tailscale IP 대역일 때 진단용
                로그 한 줄만 남긴다.
            bind_address: bind 할 IP 주소. 빈 문자열이면 v2.2 R2 자동 모드
                (Tailscale IP 우선, 미감지 시 0.0.0.0 fallback). 명시적
                "0.0.0.0" 은 모든 인터페이스 노출 (opt-in).
            peer_id: v3.0 이 서버의 안정적 식별자 (challenge 로 클라이언트에게 알림).
                보통 config.peer_id 가 전달된다. 비거나 형식 위반이면 자동 생성
                (standalone/테스트 안전망 — 핸드셰이크 invariant 보장).
        """
        self.port = port
        self.auth_key = auth_key
        self.tailscale_trust = tailscale_trust
        self.bind_address = bind_address
        self.peer_id = peer_id if is_valid_peer_id(peer_id) else generate_peer_id()
        self.protocol = Protocol(auth_key)

        # 클라이언트 관리: {socket: {"name": str, "peer_id": str}}
        # v3.0: 값을 dict 로 확장 (peer_id 라우팅용). broadcast 는 key(socket)만
        # 쓰므로 값 변경 영향 없음. peer_id→socket 역조회는 Task 3 에서 추가.
        self.clients: Dict[socket.socket, Dict[str, str]] = {}
        self.clients_lock = threading.Lock()
        # 소켓별 송신 전담 writer (핸드셰이크 이후 모든 송신은 이것을 거친다)
        self._writers: Dict[socket.socket, _PeerWriter] = {}

        # H6: accept 됐으나 아직 _handle_client 스레드가 안 끝난 연결 수.
        # clients_lock 과 별개 — pending 은 handshake 미완료 연결도 포함해야 함
        # (clients dict 는 handshake 성공 후에만 채워짐).
        self._pending_lock = threading.Lock()
        self._pending_count = 0

        self.server_socket: Optional[socket.socket] = None
        self.running = False

        # 콜백 속성 (상위 계층에서 설정)
        self.on_client_connected: Optional[Callable] = None       # (sock, address, name, peer_id)
        self.on_client_disconnected: Optional[Callable] = None    # (sock, address, name, peer_id)
        self.on_message_received: Optional[Callable] = None       # (sock, message)

    def start(self):
        """
        서버를 시작합니다.

        v2.2 R2: bind_address 정책
          - "" (빈 문자열, 기본): Tailscale IP 자동 감지. 못 찾으면 0.0.0.0 fallback + warning
          - "0.0.0.0": 모든 인터페이스 (opt-in, 물리 LAN 노출)
          - 명시적 IP: 그 인터페이스만
        """
        self.running = True

        # bind 주소 결정
        bind_ip = self._resolve_bind_address()

        # 서버 소켓 생성 및 바인드
        self.server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.server_socket.bind((bind_ip, self.port))
        self.server_socket.listen(5)

        logger.info(f"서버 시작: {bind_ip}:{self.port}")

        # 클라이언트 수락 스레드
        accept_thread = threading.Thread(target=self._accept_clients, daemon=True)
        accept_thread.start()

    def _resolve_bind_address(self) -> str:
        """v2.2 R2: bind_address 설정에 따라 실제 bind IP 반환."""
        # 명시적 값 (validation 통과한 IP)
        if self.bind_address:
            if self.bind_address == "0.0.0.0":
                # M1: 프로토콜은 HMAC 인증만 하고 페이로드 자체는 암호화하지 않는
                # 평문 JSON — 0.0.0.0 은 물리 LAN(공유 Wi-Fi 등)의 다른 기기도
                # 접속을 "시도"할 수 있게 하고, auth_key 를 모르는 제3자도 패킷을
                # 스니핑하면 클립보드 내용을 그대로 읽을 수 있다.
                logger.warning(
                    "서버가 0.0.0.0 으로 bind — 모든 인터페이스 노출 (opt-in). "
                    "프로토콜은 평문(암호화 없음)이라 같은 물리 LAN 의 제3자가 "
                    "클립보드 내용을 스니핑할 수 있음. Tailscale 외 노출이 "
                    "의도되지 않았다면 설정창에서 'Tailscale 자동' 으로 변경"
                )
            return self.bind_address

        # 자동 모드: Tailscale IP 감지
        from core.tailscale import get_tailscale_ip
        ts_ip = get_tailscale_ip()
        if ts_ip:
            logger.info(f"서버 bind 자동: Tailscale IP {ts_ip}")
            return ts_ip

        # Tailscale 미감지 → 0.0.0.0 fallback
        logger.warning(
            "Tailscale IP 감지 실패 — 0.0.0.0 으로 fallback. "
            "Tailscale 미설치 / 미실행 / 권한 문제 가능"
        )
        return "0.0.0.0"

    def stop(self):
        """
        서버를 중지합니다.

        v2.1: shutdown(SHUT_RDWR) 후 close 로 race 축소.
        running=False 를 먼저 set 하면 _handle_client / _accept_clients 의
        except 블록 가드가 의식적 종료를 silent 로 처리한다 (WinError 10038 /
        OSError EBADF 1줄 출력 방지).
        """
        self.running = False

        # 모든 클라이언트 연결 종료 — shutdown 먼저 호출로 recv 가 0byte EOF 반환
        with self.clients_lock:
            writers = list(self._writers.values())
            self._writers.clear()
            for client_socket, client_info in list(self.clients.items()):
                ev = client_info.get("rx_event") if isinstance(client_info, dict) else None
                if ev is not None:
                    ev.set()
                try:
                    client_socket.shutdown(socket.SHUT_RDWR)
                except OSError:
                    # 이미 닫힌 소켓 — 무시
                    pass
                try:
                    client_socket.close()
                except OSError:
                    pass
            self.clients.clear()
        # 락 밖에서 — kill 의 on_dead 콜백이 clients_lock 을 다시 잡는다
        for w in writers:
            w.kill("서버 종료")

        with self._pending_lock:
            self._pending_count = 0

        # 서버 소켓 종료
        if self.server_socket:
            try:
                self.server_socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                self.server_socket.close()
            except OSError:
                pass
            self.server_socket = None

        logger.info("서버 종료됨")

    def _accept_clients(self):
        """
        클라이언트 연결 수락 루프.

        새 연결마다 _handle_client 스레드를 생성합니다.
        """
        while self.running:
            try:
                client_socket, address = self.server_socket.accept()
                client_socket.settimeout(CLIENT_RECV_TIMEOUT)

                # H6: handshake 미완료 연결이 스레드/fd 를 무한히 점유하는
                # slow-loris 방어 — 상한 초과 시 스레드를 만들지 않고 즉시 거부.
                with self._pending_lock:
                    if self._pending_count >= MAX_PENDING_CONNECTIONS:
                        logger.warning(
                            f"동시 연결 상한({MAX_PENDING_CONNECTIONS}) 초과 — "
                            f"연결 거부(slow-loris 방어): {address}"
                        )
                        try:
                            client_socket.close()
                        except OSError:
                            pass
                        continue
                    self._pending_count += 1

                logger.info(f"새 연결 시도: {address}")

                # 클라이언트 처리 스레드 시작
                client_thread = threading.Thread(
                    target=self._handle_client,
                    args=(client_socket, address),
                    daemon=True,
                )
                client_thread.start()

            except Exception as e:
                if self.running:
                    logger.error(f"클라이언트 수락 오류: {e}")

    def _handle_client(self, sock: socket.socket, address):
        """
        개별 클라이언트 연결을 처리합니다.

        핸드셰이크 인증 → 메시지 수신 루프 → 연결 종료 정리.

        Args:
            sock: 클라이언트 소켓
            address: 클라이언트 주소 (host, port)
        """
        client_name = f"{address[0]}:{address[1]}"
        client_peer_id = ""  # v3.0: response 파싱 후 채워짐 (disconnect 콜백까지 유지)
        info = None  # 등록 성공 시 self.clients[sock] 과 같은 dict (last_rx·evicted 공유)

        try:
            # ── v2.2 R3: 3-step mutual HMAC handshake (v3.0: + peer_id) ──
            # 1. Server → Client: CHALLENGE (server_nonce, server_version, server_peer_id)
            server_nonce = generate_nonce()
            challenge = self.protocol.create_handshake_challenge(server_nonce, self.peer_id)
            sock.sendall(challenge)

            # 2. Client → Server: RESPONSE (client_nonce, version, name, hmac)
            header = _recv_all(sock, Protocol.HEADER_SIZE)
            if len(header) < Protocol.HEADER_SIZE:
                raise ConnectionError("handshake response 헤더 수신 실패")
            msg_len = Protocol.read_header(header)
            data = _recv_all(sock, msg_len)
            if len(data) < msg_len:
                raise ConnectionError("handshake response 데이터 수신 실패")
            message = self.protocol.parse_message(data)
            if not message or message.get("type") != MSG_HANDSHAKE_RESPONSE:
                got = message.get("type") if message else "parse-fail"
                raise ConnectionError(
                    f"v2.2 expects MSG_HANDSHAKE_RESPONSE, got {got!r}. "
                    f"Peer is likely v2.1 or older - hard break, upgrade peer to v2.2"
                )

            payload = Protocol.parse_handshake_response(message.get("data"))
            if not payload:
                raise ConnectionError("invalid handshake response payload")

            # version 호환 (major.minor 같아야)
            if not Protocol.is_compatible_version(payload["client_version"]):
                raise ConnectionError(
                    f"protocol version mismatch: client={payload['client_version']!r}, "
                    f"server={PROTOCOL_VERSION!r} - hard break, upgrade required"
                )

            # HMAC 검증 (replay 방어 + key 보유 증명)
            client_ip = address[0]
            if not verify_handshake_hmac(
                self.auth_key, server_nonce, payload["client_nonce"], payload["hmac"]
            ):
                logger.warning(f"인증 실패 (HMAC mismatch): {address}")
                sock.close()
                return

            # M4: 여기 도달했다는 건 위 HMAC 검증을 이미 통과했다는 뜻 — 즉 이
            # 블록은 인증 여부에 영향을 주지 않는 진단용 로그일 뿐이다(과거엔
            # "Tailscale 이면 인증 완화" 로 오인되기 쉬운 이름/문서였음).
            if self.tailscale_trust:
                from core.tailscale import is_tailscale_ip
                if is_tailscale_ip(client_ip):
                    logger.info(f"Tailscale peer 인증 성공: {client_ip}")

            client_name = payload["name"]
            claimed_peer_id = payload["peer_id"]  # v3.0: 상대가 자기신고한 peer_id

            # H1: peer_id 유일성 검증. HMAC 은 auth_key 보유만 증명할 뿐 peer_id
            # 가 유일함을 보장하지 않는다 — 이미 다른 소켓이 같은 peer_id 로
            # 등록돼 있으면 identity squatting(다른 peer 사칭) 또는 targeted
            # relay(_socket_for_peer) 하이재킹 가능성이 있어 거부한다.
            #
            # 단, 절전 복귀·Wi-Fi/Tailscale 순단 직후 서버에 half-open 유령 소켓이
            # 남으면 STALE_PEER_SECONDS(60초) 전에도 재접속이 막혀 복사가 통째로
            # 증발한다. ACK 송신 전에 기존 소켓에 MSG_PING 프로브를 보내
            # DUPLICATE_PEER_PROBE_SECONDS(1.5초) 안에 응답이 오는 진짜 활성 연결만
            # 거부하고, 무응답(half-open)이면 즉시 교체한다.
            probe_started = time.monotonic()
            fresh_conflicts = []
            with self.clients_lock:
                for s, existing in self.clients.items():
                    if s is sock or existing.get("peer_id") != claimed_peer_id:
                        continue
                    if existing.get("evicted"):
                        continue
                    if probe_started - existing.get("last_rx", probe_started) <= STALE_PEER_SECONDS:
                        ev = existing.setdefault("rx_event", threading.Event())
                        ev.clear()
                        fresh_conflicts.append((s, existing))

            probed_socks = set()
            if fresh_conflicts and self.running:
                ping_bytes = self.protocol.create_message(MSG_PING)
                probe_deadline = probe_started + DUPLICATE_PEER_PROBE_SECONDS
                for s, existing in fresh_conflicts:
                    probed_socks.add(s)
                    if not self._enqueue(s, ping_bytes, block=False):
                        continue
                    ev = existing.get("rx_event")
                    while self.running:
                        with self.clients_lock:
                            still_there = (
                                self.clients.get(s) is existing
                                and not existing.get("evicted")
                            )
                            responded = existing.get("last_rx", 0.0) >= probe_started
                        if not still_there or responded:
                            break
                        rem = probe_deadline - time.monotonic()
                        if rem <= 0:
                            break
                        if ev is not None:
                            ev.wait(min(rem, 0.1))
                        else:
                            time.sleep(min(rem, 0.05))

            now = time.monotonic()
            stale = []
            stale_writers = []
            with self.clients_lock:
                conflict = False
                for s, existing in self.clients.items():
                    if s is sock or existing.get("peer_id") != claimed_peer_id:
                        continue
                    if s in probed_socks:
                        # 능동 프로브 중 프레임(PONG 등)이 돌아온 연결만 살아 있음
                        if existing.get("last_rx", 0.0) >= probe_started:
                            conflict = True
                            break
                    elif now - existing.get("last_rx", now) <= STALE_PEER_SECONDS:
                        conflict = True
                        break

                if not conflict:
                    for s, existing in list(self.clients.items()):
                        if s is sock or existing.get("peer_id") != claimed_peer_id:
                            continue
                        # 옛 핸들러의 finally 가 disconnect 콜백을 다시 부르지 않게
                        # 표시 — 그 콜백은 아래에서 새 연결 등록 «전» 순서로 부른다.
                        existing["evicted"] = True
                        ev = existing.get("rx_event")
                        if ev is not None:
                            ev.set()
                        stale.append((s, existing))
                        del self.clients[s]
                        w = self._writers.pop(s, None)
                        if w is not None:
                            stale_writers.append(w)
                    info = {
                        "name": client_name,
                        "peer_id": claimed_peer_id,
                        "address": address,
                        "last_rx": now,
                        "rx_event": threading.Event(),
                    }
                    # ACK 송신 전엔 _writers 에 넣지 않아 broadcast 프레임이 ACK 보다
                    # 먼저 나가는 것을 막는다.
                    self.clients[sock] = info

            if conflict:
                logger.warning(
                    f"핸드셰이크 거부 — peer_id {claimed_peer_id[:8]}… 이미 다른 "
                    f"연결에서 사용 중 (identity squatting 의심): {address}"
                )
                return

            # 옛 연결의 writer 정지(막혀 있던 송신·대기 중인 발신자를 즉시 풀어 줌)
            for w in stale_writers:
                w.kill("새 연결로 교체")

            for old_sock, old in stale:
                logger.info(
                    f"옛 연결 교체 — {old['name']} peer={claimed_peer_id[:8]}… 옛 연결이 "
                    f"{now - old['last_rx']:.1f}초 동안 조용함(끊긴 연결로 판단): "
                    f"{old.get('address')} → {address}"
                )
                # shutdown 만 — 옛 핸들러의 recv 가 깨어나 자기 finally 에서 close 한다.
                # 그 소켓에 막혀 있던 sendall(중계 등)도 함께 풀린다.
                try:
                    old_sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                if self.on_client_disconnected:
                    try:
                        self.on_client_disconnected(
                            old_sock, old.get("address"), old["name"], claimed_peer_id)
                    except Exception as e:
                        logger.error(f"on_client_disconnected 콜백 오류: {e}")

            # 3. Server → Client: ACK (중복 거부/옛 연결 정리 후에만 송출)
            server_hmac = compute_handshake_hmac(
                self.auth_key, payload["client_nonce"], server_nonce
            )
            ack = self.protocol.create_handshake_ack(server_hmac)
            sock.sendall(ack)

            with self.clients_lock:
                if not self.running or self.clients.get(sock) is not info or info.get("evicted"):
                    return
                self._writers[sock] = _PeerWriter(
                    sock, f"{client_name}/{claimed_peer_id[:8]}",
                    on_dead=self._on_writer_dead,
                )

            client_peer_id = claimed_peer_id

            logger.info(
                f"클라이언트 연결됨 (HMAC v{PROTOCOL_VERSION}): "
                f"{client_name} peer={client_peer_id[:8]}… ({address})"
            )

            # on_client_connected 콜백 호출
            if self.on_client_connected:
                try:
                    self.on_client_connected(sock, address, client_name, client_peer_id)
                except Exception as e:
                    logger.error(f"on_client_connected 콜백 오류: {e}")

            # ── 메시지 수신 루프 ──
            missed_pings = 0
            while self.running:
                try:
                    header = _recv_all(sock, Protocol.HEADER_SIZE)
                    if len(header) < Protocol.HEADER_SIZE:
                        break

                    msg_len = Protocol.read_header(header)
                    try:
                        data = _recv_all(sock, msg_len)
                    except socket.timeout as e:
                        # 4바이트 헤더를 이미 소비한 뒤 페이로드가 타임아웃되면 스트림 복구 불가 → 즉시 종료
                        logger.warning(
                            f"페이로드 수신 타임아웃(0/{msg_len:,} bytes) — "
                            f"스트림 동기화 보호를 위해 연결 종료 ({client_name}): {e}"
                        )
                        break
                    if len(data) < msg_len:
                        break
                    missed_pings = 0
                    info["last_rx"] = time.monotonic()
                    ev = info.get("rx_event")
                    if ev is not None:
                        ev.set()

                    message = self.protocol.parse_message(data)
                    if message:
                        if message.get("type") == MSG_PING:
                            # 전송 계층에서 즉시 PONG 응답 (독립 서버 테스트 포함 keepalive 보장)
                            self.send_to(sock, MSG_PONG)
                            continue
                        # 원본 와이어 바이트 첨부 (중계 시 재직렬화 방지)
                        message["_raw"] = header + data
                        # on_message_received 콜백 호출
                        if self.on_message_received:
                            try:
                                self.on_message_received(sock, message)
                            except Exception as e:
                                logger.error(f"on_message_received 콜백 오류: {e}")

                except MidFrameTimeoutError as e:
                    logger.warning(
                        f"프레임 중간 수신 타임아웃 — 연결 종료 ({client_name}): {e}"
                    )
                    break

                except socket.timeout:
                    if missed_pings >= 2:
                        logger.warning(
                            f"keepalive 무응답({missed_pings}회 연속 PING 타임아웃) — "
                            f"half-open 연결 종료 ({client_name})"
                        )
                        break
                    # 타임아웃(30초) 시 PING 전송하여 연결 유지 확인
                    # writer 경유 — 수신 스레드는 송신으로 절대 막히지 않는다(block=False)
                    ping = self.protocol.create_message(MSG_PING)
                    if not self._enqueue(sock, ping, block=False):
                        break
                    missed_pings += 1

        except Exception as e:
            # v2.1: 의식적 종료 (stop) 중에는 socket close → recv OSError 가 자연스러움
            # 교체된 옛 연결도 같다 — Windows 는 다른 스레드의 shutdown 이 대기 중인
            # recv 를 깨우지 않아, 다음 수신 타임아웃(≤CLIENT_RECV_TIMEOUT)의 PING 송신이나
            # 상대 종료 때 WinError 10058 로 끝난다(2026-10-01 Windows CI 실측)
            if info is not None and info.get("evicted"):
                logger.debug(f"교체된 옛 연결 수신 종료 ({client_name}): {e}")
            elif self.running and is_peer_disconnect(e):
                logger.info(f"클라이언트 연결 끊김 ({client_name}): {e}")
            elif self.running:
                logger.error(f"클라이언트 처리 오류 ({client_name}): {e}")
            else:
                logger.debug(f"종료 중 client recv 정리: {client_name}")

        finally:
            # H6: 이 연결이 점유하던 pending 슬롯 반환 (성공/실패 무관 1회)
            with self._pending_lock:
                self._pending_count = max(0, self._pending_count - 1)

            # 클라이언트 제거 및 정리
            with self.clients_lock:
                removed = self.clients.pop(sock, None)
                if isinstance(removed, dict):
                    ev = removed.get("rx_event")
                    if ev is not None:
                        ev.set()
                writer = self._writers.pop(sock, None)
            if writer is not None:
                writer.kill("연결 종료")

            try:
                sock.close()
            except OSError:
                pass

            logger.info(f"클라이언트 연결 종료: {client_name}")

            # on_client_disconnected 콜백 호출 — 새 연결에 교체된 옛 연결은 제외
            # (교체한 쪽이 새 등록 직후 이미 불렀다. 여기서 또 부르면 같은 peer_id 로
            # main 의 peers.pop 이 새 연결의 등록을 지운다)
            if info is not None and info.get("evicted"):
                logger.info(f"교체된 옛 연결 정리 완료: {client_name}")
            elif info is not None and self.on_client_disconnected:
                # 등록된 적 없는 접속(인증 실패·중복 거부)은 알리지 않는다 — 빈 peer_id 는
                # main 에서 «원본 미상» fetch 와 같다고 판정된다. ACK 송신에 실패한 접속은
                # 등록은 됐으므로 알린다(그래야 main 의 연결 수가 다시 맞는다).
                try:
                    self.on_client_disconnected(sock, address, client_name, info["peer_id"])
                except Exception as e:
                    logger.error(f"on_client_disconnected 콜백 오류: {e}")

    def _writer_for(self, sock: socket.socket) -> Optional[_PeerWriter]:
        """소켓의 writer 를 clients_lock 보호 하에 조회(M3 — 등록/제거와 레이스 방지)."""
        with self.clients_lock:
            return self._writers.get(sock)

    def _enqueue(self, sock: socket.socket, data: bytes, block: bool) -> bool:
        """소켓의 writer 큐에 넣는다. writer 없음(미등록·정리됨)/죽음이면 False."""
        w = self._writer_for(sock)
        if w is None:
            return False
        return w.enqueue(data, block)

    def _on_writer_dead(self, writer: _PeerWriter, reason: str) -> None:
        """writer 가 죽으면 라우팅 표에서 즉시 뺀다 — 이후 그 peer 행 송신은 바로 False.

        소켓 close·on_client_disconnected 는 수신 스레드(_handle_client finally)가 한다
        (writer 의 shutdown 이 그 recv 를 깨운다).
        """
        with self.clients_lock:
            mine = self._writers.get(writer.sock) is writer
            if mine:
                del self._writers[writer.sock]
            info = self.clients.pop(writer.sock, None) if mine else None
            if isinstance(info, dict):
                ev = info.get("rx_event")
                if ev is not None:
                    ev.set()
        if info is not None and self.running and not info.get("evicted"):
            logger.warning(
                f"수신자 송신 중단 — {info.get('name')} peer={info.get('peer_id', '')[:8]}… "
                f"연결을 끊음: {reason}"
            )
        else:
            logger.debug(f"writer 정리 ({writer.label}): {reason}")

    def broadcast(self, msg_type: str, data: Any = None, exclude_sock: socket.socket = None):
        """
        모든 연결된 클라이언트에게 메시지를 전송합니다.

        각 수신자의 writer 큐에 넣기만 하고 기다리지 않는다(block=False) — 소켓을 안
        읽는 수신자 한 대가 다른 수신자 전달을 막지 않는다(head-of-line 차단 방지).

        Args:
            msg_type: 메시지 타입 (MSG_* 상수)
            data: 전송할 데이터
            exclude_sock: 전송에서 제외할 소켓 (발신자 제외용)
        """
        self.broadcast_raw(self.protocol.create_message(msg_type, data), exclude_sock)

    def broadcast_raw(self, raw_message: bytes, exclude_sock: socket.socket = None):
        """이미 직렬화된 메시지 바이트를 모든 클라이언트에게 전송합니다(기다리지 않음)."""
        with self.clients_lock:
            targets = [w for s, w in self._writers.items() if s != exclude_sock]
        for w in targets:
            # 죽은 writer 는 False — 이미 라우팅 표에서 빠지는 중이고 사유는 kill 때 기록됨
            w.enqueue(raw_message, block=False)

    def send_to(self, sock: socket.socket, msg_type: str, data: Any = None):
        """
        특정 클라이언트에게 메시지를 전송합니다(기다리지 않음 — PONG 등 제어 메시지).

        Args:
            sock: 대상 클라이언트 소켓
            msg_type: 메시지 타입 (MSG_* 상수)
            data: 전송할 데이터
        """
        try:
            message_bytes = self.protocol.create_message(msg_type, data)
        except Exception as e:
            logger.error(f"메시지 직렬화 오류: {e}")
            return
        if not self._enqueue(sock, message_bytes, block=False):
            logger.debug(f"send_to: 대상 연결 없음/종료됨 — drop ({msg_type})")

    # ── v3.0: targeted relay (peer_id → 특정 소켓) ─────────────────────
    # 별-토폴로지에서 서버가 receiver_peer 가진 메시지를 broadcast 대신 해당
    # peer 에게만 중계. lazy fetch 의 핵심 — "B 가 paste 하면 B 에게만 chunk".

    def _socket_for_peer(self, peer_id: str) -> Optional[socket.socket]:
        """peer_id 로 등록된 소켓을 역조회. lock 보호. 없으면 None."""
        if not peer_id:
            return None
        with self.clients_lock:
            for sock, info in self.clients.items():
                if info.get("peer_id") == peer_id:
                    return sock
        return None

    def _send_targeted(self, peer_id: str, raw: bytes, what: str) -> bool:
        """peer 의 writer 큐에 넣는다(block=True — 큐 상한에서 역압, 최대 SEND_STALL_SECONDS).

        True 는 «큐에 넣음»이다(과거 «sendall 완료»). 수신자가 정지 판정으로 끊기면
        그 시점 이후 호출은 False — 호출자는 대상 부재와 같게 다룬다.
        """
        sock = self._socket_for_peer(peer_id)
        if sock is None:
            logger.warning(f"{what}: peer {peer_id[:8]}… 없음 — drop")
            return False
        w = self._writer_for(sock)
        if w is not None and w.enqueue(raw, block=True):
            return True
        reason = w.dead_reason if w is not None else ""
        if self.running:
            logger.warning(f"{what}: peer {peer_id[:8]}… 송신 불가(연결 끊김) — drop ({reason})")
        else:
            logger.debug(f"종료 중 {what} 정리 ({peer_id[:8]}…): {reason}")
        return False

    def send_to_peer(self, peer_id: str, msg_type: str, data: Any = None) -> bool:
        """특정 peer 에게 JSON 메시지를 전송. 대상 없으면 warning + drop (graceful).

        Returns:
            bool: 송신 큐 투입 성공 여부 (대상 없음 / 연결 끊김 시 False)
        """
        try:
            message_bytes = self.protocol.create_message(msg_type, data)
        except Exception as e:
            logger.error(f"send_to_peer 직렬화 오류 ({peer_id[:8]}…): {e}")
            return False
        return self._send_targeted(peer_id, message_bytes, "send_to_peer")

    def send_raw_to_peer(self, peer_id: str, raw_message: bytes) -> bool:
        """특정 peer 에게 이미 직렬화된 바이트(바이너리 chunk 등)를 전송.

        대상 없으면 warning + drop. 바이너리 chunk 의 targeted relay 경로.

        Returns:
            bool: 송신 큐 투입 성공 여부.
        """
        return self._send_targeted(peer_id, raw_message, "send_raw_to_peer")


# ── 클라이언트 ──────────────────────────────────────────────────────────

class NetworkClient:
    """
    TCP 네트워크 클라이언트

    서버에 연결하고, 핸드셰이크 인증 후 메시지를 수신/전송합니다.
    연결이 끊어지면 자동으로 재연결을 시도합니다.
    """

    def __init__(self, host: str, port: int, auth_key: str, device_name: str,
                 peer_id: str = ""):
        """
        클라이언트 인스턴스를 초기화합니다.

        Args:
            host: 서버 호스트 주소
            port: 서버 포트 번호
            auth_key: 서버 인증에 사용할 공유 키
            device_name: 이 디바이스의 식별 이름
            peer_id: v3.0 이 클라이언트의 안정적 식별자 (response 로 서버에 알림).
                보통 config.peer_id 가 전달된다. 비거나 형식 위반이면 자동 생성.
        """
        self.host = host
        self.port = port
        self.auth_key = auth_key
        self.device_name = device_name
        self.peer_id = peer_id if is_valid_peer_id(peer_id) else generate_peer_id()
        # v3.0: 핸드셰이크 challenge 에서 학습한 서버 peer_id (Task 3 라우팅이 사용).
        self.server_peer_id = ""
        self.protocol = Protocol(auth_key)

        self.socket: Optional[socket.socket] = None
        self.connected = False
        self.running = False
        self.reconnect_interval = 5  # 재연결 대기 시간 (초)
        self._conn_lock = threading.Lock()  # connected/socket 접근 보호
        self._write_lock = threading.Lock()  # sendall 직렬화
        self._missed_pings = 0
        self._ever_connected = False  # 한 번이라도 연결 성공한 적 있는지
        # 리뷰 발견: on_disconnected 콜백은 원래 was_connected(=_ever_connected)
        # 가 True 일 때만 불렸는데, 이러면 "한 번도 연결된 적 없는" 첫 페어링
        # 시도에서 버전 불일치(hard break)가 나도 M9 의 reason 통지가 영영 안
        # 불린다 — 신규 페어링/한쪽만 업그레이드가 가장 흔한 실사용 트리거인데
        # 그 경우를 놓침. hard break 사유는 재시도해도 스스로 해소 안 되는
        # 정적인 문제라 was_connected 게이트를 우회하되, 5초마다 재시도하며
        # 매번 알리면 스팸이 되므로 동일 사유는 1회만 통지한다.
        self._last_notified_disconnect_reason: Optional[str] = None
        # 2026-09-28 UX 검토 B1: 마지막 연결 실패 사유(성공 시 ""). on_disconnected 는
        # 한 번도 연결된 적 없는 첫 시도의 실패(키 불일치·거부·타임아웃)엔 불리지 않아
        # UI 가 "왜 안 붙는지"를 보여줄 수 없었다 — 사유가 바뀔 때만(5초 재시도마다가
        # 아니라) on_error_changed 로 알린다.
        self.last_error: str = ""
        self._connect_repeats = 0  # 같은 사유로 이어진 재시도 실패 횟수(첫 실패 제외)

        # 콜백 속성 (상위 계층에서 설정)
        self.on_connected: Optional[Callable] = None           # ()
        # M9: reason(str, 기본 "") — handshake 실패(버전 불일치 등)처럼 원인이
        # 있으면 채워서 전달. main.py 가 하드브레이크/버전 불일치를 사용자에게
        # 구분해 알릴 수 있게 함 (과거엔 상세 사유가 로그에만 남고 UI 는
        # "연결 끊김"이라는 일반 문구뿐이었음).
        self.on_disconnected: Optional[Callable] = None        # (reason: str = "")
        self.on_message_received: Optional[Callable] = None    # (message)
        self.on_error_changed: Optional[Callable] = None       # () — last_error 변경 시

    def _set_last_error(self, error: str) -> None:
        if error == self.last_error:
            return
        self.last_error = error
        if self.on_error_changed:
            try:
                self.on_error_changed()
            except Exception as e:
                logger.error(f"on_error_changed 콜백 오류: {e}")

    def start(self):
        """
        클라이언트를 시작합니다.

        연결 루프 스레드를 시작합니다.
        """
        self.running = True

        # 연결 루프 스레드
        connection_thread = threading.Thread(target=self._connection_loop, daemon=True)
        connection_thread.start()

        logger.info(f"클라이언트 시작: {self.host}:{self.port} (디바이스: {self.device_name})")

    def stop(self):
        """
        클라이언트를 중지합니다.

        v2.1: shutdown(SHUT_RDWR) 후 close 로 _receive 의 recv 가
        OSError 대신 0byte EOF 로 반환되도록 한다.
        """
        self.running = False
        with self._conn_lock:
            self.connected = False
            if self.socket:
                try:
                    self.socket.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    self.socket.close()
                except OSError:
                    pass
                self.socket = None

        logger.info("클라이언트 종료됨")

    def _connection_loop(self):
        """
        연결 유지 루프.

        연결되지 않은 상태면 _connect()를 시도하고,
        연결된 상태면 _receive()로 메시지를 수신합니다.
        실패 시 reconnect_interval만큼 대기 후 재시도합니다.
        """
        while self.running:
            if not self.connected:
                self._connect()
            else:
                self._receive()

            # 연결이 끊어진 상태에서 재연결 대기
            if not self.connected and self.running:
                time.sleep(self.reconnect_interval)

    def _close_socket_locked(self) -> Optional[socket.socket]:
        """_conn_lock 보유 상태에서 connected=False 와 socket 참조 분리를 수행."""
        self.connected = False
        sock = self.socket
        self.socket = None
        return sock

    @staticmethod
    def _safe_close_sock(sock: Optional[socket.socket]) -> None:
        """소켓을 안전하게 shutdown/close 한다(테스트 더미 소켓 포함)."""
        if sock is None:
            return
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
        try:
            sock.close()
        except Exception:
            pass

    def _connect(self):
        """
        서버에 연결하고 v2.2 R3 mutual HMAC handshake 를 수행합니다.

        흐름:
          1. CHALLENGE 수신 (server-first)
          2. version 호환 확인
          3. RESPONSE 송신 (client_nonce + HMAC)
          4. ACK 수신 + server HMAC 검증

        성공 시 connected=True, 실패 시 소켓 정리.
        """
        with self._conn_lock:
            prev_sock = self.socket
            self.socket = None
        self._safe_close_sock(prev_sock)

        try:
            logger.info(f"서버 연결 시도: {self.host}:{self.port}")

            new_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            with self._conn_lock:
                if not self.running:
                    self._safe_close_sock(new_sock)
                    return
                self.socket = new_sock
            new_sock.settimeout(10)
            new_sock.connect((self.host, self.port))

            # 1. CHALLENGE 수신 (server-first)
            header = _recv_all(self.socket, Protocol.HEADER_SIZE)
            if len(header) < Protocol.HEADER_SIZE:
                raise ConnectionError("challenge 헤더 수신 실패")
            msg_len = Protocol.read_header(header)
            data = _recv_all(self.socket, msg_len)
            if len(data) < msg_len:
                raise ConnectionError("challenge 데이터 수신 실패")
            message = self.protocol.parse_message(data)
            if not message or message.get("type") != MSG_HANDSHAKE_CHALLENGE:
                got = message.get("type") if message else "parse-fail"
                raise ConnectionError(
                    f"v2.2 expects MSG_HANDSHAKE_CHALLENGE first, got {got!r}. "
                    f"Server is likely v2.1 or older - hard break, upgrade server to v2.2"
                )

            challenge = Protocol.parse_handshake_challenge(message.get("data"))
            if not challenge:
                raise ConnectionError("invalid challenge payload")

            # 2. version 호환 확인
            if not Protocol.is_compatible_version(challenge["server_version"]):
                raise ConnectionError(
                    f"server version {challenge['server_version']!r} "
                    f"!= client {PROTOCOL_VERSION!r} - hard break, upgrade required"
                )

            # v3.0: 서버 peer_id 학습 (Task 3 라우팅에서 서버를 타깃할 때 사용)
            self.server_peer_id = challenge["server_peer_id"]

            # 3. RESPONSE 송신 (client_nonce + HMAC + peer_id)
            client_nonce = generate_nonce()
            client_hmac = compute_handshake_hmac(
                self.auth_key, challenge["server_nonce"], client_nonce
            )
            response = self.protocol.create_handshake_response(
                client_nonce, self.device_name, client_hmac, self.peer_id,
            )
            self.socket.sendall(response)

            # 4. ACK 수신 + server HMAC 검증
            header = _recv_all(self.socket, Protocol.HEADER_SIZE)
            if len(header) < Protocol.HEADER_SIZE:
                raise ConnectionError("ACK 헤더 수신 실패")
            msg_len = Protocol.read_header(header)
            data = _recv_all(self.socket, msg_len)
            if len(data) < msg_len:
                raise ConnectionError("ACK 데이터 수신 실패")
            message = self.protocol.parse_message(data)
            if not message or message.get("type") != MSG_HANDSHAKE_ACK:
                raise ConnectionError("invalid handshake ACK")
            ack = Protocol.parse_handshake_ack(message.get("data"))
            if not ack:
                raise ConnectionError("invalid ACK payload")

            # server HMAC = HMAC(key, client_nonce || server_nonce). 양방향 키 보유 증명
            if not verify_handshake_hmac(
                self.auth_key, client_nonce, challenge["server_nonce"], ack["hmac"],
            ):
                raise ConnectionError("server HMAC verification failed - wrong key on server")

            # 연결 성공
            with self._conn_lock:
                self.connected = True
                self._ever_connected = True
                self._missed_pings = 0
                self.socket.settimeout(CLIENT_RECV_TIMEOUT)  # 수신 타임아웃 설정
            # 성공했으니 이전에 억눌렀던 disconnect 사유를 초기화 — 나중에
            # 다시 같은(또는 다른) hard break 가 나면 다시 1회 통지해야 하므로.
            self._last_notified_disconnect_reason = None
            self._set_last_error("")
            repeats, self._connect_repeats = self._connect_repeats, 0

            logger.info(
                f"서버 연결 성공 (HMAC v{PROTOCOL_VERSION}): {self.host}:{self.port} "
                f"server_peer={self.server_peer_id[:8]}… my_peer={self.peer_id[:8]}…"
                + (f" (같은 사유 재시도 {repeats}회 뒤)" if repeats else "")
            )

            # on_connected 콜백 호출
            if self.on_connected:
                try:
                    self.on_connected()
                except Exception as e:
                    logger.error(f"on_connected 콜백 오류: {e}")

        except Exception as e:
            # 빈 메시지 예외(예: 일부 timeout)는 타입명으로 — last_error 의 "" 는 "오류 없음" 이다
            error = str(e) or type(e).__name__
            # v2.1: 의식적 종료 중 connect 시도가 close 로 끊긴 경우 silent
            if self.running and error == self.last_error:
                # 5초마다 재시도하므로 같은 사유가 이어지면 첫 1회만 ERROR
                self._connect_repeats += 1
                logger.debug(f"서버 연결 실패(같은 사유 반복 {self._connect_repeats}회): {error}")
            elif self.running:
                self._connect_repeats = 0
                logger.error(f"서버 연결 실패: {error}")
            else:
                logger.debug(f"종료 중 connect 정리: {e}")
            with self._conn_lock:
                was_connected = self._ever_connected
                old_sock = self._close_socket_locked()
            self._safe_close_sock(old_sock)

            # 한 번이라도 연결된 적 있을 때 + 의식적 종료가 아닐 때만 콜백 —
            # 단, 리뷰 발견: hard break(버전 불일치)는 재시도해도 스스로 안
            # 풀리는 정적인 문제라 was_connected 게이트를 우회한다(가장 흔한
            # 실사용 트리거인 "한 번도 연결된 적 없는 첫 페어링"을 놓치지
            # 않기 위함). 대신 5초 재시도 루프가 매번 알리는 스팸을 막기 위해
            # 동일 사유는 1회만 통지.
            reason = str(e)
            if self.running:
                self._set_last_error(error)
            is_hard_break = "hard break" in reason or "version mismatch" in reason
            should_notify = was_connected or (
                is_hard_break and reason != self._last_notified_disconnect_reason
            )
            if should_notify and self.running and self.on_disconnected:
                if is_hard_break:
                    self._last_notified_disconnect_reason = reason
                try:
                    self.on_disconnected(reason=reason)
                except Exception as cb_err:
                    logger.error(f"on_disconnected 콜백 오류: {cb_err}")

    def _receive(self):
        """
        서버로부터 메시지를 수신합니다.

        헤더 수신 → _recv_all로 페이로드 수신 → parse_message → 콜백 호출.
        타임아웃 시 PING 전송, 연결 끊김 시 상태 초기화 및 소켓 정리.
        """
        with self._conn_lock:
            sock = self.socket
        if sock is None:
            with self._conn_lock:
                self.connected = False
            return

        try:
            header = _recv_all(sock, Protocol.HEADER_SIZE)
            if len(header) < Protocol.HEADER_SIZE:
                raise PeerClosed("연결 끊김")

            msg_len = Protocol.read_header(header)
            try:
                data = _recv_all(sock, msg_len)
            except socket.timeout as e:
                # 헤더 소비 이후 페이로드 타임아웃 → 스트림 desync 방지를 위해 연결 종료
                raise MidFrameTimeoutError(
                    f"페이로드 수신 타임아웃 (0/{msg_len:,} bytes)"
                ) from e
            if len(data) < msg_len:
                raise PeerClosed("데이터 수신 실패")

            self._missed_pings = 0

            message = self.protocol.parse_message(data)
            if message:
                if message.get("type") == MSG_PING:
                    # keepalive 및 서버의 중복 peer_id 능동 프로브에 전송 계층이 즉시 응답
                    self.send(MSG_PONG)
                    return
                # on_message_received 콜백 호출
                if self.on_message_received:
                    try:
                        self.on_message_received(message)
                    except Exception as e:
                        logger.error(f"on_message_received 콜백 오류: {e}")

        except socket.timeout:
            if self._missed_pings >= 2:
                logger.warning(
                    f"keepalive 무응답({self._missed_pings}회 연속 PING 타임아웃) — "
                    "half-open 연결 종료"
                )
                with self._conn_lock:
                    old_sock = self._close_socket_locked()
                self._safe_close_sock(old_sock)
                if self.running and self.on_disconnected:
                    try:
                        self.on_disconnected()
                    except Exception as cb_err:
                        logger.error(f"on_disconnected 콜백 오류: {cb_err}")
                return

            # 타임아웃(30초) 시 PING 전송하여 연결 유지 확인
            try:
                with self._conn_lock:
                    active_sock = self.socket
                if active_sock is None:
                    raise PeerClosed("소켓 없음")
                ping = self.protocol.create_message(MSG_PING)
                with self._write_lock:
                    active_sock.sendall(ping)
                self._missed_pings += 1
            except Exception:
                with self._conn_lock:
                    old_sock = self._close_socket_locked()
                self._safe_close_sock(old_sock)
                if self.running and self.on_disconnected:
                    try:
                        self.on_disconnected()
                    except Exception as cb_err:
                        logger.error(f"on_disconnected 콜백 오류: {cb_err}")

        except Exception as e:
            # v2.1: 의식적 종료 중에는 socket close → recv OSError 가 정상
            if isinstance(e, MidFrameTimeoutError) and self.running:
                logger.warning(f"프레임 중간 수신 타임아웃 — 연결 종료: {e}")
            elif self.running and is_peer_disconnect(e):
                logger.info(f"서버 연결 끊김: {e}")
            elif self.running:
                logger.error(f"수신 오류: {e}")
            else:
                logger.debug(f"종료 중 수신 정리: {e}")
            with self._conn_lock:
                old_sock = self._close_socket_locked()
            self._safe_close_sock(old_sock)

            # on_disconnected 콜백은 의식적 종료가 아닐 때만 호출 (UI 깜빡임 방지)
            if self.running and self.on_disconnected:
                try:
                    self.on_disconnected()
                except Exception as cb_err:
                    logger.error(f"on_disconnected 콜백 오류: {cb_err}")

    def send(self, msg_type: str, data: Any = None) -> bool:
        """
        서버에 메시지를 전송합니다.

        Args:
            msg_type: 메시지 타입 (MSG_* 상수)
            data: 전송할 데이터

        Returns:
            bool: 전송 성공 여부.
        """
        with self._conn_lock:
            if not self.connected or not self.socket:
                logger.warning("서버에 연결되지 않은 상태에서 전송 시도")
                return False
            sock = self.socket

        try:
            message_bytes = self.protocol.create_message(msg_type, data)
            with self._write_lock:
                sock.sendall(message_bytes)
            return True
        except Exception as e:
            if self.running:
                logger.error(f"메시지 전송 오류: {e}")
            else:
                logger.debug(f"종료 중 메시지 전송 정리: {e}")
            with self._conn_lock:
                self.connected = False
            return False

    def send_raw(self, raw_message: bytes) -> bool:
        """이미 직렬화된 메시지 바이트를 서버에 전송합니다.

        Returns:
            bool: 전송 성공 여부. 연결이 없거나 전송 오류면 False — 호출자(fetch 요청)가
                응답을 하드 타임아웃까지 기다리지 않고 바로 실패 처리하게 한다.
        """
        with self._conn_lock:
            if not self.connected or not self.socket:
                return False
            sock = self.socket

        try:
            with self._write_lock:
                sock.sendall(raw_message)
            return True
        except Exception as e:
            if self.running:
                logger.error(f"메시지(raw) 전송 오류: {e}")
            else:
                logger.debug(f"종료 중 메시지(raw) 전송 정리: {e}")
            with self._conn_lock:
                self.connected = False
            return False
