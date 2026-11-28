"""Splash bootstraps from a peer found over DNS-over-TCP (live 2026-11-19:
Splash's UDP introducer lookup failed with a truncated response and the node
crash-looped)."""

from __future__ import annotations

import struct

import splash_peers

PEER_A = "/ip4/178.63.169.37/tcp/11511/p2p/12D3KooWP6QDYTCccwfUQVAc6jQDvzVY1FtU3WVsAxmVratbbC5V"
PEER_V6 = "/ip6/2a01:4f8::1/tcp/11511/p2p/12D3KooWP6QDYTCccwfUQVAc6jQDvzVY1FtU3WVsAxmVratbbC5V"


def _response(query_id, texts):
    question = splash_peers._encode_name(splash_peers.DEXIE_INTRODUCER) + struct.pack(
        ">HH", 16, 1
    )
    answers = b""
    for text in texts:
        raw = text.encode("ascii")
        rdata = bytes([len(raw)]) + raw
        answers += b"\xc0\x0c" + struct.pack(">HHIH", 16, 1, 60, len(rdata)) + rdata
    header = struct.pack(">HHHHHH", query_id, 0x8180, 1, len(texts), 0, 0)
    return header + question + answers


def test_query_is_a_recursive_txt_question():
    query = splash_peers.build_txt_query("_dnsaddr.splash.dexie.space", 7)
    assert struct.unpack(">HHHHHH", query[:12]) == (7, 0x0100, 1, 0, 0, 0)
    assert query.endswith(b"\x05dexie\x05space\x00" + struct.pack(">HH", 16, 1))


def test_parse_keeps_ipv4_tcp_dnsaddr_peers_only():
    message = _response(9, [f"dnsaddr={PEER_A}", f"dnsaddr={PEER_V6}", "v=spf1"])
    strings = splash_peers.parse_txt_answers(message, 9)
    assert splash_peers.peers_from_txt(strings) == [PEER_A]


def test_parse_rejects_mismatched_response_id():
    message = _response(9, [f"dnsaddr={PEER_A}"])
    try:
        splash_peers.parse_txt_answers(message, 10)
    except ValueError:
        return
    raise AssertionError("mismatched DNS id was accepted")


def test_unreachable_resolvers_fall_back_to_known_peers(monkeypatch):
    def fail(*_args, **_kwargs):
        raise OSError("no network")

    monkeypatch.setattr(splash_peers, "query_txt_over_tcp", fail)
    assert splash_peers.resolve_known_peers() == list(splash_peers.FALLBACK_PEERS)


def test_restart_rotates_to_another_peer():
    peers = ["a", "b", "c"]
    assert [splash_peers.choose_known_peer(peers, n) for n in range(4)] == [
        "a",
        "b",
        "c",
        "a",
    ]
    assert splash_peers.choose_known_peer([], 0) is None


def test_fallback_peers_are_valid_multiaddrs():
    texts = [f"dnsaddr={peer}" for peer in splash_peers.FALLBACK_PEERS]
    assert splash_peers.peers_from_txt(texts) == list(splash_peers.FALLBACK_PEERS)
