"""2026-09-28 UX 검토 A5 — 이력 미리보기 가짜 말줄임 회귀.

image/files 항목은 content 가 "[image]" 같은 표식이라 한국어 preview "[이미지]" 보다
글자 수가 많아, 잘린 것으로 오판돼 "[이미지] …" 로 표시됐다.
"""

from ui.history_window import _prepare_preview


def test_image_entry_has_no_ellipsis():
    entry = {"type": "image", "content": "[image]", "preview": "[이미지]"}
    assert _prepare_preview(entry) == "[이미지]"


def test_files_entry_has_no_ellipsis():
    entry = {"type": "files", "content": "[files]", "preview": "[파일 3개]"}
    assert _prepare_preview(entry) == "[파일 3개]"


def test_multiline_text_still_marked_truncated():
    entry = {"type": "text", "content": "첫 줄\n둘째 줄", "preview": "첫 줄\n둘째 줄"}
    assert _prepare_preview(entry) == "첫 줄 …"


def test_short_text_unchanged():
    entry = {"type": "text", "content": "hello", "preview": "hello"}
    assert _prepare_preview(entry) == "hello"


def test_files_entry_with_single_filename():
    entry = {
        "type": "files",
        "content": "[files]",
        "preview": "report.pdf",
        "file_count": 1,
        "file_names": ["report.pdf"],
    }
    assert _prepare_preview(entry, "ko") == "report.pdf"
    assert _prepare_preview(entry, "en") == "report.pdf"


def test_files_entry_with_multiple_and_capped_filenames():
    entry = {
        "type": "files",
        "content": "[files]",
        "preview": "f0.txt 외 6개",
        "file_count": 7,
        "file_names": ["f0.txt", "f1.txt", "f2.txt", "f3.txt", "f4.txt"],
    }
    assert _prepare_preview(entry, "ko") == "f0.txt 외 6개"
    assert _prepare_preview(entry, "en") == "f0.txt +6 more"


def test_legacy_files_entry_without_file_names_falls_back():
    entry = {"type": "files", "content": "[files]", "preview": "[파일 1개]"}
    assert _prepare_preview(entry, "ko") == "[파일 1개]"
    assert _prepare_preview(entry, "en") == "[1 files]"
