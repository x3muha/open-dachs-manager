"""Single-owner serial worker and queued Unix-socket client.

The worker is the only process which opens the optical MSR2 adapter.  Every
accepted Unix-socket connection becomes one FIFO queue item and owns the
physical session until it closes.  This keeps multi-step operations such as
authentication plus write plus readback atomic while allowing short-lived
CLI, TUI and web sessions to take turns safely.
"""

from __future__ import annotations

import argparse
from contextlib import suppress
import logging
import json
import math
import select
import os
from pathlib import Path
import queue
import signal
import socket
import stat
import sys
import threading
import time
from typing import Callable

from .auth import deauthenticate, validate_deauthentication
from .serial_port import parse_serial_port, serial_port_argument
from .serial_reconnect import (
    DEFAULT_MAX_PER_DAY, RECONNECT_MAX_ENV, ReconnectBudget, reconnect_limit_argument,
)
from .serial_recover import usb_reset_adapter, usb_reset_enabled, wait_for_device_node
from .transport import (
    BlockResult, ConnectionLostDuringOperation, Frame, Response, SerialSession, TransportError,
)


LOG = logging.getLogger("open_dachs_manager.serial_worker")
DEFAULT_SERIAL_WORKER_SOCKET = "/run/open-dachs-manager/serial.sock"
DEFAULT_STATE_DIR = "/var/lib/open-dachs-manager"
# Network bridge only.  Reasons that mean "the link (or its far end) is gone"; every
# other latch reason is a protocol-correspondence fault and stays sticky.
LINK_LOSS_REASONS = {"read_failed", "write_failed"}
LINK_TIMEOUT_REASONS = {"ack_timeout", "data_timeout", "partial_write"}
GERMAN_ERROR_PREFIXES = ("Verbindung ", "Netzwerkverbindung ")  # operator-facing texts below, shown as is
RECONNECT_BACKOFF_SECONDS = (2.0, 5.0, 10.0)
# Long silence after a re-connect: the far end may still deliver the late reply
# of the aborted request.  Everything arriving in this window is discarded.
RECONNECT_QUIET_SECONDS = 2.0
RECONNECT_QUIET_MAX_SECONDS = 6.0
MSG_LINK_LOST = "Verbindung zum seriellen Anschluss verloren; automatische Wiederverbindung wird versucht"
MSG_LINK_RECOVERED = "Verbindung zum seriellen Anschluss verloren; wiederverbunden, der Vorgang war rein lesend"
MSG_RECOVERED = ("Verbindung während des Vorgangs verloren; wiederverbunden, aktueller Reglerzustand gelesen; "
                 "die Handlung wurde NICHT wiederholt – Ergebnis anhand des Zustands prüfen")
MSG_WRITE_LOST = ("Verbindung während Schreib-/Authentisierungsvorgang verloren – Ausgang unklar, "
                  "manueller Eingriff nötig")
MSG_EXHAUSTED = ("Verbindung zum seriellen Anschluss {limit}× in 24 h verloren – automatische "
                 "Wiederverbindung gesperrt, manuelle Prüfung/Worker-Neustart nötig")
MSG_STATE = ("Verbindung zum seriellen Anschluss verloren – automatische Wiederverbindung nicht "
             "möglich (Zustandsdatei unlesbar), manuelle Prüfung/Worker-Neustart nötig")
MSG_FAILED = ("Verbindung zum seriellen Anschluss verloren, Wiederverbindung nach {attempts} Versuchen "
              "fehlgeschlagen – manuelle Prüfung/Worker-Neustart nötig")
PROTOCOL_VERSION = 1
MAX_MESSAGE_BYTES = 128 * 1024


def _frame_to_dict(frame: Frame | None) -> dict | None:
    if frame is None:
        return None
    return {
        "kind": frame.kind,
        "packet": frame.packet,
        "raw_hex": frame.raw.hex(),
        "payload_hex": frame.payload.hex(),
        "positive": frame.positive,
    }


def _frame_from_dict(item: dict | None) -> Frame | None:
    if item is None:
        return None
    return Frame(
        str(item["kind"]),
        int(item["packet"]),
        bytes.fromhex(str(item.get("raw_hex") or "")),
        bytes.fromhex(str(item.get("payload_hex") or "")),
        item.get("positive"),
    )


def _response_to_dict(response: Response) -> dict:
    return {
        "tx_hex": response.tx.hex(),
        "ack": _frame_to_dict(response.ack),
        "data": _frame_to_dict(response.data),
        "elapsed_ms": response.elapsed_ms,
        "crc_errors": response.crc_errors,
        "protocol_errors": response.protocol_errors,
    }


def _response_from_dict(item: dict) -> Response:
    return Response(
        bytes.fromhex(str(item.get("tx_hex") or "")),
        _frame_from_dict(item.get("ack")),
        _frame_from_dict(item.get("data")),
        float(item.get("elapsed_ms") or 0.0),
        int(item.get("crc_errors") or 0),
        int(item.get("protocol_errors") or 0),
    )


def _block_to_dict(result: BlockResult) -> dict:
    return {
        "block": result.block,
        "cpu": result.cpu,
        "packet": result.packet,
        "response": _response_to_dict(result.response),
        "status": result.status,
        "payload_hex": result.payload.hex(),
    }


def _block_from_dict(item: dict) -> BlockResult:
    return BlockResult(
        int(item["block"]),
        int(item["packet"]),
        _response_from_dict(dict(item["response"])),
        item.get("status"),
        bytes.fromhex(str(item.get("payload_hex") or "")),
        int(item.get("cpu", 0)),
    )


class SerialWorkerSession:
    """SerialSession-compatible client for the FIFO worker."""

    def __init__(self, socket_path: str | Path = DEFAULT_SERIAL_WORKER_SOCKET,
                 queue_timeout: float = 120.0):
        if not math.isfinite(queue_timeout) or queue_timeout <= 0:
            raise ValueError("serial worker queue timeout must be greater than zero")
        self.socket_path = str(socket_path)
        self.queue_timeout = float(queue_timeout)
        self.port = f"worker:{self.socket_path}"
        self._socket: socket.socket | None = None
        self._file = None
        self._request_id = 0

    def __enter__(self) -> "SerialWorkerSession":
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(self.queue_timeout)
        try:
            client.connect(self.socket_path)
        except OSError as exc:
            client.close()
            raise TransportError(f"cannot connect to serial worker {self.socket_path}: {exc}") from exc
        self._socket = client
        self._file = client.makefile("rwb")
        return self

    def _disconnect(self):
        # Buffered close can flush and raise BrokenPipeError. Always close both
        # handles without masking the original transport/operation exception.
        try:
            if self._file is not None:
                with suppress(OSError):
                    self._file.close()
        finally:
            if self._socket is not None:
                with suppress(OSError):
                    self._socket.close()
            self._file = None
            self._socket = None

    def __exit__(self, exc_type, exc, tb):
        cleanup_error = None
        try:
            if self.is_open:
                try:
                    self._rpc("close")
                except Exception as error:
                    cleanup_error = error
        finally:
            self._disconnect()
        if cleanup_error is not None:
            if exc is not None:
                exc.add_note("worker lease cleanup unconfirmed")
            elif exc_type is None:
                raise cleanup_error

    @property
    def is_open(self) -> bool:
        return self._socket is not None and self._file is not None

    def _rpc(self, method: str, **parameters):
        if not self.is_open:
            raise TransportError("serial worker session is not open")
        self._request_id += 1
        request = {
            "version": PROTOCOL_VERSION,
            "id": self._request_id,
            "method": method,
            "params": parameters,
            "deadline": time.monotonic() + self.queue_timeout,
        }
        raw = json.dumps(request, separators=(",", ":")).encode("utf-8") + b"\n"
        try:
            self._file.write(raw)
            self._file.flush()
            response_raw = self._file.readline(MAX_MESSAGE_BYTES + 1)
        except (OSError, socket.timeout) as exc:
            self._disconnect()
            raise TransportError("serial worker timeout/disconnect; operation outcome uncertain; do not retry writes") from exc
        if not response_raw:
            raise TransportError("serial worker closed the connection without a response")
        if len(response_raw) > MAX_MESSAGE_BYTES:
            raise TransportError("serial worker response exceeded the protocol limit")
        try:
            response = json.loads(response_raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise TransportError(f"invalid serial worker response: {exc}") from exc
        if int(response.get("id", -1)) != self._request_id:
            raise TransportError("serial worker response id mismatch")
        if not response.get("ok"):
            error = str(response.get("error") or "unknown worker error")
            error_type = str(response.get("error_type") or "RuntimeError")
            if error_type == "ValueError":
                raise ValueError(error)
            if error_type == "ConnectionLostDuringOperation":
                raise ConnectionLostDuringOperation(error, response.get("recovery"))
            if error_type == "TransportError":
                raise TransportError(error)
            raise RuntimeError(f"serial worker: {error}")
        return response.get("result")

    def ping(self) -> dict:
        return dict(self._rpc("ping") or {})

    def quiesce(self) -> dict:
        return dict(self._rpc("quiesce") or {})

    def resume(self) -> dict:
        return dict(self._rpc("resume") or {})

    def next_packet(self) -> int:
        return int(self._rpc("next_packet"))

    def request(self, payload: bytes, packet: int, timeout: float = 0.9, cpu: int = 0) -> Response:
        item = self._rpc(
            "request", payload_hex=bytes(payload).hex(), packet=int(packet),
            timeout=float(timeout), cpu=int(cpu),
        )
        return _response_from_dict(dict(item))

    def sync(self, packet: int = 0, timeout: float = 0.9, cpu: int = 0) -> Response:
        item = self._rpc("sync", packet=int(packet), timeout=float(timeout), cpu=int(cpu))
        return _response_from_dict(dict(item))

    def read_block(self, block: int, packet: int | None = None, timeout: float = 0.9,
                   cpu: int = 0) -> BlockResult:
        item = self._rpc(
            "read_block", block=int(block), packet=packet, timeout=float(timeout), cpu=int(cpu)
        )
        return _block_from_dict(dict(item))

    def write_block(self, block: int, payload: bytes, packet: int | None = None,
                    timeout: float = 0.9, cpu: int = 0) -> Response:
        item = self._rpc(
            "write_block",
            block=int(block),
            payload_hex=bytes(payload).hex(),
            packet=packet,
            timeout=float(timeout),
            cpu=int(cpu),
        )
        return _response_from_dict(dict(item))


class SerialWorkerServer:
    """FIFO Unix-socket server with one persistent physical serial owner."""

    def __init__(self, socket_path: str | Path, port: str, baud: int = 19200,
                 read_timeout: float = 0.02, queue_size: int = 128,
                 client_idle_timeout: float = 30.0,
                 session_factory: Callable[[], SerialSession] | None = None,
                 reconnect_max_per_day: int = 0, state_dir: str | Path | None = None,
                 reconnect_backoff: tuple[float, ...] = RECONNECT_BACKOFF_SECONDS,
                 reconnect_quiet: float = RECONNECT_QUIET_SECONDS,
                 reconnect_quiet_max: float = RECONNECT_QUIET_MAX_SECONDS,
                 clock: Callable[[], float] = time.time,
                 usb_reset: Callable[[str], str] | None = None, device_pause: float = 1.0,
                 node_wait: float = 10.0, snapshot_reader: Callable | None = None):
        if queue_size < 1:
            raise ValueError("queue size must be at least one")
        if not math.isfinite(client_idle_timeout) or client_idle_timeout <= 0:
            raise ValueError("client idle timeout must be finite and positive")
        self.socket_path = Path(socket_path)
        self.port = str(port)
        self.port_spec = parse_serial_port(self.port)
        self.baud = int(baud)
        # Automatic recovery needs a place to persist its budget; without one
        # (or with 0) a lost link latches as before.
        self.reconnect_budget = (
            ReconnectBudget(state_dir, reconnect_max_per_day, clock=clock)
            if state_dir is not None and reconnect_max_per_day > 0
            else None
        )
        self.reconnect_backoff = tuple(reconnect_backoff)[:3]
        self.reconnect_quiet = float(reconnect_quiet)
        self.reconnect_quiet_max = float(reconnect_quiet_max)
        self.reconnects_done = 0
        self.usb_reset = usb_reset
        self.device_pause = float(device_pause)
        self.node_wait = float(node_wait)
        self.snapshot_reader = snapshot_reader
        self._loss: dict | None = None
        self._lease_mutating = False
        self.read_timeout = float(read_timeout)
        self.client_idle_timeout = float(client_idle_timeout)
        self.session_factory = session_factory or (
            lambda: SerialSession(self.port, self.baud, self.read_timeout)
        )
        self.jobs: queue.Queue[tuple[float, socket.socket] | None] = queue.Queue(queue_size)
        self.stop_event = threading.Event()
        self.ready_event = threading.Event()
        self.listener: socket.socket | None = None
        self.worker_thread: threading.Thread | None = None
        self.physical_session: SerialSession | None = None
        self.started_at = time.time()
        self.connections = 0
        self.requests = 0
        self.last_error: str | None = None
        self.quiesced = False
        self.cleanup_uncertain = False
        self.transport_uncertain = False
        self.origin_reason: dict | None = None
        self.refused_while_latched = 0
        self.last_client_event: str | None = None
        self._lease_exchange_start = 0
        self._lease_password: str | None = None
        self._lease_reads: set[tuple[int, int]] = set()

    def _open_physical(self) -> SerialSession:
        if self.physical_session is None or not self.physical_session.is_open:
            if (self.port_spec.is_network or self.reconnect_budget is not None) and (
                    self.transport_uncertain or self.cleanup_uncertain):
                # A latched worker with the recovery automaton (or any network worker)
                # never re-dials outside the budgeted recovery, not even for cleanup.
                raise TransportError("Verbindung verloren; keine Wiederverbindung ohne Worker-Neustart")
            session = self.session_factory()
            self.physical_session = session.__enter__()
        return self.physical_session

    def _close_physical(self) -> None:
        if self.physical_session is not None:
            try:
                self.physical_session.__exit__(None, None, None)
            finally:
                self.physical_session = None

    def _status(self, queue_wait_ms: float) -> dict:
        return {
            "protocol": PROTOCOL_VERSION,
            "pid": os.getpid(),
            "socket": str(self.socket_path),
            "port": self.port_spec.label,
            "transport_kind": self.port_spec.kind,
            **self._reconnect_status(),
            "serial_open": bool(self.physical_session and self.physical_session.is_open),
            "queue_depth": self.jobs.qsize(),
            "queue_wait_ms": round(queue_wait_ms, 1),
            "connections": self.connections,
            "requests": self.requests,
            "uptime_seconds": round(time.time() - self.started_at, 1),
            "last_error": self.last_error,
            "quiesced": self.quiesced,
            "cleanup_uncertain": self.cleanup_uncertain,
            "transport_uncertain": self.transport_uncertain,
            "origin_reason": self.origin_reason,
            "refused_while_latched": self.refused_while_latched,
            "last_client_event": self.last_client_event,
        }

    def _reconnect_status(self) -> dict:
        snapshot = self.reconnect_budget.snapshot() if self.reconnect_budget is not None else None
        return {
            "network_reconnects_24h": snapshot["count"] if snapshot else 0,
            "reconnect_budget_remaining": snapshot["remaining"] if snapshot else None,
            "last_reconnect_at": snapshot["last_at"] if snapshot else None,
            "last_reconnect_reason": snapshot["last_reason"] if snapshot else None,
        }

    def _classify_loss(self, reason: str | None, method: str, params: dict) -> None:
        """Decide whether a first latch is a link loss that may be recovered.

        Reading operation (lease never wrote/authenticated): link loss or
        ack/data timeout/partial write.  Write/auth/cleanup involvement: link
        loss only, and then the action is never repeated (state snapshot only).
        Protocol-correspondence faults and write-side timeouts stay latched
        until an operator restarts the worker.
        """
        if self.reconnect_budget is None or self.origin_reason is None:
            return
        reading = (method in {"read_block", "sync"} or (method == "request" and not params.get("payload_hex"))) \
            and not self._lease_mutating and self._lease_password is None
        if reason in LINK_LOSS_REASONS:
            self._loss = {"category": "link_lost", "mutating": not reading}
        elif reason in LINK_TIMEOUT_REASONS and reading:
            self._loss = {"category": "timeout", "mutating": False}
        else:
            return
        self.origin_reason["reconnect"] = "pending"
        self.last_error = MSG_WRITE_LOST if self._loss["mutating"] else MSG_LINK_LOST

    def _state_snapshot(self) -> dict:
        """Read-only controller state: block 22/24, RAM 0x0ea1/0x1b5a/0x0f0e (integers only)."""
        if self.snapshot_reader is not None:
            return dict(self.snapshot_reader(self.physical_session))
        # Lazy: these modules import this one.
        from .cli_status import collect_status
        from .mapping import PackRepository
        from .service import DachsService
        if getattr(self, "_snapshot_service", None) is None:
            self._snapshot_service = DachsService(self.port, self.baud, 0.9, PackRepository(), serial_socket=None)
        status = collect_status(self._snapshot_service, self.physical_session)
        pick = {
            "service_code_raw": ("service_code", "raw"),
            "motor_status_raw": ("motor_status", "raw"),
            "release_byte": ("run_release", "release_byte"),
            "manual_mode": ("run_release", "manual_mode"),
            "runtime_counter_seconds": ("runtime_counter", "counter_seconds"),
        }
        snapshot = {}
        for name, (section, key) in pick.items():
            value = (status.get(section) or {}).get(key)
            snapshot[name] = value if type(value) is int else None
        snapshot["complete"] = all(value is not None for value in snapshot.values())
        return snapshot

    def _reestablish_transport(self) -> bool:
        """Fresh context: hard close, (device: pause, node wait, optional USB reset), re-open, silent window."""
        self._close_physical_quietly()
        for attempt, delay in enumerate(self.reconnect_backoff, 1):
            if self.stop_event.wait(delay):
                return False
            try:
                if not self.port_spec.is_network:
                    if self.stop_event.wait(self.device_pause):
                        return False
                    if attempt == 1 and self.usb_reset is not None:
                        self._try_usb_reset()
                    if not wait_for_device_node(self.port, self.node_wait, wait=self.stop_event.wait):
                        raise TransportError("serial device node did not (re)appear")
                session = self.session_factory()
                if isinstance(session, SerialSession):
                    session.settle_quiet = self.reconnect_quiet
                    session.settle_max = self.reconnect_quiet_max
                self.physical_session = session.__enter__()
            except Exception as exc:
                LOG.warning("serial reconnect attempt %d/%d failed: %s",
                            attempt, len(self.reconnect_backoff), exc.__class__.__name__)
                continue
            LOG.warning("serial line re-established (attempt %d)", attempt)
            return True
        return False

    def _try_usb_reset(self) -> None:
        try:
            result = self.usb_reset(self.port)
        except Exception:
            result = "unavailable"
        if result == "done":
            LOG.warning("USB adapter reset issued (adapter only)")
        elif result == "no_permission":
            LOG.warning("USB-Reset nicht möglich (Rechte); weiter mit Wiederöffnen")
        else:
            LOG.warning("USB-Reset nicht möglich (Gerät/Sysfs nicht gefunden); weiter mit Wiederöffnen")

    def _close_physical_quietly(self) -> None:
        with suppress(Exception):
            self._close_physical()
        self.physical_session = None

    def _recover_after_loss(self, password: str | None, *, from_cleanup: bool = False) -> dict | None:
        """Recover from a classified link loss; NEVER repeat the interrupted action.

        Budgeted per sliding 24 h (persistent, fail closed).  Read-only loss:
        fresh connection only.  Write/auth/cleanup loss: fresh connection, the
        registered PW4 cleanup frame exactly once, then a read-only state
        snapshot that is handed back to the caller.  Any failing step keeps the
        sticky latch.  Returns None if nothing was attempted.
        """
        loss, self._loss = self._loss, None
        if loss is None or self.reconnect_budget is None or self.stop_event.is_set():
            return None
        mutating = loss["mutating"]
        origin = self.origin_reason if self.origin_reason is not None else {}
        recovery = {"outcome": "unknown" if mutating else "not_applicable", "reconnected": False,
                    "privilege_cleanup": "failed" if password else "not_needed",
                    "state_snapshot": None, "action_repeated": False, "resumed": False}

        def fail(code: str, message: str) -> dict:
            origin["reconnect"] = code
            self.last_error = message
            recovery["message"] = message
            LOG.warning("serial recovery stopped (%s): %s", code, message)
            return recovery

        if self.cleanup_uncertain and not from_cleanup:
            return fail("cleanup_uncertain", MSG_WRITE_LOST)
        budget = self.reconnect_budget
        if not budget.try_consume(loss["category"]):
            usable = budget.snapshot()["usable"]
            message = MSG_WRITE_LOST if mutating else (MSG_EXHAUSTED.format(limit=budget.max_per_day) if usable else MSG_STATE)
            return fail("budget_exhausted" if usable else "state_unusable", message)
        LOG.warning("serial line lost (%s%s); recovering, budget remaining %s", loss["category"],
                    ", during write/auth/cleanup" if mutating else "", budget.snapshot()["remaining"])
        if not self._reestablish_transport():
            return fail("attempts_failed", MSG_WRITE_LOST if mutating else MSG_FAILED.format(attempts=len(self.reconnect_backoff)))
        recovery["reconnected"] = True
        if mutating:
            if password:
                try:
                    deauthenticate(self.physical_session, password)
                except Exception:
                    return fail("cleanup_unconfirmed", MSG_WRITE_LOST)
                recovery["privilege_cleanup"] = "confirmed"
            try:
                recovery["state_snapshot"] = self._state_snapshot()
            except Exception:
                return fail("snapshot_failed", MSG_WRITE_LOST)
            if not recovery["state_snapshot"].get("complete") or getattr(self.physical_session, "uncertain", False):
                return fail("snapshot_incomplete", MSG_WRITE_LOST)
        elif getattr(self.physical_session, "uncertain", False):
            return fail("attempts_failed", MSG_FAILED.format(attempts=len(self.reconnect_backoff)))
        recovery["message"] = MSG_RECOVERED if mutating else MSG_LINK_RECOVERED
        recovery["resumed"] = True
        self.transport_uncertain = False
        self.origin_reason = None
        self.last_error = None
        self.cleanup_uncertain = False
        self.reconnects_done += 1
        LOG.warning("serial line recovered; interrupted action was not repeated")
        return recovery

    def _capture_transport_origin(self, method="cleanup", params=None):
        session = self.physical_session
        if session is None or not getattr(session, "uncertain", False):
            return
        self.transport_uncertain = True
        if self.origin_reason is not None:
            return
        params = params or {}
        # Never exception messages, payloads or PW4.
        reason = getattr(session, "uncertain_reason", None)
        allowed_reasons = {"partial_write", "noise", "bad_crc", "unexpected_ack", "negative_ack",
                           "partial_ack", "unsolicited_data", "duplicate_device_seq", "trailing_input",
                           "sync_not_positive", "pending_input", "write_failed", "read_failed",
                           "ack_write_failed", "ack_timeout", "data_timeout"}
        phase = getattr(session, "exchange_phase", None)
        self.origin_reason = {
            "reason": reason if reason in allowed_reasons else "transport_uncertain",
            "class": "TransportError",
            "phase": phase if phase in {"sync", "data", "cleanup"} else "unknown",
            "method": method if method in {"read_block", "write_block", "request", "sync", "cleanup"} else "unknown",
            "block": params.get("block") if type(params.get("block")) is int and 0 <= params["block"] <= 255 else None,
            "exchange_index_in_lease": getattr(session, "exchange_index", 0) - self._lease_exchange_start,
            "latched_at": time.time(),
        }
        detail = getattr(session, "uncertain_detail", None)
        if isinstance(detail, dict):
            self.origin_reason["detail"] = {
                str(k): v for k, v in detail.items()
                if type(v) is int and 0 <= v <= 255
            }
        self.last_error = "serial transport latched: " + self.origin_reason["reason"]
        self._classify_loss(reason, method, params)

    def _dispatch(self, method: str, params: dict, queue_wait_ms: float):
        if method == "ping":
            return self._status(queue_wait_ms)
        if method == "quiesce":
            self._cleanup_lease()
            if self.cleanup_uncertain or self.transport_uncertain:
                raise TransportError("worker cleanup/transport uncertain; quiesce refused")
            self.quiesced = True
            self._close_physical()
            return self._status(queue_wait_ms)
        if method == "resume":
            if self.cleanup_uncertain or self.transport_uncertain:
                raise TransportError("worker recovery required; resume refused")
            self.quiesced = False
            return self._status(queue_wait_ms)
        cleanup_payload = bytes.fromhex(str(params.get("payload_hex") or "")) if method == "request" else b""
        cleanup_request = (len(cleanup_payload) == 6 and cleanup_payload[0] == 0x7E
                           and cleanup_payload[-1] == 0)
        if self.quiesced:
            raise TransportError("worker quiesced; all serial admission refused")
        if (self.cleanup_uncertain or self.transport_uncertain) and not cleanup_request:
            self.refused_while_latched += 1
            raise TransportError("worker quiesced or uncertain; serial admission refused")
        session = self._open_physical()
        if method == "next_packet":
            return session.next_packet()
        if method == "request":
            payload = bytes.fromhex(str(params.get("payload_hex") or ""))
            if payload:
                self._lease_mutating = True  # anything but a bare sync may change controller state
            auth = payload[:1] == b"\x7e"
            if auth:
                if (len(payload) != 6 or not payload[1:5].isdigit()
                        or int(params.get("cpu", 0)) != 0):
                    raise ValueError("invalid authentication request")
                self._lease_password = payload[1:5].decode("ascii")
            response = session.request(payload, int(params["packet"]),
                                       float(params.get("timeout", 0.9)), int(params.get("cpu", 0)))
            if auth and payload[-1] == 0:
                validate_deauthentication(response, self._lease_password)
                self._lease_password = None
            # Strip request credentials even when a test/custom physical
            # adapter does not redact them itself. Data remains private RPC.
            if auth:
                response = Response(b"", response.ack, response.data, response.elapsed_ms,
                                    response.crc_errors, response.protocol_errors)
            return _response_to_dict(response)
        if method == "sync":
            return _response_to_dict(session.sync(
                int(params.get("packet", 0)), float(params.get("timeout", 0.9)),
                int(params.get("cpu", 0)),
            ))
        if method == "read_block":
            packet = params.get("packet")
            block, cpu = int(params["block"]), int(params.get("cpu", 0))
            result = session.read_block(block, None if packet is None else int(packet),
                                        float(params.get("timeout", 0.9)), cpu)
            if result.ok:
                self._lease_reads.add((cpu, block))
            return _block_to_dict(result)
        if method == "write_block":
            packet = params.get("packet")
            block, cpu = int(params["block"]), int(params.get("cpu", 0))
            if (cpu, block) not in self._lease_reads:
                raise TransportError("write requires successful read in the same lease")
            self._lease_reads.discard((cpu, block))
            self._lease_mutating = True
            return _response_to_dict(session.write_block(
                block, bytes.fromhex(str(params.get("payload_hex") or "")),
                None if packet is None else int(packet), float(params.get("timeout", 0.9)), cpu))
        raise ValueError(f"unsupported serial worker method: {method}")

    @staticmethod
    def _send(stream, payload: dict) -> None:
        stream.write(json.dumps(payload, separators=(",", ":")).encode("utf-8") + b"\n")
        stream.flush()

    def _cleanup_lease(self) -> None:
        password, self._lease_password = self._lease_password, None
        self._lease_reads.clear()
        cleanup_failed = False
        if password:
            try:
                if self.physical_session is None:
                    raise TransportError("physical session unavailable for cleanup")
                deauthenticate(self.physical_session, password)
            except Exception:
                cleanup_failed = True
                self.cleanup_uncertain = True
                if self.origin_reason is None:
                    self.last_error = "MSR2 cleanup unconfirmed; operator recovery required"
        self._capture_transport_origin()
        if cleanup_failed and self._loss is not None:
            self._recover_after_loss(password, from_cleanup=True)

    @staticmethod
    def _peer_present(connection) -> bool:
        poll = select.poll()
        poll.register(connection, select.POLLHUP | select.POLLERR | select.POLLRDHUP)
        return not poll.poll(0)

    def _serve_client(self, accepted_at: float, connection: socket.socket) -> None:
        self._lease_exchange_start = getattr(self.physical_session, "exchange_index", 0)
        self._lease_mutating = False
        self._loss = None
        queue_wait_ms = (time.monotonic() - accepted_at) * 1000.0
        connection.settimeout(self.client_idle_timeout)
        # Once started, a lease drains even after SIGTERM; queued leases do not.
        with connection, connection.makefile("rwb") as stream:
            while True:
                try:
                    raw = stream.readline(MAX_MESSAGE_BYTES + 1)
                except (OSError, socket.timeout):
                    return
                if not raw:
                    return
                request_id = None
                method, params = "unknown", {}
                try:
                    if len(raw) > MAX_MESSAGE_BYTES:
                        raise ValueError("serial worker request exceeded the protocol limit")
                    request = json.loads(raw.decode("utf-8"))
                    request_id = request.get("id")
                    if int(request.get("version", -1)) != PROTOCOL_VERSION:
                        raise ValueError("unsupported serial worker protocol version")
                    method = str(request.get("method") or "")
                    if method == "close":
                        self._cleanup_lease()
                        if self.cleanup_uncertain:
                            raise TransportError("worker lease cleanup uncertain")
                        self._send(stream, {"id": request_id, "ok": True, "result": True})
                        return
                    deadline = request.get("deadline")
                    mutating = method in {"write_block", "request", "quiesce", "resume"}
                    if deadline is None and mutating:
                        raise ValueError("state-changing RPC requires deadline")
                    if deadline is not None:
                        deadline = float(deadline)
                        if not math.isfinite(deadline) or time.monotonic() >= deadline:
                            raise TransportError("worker request expired before dispatch; not executed")
                    if not self._peer_present(connection):
                        return
                    params = dict(request.get("params") or {})
                    if "timeout" in params:
                        timeout = float(params["timeout"])
                        if not math.isfinite(timeout) or not 0 < timeout <= 30:
                            raise ValueError("serial RPC timeout must be finite in (0, 30]")
                        if mutating and deadline - time.monotonic() < timeout * 2 + 0.05:
                            raise TransportError("insufficient deadline budget; not executed")
                    self.requests += 1
                    result = self._dispatch(method, params, queue_wait_ms)
                    self._capture_transport_origin(method, params)
                    self._send(stream, {"id": request_id, "ok": True, "result": result})
                except Exception as exc:
                    # Do not interpolate arbitrary request/adapter exception
                    # text: either can contain credential frames.
                    self._capture_transport_origin(method, params)
                    recovery = self._recover_after_loss(self._lease_password)
                    if recovery is not None:
                        # The registered cleanup frame was used (or deliberately not);
                        # the action is never replayed and the lease is over.
                        self._lease_password = None
                        self._lease_reads.clear()
                    if isinstance(exc, OSError):
                        self.last_client_event = "client disconnected"
                    elif recovery is None and self.origin_reason is None and not self.cleanup_uncertain:
                        self.last_error = "worker request failed: " + exc.__class__.__name__
                    self._cleanup_lease()
                    detail = self.last_error or "client disconnected"
                    reply = {"id": request_id, "ok": False, "error_type": exc.__class__.__name__,
                             "error": detail if detail.startswith(GERMAN_ERROR_PREFIXES)
                             else detail + "; operation/cleanup may be uncertain"}
                    if recovery is not None:
                        reply["recovery"] = recovery
                        reply["error"] = recovery["message"]
                        if recovery["outcome"] == "unknown":
                            reply["error_type"] = "ConnectionLostDuringOperation"
                    try:
                        self._send(stream, reply)
                    except OSError:
                        pass
                    return

    def _worker_loop(self) -> None:
        try:
            while not self.stop_event.is_set():
                job = self.jobs.get()
                if job is None:
                    break
                accepted_at, connection = job
                self.connections += 1
                try:
                    self._serve_client(accepted_at, connection)
                except OSError:
                    self.last_client_event = "client disconnected"
                finally:
                    self._cleanup_lease()
                    with suppress(OSError):
                        connection.close()
        finally:
            self._cleanup_lease()
            self._close_physical()
            with suppress(FileNotFoundError):
                self.socket_path.unlink()
            while True:
                try:
                    job = self.jobs.get_nowait()
                except queue.Empty:
                    break
                if job is not None:
                    job[1].close()

    def _remove_stale_socket(self) -> None:
        if not os.path.lexists(self.socket_path):
            return
        mode = self.socket_path.lstat().st_mode
        if not stat.S_ISSOCK(mode):
            raise RuntimeError(f"refusing to replace non-socket path: {self.socket_path}")
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        probe.settimeout(0.2)
        try:
            probe.connect(str(self.socket_path))
        except (ConnectionRefusedError, FileNotFoundError):
            self.socket_path.unlink()
        except OSError as exc:
            raise RuntimeError(f"cannot verify existing serial worker socket: {exc}") from exc
        else:
            raise RuntimeError(f"serial worker is already running at {self.socket_path}")
        finally:
            probe.close()

    def serve_forever(self) -> None:
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        self._remove_stale_socket()
        self._open_physical()
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener = listener
        try:
            listener.bind(str(self.socket_path))
        except Exception:
            listener.close()
            self.listener = None
            self._close_physical()
            raise
        os.chmod(self.socket_path, 0o660)
        listener.listen(128)
        listener.settimeout(0.5)
        self.worker_thread = threading.Thread(target=self._worker_loop, name="dachs-serial-fifo", daemon=False)
        self.worker_thread.start()
        self.ready_event.set()
        try:
            while not self.stop_event.is_set():
                try:
                    connection, _address = listener.accept()
                except socket.timeout:
                    continue
                except OSError:
                    if self.stop_event.is_set():
                        break
                    raise
                try:
                    self.jobs.put_nowait((time.monotonic(), connection))
                except queue.Full:
                    connection.close()
        finally:
            self.stop()

    def stop(self) -> None:
        if self.stop_event.is_set():
            return
        self.stop_event.set()
        if self.listener is not None:
            try:
                self.listener.close()
            except OSError:
                pass
            self.listener = None
        try:
            self.jobs.put_nowait(None)
        except queue.Full:
            pass
        if self.worker_thread is not None and self.worker_thread is not threading.current_thread():
            self.worker_thread.join(timeout=5.0)
        # Only the FIFO thread closes the physical handle after active lease
        # cleanup. Never race a live write after a bounded join timeout.
        if self.worker_thread is None:
            self._close_physical()
        if self.worker_thread is None or not self.worker_thread.is_alive():
            with suppress(FileNotFoundError):
                self.socket_path.unlink()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="open-dachs-serial-worker",
        description="Queued single-owner Dachs MSR2 serial worker",
    )
    parser.add_argument("--socket", default=os.environ.get("OPEN_DACHS_SERIAL_SOCKET", DEFAULT_SERIAL_WORKER_SOCKET))
    parser.add_argument("--port", type=serial_port_argument, default=os.environ.get("OPEN_DACHS_SERIAL_PORT", "/dev/ttyUSB0"),
                        help="Gerätepfad oder experimentell socket://HOST:PORT einer Netzwerk-Brücke")
    parser.add_argument("--baud", type=int, default=int(os.environ.get("OPEN_DACHS_BAUD", "19200")))
    parser.add_argument("--read-timeout", type=float, default=0.02)
    parser.add_argument("--state-dir", default=os.environ.get("OPEN_DACHS_WEB_DATA_DIR", DEFAULT_STATE_DIR),
                        help="Datenverzeichnis für den Wiederverbindungs-Zähler")
    parser.add_argument("--reconnect-max-per-day", type=reconnect_limit_argument,
                        default=os.environ.get(RECONNECT_MAX_ENV, str(DEFAULT_MAX_PER_DAY)),
                        help="Verbindungsverluste pro 24 h mit automatischer Wiederherstellung (0 = aus, höchstens 10)")
    parser.add_argument("--queue-size", type=int, default=128)
    parser.add_argument("--client-idle-timeout", type=float, default=30.0)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    server = SerialWorkerServer(
        args.socket,
        args.port,
        args.baud,
        args.read_timeout,
        args.queue_size,
        args.client_idle_timeout,
        reconnect_max_per_day=args.reconnect_max_per_day,
        state_dir=args.state_dir,
        usb_reset=usb_reset_adapter if usb_reset_enabled() and not parse_serial_port(args.port).is_network else None,
    )
    if server.reconnect_budget is not None and not server.reconnect_budget.usable():
        print("Open Dachs Serialworker: Wiederverbindungs-Zähler nicht nutzbar (Zustandsdatei unlesbar oder "
              "Verzeichnis nicht beschreibbar); ein Verbindungsverlust bleibt gesperrt", file=sys.stderr, flush=True)

    def stop_worker(_signum, _frame):
        server.stop()

    signal.signal(signal.SIGTERM, stop_worker)
    signal.signal(signal.SIGINT, stop_worker)
    if server.reconnect_budget is not None:
        print(f"Open Dachs Serialworker: automatische Wiederherstellung nach Verbindungsverlust, "
              f"höchstens {args.reconnect_max_per_day} Verluste je 24 h", flush=True)
    if server.port_spec.is_network:
        # Framing (19200 8N1) is configured on the bridge, not by this process.
        print(f"Open Dachs Serialworker: {args.socket} -> {args.port} (Netzwerk-Brücke, experimentell; Baudrate liegt auf der Brücke)", flush=True)
    else:
        print(f"Open Dachs Serialworker: {args.socket} -> {args.port} @ {args.baud}", flush=True)
    try:
        server.serve_forever()
    except TransportError as exc:
        if not server.port_spec.is_network:
            raise
        # A bridge that is unreachable at start is an operator matter, not a crash dump;
        # systemd restarts the unit (Restart=on-failure).
        print(f"Open Dachs Serialworker: Netzwerk-Brücke nicht nutzbar: {exc}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
