"""Loopback TCP test double for an MSR2 behind a serial-to-TCP bridge.

Real sockets on 127.0.0.1, real MSR2 framing (the product's own encoders),
scriptable faults: latency, 1-byte fragments, stale bytes on connect or after
a request, drops/resets at chosen points, silence.  No hardware, no network
beyond loopback.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import socket
import struct
import threading
import time

from open_dachs_manager.transport import (
    _pop_complete_frame, encode_ack, encode_data, parse_frame,
)

DEFAULT_BLOCK = bytes(70)


@dataclass
class Ctx:
    conn: int      # 1-based connection number
    index: int     # 1-based data-frame number within this connection
    payload: bytes


@dataclass
class FakeMSR2Bridge:
    blocks: dict = field(default_factory=dict)
    ram: dict = field(default_factory=lambda: {0x0EA1: 0x40, 0x1B5A: 0, 0x0F0E: 1234})
    latency: object = 0.0           # seconds or callable(index) -> seconds
    chunk: int = 0                  # >0: send replies in pieces of this size
    chunk_pause: float = 0.003
    greeting: bytes = b""           # sent right after accept (stale UART bytes)
    script: object = None           # callable(Ctx) -> action | None

    def __post_init__(self):
        self.listener = None
        self.port = 0
        self.connections = 0
        self.frames: list[tuple[int, bytes]] = []
        self._sockets: list[socket.socket] = []
        self._threads: list[threading.Thread] = []
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._seq = 0

    # -- lifecycle ---------------------------------------------------------
    def start(self, port: int = 0):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", port))
        listener.listen(8)
        listener.settimeout(0.1)
        self.listener = listener
        self.port = listener.getsockname()[1]
        thread = threading.Thread(target=self._accept_loop, daemon=True)
        thread.start()
        self._threads.append(thread)
        return self

    @property
    def url(self) -> str:
        return f"socket://127.0.0.1:{self.port}"

    def stop(self):
        self._stop.set()
        self.refuse()
        self.kick()
        for thread in self._threads:
            thread.join(1.0)

    def refuse(self):
        """Stop listening: new connection attempts are refused."""
        listener, self.listener = self.listener, None
        if listener is not None:
            listener.close()

    def kick(self, reset: bool = False):
        """Drop every current connection (FIN, or RST with reset=True)."""
        with self._lock:
            sockets, self._sockets = self._sockets, []
        for sock in sockets:
            self._drop(sock, reset)

    @staticmethod
    def _drop(sock, reset=False):
        try:
            if reset:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        sock.close()

    # -- observation -------------------------------------------------------
    @staticmethod
    def is_mutating(payload: bytes) -> bool:
        if len(payload) <= 1:
            return False
        return not (payload[0] == 0x02 and len(payload) == 4)

    def mutating_frames(self) -> list[bytes]:
        return [payload for _conn, payload in self.frames if self.is_mutating(payload)]

    def payloads(self) -> list[bytes]:
        return [payload for _conn, payload in self.frames]

    # -- serving -----------------------------------------------------------
    def _accept_loop(self):
        while not self._stop.is_set():
            listener = self.listener
            if listener is None:
                time.sleep(0.01)
                continue
            try:
                conn, _addr = listener.accept()
            except (socket.timeout, OSError):
                continue
            with self._lock:
                self.connections += 1
                number = self.connections
                self._sockets.append(conn)
            thread = threading.Thread(target=self._serve, args=(conn, number), daemon=True)
            thread.start()
            self._threads.append(thread)

    def _send(self, conn, raw: bytes, index: int):
        delay = self.latency(index) if callable(self.latency) else self.latency
        if delay:
            time.sleep(delay)
        if self.chunk > 0:
            for start in range(0, len(raw), self.chunk):
                conn.sendall(raw[start:start + self.chunk])
                time.sleep(self.chunk_pause)
        else:
            conn.sendall(raw)

    def _reply_payload(self, payload: bytes) -> bytes:
        if len(payload) == 1:
            return b"\x00" + self.blocks.get(payload[0], DEFAULT_BLOCK)
        if payload[0] == 0x7E and len(payload) == 6:
            return b"\xfe\x00" if payload[5] == 0 else bytes([0xFE, payload[5]])
        if payload[0] == 0x02 and len(payload) == 4:
            address = (payload[1] << 8) | payload[2]
            value = int(self.ram.get(address, 0))
            return bytes([0x82]) + payload[1:4] + value.to_bytes(payload[3], "little")
        if payload[0] == 0x03 and len(payload) >= 4:
            return bytes([0x83]) + payload[1:4]
        return b"\x00"  # block write acknowledgement

    def _serve(self, conn, number: int):
        conn.settimeout(0.1)
        buffer = bytearray()
        index = 0
        try:
            if self.greeting:
                conn.sendall(self.greeting)
            while not self._stop.is_set():
                try:
                    chunk = conn.recv(512)
                except socket.timeout:
                    continue
                if not chunk:
                    return
                buffer.extend(chunk)
                while True:
                    raw = _pop_complete_frame(buffer)
                    if raw is None:
                        break
                    del buffer[:len(raw)]
                    if raw[0] != 0x02:
                        continue  # ACK from the host for our data frame
                    frame = parse_frame(raw)
                    index += 1
                    with self._lock:
                        self.frames.append((number, frame.payload))
                    if not self._answer(conn, number, index, frame):
                        return
        except OSError:
            return

    def _answer(self, conn, number: int, index: int, frame) -> bool:
        payload = frame.payload
        action = self.script(Ctx(number, index, payload)) if self.script else None
        kind = action[0] if isinstance(action, tuple) else action
        if kind == "silent":
            return True
        if kind in ("drop_before_ack", "reset_before_ack"):
            self._drop(conn, reset=kind == "reset_before_ack")
            return False
        if kind == "junk_before_ack":
            conn.sendall(action[1])
        if kind == "nack":
            self._send(conn, encode_ack(frame, positive=False), index)
            return True
        self._send(conn, encode_ack(frame), index)
        if kind in ("drop_after_ack", "reset_after_ack"):
            self._drop(conn, reset=kind == "reset_after_ack")
            return False
        if kind == "ack_only" or not payload:
            return True
        with self._lock:
            self._seq = (self._seq + 1) & 0x0F
            seq = self._seq
        reply = encode_data(self._reply_payload(payload), seq, src=frame.raw[2], dst=0x00)
        if kind == "drop_mid_frame":
            conn.sendall(reply[: len(reply) // 2])
            self._drop(conn)
            return False
        self._send(conn, reply, index)
        if kind == "extra_after_reply":
            conn.sendall(action[1])
        return True
