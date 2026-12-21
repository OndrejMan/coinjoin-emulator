"""Incremental reads over one Kubernetes exec session in a Wasabi pod."""

import base64
import time
from collections.abc import Callable
from contextlib import suppress
from typing import TYPE_CHECKING

from websocket import ABNF, WebSocketTimeoutException

if TYPE_CHECKING:
    from kubernetes.stream import WSClient

# Kubernetes exec (v4.channel.k8s.io) prefixes each message with a channel byte.
STDOUT = 1
STATUS = 3

# These images have GNU coreutils. Keep the file name out of the program and
# snapshot the length on the open descriptor, even if the logger rotates it.
# One response per request, including an empty payload when nothing changed.
# Base64 keeps offsets byte-exact across websocket frames and partial UTF-8.
READ_APPENDS = r"""
set -eu
file=$1
while read -r previous offset; do
    exec 3<"$file"
    info=$(stat -Lc '%i %s' /proc/self/fd/3)
    inode=${info% *}
    size=${info#* }
    if [ "$previous" != "$inode" ] || [ "$size" -lt "$offset" ]; then offset=0; fi
    printf '%s %s ' "$inode" "$size"
    if [ "$size" -gt "$offset" ]; then
        dd bs=65536 iflag=skip_bytes,count_bytes skip="$offset" count="$((size-offset))" status=none <&3 | base64 -w 0
    fi
    exec 3<&-
    printf '\n'
done
"""


class PodFile:
    """Keep the last confirmed cursor across disconnects. The caller owns retry pacing."""

    def __init__(self, connect: Callable[[], "WSClient"]) -> None:
        self._connect = connect
        self._stream: WSClient | None = None
        self._inode = 0
        self._offset = 0

    def close(self) -> None:
        if self._stream is not None:
            with suppress(Exception):
                self._stream.close()
            self._stream = None

    def _response(self) -> str:
        if self._stream is None:
            self._stream = self._connect()
        stream = self._stream
        stream.write_stdin(f"{self._inode} {self._offset}\n")
        deadline = time.monotonic() + 10
        # WSClient.read_stdout polls the fd before each message. A second
        # message in the same TLS record can already be in OpenSSL's buffer
        # with no fd readiness. Receive directly on this dedicated exec socket.
        sock = stream.sock
        previous = sock.gettimeout()
        line = bytearray()
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Timed out reading the Wasabi round log")
                sock.settimeout(remaining)
                opcode, payload = sock.recv_data(control_frame=True)
                if opcode == ABNF.OPCODE_CLOSE:
                    raise ConnectionError("Wasabi round log stream closed before the response")
                if opcode not in (ABNF.OPCODE_BINARY, ABNF.OPCODE_TEXT) or not payload:
                    continue
                if payload[0] == STATUS:
                    raise ConnectionError("Wasabi round log command ended before the response")
                if payload[0] == STDOUT:
                    line.extend(payload[1:])
                    if line.endswith(b"\n"):
                        return line[:-1].decode("ascii")
        except WebSocketTimeoutException as error:
            raise TimeoutError("Timed out reading the Wasabi round log") from error
        finally:
            sock.settimeout(previous)

    def read(self) -> tuple[bool, bytes]:
        """Return (new file, appended bytes). Never commit a partial response."""
        try:
            line = self._response()
            identity, length, encoded = line.split(" ", 2)
            inode, size = int(identity), int(length)
            reset = inode != self._inode or size < self._offset
            data = base64.b64decode(encoded, validate=True)
            if len(data) != size - (0 if reset else self._offset):
                raise OSError("Incomplete Wasabi round log response")
            self._inode, self._offset = inode, size
            return reset, data
        except Exception:
            self.close()
            raise
