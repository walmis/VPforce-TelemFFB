"""TelemFFB lets go of BMS's shared memory.

Windows keeps a named shared memory area alive while any program holds it
open.  The BMS listener never closed its handles, so after BMS exited the
area stayed, frozen at the last flight: every listener restart connected
to it again, loaded the aircraft from the stale frame and started its
effects, about every five seconds until TelemFFB was restarted.
"""
import sys
import threading
import time
from unittest import mock

import pytest

# The telemetry package pulls in simconnect, which leaves a file handle open
# that the collector later reports; see test_listener_shutdown.py.
pytestmark = [
    pytest.mark.unit,
    pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning"),
]

windows_only = pytest.mark.skipif(sys.platform != "win32",
                                  reason="BMSSharedMemory uses the Win32 API")


class FakeKernel32:
    """Hands out handles and views, and tracks which are still open."""

    def __init__(self, missing=(), map_fails=False):
        self._missing = set(missing)
        self._map_fails = map_fails
        self._next = 100
        self.open_handles = set()
        self.open_views = set()

    def _new(self):
        self._next += 1
        return self._next

    def OpenFileMappingW(self, access, inherit, name):
        if name in self._missing:
            return 0
        handle = self._new()
        self.open_handles.add(handle)
        return handle

    def MapViewOfFile(self, handle, access, high, low, size):
        if self._map_fails:
            raise OSError("mapping failed")
        view = self._new()
        self.open_views.add(view)
        return view

    def UnmapViewOfFile(self, view):
        self.open_views.discard(view)
        return True

    def CloseHandle(self, handle):
        self.open_handles.discard(handle)
        return True


def shared_memory(kernel32):
    from telemffb.telem.BMSSharedMem import BMSSharedMemory
    memory = BMSSharedMemory()
    memory.kernel32 = kernel32
    return memory


@windows_only
class TestTheSharedMemoryIsReleased:
    def test_disconnect_closes_everything(self):
        kernel32 = FakeKernel32()
        memory = shared_memory(kernel32)
        assert memory.connect()
        memory.disconnect()
        assert not kernel32.open_handles and not kernel32.open_views

    def test_a_reconnect_closes_the_previous_connection(self):
        kernel32 = FakeKernel32()
        memory = shared_memory(kernel32)
        memory.connect()
        first = set(kernel32.open_handles)
        memory.connect()
        assert not first & kernel32.open_handles

    def test_a_failed_connect_keeps_nothing_open(self):
        """Without FlightData there is no connection, but the other areas
        may have opened."""
        kernel32 = FakeKernel32(missing={"FalconSharedMemoryArea"})
        memory = shared_memory(kernel32)
        assert not memory.connect()
        assert not kernel32.open_handles and not kernel32.open_views

    def test_an_error_while_connecting_returns(self):
        """The error path disconnects while connect() holds the lock."""
        memory = shared_memory(FakeKernel32(map_fails=True))
        result = []
        thread = threading.Thread(target=lambda: result.append(memory.connect()), daemon=True)
        thread.start()
        thread.join(2)
        assert result == [False]


def bms_parser(memory):
    from telemffb.telem.BMSTelemManager import BMSManager
    parser = BMSManager.__new__(BMSManager)
    parser.bms_memory = memory
    parser._connected = False
    parser._connection_attempts = 1          # keep it from logging
    parser.stop_event = threading.Event()
    parser.stop_event.set()                  # no backoff wait
    return parser


class TestTheListenerReleasesIt:
    def test_a_stopped_listener_closes_its_parser(self):
        from telemffb.telem.SharedMemThread import SharedMemThread
        parser = mock.Mock()
        parser.process_packet.return_value = b""
        thread = SharedMemThread(telemetry=object(), telem_parser=parser)
        thread.start()
        time.sleep(0.1)
        thread.quit()
        thread.join(2)
        parser.close.assert_called_once_with()

    def test_closing_the_bms_parser_disconnects(self):
        memory = mock.Mock()
        bms_parser(memory).close()
        memory.disconnect.assert_called_once_with()

    def test_a_read_error_disconnects(self):
        memory = mock.Mock()
        memory.get_flight_data.side_effect = OSError("gone")
        parser = bms_parser(memory)
        parser._connected = True
        parser.process_packet(b"")
        memory.disconnect.assert_called_once_with()
        assert not parser._connected


class TestItConnectsOnlyWhileBmsRuns:
    @pytest.mark.parametrize("running, connects", [(False, False), (True, True), (None, True)])
    def test_connect(self, running, connects):
        """None: the process list could not be read, so it tries as before."""
        memory = mock.Mock()
        memory.connect.return_value = True
        from telemffb.telem.TelemManager import TelemManager
        with mock.patch.object(TelemManager, "sim_process_running", return_value=running):
            bms_parser(memory)._try_connect()
        assert memory.connect.called is connects


class TestSimProcessRunning:
    def _processes(self, *names):
        return [mock.Mock(info={'name': n}) for n in names]

    def test_found_whatever_the_case(self):
        from telemffb.telem.TelemManager import TelemManager
        with mock.patch("telemffb.telem.TelemManager.psutil.process_iter",
                        return_value=self._processes("explorer.exe", "FALCON BMS.EXE")):
            assert TelemManager.sim_process_running("BMS") is True

    def test_not_found(self):
        from telemffb.telem.TelemManager import TelemManager
        with mock.patch("telemffb.telem.TelemManager.psutil.process_iter",
                        return_value=self._processes("explorer.exe", None)):
            assert TelemManager.sim_process_running("BMS") is False

    def test_unknown_when_the_list_cannot_be_read(self):
        from telemffb.telem.TelemManager import TelemManager
        with mock.patch("telemffb.telem.TelemManager.psutil.process_iter",
                        side_effect=OSError("denied")):
            assert TelemManager.sim_process_running("BMS") is None

    def test_unknown_for_a_sim_without_a_process(self):
        from telemffb.telem.TelemManager import TelemManager
        assert TelemManager.sim_process_running("NOSUCHSIM") is None
