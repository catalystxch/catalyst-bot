"""Find a Splash bootstrap peer without Splash's own DNS introducer lookup.

Splash v0.3 resolves Dexie's introducer (``_dnsaddr.splash.dexie.space``)
over UDP only. The TXT answer is large enough that many home routers return
it truncated, and Splash then exits with "Failed to resolve peers from DNS:
response was truncated; TCP already tried or no other transport available".

CATalyst resolves the same public record over DNS-over-TCP itself and starts
Splash with ``--known-peer``, so no UDP DNS lookup is needed. If the lookup
fails, a fallback list taken from the same record is used. Only the public
introducer hostname is ever sent to the resolver.
"""

from __future__ import annotations

import random
import socket
import struct
from typing import List, Optional

DEXIE_INTRODUCER = "_dnsaddr.splash.dexie.space"
PUBLIC_RESOLVERS = ("1.1.1.1", "8.8.8.8", "9.9.9.9")

# From _dnsaddr.splash.dexie.space on 2026-11-19 (IPv4 entries).
FALLBACK_PEERS = (
    "/ip4/178.63.169.37/tcp/11511/p2p/12D3KooWP6QDYTCccwfUQVAc6jQDvzVY1FtU3WVsAxmVratbbC5V",
    "/ip4/107.172.86.71/tcp/11511/p2p/12D3KooWN6MfQ6oYEQ1sm6WEpHVJXY3eaj6HfjYoJ7KihKFjc3WE",
    "/ip4/46.126.170.92/tcp/11711/p2p/12D3KooWBEn6vmuPFc9qC2pVu6qszdkAZfCNebqqdzRVDRhW23g1",
    "/ip4/88.113.186.249/tcp/34993/p2p/12D3KooWC2BCpeVhtP36Vt3RR7CWsjXKsjJeNACpUY7jmavXPEBk",
)

_TYPE_TXT = 16
_CLASS_IN = 1


def _encode_name(name: str) -> bytes:
    out = b""
    for label in name.strip(".").split("."):
        raw = label.encode("ascii")
        if not 0 < len(raw) < 64:
            raise ValueError("invalid DNS label")
        out += bytes([len(raw)]) + raw
    return out + b"\x00"


def build_txt_query(name: str, query_id: int) -> bytes:
    header = struct.pack(">HHHHHH", query_id & 0xFFFF, 0x0100, 1, 0, 0, 0)
    return header + _encode_name(name) + struct.pack(">HH", _TYPE_TXT, _CLASS_IN)


def _skip_name(message: bytes, offset: int) -> int:
    for _ in range(128):
        if offset >= len(message):
            raise ValueError("truncated DNS name")
        length = message[offset]
        if length == 0:
            return offset + 1
        if length & 0xC0 == 0xC0:
            return offset + 2
        offset += 1 + length
    raise ValueError("DNS name too long")


def parse_txt_answers(message: bytes, query_id: int) -> List[str]:
    """Return every TXT string in the answer section of a DNS response."""

    if len(message) < 12:
        raise ValueError("short DNS response")
    rid, flags, qdcount, ancount, _ns, _ar = struct.unpack(">HHHHHH", message[:12])
    if rid != (query_id & 0xFFFF) or not flags & 0x8000 or flags & 0x000F:
        raise ValueError("unexpected DNS response")
    offset = 12
    for _ in range(qdcount):
        offset = _skip_name(message, offset) + 4
    strings: List[str] = []
    for _ in range(ancount):
        offset = _skip_name(message, offset)
        if offset + 10 > len(message):
            raise ValueError("truncated DNS answer")
        rtype, _rclass, _ttl, rdlength = struct.unpack(
            ">HHIH", message[offset : offset + 10]
        )
        offset += 10
        rdata = message[offset : offset + rdlength]
        offset += rdlength
        if rtype != _TYPE_TXT:
            continue
        cursor = 0
        while cursor < len(rdata):
            length = rdata[cursor]
            strings.append(
                rdata[cursor + 1 : cursor + 1 + length].decode("ascii", "replace")
            )
            cursor += 1 + length
    return strings


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    data = b""
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise ConnectionError("DNS connection closed")
        data += chunk
    return data


def query_txt_over_tcp(name: str, resolver: str, timeout: float = 4.0) -> List[str]:
    query_id = random.randint(0, 0xFFFF)
    query = build_txt_query(name, query_id)
    with socket.create_connection((resolver, 53), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall(struct.pack(">H", len(query)) + query)
        (length,) = struct.unpack(">H", _recv_exact(sock, 2))
        return parse_txt_answers(_recv_exact(sock, length), query_id)


def peers_from_txt(strings) -> List[str]:
    """IPv4 TCP multiaddrs from ``dnsaddr=`` TXT strings, in record order."""

    peers = []
    for text in strings:
        if not text.startswith("dnsaddr="):
            continue
        addr = text[len("dnsaddr=") :].strip()
        parts = addr.split("/")
        if (
            len(parts) == 7
            and parts[1] == "ip4"
            and parts[3] == "tcp"
            and parts[4].isdigit()
            and parts[5] == "p2p"
            and parts[6]
            and addr not in peers
        ):
            peers.append(addr)
    return peers


def resolve_known_peers(timeout: float = 4.0) -> List[str]:
    """Live introducer peers, or the fallback list when DNS is unavailable."""

    for resolver in PUBLIC_RESOLVERS:
        try:
            peers = peers_from_txt(
                query_txt_over_tcp(DEXIE_INTRODUCER, resolver, timeout)
            )
        except (OSError, ValueError, struct.error):
            continue
        if peers:
            return peers
    return list(FALLBACK_PEERS)


def choose_known_peer(peers, attempt: int) -> Optional[str]:
    """Rotate through peers so a crash restart tries a different one."""

    peers = [peer for peer in (peers or []) if peer]
    if not peers:
        return None
    return peers[max(0, int(attempt)) % len(peers)]
