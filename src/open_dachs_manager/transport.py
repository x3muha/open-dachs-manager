"""Checked MSR2 serial transport for Open Dachs Manager."""

from __future__ import annotations

from dataclasses import dataclass
import socket
import time
import math

from .serial_port import SerialPortError, SerialPortSpec, parse_serial_port, resolve_bridge_addresses

try:
    import serial
except ImportError:  # pragma: no cover - exercised on missing dependency
    serial = None


class ProtocolError(ValueError):
    """The received telegram is structurally or cryptographically invalid."""


class TransportError(RuntimeError):
    """Serial transport could not be opened or used."""


class ConnectionLostDuringOperation(TransportError):
    """The link was lost during a write/auth/cleanup operation.

    The worker re-connected (or tried to) and read the controller state, but it
    never repeats the action: ``outcome`` stays "unknown" and the caller decides.
    ``recovery`` carries small integer-only facts (no payloads, PW4 or hosts).
    """

    def __init__(self, message: str, recovery: dict | None = None):
        super().__init__(message)
        self.recovery = dict(recovery or {})


def crc16_msr(data: bytes) -> int:
    poly = 0x1021
    value = 0
    for byte in data:
        value ^= byte << 8
        for _ in range(8):
            value = ((value << 1) ^ poly) & 0xFFFF if value & 0x8000 else (value << 1) & 0xFFFF
    return value


@dataclass(frozen=True)
class Frame:
    kind: str
    packet: int
    raw: bytes
    payload: bytes = b""
    positive: bool | None = None

    @property
    def status(self) -> int | None:
        return self.payload[0] if self.payload else None

    @property
    def source_address(self) -> int | None:
        return self.raw[1] if self.kind == "data" else None

    @property
    def destination_address(self) -> int | None:
        return self.raw[2] if self.kind == "data" else None


@dataclass(frozen=True)
class Response:
    tx: bytes
    ack: Frame | None
    data: Frame | None
    elapsed_ms: float
    crc_errors: int = 0
    protocol_errors: int = 0


@dataclass(frozen=True)
class BlockResult:
    block: int
    packet: int
    response: Response
    status: int | None
    payload: bytes
    cpu: int = 0

    @property
    def ok(self) -> bool:
        return self.response.data is not None and self.status is not None


def validate_block(block: int, *, writable: bool = False) -> int:
    try:
        value = int(block)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid block: {block!r}") from exc
    if not 0 <= value <= 255:
        raise ValueError(f"block must be in range 0..255, got {value}")
    # The MSR2 write service addresses block + 1 in one byte.  Reject 255
    # instead of silently wrapping it to zero.
    if writable and value >= 255:
        raise ValueError("block 255 cannot be written through the one-byte write service")
    return value


def validate_cpu(cpu: int) -> int:
    try:
        value = int(cpu)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid CPU: {cpu!r}") from exc
    if not 0 <= value <= 15:
        raise ValueError(f"CPU must be in range 0..15, got {value}")
    return value


def destination_for_cpu(cpu: int, module: int = 1) -> int:
    cpu = validate_cpu(cpu)
    module = int(module)
    if not 0 <= module <= 15:
        raise ValueError(f"module must be in range 0..15, got {module}")
    return (module << 4) | cpu


def encode_data(payload: bytes, packet: int, src: int = 0x00, dst: int = 0x10) -> bytes:
    if not 0 <= packet <= 15:
        raise ValueError(f"packet must be in range 0..15, got {packet}")
    if len(payload) > 0xFFF:
        raise ValueError("MSR2 payload is limited to 4095 bytes")
    header = bytes([0x02, src, dst, (packet << 4) | ((len(payload) >> 8) & 0x0F), len(payload) & 0xFF])
    body = header + bytes(payload)
    crc = crc16_msr(body)
    return body + crc.to_bytes(2, "big")


def encode_ack(frame: Frame, positive: bool = True) -> bytes:
    if frame.kind != "data":
        raise ValueError("ACK can only be generated for a data frame")
    head = bytes([0x06 if positive else 0x15, frame.raw[3], frame.raw[4]])
    return head + crc16_msr(head).to_bytes(2, "big")


def parse_frame(raw: bytes) -> Frame:
    if not raw:
        raise ProtocolError("empty frame")
    if raw[0] in (0x06, 0x15):
        if len(raw) != 5:
            raise ProtocolError(f"invalid ACK length: {len(raw)}")
        expected = crc16_msr(raw[:3])
        actual = int.from_bytes(raw[3:5], "big")
        if actual != expected:
            raise ProtocolError(f"ACK CRC mismatch: expected {expected:04X}, got {actual:04X}")
        return Frame("ack", (raw[1] >> 4) & 0x0F, raw, positive=raw[0] == 0x06)

    if raw[0] != 0x02 or len(raw) < 7:
        raise ProtocolError("invalid data frame header")
    length = ((raw[3] & 0x0F) << 8) | raw[4]
    expected_length = 5 + length + 2
    if len(raw) != expected_length:
        raise ProtocolError(f"invalid data frame length: expected {expected_length}, got {len(raw)}")
    expected = crc16_msr(raw[:-2])
    actual = int.from_bytes(raw[-2:], "big")
    if actual != expected:
        raise ProtocolError(f"data CRC mismatch: expected {expected:04X}, got {actual:04X}")
    return Frame("data", (raw[3] >> 4) & 0x0F, raw, payload=raw[5:-2])


def _tune_network_socket(port) -> None:
    """Best effort: low latency and dead-peer detection on the bridge socket."""
    sock = getattr(port, "_socket", None)  # pyserial socket:// handler (3.5)
    if sock is None:
        return
    options = [(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1), (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)]
    for name, value in (("TCP_KEEPIDLE", 30), ("TCP_KEEPINTVL", 10), ("TCP_KEEPCNT", 3)):
        if hasattr(socket, name):
            options.append((socket.IPPROTO_TCP, getattr(socket, name), value))
    for level, option, value in options:
        try:
            sock.setsockopt(level, option, value)
        except OSError:
            pass


def _pop_complete_frame(buffer: bytearray) -> bytes | None:
    while buffer and buffer[0] not in (0x02, 0x06, 0x15):
        del buffer[0]
    if not buffer:
        return None
    if buffer[0] in (0x06, 0x15):
        if len(buffer) < 5:
            return None
        return bytes(buffer[:5])
    if len(buffer) < 5:
        return None
    length = ((buffer[3] & 0x0F) << 8) | buffer[4]
    if length > 0xFFF:
        del buffer[0]
        return None
    total = 5 + length + 2
    if len(buffer) < total:
        return None
    return bytes(buffer[:total])


# Network bridges (socket://) may hand out UART bytes they buffered before we
# connected.  After connecting, wait for this much silence (hard maximum
# below) and discard everything that arrives.
NETWORK_QUIET_SECONDS = 0.5
NETWORK_SETTLE_MAX_SECONDS = 2.0


class SerialSession:
    """Exclusive serial owner with checked frame parsing and packet handling."""

    def __init__(self, port: str = "/dev/ttyUSB0", baud: int = 19200, read_timeout: float = 0.02):
        if not math.isfinite(read_timeout) or read_timeout <= 0:
            raise ValueError("serial read timeout must be greater than zero")
        self.spec: SerialPortSpec = parse_serial_port(port)
        self.port = port
        self.baud = baud
        self.read_timeout = read_timeout
        # Network bridges only: silence required after connect (None = module default).
        self.settle_quiet: float | None = None
        self.settle_max: float | None = None
        self._serial = None
        self._buffer = bytearray()
        self._next_packet = 0
        self._uncertain = False
        self.uncertain_reason: str | None = None
        # Small integer-only diagnostics for the first latch (never payloads/PW4).
        self.uncertain_detail: dict | None = None
        self.sequence_rebase_exempt = 0
        self._last_sync_packet: dict[int, int] = {}
        self.exchange_index = 0
        self.exchange_phase = "idle"
        self._device_packets: dict[int, int] = {}

    def __enter__(self) -> "SerialSession":
        if serial is None:
            raise TransportError("pyserial is not installed")
        if self.spec.is_network:
            self._serial = self._open_network()
        else:
            self._serial = self._open_device()
            if self.settle_quiet is not None:  # re-open after a loss only; first open unchanged
                self._settle_device(self._serial)
        self._buffer.clear()
        self._next_packet = 0
        return self

    def _open_device(self):
        kwargs = dict(port=self.port, baudrate=self.baud, bytesize=8, parity="N", stopbits=1, timeout=self.read_timeout, write_timeout=1.0)
        try:
            return serial.Serial(exclusive=True, **kwargs)
        except TypeError:  # pragma: no cover - old pyserial fallback
            try:
                return serial.Serial(**kwargs)
            except Exception as exc:
                raise TransportError(f"cannot open serial port {self.port}: {exc}") from exc
        except Exception as exc:
            raise TransportError(f"cannot open serial port {self.port}: {exc}") from exc

    def _open_network(self):
        """Open a ``socket://`` bridge as an ordinary pyserial port.

        Baud rate and framing live on the bridge; pyserial ignores them for
        sockets and they are deliberately not passed.  There is no automatic
        reconnect: a lost connection latches like a pulled USB cable.
        """
        try:
            addresses = resolve_bridge_addresses(self.spec)
        except SerialPortError as exc:
            raise TransportError(f"cannot open network serial {self.spec.value}: {exc}") from exc
        port = None
        failure: Exception | None = None
        for address in addresses:
            try:
                port = serial.serial_for_url(
                    self.spec.url_for(address), timeout=self.read_timeout, write_timeout=1.0
                )
                break
            except Exception as exc:
                failure = exc
        if port is None:
            raise TransportError(f"cannot connect to network serial {self.spec.value}: {failure}") from failure
        try:
            _tune_network_socket(port)
            self._discard_connect_burst(port)
        except BaseException:
            try:
                port.close()
            except Exception:
                pass
            raise
        return port

    def _settle_device(self, port) -> None:
        try:
            port.reset_input_buffer()
            port.reset_output_buffer()
            self._discard_connect_burst(port)
        except BaseException as exc:
            try:
                port.close()
            except Exception:
                pass
            if isinstance(exc, (TransportError, KeyboardInterrupt, SystemExit)):
                raise
            raise TransportError(f"serial device failed while settling after re-open: {exc}") from exc

    def _discard_connect_burst(self, port) -> None:
        quiet = NETWORK_QUIET_SECONDS if self.settle_quiet is None else self.settle_quiet
        maximum = NETWORK_SETTLE_MAX_SECONDS if self.settle_max is None else self.settle_max
        started = time.monotonic()
        quiet_since = started
        while time.monotonic() - quiet_since < quiet:
            if time.monotonic() - started >= maximum:
                raise TransportError("serial line keeps sending after (re)connect; refusing")
            try:
                chunk = port.read(512)
            except Exception as exc:
                raise TransportError(f"serial line failed right after (re)connect: {exc}") from exc
            if chunk:
                quiet_since = time.monotonic()

    def __exit__(self, exc_type, exc, tb):
        if self._serial is not None:
            self._serial.close()
        self._serial = None
        self._buffer.clear()

    def _raise_if_link_lost(self) -> None:
        """Network bridge: a closed/reset connection also reads as "input waiting".

        Tell the end of the connection apart from real stray bytes, so a lost
        link is reported as ``read_failed`` (like a pulled USB cable) and not
        as unexplained pending input.  Real bytes still take the old path.
        """
        if not self.spec.is_network or self._buffer or not getattr(self._serial, "in_waiting", 0):
            return
        sock = getattr(self._serial, "_socket", None)
        try:
            lost = sock is not None and sock.recv(1, socket.MSG_PEEK) == b""
        except BlockingIOError:
            lost = False
        except OSError:
            lost = True
        if lost:
            self._fail_uncertain("read_failed", "network serial connection lost; outcome uncertain")

    def next_packet(self) -> int:
        """Reserve the next packet number for a service exchange."""
        packet = self._next_packet
        self._next_packet = (packet + 1) & 0x0F
        return packet

    @property
    def is_open(self) -> bool:
        return self._serial is not None and bool(self._serial.is_open)

    @property
    def uncertain(self) -> bool:
        return self._uncertain

    def _mark_uncertain(self, reason: str):
        if not self._uncertain:
            self.uncertain_reason = reason
        self._uncertain = True

    def _fail_uncertain(self, reason: str, message: str):
        self._mark_uncertain(reason)
        raise TransportError(message)

    def request(self, payload: bytes, packet: int, timeout: float = 0.9, cpu: int = 0) -> Response:
        if not self.is_open:
            raise TransportError("serial session is not open")
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("request timeout must be finite and greater than zero")
        payload = bytes(payload)
        # Only best-effort privilege removal is allowed on a tainted link.
        # It does NOT clear the sticky correspondence fault.
        cleanup = len(payload) == 6 and payload[0] == 0x7E and payload[-1] == 0
        if self._uncertain and not cleanup:
            raise TransportError("serial correspondence uncertain; operator recovery required")
        self.exchange_index += 1
        self.exchange_phase = "cleanup" if cleanup else ("sync" if not payload else "data")
        cpu = validate_cpu(cpu)
        expected_source = destination_for_cpu(cpu)
        if not payload and not cleanup:
            self._last_sync_packet[expected_source] = packet
        tx = encode_data(payload, packet, dst=expected_source)
        # Flushing cannot prove that a same-CPU reply is not still in flight.
        self._raise_if_link_lost()
        if self._buffer or getattr(self._serial, "in_waiting", 0):
            self._mark_uncertain("pending_input")
            if not cleanup:
                raise TransportError("unexpected pending serial input; correspondence uncertain")
            self._buffer.clear()
            self._serial.reset_input_buffer()
        started = time.monotonic()
        try:
            if self._serial.write(tx) != len(tx):
                self._fail_uncertain("partial_write", "partial serial write; outcome uncertain")
        except Exception as exc:
            self._mark_uncertain("write_failed")
            raise TransportError("serial write failed; outcome uncertain") from exc
        deadline = started + timeout
        ack = None
        data = None
        protocol_errors = 0
        while time.monotonic() < deadline:
            try:
                chunk = self._serial.read(512)
            except Exception as exc:
                self._mark_uncertain("read_failed")
                raise TransportError("serial read failed; outcome uncertain") from exc
            if chunk:
                self._buffer.extend(chunk)
            while True:
                if self._buffer and self._buffer[0] not in (0x02, 0x06, 0x15):
                    self._fail_uncertain("noise", "unexpected serial noise; correspondence uncertain")
                raw = _pop_complete_frame(self._buffer)
                if raw is None:
                    break
                del self._buffer[:len(raw)]
                try:
                    frame = parse_frame(raw)
                except ProtocolError:
                    self._fail_uncertain("bad_crc", "invalid serial frame/CRC; correspondence uncertain")
                if frame.kind == "ack":
                    if frame.raw[1:3] != tx[3:5]:
                        self._fail_uncertain("unexpected_ack", "unexpected serial ACK; correspondence uncertain")
                    ack = frame
                    if not ack.positive:
                        self._fail_uncertain("negative_ack", "negative serial ACK; outcome uncertain")
                elif frame.kind == "data":
                    try:
                        if self._serial.write(encode_ack(frame)) != 5:
                            self._fail_uncertain("partial_ack", "partial response ACK")
                    except Exception as exc:
                        self._mark_uncertain("ack_write_failed")
                        raise TransportError("response ACK failed; outcome uncertain") from exc
                    if frame.source_address != expected_source or frame.destination_address != 0x00:
                        protocol_errors += 1
                        continue
                    if not payload or ack is None or data is not None:
                        self._fail_uncertain("unsolicited_data", "unsolicited/duplicate serial data; correspondence uncertain")
                    previous = self._device_packets.get(expected_source)
                    # Device TX counter is independent of host packets. Reject
                    # an immediate replay; do not invent +1 semantics across
                    # sync/CPU routing without controller evidence.
                    if previous is not None and frame.packet == previous:
                        # The controller re-bases its reply sequence when the host's
                        # own packet numbering wraps to 0 (observed live 2026-12-09:
                        # reply 2 -> 0 on a sync with packet 0).  Equal numbers across
                        # that boundary are not a replay; every other repeat still latches.
                        rebased = self._last_sync_packet.get(expected_source) == 0 or packet in (0, 1)
                        if rebased:
                            self.sequence_rebase_exempt += 1
                        else:
                            if self.uncertain_detail is None:
                                self.uncertain_detail = {
                                    "previous_device_seq": previous,
                                    "device_seq": frame.packet,
                                    "host_packet": packet,
                                    "last_sync_packet": self._last_sync_packet.get(expected_source),
                                }
                            self._fail_uncertain("duplicate_device_seq", "duplicate device sequence; correspondence uncertain")
                    self._device_packets[expected_source] = frame.packet
                    data = frame
            if data is not None or (ack is not None and not payload):
                self._raise_if_link_lost()
                if self._buffer or getattr(self._serial, "in_waiting", 0):
                    self._fail_uncertain("trailing_input", "trailing serial input; correspondence uncertain")
                break
        if ack is None or (payload and data is None):
            if ack is None:
                self._fail_uncertain("ack_timeout", "serial ACK timeout; outcome uncertain")
            self._fail_uncertain("data_timeout", "serial data timeout; outcome uncertain")
        # Never expose PW4 in generic request/RPC audit logs.
        safe_tx = b"" if payload[:1] == b"\x7e" else tx
        return Response(safe_tx, ack, data, (time.monotonic() - started) * 1000.0, 0, protocol_errors)

    def sync(self, packet: int = 0, timeout: float = 0.9, cpu: int = 0) -> Response:
        return self.request(b"", packet, timeout, cpu=cpu)

    def read_block(self, block: int, packet: int | None = None, timeout: float = 0.9,
                   cpu: int = 0) -> BlockResult:
        block = validate_block(block)
        cpu = validate_cpu(cpu)
        if packet is None:
            packet = self.next_packet()
            request_packet = self.next_packet()
        else:
            request_packet = (packet + 1) & 0x0F
        synced = self.sync(packet, timeout, cpu=cpu)
        if synced.ack is None or synced.ack.positive is not True:
            self._fail_uncertain("sync_not_positive", "sync did not receive a positive ACK")
        response = self.request(bytes([block]), request_packet, timeout, cpu=cpu)
        data = response.data.payload if response.data else b""
        return BlockResult(
            block, request_packet, response, data[0] if data else None,
            data[1:] if len(data) > 1 else b"", cpu,
        )

    def write_block(self, block: int, payload: bytes, packet: int | None = None,
                    timeout: float = 0.9, cpu: int = 0) -> Response:
        block = validate_block(block, writable=True)
        cpu = validate_cpu(cpu)
        if packet is None:
            packet = self.next_packet()
            request_packet = self.next_packet()
        else:
            request_packet = (packet + 1) & 0x0F
        synced = self.sync(packet, timeout, cpu=cpu)
        if synced.ack is None or synced.ack.positive is not True:
            self._fail_uncertain("sync_not_positive", "sync did not receive a positive ACK")
        # This is the existing MSR2 write service semantics.  The safety
        # policy and readback decision live above this transport primitive.
        return self.request(bytes([block + 1]) + bytes(payload), request_packet, timeout, cpu=cpu)
