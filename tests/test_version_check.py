"""FetchLatestVersion (telemffb/utils/network.py): a version manifest that
cannot be fetched (site down, unreachable, timed out, garbage) is reported
as ``unavailable`` with a one-line warning - no traceback, no error - while
an unexpected failure is still logged as an error."""
import io
import logging
import os
import socket
import sys
import urllib.error

import pytest

pytest.importorskip("PyQt6")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication

from telemffb.utils import integration, network
from telemffb.utils.network import FetchLatestVersion

pytestmark = pytest.mark.unit

URL = "https://vpforcecontrols.com/downloads/TelemFFB/latest.json"


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def run_check(qapp, monkeypatch):
    """Run one check synchronously as a frozen release build would, with
    the manifest fetch replaced by ``fetch``; returns (results, errors)."""
    monkeypatch.setattr(FetchLatestVersion, "start", lambda self: None)
    monkeypatch.setattr(integration, "get_version", lambda: "1.2.3")
    monkeypatch.setattr(sys, "frozen", True, raising=False)

    def _run(fetch):
        monkeypatch.setattr(network, "fetch_json_url", fetch)
        results, errors = [], []
        worker = FetchLatestVersion(lambda v, u: results.append((v, u)), errors.append)
        worker.run()
        return results, errors

    return _run


def _raise(exc):
    def fetch(*_args, **_kwargs):
        raise exc
    return fetch


@pytest.mark.parametrize("exc, reason", [
    (urllib.error.HTTPError(URL, 521, "<none>", {}, io.BytesIO(b"")), "HTTP 521"),
    (urllib.error.URLError(socket.gaierror(11001, "getaddrinfo failed")), "connection failed"),
    (urllib.error.URLError(socket.timeout("timed out")), "timed out"),
    (TimeoutError("timed out"), "timed out"),
    (ValueError("Expecting value"), "unexpected response"),
])
def test_fetch_failure_is_unavailable_and_quiet(run_check, caplog, exc, reason):
    with caplog.at_level(logging.DEBUG):
        results, errors = run_check(_raise(exc))

    assert results == [("unavailable", "unavailable")]
    assert errors == []
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "New version check unavailable" in warnings[0].getMessage()
    assert reason in warnings[0].getMessage()
    assert warnings[0].exc_info is None


def test_manifest_missing_keys_is_unavailable(run_check):
    results, errors = run_check(lambda *_a, **_k: {"unexpected": 1})
    assert results == [("unavailable", "unavailable")]
    assert errors == []


def test_newer_version_still_reported(run_check):
    results, errors = run_check(lambda *_a, **_k: {"version": "1.2.4", "filename": "x.zip"})
    assert results == [("1.2.4", "https://vpforcecontrols.com/downloads/TelemFFB/x.zip")]
    assert errors == []


def test_up_to_date_still_reported(run_check):
    results, _errors = run_check(lambda *_a, **_k: {"version": "1.2.3", "filename": "x.zip"})
    assert results == [("uptodate", "uptodate")]


def test_unexpected_failure_still_logged_as_error(run_check, caplog):
    with caplog.at_level(logging.DEBUG):
        results, errors = run_check(_raise(RuntimeError("bug")))
    assert errors == ["bug"]
    assert results == [("error", "error")]
    assert [r for r in caplog.records if r.levelno >= logging.ERROR]
