"""UI 창 ↔ 메인 프로세스 간 JSON IPC 요청 파일 원자적 쓰기 유틸리티."""

from __future__ import annotations

import json
import os
import tempfile


def append_ipc_requests(req_file: str, new_items: list) -> None:
    """요청 목록 JSON 파일에 항목을 중복 없이 추가해 원자적으로 교체한다.

    기존 파일이 없거나 손상됐으면 빈 목록에서 시작한다. 임시 파일에 기록 후
    flush + fsync + os.replace 로 교체해 메인 폴링 스레드가 반쯤 쓰인 JSON 을
    읽지 않도록 한다.
    """
    requests: list = []
    try:
        with open(req_file, "r", encoding="utf-8") as f:
            loaded = json.load(f)
        if isinstance(loaded, list):
            requests = loaded
    except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError, ValueError):
        pass

    for item in new_items:
        if item not in requests:
            requests.append(item)

    dir_name = os.path.dirname(os.path.abspath(req_file))
    os.makedirs(dir_name, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=dir_name, prefix=".tmp-", suffix=".tmp")
    f = None
    try:
        f = os.fdopen(fd, "w", encoding="utf-8")
        with f:
            json.dump(requests, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, req_file)
    except Exception:
        if f is None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
