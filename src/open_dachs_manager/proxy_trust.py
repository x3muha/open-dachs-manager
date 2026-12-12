"""Opt-in trust for reverse proxies in front of the web listener.

Without configuration nothing changes: ``X-Forwarded-*`` headers are never
read and the TCP peer is the client.  When ``OPEN_DACHS_TRUSTED_PROXIES``
lists the proxy's address (or network), headers are evaluated *only* for
requests whose TCP peer is in that list.  The loopback operator listener never
receives a trust list (see ``DachsHTTPServer``).
"""
from __future__ import annotations

import ipaddress
import os
from dataclasses import dataclass

TRUSTED_PROXIES_ENV = "OPEN_DACHS_TRUSTED_PROXIES"
ALLOW_BROAD_ENV = "OPEN_DACHS_TRUSTED_PROXIES_ALLOW_BROAD"

# A trusted peer may name any client address. Networks wider than a /16 (IPv4)
# or /48 (IPv6) are almost certainly a mistake and need an explicit opt-in;
# a /0 wildcard is never accepted because it would trust the whole internet.
_MIN_PREFIX = {4: 16, 6: 48}
MAX_FORWARDED_FOR_CHARS = 1024
MAX_FORWARDED_FOR_HOPS = 16

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


class ProxyTrustConfigError(ValueError):
    """Invalid ``OPEN_DACHS_TRUSTED_PROXIES`` value (message is German, user-facing)."""


def normalize_ip(text: object) -> IPAddress | None:
    """Parse one plain IP literal; IPv4-mapped IPv6 becomes IPv4; else ``None``."""
    if not isinstance(text, str):
        return None
    candidate = text.strip()
    if not candidate or len(candidate) > 64:
        return None
    if "%" in candidate:  # IPv6 zone id of a link-local TCP peer
        candidate = candidate.split("%", 1)[0]
    try:
        address = ipaddress.ip_address(candidate)
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def ip_bucket(text: object) -> str:
    """Rate-limit bucket: IPv4 exact, IPv6 per /64 (one customer prefix), else text."""
    address = normalize_ip(text)
    if address is None:
        return str(text)[:128]
    if isinstance(address, ipaddress.IPv6Address):
        return str(ipaddress.ip_network((address, 64), strict=False))
    return str(address)


def parse_trusted_proxies(value: str | None, *, allow_broad: bool = False) -> tuple[IPNetwork, ...]:
    """Strictly parse a comma separated list of IP addresses / CIDR networks."""
    text = (value or "").strip()
    if not text:
        return ()
    networks: list[IPNetwork] = []
    for raw in text.split(","):
        entry = raw.strip()
        if not entry:
            raise ProxyTrustConfigError(
                f"{TRUSTED_PROXIES_ENV}: leerer Eintrag (doppeltes oder abschließendes Komma)"
            )
        if any(char in entry for char in "*?[]") or entry.lower() in {"any", "all", "trust"}:
            raise ProxyTrustConfigError(
                f"{TRUSTED_PROXIES_ENV}: Platzhalter sind nicht erlaubt ({entry[:64]!r}); "
                "nur konkrete IP-Adressen oder CIDR-Netze eintragen"
            )
        try:
            network = ipaddress.ip_network(entry, strict=True)
        except ValueError:
            raise ProxyTrustConfigError(
                f"{TRUSTED_PROXIES_ENV}: ungültiger Eintrag {entry[:64]!r}; erwartet IPv4/IPv6-Adresse "
                "oder CIDR-Netz ohne gesetzte Host-Bits, z. B. 192.0.2.10 oder 198.51.100.0/24"
            ) from None
        if isinstance(network, ipaddress.IPv6Network) and network.network_address.ipv4_mapped is not None:
            raise ProxyTrustConfigError(
                f"{TRUSTED_PROXIES_ENV}: IPv4-mapped-Eintrag {entry[:64]!r} bitte als IPv4 schreiben"
            )
        if network.prefixlen == 0:
            raise ProxyTrustConfigError(
                f"{TRUSTED_PROXIES_ENV}: {entry} würde jede Adresse als Proxy vertrauen und "
                "Forwarded-Header fälschbar machen; nicht erlaubt"
            )
        if network.prefixlen < _MIN_PREFIX[network.version] and not allow_broad:
            raise ProxyTrustConfigError(
                f"{TRUSTED_PROXIES_ENV}: {entry} ist ein sehr großes Netz (kleiner als /"
                f"{_MIN_PREFIX[network.version]}); nur die Proxy-Adresse eintragen oder bewusst "
                f"{ALLOW_BROAD_ENV}=1 setzen"
            )
        networks.append(network)
    return tuple(networks)


@dataclass(frozen=True)
class ClientContext:
    """Effective per-request view of the client behind an optional proxy."""

    ip: str
    scheme: str
    via_trusted_proxy: bool
    peer: str


class ProxyTrust:
    """Immutable trust list; empty (default) means Forwarded headers are never read."""

    def __init__(self, networks: tuple[IPNetwork, ...] = ()):
        self.networks = tuple(networks)

    @classmethod
    def from_env(cls, environ=None) -> "ProxyTrust":
        env = os.environ if environ is None else environ
        allow_broad = str(env.get(ALLOW_BROAD_ENV, "")).strip().lower() in {"1", "true", "yes", "on"}
        return cls(parse_trusted_proxies(env.get(TRUSTED_PROXIES_ENV, ""), allow_broad=allow_broad))

    def __bool__(self) -> bool:
        return bool(self.networks)

    def is_trusted(self, address: IPAddress | None) -> bool:
        return address is not None and any(address in network for network in self.networks)

    def resolve(self, peer: object, headers) -> ClientContext:
        """Return the effective client IP/scheme for one request.

        ``headers`` is an ``email.message.Message``-like object (``get_all``).
        Untrusted peers: every forwarded header is ignored.
        """
        peer_text = str(peer)
        peer_ip = normalize_ip(peer_text)
        direct = ClientContext(str(peer_ip) if peer_ip else peer_text[:128], "http", False, peer_text)
        if not self.networks or not self.is_trusted(peer_ip):
            return direct
        return ClientContext(
            self._forwarded_client(headers) or direct.ip,
            self._forwarded_scheme(headers),
            True,
            peer_text,
        )

    def _forwarded_client(self, headers) -> str | None:
        values = headers.get_all("X-Forwarded-For", []) or []
        if not values:
            return None
        joined = ",".join(str(value) for value in values)
        if len(joined) > MAX_FORWARDED_FOR_CHARS:
            return None
        parts = [part.strip() for part in joined.split(",")]
        if len(parts) > MAX_FORWARDED_FOR_HOPS:
            return None
        # Walk right to left: every trusted hop is infrastructure we control;
        # the first untrusted address is the client as seen by the outermost
        # trusted proxy. Anything to its left is attacker-supplied and unused.
        candidate: IPAddress | None = None
        for part in reversed(parts):
            address = normalize_ip(part)
            if address is None:
                return None  # garbage within the trusted chain: do not guess
            candidate = address
            if not self.is_trusted(address):
                break
        return str(candidate) if candidate is not None else None

    @staticmethod
    def _forwarded_scheme(headers) -> str:
        values = headers.get_all("X-Forwarded-Proto", []) or []
        if not values:
            return "http"
        tokens = [token.strip().lower() for value in values for token in str(value).split(",")]
        if not tokens or len(tokens) > MAX_FORWARDED_FOR_HOPS or any(token not in {"http", "https"} for token in tokens):
            return "http"  # ambiguous or malformed: fall back to the real (plain) connection
        return tokens[-1]  # closest hop wins
