"""Port specification for the MSR2 serial line (device path or network bridge).

The default stays a local device path (``/dev/ttyUSB0`` ...).  Optionally a
``socket://HOST:PORT`` URL can name a serial-to-TCP bridge that exposes the
UART transparently.  Everything else that pyserial would accept as a URL
(``loop://``, ``spy://``, ``alt://``, ``rfc2217://`` ...) is refused: only
the reviewed form below may ever reach ``serial.serial_for_url``.

The bridge is neither authenticated nor encrypted and steers a heating
plant, so targets are limited to loopback, private, link-local and other
non-public addresses unless the operator explicitly sets
``OPEN_DACHS_SERIAL_ALLOW_ROUTABLE_HOST=1``.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import ipaddress
import os
import re
import socket
from typing import Callable

ALLOW_ROUTABLE_ENV = "OPEN_DACHS_SERIAL_ALLOW_ROUTABLE_HOST"
MAX_PORT_TEXT = 300
MAX_RESOLVED_ADDRESSES = 4

_PRINTABLE_ASCII = re.compile(r"[\x21-\x7e]+")
_BRACKETED = re.compile(r"\[([0-9A-Fa-f:.]{2,45})\]:([0-9]{1,5})")
_PLAIN = re.compile(r"([^:\[\]]{1,253}):([0-9]{1,5})")
_HOSTNAME_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")


class SerialPortError(ValueError):
    """The configured serial port specification is not acceptable."""


@dataclass(frozen=True)
class SerialPortSpec:
    kind: str  # "device" | "socket"
    value: str  # canonical text (device path or ``socket://host:port``)
    host: str | None = None
    port: int | None = None

    @property
    def is_network(self) -> bool:
        return self.kind == "socket"

    @property
    def label(self) -> str:
        """Text for status/backup fields; never reveals the bridge address."""
        return "socket://(Adresse nicht angezeigt)" if self.is_network else self.value

    def url_for(self, address: str) -> str:
        """URL for one already policy-checked address (never the raw name)."""
        return f"socket://{_format_host(address)}:{self.port}"


def _format_host(host: str) -> str:
    return f"[{host}]" if ":" in host else host


def default_resolver(host: str, port: int, **kwargs):
    return socket.getaddrinfo(host, port, **kwargs)


def allow_routable_from_env() -> bool:
    return os.environ.get(ALLOW_ROUTABLE_ENV, "").strip() == "1"


def _hostname(host: str) -> str:
    if len(host) > 253 or host.endswith("."):
        raise SerialPortError("Hostname der Brücke ist ungültig")
    labels = host.split(".")
    if not all(_HOSTNAME_LABEL.fullmatch(label) for label in labels):
        raise SerialPortError("Brücke muss ein Hostname (RFC 1123) oder eine IP-Adresse sein")
    if labels[-1].isdigit():
        # "127.1", "0x7f.1" and friends are legacy IPv4 spellings, not names.
        raise SerialPortError("Brücke muss eine vollständige IP-Adresse oder ein Hostname sein")
    return host.lower()


def check_address_policy(address: str, *, allow_routable: bool | None = None) -> str:
    """Return the canonical address if it may be used as a bridge target."""
    try:
        parsed = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError as exc:
        raise SerialPortError("Brücken-Adresse ist keine gültige IP-Adresse") from exc
    effective = parsed.ipv4_mapped if getattr(parsed, "ipv4_mapped", None) else parsed
    if effective.is_unspecified or effective.is_multicast:
        raise SerialPortError("Brücken-Adresse muss eine Einzeladresse (Unicast) sein")
    allowed = allow_routable_from_env() if allow_routable is None else allow_routable
    if effective.is_global and not allowed:
        raise SerialPortError(
            "Brücken-Adresse ist öffentlich routbar; die Brücke ist unverschlüsselt und "
            f"ohne Anmeldung. Nur mit ausdrücklichem {ALLOW_ROUTABLE_ENV}=1 erlaubt"
        )
    return str(parsed)


def parse_serial_port(value: object, *, allow_routable: bool | None = None) -> SerialPortSpec:
    """Validate a ``--port``/``OPEN_DACHS_SERIAL_PORT`` value.

    Strings without ``://`` are device paths and keep their historic
    semantics.  Anything with a scheme must be ``socket://HOST:PORT``.
    """
    if not isinstance(value, str) or not value or len(value) > MAX_PORT_TEXT:
        raise SerialPortError("serieller Anschluss fehlt oder ist zu lang")
    if "://" not in value:
        if any(ord(character) < 0x20 or ord(character) == 0x7F for character in value):
            raise SerialPortError("serieller Anschluss enthält Steuerzeichen")
        return SerialPortSpec("device", value)
    if not _PRINTABLE_ASCII.fullmatch(value):
        raise SerialPortError("Netzwerk-Anschluss enthält Leerraum, Steuer- oder Nicht-ASCII-Zeichen")
    scheme, _, rest = value.partition("://")
    if scheme.lower() != "socket":
        raise SerialPortError("nur das Schema socket://HOST:PORT ist erlaubt")
    if any(character in rest for character in "/?#@%\\"):
        raise SerialPortError("socket://HOST:PORT darf weder Anmeldedaten, Pfad, Optionen noch Zonenkennung enthalten")
    match = _BRACKETED.fullmatch(rest)
    if match:
        host_text, port_text = match.groups()
        try:
            address = ipaddress.IPv6Address(host_text)
        except ValueError as exc:
            raise SerialPortError("IPv6-Adresse der Brücke ist ungültig") from exc
        host = check_address_policy(str(address), allow_routable=allow_routable)
    else:
        match = _PLAIN.fullmatch(rest)
        if not match:
            raise SerialPortError("erwartet socket://HOST:PORT (IPv6 in eckigen Klammern, Port Pflicht)")
        host_text, port_text = match.groups()
        try:
            address = ipaddress.IPv4Address(host_text)
        except ValueError:
            host = _hostname(host_text)  # name: policy is enforced per resolved address
        else:
            host = check_address_policy(str(address), allow_routable=allow_routable)
    if not re.fullmatch(r"[1-9][0-9]{0,4}", port_text) or int(port_text) > 65535:
        raise SerialPortError("Port der Brücke muss zwischen 1 und 65535 liegen")
    port = int(port_text)
    return SerialPortSpec("socket", f"socket://{_format_host(host)}:{port}", host, port)


def resolve_bridge_addresses(
    spec: SerialPortSpec,
    *,
    resolver: Callable | None = None,
    allow_routable: bool | None = None,
) -> list[str]:
    """Resolve the bridge once and policy-check EVERY returned address.

    The caller must connect to one of the returned literals, never to the
    name again (DNS rebinding).  One disallowed answer rejects the whole set.
    """
    if not spec.is_network or spec.host is None or spec.port is None:
        raise SerialPortError("kein Netzwerk-Anschluss")
    try:
        ipaddress.ip_address(spec.host)
    except ValueError:
        pass
    else:
        return [check_address_policy(spec.host, allow_routable=allow_routable)]
    try:
        rows = (resolver or default_resolver)(spec.host, spec.port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise SerialPortError(f"Brücke kann nicht aufgelöst werden: {exc}") from exc
    addresses: list[str] = []
    for row in rows:
        address = check_address_policy(str(row[4][0]), allow_routable=allow_routable)
        if address not in addresses:
            addresses.append(address)
    if not addresses:
        raise SerialPortError("Brücke liefert keine Adresse")
    return addresses[:MAX_RESOLVED_ADDRESSES]


def serial_port_argument(value: str) -> str:
    """argparse ``type=``: clean German error instead of a traceback."""
    try:
        return parse_serial_port(value).value
    except SerialPortError as exc:
        raise argparse.ArgumentTypeError(f"ungültiger serieller Anschluss: {exc}") from None
