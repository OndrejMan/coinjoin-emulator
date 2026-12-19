"""Cursor recovery and timeouts on the Kubernetes exec channel."""

from io import BytesIO
from unittest.mock import Mock, call, patch

import pytest
from kubernetes.stream.ws_client import WSClient
from websocket import ABNF, WebSocket, WebSocketTimeoutException

from manager.driver.kubernetes_file import PodFile


def stdout(data):
    return ABNF.OPCODE_BINARY, b"\x01" + data


def test_two_messages_already_buffered_without_fd_readiness():
    # Model SSLSocket.recv reading both messages from a single decrypted
    # record. No fd is available to poll for the second half of the line.
    buffered = BytesIO(
        b"".join(
            ABNF(fin=1, opcode=ABNF.OPCODE_BINARY, mask_value=0, data=data).format()
            for data in (b"\x0142 3 ", b"\x01YWJj\n")
        )
    )
    ws = WebSocket()
    ws.connected = True
    ws.sock = Mock()
    ws.sock.recv.side_effect = buffered.read
    ws.sock.send.side_effect = len
    with patch("kubernetes.stream.ws_client.create_websocket", return_value=ws):
        stream = WSClient(None, None, None, capture_all=True)
    assert PodFile(lambda: stream).read() == (True, b"abc")
    assert ws.gettimeout() is None


def test_interrupted_response_retries_from_last_confirmed_byte():
    first, second = Mock(), Mock()
    first.sock.recv_data.side_effect = [
        stdout(b"123 3 "),
        stdout(b"YWJj\n"),
        stdout(b"123 6 Z"),
        (ABNF.OPCODE_CLOSE, b""),
    ]
    second.sock.recv_data.return_value = stdout(b"123 6 ZGVm\n")
    reader = PodFile(Mock(side_effect=[first, second]))
    assert reader.read() == (True, b"abc")
    with pytest.raises(ConnectionError):
        reader.read()
    first.close.assert_called_once()
    assert reader.read() == (False, b"def")
    second.write_stdin.assert_called_once_with("123 3\n")
    reader.close()
    second.close.assert_called_once()


def test_short_read_does_not_advance_the_cursor():
    stream = Mock()
    stream.sock.recv_data.side_effect = [stdout(b"42 5 YQ==\n"), stdout(b"42 5 YWJjZGU=\n")]
    reader = PodFile(lambda: stream)
    with pytest.raises(OSError, match="Incomplete"):
        reader.read()
    assert reader.read() == (True, b"abcde")
    assert stream.write_stdin.call_args_list == [call("0 0\n"), call("0 0\n")]


def test_timeout_closes_session():
    stream = Mock()
    with patch("manager.driver.kubernetes_file.time.monotonic", side_effect=[0, 11]), pytest.raises(TimeoutError):
        PodFile(lambda: stream).read()
    stream.close.assert_called_once()


def test_messages_share_one_deadline_and_only_stdout_counts():
    stream = Mock()
    stream.sock.gettimeout.return_value = None
    stream.sock.recv_data.side_effect = [
        stdout(b"42 3 "),
        (ABNF.OPCODE_PING, b"\x01not stdout\n"),
        (ABNF.OPCODE_BINARY, b"\x02warning\n"),
        stdout(b"YWJj\n"),
    ]
    with patch("manager.driver.kubernetes_file.time.monotonic", side_effect=[0, 0, 1, 2, 3]):
        assert PodFile(lambda: stream).read() == (True, b"abc")
    assert stream.sock.settimeout.call_args_list == [call(10), call(9), call(8), call(7), call(None)]


@pytest.mark.parametrize(
    ("failure", "error"),
    [(WebSocketTimeoutException(), TimeoutError), ((ABNF.OPCODE_BINARY, b"\x03{}"), ConnectionError)],
)
def test_incomplete_response_closes_session_without_advancing(failure, error):
    first, second = Mock(), Mock()
    first.sock.recv_data.side_effect = [stdout(b"42 3 YWJj\n"), stdout(b"42 6 Z"), failure]
    second.sock.recv_data.return_value = stdout(b"42 6 ZGVm\n")
    reader = PodFile(Mock(side_effect=[first, second]))
    assert reader.read() == (True, b"abc")
    with pytest.raises(error):
        reader.read()
    first.close.assert_called_once()
    assert reader.read() == (False, b"def")
    second.write_stdin.assert_called_once_with("42 3\n")
