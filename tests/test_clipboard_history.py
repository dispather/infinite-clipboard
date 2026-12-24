"""H2/M13 회귀 — clipboard_history 동시접근 락 + 손상 파일 무음 처리.

2026-07-03 감사:
  H2: 로컬 클립보드 모니터 스레드와 네트워크 수신 스레드가 락 없이
      self.clipboard_history 를 동시에 insert/pop/저장해 손상 가능.
  M13: `--window history` 서브프로세스가 clipboard_history.json 파싱 실패를
      `except Exception: pass` 로 완전히 무음 처리 — 사용자가 손상/빈 상태를
      구분할 수 없었다.
"""

import json
import os
import threading

from config import AppConfig
from core.protocol import generate_peer_id
from main import InfiniteClipboard, _load_clipboard_history_file


def _make_app(history_size=1000):
    cfg = AppConfig(
        mode="client", auth_key="x" * 32, peer_id=generate_peer_id(),
        clipboard_history_size=history_size,
    )
    return InfiniteClipboard(cfg)


# ── H2: 동시 접근 ──────────────────────────────────────────────────────

def test_concurrent_add_to_history_no_corruption(tmp_path, monkeypatch):
    """여러 스레드가 동시에 _add_to_history 를 호출해도 예외 없이, trim 이
    일관되게 적용되고 저장된 JSON 파일이 항상 유효해야 한다."""
    app = _make_app(history_size=50)
    history_file = tmp_path / "clipboard_history.json"
    monkeypatch.setattr(app, "_get_history_file", lambda: str(history_file))

    errors = []

    def worker(n):
        try:
            for i in range(30):
                app._add_to_history("text", f"thread{n}-item{i}")
        except Exception as e:  # pragma: no cover - 실패 시에만 기록
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, f"동시 접근 중 예외 발생: {errors}"
    assert len(app.clipboard_history) <= 50, (
        f"H2 회귀 — trim 이 깨져 history_size 초과: {len(app.clipboard_history)}"
    )
    # 파일이 항상 유효한 JSON 이어야 함 (쓰기 도중 리스트가 바뀌어 깨지지 않았는지)
    with open(history_file, "r", encoding="utf-8") as f:
        on_disk = json.load(f)
    assert isinstance(on_disk, list)
    assert len(on_disk) == len(app.clipboard_history)


def test_add_to_history_uses_lock_for_mutation_and_save(tmp_path, monkeypatch):
    """_save_history_file 호출이 _history_lock 보유 중에 일어나는지 직접 확인."""
    app = _make_app()
    history_file = tmp_path / "clipboard_history.json"
    monkeypatch.setattr(app, "_get_history_file", lambda: str(history_file))

    observed_locked = []
    original_save = app._save_history_file

    def spy_save():
        # Lock.locked() 는 이 스레드가 보유 중인지까지는 구분 못 하지만, 최소한
        # "락이 걸려 있는 상태"에서 저장이 일어나는지는 확인 가능.
        observed_locked.append(app._history_lock.locked())
        return original_save()

    app._save_history_file = spy_save
    app._add_to_history("text", "hello")

    assert observed_locked == [True], (
        "H2 회귀 — _save_history_file 이 _history_lock 없이 호출됨"
    )


# ── M13: 손상 파일 처리 ────────────────────────────────────────────────

def test_load_history_missing_file_returns_empty_not_corrupted(tmp_path):
    history_file = tmp_path / "clipboard_history.json"
    history, corrupted = _load_clipboard_history_file(history_file)
    assert history == []
    assert corrupted is False


def test_load_history_valid_file_returns_list(tmp_path):
    history_file = tmp_path / "clipboard_history.json"
    history_file.write_text(json.dumps([{"type": "text", "content": "hi"}]), encoding="utf-8")
    history, corrupted = _load_clipboard_history_file(history_file)
    assert history == [{"type": "text", "content": "hi"}]
    assert corrupted is False


def test_load_history_corrupted_json_backs_up_and_flags(tmp_path):
    history_file = tmp_path / "clipboard_history.json"
    history_file.write_text("{ not valid json at all", encoding="utf-8")

    history, corrupted = _load_clipboard_history_file(history_file)

    assert history == []
    assert corrupted is True, "M13 회귀 — 손상을 UI 에 알리지 못함"
    backups = list(tmp_path.glob("clipboard_history.json.corrupt-*"))
    assert len(backups) == 1, "M13 회귀 — 손상된 원본이 백업되지 않음"
    assert backups[0].read_text(encoding="utf-8") == "{ not valid json at all"


def test_load_history_wrong_shape_treated_as_corrupted(tmp_path):
    """리스트가 아닌 형태(예: dict)도 손상으로 취급해야 나중에 UI 렌더링에서
    터지지 않는다."""
    history_file = tmp_path / "clipboard_history.json"
    history_file.write_text(json.dumps({"unexpected": "shape"}), encoding="utf-8")

    history, corrupted = _load_clipboard_history_file(history_file)

    assert history == []
    assert corrupted is True


# ── 2026-09-28 UX 검토 A4: 같은 텍스트 재복사 시 중복 대신 맨 위로 ─────────

def test_same_text_moves_to_top_instead_of_duplicating(tmp_path, monkeypatch):
    """이력 창이 파일을 실시간 반영하게 되면서(A4), 이력 항목 클릭(재복사) →
    모니터가 새 복사로 감지 → 같은 텍스트가 맨 위에 또 쌓이는 게 눈앞에 보이게 됐다."""
    app = _make_app(history_size=50)
    monkeypatch.setattr(app, "_get_history_file", lambda: str(tmp_path / "h.json"))
    app._add_to_history("text", "alpha")
    app._add_to_history("text", "beta")
    app._add_to_history("text", "alpha")
    texts = [e["content"] for e in app.clipboard_history]
    assert texts == ["alpha", "beta"], texts


def test_non_text_entries_are_not_deduplicated(tmp_path, monkeypatch):
    app = _make_app(history_size=50)
    monkeypatch.setattr(app, "_get_history_file", lambda: str(tmp_path / "h.json"))
    app._add_to_history("image", "base64data")
    app._add_to_history("image", "base64data")
    assert len(app.clipboard_history) == 2


# ── 2026-09-28 UX 검토 B1/B5: 트레이 상태 스냅샷 ─────────────────────────

def test_status_snapshot_and_last_received_only_for_receive(tmp_path):
    app = _make_app()
    snap = app.status_snapshot()
    assert snap["mode"] == "client" and snap["last_received"] is None
    assert snap["active"] == [] and snap["client_error"] == ""

    app._track_transfer("t-send", "out.txt", 10, "send")
    assert app.status_snapshot()["active"] == [{"filename": "out.txt", "direction": "send"}]
    app._finish_transfer("t-send")
    assert app.last_received is None, "보낸 전송은 '최근 받음' 이 아니다"

    app._track_transfer("t-recv", "in.png", 20, "receive")
    app._finish_transfer("t-recv")
    last = app.status_snapshot()["last_received"]
    assert last["name"] == "in.png" and last["size"] == 20
    assert app.status_snapshot()["active"] == []


# ── history-lost-on-restart: 재시작 뒤 이력 유지 ─────────────────────────

def test_history_survives_restart(tmp_path, monkeypatch):
    """재시작(새 인스턴스) 뒤 첫 새 항목이 이전 이력을 덮어쓰지 않는다.

    과거: self.clipboard_history = [] 로 시작 → 첫 _add_to_history 가 파일을
    1개짜리로 덮음(a5000 실측 30,890 B → 428 B, v3.0.15~17 업데이트 재시작마다).
    """
    history_file = tmp_path / "clipboard_history.json"

    first = _make_app(history_size=5)
    monkeypatch.setattr(first, "_get_history_file", lambda: str(history_file))
    for t in ("one", "two", "three"):
        first._add_to_history("text", t)

    second = _make_app(history_size=5)
    monkeypatch.setattr(second, "_get_history_file", lambda: str(history_file))
    second._restore_clipboard_history()
    second._add_to_history("text", "four")

    saved = json.loads(history_file.read_text(encoding="utf-8"))
    assert [e["content"] for e in saved] == ["four", "three", "two", "one"]


def test_history_restore_respects_size_and_skips_garbage(tmp_path, monkeypatch):
    history_file = tmp_path / "clipboard_history.json"
    entries = [{"type": "text", "content": f"t{i}", "id": str(i)} for i in range(10)]
    history_file.write_text(json.dumps(entries + ["junk", {"no_type": 1}]), encoding="utf-8")

    app = _make_app(history_size=4)
    monkeypatch.setattr(app, "_get_history_file", lambda: str(history_file))
    app._restore_clipboard_history()
    assert [e["content"] for e in app.clipboard_history] == ["t0", "t1", "t2", "t3"]


def test_start_restores_history_before_network(tmp_path, monkeypatch):
    """start() 가 네트워크보다 먼저 이력을 복원한다(첫 수신 항목이 덮기 전)."""
    history_file = tmp_path / "clipboard_history.json"
    history_file.write_text(json.dumps([{"type": "text", "content": "old"}]), encoding="utf-8")
    app = _make_app()
    monkeypatch.setattr(app, "_get_history_file", lambda: str(history_file))
    monkeypatch.setattr(app, "_cleanup_staging", lambda notify=False: None)
    monkeypatch.setattr(app, "_restore_receivables", lambda: None)
    # start() 의 나머지(트레이·스레드)는 여기서 멈춘다
    monkeypatch.setattr(app, "_start_client", lambda: (_ for _ in ()).throw(SystemExit))
    try:
        app.start()
    except SystemExit:
        pass
    assert [e["content"] for e in app.clipboard_history] == ["old"]


# ── lazy-receive-history-and-filename: 원격 수신 이력 기록 + 파일명 표시 ──

def test_files_history_stores_file_names_and_preview(tmp_path, monkeypatch):
    app = _make_app(history_size=50)
    history_file = tmp_path / "clipboard_history.json"
    monkeypatch.setattr(app, "_get_history_file", lambda: str(history_file))

    app._add_to_history("files", ["/tmp/docs/report.pdf"])
    e1 = app.clipboard_history[0]
    assert e1["preview"] == "report.pdf"
    assert e1["file_names"] == ["report.pdf"]
    assert e1["file_count"] == 1

    app._add_to_history("files", [r"C:\Users\alice\doc.pdf"])
    e2 = app.clipboard_history[0]
    assert e2["preview"] == "doc.pdf"
    assert e2["file_names"] == ["doc.pdf"]

    app._lang = "ko"  # 기본값은 OS 언어라 영어 CI 에서 문구가 달라진다
    many = [f"/tmp/dir/f{i}.txt" for i in range(7)]
    app._add_to_history("files", many)
    e3 = app.clipboard_history[0]
    assert e3["file_count"] == 7
    assert e3["file_names"] == ["f0.txt", "f1.txt", "f2.txt", "f3.txt", "f4.txt"]
    assert e3["preview"] == "f0.txt 외 6개"

    app._lang = "en"
    app._add_to_history("files", ["/tmp/a.txt", "/tmp/b.txt", "/tmp/c.txt"])
    e4 = app.clipboard_history[0]
    assert e4["preview"] == "a.txt +2 more"


def test_provider_fetch_records_file_and_image_to_history(tmp_path, monkeypatch):
    from core.lazy_clipboard import FetchedContent, KIND_FILE, KIND_IMAGE

    app = _make_app(history_size=50)
    app.config.fetch_grace_seconds = 0
    history_file = tmp_path / "clipboard_history.json"
    monkeypatch.setattr(app, "_get_history_file", lambda: str(history_file))

    staged = tmp_path / "staged.txt"
    staged.write_text("hello", encoding="utf-8")

    monkeypatch.setattr(
        app,
        "_fetch_offer",
        lambda oid: FetchedContent(kind=KIND_FILE, paths=[str(staged)]),
    )
    res_file = app._provider_fetch("offer-file-1")
    assert res_file.paths == [str(staged)]

    monkeypatch.setattr(
        app,
        "_fetch_offer",
        lambda oid: FetchedContent(kind=KIND_IMAGE, data=b"png-bytes"),
    )
    res_img = app._provider_fetch("offer-img-1")
    assert res_img.data == b"png-bytes"

    saved = json.loads(history_file.read_text(encoding="utf-8"))
    assert len(saved) == 2
    assert saved[0]["type"] == "image"
    assert saved[0]["offer_id"] == "offer-img-1"
    assert saved[1]["type"] == "files"
    assert saved[1]["preview"] == "staged.txt"
    assert saved[1]["file_names"] == ["staged.txt"]
    assert saved[1]["offer_id"] == "offer-file-1"


def test_receive_offer_records_history_only_on_success_and_dedups_by_offer_id(tmp_path, monkeypatch):
    from core.lazy_clipboard import FetchedContent, KIND_FILE
    from main import FetchFailure

    app = _make_app(history_size=50)
    app.config.fetch_grace_seconds = 0
    app.config.download_path = str(tmp_path / "downloads")
    history_file = tmp_path / "clipboard_history.json"
    monkeypatch.setattr(app, "_get_history_file", lambda: str(history_file))

    # 1) fetch 실패 시 이력에 기록되지 않음
    with app._offer_lock:
        app.receivable_offers["offer-fail"] = {"offer_id": "offer-fail", "name": "fail.txt"}
    monkeypatch.setattr(
        app,
        "_fetch_offer",
        lambda oid: (_ for _ in ()).throw(FetchFailure("offline", "disconnected")),
    )
    app._receive_offer("offer-fail")
    assert app.clipboard_history == []

    # 2) 로컬 저장 실패(save_error) 시 이력에 기록되지 않음
    staged = tmp_path / "memo.txt"
    staged.write_text("memo", encoding="utf-8")
    with app._offer_lock:
        app.receivable_offers["offer-save-err"] = {"offer_id": "offer-save-err", "name": "memo.txt"}
    monkeypatch.setattr(
        app,
        "_fetch_offer",
        lambda oid: FetchedContent(kind=KIND_FILE, paths=[str(staged)]),
    )
    with monkeypatch.context() as m:
        m.setattr(os, "makedirs", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("disk full")))
        app._receive_offer("offer-save-err")
    assert app.clipboard_history == []

    # 3) 성공 시 기록 + 동일 offer_id 재수신 시 중복 대신 맨 위로 이동
    app._provider_fetch("offer-1")
    app._add_to_history("text", "between")
    with app._offer_lock:
        app.receivable_offers["offer-1"] = {"offer_id": "offer-1", "name": "memo.txt"}
    app._receive_offer("offer-1")

    assert [e["preview"] for e in app.clipboard_history] == ["memo.txt", "between"]
    assert app.clipboard_history[0]["offer_id"] == "offer-1"

    # 4) 서로 다른 offer_id 는 별도 항목 유지
    staged2 = tmp_path / "other.txt"
    staged2.write_text("other", encoding="utf-8")
    monkeypatch.setattr(
        app,
        "_fetch_offer",
        lambda oid: FetchedContent(kind=KIND_FILE, paths=[str(staged2)]),
    )
    with app._offer_lock:
        app.receivable_offers["offer-2"] = {"offer_id": "offer-2", "name": "other.txt"}
    app._receive_offer("offer-2")
    assert [e["preview"] for e in app.clipboard_history] == ["other.txt", "memo.txt", "between"]
