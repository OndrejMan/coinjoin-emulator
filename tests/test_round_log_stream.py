"""Use the actual pod-side reader over a pipe, with no cluster or running wallets."""

import base64
import selectors
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from websocket import ABNF

from manager.driver.kubernetes import KubernetesDriver
from manager.driver.kubernetes_file import READ_APPENDS, PodFile
from manager.engine.wasabi_engine import RoundLog, WasabiEngine
from manager.wasabi_backend_factory import BackendArchitecture


class ShellStream:
    def __init__(self, path):
        self.proc = subprocess.Popen(
            ["sh", "-c", READ_APPENDS, "read-appends", str(path)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )
        self.responses = []
        self.sock = self
        self.timeout = None

    def write_stdin(self, request):
        self.proc.stdin.write(request)
        self.proc.stdin.flush()

    def gettimeout(self):
        return self.timeout

    def settimeout(self, timeout):
        self.timeout = timeout

    def recv_data(self, *, control_frame):
        with selectors.DefaultSelector() as selector:
            selector.register(self.proc.stdout, selectors.EVENT_READ)
            assert selector.select(self.timeout), "No reply from file reader"
        line = self.proc.stdout.readline()
        self.responses.append(line)
        return ABNF.OPCODE_BINARY, b"\x01" + line.encode()

    def close(self):
        self.proc.stdin.close()
        self.proc.wait(timeout=3)
        self.proc.stdout.close()


def test_round_count_uses_one_exec_and_only_transfers_appends(tmp_path):
    log = tmp_path / "coordinator log.txt"
    first = ("Successfully broadcast the coinjoin: " + "A" * 64 + "\n").encode()
    second = ("Successfully broadcasted coinjoin transaction: " + "b" * 64 + "\n").encode()
    log.write_bytes(first)
    stream = ShellStream(log)
    driver = object.__new__(KubernetesDriver)
    driver.reuse_namespace = True
    driver.run_id = "run-42"
    driver._require_exec_ready = Mock()
    driver._exec_stream = Mock(return_value=stream)
    engine = object.__new__(WasabiEngine)
    engine.driver = driver
    engine.backend_architecture = BackendArchitecture.SPLIT
    try:
        assert engine._get_current_round() == 1
        assert engine._get_current_round() == 1
        assert stream.responses[-1].endswith(" \n")
        with log.open("ab") as output:
            output.write(second[:23])
            output.flush()
            assert engine._get_current_round() == 1
            assert base64.b64decode(stream.responses[-1].split()[2]) == second[:23]
            output.write(second[23:] + first.lower())
        assert engine._get_current_round() == 2
        log.rename(tmp_path / "previous")
        log.write_bytes(second + first + b"Successfully broadcast coinjoin: " + b"c" * 64)
        assert engine._get_current_round() == 3
        driver._require_exec_ready.assert_called_once_with(driver.resource_name("wasabi-coordinator"))
        driver._exec_stream.assert_called_once()
    finally:
        stream.close()


def test_legacy_backend_keeps_the_original_snapshot_reader():
    engine = object.__new__(WasabiEngine)
    engine.driver = Mock()
    engine.backend_architecture = BackendArchitecture.LEGACY
    engine.driver.peek.side_effect = ["first\nsecond", "first\nsecond\n"]
    assert engine._get_current_round() == 1
    assert engine._get_current_round() == 2
    engine.driver.follow_file.assert_not_called()
    assert engine.driver.peek.call_count == 2


def test_truncated_coordinator_log_discards_the_partial_line(tmp_path):
    path = tmp_path / "Logs.txt"
    path.write_bytes(b"Successfully broadcast coinjoin: " + b"a" * 60)
    stream = ShellStream(path)
    reader = PodFile(lambda: stream)
    rounds = RoundLog(reader)
    try:
        assert rounds.count() == 0
        path.write_bytes(b"aaaa\n")
        assert rounds.count() == 0
        with path.open("ab") as output:
            output.write(b"Successfully broadcast coinjoin: " + b"b" * 64 + b"\n")
        assert rounds.count() == 1
    finally:
        reader.close()


@pytest.mark.parametrize("fail", [False, True])
def test_shutdown_closes_the_stream_after_success_or_failure(fail):
    engine = object.__new__(WasabiEngine)
    engine.driver = Mock()
    engine.backend_architecture = BackendArchitecture.SPLIT
    engine.node = Mock()
    engine.node.get_block_count.return_value = 100
    engine.scenario = SimpleNamespace(rounds=1, blocks=0)
    engine.current_round = engine.current_block = 0
    log = engine.driver.follow_file.return_value
    log.read.return_value = (True, b"Successfully broadcast coinjoin: " + b"a" * 64 + b"\n")
    engine.update_invoice_payments = Mock(side_effect=RuntimeError("aborted") if fail else None)
    engine.update_postmix_spends = Mock()
    engine.update_coinjoins = Mock()
    with patch("manager.engine.wasabi_engine.sleep"):
        if fail:
            with pytest.raises(RuntimeError, match="aborted"):
                engine.run_engine()
        else:
            engine.run_engine()
    engine.shutdown_engine()
    engine.shutdown_engine()
    log.close.assert_called_once()
    assert engine._round_log is None
