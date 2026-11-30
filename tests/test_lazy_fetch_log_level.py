"""lazy provider 의 fetch 콜백 예외 로그 수준 회귀 테스트.

2026-11-30 Windows 3.0.23: 등록 직후 OS 셸 peek 이 grace 가드(`_GracePeek`)로 거부된
정상 경로가 «Windows lazy fetch 실패 — 미제공(→fallback): <offer_id>» WARNING 으로
남아 오류 수집에 결함처럼 올라갔다(예외 문자열이 offer_id 뿐이라 원인도 안 보였다).

계약: GracePeek 은 INFO(정상 보류), 나머지 예외는 WARNING + 예외 타입명.
Windows/macOS provider 는 이 환경에서 import 되지 않으므로, 네 provider 가 공통
헬퍼를 쓰는지는 소스로 확인한다.
"""

import logging
import os

import pytest

from core.lazy_clipboard import GracePeek, fetch_error_text, log_fetch_exception

_LOGGER = "test.lazy_fetch_log"
_OFFER_ID = "0f1e2d3c-4b5a-4987-a6b5-c4d3e2f1a0b9"


def _records(caplog):
    return [r for r in caplog.records if r.name == _LOGGER]


def test_grace_peek_logs_info_not_warning(caplog):
    from main import _GracePeek

    assert issubclass(_GracePeek, GracePeek)
    log = logging.getLogger(_LOGGER)
    with caplog.at_level(logging.DEBUG, logger=_LOGGER):
        log_fetch_exception(log, "Windows", "미제공", _GracePeek(_OFFER_ID))
    recs = _records(caplog)
    assert len(recs) == 1
    assert recs[0].levelno == logging.INFO, "grace peek 은 정상 보류 — WARNING 이면 오류 수집에 오른다"
    assert "실패" not in recs[0].getMessage()


@pytest.mark.parametrize("exc", [KeyError(_OFFER_ID), RuntimeError("boom")])
def test_real_failure_logs_warning_with_type(caplog, exc):
    log = logging.getLogger(_LOGGER)
    with caplog.at_level(logging.DEBUG, logger=_LOGGER):
        log_fetch_exception(log, "Windows", "미제공", exc)
    recs = _records(caplog)
    assert len(recs) == 1
    assert recs[0].levelno == logging.WARNING
    msg = recs[0].getMessage()
    assert msg.startswith("Windows lazy fetch 실패 — 미제공(→fallback): ")
    assert type(exc).__name__ + ":" in msg, "예외 타입명이 로그에 남아야 원인을 가린다"


def test_fetch_error_text_names_type():
    assert fetch_error_text(KeyError("x")) == "KeyError: 'x'"


@pytest.mark.parametrize("name", ["lazy_win", "lazy_mac", "lazy_x11", "lazy_wayland"])
def test_every_provider_uses_shared_logger(name):
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "core", f"{name}.py")
    with open(path, encoding="utf-8") as f:
        src = f.read()
    assert "log_fetch_exception(logger," in src, f"{name}: fetch 예외를 공통 헬퍼로 로그해야 함"
    assert "lazy fetch 실패" not in src, f"{name}: 직접 쓴 실패 WARNING 이 남아 있음(GracePeek 도 WARNING 이 됨)"
