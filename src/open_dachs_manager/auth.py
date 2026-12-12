"""MSR2 privilege authentication and PW4 calculation."""

from __future__ import annotations

from dataclasses import dataclass
from contextlib import contextmanager

from .mapping import PackRepository
from .transport import SerialSession, TransportError


AUTH_INPUT_BLOCK_LENGTHS = {20: 70, 22: 70}
AUTH_LEVEL_MIN = 1
AUTH_LEVEL_MAX = 5


def validate_auth_level(value: object, context: str = "Auth-Level") -> int:
    """Return one of the five supported MSR2 privilege levels.

    The original Java UI names roles 1 through 4; the legacy V2 writer and
    backup tools additionally use level 5.  The wire field is one byte wide,
    but the controller echoes arbitrary higher byte values as if they had
    been granted.  The explicit 1..5 boundary prevents that transport echo
    from being mistaken for an unbounded privilege.
    Validation is deliberately strict: booleans, strings and floats do not
    become an auth request through implicit integer conversion.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{context} muss eine ganze Zahl sein")
    if not AUTH_LEVEL_MIN <= value <= AUTH_LEVEL_MAX:
        raise ValueError(
            f"{context} muss zwischen {AUTH_LEVEL_MIN} und {AUTH_LEVEL_MAX} liegen"
        )
    return value


def calculate_pw4(serial_number: str, operating_hours: int) -> str:
    """Calculate the four-digit daily MSR2 password (PW4).

    The verified controller calculation uses the last three serial-number
    characters, the constant 2749 and half the operating hours within the
    latest 10,000-hour window.  The 16-bit result contributes its last four
    decimal digits; the requested auth level is transmitted separately.
    """
    serial_text = str(serial_number).strip()
    serial_tail = int(serial_text[-3:]) if serial_text[-3:].isdigit() else 0
    dez_code = (serial_tail + 2749 + ((int(operating_hours) % 10000) // 2)) & 0xFFFF
    return f"{dez_code % 10000:04d}"


@dataclass(frozen=True)
class AuthInputs:
    """Values read from the controller that determine the current PW4."""

    serial_number: str
    operating_hours: int


def auth_inputs_from_payloads(
    pack: PackRepository,
    block20_payload: bytes,
    block22_payload: bytes,
) -> AuthInputs:
    """Derive PW4 inputs from an existing, complete controller capture.

    Maintenance backups already contain CPU-0 blocks 20 and 22.  Keeping this
    decoding separate from :func:`read_auth_inputs` prevents an otherwise
    easy-to-miss second read of both blocks while still applying the same
    fail-closed identity checks.
    """
    payload20 = bytes(block20_payload)
    payload22 = bytes(block22_payload)
    expected20 = AUTH_INPUT_BLOCK_LENGTHS[20]
    expected22 = AUTH_INPUT_BLOCK_LENGTHS[22]
    if len(payload20) != expected20:
        raise RuntimeError(
            f"block 20 payload has {len(payload20)} bytes, expected {expected20}"
        )
    if len(payload22) != expected22:
        raise RuntimeError(
            f"block 22 payload has {len(payload22)} bytes, expected {expected22}"
        )
    try:
        values20 = {item.key: item.raw for item in pack.decode(20, payload20)}
        values22 = {item.key: item.raw for item in pack.decode(22, payload22)}
    except Exception as exc:
        raise RuntimeError("cannot decode authentication inputs from blocks 20 and 22") from exc
    serial_number = str(values20.get("Hka_Bd_Stat.uchSeriennummer", "")).strip()
    raw_operating_seconds = values22.get("Hka_Bd.ulBetriebssekunden")
    if not serial_number:
        raise RuntimeError("block 20 did not contain a Dachs serial number")
    if raw_operating_seconds is None:
        raise RuntimeError("block 22 did not contain total operating seconds")
    try:
        operating_seconds = int(raw_operating_seconds)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("block 22 contained invalid total operating seconds") from exc
    if operating_seconds < 0:
        raise RuntimeError("block 22 contained negative total operating seconds")
    return AuthInputs(serial_number, operating_seconds // 3600)


def read_auth_inputs(
    session: SerialSession,
    pack: PackRepository,
    timeout: float = 0.9,
) -> AuthInputs:
    """Read the serial number and total operating hours without authenticating."""
    block20 = session.read_block(20, packet=None, timeout=timeout)
    block22 = session.read_block(22, packet=None, timeout=timeout)
    if not block20.ok or not block22.ok:
        raise RuntimeError("cannot read authentication inputs from blocks 20 and 22")
    # Keep interactive authentication compatible with controllers/tests that
    # expose only the decoded prefix.  The maintenance archive uses the strict
    # full-payload helper above because it must prove a complete 42-target
    # capture before it is allowed to become a recovery image.
    values20 = {item.key: item.raw for item in pack.decode(20, block20.payload)}
    values22 = {item.key: item.raw for item in pack.decode(22, block22.payload)}
    serial_number = str(values20.get("Hka_Bd_Stat.uchSeriennummer", "")).strip()
    operating_hours = int(values22.get("Hka_Bd.ulBetriebssekunden", 0) or 0) // 3600
    if not serial_number:
        raise RuntimeError("block 20 did not contain a Dachs serial number")
    return AuthInputs(serial_number, operating_hours)


@dataclass(frozen=True)
class AuthResult:
    serial_number: str
    operating_hours: int
    requested_level: int
    granted_level: int | None
    pw4: str
    response_hex: str | None

    @property
    def ok(self) -> bool:
        # The tested controller echoes arbitrary byte values.  Only an exact
        # response can therefore confirm the requested supported level.
        return self.granted_level == self.requested_level

    def as_dict(self, reveal_secret: bool = False) -> dict:
        out = {
            "serial_number": self.serial_number,
            "operating_hours": self.operating_hours,
            "requested_level": self.requested_level,
            "granted_level": self.granted_level,
            "ok": self.ok,
            "response_hex": self.response_hex,
        }
        if reveal_secret:
            out["pw4"] = self.pw4
        return out


def authenticate(
    session: SerialSession,
    pack: PackRepository,
    level: int,
    pass4_override: str | None = None,
    timeout: float = 0.9,
) -> AuthResult:
    level = validate_auth_level(level)
    inputs = read_auth_inputs(session, pack, timeout)
    serial_number = inputs.serial_number
    operating_hours = inputs.operating_hours
    pw4 = str(pass4_override or calculate_pw4(serial_number, operating_hours)).strip()
    if len(pw4) != 4 or not pw4.isascii() or not pw4.isdigit():
        raise ValueError("PW4 must contain exactly four digits")
    auth_payload = bytes([0x7E]) + pw4.encode("ascii") + bytes([level])
    packet = session.next_packet() if hasattr(session, "next_packet") else 1
    # Retain only in memory, before transmission (including uncertain failure).
    session._auth_cleanup_password = pw4
    response = session.request(auth_payload, packet=packet, timeout=timeout)
    granted = None
    if (response.ack is not None and response.ack.positive is True
            and response.data is not None
            and response.data.payload in (bytes([0xFE, level]), bytes([0xFE, level]) + pw4.encode("ascii"))):
        granted = level
    return AuthResult(serial_number, operating_hours, level, granted, pw4, response.data.payload[:2].hex(" ").upper() if response.data else None)


def validate_deauthentication(response, password: str) -> None:
    """Validate exact PW4 cleanup contract without logging credential bytes."""
    if response.ack is None or response.ack.positive is not True:
        raise TransportError("MSR2 deauthentication did not receive a positive ACK")
    payload = bytes(response.data.payload) if response.data is not None else b""
    if payload not in (b"\xfe\x00", b"\xfe\x00" + password.encode("ascii")):
        raise TransportError("MSR2 deauthentication returned an unexpected redacted response")


def deauthenticate(session, pass4: str, timeout: float = 0.9) -> None:
    password = str(pass4 or "").strip()
    if len(password) != 4 or not password.isascii() or not password.isdigit():
        raise ValueError("PW4 must contain exactly four ASCII digits")
    response = session.request(b"\x7e" + password.encode("ascii") + b"\x00",
                               packet=session.next_packet(), timeout=timeout)
    validate_deauthentication(response, password)
    session._auth_cleanup_password = None


@contextmanager
def authenticated_session(service, session, level: int, pass4: str | None = None):
    """Keep cleanup inside the same lease; never mask an operation failure.

    Cleanup failure after success raises (outcome uncertain, never retry the
    write); after an existing failure it is attached as a note/flag.
    """
    result = None
    original = None
    try:
        if hasattr(session, "__dict__"):
            session._auth_cleanup_confirmed = False
        result = service.authenticate(session, level, pass4)
        if not result.ok:
            raise PermissionError("requested auth level was not granted")
        yield result
    except BaseException as exc:
        original = exc
        raise
    finally:
        password = getattr(result, "pw4", None) or getattr(session, "_auth_cleanup_password", None)
        if password:
            try:
                service.deauthenticate(session, password)
                if hasattr(session, "__dict__"):
                    session._auth_cleanup_confirmed = True
            except Exception as cleanup_error:
                if original is not None:
                    original.add_note("MSR2 deauthentication failed; cleanup uncertain")
                    original.cleanup_uncertain = True
                else:
                    raise TransportError("MSR2 deauthentication failed; write outcome/cleanup uncertain; do not retry") from cleanup_error
