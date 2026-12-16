"""Cursor recovery and timeouts on the Kubernetes exec channel."""

from unittest.mock import Mock, call, patch

import pytest

from manager.driver.kubernetes_file import PodFile


def test_interrupted_response_retries_from_last_confirmed_byte():
    first, second = Mock(), Mock()
    first.is_open.side_effect = [True, True, True, False]
    first.read_stdout.side_effect = ["123 3 ", "YWJj\n", "123 6 Z"]
    second.read_stdout.return_value = "123 6 ZGVm\n"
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
    stream.read_stdout.side_effect = ["42 5 YQ==\n", "42 5 YWJjZGU=\n"]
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
