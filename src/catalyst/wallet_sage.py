"""Sage light-wallet RPC client with drop-in Chia-wallet API compatibility

Talks to the Sage light wallet (default ``https://127.0.0.1:9257``), a Rust-based
Chia wallet that connects directly to network peers without a full node. Exposes
the same function signatures as ``wallet_chia.py`` so it is both swappable
through ``wallet.py`` and directly imported by many modules including
``bot_loop``, ``coin_manager``, ``offer_manager``, ``api_server``, ``sage_node``,
and the coin-prep worker.

Key responsibilities:
    - Offer create / list / inspect / cancel with Sage's offered/requested asset format
    - XCH and CAT coin queries keyed by asset_id (no wallet_id abstraction)
    - Native ``split_xch`` / ``split_cat`` endpoints plus transfer helpers
    - Mutual-TLS using configured or platform Sage certificates, reused per thread
      via ``http.client.HTTPSConnection`` for low-latency polling

Amounts are passed and returned as strings and converted to integer mojos
internally. A workaround in ``get_spendable_coins_with_owned_fallback``
compensates for Sage's ``filter_mode="selectable"`` hiding coins locked on both
sides of an active offer. ``cancel_offer`` treats HTTP 404 as success, since the
offer is already gone from the wallet's view.
"""

import builtins
import os
import math
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
import time
import hashlib
import glob
import sys
from collections import Counter
from typing import List, Dict, Optional, Tuple, Any
from decimal import Decimal, ROUND_DOWN
from tx_fees import get_effective_transaction_fee_mojos
from config import cfg
import mutation_gate
import sage_cancel_contract
from cancel_outcomes import (
    CANCEL_FAILED,
    CANCEL_SUBMITTED_UNCONFIRMED,
    CANCEL_UNKNOWN,
    cancellation_result,
    normalize_cancel_response,
    validate_cancel_result,
)

# Silence warnings for localhost self-signed cert
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


_SAGE_RELAY_SUBMIT_RE = re.compile(
    r"Submitting transaction with id ([0-9a-f]{64})(?::|\s)", re.IGNORECASE
)
_SAGE_RELAY_REJECT_RE = re.compile(
    r"Transaction inclusion in mempool failed for all peers with status \d+ "
    r'and error Some\("([A-Z][A-Z0-9_]{2,63})"\), removing transaction'
)
_SAGE_RELAY_SUCCESS = "Transaction inclusion in mempool successful"
_MAX_SAGE_RELAY_LOG_BYTES = 2 * 1024 * 1024

# Mainnet ConsensusConstants serialized by chia_rs 0.30.0. CATalyst's runtime
# intentionally depends on chia_rs rather than the much larger chia-blockchain
# package. Keeping the canonical streamable bytes here lets the packaged app
# ask chia_rs for the exact mempool cost of a Sage-built unsigned bundle.
_MAINNET_CONSENSUS_CONSTANTS_HEX = (
    "000000201000000080400000000008000000000000000000000800000000000000000000"
    "000000000007000000030000018000001200080400090520321c20025803000000780be3"
    "b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855ccd5bb711"
    "83532bff220ba46c268991a3ff07eb358e8255a65c30a2dce0e5fbbbaf5d69c647c919"
    "66170302d18521b0a85663433d161e72c826ed08677b53a74284fa2ef486c7a41cc29f"
    "c99c9d08376161e93dd37817edb8219f42dca7592c4cda186a9cd030f7a130fae4500"
    "5e81cae7a90e0fa205b75f6aebc0d598e0348e0f7d90dff0613e6901e24dae59f1e69"
    "0f18b8f5fbdcf1bb192ac9deaf7de22ad585796bd90bb553c0430b87027ffee08d88aba"
    "0162c6e1abbbcc6b583f2ae7f92ebfdae17b29d83bae476a25ea06f0c4bd57298faddb"
    "bc3ec5ad29b9b86ce5dfd23da14695a188ae5708dd152263c4db883eb27edeb936178d"
    "4d988b8f3ce5fc3d8765d3a597ec1d99663f6c9816d915b9f68613ac94009884c4adda"
    "efcce6af400affffffffffffffff000000028fa6ae000000000000002ee002000003e800"
    "00002000001400000f42400000020000000008c12278000053dcc0fffffffa0012000000"
    "a0dbb000edea40013afcb802fffffffbfffffffcfffffffdfffffffeffffffff"
)


def _parse_transaction_relay_log_text(transaction_id: str, text: str) -> Dict[str, str]:
    """Return Sage's terminal peer-relay outcome for one exact transaction.

    Sage acknowledges ``submit_transaction`` before peer propagation finishes.
    Its local log is the only currently exposed source for the later all-peer
    rejection.  Terminal lines do not repeat the txid, so they are accepted
    only inside the immediately preceding exact submission section.
    """

    safe_txid = str(transaction_id or "").strip().lower().removeprefix("0x")
    if len(safe_txid) != 64 or re.fullmatch(r"[0-9a-f]{64}", safe_txid) is None:
        return {"status": "unknown", "transaction_id": safe_txid}
    if type(text) is not str:
        return {"status": "unknown", "transaction_id": safe_txid}

    active = False
    outcome: Optional[Dict[str, str]] = None
    for line in text.splitlines():
        submitted = _SAGE_RELAY_SUBMIT_RE.search(line)
        if submitted is not None:
            active = submitted.group(1).lower() == safe_txid
            continue
        if not active:
            continue
        if _SAGE_RELAY_SUCCESS in line:
            outcome = {"status": "accepted", "transaction_id": safe_txid}
            active = False
            continue
        rejected = _SAGE_RELAY_REJECT_RE.search(line)
        if rejected is not None:
            outcome = {
                "status": "rejected",
                "transaction_id": safe_txid,
                "reason_code": rejected.group(1),
            }
            active = False

    if outcome is None:
        return {"status": "unknown", "transaction_id": safe_txid}
    outcome["evidence_sha256"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return outcome


def _candidate_sage_relay_log_paths() -> List[str]:
    """Find recent native Sage logs without importing UI/debug-bundle code."""

    roots: List[str] = []
    configured = str(getattr(cfg, "SAGE_DATA_DIR", "") or "").strip()
    if configured:
        roots.append(os.path.expandvars(os.path.expanduser(configured)))
    if sys.platform == "win32":
        for env_name in ("APPDATA", "LOCALAPPDATA"):
            base = os.environ.get(env_name, "").strip()
            if base:
                roots.append(os.path.join(base, "com.rigidnetwork.sage"))
    elif sys.platform == "darwin":
        roots.extend(
            [
                os.path.expanduser(
                    "~/Library/Application Support/com.rigidnetwork.sage"
                ),
                os.path.expanduser("~/Library/Application Support/Sage"),
            ]
        )
    else:
        roots.extend(
            [
                os.path.expanduser("~/.config/com.rigidnetwork.sage"),
                os.path.expanduser("~/.local/share/com.rigidnetwork.sage"),
            ]
        )

    candidates: List[str] = []
    for root in roots:
        for directory in (root, os.path.join(root, "log"), os.path.join(root, "logs")):
            candidates.extend(glob.glob(os.path.join(directory, "app.log*")))
    unique = {
        os.path.normcase(os.path.realpath(path)): path
        for path in candidates
        if os.path.isfile(path)
    }
    return sorted(
        unique.values(), key=lambda path: os.path.getmtime(path), reverse=True
    )[:4]


def get_transaction_relay_outcome(transaction_id: str) -> Dict[str, str]:
    """Read the newest exact native-Sage peer outcome for ``transaction_id``."""

    safe_txid = str(transaction_id or "").strip().lower().removeprefix("0x")
    unknown = {"status": "unknown", "transaction_id": safe_txid}
    for path in _candidate_sage_relay_log_paths():
        try:
            size = os.path.getsize(path)
            with open(path, "rb") as handle:
                if size > _MAX_SAGE_RELAY_LOG_BYTES:
                    handle.seek(-_MAX_SAGE_RELAY_LOG_BYTES, os.SEEK_END)
                raw = handle.read(_MAX_SAGE_RELAY_LOG_BYTES)
            text = raw.decode("utf-8", errors="replace")
        except OSError:
            continue
        result = _parse_transaction_relay_log_text(safe_txid, text)
        if result.get("status") != "unknown":
            result["source"] = "sage_native_log"
            result["source_file"] = os.path.basename(path)
            return result
    return unknown


def _console(msg: str, *, flush: bool = True) -> None:
    """Print to console, replacing unencodable chars on cp1252 Windows terminals."""
    try:
        builtins.print(msg, flush=flush)
    except UnicodeEncodeError:
        builtins.print(
            msg.encode("ascii", "replace").decode("ascii"),
            flush=flush,
        )


_REDACTED = "[REDACTED]"
_TRUNCATED = "[TRUNCATED]"
_CYCLE = "[CYCLE]"
_MAX_SAGE_SCAN_CHARS = 16 * 1024
_MAX_SAGE_EMIT_CHARS = 2 * 1024
_MAX_SAGE_FIELD_NAME_CHARS = 64
_MAX_SAGE_SCALAR_CHARS = 80
_MAX_SANITIZED_DEPTH = 8
_MAX_SANITIZED_COLLECTION_ITEMS = 64
_MAX_SANITIZED_NODES = 256
_ASCII_ATOM_RE = re.compile(r"[A-Za-z0-9._:+/-]{1,80}\Z")
_CAMEL_CASE_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_PEM_BEGIN_RE = re.compile(
    r"-----BEGIN ([A-Z0-9 ]{0,48}(?:PRIVATE KEY|CERTIFICATE))-----"
)
_SAFE_METADATA_NAMES = {
    "auth_method",
    "certificate_status",
    "header_count",
    "private_key_status",
    "seed_count",
    "signature_status",
    "token_presence",
}
_NEGATIVE_CREDENTIAL_NAMES = {
    "keyframe",
    "monkey_count",
    "public_key",
    "token_count",
}
_CREDENTIAL_CONTAINERS = {
    "authorization",
    "cookie",
    "cookies",
    "header",
    "headers",
    "http_headers",
    "proxy_authorization",
    "request_headers",
    "response_headers",
    "set_cookie",
}
_CREDENTIAL_SCALAR_TOKENS = {
    "auth",
    "certificate",
    "cert",
    "credential",
    "credentials",
    "key",
    "mnemonic",
    "passphrase",
    "password",
    "secret",
    "secrets",
    "seed",
    "signature",
    "token",
}
_CREDENTIAL_SEQUENCES = {
    ("access", "token"),
    ("api", "key"),
    ("api", "token"),
    ("auth", "secret"),
    ("auth", "token"),
    ("client", "certificate"),
    ("private", "key"),
    ("puzzle", "reveal"),
    ("refresh", "token"),
    ("seed", "material"),
    ("seed", "phrase"),
    ("wallet", "signature"),
    ("x", "api", "key"),
    ("x", "api", "token"),
}
_FIELD_SAFE = "safe"
_FIELD_CONTAINER = "container"
_FIELD_SCALAR = "scalar"
_FIELD_ORDINARY = "ordinary"


def _normalise_sage_field_name(name: Any) -> tuple[str, ...]:
    """Split snake/camel/acronym-camel/kebab/space names into tokens."""
    camel_spaced = _CAMEL_CASE_BOUNDARY_RE.sub("_", str(name or ""))
    normalised = re.sub(r"[^a-z0-9]+", "_", camel_spaced.lower()).strip("_")
    return tuple(token for token in normalised.split("_") if token)


def _classify_sage_field(name: Any) -> str:
    """Classify a diagnostic field in fail-closed precedence order."""
    raw_name = str(name or "").strip(" \t\"'")
    tokens = _normalise_sage_field_name(name)
    if not tokens:
        return _FIELD_ORDINARY
    normalised = "_".join(tokens)
    if normalised in _SAFE_METADATA_NAMES:
        return _FIELD_SAFE
    if normalised in _NEGATIVE_CREDENTIAL_NAMES:
        return _FIELD_ORDINARY
    if len(raw_name) > _MAX_SAGE_FIELD_NAME_CHARS:
        return _FIELD_SCALAR
    if normalised in _CREDENTIAL_CONTAINERS:
        return _FIELD_CONTAINER
    if any(
        token in {"authorization", "cookie", "cookies", "header", "headers"}
        for token in tokens
    ):
        return _FIELD_CONTAINER
    if normalised.endswith(("_header", "_headers", "_value")) and any(
        token in _CREDENTIAL_SCALAR_TOKENS
        or token in {"authorization", "cookie", "private"}
        for token in tokens[:-1]
    ):
        return _FIELD_CONTAINER
    if any(token in _CREDENTIAL_SCALAR_TOKENS for token in tokens):
        return _FIELD_SCALAR
    if any(
        tokens[index : index + len(sequence)] == sequence
        for sequence in _CREDENTIAL_SEQUENCES
        for index in range(len(tokens) - len(sequence) + 1)
    ):
        return _FIELD_SCALAR
    return _FIELD_ORDINARY


def _is_sensitive_name(name: Any) -> bool:
    """Compatibility predicate backed by the fail-closed classifier."""
    return _classify_sage_field(name) in {_FIELD_CONTAINER, _FIELD_SCALAR}


def _matching_quote_end(text: str, start: int) -> Optional[int]:
    quote = text[start]
    escaped = False
    for index in range(start + 1, len(text)):
        char = text[index]
        if escaped:
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == quote:
            return index + 1
    return None


def _safe_metadata_scalar_end(text: str, start: int) -> Optional[int]:
    if start >= len(text):
        return None
    if text[start] == '"':
        end = _matching_quote_end(text, start)
        if end is None or end - start > _MAX_SAGE_SCALAR_CHARS + 2:
            return None
        try:
            value = _json.loads(text[start:end])
        except (TypeError, ValueError):
            return None
        return end if isinstance(value, str) and len(value) <= 80 else None
    end = start
    while end < len(text) and text[end] not in " \t\r\n,;}]":
        end += 1
    atom = text[start:end]
    if not _ASCII_ATOM_RE.fullmatch(atom):
        return None
    boundary = end
    while boundary < len(text) and text[boundary] in " \t":
        boundary += 1
    if boundary >= len(text) or text[boundary] in "\r\n,;}]":
        return end
    next_separator = min(
        (
            position
            for position in (
                text.find(":", boundary, boundary + _MAX_SAGE_FIELD_NAME_CHARS + 2),
                text.find("=", boundary, boundary + _MAX_SAGE_FIELD_NAME_CHARS + 2),
            )
            if position >= 0
        ),
        default=-1,
    )
    if next_separator >= 0:
        next_name = text[boundary:next_separator].strip(" \t\"'")
        if _classify_sage_field(next_name) != _FIELD_ORDINARY:
            return end
    return None


def _assignment_heads(text: str) -> list[dict[str, Any]]:
    """Find bounded semantic assignment heads with a deterministic scan."""
    heads = []
    boundary_chars = " \t\r\n?&,:;{[(/\"'"
    name_chars = set(
        "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.- \"'"
    )
    folded_positions = bytearray(len(text))
    at_line_start = True
    folded_line = False
    for index, char in enumerate(text):
        if at_line_start:
            folded_line = index > 0 and char in " \t"
            at_line_start = False
        folded_positions[index] = folded_line
        if char in "\r\n":
            at_line_start = True
    for separator in range(len(text)):
        if text[separator] not in ":=":
            continue
        name_end = separator
        while name_end > 0 and text[name_end - 1] in " \t":
            name_end -= 1
        first = max(0, name_end - _MAX_SAGE_FIELD_NAME_CHARS - 2)
        candidates = []
        overlong_name = (
            first > 0
            and text[first - 1] in name_chars
            and all(char in name_chars for char in text[first:name_end])
        )
        if overlong_name:
            candidates.append((first, _TRUNCATED, _FIELD_SCALAR))
        for start in range(first, name_end):
            if start and text[start - 1] not in boundary_chars:
                continue
            candidate = text[start:name_end]
            if not candidate or any(char not in name_chars for char in candidate):
                continue
            stripped = candidate.strip(" \t\"'")
            if not stripped or not stripped[0].isalpha():
                continue
            kind = _classify_sage_field(stripped)
            if kind == _FIELD_ORDINARY:
                continue
            candidates.append((start, stripped, kind))
        if not candidates:
            continue
        value_start = separator + 1
        while value_start < len(text) and text[value_start] in " \t":
            value_start += 1

        def build_head(candidate: tuple[int, str, str]) -> dict[str, Any]:
            start, name, kind = candidate
            safe_end = (
                _safe_metadata_scalar_end(text, value_start)
                if kind == _FIELD_SAFE
                else None
            )
            if kind == _FIELD_SAFE and safe_end is None:
                kind = _FIELD_SCALAR
            return {
                "name": name,
                "name_start": start,
                "value_start": value_start,
                "safe_end": safe_end,
                "kind": kind,
                "folded": bool(folded_positions[start]),
            }

        full_head = build_head(min(candidates, key=lambda item: item[0]))
        safe_suffixes = [
            build_head(candidate)
            for candidate in candidates
            if candidate[2] == _FIELD_SAFE and candidate[0] > full_head["name_start"]
        ]
        valid_safe_suffixes = [
            head for head in safe_suffixes if head["kind"] == _FIELD_SAFE
        ]
        if valid_safe_suffixes:
            safe_suffix = max(valid_safe_suffixes, key=lambda head: head["name_start"])
            heads.append(full_head)
            heads.append(safe_suffix)
            continue
        heads.append(full_head)
    return heads


def _matching_structure_end(text: str, start: int) -> Optional[int]:
    pairs = {"{": "}", "[": "]", "(": ")"}
    stack = [pairs[text[start]]]
    quote = None
    escaped = False
    for index in range(start + 1, len(text)):
        char = text[index]
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
            continue
        if char in {'"', "'"}:
            quote = char
        elif char in pairs:
            stack.append(pairs[char])
        elif char in "}])":
            if not stack or char != stack[-1]:
                return None
            stack.pop()
            if not stack:
                return index + 1
    return None


def _logical_record_end(text: str, start: int, folded: bool) -> int:
    index = start
    while index < len(text):
        if text[index] not in "\r\n":
            index += 1
            continue
        terminator_end = index + 1
        if (
            text[index] == "\r"
            and terminator_end < len(text)
            and text[terminator_end] == "\n"
        ):
            terminator_end += 1
        if folded and terminator_end < len(text) and text[terminator_end] in " \t":
            index = terminator_end + 1
            continue
        return index
    return len(text)


def _redaction_end_before_head(text: str, head_start: int, safe: bool) -> int:
    end = head_start
    while end > 0 and text[end - 1] in " \t":
        end -= 1
    if safe and end > 0 and text[end - 1] in ",;":
        end -= 1
    return end


def _credential_value_end(
    text: str,
    heads: list[dict[str, Any]],
    current_index: int,
) -> int:
    current = heads[current_index]
    start = current["value_start"]
    if start >= len(text):
        return start
    if text[start] in {'"', "'"}:
        return _matching_quote_end(text, start) or len(text)
    if text[start] in "{[(":
        return _matching_structure_end(text, start) or len(text)

    container = current["kind"] == _FIELD_CONTAINER
    record_end = _logical_record_end(text, start, folded=container)
    candidate_index = current_index + 1
    while candidate_index < len(heads):
        if heads[candidate_index]["name_start"] >= record_end:
            break
        value_start = heads[candidate_index]["value_start"]
        group_end = candidate_index + 1
        while group_end < len(heads) and heads[group_end]["value_start"] == value_start:
            group_end += 1
        candidates = [
            candidate
            for candidate in heads[candidate_index:group_end]
            if start < candidate["name_start"] < record_end
            and not (container and candidate["folded"])
        ]
        safe_candidates = [
            candidate for candidate in candidates if candidate["kind"] == _FIELD_SAFE
        ]
        if safe_candidates:
            safe_candidate = max(
                safe_candidates, key=lambda candidate: candidate["name_start"]
            )
            return _redaction_end_before_head(
                text, safe_candidate["name_start"], safe=True
            )
        if not container:
            sensitive_candidates = [
                candidate
                for candidate in candidates
                if candidate["kind"] in {_FIELD_CONTAINER, _FIELD_SCALAR}
            ]
            if sensitive_candidates:
                sensitive_candidate = min(
                    sensitive_candidates,
                    key=lambda candidate: candidate["name_start"],
                )
                return _redaction_end_before_head(
                    text, sensitive_candidate["name_start"], safe=False
                )
        candidate_index = group_end
    return record_end


def _redact_sage_assignments(text: str) -> str:
    """Redact credential values with one bounded state-machine model."""
    heads = _assignment_heads(text)
    ranges = []
    covered_until = 0
    for index, head in enumerate(heads):
        if head["kind"] not in {_FIELD_CONTAINER, _FIELD_SCALAR}:
            continue
        if head["name_start"] < covered_until:
            continue
        end = _credential_value_end(text, heads, index)
        if end > head["value_start"]:
            ranges.append((head["value_start"], end))
            covered_until = end

    if not ranges:
        return text
    parts = []
    cursor = 0
    for start, end in ranges:
        if start < cursor:
            continue
        parts.extend((text[cursor:start], _REDACTED))
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts)


def _redact_pem_blocks(text: str) -> str:
    parts = []
    cursor = 0
    while cursor < len(text):
        match = _PEM_BEGIN_RE.search(text, cursor)
        if match is None:
            parts.append(text[cursor:])
            break
        parts.append(text[cursor : match.start()])
        end_label = f"-----END {match.group(1)}-----"
        block_end = text.find(end_label, match.end())
        parts.append(_REDACTED)
        if block_end < 0:
            cursor = len(text)
            break
        cursor = block_end + len(end_label)
    return "".join(parts)


def _bounded_text(text: str, limit: int, input_was_truncated: bool = False) -> str:
    limit = max(0, min(int(limit), _MAX_SAGE_EMIT_CHARS))
    needs_marker = input_was_truncated or len(text) > limit
    if not needs_marker:
        return text
    if _TRUNCATED in text and len(text) <= limit:
        return text
    if limit < len(_TRUNCATED):
        return ""
    prefix = text[: limit - len(_TRUNCATED)]
    if prefix.endswith("\r"):
        prefix = prefix[:-1]
    for marker in (_REDACTED, _TRUNCATED, _CYCLE):
        marker_start = prefix.rfind("[")
        marker_end = prefix.rfind("]")
        if marker_start > marker_end and marker.startswith(prefix[marker_start:]):
            prefix = prefix[:marker_start]
            break
    return prefix + _TRUNCATED


def _safe_string(value: Any) -> str:
    try:
        return str(value)
    except Exception:
        return f"<{type(value).__name__}>"


def _safe_scalar_value(value: Any) -> bool:
    if value is None or isinstance(value, bool) or isinstance(value, int):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    return isinstance(value, str) and len(value) <= _MAX_SAGE_SCALAR_CHARS


def _bounded_diagnostic_name(value: Any) -> str:
    name = _safe_string(value)
    if 0 < len(name) <= _MAX_SAGE_FIELD_NAME_CHARS:
        return name
    return _TRUNCATED


def _sanitize_sage_data(value: Any, limit: int = 80) -> Any:
    """Recursively sanitize diagnostic data with depth/node/cycle bounds."""
    context = {"nodes": 0, "active": set()}

    def sanitize(item: Any, depth: int) -> Any:
        context["nodes"] += 1
        if context["nodes"] > _MAX_SANITIZED_NODES or depth > _MAX_SANITIZED_DEPTH:
            return _TRUNCATED
        if isinstance(item, dict):
            identity = id(item)
            if identity in context["active"]:
                return _CYCLE
            context["active"].add(identity)
            result = {}
            try:
                for index, (key, child) in enumerate(item.items()):
                    if index >= _MAX_SANITIZED_COLLECTION_ITEMS:
                        result["_truncated_items"] = _TRUNCATED
                        break
                    raw_key = _safe_string(key)
                    safe_key = _bounded_diagnostic_name(key)
                    if not 0 < len(raw_key) <= _MAX_SAGE_FIELD_NAME_CHARS:
                        result[safe_key] = _REDACTED
                        continue
                    kind = _classify_sage_field(safe_key)
                    if kind == _FIELD_SAFE:
                        result[safe_key] = (
                            child if _safe_scalar_value(child) else _REDACTED
                        )
                    elif kind in {_FIELD_CONTAINER, _FIELD_SCALAR}:
                        result[safe_key] = _REDACTED
                    else:
                        result[safe_key] = sanitize(child, depth + 1)
            finally:
                context["active"].remove(identity)
            return result
        if isinstance(item, (list, tuple)):
            identity = id(item)
            if identity in context["active"]:
                return _CYCLE
            context["active"].add(identity)
            try:
                result = [
                    sanitize(child, depth + 1)
                    for child in item[:_MAX_SANITIZED_COLLECTION_ITEMS]
                ]
                if len(item) > _MAX_SANITIZED_COLLECTION_ITEMS:
                    result.append({_TRUNCATED: _TRUNCATED})
                return result
            finally:
                context["active"].remove(identity)
        if isinstance(item, (int, float, bool)) or item is None:
            return (
                item
                if not isinstance(item, float) or math.isfinite(item)
                else _REDACTED
            )
        return _sanitize_sage_text(item, min(int(limit), _MAX_SAGE_SCALAR_CHARS))

    return sanitize(value, 0)


def _sanitize_sage_text(value: Any, limit: int = 500) -> str:
    """Sanitize bounded free text, parsing valid JSON before text scanning."""
    raw = _safe_string(value)
    input_was_truncated = len(raw) > _MAX_SAGE_SCAN_CHARS
    text = raw[:_MAX_SAGE_SCAN_CHARS]
    try:
        parsed = _json.loads(text)
    except (TypeError, ValueError):
        parsed = None
        parsed_json = False
    else:
        parsed_json = True

    if parsed_json:
        serialized = _json.dumps(
            _sanitize_sage_data(parsed),
            ensure_ascii=False,
            separators=(",", ":"),
        )
        bounded_limit = max(0, min(int(limit), _MAX_SAGE_EMIT_CHARS))
        if not input_was_truncated and len(serialized) <= bounded_limit:
            return serialized
        fallback = _json.dumps({"_truncated": _TRUNCATED}, separators=(",", ":"))
        return fallback if len(fallback) <= bounded_limit else ""

    text = _redact_pem_blocks(text)
    text = _redact_sage_assignments(text)
    return _bounded_text(text, limit, input_was_truncated)


def _summarize_sage_payload(value: Any) -> Any:
    """Summarize payload keys/types/sizes without copying arbitrary values."""
    context = {"nodes": 0, "active": set()}

    def scalar_summary(item: Any) -> dict[str, Any]:
        if item is None:
            return {"type": "null"}
        if isinstance(item, bool):
            return {"type": "bool"}
        if isinstance(item, (int, float)):
            return {"type": "number"}
        if isinstance(item, (str, bytes, bytearray)):
            return {"type": "string", "size": len(item)}
        return {"type": type(item).__name__}

    def summarize(item: Any, depth: int) -> Any:
        context["nodes"] += 1
        if context["nodes"] > _MAX_SANITIZED_NODES or depth > _MAX_SANITIZED_DEPTH:
            return _TRUNCATED
        if isinstance(item, dict):
            identity = id(item)
            if identity in context["active"]:
                return _CYCLE
            context["active"].add(identity)
            fields = {}
            try:
                for index, (key, child) in enumerate(item.items()):
                    if index >= _MAX_SANITIZED_COLLECTION_ITEMS:
                        fields["_truncated_items"] = _TRUNCATED
                        break
                    raw_key = _safe_string(key)
                    safe_key = _bounded_diagnostic_name(key)
                    if not 0 < len(raw_key) <= _MAX_SAGE_FIELD_NAME_CHARS:
                        fields[safe_key] = _REDACTED
                        continue
                    kind = _classify_sage_field(safe_key)
                    if kind == _FIELD_SAFE:
                        fields[safe_key] = (
                            child if _safe_scalar_value(child) else _REDACTED
                        )
                    elif kind in {_FIELD_CONTAINER, _FIELD_SCALAR}:
                        fields[safe_key] = _REDACTED
                    else:
                        fields[safe_key] = summarize(child, depth + 1)
            finally:
                context["active"].remove(identity)
            return {"type": "object", "size": len(item), "fields": fields}
        if isinstance(item, (list, tuple)):
            identity = id(item)
            if identity in context["active"]:
                return _CYCLE
            context["active"].add(identity)
            try:
                item_summaries = [
                    summarize(child, depth + 1)
                    for child in item[:_MAX_SANITIZED_COLLECTION_ITEMS]
                ]
                if len(item) > _MAX_SANITIZED_COLLECTION_ITEMS:
                    item_summaries.append(_TRUNCATED)
            finally:
                context["active"].remove(identity)
            return {"type": "array", "size": len(item), "items": item_summaries}
        return scalar_summary(item)

    return summarize(value, 0)


def _safe_metadata_from_text(text: str) -> dict[str, Any]:
    metadata = {}
    sanitized = _redact_sage_assignments(_redact_pem_blocks(text))
    for head in _assignment_heads(sanitized):
        if head["kind"] != _FIELD_SAFE or head["safe_end"] is None:
            continue
        source_value = sanitized[head["value_start"] : head["safe_end"]]
        if source_value.startswith('"'):
            try:
                value = _json.loads(source_value)
            except (TypeError, ValueError):
                continue
        elif source_value == "true":
            value = True
        elif source_value == "false":
            value = False
        elif source_value == "null":
            value = None
        else:
            value = source_value
        metadata["_".join(_normalise_sage_field_name(head["name"]))] = value
    return metadata


def _summarize_sage_response(raw: str) -> Any:
    bounded = raw[:_MAX_SAGE_SCAN_CHARS]
    try:
        parsed = _json.loads(bounded)
    except (TypeError, ValueError):
        summary = {"type": "text", "size": len(raw)}
        metadata = _safe_metadata_from_text(bounded)
        if metadata:
            summary["metadata"] = metadata
        return summary
    return _summarize_sage_payload(parsed)


_KNOWN_SAGE_OPERATIONAL_CODES = {
    "ALREADY_INCLUDING_TRANSACTION",
    "BAD_AGGREGATE_SIGNATURE",
    "MEMPOOL_CONFLICT",
    "NO_SPENDABLE_COINS",
    "UNKNOWN_UNSPENT",
}
_STABLE_CODE_RE = re.compile(r"[A-Z][A-Z0-9_]{2,63}\Z")


def _stable_sage_code(value: Any, allow_known_prefix: bool) -> Optional[str]:
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if candidate in _KNOWN_SAGE_OPERATIONAL_CODES:
        return candidate
    if allow_known_prefix:
        for code in _KNOWN_SAGE_OPERATIONAL_CODES:
            if (
                candidate == code
                or candidate.startswith(code + " ")
                or candidate.startswith(code + ":")
            ):
                return code
    return None


def _classify_sage_response_error(parsed: Any, raw: str) -> Optional[str]:
    """Extract a stable code from explicit fields or an anchored text record."""
    if isinstance(parsed, dict):
        for field in ("error_code", "code"):
            code = _stable_sage_code(parsed.get(field), allow_known_prefix=False)
            if code:
                return code
        for field in ("error", "error_message", "status"):
            code = _stable_sage_code(parsed.get(field), allow_known_prefix=True)
            if code:
                return code
        return None
    return _stable_sage_code(raw.lstrip(), allow_known_prefix=True)


def _sage_response_is_application_failure(parsed: Any) -> bool:
    if not isinstance(parsed, dict):
        return False
    if parsed.get("success") is False:
        return True
    if parsed.get("error") or parsed.get("error_message"):
        return True
    return str(parsed.get("status") or "").strip().lower() in {
        "error",
        "failed",
        "failure",
    }


# Sage defaults to port 9257 — uses HTTPS with self-signed cert
# IMPORTANT: use 127.0.0.1 (not localhost) to match Sage's actual bind address
WALLET_URL = cfg.SAGE_RPC_URL.rstrip("/")
CERT_PATH = cfg.SAGE_CERT_PATH
KEY_PATH = cfg.SAGE_KEY_PATH

# --- Deterministic client certificate resolution ---
# Sage RPC requires the configured or installed Sage wallet certificate pair.


def _generate_self_signed_cert(cert_path, key_path):
    """Generate a self-signed certificate for Sage RPC client auth.

    Uses Python's built-in ssl module if available, otherwise falls back
    to creating a minimal self-signed cert via subprocess (openssl).
    """
    try:
        # Try using cryptography library (may already be installed for Chia)
        from cryptography import x509
        from cryptography.x509.oid import NameOID
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        import datetime

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        now = datetime.datetime.now(datetime.timezone.utc)
        subject = issuer = x509.Name(
            [
                x509.NameAttribute(NameOID.COMMON_NAME, "sage-bot-client"),
                x509.NameAttribute(NameOID.ORGANIZATION_NAME, "CATalyst Bot"),
            ]
        )
        cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(issuer)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now)
            .not_valid_after(now + datetime.timedelta(days=3650))
            .sign(key, hashes.SHA256())
        )

        os.makedirs(os.path.dirname(cert_path), exist_ok=True)
        with open(key_path, "wb") as f:
            f.write(
                key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.TraditionalOpenSSL,
                    serialization.NoEncryption(),
                )
            )
        # Restrict private key to owner-only access
        try:
            import stat

            os.chmod(key_path, stat.S_IRUSR | stat.S_IWUSR)  # 0o600
        except OSError:
            pass  # Windows may not support POSIX permissions fully
        with open(cert_path, "wb") as f:
            f.write(cert.public_bytes(serialization.Encoding.PEM))

        _console("✅ [Sage] Generated self-signed client cert")
        return True
    except ImportError:
        _console(
            "⚠️  [Sage] 'cryptography' package not installed — cannot generate client cert"
        )
        _console("   Install it with: pip install cryptography --break-system-packages")
        return False
    except Exception as e:
        _console(f"⚠️  [Sage] Failed to generate client cert: {e}")
        return False


def resolve_client_cert_paths(
    configured_cert: str,
    configured_key: str,
    platform_ssl_dirs: List[str],
) -> Tuple[str, str]:
    """Resolve Sage TLS paths without reading files or creating certificates."""
    if configured_cert and configured_key:
        return configured_cert, configured_key
    for ssl_dir in platform_ssl_dirs:
        if ssl_dir:
            return (
                os.path.join(ssl_dir, "wallet.crt"),
                os.path.join(ssl_dir, "wallet.key"),
            )
    return "", ""


def _platform_sage_ssl_dirs(sage_data_dir: str) -> List[str]:
    """Find existing platform Sage TLS directories without importing sage_node."""
    import platform

    roots = [sage_data_dir] if sage_data_dir else []
    for key in ("SAGE_HOME", "SAGE_ALLOWED_CERT_ROOTS"):
        roots.extend(path for path in os.getenv(key, "").split(os.pathsep) if path)
    system = platform.system()
    if system == "Windows":
        appdata = os.environ.get("APPDATA")
        localappdata = os.environ.get("LOCALAPPDATA")
        userprofile = os.environ.get("USERPROFILE")
        if appdata:
            roots.append(os.path.join(appdata, "com.rigidnetwork.sage"))
        if localappdata:
            roots.extend(
                [
                    os.path.join(localappdata, "com.rigidnetwork.sage"),
                    os.path.join(localappdata, "Sage"),
                    os.path.join(localappdata, "sage"),
                ]
            )
        if userprofile:
            roots.extend(
                [
                    os.path.join(
                        userprofile, "AppData", "Roaming", "com.rigidnetwork.sage"
                    ),
                    os.path.join(
                        userprofile, "AppData", "Local", "com.rigidnetwork.sage"
                    ),
                ]
            )
    elif system == "Darwin":
        roots.extend(
            [
                os.path.expanduser(
                    "~/Library/Application Support/com.rigidnetwork.sage"
                ),
                os.path.expanduser("~/Library/Application Support/Sage"),
            ]
        )
    else:
        roots.extend(
            [
                os.path.join(
                    os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")),
                    "com.rigidnetwork.sage",
                ),
                os.path.join(
                    os.environ.get(
                        "XDG_DATA_HOME", os.path.expanduser("~/.local/share")
                    ),
                    "com.rigidnetwork.sage",
                ),
            ]
        )

    result = []
    for root in roots:
        ssl_dir = (
            root
            if os.path.basename(os.path.normpath(root)).lower() == "ssl"
            else os.path.join(root, "ssl")
        )
        cert_path = os.path.join(ssl_dir, "wallet.crt")
        key_path = os.path.join(ssl_dir, "wallet.key")
        if (
            os.path.isfile(cert_path)
            and os.path.isfile(key_path)
            and ssl_dir not in result
        ):
            result.append(ssl_dir)
    return result


def _connection_settings() -> Tuple[str, str, str, str]:
    """Return cfg settings with explicit process overrides for startup helpers."""
    url, cert_path, key_path, data_dir = cfg.sage_connection_settings()
    if os.getenv("_CATALYST_PRESERVE_PROCESS_ENV") == "1":
        url = os.getenv("SAGE_RPC_URL") or url
        data_dir = os.getenv("SAGE_DATA_DIR") or data_dir
        process_cert = os.getenv("SAGE_CERT_PATH")
        process_key = os.getenv("SAGE_KEY_PATH")
        if process_cert and process_key:
            cert_path, key_path = process_cert, process_key
    return url, cert_path, key_path, data_dir


_initial_url, _initial_cert, _initial_key, _initial_data_dir = _connection_settings()
WALLET_URL = _initial_url.rstrip("/")
CERT_PATH, KEY_PATH = resolve_client_cert_paths(
    _initial_cert,
    _initial_key,
    _platform_sage_ssl_dirs(_initial_data_dir),
)

# Sage doesn't use wallet IDs — but we keep the constant for API compatibility.
# Other modules import WALLET_ID_XCH for offer_dict keys.
# For Sage, offers use asset_id strings instead of wallet IDs, but the
# calling code passes this constant as a dict key. The create_offer()
# function below translates wallet_id keys into Sage's make_offer format.
WALLET_ID_XCH = int(os.getenv("CHIA_WALLET_ID_XCH", "1"))

# CAT asset ID — Sage needs this to query CAT coins (instead of wallet_id)
_CAT_ASSET_ID = os.getenv("CAT_ASSET_ID", "")

# Mapping from synthetic wallet_id → asset_id for multi-CAT discovery.
# Populated by get_wallets() when Sage's get_cats endpoint returns results.
# Allows get_wallet_balance() etc. to resolve any CAT, not just the configured one.
_wallet_id_to_asset_id: dict = {}
SAGE_ACTIVE_CAT_WALLET_ID = 2

HEADERS = {"Content-Type": "application/json"}

WALLET_DEBUG = os.getenv("WALLET_DEBUG", "false").lower() == "true"

# Sage has no full node — these stubs exist for adapter compatibility.
# Modules that check FULL_NODE_URL will get None and skip full-node-only logic.
FULL_NODE_URL = None
FULL_NODE_CERT = None
FULL_NODE_KEY = None

# requests.Session stub — Sage uses raw http.client, not requests.
# Some modules reference wallet.session for timeout config.
session = None

_TLS_VERIFY = False

# --- Direct HTTPS connection (bypasses requests/urllib3 SSL quirks) ---
import selectors
import ssl
import http.client
import json as _json


def _parse_sage_rpc_url(url: str) -> Tuple[str, int]:
    _url_body = (
        (url or "https://127.0.0.1:9257")
        .replace("https://", "")
        .replace("http://", "")
        .rstrip("/")
    )
    if ":" in _url_body:
        host, _port_str = _url_body.split(":", 1)
        port = int(_port_str)
    else:
        host = _url_body
        port = 9257

    # IPv4/IPv6 dual-stack gotcha on Windows: Sage binds to 127.0.0.1 only,
    # but Python's getaddrinfo("localhost", ...) on modern Windows returns
    # the IPv6 [::1] address FIRST. Normalising local aliases avoids stalls.
    if host.lower() in ("localhost", "localhost.localdomain"):
        host = "127.0.0.1"
    return host, port


# Parse host/port once at module level; reload_connection_settings refreshes it
# if the setup flow writes a new SAGE_RPC_URL or cert path.
_SAGE_HOST, _SAGE_PORT = _parse_sage_rpc_url(WALLET_URL)


class _SageRPCFailure(Exception):
    """Typed failure that retains only bounded, sanitized diagnostics."""

    error_code = "SAGE_RPC_ERROR"

    def __init__(
        self,
        *_discarded_remote_text: Any,
        status: Optional[int] = None,
        response_summary: Any = None,
        error_code: Optional[str] = None,
    ) -> None:
        self.status = status
        self.response_summary = response_summary
        if error_code:
            self.error_code = error_code
        super().__init__(self.error_code)


class SageMempoolConflict(_SageRPCFailure):
    """Raised when Sage reports a MEMPOOL_CONFLICT — two transactions tried to spend the same coin."""

    error_code = "MEMPOOL_CONFLICT"


class SageUnknownUnspent(_SageRPCFailure):
    """Raised when Sage reports UNKNOWN_UNSPENT — the coin doesn't exist in the UTXO set.

    Common causes:
    - Coin hasn't confirmed on-chain yet (pool coin created but not spendable)
    - Coin was already spent by another transaction
    - Stale coin ID from a previous state
    """

    error_code = "UNKNOWN_UNSPENT"


class SageAlreadyIncluding(_SageRPCFailure):
    """Raised when Sage reports ALREADY_INCLUDING_TRANSACTION — the cancel TX
    is already in the mempool from a previous submit. This is effectively a
    success: the cancel is in flight and just needs blocks to confirm.
    """

    error_code = "ALREADY_INCLUDING_TRANSACTION"


class SageOperationalError(_SageRPCFailure):
    """Raised for a stable Sage code without a dedicated exception type."""


class SageHTTPError(_SageRPCFailure, ConnectionError):
    """HTTP failure whose raw response is discarded at the transport boundary."""

    error_code = "SAGE_HTTP_ERROR"


class SageConnectionError(_SageRPCFailure, ConnectionError):
    """Transport failure whose exception text is discarded at the boundary."""

    error_code = "SAGE_CONNECTION_ERROR"


def _sage_tx_error_level(kind: str, endpoint: str) -> str:
    """Classify Sage transaction errors for operator-facing logs."""
    kind_norm = str(kind or "").upper()
    endpoint_norm = str(endpoint or "").lower()
    if (
        kind_norm
        in {
            "MEMPOOL_CONFLICT",
            "ALREADY_INCLUDING",
            "ALREADY_INCLUDING_TRANSACTION",
        }
        and "cancel" in endpoint_norm
    ):
        return "info"
    return "warning"


# ---- Sage RPC result validation ----


def _rpc_succeeded(result) -> bool:
    """Check if an RPC result represents a successful response.

    rpc() returns structured error dicts on transport/HTTP errors
    (e.g., {"success": False, "error": "Sage HTTP 500: ..."}),
    or None on unexpected exceptions. This function distinguishes
    genuine success from those failure modes.
    """
    if not isinstance(result, dict):
        return False
    if result.get("success") is False:
        return False
    if result.get("error") or result.get("error_message"):
        return False
    status = str(result.get("status") or "").strip().lower()
    if status in ("error", "failed", "failure"):
        return False
    return True


# ---- Sage initialization state ----
# Sage requires an explicit `initialize` RPC before wallet reads work.
# sage_login() calls sage_initialize(), but GUI/API read paths can race
# ahead before login finishes. This guard prevents those early reads from
# hitting un-initialized Sage and returning garbage/errors.
import threading as _thr
import time as _time
import socket as _sock

_init_lock = _thr.Lock()
_init_ok = False
_init_last_attempt = 0.0
# Cooldown MUST exceed the RPC timeout below, otherwise callers that were
# queued on _init_lock during a failing attempt will immediately retry the
# moment the lock releases — you get an N-caller × 8-second pile-up on
# startup when Sage is down.
_INIT_RETRY_SECS = 45.0
# Quick reachability pre-check timeout. If Sage's RPC port isn't even
# accepting connections, we want to know that in milliseconds so the
# startup path isn't held hostage waiting for HTTP/TLS timeouts.
_INIT_REACHABILITY_TIMEOUT = 0.5
# RPC timeout for the initialize call itself. 8s is enough for a healthy
# Sage to respond; if Sage is reachable but sluggish we don't want to
# block forever.
_INIT_RPC_TIMEOUT = 8


def _sage_rpc_port_reachable() -> bool:
    """Fast TCP reachability probe for the Sage RPC port.

    Returns True if something is listening, False otherwise. Never raises.
    Uses a sub-second timeout so startup paths aren't held hostage to
    HTTP/TLS timeouts when Sage isn't running.
    """
    s = _sock.socket(_sock.AF_INET, _sock.SOCK_STREAM)
    try:
        s.settimeout(_INIT_REACHABILITY_TIMEOUT)
        s.connect((_SAGE_HOST, _SAGE_PORT))
        return True
    except Exception:
        return False
    finally:
        try:
            s.close()
        except Exception:
            pass


def ensure_initialized(force_retry: bool = False, *, _identity_recheck=None) -> bool:
    """Ensure Sage wallet manager has been initialized.

    Returns True if already initialized or initialization succeeds now.
    Uses a retry cooldown (_INIT_RETRY_SECS) instead of a permanent
    failure latch — transient errors don't permanently wedge the bot.

    Thread-safe: the actual RPC call happens inside _init_lock to prevent
    concurrent init attempts.

    Fast-fails when the Sage RPC port is not listening, so startup paths
    don't pay the full HTTP/TLS timeout on every caller when Sage is down.
    """
    global _init_ok, _init_last_attempt
    with _init_lock:
        if _init_ok:
            return True

        now = _time.time()
        if (
            not force_retry
            and _init_last_attempt
            and (now - _init_last_attempt) < _INIT_RETRY_SECS
        ):
            return False

        # Fast reachability pre-check — if Sage isn't listening at all,
        # record the attempt and bail immediately without paying the
        # multi-second HTTP/TLS timeout. This is the critical fix for
        # startup: with Sage down, the caller returns in <1s instead of
        # ~8s, and the cooldown still prevents retries for 45s.
        if not _sage_rpc_port_reachable():
            _init_last_attempt = _time.time()
            _console(
                f"  [Sage] RPC port {_SAGE_HOST}:{_SAGE_PORT} unreachable — skipping initialize"
            )
            return False

        # Attempt initialization under the lock.
        # Some Sage versions don't have /initialize (returns 404) — that's OK,
        # it means the wallet doesn't require explicit init.
        if _identity_recheck is not None:
            _identity_recheck("sage_initialize")
        try:
            result = rpc(
                "initialize",
                {},
                timeout=_INIT_RPC_TIMEOUT,
                _identity_recheck=_identity_recheck,
            )
            if _rpc_succeeded(result):
                _console("  [Sage] initialize OK")
            elif isinstance(result, dict) and result.get("http_status") == 404:
                _console(
                    "  [Sage] initialize endpoint not found (Sage version doesn't require it) — OK"
                )
            else:
                _console(f"  [Sage] INIT FAILED: initialize returned {result!r}")
                # Record attempt time at the END of a failed attempt so
                # the cooldown starts from now, not from when we acquired
                # the lock. This prevents waiting-caller pile-ups.
                _init_last_attempt = _time.time()
                return False
            _init_ok = True
            return True
        except mutation_gate.MutationBlocked:
            raise
        except Exception as e:
            _console(f"  [Sage] INIT FAILED: initialize error: {e}")
            _init_last_attempt = _time.time()
            return False


def is_initialized() -> bool:
    """Return True once Sage RPC initialization has succeeded in this process."""
    return bool(_init_ok)


# Thread-local connection cache — reuses TLS connections within a thread.
# Eliminates ~100-200ms TLS handshake overhead per RPC call.
_conn_local = _thr.local()


def reload_connection_settings() -> None:
    """Reload Sage RPC/cert paths after the GUI writes first-run settings."""
    global WALLET_URL, CERT_PATH, KEY_PATH, _SAGE_HOST, _SAGE_PORT
    global _init_ok, _init_last_attempt

    url, cert_path, key_path, data_dir = _connection_settings()
    WALLET_URL = url.rstrip("/")
    CERT_PATH, KEY_PATH = resolve_client_cert_paths(
        cert_path, key_path, _platform_sage_ssl_dirs(data_dir)
    )
    _SAGE_HOST, _SAGE_PORT = _parse_sage_rpc_url(WALLET_URL)
    _conn_local.conn = None
    _init_ok = False
    _init_last_attempt = 0.0


def _sage_socket_dropped(sock) -> bool:
    """Has Sage closed this idle connection?

    Nothing is owed to us between requests, so a readable idle socket means
    the other end closed it. Wallet actions are never replayed, so sending one
    on a dead connection would fail it even though Sage is running.
    """
    if not callable(getattr(sock, "fileno", None)):
        return False
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(sock, selectors.EVENT_READ)
            return bool(selector.select(timeout=0))
    except (OSError, ValueError):
        return True


def _get_sage_connection(timeout: int = 10):
    """Get or create a thread-local HTTPS connection to Sage.

    Reuses the existing connection if alive, creates a new one otherwise.
    """
    conn = getattr(_conn_local, "conn", None)
    if conn is not None:
        # Check if the existing connection is still usable
        try:
            sock = getattr(conn, "sock", None)
            if sock is not None:
                if not _sage_socket_dropped(sock):
                    conn.timeout = timeout
                    return conn
                conn.close()
        except Exception:
            pass

    # Build SSL context
    ctx = ssl._create_unverified_context()
    if CERT_PATH and KEY_PATH:
        ctx.load_cert_chain(CERT_PATH, KEY_PATH)

    conn = http.client.HTTPSConnection(
        _SAGE_HOST, _SAGE_PORT, timeout=timeout, context=ctx
    )
    _conn_local.conn = conn
    return conn


def _raise_sage_response_failure(
    code: Optional[str], status: Optional[int], response_summary: Any
) -> None:
    failure_args = {"status": status, "response_summary": response_summary}
    if code == "MEMPOOL_CONFLICT":
        raise SageMempoolConflict(**failure_args)
    if code == "UNKNOWN_UNSPENT":
        raise SageUnknownUnspent(**failure_args)
    if code == "ALREADY_INCLUDING_TRANSACTION":
        raise SageAlreadyIncluding(**failure_args)
    if code:
        raise SageOperationalError(error_code=code, **failure_args)
    raise SageHTTPError(**failure_args)


# A response can disappear after Sage has accepted a POST. Only endpoints
# whose replay cannot create a wallet effect may retry an ambiguous transport
# failure. Unknown endpoints fail closed until they are classified.
_RETRYABLE_SAGE_READ_ENDPOINTS = frozenset(
    {
        "get_are_coins_spendable",
        "get_cats",
        "get_coins",
        "get_coins_by_ids",
        "get_derivations",
        "get_key",
        "get_keys",
        "get_wallet",
        "get_wallets",
        "get_offer",
        "get_offers",
        "get_peers",
        "get_pending_transactions",
        "get_spendable_coin_count",
        "get_sync_status",
        "get_transaction",
        "get_transactions",
        "get_version",
        "view_offer",
    }
)


def _sage_post(
    path: str,
    payload: dict,
    timeout: int = 10,
    *,
    retry_transport_error: Optional[bool] = None,
    _identity_recheck=None,
):
    """Low-level HTTPS POST to Sage, bypassing requests library entirely.

    Uses http.client + ssl for complete control over TLS negotiation.
    Presents our self-signed client cert for mutual TLS authentication.
    Reuses thread-local connections for performance.
    """
    body = _json.dumps(payload).encode("utf-8")
    headers_dict = {"Content-Type": "application/json", "Connection": "keep-alive"}
    if retry_transport_error is None:
        retry_transport_error = path.strip("/") in _RETRYABLE_SAGE_READ_ENDPOINTS

    try:
        conn = _get_sage_connection(timeout)
        try:
            if _identity_recheck is not None:
                # HTTPConnection.request() connects lazily. Finish the TLS
                # handshake before the final lease check and request send.
                connect = getattr(conn, "connect", None)
                if getattr(conn, "sock", None) is None and callable(connect):
                    connect()
                _identity_recheck(f"rpc:{path}:send")
            conn.request(
                "POST", "/" + path.lstrip("/"), body=body, headers=headers_dict
            )
            resp = conn.getresponse()
            data = resp.read().decode("utf-8")
        except mutation_gate.MutationBlocked:
            raise
        except Exception:
            # Connection was stale — recreate and retry once.
            _conn_local.conn = None
            if not retry_transport_error:
                raise
            ctx = ssl._create_unverified_context()
            if CERT_PATH and KEY_PATH:
                ctx.load_cert_chain(CERT_PATH, KEY_PATH)
            conn = http.client.HTTPSConnection(
                _SAGE_HOST, _SAGE_PORT, timeout=timeout, context=ctx
            )
            _conn_local.conn = conn
            if _identity_recheck is not None:
                connect = getattr(conn, "connect", None)
                if getattr(conn, "sock", None) is None and callable(connect):
                    connect()
                _identity_recheck(f"rpc:{path}:retry_send")
            conn.request(
                "POST", "/" + path.lstrip("/"), body=body, headers=headers_dict
            )
            resp = conn.getresponse()
            data = resp.read().decode("utf-8")
    except mutation_gate.MutationBlocked:
        raise
    except _SageRPCFailure:
        raise
    except Exception:
        raise SageConnectionError() from None

    if resp.status == 200:
        try:
            parsed = _json.loads(data)
        except (TypeError, ValueError):
            response_summary = _summarize_sage_response(data)
            code = _classify_sage_response_error(None, data)
            if code:
                _raise_sage_response_failure(code, resp.status, response_summary)
            raise _SageRPCFailure(
                status=resp.status,
                response_summary=response_summary,
            ) from None
        if _sage_response_is_application_failure(parsed):
            response_summary = _summarize_sage_payload(parsed)
            code = _classify_sage_response_error(parsed, data)
            if code:
                _raise_sage_response_failure(code, resp.status, response_summary)
            raise _SageRPCFailure(
                status=resp.status,
                response_summary=response_summary,
            )
        return parsed

    if (
        path.strip("/") == "get_offer"
        and resp.status == 404
        and type(payload.get("offer_id")) is str
        and len(payload["offer_id"]) == 64
        and all(char in "0123456789abcdef" for char in payload["offer_id"])
        and data == f"Missing offer: {payload['offer_id']}"
    ):
        raise SageOperationalError(status=404, error_code="SAGE_OFFER_NOT_FOUND")

    try:
        parsed = _json.loads(data)
    except (TypeError, ValueError):
        parsed = None
    code = _classify_sage_response_error(parsed, data)
    _raise_sage_response_failure(code, resp.status, _summarize_sage_response(data))


# Quiet mode: suppress RPC error logging
_quiet_mode = False


def set_quiet_mode(quiet: bool):
    """Enable/disable RPC error suppression."""
    global _quiet_mode
    _quiet_mode = quiet


def _safe_sage_endpoint(endpoint: Any) -> str:
    raw = _safe_string(endpoint)[:_MAX_SAGE_SCAN_CHARS]
    before_fragment, fragment_separator, fragment = raw.partition("#")
    path, query_separator, query = before_fragment.partition("?")
    sanitized_path = _sanitize_sage_text(path, 256)
    safe_path = re.sub(r"[^A-Za-z0-9._~%/+:\[\]-]", "_", sanitized_path)[:256]

    def safe_parameters(parameters: str) -> str:
        parts = []
        for raw_part in re.split(r"[&;]", parameters):
            if not raw_part:
                continue
            name = raw_part.split("=", 1)[0]
            safe_name = re.sub(r"[^A-Za-z0-9_.-]", "_", name)
            safe_name = safe_name[:_MAX_SAGE_FIELD_NAME_CHARS] or _REDACTED
            parts.append(f"{safe_name}={_REDACTED}")
        return "&".join(parts)

    result = safe_path
    if query_separator:
        result += "?" + safe_parameters(query)
    if fragment_separator:
        result += "#" + safe_parameters(fragment)
    return _bounded_text(result, 512)


_SAGE_FIXED_MESSAGES = {
    "ALREADY_INCLUDING_TRANSACTION": "Sage reports that the transaction is already pending.",
    "BAD_AGGREGATE_SIGNATURE": "Sage rejected the transaction signature.",
    "MEMPOOL_CONFLICT": (
        "Sage rejected the transaction because an input is already spent or pending."
    ),
    "NO_SPENDABLE_COINS": "Sage reports that no spendable coins are available.",
    "SAGE_CONNECTION_ERROR": "The Sage RPC service could not be reached.",
    "SAGE_HTTP_ERROR": "The Sage RPC service returned an HTTP error.",
    "SAGE_OFFER_NOT_FOUND": "Sage has no offer with that exact ID.",
    "SAGE_RPC_ERROR": "The Sage RPC request failed.",
    "UNKNOWN_UNSPENT": "Sage reports that an input coin is not unspent.",
}


def _build_sage_diagnostic(
    *,
    endpoint: Any,
    payload: Any,
    error_code: str,
    elapsed: float,
    http_status: Optional[int] = None,
    response_summary: Any = None,
) -> dict[str, Any]:
    code = (
        error_code
        if _STABLE_CODE_RE.fullmatch(str(error_code or ""))
        else "SAGE_RPC_ERROR"
    )
    diagnostic = {
        "success": False,
        "error": code,
        "error_code": code,
        "message": _SAGE_FIXED_MESSAGES.get(
            code, "The Sage RPC request failed with a wallet error."
        ),
        "endpoint": _safe_sage_endpoint(endpoint),
        "http_status": http_status,
        "elapsed_secs": round(max(0.0, float(elapsed)), 2),
        "payload_summary": _summarize_sage_payload(payload or {}),
    }
    if response_summary is not None:
        diagnostic["response_summary"] = response_summary
    serialized = _json.dumps(diagnostic, ensure_ascii=True, sort_keys=True)
    if len("[Sage] ") + len(serialized) > _MAX_SAGE_EMIT_CHARS:
        payload_type = diagnostic["payload_summary"].get("type", "object")
        payload_size = diagnostic["payload_summary"].get("size", 0)
        diagnostic["payload_summary"] = {
            "type": payload_type,
            "size": payload_size,
            "_truncated": _TRUNCATED,
        }
        if "response_summary" in diagnostic:
            response = diagnostic["response_summary"]
            response_type = (
                response.get("type", "response")
                if isinstance(response, dict)
                else "response"
            )
            response_size = response.get("size") if isinstance(response, dict) else None
            diagnostic["response_summary"] = {
                "type": response_type,
                "size": response_size,
                "_truncated": _TRUNCATED,
            }
    return diagnostic


def _emit_sage_diagnostic(diagnostic: dict[str, Any], endpoint: Any) -> None:
    code = diagnostic["error_code"]
    endpoint_name = _safe_sage_endpoint(endpoint).split("?", 1)[0].strip("/").lower()
    initialize_not_required = (
        endpoint_name == "initialize"
        and code == "SAGE_HTTP_ERROR"
        and diagnostic.get("http_status") == 404
    )
    if initialize_not_required:
        level = "info"
        event_type = "sage_initialize_not_required"
        message = (
            "This Sage version does not expose the optional initialize endpoint; "
            "continuing."
        )
    else:
        level = _sage_tx_error_level(code, _safe_string(endpoint))
        event_type = f"sage_{code.lower()}"
        message = diagnostic["message"]
    if not _quiet_mode:
        if initialize_not_required:
            _console("[Sage] Optional initialize endpoint not exposed; continuing.")
        else:
            _console(
                "[Sage] " + _json.dumps(diagnostic, ensure_ascii=True, sort_keys=True)
            )
    try:
        from database import log_event as _le

        _le(
            level,
            event_type,
            message,
            data=diagnostic,
        )
    except Exception:
        pass


def rpc(endpoint: str, payload: dict, timeout: int = 10, *, _identity_recheck=None):
    """Make RPC call to Sage wallet on port 9257.

    Uses direct http.client + ssl (bypasses requests/urllib3 SSL issues).
    Client certs loaded from: SAGE_CERT_PATH → CHIA_WALLET_CERT → ~/.chia defaults.

    Returns:
        dict on success, None on error.
        For MEMPOOL_CONFLICT, returns {"error": "MEMPOOL_CONFLICT", ...} so callers
        can detect it without catching exceptions.
    """
    # Guard: never send get_coins with empty string asset_id (fresh install, no token)
    if endpoint == "get_coins":
        aid = payload.get("asset_id")
        if aid is not None and (not aid or not str(aid).strip()):
            return None

    start = time.time()

    if _identity_recheck is not None:
        _identity_recheck(f"rpc:{endpoint}")
    try:
        if _identity_recheck is None:
            result = _sage_post(endpoint, payload, timeout=timeout)
        else:
            result = _sage_post(
                endpoint,
                payload,
                timeout=timeout,
                _identity_recheck=_identity_recheck,
            )

        if WALLET_DEBUG:
            elapsed = time.time() - start
            if elapsed > 1.0:
                _console(
                    f"⏱️  [Sage] {_safe_sage_endpoint(endpoint)} took {elapsed:.2f}s"
                )

        return result
    except mutation_gate.MutationBlocked:
        raise
    except _SageRPCFailure as error:
        diagnostic = _build_sage_diagnostic(
            endpoint=endpoint,
            payload=payload,
            error_code=error.error_code,
            elapsed=time.time() - start,
            http_status=error.status,
            response_summary=error.response_summary,
        )
    except ConnectionError:
        diagnostic = _build_sage_diagnostic(
            endpoint=endpoint,
            payload=payload,
            error_code="SAGE_CONNECTION_ERROR",
            elapsed=time.time() - start,
        )
    except Exception:
        diagnostic = _build_sage_diagnostic(
            endpoint=endpoint,
            payload=payload,
            error_code="SAGE_RPC_ERROR",
            elapsed=time.time() - start,
        )
    _emit_sage_diagnostic(diagnostic, endpoint)
    return diagnostic


def full_node_rpc(endpoint: str, payload: dict, timeout: int = 5):
    """Sage is a light wallet — no full node RPC available.

    Returns None always. Modules that check full node health will
    see 'not available' which is expected for Sage.
    """
    return None


# ==================== KEY / FINGERPRINT MANAGEMENT ====================


# Sage 0.14 split keys from wallets. ``get_key`` then needs a fingerprint and
# returns only {fingerprint, kind, public_key, has_secrets}; the active wallet's
# name, kind and network come from ``get_wallet``.  ``None`` means not yet known,
# True means the 0.14 shape answered last, False means the 0.13 shape did.
_sage_wallet_api_v014: Optional[bool] = None


def _reset_sage_wallet_api_cache() -> None:
    global _sage_wallet_api_v014
    _sage_wallet_api_v014 = None


def _sage_wallet_kind(kind) -> Optional[str]:
    """Return a 0.13/0.14 wallet kind as a plain string ("bls", "watch")."""
    if type(kind) is str:
        return kind
    if type(kind) is dict and len(kind) == 1:
        (name,) = kind.keys()
        if type(name) is str:
            return name
    return None


def _sage_wallet_record(wallet: dict, key: Optional[dict]) -> dict:
    """Merge a 0.14 WalletInfo with its KeyInfo into the 0.13 key shape."""
    kind = _sage_wallet_kind(wallet.get("kind"))
    has_secrets = key.get("has_secrets") if isinstance(key, dict) else None
    if kind != "bls":
        # Watch wallets can't sign, whatever a keychain record says.
        has_secrets = False
    return {
        "name": wallet.get("name"),
        "fingerprint": wallet.get("fingerprint"),
        "public_key": key.get("public_key") if isinstance(key, dict) else None,
        "kind": kind,
        "has_secrets": has_secrets,
        "network_id": wallet.get("network_id"),
        "emoji": wallet.get("emoji"),
    }


def get_sage_keys() -> list:
    """Get all available keys/fingerprints from Sage wallet.

    Returns:
        List of dicts: [{name, fingerprint, public_key, kind, has_secrets, network_id}, ...]
        Empty list on error.
    """
    try:
        result = rpc("get_keys", {}, timeout=10)
        keys = []
        if _rpc_succeeded(result):
            keys = result.get("keys", [])
        elif isinstance(result, list):
            keys = result
        if not isinstance(keys, list):
            keys = []
        # 0.13 key records carry the wallet's name; 0.14 ones don't.
        if keys and all(isinstance(k, dict) and "name" in k for k in keys):
            return keys
        wallets_result = rpc("get_wallets", {}, timeout=10)
        if not _rpc_succeeded(wallets_result):
            return keys
        wallets = wallets_result.get("wallets")
        if not isinstance(wallets, list):
            return keys
        by_fingerprint = {k.get("fingerprint"): k for k in keys if isinstance(k, dict)}
        return [
            _sage_wallet_record(w, by_fingerprint.get(w.get("fingerprint")))
            for w in wallets
            if isinstance(w, dict)
        ]
    except Exception as e:
        _console(f"  [Sage] get_sage_keys error: {e}")
    return []


def get_current_key() -> dict:
    """Get the currently active (logged-in) key.

    Returns:
        Dict with key info {name, fingerprint, ...} or None if not logged in.
    """
    return _get_current_key_read_only()


def _read_active_key_v013() -> tuple[bool, Optional[dict]]:
    result = rpc("get_key", {}, timeout=5)
    if _rpc_succeeded(result) and "key" in result:
        key = result.get("key")
        return True, key if isinstance(key, dict) else None
    return False, None


def _read_active_key_v014() -> tuple[bool, Optional[dict]]:
    result = rpc("get_wallet", {}, timeout=5)
    if not _rpc_succeeded(result) or "wallet" not in result:
        return False, None
    wallet = result.get("wallet")
    if not isinstance(wallet, dict):
        return True, None
    key = None
    fingerprint = wallet.get("fingerprint")
    if _sage_wallet_kind(wallet.get("kind")) == "bls" and type(fingerprint) is int:
        key_result = rpc("get_key", {"fingerprint": fingerprint}, timeout=5)
        if not _rpc_succeeded(key_result) or not isinstance(
            key_result.get("key"), dict
        ):
            # Without the key record, signing capability is unknown.
            return True, None
        key = key_result["key"]
    return True, _sage_wallet_record(wallet, key)


def _get_current_key_read_only() -> Optional[dict]:
    """Read Sage's active key without triggering session initialization."""
    global _sage_wallet_api_v014
    # 0.14 is the minimum CATalyst starts with, so ask its way first and fall
    # back to the 0.13 shape only once 0.13 has answered.
    readers = [(True, _read_active_key_v014), (False, _read_active_key_v013)]
    if _sage_wallet_api_v014 is False:
        readers.reverse()
    for is_v014, reader in readers:
        try:
            answered, key = reader()
        except Exception:
            # One shape failing must not hide the other.
            continue
        if answered:
            _sage_wallet_api_v014 = is_v014
            return key
    return None


def _identity_now_utc():
    """Return the current aware UTC time through one testable clock boundary."""
    import datetime

    return datetime.datetime.now(datetime.timezone.utc)


def _identity_observed_at_utc() -> str:
    """Return the canonical time at which the RPC result was observed."""
    import datetime

    return (
        mutation_gate.next_identity_observation_time(_identity_now_utc)
        .astimezone(datetime.timezone.utc)
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )


def get_wallet_identity() -> dict:
    """Read a fresh Sage wallet identity snapshot without mutating wallet state."""
    try:
        key = _get_current_key_read_only()
    except Exception:
        observed_at_utc = _identity_observed_at_utc()
        return {
            "success": False,
            "backend": "sage",
            "name": None,
            "fingerprint": None,
            "network_id": None,
            "kind": None,
            "has_secrets": None,
            "observed_at_utc": observed_at_utc,
            "error": "identity_lookup_failed",
        }

    observed_at_utc = _identity_observed_at_utc()

    if not isinstance(key, dict):
        return {
            "success": False,
            "backend": "sage",
            "name": None,
            "fingerprint": None,
            "network_id": None,
            "kind": None,
            "has_secrets": None,
            "observed_at_utc": observed_at_utc,
            "error": "active_key_unavailable",
        }

    fingerprint_value = key.get("fingerprint")
    if type(fingerprint_value) is int:
        fingerprint = fingerprint_value
    elif (
        type(fingerprint_value) is str
        and fingerprint_value.isascii()
        and fingerprint_value.isdigit()
        and not fingerprint_value.startswith("0")
    ):
        fingerprint = int(fingerprint_value)
    else:
        fingerprint = None
    if fingerprint is None or fingerprint < 1:
        return {
            "success": False,
            "backend": "sage",
            "name": key.get("name"),
            "fingerprint": None,
            "network_id": key.get("network_id"),
            "kind": key.get("kind"),
            "has_secrets": key.get("has_secrets"),
            "observed_at_utc": observed_at_utc,
            "error": "invalid_fingerprint",
        }

    name = key.get("name")
    network_id = key.get("network_id")
    kind = key.get("kind")
    has_secrets = key.get("has_secrets")
    if (
        (name is not None and type(name) is not str)
        or type(network_id) is not str
        or not network_id.strip()
        or type(kind) is not str
        or not kind.strip()
        or type(has_secrets) is not bool
    ):
        return {
            "success": False,
            "backend": "sage",
            "name": None,
            "fingerprint": None,
            "network_id": None,
            "kind": None,
            "has_secrets": None,
            "observed_at_utc": observed_at_utc,
            "error": "invalid_identity_fields",
        }

    return {
        "success": True,
        "backend": "sage",
        "name": name,
        "fingerprint": fingerprint,
        "network_id": network_id,
        "kind": kind,
        "has_secrets": has_secrets,
        "observed_at_utc": observed_at_utc,
    }


def _require_signing_capability() -> bool:
    """Check that the active wallet has signing capability (has secrets).

    Watch-only wallets can query balances and offers but must NOT sign
    transactions, create offers, or cancel offers. This guard should be
    called at the top of any signing/submission path.

    Returns True if signing is allowed, False if watch-only.
    """
    try:
        key = _get_current_key_read_only()
        if key and isinstance(key, dict):
            has_secrets = key.get(
                "has_secrets", False
            )  # Default False — watch-only wallets must be blocked from signing by default
            if not has_secrets:
                _console(
                    "  [Sage] BLOCKED: wallet is watch-only (no secrets) — cannot sign",
                    flush=True,
                )
                return False
            return True
        _console(
            "  [Sage] BLOCKED: active key unavailable — refusing signing operation",
            flush=True,
        )
        return False
    except Exception as e:
        _console(f"  [Sage] BLOCKED: signing capability check failed: {e}", flush=True)
        return False


def sage_initialize(*, _identity_recheck=None) -> bool:
    """Explicit Sage wallet manager initialization — required before wallet ops.

    Delegates to ensure_initialized() with force_retry=True so that
    an explicit init request always retries even within the cooldown window.
    """
    return ensure_initialized(
        force_retry=True,
        _identity_recheck=_identity_recheck,
    )


def sage_login(
    fingerprint: int, force_resync: bool = False, *, _identity_recheck=None
) -> bool:
    """Log in to a specific fingerprint via readiness check + resync + login.

    Sage requires:
    0. Readiness check — verify Sage RPC is responding before attempting login
    1. initialize — explicit wallet manager initialization
    2. resync(fingerprint) — loads the wallet data for that key (only if force_resync=True)
    3. login(fingerprint) — activates the key as the current session

    Args:
        fingerprint: Integer fingerprint to connect to.
        force_resync: If True, run resync before login. Default False.

    Returns:
        True if login succeeded and get_key confirms the right fingerprint.
    """
    if type(fingerprint) is not int or fingerprint <= 0:
        return False
    _console(f"  [Sage] Logging in to fingerprint {fingerprint}...")

    # Step 0: verify Sage is reachable before attempting login.
    # This distinguishes "Sage not running" from "login failed" errors.
    try:
        version_result = rpc("get_version", {}, timeout=5)
        if not _rpc_succeeded(version_result) or not (
            isinstance(version_result, dict) and version_result.get("version")
        ):
            _console(f"  [Sage] INIT FAILED: Cannot reach Sage RPC: {version_result}")
            return False
        _console(
            f"  [Sage] Sage v{version_result['version']} is reachable -- proceeding with login"
        )
    except Exception as e:
        _console(f"  [Sage] INIT FAILED: Cannot reach Sage RPC: {e}")
        return False

    # Step 1: explicit initialize
    if _identity_recheck is not None:
        _identity_recheck("sage_login:initialize")
    if not sage_initialize(_identity_recheck=_identity_recheck):
        return False

    time.sleep(1)

    # Step 2: resync — loads wallet data (only when forced)
    if force_resync:
        if _identity_recheck is not None:
            _identity_recheck("sage_login:resync")
        result = rpc(
            "resync",
            {"fingerprint": fingerprint},
            timeout=30,
            _identity_recheck=_identity_recheck,
        )
        if not _rpc_succeeded(result):
            _console(f"  [Sage] resync failed: {result}")
            return False
        _console("  [Sage] resync OK")

        time.sleep(1)

    # Step 3: login — activates the key
    if _identity_recheck is not None:
        _identity_recheck("sage_login:login")
    result = rpc(
        "login",
        {"fingerprint": fingerprint},
        timeout=30,
        _identity_recheck=_identity_recheck,
    )
    if not _rpc_succeeded(result):
        _console(f"  [Sage] login failed: {result}")
        return False
    _console("  [Sage] login OK")

    time.sleep(1)

    # Step 3: verify
    key = get_current_key()
    if key and key.get("fingerprint") == fingerprint:
        _console(
            f"  [Sage] Confirmed: logged in as '{key.get('name', '?')}' ({fingerprint})"
        )
        return True
    elif key:
        actual_fp = key.get("fingerprint")
        _console(
            f"  [Sage] ERROR: fingerprint mismatch after login attempt — "
            f"wanted {fingerprint}, got {actual_fp}. Refusing to start.",
            flush=True,
        )
        try:
            from super_log import log_event

            log_event(
                "error",
                "wallet_fingerprint_mismatch",
                f"Sage fingerprint mismatch: wanted {fingerprint}, got {actual_fp}. "
                f"Bot will not trade from the wrong wallet.",
            )
        except Exception:
            pass
        return False
    else:
        _console("  [Sage] Login appeared to succeed but get_key returned null")
        return False


# ==================== HEALTH MONITORING ====================


def get_wallet_sync_status() -> dict:
    """Check Sage wallet sync status via RPC.

    Sage uses get_sync_status which returns:
      { "synced_coins": int, "total_coins": int, "unit": { ... }, ... }

    Note: older Sage versions returned a boolean "synced" field; current
    versions (0.12.x+) omit it and only report synced_coins/total_coins.
    We infer sync state from these counts when no explicit boolean is present.
    """
    try:
        result = rpc("get_sync_status", {}, timeout=5)
        if _rpc_succeeded(result):
            raw_synced = result.get("synced")
            synced_coins = result.get("synced_coins", 0)
            total_coins = result.get("total_coins", 0)
            valid_counts = (
                type(synced_coins) is int
                and type(total_coins) is int
                and 0 <= synced_coins <= total_coins
            )
            counts_present = "synced_coins" in result or "total_coins" in result
            counts_confirm_synced = not counts_present or (
                "synced_coins" in result
                and "total_coins" in result
                and valid_counts
                and synced_coins == total_coins
            )

            if raw_synced is True and counts_confirm_synced:
                sync_state = "synced"
                synced = True
                syncing = False
            elif raw_synced is False:
                sync_state = "not_synced"
                synced = False
                syncing = True
            elif (
                raw_synced is None
                and valid_counts
                and total_coins > 0
                and synced_coins == total_coins
            ):
                # Current Sage versions omit the boolean field and use
                # synced_coins == total_coins to indicate a fully synced wallet.
                sync_state = "synced"
                synced = True
                syncing = False
            elif (
                raw_synced is None
                and valid_counts
                and total_coins > 0
                and synced_coins < total_coins
            ):
                sync_state = "not_synced"
                synced = False
                syncing = True
            else:
                # total_coins == 0: wallet may still be loading, stay unknown.
                sync_state, synced, syncing = "unknown", False, False

            return {
                "reachable": True,
                "synced": synced,
                "syncing": syncing,
                "sync_state": sync_state,
            }
        # rpc() returned something but _rpc_succeeded() rejected it as a
        # structured failure (HTTP non-200, error key, malformed payload).
        # Treat this as "wallet RPC is not actually healthy" so the health
        # monitor does not show a green tray while the RPC is silently
        # failing. Previously we returned reachable=True which, combined
        # with the bot_loop Sage service-ok shortcut, let operators miss
        # wallet outages entirely.
        return {
            "reachable": False,
            "synced": False,
            "syncing": False,
            "sync_state": "rpc_failed",
        }
    except Exception:
        return {
            "reachable": False,
            "synced": False,
            "syncing": False,
            "sync_state": "offline",
        }


def get_full_node_sync_status() -> dict:
    """Sage has no full node — return a neutral status.

    This lets the health monitor work without errors. The overall
    health check will report 'no_full_node' status.
    """
    return {
        "reachable": False,
        "synced": False,
        "syncing": False,
        "peak_height": 0,
        "note": "Sage is a light wallet — no full node",
    }


def get_chia_health() -> dict:
    """Combined health check — adapted for Sage (no full node).

    Sage is a light wallet — it doesn't have a full node sync state.
    If the wallet RPC is reachable and responding, we treat service health as
    healthy even when sync state is unknown. Startup/readiness logic remains
    conservative by using the explicit sync_state field.
    """
    wallet = get_wallet_sync_status()
    node = get_full_node_sync_status()

    # Peer count: Sage can respond to RPC but have zero working peer
    # connections, which means transactions are accepted locally but
    # never broadcast.  Detect this so the GUI can warn the user.
    try:
        _peers = get_peer_connections()
        peer_count = len(_peers) if isinstance(_peers, list) else 0
    except Exception:
        peer_count = -1  # unknown

    if not wallet["reachable"]:
        status, healthy = "unreachable", False
    elif wallet.get("reachable") and peer_count == 0:
        status, healthy = "no_peers", False
    elif wallet.get("sync_state") == "synced":
        status, healthy = "healthy", True
    elif wallet.get("sync_state") == "not_synced":
        status, healthy = "wallet_not_synced", False
    else:
        # Covers "unknown" and any other unexpected sync_state values.
        # Only explicit synced=True from Sage should be treated as healthy.
        status, healthy = "wallet_sync_unknown", False

    return {
        "status": status,
        "wallet": wallet,
        "node": node,
        "healthy": healthy,
        "peer_count": peer_count,
        "timestamp": time.time(),
        "wallet_type": "sage",
    }


# ============================================================================
# COIN MANAGEMENT
# ============================================================================


def _get_cat_asset_id() -> Optional[str]:
    """Get the active CAT asset ID. Always returns the most-recent value.

    Callers: use notify_cat_asset_id_changed() when the active CAT changes
    rather than relying on os.getenv(), because os.environ is only updated
    when cfg.update() flushes to disk and load_dotenv() is re-run.
    """
    global _CAT_ASSET_ID
    return _CAT_ASSET_ID or None


def notify_cat_asset_id_changed(asset_id: str) -> None:
    """Called by api_server when the user selects a new trading pair.

    Keeps _CAT_ASSET_ID in sync so _resolve_asset_id() cross-checks work
    correctly without reading stale values from os.environ.
    Also clears any per-wallet-id mismatch-warned flags so the first access
    after a switch gets a clean cross-check.
    """
    global _CAT_ASSET_ID, _wallet_id_to_asset_id
    new_id = (asset_id or "").strip().lower().replace("0x", "")
    old_id = (_CAT_ASSET_ID or "").strip().lower().replace("0x", "")
    if new_id != old_id:
        _CAT_ASSET_ID = (asset_id or "").strip() or None
        # Clear stale mismatch-warned flags so the next resolve is a fresh check
        for attr in [
            a for a in dir(_resolve_asset_id) if a.startswith("_mismatch_warned_")
        ]:
            try:
                delattr(_resolve_asset_id, attr)
            except AttributeError:
                pass
        _console(
            f"[Sage] Active CAT updated: {new_id[:16] if new_id else 'none'}",
            flush=True,
        )
    if new_id:
        _wallet_id_to_asset_id = {
            wid: aid
            for wid, aid in _wallet_id_to_asset_id.items()
            if wid == SAGE_ACTIVE_CAT_WALLET_ID
            or (aid or "").strip().lower().replace("0x", "") != new_id
        }
        _wallet_id_to_asset_id[SAGE_ACTIVE_CAT_WALLET_ID] = (asset_id or "").strip()


def _is_cat_wallet(wallet_id: int) -> bool:
    """Determine if a wallet_id refers to a CAT wallet.

    In the Chia wallet, wallet_id=1 is always XCH, and CAT wallets
    have higher IDs. We use this heuristic for the Sage adapter since
    Sage doesn't use wallet IDs at all.
    """
    return wallet_id != WALLET_ID_XCH


def _get_coin_query_asset_id(wallet_id: int) -> Tuple[bool, Optional[str]]:
    """Resolve the Sage asset_id for a wallet_id."""
    if _is_cat_wallet(wallet_id):
        asset_id = _resolve_asset_id(wallet_id)
        if not asset_id or not asset_id.strip():
            return False, None
        return True, asset_id
    return True, None


def _extract_sage_coin_list(result: Optional[Dict]) -> List[Dict[str, Any]]:
    """Extract Sage coin dicts from a get_coins-style response."""
    if not result or not isinstance(result, dict):
        return []

    found = result.get("coins") or result.get("records") or result.get("data") or []
    if not found:
        for value in result.values():
            if isinstance(value, list) and len(value) > 0:
                found = value
                break

    return [coin for coin in found if isinstance(coin, dict)]


def _normalize_sage_coin_records(
    coins: List[Dict[str, Any]],
    min_amount_mojos: int = 0,
    max_amount_mojos: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Convert raw Sage coin dicts into the Chia-compatible record shape."""
    records = []
    for coin in coins:
        raw_amount = coin.get("amount") or coin.get("amt") or coin.get("value") or "0"
        amount = int(raw_amount)

        if min_amount_mojos > 0 and amount < min_amount_mojos:
            continue
        if max_amount_mojos is not None and amount > max_amount_mojos:
            continue

        parent = (
            coin.get("parent_coin_info")
            or coin.get("parent_coin")
            or coin.get("parentCoin")
            or coin.get("parent")
            or ""
        )
        puzzle = (
            coin.get("puzzle_hash")
            or coin.get("puzzleHash")
            or coin.get("puzzle")
            or ""
        )
        coin_id = (
            coin.get("coin_id")
            or coin.get("id")
            or coin.get("coinId")
            or coin.get("name")
            or ""
        )

        records.append(
            {
                "coin": {
                    "parent_coin_info": parent,
                    "puzzle_hash": puzzle,
                    "amount": amount,
                },
                "spent_block_index": 0,
                "coin_id": coin_id,
            }
        )

    return records


def _query_coin_records(
    wallet_id: int,
    filter_mode: str,
    min_amount_mojos: int = 0,
    max_amount_mojos: Optional[int] = None,
) -> Optional[Dict]:
    """Query Sage get_coins for one filter mode and normalize the records."""
    supported, asset_id = _get_coin_query_asset_id(wallet_id)
    if not supported:
        return None

    coins = _get_complete_sage_coin_rows(
        asset_id,
        filter_mode,
        sort_mode="coin_id",
        ascending=True,
        preserve_error=True,
    )
    if isinstance(coins, dict):
        # Keep Sage's structured failure for callers that surface its code.
        # A later-page failure is still never treated as a partial success.
        return coins
    if coins is None:
        return None

    if WALLET_DEBUG and coins:
        _console(
            f"   🔍 [Sage] First {filter_mode} coin keys: "
            f"{list(coins[0].keys()) if isinstance(coins[0], dict) else 'not a dict'}"
        )

    records = _normalize_sage_coin_records(
        coins,
        min_amount_mojos=min_amount_mojos,
        max_amount_mojos=max_amount_mojos,
    )
    # The previous Sage query sorted by amount. Keep that caller contract
    # after coin-ID pagination proves the full selectable view.
    records.sort(key=lambda record: record["coin"]["amount"], reverse=True)
    return {
        "success": True,
        "records": records,
        "confirmed_records": records,
    }


def get_spendable_coins(
    wallet_id: int, min_amount_mojos: int = 0, max_amount_mojos: int = None
) -> Optional[Dict]:
    """Query Sage's strict selectable view within a size range."""
    return _query_coin_records(
        wallet_id,
        "selectable",
        min_amount_mojos=min_amount_mojos,
        max_amount_mojos=max_amount_mojos,
    )


def get_spendable_coins_with_owned_fallback(
    wallet_id: int, min_amount_mojos: int = 0, max_amount_mojos: int = None
) -> Optional[Dict]:
    """Compatibility helper that merges owned-only coins into the selectable set."""
    if _is_cat_wallet(wallet_id):
        asset_id = _resolve_asset_id(wallet_id)
        if not asset_id or not asset_id.strip():
            # No token configured yet (fresh install) — skip silently
            return None
    else:
        asset_id = None  # XCH = null asset_id

    # ── SAGE BUG WORKAROUND ──────────────────────────────────────────
    # Sage's filter_mode="selectable" hides coins on BOTH sides of an
    # offer — not just the offered side.  GitHub issue submitted to
    # xch-dev/sage.  Workaround: fetch "owned" (all held coins) AND
    # "selectable" (conservative set).  Return selectable first (known
    # free), then append any owned-only coins that the bug wrongly hid.
    # If a genuinely locked coin slips through, the wallet will reject
    # the offer at creation time — safe fallback.
    # ────────────────────────────────────────────────────────────────

    # 1) Fetch ALL held coins (free + offer-locked, excludes spent)
    owned_result = rpc(
        "get_coins",
        {
            "asset_id": asset_id,
            "offset": 0,
            "limit": 500,
            "sort_mode": "amount",
            "filter_mode": "owned",
            "ascending": False,
        },
        timeout=15,
    )

    # 2) Fetch selectable coins (Sage's conservative set — may under-report)
    selectable_result = rpc(
        "get_coins",
        {
            "asset_id": asset_id,
            "offset": 0,
            "limit": 500,
            "sort_mode": "amount",
            "filter_mode": "selectable",
            "ascending": False,
        },
        timeout=15,
    )

    if not owned_result and not selectable_result:
        return None

    # ── DIAGNOSTIC: log raw coin counts from Sage ──────────────────
    # Helps debug cases where Sage returns fewer coins than expected
    # (e.g., auto-combine merging split coins back into one).
    wtype = "CAT" if asset_id else "XCH"
    _owned_raw = []
    _sel_raw = []
    if owned_result and isinstance(owned_result, dict):
        _owned_raw = (
            owned_result.get("coins")
            or owned_result.get("records")
            or owned_result.get("data")
            or []
        )
    if selectable_result and isinstance(selectable_result, dict):
        _sel_raw = (
            selectable_result.get("coins")
            or selectable_result.get("records")
            or selectable_result.get("data")
            or []
        )
    if len(_owned_raw) <= 3 or len(_sel_raw) <= 3:
        # Only log when suspiciously few coins — helps catch auto-combine
        _console(
            f"🔍 [Sage] get_coins({wtype}) raw: "
            f"owned={len(_owned_raw)} coins, selectable={len(_sel_raw)} coins",
            flush=True,
        )
        if _owned_raw and isinstance(_owned_raw[0], dict):
            for i, c in enumerate(_owned_raw[:3]):
                amt = c.get("amount", "?")
                cid = (
                    c.get("coin_id")
                    or c.get("id")
                    or c.get("coinId")
                    or c.get("name")
                    or "?"
                )
                _console(
                    f"   owned[{i}]: id={str(cid)[:20]}... amount={amt}", flush=True
                )

    # Extract coin lists from both responses
    def _extract_coins(result):
        if not result or not isinstance(result, dict):
            return []
        found = result.get("coins") or result.get("records") or result.get("data") or []
        if not found:
            for k in result.keys():
                v = result.get(k)
                if isinstance(v, list) and len(v) > 0:
                    found = v
                    break
        return found

    owned_coins = _extract_coins(owned_result)
    selectable_coins = _extract_coins(selectable_result)

    # Build set of selectable coin IDs for priority ordering
    selectable_ids = set()
    for c in selectable_coins:
        if isinstance(c, dict):
            cid = (
                c.get("coin_id")
                or c.get("id")
                or c.get("coinId")
                or c.get("name")
                or ""
            )
            if cid:
                selectable_ids.add(cid.lower().replace("0x", ""))

    # Merge: selectable coins first, then owned-only coins.
    # NOTE: owned-only does not prove spendability. This compatibility
    # path exists because some Sage builds have reported fewer selectable
    # coins than expected in practice, but the difference may also reflect
    # offer locks or other non-selectable states.
    coins = list(selectable_coins)  # start with known-free
    hidden_count = 0
    for c in owned_coins:
        if not isinstance(c, dict):
            continue
        cid = c.get("coin_id") or c.get("id") or c.get("coinId") or c.get("name") or ""
        if cid and cid.lower().replace("0x", "") not in selectable_ids:
            coins.append(c)
            hidden_count += 1

    if hidden_count > 0:
        wtype = "CAT" if asset_id else "XCH"
        # Only log when the hidden count changes — prevents 200+ duplicate messages
        _cache_key = f"_hidden_{wtype}"
        _prev = getattr(get_spendable_coins_with_owned_fallback, _cache_key, -1)
        if hidden_count != _prev:
            setattr(get_spendable_coins_with_owned_fallback, _cache_key, hidden_count)
            _console(
                f"🔧 [Sage workaround] {hidden_count} {wtype} owned-only coins "
                f"were added back from the owned set "
                f"(total: {len(coins)}, selectable: {len(selectable_coins)}, "
                f"owned: {len(owned_coins)})",
                flush=True,
            )

    if not coins and owned_result and isinstance(owned_result, dict):
        result_keys = [k for k in owned_result.keys() if k not in ("success", "error")]
        if result_keys:
            _console(
                f"⚠️  [Sage] get_coins response keys: {result_keys} "
                f"(none matched coins/records/data)",
                flush=True,
            )

    if WALLET_DEBUG and coins:
        _console(
            f"   🔍 [Sage] First coin keys: {list(coins[0].keys()) if isinstance(coins[0], dict) else 'not a dict'}"
        )

    # Convert Sage coin format to Chia-compatible records.
    # Defensive: try multiple possible field names since Sage RPC
    # format may vary between versions.
    records = []
    for coin in coins:
        if not isinstance(coin, dict):
            continue

        # Amount — try multiple field names, handle string or int
        raw_amount = coin.get("amount") or coin.get("amt") or coin.get("value") or "0"
        amount = int(raw_amount)

        # Apply filters
        if min_amount_mojos > 0 and amount < min_amount_mojos:
            continue
        if max_amount_mojos is not None and amount > max_amount_mojos:
            continue

        # Parent coin info — try multiple field names
        parent = (
            coin.get("parent_coin_info")
            or coin.get("parent_coin")
            or coin.get("parentCoin")
            or coin.get("parent")
            or ""
        )

        # Puzzle hash — try multiple field names
        puzzle = (
            coin.get("puzzle_hash")
            or coin.get("puzzleHash")
            or coin.get("puzzle")
            or ""
        )

        # Coin ID — try multiple field names
        coin_id = (
            coin.get("coin_id")
            or coin.get("id")
            or coin.get("coinId")
            or coin.get("name")
            or ""
        )

        records.append(
            {
                "coin": {
                    "parent_coin_info": parent,
                    "puzzle_hash": puzzle,
                    "amount": amount,
                },
                "spent_block_index": 0,  # Sage only returns spendable coins
                "coin_id": coin_id,
            }
        )

    return {
        "success": True,
        "records": records,
        "confirmed_records": records,  # Alias used by some callers
    }


def count_suitable_coins(
    wallet_id: int,
    target_amount_mojos: int,
    tolerance: float = 0.25,
    is_cat: bool = False,
    decimals: int = 3,
) -> int:
    """Count how many coins are suitable for a specific offer size."""
    min_mojos = int(target_amount_mojos * (1 - tolerance))
    max_mojos = int(target_amount_mojos * (1 + tolerance))

    result = get_spendable_coins(wallet_id, min_mojos, max_mojos)

    if not result or not result.get("success"):
        return 0

    records = result.get("records", [])
    return len(records)


def _get_complete_sage_coin_rows(
    asset_id,
    filter_mode,
    *,
    sort_mode=None,
    ascending=None,
    timeout=15,
    preserve_error=False,
) -> Optional[List[Dict] | Dict]:
    """Read a whole Sage coin view, optionally preserving structured RPC errors."""
    page_size = 500
    rows = []
    seen_ids = set()
    expected_total = None
    for page in range(40):
        offset = page * page_size
        payload = {
            "asset_id": asset_id,
            "offset": offset,
            "limit": page_size,
            "filter_mode": filter_mode,
        }
        if sort_mode is not None:
            payload["sort_mode"] = sort_mode
        if ascending is not None:
            payload["ascending"] = ascending
        result = rpc("get_coins", payload, timeout=timeout)
        if not _rpc_succeeded(result):
            if preserve_error and isinstance(result, dict):
                return result
            return None
        coins = next(
            (result[key] for key in ("coins", "records", "data") if key in result),
            None,
        )
        if type(coins) is not list or len(coins) > page_size:
            return None
        reported_total = result.get("total")
        if reported_total is not None:
            if isinstance(reported_total, bool):
                return None
            try:
                reported_total = int(reported_total)
            except (TypeError, ValueError):
                return None
            if reported_total < offset + len(coins) or (
                expected_total is not None and reported_total != expected_total
            ):
                return None
            expected_total = reported_total
        elif expected_total is not None:
            return None
        for coin in coins:
            if not isinstance(coin, dict):
                return None
            coin_id = (
                coin.get("coin_id")
                or coin.get("id")
                or coin.get("coinId")
                or coin.get("name")
            )
            if not isinstance(coin_id, str) or not coin_id:
                return None
            normalized_id = coin_id.lower().removeprefix("0x")
            if normalized_id in seen_ids:
                return None
            seen_ids.add(normalized_id)
            raw_amount = coin.get("amount")
            if raw_amount is None:
                raw_amount = coin.get("amt", coin.get("value"))
            amount = _exact_positive_atomic_amount(raw_amount)
            if amount is None:
                return None
            rows.append({**coin, "amount": amount})
        if len(coins) < page_size:
            if expected_total is not None and len(rows) != expected_total:
                return None
            return rows
    return None


def get_selectable_coins_only(wallet_id: int) -> Optional[Dict]:
    """Get ONLY selectable (on-chain confirmed) coins — NO workaround.

    This bypasses the Sage selectable bug workaround that merges owned+selectable.
    Use this when you need to know what's actually confirmed on the blockchain,
    e.g., during coin prep confirmation polling where we must NOT proceed
    until coins are truly on-chain.

    Returns same format as get_spendable_coins() for compatibility.
    """
    if _is_cat_wallet(wallet_id):
        asset_id = _resolve_asset_id(wallet_id)
        if not asset_id:
            return None
    else:
        asset_id = None

    found = _get_complete_sage_coin_rows(
        asset_id,
        "selectable",
        sort_mode="coin_id",
        ascending=True,
    )
    if found is None:
        return None

    # Convert to Chia-compatible format
    records = []
    for coin in found:
        raw_amount = coin.get("amount") or coin.get("amt") or coin.get("value") or "0"
        amount = int(raw_amount)
        parent = (
            coin.get("parent_coin_info")
            or coin.get("parent_coin")
            or coin.get("parentCoin")
            or coin.get("parent")
            or ""
        )
        puzzle = (
            coin.get("puzzle_hash")
            or coin.get("puzzleHash")
            or coin.get("puzzle")
            or ""
        )
        coin_id = (
            coin.get("coin_id")
            or coin.get("id")
            or coin.get("coinId")
            or coin.get("name")
            or ""
        )
        records.append(
            {
                "coin": {
                    "parent_coin_info": parent,
                    "puzzle_hash": puzzle,
                    "amount": amount,
                },
                "spent_block_index": 0,
                "coin_id": coin_id,
            }
        )

    # Stable coin-id pagination avoids duplicate/missing rows among equal-sized
    # tier coins; restore the descending amount order expected by callers.
    records.sort(key=lambda record: record["coin"]["amount"], reverse=True)

    return {
        "success": True,
        "records": records,
        "confirmed_records": records,
    }


def get_spendable_coin_count(wallet_id: int) -> int:
    """Get the count of truly spendable coins using Sage's native endpoint.

    This calls Sage's get_spendable_coin_count endpoint which returns ONLY
    coins that are confirmed on-chain and not locked by offers or pending
    transactions. It should match the strict selectable view returned by
    get_spendable_coins() / get_selectable_coins_only().

    Use this during coin prep confirmation polling to know when coins
    are actually on-chain.

    Sage API: get_spendable_coin_count { asset_id: Option<String> }
    Returns: { count: u32 }
    """
    if _is_cat_wallet(wallet_id):
        asset_id = _resolve_asset_id(wallet_id)
        if not asset_id:
            return 0
    else:
        asset_id = None  # XCH = null asset_id

    result = rpc(
        "get_spendable_coin_count",
        {
            "asset_id": asset_id,
        },
        timeout=10,
    )

    if _rpc_succeeded(result):
        count = result.get("count", 0)
        if isinstance(count, int):
            return count
        # Try parsing from string
        try:
            return int(count)
        except (ValueError, TypeError):
            pass
    # RPC failed or returned error — return -1 so callers can distinguish
    # "zero coins" from "could not reach wallet"
    error_detail = ""
    if isinstance(result, dict):
        error_detail = result.get("error", "")
    _console(
        f"  [Sage] get_spendable_coin_count failed for wallet {wallet_id}: {error_detail or 'no response'}"
    )
    return -1


def get_pending_transactions() -> Optional[list]:
    """Get all pending (unconfirmed) transactions from Sage.

    Returns a list of PendingTransactionRecord dicts, each with:
      - transaction_id: str
      - fee: str (amount in mojos)
      - submitted_at: int or None (epoch seconds)

    When this returns an empty list, all transactions are confirmed.
    Use this to wait for a send/split to actually hit the blockchain
    before proceeding to the next operation.

    Sage API: get_pending_transactions {}
    Returns: { pending_transactions: [...] }
    """
    result = rpc("get_pending_transactions", {}, timeout=10)

    if _rpc_succeeded(result):
        # Try multiple possible response keys
        pending = (
            result.get("pending_transactions")
            or result.get("transactions")
            or result.get("data")
            or []
        )
        if isinstance(pending, list):
            return pending
    # RPC failed or returned error — return None so callers can distinguish
    # "no pending transactions" from "could not reach wallet"
    error_detail = ""
    if isinstance(result, dict):
        error_detail = result.get("error", "")
    _console(
        f"  [Sage] get_pending_transactions failed: {error_detail or 'no response'}"
    )
    return None


def _are_coins_spendable_rpc(coin_ids: list) -> Optional[bool]:
    """Call Sage's exact spendability endpoint for a set of coin ids."""
    if not coin_ids:
        return True

    normalized = []
    for cid in coin_ids:
        if isinstance(cid, str):
            clean = cid.lower()
            if clean.startswith("0x"):
                clean = clean[2:]
            normalized.append(clean)

    result = rpc(
        "get_are_coins_spendable",
        {
            "coin_ids": normalized,
        },
        timeout=10,
    )

    if result is None:
        return None

    return result.get("spendable", False) is True


def get_spendable_coins_rpc(wallet_id: int) -> Optional[Dict]:
    """Get the strict selectable-only spendable coins for a wallet."""
    return get_spendable_coins(wallet_id, min_amount_mojos=0)


def split_coins_rpc(
    wallet_id: int,
    target_coin_id: str,
    num_coins: int,
    amount_per_coin: int,
    fee_mojos: int = 0,
    is_cat: bool = False,
    *,
    _identity_recheck=None,
) -> Optional[Dict]:
    """Split a coin into multiple smaller coins using Sage's native /split endpoint.

    IMPORTANT: Sage uses a single generic /split endpoint (not split_xch/split_cat).
    It works for both XCH and CAT coins — Sage determines the type from the coin IDs.

    NOTE: Sage /split divides the parent coin evenly by output_count.
    The amount_per_coin parameter is NOT sent to Sage — it is used only
    by the caller for balance validation before calling this function.
    The actual output size = parent_coin_amount / output_count.

    Source: sage-api/src/requests/transactions.rs (struct Split)
    Parameters:
      - coin_ids: Vec<String>   — which coin(s) to split
      - output_count: u32       — how many output coins to create
      - fee: Amount (string)    — transaction fee in mojos
      - auto_submit: bool       — whether to submit immediately (default false)
    """
    if not _require_signing_capability():
        return None

    # Sage expects coin_ids as an array, strip 0x prefix
    bare_coin_id = target_coin_id.replace("0x", "") if target_coin_id else ""
    coin_ids = [bare_coin_id]

    payload = {
        "coin_ids": coin_ids,
        "output_count": num_coins,
        "fee": str(int(fee_mojos)),
        "auto_submit": True,
    }

    _console(
        f"   [Sage] Splitting coin {bare_coin_id[:16]}... into {num_coins} outputs via /split"
    )
    if _identity_recheck is not None:
        _identity_recheck("split_coins_rpc")
    result = rpc("split", payload, timeout=60, _identity_recheck=_identity_recheck)
    if WALLET_DEBUG:
        _console(f"  [Sage] split result: {result}")
    return result


def build_transaction_rpc(
    selected_coin_ids: list,
    actions: list,
    *,
    _identity_recheck=None,
) -> Optional[Dict]:
    """Construct, but never sign or submit, an exact-input Sage transaction."""
    if not _require_signing_capability():
        return None
    bare_ids = [cid.replace("0x", "") for cid in (selected_coin_ids or [])]
    payload = {
        "selected_coin_ids": bare_ids,
        "actions": actions,
        "auto_submit": False,
    }
    _console(
        f"   [Sage] create_transaction: {len(bare_ids)} selected coins, "
        f"{len(actions)} actions via /create_transaction"
    )
    if _identity_recheck is not None:
        _identity_recheck("create_transaction")
    result = rpc(
        "create_transaction",
        payload,
        timeout=60,
        _identity_recheck=_identity_recheck,
    )
    if WALLET_DEBUG:
        _console(f"  [Sage] create_transaction result: {result}")
    return result


def _unsigned_effect_refusal(reason: str, detail: Optional[str] = None) -> Dict:
    refusal = {"success": False, "reason": reason}
    if detail:
        # A stable sub-code naming the exact check that failed. It is
        # diagnostic only: the refusal stays a refusal whatever it says.
        refusal["detail"] = detail
    return refusal


def _upstream_refusal_code(result: Dict) -> Optional[str]:
    """The builder's own stable refusal code, if it gave one.

    ``wallet.build_transaction_rpc`` reports identity-gate blocks and Sage RPC
    failures as ``{"success": False, ...}`` dicts. Without this the preview
    only ever said UNSIGNED_EFFECT_NOT_INSPECTABLE, hiding the actual cause.
    Free text is never copied: only codes matching the stable-code pattern.
    """
    for key in ("reason", "error_code", "error"):
        value = result.get(key)
        if type(value) is str and _STABLE_CODE_RE.fullmatch(value):
            return value
    return None


def _canonical_hex(value) -> str:
    text = str(value or "").strip().lower()
    return text[2:] if text.startswith("0x") else text


def _exact_summary_mojos(value) -> int:
    if type(value) is int:
        result = value
    elif type(value) is str and value.isdigit():
        result = int(value)
    else:
        raise ValueError("amount is not an exact non-negative integer")
    if result < 0:
        raise ValueError("amount is negative")
    return result


def _summary_asset_id(value) -> tuple[str, str]:
    # Sage 0.13's public TransactionInput schema is ``asset: Option<Asset>``.
    # XCH may therefore arrive as JSON null, while CAT inputs contain the full
    # public Asset record (name, ticker, precision, icon URL, and so on) in
    # addition to asset_id.  Only asset_id is transaction-semantic here; the
    # display metadata must neither make a valid unsigned effect uninspectable
    # nor participate in the sealed effect contract.
    if value is None:
        return ("xch", "")
    if type(value) is not dict or "asset_id" not in value:
        raise ValueError("summary asset is malformed")
    asset_id = value.get("asset_id")
    if asset_id is not None and (
        type(asset_id) is not str
        or not re.fullmatch(r"(?:0x)?[0-9a-fA-F]{64}", asset_id)
    ):
        raise ValueError("summary asset id is malformed")
    normalized = _canonical_hex(asset_id)
    return ("cat", normalized) if normalized else ("xch", "")


def validate_unsigned_transaction_effect(result: Dict, contract: Dict) -> Dict:
    """Seal a Sage v0.13 TransactionSummary only when its full effect matches.

    Sage's official v0.13 response describes the fee and every input's outputs.
    Outputs which are also inputs are internal ephemeral spends; only external
    roots and final unspent outputs are compared with the immutable contract.
    """
    not_inspectable = "UNSIGNED_EFFECT_NOT_INSPECTABLE"
    if type(result) is not dict:
        return _unsigned_effect_refusal(not_inspectable, "UNSIGNED_BUILD_NO_RESPONSE")
    if type(contract) is not dict:
        return _unsigned_effect_refusal(not_inspectable, "EFFECT_CONTRACT_MALFORMED")
    if result.get("success") is False or result.get("error"):
        refusal = _unsigned_effect_refusal(not_inspectable, "UNSIGNED_BUILD_REFUSED")
        upstream = _upstream_refusal_code(result)
        if upstream:
            refusal["upstream_reason"] = upstream
        return refusal
    summary = result.get("summary")
    if type(summary) is not dict:
        return _unsigned_effect_refusal(not_inspectable, "SUMMARY_MISSING")
    inputs = summary.get("inputs")
    if type(inputs) is not list:
        return _unsigned_effect_refusal(not_inspectable, "SUMMARY_INPUTS_MISSING")
    if not inputs:
        return _unsigned_effect_refusal(not_inspectable, "SUMMARY_INPUTS_EMPTY")
    if not result.get("coin_spends"):
        return _unsigned_effect_refusal(not_inspectable, "COIN_SPENDS_MISSING")
    # Names the check in progress so a malformed field is reported precisely.
    check = "EFFECT_CONTRACT_MALFORMED"
    try:
        source_ids = {_canonical_hex(value) for value in contract["source_coin_ids"]}
        fee_ids = {_canonical_hex(value) for value in contract.get("fee_coin_ids", [])}
        if not source_ids or "" in source_ids or source_ids & fee_ids:
            raise ValueError("invalid claimed input cohorts")
        expected_roots = source_ids | fee_ids
        expected_fee = _exact_summary_mojos(contract["fee_mojos"])
        check = "SUMMARY_FEE_MALFORMED"
        if _exact_summary_mojos(summary.get("fee")) != expected_fee:
            return _unsigned_effect_refusal("FEE_MISMATCH")

        check = "SUMMARY_INPUT_MALFORMED"
        input_by_id = {}
        all_output_ids = set()
        duplicate_output = False
        for item in inputs:
            if type(item) is not dict or type(item.get("outputs")) is not list:
                raise ValueError("malformed input summary")
            coin_id = _canonical_hex(item.get("coin_id"))
            if not coin_id or coin_id in input_by_id:
                raise ValueError("malformed input identity")
            input_by_id[coin_id] = item
            for output in item["outputs"]:
                if type(output) is not dict:
                    raise ValueError("malformed output summary")
                output_id = _canonical_hex(output.get("coin_id"))
                if not output_id or output_id in all_output_ids:
                    duplicate_output = True
                all_output_ids.add(output_id)
        if duplicate_output:
            return _unsigned_effect_refusal("DUPLICATE_OUTPUT_ID")

        # A coin created and spent inside the same bundle is not an external root.
        root_ids = set(input_by_id) - all_output_ids
        if not source_ids.issubset(root_ids):
            return _unsigned_effect_refusal("SOURCE_COHORT_MISMATCH")
        if root_ids - expected_roots:
            return _unsigned_effect_refusal("UNCLAIMED_REMOVAL")
        if root_ids != expected_roots:
            return _unsigned_effect_refusal("SOURCE_COHORT_MISMATCH")

        source_asset = str(contract.get("source_asset", "")).lower()
        cat_asset_id = _canonical_hex(contract.get("cat_asset_id"))
        check = "SUMMARY_ASSET_MALFORMED"
        for coin_id in root_ids:
            asset, asset_id = _summary_asset_id(input_by_id[coin_id].get("asset"))
            expected_asset = "xch" if coin_id in fee_ids else source_asset
            if asset != expected_asset or (asset == "cat" and asset_id != cat_asset_id):
                return _unsigned_effect_refusal("SOURCE_ASSET_MISMATCH")

        actual_effects = []
        actual_outputs = []
        input_ids = set(input_by_id)
        for parent in inputs:
            check = "SUMMARY_ASSET_MALFORMED"
            asset, asset_id = _summary_asset_id(parent.get("asset"))
            if asset == "cat" and asset_id != cat_asset_id:
                return _unsigned_effect_refusal("SOURCE_ASSET_MISMATCH")
            for output in parent["outputs"]:
                check = "SUMMARY_OUTPUT_MALFORMED"
                output_id = _canonical_hex(output.get("coin_id"))
                if output_id in input_ids:
                    continue
                if output.get("receiving") is not True or output.get("burning") is True:
                    return _unsigned_effect_refusal("OUTPUT_MISMATCH")
                effect = (
                    asset,
                    str(output.get("address") or ""),
                    _exact_summary_mojos(output.get("amount")),
                )
                actual_effects.append(effect)
                actual_outputs.append((*effect, output_id))
        check = "EFFECT_CONTRACT_OUTPUTS_MALFORMED"
        expected_effects = []
        for output in contract["outputs"]:
            if type(output) is not dict:
                raise ValueError("malformed expected output")
            expected_effects.append(
                (
                    str(output.get("asset") or "").lower(),
                    str(output.get("address") or ""),
                    _exact_summary_mojos(output.get("amount_mojos")),
                )
            )
        if Counter(actual_effects) != Counter(expected_effects):
            return _unsigned_effect_refusal("OUTPUT_MISMATCH")

        expected_by_effect = {}
        for output in contract["outputs"]:
            effect = (
                str(output.get("asset") or "").lower(),
                str(output.get("address") or ""),
                _exact_summary_mojos(output.get("amount_mojos")),
            )
            purpose = output.get("purpose")
            ordinal = output.get("ordinal")
            if type(purpose) is not str or not purpose or type(ordinal) is not int:
                raise ValueError("malformed output designation")
            expected_by_effect.setdefault(effect, []).append((purpose, ordinal))
        actual_by_effect = {}
        for asset, address, amount, output_id in actual_outputs:
            actual_by_effect.setdefault((asset, address, amount), []).append(output_id)
        constructed_outputs = []
        for effect in sorted(expected_by_effect):
            designations = sorted(expected_by_effect[effect])
            output_ids = sorted(actual_by_effect[effect])
            if len(designations) != len(output_ids):
                return _unsigned_effect_refusal("OUTPUT_MISMATCH")
            for (purpose, ordinal), output_id in zip(designations, output_ids):
                constructed_outputs.append(
                    {
                        "asset": effect[0],
                        "address": effect[1],
                        "amount_mojos": effect[2],
                        "purpose": purpose,
                        "ordinal": ordinal,
                        "coin_id": output_id,
                    }
                )
    except (KeyError, TypeError, ValueError, AttributeError):
        return _unsigned_effect_refusal(not_inspectable, check)

    sealed = dict(result)
    sealed["success"] = True
    sealed["_catalyst_validated_unsigned"] = True
    sealed["constructed_outputs"] = constructed_outputs
    sealed["constructed_output_ids"] = sorted(
        output["coin_id"] for output in constructed_outputs
    )
    sealed["_catalyst_unsigned_digest"] = hashlib.sha256(
        _json.dumps(
            {"summary": result["summary"], "coin_spends": result["coin_spends"]},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    return sealed


# chia Err.BLOCK_COST_EXCEEDS_MAX, as chia_rs raises ValueError("ValidationError", 23).
_BLOCK_COST_EXCEEDS_MAX = 23


def _unsigned_bundle_conditions(result: Dict):
    """Parse and execute an unsigned bundle without signing or RPC effects."""
    outcome, execution = _unsigned_bundle_execution(result)
    return execution if outcome == "ok" else None


def _unsigned_bundle_execution(result: Dict):
    """Execute an unsigned bundle: ("ok", (spends, conditions)), or a refusal.

    ``("cost_exceeds_block", None)`` means the bundle parsed and failed only
    because its CLVM cost exceeds one block's maximum; anything else that does
    not execute is ``("invalid", None)``.
    """

    if type(result) is not dict or type(result.get("coin_spends")) is not list:
        return ("invalid", None)
    try:
        from chia_rs import (
            CoinSpend,
            ConsensusConstants,
            G2Element,
            SpendBundle,
            get_conditions_from_spendbundle,
        )
        from chia_rs.sized_ints import uint32

        def prefixed_hex(value):
            if isinstance(value, str) and not value.startswith("0x"):
                return f"0x{value}"
            return value

        spends = []
        for raw_spend in result["coin_spends"]:
            if type(raw_spend) is not dict or type(raw_spend.get("coin")) is not dict:
                return ("invalid", None)
            spend = dict(raw_spend)
            coin = dict(spend["coin"])
            coin["parent_coin_info"] = prefixed_hex(coin.get("parent_coin_info"))
            coin["puzzle_hash"] = prefixed_hex(coin.get("puzzle_hash"))
            spend["coin"] = coin
            spend["puzzle_reveal"] = prefixed_hex(spend.get("puzzle_reveal"))
            spend["solution"] = prefixed_hex(spend.get("solution"))
            spends.append(CoinSpend.from_json_dict(spend))
        if not spends:
            return ("invalid", None)
        constants = ConsensusConstants.from_bytes(
            bytes.fromhex(_MAINNET_CONSENSUS_CONSTANTS_HEX)
        )
        try:
            conditions = get_conditions_from_spendbundle(
                SpendBundle(spends, G2Element()),
                constants.MAX_BLOCK_COST_CLVM,
                constants,
                uint32(0xFFFFFFFF),
            )
        except ValueError as exc:
            if exc.args == ("ValidationError", _BLOCK_COST_EXCEEDS_MAX):
                return ("cost_exceeds_block", None)
            raise
        if int(conditions.cost) > 0:
            return ("ok", (spends, conditions))
        return ("invalid", None)
    except (AttributeError, KeyError, TypeError, ValueError):
        return ("invalid", None)


def cancel_transaction_expires_at(result: Any) -> Optional[int]:
    """Earliest ASSERT_BEFORE_SECONDS_ABSOLUTE in an executed bundle, or None.

    Sage 0.14 adds ``now + 3600`` (user-configurable, 0 = off) to every
    non-offer transaction it builds, including offer cancels.  Past that
    bound the cancel can never confirm and Sage drops it.  Read-only: the
    bundle is executed, never signed or submitted.
    """
    try:
        execution = _unsigned_bundle_conditions(result)
        if execution is None:
            return None
        _spends, conditions = execution
        bounds = [getattr(conditions, "before_seconds_absolute", None)]
        if bounds[0] is None:
            bounds = [
                getattr(spend, "before_seconds_absolute", None)
                for spend in getattr(conditions, "spends", None) or ()
            ]
        values = [int(bound) for bound in bounds if bound is not None]
        values = [value for value in values if value > 0]
        return min(values) if values else None
    except Exception:
        return None


def estimate_unsigned_transaction_cost(result: Dict) -> Optional[int]:
    """Return executable cost only; this alone does not prove effect identity."""
    execution = _unsigned_bundle_conditions(result)
    return int(execution[1].cost) if execution is not None else None


def unsigned_cost_exceeds_block_limit(result: Dict) -> bool:
    """True only if the bundle parses but costs more than one block allows."""
    return _unsigned_bundle_execution(result)[0] == "cost_exceeds_block"


def inspect_unsigned_transaction_effect(result: Dict, contract: Dict) -> Dict:
    """Validate summary and executable effects before trusting exact cost."""
    validated = validate_unsigned_transaction_effect(result, contract)
    if validated.get("_catalyst_validated_unsigned") is not True:
        return validated
    execution = _unsigned_bundle_conditions(validated)
    if execution is None:
        return _unsigned_effect_refusal("FEE_UNSIGNED_COST_UNAVAILABLE")
    from unsigned_effect_binding import executable_matches_summary

    spends, conditions = execution
    if not executable_matches_summary(
        spends, conditions, validated["summary"], _exact_summary_mojos
    ):
        return _unsigned_effect_refusal("UNSIGNED_EXECUTABLE_EFFECT_MISMATCH")
    validated["_catalyst_executable_effect_bound"] = True
    validated["_catalyst_exact_unsigned_cost"] = int(conditions.cost)
    return validated


def submit_built_transaction_rpc(
    validated_result: Dict, *, _identity_recheck=None
) -> Optional[Dict]:
    """Sign and submit only a result sealed by exact unsigned-effect validation."""
    actual_digest = None
    if type(validated_result) is dict:
        try:
            actual_digest = hashlib.sha256(
                _json.dumps(
                    {
                        "summary": validated_result["summary"],
                        "coin_spends": validated_result["coin_spends"],
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
        except (KeyError, TypeError, ValueError):
            actual_digest = None
    if (
        type(validated_result) is not dict
        or validated_result.get("_catalyst_validated_unsigned") is not True
        or not validated_result.get("coin_spends")
        or actual_digest != validated_result.get("_catalyst_unsigned_digest")
    ):
        return {
            "success": False,
            "reason": "UNSIGNED_EFFECT_NOT_VALIDATED",
            "_catalyst_effect_attempted": False,
        }
    return _submit_coin_spends_if_needed(
        validated_result,
        "create_transaction",
        _identity_recheck=_identity_recheck,
    )


def create_transaction_rpc(
    selected_coin_ids: list,
    actions: list,
    auto_submit: bool = True,
    *,
    _identity_recheck=None,
) -> Optional[Dict]:
    """Sage's flexible transaction builder with forced coin selection.

    /create_transaction supports:
    - selected_coin_ids: force specific input coins to be spent
    - actions: arbitrary custom-sized output amounts

    This is the correct approach for topup splits — /send_xch silently
    ignores coin_ids hints, but /create_transaction honors selected_coin_ids.

    Source: sage-api/src/requests/action_system.rs (struct CreateTransaction)
    Parameters:
      - selected_coin_ids: Vec<String>  — pre-selected input coins (bare hex, no 0x)
      - actions: Vec<Action>            — send/fee actions for outputs
      - auto_submit: bool               — whether to submit immediately

    Action types (serde snake_case tagged):
      Send XCH:
        {"type": "send", "id": {"type": "xch"}, "address": "xch1...",
         "amount": "<mojos>", "memos": []}
      Send CAT:
        {"type": "send", "id": {"type": "existing", "asset_id": "0x..."},
         "address": "xch1...", "amount": "<mojos>", "memos": []}
      Fee:
        {"type": "fee", "amount": "<mojos>"}
    """
    result = build_transaction_rpc(
        selected_coin_ids, actions, _identity_recheck=_identity_recheck
    )
    if auto_submit:
        return _submit_coin_spends_if_needed(
            result,
            "create_transaction",
            _identity_recheck=_identity_recheck,
        )
    return result


def _response_transaction_id(result: Optional[Dict]) -> Optional[str]:
    if not isinstance(result, dict):
        return None
    single = result.get("transaction_id") or result.get("tx_id")
    if single:
        return str(single)
    tx_ids = result.get("transaction_ids")
    if isinstance(tx_ids, list) and tx_ids:
        return str(tx_ids[0])
    nested = result.get("transaction") or result.get("tx")
    if isinstance(nested, dict):
        nested_single = nested.get("transaction_id") or nested.get("tx_id")
        if nested_single:
            return str(nested_single)
        nested_ids = nested.get("transaction_ids")
        if isinstance(nested_ids, list) and nested_ids:
            return str(nested_ids[0])
    return None


def _spend_bundle_transaction_id(spend_bundle: Any) -> Optional[str]:
    """Return the authoritative transaction id for a signed Sage spend bundle."""
    if not isinstance(spend_bundle, dict):
        return None
    try:
        from chia_rs import SpendBundle

        # Sage v0.13 serializes puzzle_reveal and solution as bare hex while
        # chia_rs expects every bytes field to use a 0x prefix.  Normalize only
        # the known bytes fields on a copy so callers keep the exact RPC body.
        def _prefixed_hex(value: Any) -> Any:
            if not isinstance(value, str) or value.startswith("0x"):
                return value
            if re.fullmatch(r"(?:[0-9a-fA-F]{2})*", value):
                return f"0x{value}"
            return value

        normalized = dict(spend_bundle)
        normalized["aggregated_signature"] = _prefixed_hex(
            normalized.get("aggregated_signature")
        )
        normalized_spends = []
        for raw_spend in normalized.get("coin_spends") or []:
            if not isinstance(raw_spend, dict):
                return None
            spend = dict(raw_spend)
            raw_coin = spend.get("coin")
            if isinstance(raw_coin, dict):
                coin = dict(raw_coin)
                coin["parent_coin_info"] = _prefixed_hex(coin.get("parent_coin_info"))
                coin["puzzle_hash"] = _prefixed_hex(coin.get("puzzle_hash"))
                spend["coin"] = coin
            spend["puzzle_reveal"] = _prefixed_hex(spend.get("puzzle_reveal"))
            spend["solution"] = _prefixed_hex(spend.get("solution"))
            normalized_spends.append(spend)
        normalized["coin_spends"] = normalized_spends

        transaction_id = SpendBundle.from_json_dict(normalized).name().hex()
    except Exception:
        return None
    if re.fullmatch(r"[0-9a-fA-F]{64}", transaction_id or ""):
        return transaction_id.lower()
    return None


def _pending_transaction_ids() -> Optional[set[str]]:
    """Return an exact snapshot of Sage's pending transaction identities."""
    try:
        pending = get_pending_transactions()
    except Exception:
        return None
    if not isinstance(pending, list):
        return None

    transaction_ids: set[str] = set()
    for transaction in pending:
        if not isinstance(transaction, dict):
            return None
        transaction_id = transaction.get("transaction_id")
        if not isinstance(transaction_id, str) or not re.fullmatch(
            r"(?:0x)?[0-9a-fA-F]{64}", transaction_id
        ):
            return None
        transaction_ids.add(transaction_id.lower())
    return transaction_ids


def _submit_coin_spends_if_needed(
    result: Optional[Dict],
    context: str,
    *,
    _identity_recheck=None,
    _track_pending_identity: bool = False,
) -> Optional[Dict]:
    """Sign and submit Sage responses that only contain unsigned coin_spends."""
    if not isinstance(result, dict):
        return result
    if result.get("error") or result.get("success") is False:
        return result
    if _response_transaction_id(result):
        return result

    coin_spends = result.get("coin_spends")
    if not coin_spends:
        return result

    if _identity_recheck is not None:
        _identity_recheck(f"{context}:sign")
    try:
        sign_resp = _sage_post(
            "sign_coin_spends",
            {
                "coin_spends": coin_spends,
                "auto_submit": False,
                "partial": False,
            },
            timeout=30,
            _identity_recheck=_identity_recheck,
        )
    except mutation_gate.MutationBlocked:
        raise
    except Exception as exc:
        return {
            "success": False,
            "error": f"{context} sign_coin_spends failed: {exc}",
        }

    if not isinstance(sign_resp, dict):
        return {
            "success": False,
            "error": f"{context} sign_coin_spends returned non-dict response",
        }

    spend_bundle = sign_resp.get("spend_bundle")
    if not spend_bundle or not spend_bundle.get("aggregated_signature"):
        return {
            "success": False,
            "error": f"{context} sign_coin_spends returned no signed spend bundle",
        }

    bundle_transaction_id = _spend_bundle_transaction_id(spend_bundle)
    pending_before = (
        _pending_transaction_ids()
        if _track_pending_identity and not bundle_transaction_id
        else None
    )

    if _identity_recheck is not None:
        _identity_recheck(f"{context}:submit")
    try:
        submit_resp = _sage_post(
            "submit_transaction",
            {
                "spend_bundle": spend_bundle,
            },
            timeout=30,
            _identity_recheck=_identity_recheck,
        )
    except mutation_gate.MutationBlocked:
        raise
    except Exception as exc:
        return {
            "success": False,
            "error": f"{context} submit_transaction failed: {exc}",
        }

    if not isinstance(submit_resp, dict):
        return {
            "success": False,
            "error": f"{context} submit_transaction returned non-dict response",
        }

    submit_error = submit_resp.get("error") or submit_resp.get("reason")
    submit_status = str(submit_resp.get("status", "") or "").lower()
    if (
        submit_error
        or submit_status in ("failed", "error", "rejected")
        or submit_resp.get("success") is False
    ):
        return {
            "success": False,
            "error": f"{context} submit_transaction rejected: "
            f"{submit_error or submit_status or 'success=false'}",
            "submit_response": submit_resp,
        }

    out = dict(result)
    out["success"] = True
    out["submitted"] = True
    out["submit_response"] = submit_resp
    tx_id = _response_transaction_id(submit_resp)
    if not tx_id:
        tx_id = bundle_transaction_id
    if not tx_id and _track_pending_identity and pending_before is not None:
        pending_after = _pending_transaction_ids()
        if pending_after is not None:
            new_transaction_ids = pending_after - pending_before
            if len(new_transaction_ids) == 1:
                tx_id = next(iter(new_transaction_ids))
    if tx_id:
        out["transaction_id"] = tx_id
    else:
        if pending_before is None:
            return {
                "success": False,
                "error": (
                    f"{context} submit_transaction returned no transaction id "
                    "and pending transaction state could not be verified"
                ),
                "submit_response": submit_resp,
            }
        return {
            "success": False,
            "error": (
                f"{context} submit_transaction returned no transaction id "
                "and Sage reported no uniquely new pending transaction"
            ),
            "submit_response": submit_resp,
        }
    return out


def sage_topup_split(
    source_coin_id: str,
    num_coins: int,
    trading_size_mojos: int,
    own_address: str,
    fee_mojos: int = 0,
    is_cat: bool = False,
    fee_coin_id: Optional[str] = None,
    *,
    _identity_recheck=None,
) -> Optional[Dict]:
    """One-step topup split using Sage's /create_transaction endpoint.

    Spends the designated topup pool coin (source_coin_id) and creates
    num_coins output coins of exactly trading_size_mojos each in a single
    atomic transaction.  Change returns to the wallet automatically.
    For fee-paid CAT topups, callers may also pass a dedicated XCH fee coin
    so Sage does not auto-select a fee input.

    Using /create_transaction instead of /send_xch because /send_xch does NOT
    honour the coin_ids hint — Sage's SendXch struct has no such field, so the
    param is silently dropped and Sage picks coins freely (consuming tier_spare
    coins from other tiers rather than the intended topup pool coin).

    /create_transaction's selected_coin_ids IS honoured by Sage (pre-selects
    the coins before running normal selection logic).
    """
    if is_cat:
        asset_id = _get_cat_asset_id()
        if not asset_id:
            _console(
                "  [Sage] CAT_ASSET_ID not configured — cannot sage_topup_split CAT"
            )
            return None
        send_id = {"type": "existing", "asset_id": asset_id}
    else:
        send_id = {"type": "xch"}

    actions: list = []

    # N send-to-self actions, each of exactly trading_size_mojos
    for _ in range(num_coins):
        actions.append(
            {
                "type": "send",
                "id": send_id,
                "address": own_address,
                "amount": str(int(trading_size_mojos)),
                "memos": [],
            }
        )

    # Explicit fee action (if any)
    if fee_mojos > 0:
        actions.append(
            {
                "type": "fee",
                "amount": str(int(fee_mojos)),
            }
        )

    selected_coin_ids = [source_coin_id]
    if fee_mojos > 0 and fee_coin_id:
        selected_coin_ids.append(fee_coin_id)

    return create_transaction_rpc(
        selected_coin_ids=selected_coin_ids,
        actions=actions,
        auto_submit=True,
        _identity_recheck=_identity_recheck,
    )


def combine_coins(
    coin_ids: list, fee_mojos: int = 0, *, _identity_recheck=None
) -> Optional[Dict]:
    """Combine multiple coins into one using Sage's native /combine endpoint.

    IMPORTANT: Sage uses a single generic /combine endpoint (not combine_xch/combine_cat).
    It works for both XCH and CAT coins — Sage determines the type from the coin IDs.

    Source: sage-api/src/requests/transactions.rs (struct Combine)
    Parameters:
      - coin_ids: Vec<String>   — which coins to combine
      - fee: Amount (string)    — transaction fee in mojos

    Returns None if wallet is watch-only (no signing capability).
      - auto_submit: bool       — whether to submit immediately (default false)
    """
    if not _require_signing_capability():
        return None

    # Strip 0x prefixes
    bare_ids = [cid.replace("0x", "") for cid in coin_ids]

    payload = {
        "coin_ids": bare_ids,
        "fee": str(int(fee_mojos)),
        "auto_submit": False,
    }

    _console(f"   [Sage] Combining {len(bare_ids)} coins via /combine")
    if _identity_recheck is not None:
        _identity_recheck("combine")
    result = rpc("combine", payload, timeout=120, _identity_recheck=_identity_recheck)
    if WALLET_DEBUG:
        _console(f"  [Sage] combine result: {result}")
    return _submit_coin_spends_if_needed(
        result,
        "combine",
        _identity_recheck=_identity_recheck,
        _track_pending_identity=True,
    )


def get_transaction(transaction_id: str, timeout: int = 10) -> Optional[Dict]:
    """Get transaction status by ID.

    Sage's ``get_transaction`` request accepts a numeric transaction height,
    not a spend-bundle transaction id (including in Sage 0.12.9 and 0.13.0).
    The wallet facade exposes Chia's id-based contract, so there is no safe
    Sage RPC call to make here.  Return ``None`` to select the existing
    pending-transaction and exact-coin observation fallback instead of
    producing a misleading HTTP 422 warning for every submitted split.
    """
    del transaction_id, timeout
    return None


def get_transaction_by_height(height: int, timeout: int = 10) -> Optional[Dict]:
    """Read one confirmed Sage transaction by its authoritative height.

    Sage's list endpoint can omit an offer-cancellation transaction even after
    the selected offer coin reports an exact ``spent_height``.  The native
    endpoint is height-addressed, so expose that read-only contract separately
    from the Chia-compatible transaction-id function above.
    """

    if type(height) is not int or isinstance(height, bool) or height <= 0:
        return None
    try:
        result = rpc("get_transaction", {"height": height}, timeout=timeout)
    except Exception:
        return None
    transaction = result.get("transaction") if type(result) is dict else None
    if transaction is None:
        return {"success": True, "transaction": None}
    if type(transaction) is not dict:
        return None
    return {"success": True, "transaction": transaction}


def split_coins_bulk(
    wallet_id: int,
    num_coins: int,
    coin_size_mojos: int,
    fee_mojos: int = 0,
    reserve_multiplier: float = 2.0,
    is_cat: bool = False,
    cat_decimals: int = 3,
    *,
    _identity_recheck=None,
) -> Optional[Dict]:
    """Split wallet balance using Sage's native split endpoints.

    Strategy matches wallet_chia.py:
    1. Find largest spendable coin
    2. Use Sage's split_xch or split_cat
    3. Remainder stays as reserve
    """
    _console(f"💰 [Sage] Smart coin splitting for wallet {wallet_id}...")

    # Get spendable coins
    coins_result = get_spendable_coins_rpc(wallet_id)

    if not coins_result or not coins_result.get("success"):
        return {"success": False, "error": "Failed to get spendable coins"}

    coin_records = coins_result.get("confirmed_records", [])

    if not coin_records:
        return {"success": False, "error": "No spendable coins found"}

    # Filter to unspent only
    unspent_records = [r for r in coin_records if r.get("spent_block_index", 0) == 0]

    if not unspent_records:
        return {"success": False, "error": "All coins pending spend"}

    _console(f"   📊 Found {len(unspent_records)} unspent coins")

    # Find largest coin
    largest_coin = max(unspent_records, key=lambda c: c["coin"]["amount"])
    coin_amount = largest_coin["coin"]["amount"]

    # Get coin ID — Sage stores it directly in the record
    coin_id = largest_coin.get("coin_id", "")

    # If no coin_id in record, calculate it (same as Chia method)
    if not coin_id:
        parent = largest_coin["coin"]["parent_coin_info"]
        puzzle = largest_coin["coin"]["puzzle_hash"]
        amount = largest_coin["coin"]["amount"]

        if not parent.startswith("0x"):
            parent = "0x" + parent
        if not puzzle.startswith("0x"):
            puzzle = "0x" + puzzle

        parent_bytes = bytes.fromhex(parent.replace("0x", ""))
        puzzle_bytes = bytes.fromhex(puzzle.replace("0x", ""))
        # Chia uses variable-length signed encoding, NOT fixed 8 bytes.
        # Using fixed 8 bytes produces the WRONG coin_id for small amounts.
        if amount > 0:
            byte_count = (amount.bit_length() + 8) >> 3
            amount_bytes = amount.to_bytes(byte_count, "big", signed=True)
        else:
            amount_bytes = b"\x00"
        coin_id = (
            "0x"
            + hashlib.sha256(parent_bytes + puzzle_bytes + amount_bytes).hexdigest()
        )

    if is_cat:
        token_amount = coin_size_mojos
        coin_scale = 10**cat_decimals
        coin_amount_tokens = coin_amount / coin_scale
        needed = num_coins * token_amount

        _console(f"   📊 Largest CAT coin: {coin_amount_tokens:.2f} tokens")
        _console(f"   🎯 Target: {num_coins} coins × {token_amount:.2f} tokens")

        if coin_amount_tokens < needed:
            return {
                "success": False,
                "error": f"Insufficient balance: have {coin_amount_tokens:.2f}, need {needed:.2f}",
            }
    else:
        coin_amount_xch = coin_amount / 1e12
        total_needed_mojos = num_coins * coin_size_mojos
        total_needed_xch = total_needed_mojos / 1e12

        _console(
            f"   📊 Largest XCH coin: {coin_amount_xch:.4f} XCH ({coin_amount} mojos)"
        )
        _console(f"   🎯 Target: {num_coins} coins × {coin_size_mojos / 1e12:.4f} XCH")

        if coin_amount < total_needed_mojos:
            return {
                "success": False,
                "error": f"Insufficient balance: have {coin_amount_xch:.4f} XCH, need {total_needed_xch:.4f} XCH",
            }

    _console(f"   🎲 [Sage] Splitting coin {coin_id[:18]}...")

    if _identity_recheck is not None:
        _identity_recheck("split_coins_bulk:split")
    result = split_coins_rpc(
        wallet_id=wallet_id,
        target_coin_id=coin_id,
        num_coins=num_coins,
        amount_per_coin=int(coin_size_mojos)
        if not is_cat
        else int(coin_size_mojos * (10**cat_decimals)),
        fee_mojos=fee_mojos,
        is_cat=is_cat,
        _identity_recheck=_identity_recheck,
    )

    if result and result.get("success"):
        _console("   ✅ [Sage] Split transaction submitted!")
        return {
            "success": True,
            "coins_created": num_coins,
            "transaction_id": result.get("transaction_id"),
        }
    else:
        error = result.get("error", "Unknown error") if result else "RPC call failed"
        _console(f"   ❌ [Sage] split failed: {error}")
        return {"success": False, "error": error}


def wait_for_coin_confirmations(
    wallet_id: int,
    target_coin_size_mojos: int,
    target_count: int,
    tolerance: float = 0.25,
    max_wait_seconds: int = 300,
    poll_interval: int = 10,
    progress_callback=None,
) -> bool:
    """Wait for coins to confirm after splitting."""
    start_time = time.time()

    while (time.time() - start_time) < max_wait_seconds:
        confirmed = count_suitable_coins(wallet_id, target_coin_size_mojos, tolerance)

        if progress_callback:
            progress_callback(confirmed, target_count)

        if confirmed >= target_count:
            return True

        time.sleep(poll_interval)

    return False


# ============================================================================
# BALANCE & ADDRESS
# ============================================================================


def get_wallet_balance(wallet_id: int):
    """Get wallet balance — translated for Sage.

    Sage doesn't have a direct get_wallet_balance endpoint.
    We use get_sync_status for XCH (has balance + selectable_balance),
    and get_coins for CATs (two calls: one for all coins, one for selectable).

    Returns confirmed_wallet_balance = total (including locked in offers),
    spendable_balance = only free/selectable coins.
    """
    if _is_cat_wallet(wallet_id):
        asset_id = _resolve_asset_id(wallet_id)
        if not asset_id:
            return None

        # CAT balance: "selectable" = spendable, "owned" = total (free + locked)
        # Valid Sage filter_mode values: all, selectable, owned, spent, clawback
        # "all" includes spent coins. Both current views must be complete.
        sel_coins = _get_complete_sage_coin_rows(asset_id, "selectable", timeout=10)
        if sel_coins is None:
            return {
                "success": False,
                "error": f"CAT selectable balance view incomplete for wallet {wallet_id}",
            }
        spendable = sum(int(c.get("amount", "0")) for c in sel_coins)

        owned_coins = _get_complete_sage_coin_rows(asset_id, "owned", timeout=10)
        if owned_coins is None:
            return {
                "success": False,
                "error": f"CAT owned balance view incomplete for wallet {wallet_id}",
            }
        total = sum(int(c.get("amount", "0")) for c in owned_coins)

        if not hasattr(get_wallet_balance, "_cat_diag_logged"):
            get_wallet_balance._cat_diag_logged = True
            _console(
                f"  [Sage] CAT balance for {asset_id[:12]}...: "
                f"selectable={spendable} ({len(sel_coins)} coins), "
                f"owned={total} ({len(owned_coins)} coins)",
                flush=True,
            )

        if total < spendable:
            total = spendable

        return {
            "success": True,
            "wallet_balance": {
                "confirmed_wallet_balance": total,
                "spendable_balance": spendable,
                "unconfirmed_wallet_balance": total,
                "pending_coin_removal_count": 0,
                "wallet_id": wallet_id,
            },
        }
    else:
        # XCH balance: Sage's get_sync_status only has selectable_balance (no total).
        # Valid Sage filter_mode values: all, selectable, owned, spent, clawback
        # "owned" = currently held coins (free + offer-locked, not spent)
        # "selectable" = spendable only (free, not locked in offers)
        # Total = owned sum, Spendable = selectable sum (or selectable_balance from sync)

        # Step 1: get selectable (spendable) from get_sync_status (fastest)
        spendable = 0
        sync = rpc("get_sync_status", {}, timeout=5)
        if _rpc_succeeded(sync):
            sel_val = sync.get("selectable_balance")
            if sel_val is not None:
                exact_balance = _exact_nonnegative_atomic_amount(sel_val)
                if exact_balance is None:
                    return {
                        "success": False,
                        "error": "XCH selectable balance is not an exact atomic amount",
                    }
                spendable = exact_balance

        # Step 2: get ALL owned XCH coins (free + offer-locked) for total
        owned_coins = _get_complete_sage_coin_rows(None, "owned", timeout=10)
        if owned_coins is None:
            return {
                "success": False,
                "error": "XCH owned balance view incomplete",
            }
        total = sum(int(c.get("amount", "0")) for c in owned_coins)

        if not hasattr(get_wallet_balance, "_xch_diag_logged"):
            get_wallet_balance._xch_diag_logged = True
            _console(
                f"  [Sage] XCH balance: selectable_balance={spendable / 1e12:.4f}, "
                f"owned={total / 1e12:.4f} ({len(owned_coins)} coins), "
                f"locked_est={(total - spendable) / 1e12:.4f}",
                flush=True,
            )

        # V5 FIX: Removed the "inflated" warning that fired 1,776+ times.
        # With filter_mode="owned", total CORRECTLY includes offer-locked coins.
        # When you have 100 offers, owned (84.7) >> spendable (1.2) is normal.
        # The old check replaced total with spendable, losing locked coin data.
        # Now we keep total as-is (it's the true confirmed_wallet_balance).
        # Only log a one-time diagnostic if the ratio is extreme.
        if total > spendable * 50 and spendable > 0:
            if not hasattr(get_wallet_balance, "_xch_inflated_warned"):
                get_wallet_balance._xch_inflated_warned = True
                _console(
                    f"  [Sage] XCH owned/spendable ratio high: "
                    f"owned={total / 1e12:.1f}, spendable={spendable / 1e12:.1f} "
                    f"(normal when most coins are locked by offers)",
                    flush=True,
                )

        # Ensure total >= spendable
        if total < spendable:
            total = spendable

        # A genuinely empty wallet is a valid state — return the zero
        # balance instead of None so callers can distinguish "empty" from
        # "RPC failed".  RPC failures already return None earlier in this
        # function (before we computed `total`/`spendable`).

        return {
            "success": True,
            "wallet_balance": {
                "confirmed_wallet_balance": total,
                "spendable_balance": spendable,
                "unconfirmed_wallet_balance": total,
                "pending_coin_removal_count": 0,
                "wallet_id": wallet_id,
            },
        }


def get_balances_parallel(wallet_ids: list = None):
    """Fetch multiple wallet balances in parallel."""
    if wallet_ids is None:
        wallet_ids = [WALLET_ID_XCH]

    results = {}
    with ThreadPoolExecutor(max_workers=len(wallet_ids)) as executor:
        future_to_id = {
            executor.submit(get_wallet_balance, wid): wid for wid in wallet_ids
        }
        for future in as_completed(future_to_id):
            wallet_id = future_to_id[future]
            try:
                results[wallet_id] = future.result()
            except Exception as e:
                _console(f"❌ [Sage] Failed to get balance for wallet {wallet_id}: {e}")
                results[wallet_id] = None
    return results


def _resolve_asset_id(wallet_id: int) -> Optional[str]:
    """Resolve a wallet_id to a CAT asset_id using the discovery mapping.

    Falls back to the configured CAT_ASSET_ID from .env if the mapping
    hasn't been populated yet (get_wallets() not called).
    """
    global _wallet_id_to_asset_id
    if wallet_id in _wallet_id_to_asset_id:
        resolved = _wallet_id_to_asset_id[wallet_id]
        # Cross-check: warn if resolved asset doesn't match configured
        configured = _get_cat_asset_id()
        if configured:
            r_norm = (resolved or "").lower().replace("0x", "")
            c_norm = configured.lower().replace("0x", "")
            if r_norm != c_norm:
                if not hasattr(_resolve_asset_id, f"_mismatch_warned_{wallet_id}"):
                    setattr(_resolve_asset_id, f"_mismatch_warned_{wallet_id}", True)
                    _console(
                        f"⚠️  [Sage] _resolve_asset_id({wallet_id}): "
                        f"mapped={resolved[:16]}... vs configured={configured[:16]}... "
                        f"— MISMATCH! Full mapping: {_wallet_id_to_asset_id}"
                    )
        return resolved
    # Fallback: use configured asset_id (single-CAT mode)
    return _get_cat_asset_id()


def get_wallets():
    """Discover ALL CAT tokens in the Sage wallet via get_cats RPC.

    Sage's get_cats endpoint returns every CAT the wallet holds, with
    asset_id, name, ticker, balance, etc. We convert these into
    synthetic Chia-format wallet entries and populate the
    _wallet_id_to_asset_id mapping so other functions (get_wallet_balance,
    get_spendable_coins, etc.) can work with any CAT.

    Synthetic wallet_id assignment:
      - XCH is always WALLET_ID_XCH (typically 1)
      - The configured CAT (from .env) gets CAT_WALLET_ID (typically 5)
      - Other discovered CATs get IDs starting from 100, incrementing
    """
    global _wallet_id_to_asset_id

    wallets = [
        {"id": WALLET_ID_XCH, "name": "Chia Wallet", "type": 0},
    ]

    # Try Sage's get_cats RPC to discover all CATs in the wallet
    try:
        result = rpc("get_cats", {}, timeout=10)
    except Exception as e:
        _console(f"  [Sage] get_cats RPC failed: {e} -- falling back to .env config")
        result = None

    if result and isinstance(result, dict):
        cats_list = result.get("cats") or result.get("data") or []

        if cats_list:
            configured_asset_id = _get_cat_asset_id()

            # ── DYNAMIC WALLET_ID ASSIGNMENT ─────────────────────────
            # Sage doesn't have wallet IDs — we assign them dynamically
            # based on the configured CAT_ASSET_ID, NOT from .env.
            #
            # The configured CAT (matching CAT_ASSET_ID) ALWAYS gets
            # CONFIGURED_CAT_WID (2). All other CATs get IDs starting
            # at 1000+. This eliminates collision bugs entirely.
            #
            # We then update cfg.CAT_WALLET_ID to match, so all modules
            # use the correct ID regardless of what .env says.
            # ─────────────────────────────────────────────────────────
            CONFIGURED_CAT_WID = SAGE_ACTIVE_CAT_WALLET_ID
            next_synthetic_id = 1000  # Other CATs — far away, no collision risk

            new_mapping = {}

            # Normalize configured asset_id for comparison
            # Sage may return asset_ids with/without 0x prefix and varying case
            configured_normalized = (
                (configured_asset_id or "").lower().replace("0x", "").strip()
            )
            found_configured = False

            for cat in cats_list:
                asset_id = cat.get("asset_id", "")
                if not asset_id:
                    continue

                name = cat.get("name") or cat.get("ticker") or f"CAT-{asset_id[:8]}"
                ticker = cat.get("ticker") or ""

                # Match by asset_id — the ONLY reliable identifier for Sage
                cat_normalized = asset_id.lower().replace("0x", "").strip()
                if configured_normalized and cat_normalized == configured_normalized:
                    wid = CONFIGURED_CAT_WID
                    found_configured = True
                else:
                    wid = next_synthetic_id
                    next_synthetic_id += 1

                new_mapping[wid] = asset_id

                display_name = f"{name} ({ticker})" if ticker else f"{name} (CAT)"
                wallets.append(
                    {
                        "id": wid,
                        "name": display_name,
                        "type": 6,
                        "data": asset_id,
                    }
                )

            # Update the global mapping
            _wallet_id_to_asset_id = new_mapping

            # ── CRITICAL: Update cfg.CAT_WALLET_ID dynamically ──────
            # This ensures ALL modules use the correct wallet_id for
            # the configured CAT, regardless of what .env says.
            # This is the proper fix: asset_id drives wallet_id, not
            # a static number in .env that can go stale or collide.
            try:
                from config import cfg as _cfg_instance

                if _cfg_instance and found_configured:
                    old_wid = getattr(_cfg_instance, "CAT_WALLET_ID", "?")
                    _cfg_instance.CAT_WALLET_ID = CONFIGURED_CAT_WID
                    if old_wid != CONFIGURED_CAT_WID:
                        _console(
                            f"  [Sage] CAT_WALLET_ID updated: {old_wid} -> "
                            f"{CONFIGURED_CAT_WID} (dynamic from asset_id match)"
                        )
            except Exception as e:
                _console(f"  [Sage] Could not update cfg.CAT_WALLET_ID: {e}")

            if not hasattr(get_wallets, "_discovery_logged"):
                get_wallets._discovery_logged = True
                _console(
                    f"  [Sage] Discovered {len(cats_list)} CAT(s) via get_cats RPC: "
                    f"{[c.get('ticker') or c.get('name') or c.get('asset_id', '')[:8] for c in cats_list]}"
                )
                # Log the full mapping for debugging wallet_id → asset_id issues
                for wid, aid in new_mapping.items():
                    tag = "TRADING" if wid == CONFIGURED_CAT_WID else "other"
                    _console(f"  [Sage]   wallet_id {wid} -> {aid[:20]}... ({tag})")
                if not found_configured and configured_asset_id:
                    _console(
                        f"  🚫 [Sage] CONFIGURED CAT NOT FOUND in wallet! "
                        f"Configured asset: {str(configured_asset_id)[:20]}... "
                        f"Sage has: {[c.get('asset_id', '')[:20] for c in cats_list]}"
                    )

            return {"success": True, "wallets": wallets}

    # Fallback: get_cats didn't work — use single CAT from .env config
    asset_id = _get_cat_asset_id()
    cat_wallet_id = SAGE_ACTIVE_CAT_WALLET_ID
    cat_name = os.getenv("CAT_NAME", "MZ")

    if asset_id:
        _wallet_id_to_asset_id = {cat_wallet_id: asset_id}
        wallets.append(
            {
                "id": cat_wallet_id,
                "name": f"{cat_name} (CAT)",
                "type": 6,
                "data": asset_id,
            }
        )

    return {"success": True, "wallets": wallets}


def get_next_address(
    wallet_id: int = None, new_address: bool = True, *, _identity_recheck=None
):
    """Get next receive address from Sage."""
    if wallet_id is None:
        wallet_id = WALLET_ID_XCH
    # Sage doesn't have a dedicated get_address endpoint.
    # The receive_address comes from get_sync_status.
    if _identity_recheck is not None:
        _identity_recheck("get_next_address")
    result = rpc("get_sync_status", {}, timeout=5)
    if _rpc_succeeded(result):
        address = result.get("receive_address", "")
        if address:
            return {"success": True, "address": address}
    error_detail = ""
    if isinstance(result, dict):
        error_detail = result.get("error", "")
    _console(f"  [Sage] get_next_address failed: {error_detail or 'no response'}")
    return {"success": False, "error": f"RPC failed: {error_detail or 'no response'}"}


def _get_active_address_prefix() -> Optional[str]:
    """Infer the active network prefix from the wallet's current receive address."""
    try:
        addr_result = get_next_address(new_address=False)
        if addr_result and addr_result.get("success"):
            address = str(addr_result.get("address", "")).strip()
            if address.startswith("txch1"):
                return "txch1"
            if address.startswith("xch1"):
                return "xch1"
    except Exception:
        pass
    return None


def _validate_address_for_active_network(
    address: str, *, context: str
) -> Optional[str]:
    """Validate address shape and, where possible, ensure it matches the active network."""
    if not address or not isinstance(address, str):
        _console(f"  [Sage] {context}: invalid address (empty or not string)")
        return None

    address = address.strip()
    if not address.startswith("xch1") and not address.startswith("txch1"):
        _console(
            f"  [Sage] {context}: address must start with xch1 or txch1, got: {address[:10]}..."
        )
        return None
    if len(address) < 60:
        _console(f"  [Sage] {context}: address too short ({len(address)} chars)")
        return None

    expected_prefix = _get_active_address_prefix()
    if expected_prefix and not address.startswith(expected_prefix):
        _console(
            f"  [Sage] {context}: address prefix does not match active wallet network "
            f"({expected_prefix}), got {address[:4]}...",
            flush=True,
        )
        return None

    return address


def sign_message_by_address(
    address: str, message: str, *, _identity_recheck=None
) -> dict:
    """Sign a message with the key associated with ``address`` via Sage RPC.

    Used by the Dexie liquidity-rewards claim flow: each claim signs the
    message ``"Claim dexie liquidity rewards for offer <id> (<ts>)"`` with
    the offer's maker address, proving wallet ownership without spending
    any coins.

    Returns ``{"success": True, "public_key": str, "signature": str}`` on
    success, or ``{"success": False, "error": str}`` on failure. Signing
    is blocked on watch-only wallets via ``_require_signing_capability``.
    """
    if not _require_signing_capability():
        return {"success": False, "error": "wallet_watch_only"}

    addr = _validate_address_for_active_network(
        address, context="sign_message_by_address"
    )
    if not addr:
        return {"success": False, "error": "invalid_address"}
    if not isinstance(message, str) or not message:
        return {"success": False, "error": "invalid_message"}

    if _identity_recheck is not None:
        _identity_recheck("sign_message_by_address")
    try:
        result = rpc(
            "sign_message_by_address",
            {
                "address": addr,
                "message": message,
            },
            timeout=15,
            _identity_recheck=_identity_recheck,
        )
    except mutation_gate.MutationBlocked:
        raise
    except Exception as e:
        return {"success": False, "error": f"rpc_exception: {e}"}

    if not _rpc_succeeded(result):
        err = (
            (result or {}).get("error", "rpc_failed")
            if isinstance(result, dict)
            else "rpc_failed"
        )
        # Sage's standalone RPC server (sage-rpc) does not register
        # sign_message_by_address — only the Tauri desktop app exposes it
        # via WalletConnect. Surface a specific error so the GUI can show
        # a useful message instead of a generic 404 / rpc_failed.
        err_str = str(err).lower()
        if "404" in err_str or "not found" in err_str or "unknown" in err_str:
            return {"success": False, "error": "signing_not_supported_by_sage_rpc"}
        return {"success": False, "error": str(err)}

    sig = result.get("signature") or ""
    pk = result.get("public_key") or ""
    if not sig or not pk:
        return {"success": False, "error": "missing_signature_or_public_key"}
    return {"success": True, "public_key": pk, "signature": sig}


def set_change_address(
    change_address: str, fingerprint: int = None, *, _identity_recheck=None
) -> dict:
    """Set Sage's persistent change address for the active fingerprint."""
    address = _validate_address_for_active_network(
        change_address, context="set_change_address"
    )
    if not address:
        return {"success": False, "error": "invalid_change_address"}

    if type(fingerprint) is not int or fingerprint <= 0:
        return {"success": False, "error": "invalid_fingerprint"}

    if _identity_recheck is not None:
        _identity_recheck("set_change_address")
    try:
        result = rpc(
            "set_change_address",
            {
                "fingerprint": fingerprint,
                "change_address": address,
            },
            timeout=10,
            _identity_recheck=_identity_recheck,
        )
        # Sage v0.12.10 documents this mutation as EmptyResponse, serialized
        # as exactly {}.  Retain the exact legacy success object as well, but
        # reject every other shape so an error-bearing response cannot pass.
        is_empty_response = type(result) is dict and not result
        is_legacy_success = (
            type(result) is dict
            and set(result) == {"success"}
            and result["success"] is True
        )
        if not (is_empty_response or is_legacy_success):
            return {"success": False, "error": "set_change_address_failed"}

        return {"success": True, "fingerprint": fingerprint, "address": address}
    except mutation_gate.MutationBlocked:
        raise
    except Exception:
        return {"success": False, "error": "set_change_address_failed"}


def send_transaction(
    wallet_id: int,
    amount_mojos: int,
    address: str,
    fee_mojos: int = 0,
    source_coin_ids: list = None,
    *,
    _identity_recheck=None,
):
    """Send XCH or CAT transaction via Sage.

    Args:
        wallet_id: Wallet ID (1 = XCH, others = CAT)
        amount_mojos: Amount to send in mojos
        address: Destination address
        fee_mojos: Transaction fee in mojos
        source_coin_ids: Optional list of specific coin IDs to spend from.
            CRITICAL for sequential sends — prevents Sage from consuming
            previously-created coins that we need to keep (e.g. tier pool coins).
            Coin IDs should be bare hex (no 0x prefix).
    """
    if not _require_signing_capability():
        return None

    address = _validate_address_for_active_network(address, context="send_transaction")
    if not address:
        return None

    if _is_cat_wallet(wallet_id):
        asset_id = _resolve_asset_id(wallet_id)
        payload = {
            "asset_id": asset_id,
            "address": str(address),
            "amount": str(int(amount_mojos)),
            "fee": str(int(fee_mojos)),
            "auto_submit": True,  # CRITICAL: without this, Sage plans but never sends
        }
        if source_coin_ids:
            # Strip 0x prefix and pass specific coins to spend
            payload["coin_ids"] = [cid.replace("0x", "") for cid in source_coin_ids]
        if _identity_recheck is not None:
            _identity_recheck("send_transaction:send_cat")
        return rpc("send_cat", payload, timeout=30, _identity_recheck=_identity_recheck)
    else:
        payload = {
            "address": str(address),
            "amount": str(int(amount_mojos)),
            "fee": str(int(fee_mojos)),
            "auto_submit": True,  # CRITICAL: without this, Sage plans but never sends
        }
        if source_coin_ids:
            payload["coin_ids"] = [cid.replace("0x", "") for cid in source_coin_ids]
        if _identity_recheck is not None:
            _identity_recheck("send_transaction:send_xch")
        return rpc("send_xch", payload, timeout=30, _identity_recheck=_identity_recheck)


def send_transaction_multi(
    payments: list, fee_mojos: int = 0, *, _identity_recheck=None
):
    """Send multiple payments — Sage uses multi_send."""
    if not _require_signing_capability():
        return None
    # Convert payments to Sage's bulk format
    sage_payments = []
    for p in payments:
        address = _validate_address_for_active_network(
            p.get("address", p.get("puzzle_hash", "")), context="send_transaction_multi"
        )
        if not address:
            return None
        sage_payments.append(
            {
                "address": address,
                "amount": str(p.get("amount", 0)),
            }
        )

    payload = {
        "payments": sage_payments,
        "fee": str(int(fee_mojos)),
        "auto_submit": True,  # CRITICAL: without this, Sage plans but never sends
    }
    if _identity_recheck is not None:
        _identity_recheck("send_transaction_multi:submit")
    return rpc("multi_send", payload, timeout=30, _identity_recheck=_identity_recheck)


def send_cat_multi(payments: list, fee_mojos: int = 0, *, _identity_recheck=None):
    """Send CAT to multiple addresses in ONE transaction via Sage's multi_send.

    Uses the SAME multi_send endpoint as XCH, but with asset_id added to each
    payment item. Confirmed working via test_bulk_cat.py (Test 3).
    Creates all output coins atomically — no sequential coin consumption risk.

    Args:
        payments: List of {"address": "xch1...", "amount": <mojos_int>}
        fee_mojos: Transaction fee in mojos
    """
    if not _require_signing_capability():
        return None

    asset_id = _get_cat_asset_id()
    if not asset_id:
        _console("  [Sage] CAT_ASSET_ID not configured — cannot multi send CAT")
        return None

    sage_payments = []
    for p in payments:
        address = _validate_address_for_active_network(
            p.get("address", p.get("puzzle_hash", "")), context="send_cat_multi"
        )
        if not address:
            return None
        sage_payments.append(
            {
                "address": address,
                "amount": str(p.get("amount", 0)),
                "asset_id": asset_id,  # Per-payment asset_id makes multi_send work for CATs
            }
        )

    payload = {
        "payments": sage_payments,
        "fee": str(int(fee_mojos)),
        "auto_submit": True,  # CRITICAL: without this, Sage plans but never sends
    }
    if _identity_recheck is not None:
        _identity_recheck("send_cat_multi")
    return rpc("multi_send", payload, timeout=30, _identity_recheck=_identity_recheck)


# ============================================================================
# OFFER MANAGEMENT
# ============================================================================


def create_offer(
    offer_dict: dict,
    validate_only: bool = False,
    max_time: int = None,
    _reuse_puzhash: bool = True,
    min_coin_amount: int = None,
    max_coin_amount: int = None,
    coin_ids: list = None,
    fee_mojos: int = 0,
    *,
    _identity_recheck=None,
):
    """Create an offer via Sage's make_offer endpoint.

    Sage's make_offer uses offered_assets / requested_assets arrays:
      {
        "offered_assets": [{"asset_id": null, "amount": "50000000000"}],
        "requested_assets": [{"asset_id": "b8edcc...", "amount": "1000"}],
        "fee": "0",
        "expires_at_second": 1709500000,  (optional)
        "auto_import": true
      }

    The offer_dict from our bot uses wallet_id keys with signed amounts:
      {1: -50000000000, 5: 1000}  (negative = offering, positive = requesting)
    We translate: wallet_id 1 → asset_id null (XCH), others → CAT asset_id.
    """
    # ── GUARDRAIL: watch-only wallets cannot create offers ──────
    if not _require_signing_capability():
        return {"success": False, "error": "Watch-only wallet cannot sign offers"}

    # ── GUARDRAIL: validate_only is not supported by Sage ──────
    # The parameter exists for Chia wallet compatibility but Sage's make_offer
    # always creates and submits. Reject explicitly rather than silently ignoring.
    if validate_only:
        _console(
            "  [Sage] create_offer: validate_only=True is not supported by Sage adapter"
        )
        return {
            "success": False,
            "error": "validate_only not supported by Sage — offers are always submitted",
        }

    offered_assets = []
    requested_assets = []

    # ── GUARDRAIL: request-only offers require a fee ──────
    # Sage requires a fee for request-only offers (no offered assets).
    # Block them early since we hardcode fee="0".
    has_offered = any(int(v) < 0 for v in offer_dict.values())
    if not has_offered:
        _console(
            "  [Sage] create_offer: request-only offers require a fee (currently hardcoded to 0)"
        )
        return {
            "success": False,
            "error": "Request-only offers require a fee — not supported",
        }

    # ── GUARDRAIL: Verify CAT asset_id matches configured token ──────
    # Prevents creating offers in the wrong CAT if the wallet_id → asset_id
    # mapping is stale or was incorrectly populated by get_wallets().
    # This is a hard safety check — the bot must NEVER trade the wrong token.
    configured_cat = _get_cat_asset_id()
    configured_cat_normalized = (configured_cat or "").lower().replace("0x", "").strip()

    for key, amount in offer_dict.items():
        key_int = int(key)
        amount_int = int(amount)

        # Determine asset_id: null for XCH, resolved from mapping for CATs
        if key_int == WALLET_ID_XCH:
            asset_id = None  # XCH has no asset_id in Sage
        else:
            asset_id = _resolve_asset_id(key_int)
            if not asset_id:
                _console(
                    f"❌ [Sage] No asset_id for wallet {key_int} — cannot create offer"
                )
                return {
                    "success": False,
                    "error": f"No asset_id for wallet {key_int} — cannot create offer",
                }

            # CRITICAL SAFETY CHECK: resolved asset_id MUST match configured CAT
            resolved_normalized = asset_id.lower().replace("0x", "").strip()
            if (
                configured_cat_normalized
                and resolved_normalized != configured_cat_normalized
            ):
                _console(
                    f"🚫 [Sage] SAFETY BLOCK: wallet_id {key_int} resolved to "
                    f"asset_id {asset_id[:16]}... but configured CAT is "
                    f"{configured_cat[:16]}... — REFUSING to create offer "
                    f"in wrong token!",
                    flush=True,
                )
                return {
                    "success": False,
                    "error": f"SAFETY BLOCK: wallet {key_int} resolves to wrong token asset_id",
                }

        if amount_int < 0:
            # Negative = we are offering this asset
            offered_assets.append(
                {
                    "asset_id": asset_id,
                    "amount": str(abs(amount_int)),
                }
            )
        elif amount_int > 0:
            # Positive = we are requesting this asset
            requested_assets.append(
                {
                    "asset_id": asset_id,
                    "amount": str(amount_int),
                }
            )

    payload = {
        "offered_assets": offered_assets,
        "requested_assets": requested_assets,
        "fee": str(int(fee_mojos)) if fee_mojos else "0",
        "auto_import": True,
    }

    # Only set expiry if max_time is a positive timestamp.
    # CRITICAL: Sage interprets expires_at_second=0 as "expired at Unix epoch 0"
    # (January 1 1970), NOT "no expiry". The Chia official wallet treats max_time=0
    # as "no expiry", but Sage is literal. So we must omit the field entirely
    # when the intent is "never expires".
    if max_time is not None and int(max_time) > 0:
        payload["expires_at_second"] = int(max_time)

    # Pass specific coin IDs if provided (requires Sage PR #761 / coin_ids feature)
    # IMPORTANT: Strip 0x prefix — Sage expects bare hex (like split/combine endpoints)
    if coin_ids:
        bare_ids = [cid.replace("0x", "") for cid in coin_ids]
        payload["coin_ids"] = bare_ids
        if WALLET_DEBUG:
            _console(f"  [Sage] Using specific coin_ids: {bare_ids}")

    if WALLET_DEBUG:
        _console(
            f"  [Sage] make_offer payload: offered={offered_assets}, requested={requested_assets}"
        )

    if _identity_recheck is not None:
        _identity_recheck("create_offer")
    result = rpc("make_offer", payload, timeout=15, _identity_recheck=_identity_recheck)

    if result and isinstance(result, dict):
        # ALWAYS log response keys so we can debug format issues
        # (This was the cause of the "offers created but not tracked" bug)
        result_keys = list(result.keys())
        _console(f"  [Sage] make_offer response keys: {result_keys}", flush=True)

        # Normalize response to match Chia format expected by offer_manager.
        # Chia returns: {"success": true, "offer": "offer1...", "trade_record": {"trade_id": "..."}}
        # Sage returns: varies by version — try multiple possible key names.
        # We need to ensure both "trade_id" and "trade_record" exist for compatibility.

        # --- Extract offer_id: try multiple possible key names ---
        offer_id = (
            result.get("offer_id")
            or result.get("id")
            or result.get("trade_id")
            or result.get("offerId")
            or ""
        )

        # If still empty, check nested structures
        if not offer_id:
            # Check trade_record.trade_id (Chia format)
            tr = result.get("trade_record")
            if isinstance(tr, dict):
                offer_id = tr.get("trade_id") or tr.get("offer_id") or ""
            # Check offer object if it's a dict (some Sage versions nest it)
            offer_obj = result.get("offer")
            if isinstance(offer_obj, dict):
                offer_id = offer_obj.get("id") or offer_obj.get("offer_id") or ""

        if offer_id:
            result["trade_id"] = offer_id
            result["trade_record"] = result.get("trade_record", {})
            if not isinstance(result["trade_record"], dict):
                result["trade_record"] = {}
            result["trade_record"]["trade_id"] = offer_id
            _console(f"  [Sage] ✅ trade_id extracted: {offer_id[:16]}...", flush=True)
        else:
            # CRITICAL: offer was created but we can't track it!
            _console(
                "  ⚠️  [Sage] make_offer succeeded but NO offer_id found!", flush=True
            )
            _console(
                f"  ⚠️  [Sage] Response (first 500 chars): {str(result)[:500]}",
                flush=True,
            )

        # Ensure success flag is set — but only if no error field is present.
        # A response like {"offer": "...", "error": "wallet locked"} should NOT
        # be normalized to success=True.
        has_error = bool(result.get("error"))
        if not has_error:
            if "offer" in result and "success" not in result:
                result["success"] = True
            # Also set success if we have an offer_id (offer was clearly created)
            if offer_id and "success" not in result:
                result["success"] = True

        return result

    # Log if we got None/empty back
    _console(f"  ❌ [Sage] make_offer returned: {result}", flush=True)
    if result is None:
        return {
            "success": False,
            "error": "make_offer RPC returned None (network or Sage error)",
        }
    return result


def _single_cancel_fee_is_plausible(result: Any, floor: int, rate: int) -> bool:
    """Bound the fee Sage chose by twice CATalyst's own cost estimate."""
    try:
        summary = result["summary"]
        ceiling = (
            2
            * rate
            * sage_cancel_contract.estimated_cancel_cost(len(summary["inputs"]))
        )
        return floor <= _exact_summary_mojos(summary["fee"]) <= max(floor, ceiling)
    except (KeyError, TypeError, ValueError):
        return False


def cancel_offer(
    trade_id: str,
    secure: bool = True,
    timeout: int = 60,
    fee_mojos: Optional[int] = None,
    *,
    fee_coin_id: Optional[str] = None,
    fee_per_cost: Optional[int] = None,
    _identity_recheck=None,
):
    """Cancel an offer via Sage.

    Sage's cancel_offer takes offer_id and optional fee.
    The 'secure' flag maps to whether we pay a fee for on-chain cancel.

    ``fee_coin_id`` (spent first for the fee) and ``fee_per_cost`` (mojos per
    cost; Sage raises ``fee`` until it covers the real cost) need Sage 0.14;
    0.13 ignores both and picks the fee coin itself. If Sage refuses them, or
    picks an implausible fee, the cancel is rebuilt without them.
    The make_offer coin_ids parameter selects the offered tier coin; it is not
    a dedicated transaction-fee coin.

    Returns dict with 'success' key, or error dict on failure.
    """
    if not _require_signing_capability():
        return cancellation_result(
            CANCEL_FAILED,
            method="single_rpc",
            raw_response={"success": False, "error_code": "REJECTED"},
            error="REJECTED",
        )

    resolved_fee = (
        0
        if not secure
        else (
            max(0, int(fee_mojos))
            if fee_mojos is not None
            else get_effective_transaction_fee_mojos()
        )
    )

    payload = {
        "offer_id": trade_id,  # Sage uses offer_id, not trade_id
        "fee": str(int(resolved_fee)),  # REQUIRED — Sage 422s without fee field
        # Sage's auto-submit response has no transaction id.  Build first so
        # CATalyst can sign, submit, and retain the signed bundle's exact id.
        "auto_submit": False,
    }

    # Use _sage_post directly so we can see the actual HTTP status + body
    # on failure (rpc() swallows the error details)
    if _identity_recheck is not None:
        _identity_recheck("cancel_offer")
    fee_options: Dict[str, Any] = {}
    if resolved_fee > 0:
        if fee_coin_id:
            fee_options["coin_ids"] = [_canonical_hex(fee_coin_id)]
        if fee_per_cost:
            fee_options["fee_per_cost"] = int(fee_per_cost)

    def _build(request):
        return _sage_post(
            "cancel_offer",
            request,
            timeout=timeout,
            retry_transport_error=False,
            _identity_recheck=_identity_recheck,
        )

    try:
        result = None
        if fee_options:
            # Nothing is signed or submitted yet, so rebuilding is free.
            try:
                result = _build({**payload, **fee_options})
            except (SageHTTPError, SageOperationalError):
                result = None
            if not _single_cancel_fee_is_plausible(
                result, resolved_fee, int(fee_per_cost or 1)
            ):
                from super_log import slog

                slog(
                    "WALLET",
                    "Cost-priced cancel not usable; using the plain fee",
                    {"offer_id": payload["offer_id"], "fee_mojos": resolved_fee},
                    level="warn",
                )
                result = None
        if result is None:
            result = _build(payload)
        result = _submit_coin_spends_if_needed(
            result,
            "cancel_offer",
            _identity_recheck=_identity_recheck,
            _track_pending_identity=True,
        )

        normalized = normalize_cancel_response(result, method="single_rpc")
        if normalized.get("outcome") in {
            CANCEL_SUBMITTED_UNCONFIRMED,
            CANCEL_UNKNOWN,
        }:
            expires_at = cancel_transaction_expires_at(result)
            if expires_at is not None:
                # Not part of the canonical result: OfferManager strips it
                # and journals it as the cancel's transaction_expires_at.
                normalized["_catalyst_transaction_expires_at"] = expires_at
        return normalized

    except mutation_gate.MutationBlocked:
        raise
    except SageHTTPError as exc:
        return normalize_cancel_response(
            {"error_code": exc.error_code, "http_status": exc.status},
            method="single_rpc",
            error=exc.error_code,
            http_status=exc.status,
        )
    except SageOperationalError as exc:
        return normalize_cancel_response(
            {"success": False, "error_code": exc.error_code},
            method="single_rpc",
            error=exc.error_code,
            http_status=exc.status,
        )
    except (SageAlreadyIncluding, SageMempoolConflict) as exc:
        return normalize_cancel_response(
            {"error_code": exc.error_code},
            method="single_rpc",
            error=exc.error_code,
        )
    except (SageConnectionError, ConnectionError) as exc:
        return normalize_cancel_response(
            None,
            method="single_rpc",
            error=getattr(exc, "error_code", "SAGE_CONNECTION_ERROR"),
        )
    except Exception:
        return normalize_cancel_response(
            None,
            method="single_rpc",
            error="CANCEL_ERROR_UNCLASSIFIED",
        )


def is_offer_time_expired(offer: dict) -> bool:
    """Check if an offer has expired based on its max_time field.

    This is pure logic — no RPC needed. Works the same for both
    Chia and Sage since it operates on the offer dict.
    """
    # Check Chia-style valid_times
    valid_times = offer.get("valid_times") or {}
    max_time = valid_times.get("max_time", 0)

    # Also check Sage-style top-level max_time
    if not max_time:
        max_time = offer.get("max_time", 0)

    if max_time and max_time > 0:
        return int(time.time()) > max_time
    return False


def get_offer_expiry_info(offer: dict) -> dict:
    """Get expiry timing info for an offer.

    Pure logic — same as Chia wallet version.
    """
    valid_times = offer.get("valid_times") or {}
    max_time = valid_times.get("max_time", 0)

    # Also check Sage-style
    if not max_time:
        max_time = offer.get("max_time", 0)

    now = int(time.time())

    if not max_time or max_time <= 0:
        return {"max_time": 0, "expired": False, "seconds_remaining": float("inf")}

    return {
        "max_time": max_time,
        "expired": now > max_time,
        "seconds_remaining": max_time - now,
    }


def cleanup_expired_offers(log_fn=None, *, _identity_recheck=None) -> int:
    """Report expired offers without issuing an unjournaled cancellation.

    OfferManager owns the durable per-offer cancellation journal. Adapter-level
    cleanup cannot manufacture that authority, so it remains read-only.
    """

    offers = get_all_offers(include_completed=False, start=0, end=200)
    expired_count = sum(
        1
        for offer in offers or []
        if type(offer) is dict and is_offer_time_expired(offer)
    )
    if expired_count and log_fn:
        log_fn(
            "warning",
            f"Expired offer cleanup deferred {expired_count} offer(s) "
            "to the durable cancellation coordinator",
        )
    return 0


def get_all_offers(include_completed: bool = True, start: int = 0, end: int = 50):
    """Get all offers from Sage.

    Sage uses 'get_offers' endpoint (not 'get_all_offers').
    Response format may differ — we normalize to Chia's format.
    """
    payload = {
        "include_completed": include_completed,
        "start": start,
        "end": end,
    }
    res = rpc("get_offers", payload, timeout=8)

    # IMPORTANT: Sage RPC wrappers may return a structured error dict on timeout/
    # transport failure. That must not be interpreted as "zero open offers",
    # or the bot can falsely conclude the entire book vanished and start
    # rebuilding on top of still-live offers.
    get_all_offers._last_error = ""
    if not res:
        get_all_offers._last_error = "get_offers returned None/empty"
        _console("  [Sage] get_offers returned None/empty!")
        return None
    if not isinstance(res, dict):
        get_all_offers._last_error = "get_offers response is not an object"
        return None
    if res.get("success") is False:
        get_all_offers._last_error = str(res.get("error") or "wallet get_offers failed")
        _console(f"  ⚠️  [Sage] get_offers failed: {get_all_offers._last_error}")
        return None

    # Handle Sage's response format
    # Sage may return {"offers": [...]} or {"trades": [...]}
    offer_keys = ("offers", "trades", "trade_records")
    present_keys = [key for key in offer_keys if key in res]
    if len(present_keys) != 1:
        get_all_offers._last_error = "get_offers collection is missing or ambiguous"
        return None
    offers_list = res[present_keys[0]]
    if not isinstance(offers_list, list) or any(
        not isinstance(offer, dict) for offer in offers_list
    ):
        get_all_offers._last_error = "get_offers collection is malformed"
        return None

    # Log format details on first call AND on first call that has offers
    # (first call may return 0 offers before any are created)
    _call_count = getattr(get_all_offers, "_call_count", 0) + 1
    get_all_offers._call_count = _call_count
    _should_log = not hasattr(get_all_offers, "_format_logged") or (
        not hasattr(get_all_offers, "_offers_logged") and len(offers_list) > 0
    )
    if _should_log:
        get_all_offers._format_logged = True
        if len(offers_list) > 0:
            get_all_offers._offers_logged = True
        _console(
            f"  [Sage] get_offers response keys: {list(res.keys())} "
            f"(call #{_call_count}, include_completed={include_completed})"
        )
        _console(f"  [Sage] get_offers found {len(offers_list)} raw offers")
        if offers_list and isinstance(offers_list[0], dict):
            first = offers_list[0]
            _console(f"  [Sage] First offer keys: {list(first.keys())}")
            _console(
                f"  [Sage] First offer status: {repr(first.get('status'))}, "
                f"trade_id/offer_id: {(first.get('trade_id') or first.get('offer_id', '?'))[:16]}..."
            )
            # Log status distribution across all offers
            status_counts = {}
            for o in offers_list[:200]:
                s = repr(o.get("status", "MISSING"))
                status_counts[s] = status_counts.get(s, 0) + 1
            _console(f"  [Sage] Status distribution: {status_counts}")
            raw_summary = first.get("summary")
            if raw_summary and isinstance(raw_summary, dict):
                _console(
                    f"  [Sage] First offer summary keys: {list(raw_summary.keys())}"
                )
                import json

                _console(
                    f"  [Sage] First offer summary: {json.dumps(raw_summary, default=str)[:300]}"
                )
            else:
                _console(f"  [Sage] First offer summary: {raw_summary}")

    # Normalize each offer to ensure Chia-compatible fields exist
    normalized = []
    for offer in offers_list:
        if not isinstance(offer, dict):
            continue

        # --- Sage → Chia field mapping ---

        # 1. offer_id → trade_id (Sage uses offer_id, Chia uses trade_id)
        if "trade_id" not in offer and "offer_id" in offer:
            offer["trade_id"] = offer["offer_id"]

        # 2. Ensure valid_times exists (Sage may use different key)
        # Sage uses "expires_at_second" instead of Chia's "max_time"
        if "valid_times" not in offer:
            max_t = offer.get("expires_at_second", 0) or offer.get("max_time", 0) or 0
            if max_t and int(max_t) > 0:
                offer["valid_times"] = {"max_time": int(max_t)}
            else:
                offer["valid_times"] = {}

        # 3. Normalize summary: Sage uses maker/taker arrays with nested
        #    asset objects; Chia uses offered/requested dicts keyed by
        #    "xch" or asset_id with integer amounts.
        summary = offer.get("summary")
        if summary and isinstance(summary, dict):
            if "maker" in summary or "taker" in summary:
                offer["summary"] = _normalize_sage_summary(summary)
            elif "offered" not in summary and "requested" not in summary:
                offer["summary"] = _build_offer_summary(offer)
        elif not summary:
            offer["summary"] = _build_offer_summary(offer)

        normalized.append(offer)

    # Log first normalized offer's summary once to verify conversion worked
    if not hasattr(get_all_offers, "_norm_logged"):
        get_all_offers._norm_logged = True
        if normalized and isinstance(normalized[0], dict):
            ns = normalized[0].get("summary", {})
            _console(
                f"  [Sage] After normalization — first offer summary: "
                f"offered={list(ns.get('offered', {}).keys())} "
                f"requested={list(ns.get('requested', {}).keys())}"
            )

    # CLIENT-SIDE SAFETY FILTER: Sage may ignore include_completed=False
    # and return all offers (expired, cancelled, etc.) regardless.
    # If that happens and the count keeps growing, open offers could get
    # pushed out of the end=500 window — the exact truncation bug from V1.
    # Fix: filter completed offers ourselves when include_completed=False.
    #
    # IMPORTANT: PENDING_CANCEL (int 2) is included here because it is
    # STILL fillable — the cancel TX is in the mempool but a counterparty
    # can still take the offer until that TX confirms on-chain. The
    # cancel_offers_batch success check uses _is_still_fillable() to
    # count remaining take-able offers; if we stripped PENDING_CANCEL
    # upstream, that counter would fire "open_remaining == 0" prematurely
    # and declare a batch cancel successful while fills could still land,
    # letting adverse fills stack into a fast move.
    if not include_completed:
        before_count = len(normalized)
        TERMINAL_STATUS_INTS = {3, 4, 5}
        TERMINAL_STATUS_STRINGS = {
            "CANCELLED",
            "CANCELED",
            "CONFIRMED",
            "COMPLETED",
            "SUCCESS",
            "TAKEN",
            "FILLED",
            "FAILED",
            "EXPIRED",
        }
        filtered = []
        for offer in normalized:
            status_val = offer.get("status")
            if status_val is None:
                filtered.append(offer)  # keep unknowns for classification to handle
                continue
            if type(status_val) is int and status_val in TERMINAL_STATUS_INTS:
                continue
            if (
                type(status_val) is str
                and status_val.strip().upper() in TERMINAL_STATUS_STRINGS
            ):
                continue
            filtered.append(offer)

        if before_count != len(filtered):
            if not hasattr(get_all_offers, "_filter_logged"):
                get_all_offers._filter_logged = True
                _console(
                    f"  [Sage] Client-side filter: {before_count} raw → "
                    f"{len(filtered)} fillable (Sage ignored include_completed=False)"
                )
        normalized = filtered

        seen_ids = set()
        for offer in normalized:
            wire_ids = [
                _normalize_offer_lock_id(offer[key])
                for key in ("trade_id", "offer_id")
                if key in offer
            ]
            if (
                not wire_ids
                or any(
                    offer_id is None or re.fullmatch(r"[0-9a-f]{64}", offer_id) is None
                    for offer_id in wire_ids
                )
                or len(set(wire_ids)) != 1
                or wire_ids[0] in seen_ids
            ):
                get_all_offers._last_error = "get_offers open offer IDs are missing, malformed, conflicting or duplicated"
                return None
            seen_ids.add(wire_ids[0])

    return normalized


def get_authoritative_offer_history(
    include_completed: bool = True, start: int = 0, end: int = 50
):
    """Return Sage's unfiltered local offer table with explicit end authority.

    Sage's ``GetOffers`` request has no pagination fields and its implementation
    reads ``wallet.db.offers(None)``. The compatibility parameters are retained
    for the common wallet facade, but the returned list is the complete local
    table rather than one requested page.
    """

    offers = get_all_offers(
        include_completed=include_completed,
        start=start,
        end=end,
    )
    if type(offers) is not list:
        return {
            "success": False,
            "offers": [],
            "total": 0,
            "end_of_history": False,
        }
    if any(type(offer) is not dict for offer in offers):
        return {
            "success": False,
            "offers": [],
            "total": 0,
            "end_of_history": False,
        }
    bounded_offers = [
        {
            key: value
            for key, value in offer.items()
            if key not in {"offer", "offer_bech32"}
        }
        for offer in offers
    ]
    return {
        "success": True,
        "offers": bounded_offers,
        "total": len(bounded_offers),
        "end_of_history": True,
    }


def _require_exact_offer_ids(offer_ids: tuple[str, ...]) -> None:
    valid = (
        type(offer_ids) is tuple
        and 0 < len(offer_ids) <= 256
        and len(set(offer_ids)) == len(offer_ids)
        and all(
            type(offer_id) is str
            and len(offer_id) == 64
            and all(char in "0123456789abcdef" for char in offer_id)
            for offer_id in offer_ids
        )
    )
    if not valid:
        raise ValueError("exact offer IDs must be distinct bounded hex IDs")


def get_authoritative_offers_by_ids(offer_ids: tuple[str, ...]) -> dict:
    """Read one exact Sage DB row per requested offer, without listing history.

    Sage's ``get_offers`` ignores pagination and grows with the wallet's
    lifetime. Its native ``get_offer`` endpoint instead indexes one offer ID.
    A missing, mismatched, or malformed row invalidates the whole set; callers
    cannot mistake a partial cohort for complete cancellation evidence.
    """

    _require_exact_offer_ids(offer_ids)

    records = []
    for offer_id in offer_ids:
        try:
            result = rpc("get_offer", {"offer_id": offer_id}, timeout=10)
            if (
                type(result) is not dict
                or (
                    result.get("success") is not None
                    and result.get("success") is not True
                )
                or type(result.get("offer")) is not dict
            ):
                raise ValueError("exact offer read failed")
            row = result["offer"]
            if (
                len(row) > 128
                or row.get("offer_id") != offer_id
                or row.get("trade_id", offer_id) != offer_id
                or type(row.get("status")) not in (str, int)
                or type(row.get("summary")) is not dict
            ):
                raise ValueError("exact offer identity or shape mismatch")
            bounded_row = {
                key: value
                for key, value in row.items()
                if key not in {"offer", "offer_bech32"}
            }
            bounded_row["trade_id"] = offer_id
            summary = bounded_row["summary"]
            if "maker" in summary or "taker" in summary:
                bounded_row["summary"] = _normalize_sage_summary(summary)
            records.append(bounded_row)
        except Exception:
            return {
                "complete": False,
                "requested_ids": list(offer_ids),
                "offers": [],
                "read_error": "exact_offer_read_incomplete",
            }

    return {
        "complete": True,
        "requested_ids": list(offer_ids),
        "offers": records,
        "read_error": None,
    }


def get_authoritative_offer_absence_by_ids(offer_ids: tuple[str, ...]) -> dict:
    """Prove exact Sage DB absence only from its offer-specific 404 response.

    A generic 404 can mean the RPC route is unavailable. The transport emits
    ``SAGE_OFFER_NOT_FOUND`` only for the native MissingOffer text containing
    the exact requested ID; every other response leaves this proof incomplete.
    """

    _require_exact_offer_ids(offer_ids)
    absent: list[str] = []
    for offer_id in offer_ids:
        try:
            result = rpc("get_offer", {"offer_id": offer_id}, timeout=10)
        except Exception:
            result = None
        if not (
            type(result) is dict
            and result.get("success") is False
            and result.get("error_code") == "SAGE_OFFER_NOT_FOUND"
            and result.get("endpoint") == "get_offer"
            and result.get("http_status") == 404
        ):
            return {
                "complete": False,
                "requested_ids": list(offer_ids),
                "absent_offer_ids": [],
                "read_error": "exact_offer_absence_incomplete",
            }
        absent.append(offer_id)
    return {
        "complete": True,
        "requested_ids": list(offer_ids),
        "absent_offer_ids": absent,
        "read_error": None,
    }


def _normalize_sage_summary(sage_summary: dict) -> dict:
    """Convert Sage's maker/taker summary format to Chia's offered/requested.

    Sage format:
        {"maker": [{"asset": {"asset_id": "abc..." or null}, "amount": 1000}],
         "taker": [{"asset": {"asset_id": null}, "amount": 500}],
         "fee": 0}

    Chia format:
        {"offered": {"xch": 500, "abc...": 1000},
         "requested": {"xch": 500, "abc...": 1000}}

    In Sage: maker = what we're offering, taker = what we want back.
    """
    offered = {}
    requested = {}

    for item in sage_summary.get("maker", []):
        asset_info = item.get("asset", {})
        asset_id = asset_info.get("asset_id")
        amount = item.get("amount", 0)
        key = "xch" if asset_id is None else asset_id
        offered[key] = amount

    for item in sage_summary.get("taker", []):
        asset_info = item.get("asset", {})
        asset_id = asset_info.get("asset_id")
        amount = item.get("amount", 0)
        key = "xch" if asset_id is None else asset_id
        requested[key] = amount

    return {"offered": offered, "requested": requested}


def _build_offer_summary(offer: dict) -> dict:
    """Build a Chia-compatible offer summary from Sage's offer format.

    Sage may structure offer data differently. This function creates
    the expected {"offered": {"xch": amount, asset_id: amount}, ...}
    format that classify_offers_from_list() expects.
    """
    summary = {"offered": {}, "requested": {}}

    # Try to extract from Sage's format — try multiple possible field names
    offered = (
        offer.get("offered_assets")
        or offer.get("offered")
        or offer.get("offer_assets")
        or offer.get("offering")
        or {}
    )
    requested = (
        offer.get("requested_assets")
        or offer.get("requested")
        or offer.get("request_assets")
        or offer.get("requesting")
        or {}
    )

    # If Sage uses a nested "summary" or "offer" structure, try that too
    if not offered and not requested:
        inner = offer.get("offer") or offer.get("trade") or {}
        if isinstance(inner, dict):
            offered = inner.get("offered") or inner.get("offered_assets") or {}
            requested = inner.get("requested") or inner.get("requested_assets") or {}

    # Log first unknown format for debugging
    if not offered and not requested and WALLET_DEBUG:
        _console(
            f"   ⚠️  [Sage] Could not parse offer summary. Keys: {list(offer.keys())}"
        )

    # Normalize keys to lowercase. Sage may use full asset IDs as keys,
    # while Chia's classify_offers_from_list expects lowercase "xch".
    for key, value in offered.items():
        amount = int(value) if isinstance(value, str) else value
        normalized_key = key.lower() if len(key) < 10 else key  # Keep asset_ids as-is
        summary["offered"][normalized_key] = amount

    for key, value in requested.items():
        amount = int(value) if isinstance(value, str) else value
        normalized_key = key.lower() if len(key) < 10 else key
        summary["requested"][normalized_key] = amount

    return summary


def get_offer_bech32(trade_id: str) -> str:
    """Get the bech32 offer string for a specific trade_id.

    Sage's get_offer endpoint should return the full offer data.
    """
    # Sage uses offer_id, not trade_id
    res = rpc("get_offer", {"offer_id": trade_id, "file_contents": True}, timeout=10)

    if not res:
        return None

    # Check standard locations for the offer string
    offer_str = res.get("offer")
    if offer_str and isinstance(offer_str, str) and offer_str.startswith("offer1"):
        return offer_str

    trade_record = res.get("trade_record") or {}
    offer_str = trade_record.get("offer")
    if offer_str and isinstance(offer_str, str) and offer_str.startswith("offer1"):
        return offer_str

    return None


def _is_still_fillable(status_val, offer_record=None) -> bool:
    """Return True if the offer can still be taken by a counterparty.

    Narrower than _is_open_status: a PENDING_CANCEL offer has its cancel
    TX in the mempool but the chain hasn't confirmed yet, so it IS still
    fillable until the cancel lands. Use this variant when deciding
    whether a cancel batch has actually removed the offer from the
    take-able book (cancel_offers_batch success detection).
    """
    if offer_record and is_offer_time_expired(offer_record):
        return False
    if status_val is None:
        return False
    if isinstance(status_val, int):
        # 0=PENDING_ACCEPT, 1=PENDING_CONFIRM, 2=PENDING_CANCEL all
        # remain fillable — the offer is still on chain/mempool until
        # the cancel TX confirms.
        return status_val <= 2
    status = str(status_val).upper()
    FILLABLE = {
        "PENDING_ACCEPT",
        "PENDING_CONFIRM",
        "PENDING",
        "PENDING_CANCEL",
        "IN_PROGRESS",
        "OPEN",
        "ACTIVE",
    }
    return status in FILLABLE


def wallet_status_is_open(status_val) -> bool:
    """True when the wallet's own status says open, ignoring local expiry.

    ``_is_open_status`` with an offer record also closes an offer once its
    expiry time passes. The expiry refresh needs the wallet's view alone, to
    find offers the wallet still holds open after they expired.
    """
    return _is_open_status(status_val)


def _is_open_status(status_val, offer_record=None, *, strict_unknown=False) -> bool:
    """Determine if an offer status represents an open/active offer.

    Chia TradeStatus integer enum:
        0 = PENDING_ACCEPT  (open)
        1 = PENDING_CONFIRM (open)
        2 = PENDING_CANCEL  (transitioning — treat as closed)
        3 = CANCELLED       (closed)
        4 = CONFIRMED       (closed)
        5 = FAILED          (closed)
    """
    if offer_record and is_offer_time_expired(offer_record):
        return False

    if status_val is None:
        if strict_unknown:
            raise ValueError("unknown offer status")
        return False
    if type(status_val) is int:
        # Only 0 (PENDING_ACCEPT) and 1 (PENDING_CONFIRM) are truly open
        if status_val in (0, 1):
            return True
        if status_val in (2, 3, 4, 5):
            return False
        if strict_unknown:
            raise ValueError("unknown offer status")
        return False

    status = str(status_val).upper()
    OPEN_STATUSES = {
        "PENDING_ACCEPT",
        "PENDING_CONFIRM",
        "PENDING",
        "IN_PROGRESS",
        "OPEN",
        "ACTIVE",
    }
    CLOSED_STATUSES = {
        "PENDING_CANCEL",
        "CANCELLED",
        "CANCELED",
        "CONFIRMED",
        "FAILED",
        "EXPIRED",
        "COMPLETED",
        "SUCCESS",
        "TAKEN",
        "FILLED",
    }

    if status in CLOSED_STATUSES:
        return False
    if status in OPEN_STATUSES:
        return True

    if strict_unknown:
        raise ValueError("unknown offer status")

    # Unknown status — log it once so we can add it to the right set
    if not hasattr(_is_open_status, "_unknown_logged"):
        _is_open_status._unknown_logged = set()
    if status not in _is_open_status._unknown_logged:
        _is_open_status._unknown_logged.add(status)
        _console(
            f"  ⚠️  [Sage] Unknown offer status: {repr(status_val)} "
            f"(uppercased: {status}) — treating as CLOSED. "
            f"Add to OPEN_STATUSES or CLOSED_STATUSES in _is_open_status().",
            flush=True,
        )
    return False


def _normalize_offer_lock_id(offer_id: Any) -> Optional[str]:
    """Return the canonical form used when comparing Sage offer lock ids."""
    if type(offer_id) is not str:
        return None
    normalized = offer_id.strip().lower()
    if normalized.startswith("0x"):
        normalized = normalized[2:]
    return normalized or None


def classify_offers_from_list(offers_list: list, asset_id_mz: str):
    """Classify offers from a pre-fetched list.

    Same logic as Chia version — operates on normalized offer dicts.
    """
    open_buy = []
    open_sell = []
    closed_offers = []

    _first_classify = not hasattr(classify_offers_from_list, "_logged")
    if _first_classify:
        classify_offers_from_list._logged = True
        _console(
            f"  [classify] Starting classification of {len(offers_list)} offers for asset {asset_id_mz[:12]}...",
            flush=True,
        )
    skipped_status = 0
    skipped_pair = 0
    for i, tr in enumerate(offers_list):
        if not isinstance(tr, dict):
            continue

        status_val = tr.get("status")
        summary = tr.get("summary") or {}
        offered = summary.get("offered") or {}
        requested = summary.get("requested") or {}

        is_buy = "xch" in offered and asset_id_mz in requested
        is_sell = asset_id_mz in offered and "xch" in requested
        is_open = _is_open_status(
            status_val,
            offer_record=tr,
            strict_unknown=is_buy or is_sell or not offered or not requested,
        )
        if not is_open and (
            (type(status_val) is int and status_val == 2)
            or (
                type(status_val) is str
                and status_val.strip().upper() == "PENDING_CANCEL"
            )
        ):
            # Sage keeps this state fillable until the cancellation confirms.
            is_open = _is_still_fillable(status_val, offer_record=tr)
        if is_open and not (is_buy or is_sell) and (not offered or not requested):
            raise ValueError("unclassifiable open offer")

        # Debug: log first few offers on first call only
        if _first_classify and i < 3:
            _console(
                f"  [classify] offer #{i}: status={status_val} is_open={is_open} "
                f"offered_keys={list(offered.keys())[:3]} requested_keys={list(requested.keys())[:3]} "
                f"is_buy={is_buy} is_sell={is_sell}",
                flush=True,
            )

        if is_open:
            if is_buy:
                open_buy.append(tr)
            elif is_sell:
                open_sell.append(tr)
            else:
                skipped_pair += 1
        else:
            if is_buy or is_sell:
                closed_offers.append(tr)
            else:
                skipped_status += 1

    if _first_classify:
        _console(
            f"  [classify] Result: {len(open_buy)} buys, {len(open_sell)} sells, "
            f"{len(closed_offers)} closed, {skipped_status} wrong status, {skipped_pair} wrong pair",
            flush=True,
        )
    return open_buy, open_sell, closed_offers


def classify_open_offers_for_pair(asset_id_mz: str):
    """LEGACY: Keep for backwards compatibility."""
    offers_list = get_all_offers(include_completed=True)
    if offers_list is None:
        _console("⚠️  [Sage] Could not fetch offers from Sage RPC.")
        return [], []

    open_buy, open_sell, _ = classify_offers_from_list(offers_list, asset_id_mz)
    return open_buy, open_sell


def _validate_cancel_unsigned_component(result, expected_fee, expected_root_ids=None):
    """Bind cancellation summaries to executable effects before any signing."""

    refusal = {
        "success": False,
        "error_code": "REJECTED",
        "reason": "SAGE_BULK_CANCEL_UNSIGNED_UNSAFE",
    }
    if type(result) is not dict or not result.get("coin_spends"):
        return result
    summary = result.get("summary")
    inputs = summary.get("inputs") if type(summary) is dict else None
    try:
        if type(inputs) is not list or not inputs:
            raise ValueError("missing inputs")
        if _exact_summary_mojos(summary.get("fee")) != expected_fee:
            raise ValueError("fee mismatch")
        input_ids = set()
        output_ids = set()
        input_total = 0
        output_total = 0
        for item in inputs:
            if type(item) is not dict or type(item.get("outputs")) is not list:
                raise ValueError("malformed input")
            coin_id = _canonical_hex(item.get("coin_id"))
            if not re.fullmatch(r"[0-9a-f]{64}", coin_id) or coin_id in input_ids:
                raise ValueError("duplicate or malformed input")
            input_ids.add(coin_id)
            input_total += _exact_summary_mojos(item.get("amount"))
            for output in item["outputs"]:
                if type(output) is not dict:
                    raise ValueError("malformed output")
                output_id = _canonical_hex(output.get("coin_id"))
                if (
                    not re.fullmatch(r"[0-9a-f]{64}", output_id)
                    or output_id in output_ids
                ):
                    raise ValueError("duplicate or malformed output")
                if output.get("receiving") is not True or output.get("burning") is True:
                    raise ValueError("non-receiving output")
                output_ids.add(output_id)
                output_total += _exact_summary_mojos(output.get("amount"))
        if input_total - output_total != expected_fee:
            raise ValueError("value mismatch")

        root_ids = input_ids - output_ids
        if expected_root_ids is not None and root_ids != set(expected_root_ids):
            raise ValueError("root mismatch")

        from chia_rs import Coin

        spend_ids = []
        for raw_spend in result["coin_spends"]:
            if type(raw_spend) is not dict or type(raw_spend.get("coin")) is not dict:
                raise ValueError("malformed coin spend")
            raw_coin = dict(raw_spend["coin"])
            for field in ("parent_coin_info", "puzzle_hash"):
                value = raw_coin.get(field)
                if isinstance(value, str) and not value.startswith("0x"):
                    raw_coin[field] = f"0x{value}"
            spend_ids.append(Coin.from_json_dict(raw_coin).name().hex())
        if len(spend_ids) != len(set(spend_ids)) or set(spend_ids) != input_ids:
            raise ValueError("coin spend mismatch")
        # A matching summary/root list does not prove the actual fee or return
        # destinations. Execute the same bundle whose cost will be quoted and
        # bind every addition/removal/asset/fee, including zero-fee components.
        execution = _unsigned_bundle_conditions(result)
        if execution is None:
            raise ValueError("uninspectable cancellation effects")
        from unsigned_effect_binding import executable_matches_summary

        if not executable_matches_summary(
            execution[0], execution[1], summary, _exact_summary_mojos
        ):
            raise ValueError("cancellation executable effect mismatch")
    except (TypeError, ValueError, AttributeError):
        return refusal
    return result


def _cancel_returns_are_merged(result, offer_count: int) -> bool:
    """Did this unsigned batch give back fewer coins than it has offers?"""

    inputs = result["summary"]["inputs"]
    spent = {_canonical_hex(item.get("coin_id")) for item in inputs}
    returned = {
        _canonical_hex(output.get("coin_id"))
        for item in inputs
        for output in item.get("outputs") or ()
    } - spent
    return 0 < len(returned) < offer_count


def _separate_cancel_returns(
    result, trade_ids: list, source_coin_ids: Optional[list], *, _identity_recheck=None
):
    """Rebuild a fee-free cancel batch so that each offer's coin returns alone.

    Sage 0.14 spends a whole batch at once and returns one coin per asset,
    which would glue the ladder's ready-made coins together on every bulk
    cancel (live 2026-12-17).  Building each offer's cancel and joining them is
    still one atomic transaction.  ``result`` is returned unchanged when its
    coins are separate already, or when the split cannot be built: taking the
    offers down matters more than the coin sizes.
    """

    if (
        not source_coin_ids
        or len(trade_ids) < 2
        or type(result) is not dict
        or result.get("success") is False
        or result.get("error")
        or not result.get("coin_spends")
        or not _cancel_returns_are_merged(result, len(trade_ids))
    ):
        return result
    inputs: list = []
    coin_spends: list = []
    failure = None
    try:
        for trade_id, source_coin_id in zip(trade_ids, source_coin_ids):
            single = _validate_cancel_unsigned_component(
                _sage_post(
                    "cancel_offers",
                    {"offer_ids": [trade_id], "fee": "0", "auto_submit": False},
                    timeout=60,
                    retry_transport_error=False,
                    _identity_recheck=_identity_recheck,
                ),
                0,
                [source_coin_id],
            )
            if (
                type(single) is not dict
                or single.get("success") is False
                or single.get("error")
                or not single.get("coin_spends")
            ):
                failure = "REJECTED"
                break
            inputs.extend(single["summary"]["inputs"])
            coin_spends.extend(single["coin_spends"])
    except (SageHTTPError, SageOperationalError, ConnectionError) as exc:
        failure = getattr(exc, "error_code", None) or type(exc).__name__
    if failure is None:
        separate = _validate_cancel_unsigned_component(
            {"summary": {"fee": 0, "inputs": inputs}, "coin_spends": coin_spends},
            0,
            source_coin_ids,
        )
        if separate.get("success") is not False:
            return separate
        failure = "REJECTED"
    from super_log import slog

    slog(
        "WALLET",
        "Bulk cancel returns one merged coin; its offers could not be split",
        {"offers": len(trade_ids), "reason": failure},
        level="warn",
    )
    return result


def build_cancel_offers_batch_unsigned(
    trade_ids: list,
    *,
    fee_mojos: int,
    source_coin_ids: list,
    fee_coin_id: str,
    _identity_recheck=None,
):
    """Build and exactly cost one cancellation cohort without signing it."""

    if not _require_signing_capability():
        return {"success": False, "reason": "SIGNING_CAPABILITY_UNAVAILABLE"}
    unique_trade_ids = list(dict.fromkeys(trade_ids or []))
    normalized_source_ids = [_canonical_hex(value) for value in (source_coin_ids or [])]
    normalized_fee_coin_id = _canonical_hex(fee_coin_id)
    if (
        not unique_trade_ids
        or type(fee_mojos) is not int
        or isinstance(fee_mojos, bool)
        or fee_mojos < 0
        or len(normalized_source_ids) != len(unique_trade_ids)
        or len(set(normalized_source_ids)) != len(normalized_source_ids)
        or any(
            not re.fullmatch(r"[0-9a-f]{64}", value) for value in normalized_source_ids
        )
        or not re.fullmatch(r"[0-9a-f]{64}", normalized_fee_coin_id)
        or normalized_fee_coin_id in set(normalized_source_ids)
    ):
        return {
            "success": False,
            "error_code": "REJECTED",
            "reason": "SAGE_BULK_CANCEL_UNSIGNED_UNSAFE",
        }

    rpc_timeout = 120 if len(unique_trade_ids) > 10 else 60
    if _identity_recheck is not None:
        _identity_recheck("cancel_offers:build")
    cancel_result = _sage_post(
        "cancel_offers",
        {"offer_ids": unique_trade_ids, "fee": "0", "auto_submit": False},
        timeout=rpc_timeout,
        retry_transport_error=False,
        _identity_recheck=_identity_recheck,
    )
    cancel_result = _validate_cancel_unsigned_component(
        cancel_result, 0, normalized_source_ids
    )
    cancel_result = _separate_cancel_returns(
        cancel_result,
        unique_trade_ids,
        normalized_source_ids,
        _identity_recheck=_identity_recheck,
    )
    if not (
        type(cancel_result) is dict
        and cancel_result.get("success") is not False
        and not cancel_result.get("error")
        and cancel_result.get("coin_spends")
    ):
        return cancel_result

    def _seal_unsigned(result):
        cost = estimate_unsigned_transaction_cost(result)
        if type(cost) is not int or isinstance(cost, bool) or cost <= 0:
            return {"success": False, "reason": "FEE_UNSIGNED_COST_UNAVAILABLE"}
        sealed_result = dict(result)
        sealed_result["_catalyst_validated_cancel_unsigned"] = True
        sealed_result["_catalyst_exact_unsigned_cost"] = cost
        sealed_result["_catalyst_cancel_unsigned_digest"] = hashlib.sha256(
            _json.dumps(
                {
                    "summary": result["summary"],
                    "coin_spends": result["coin_spends"],
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        return sealed_result

    # The first fixed-point pricing pass deliberately uses a zero fee.  Do not
    # manufacture an empty fee transaction or consume the protected fee coin
    # merely to discover the cancellation bundle's exact CLVM cost.
    if fee_mojos == 0:
        return _seal_unsigned(cancel_result)

    if _identity_recheck is not None:
        _identity_recheck("cancel_offers:fee_build")
    fee_result = _sage_post(
        "create_transaction",
        {
            "selected_coin_ids": [normalized_fee_coin_id],
            "actions": (
                [{"type": "fee", "amount": str(fee_mojos)}] if fee_mojos else []
            ),
            "auto_submit": False,
        },
        timeout=60,
        retry_transport_error=False,
        _identity_recheck=_identity_recheck,
    )
    fee_result = _validate_cancel_unsigned_component(
        fee_result, fee_mojos, [normalized_fee_coin_id]
    )
    if not (
        type(fee_result) is dict
        and fee_result.get("success") is not False
        and not fee_result.get("error")
        and fee_result.get("coin_spends")
    ):
        return fee_result

    combined = {
        "summary": {
            "fee": fee_mojos,
            "inputs": list(cancel_result["summary"]["inputs"])
            + list(fee_result["summary"]["inputs"]),
        },
        "coin_spends": list(cancel_result["coin_spends"])
        + list(fee_result["coin_spends"]),
    }
    combined = _validate_cancel_unsigned_component(
        combined,
        fee_mojos,
        [*normalized_source_ids, normalized_fee_coin_id],
    )
    if type(combined) is not dict or combined.get("success") is False:
        return combined
    return _seal_unsigned(combined)


def cancel_offers_batch(
    trade_ids: list,
    secure: bool = True,
    max_workers: int = 3,
    fee_mojos: Optional[int] = None,
    skip_confirmation: bool = False,
    *,
    source_coin_ids: Optional[list] = None,
    fee_coin_id: Optional[str] = None,
    fee_coin_ids: Optional[list] = None,
    _validated_unsigned: Optional[dict] = None,
    _identity_recheck=None,
):
    """Cancel multiple Sage offers in one native ``cancel_offers`` transaction.

    The explicit fee is paid either from one ``fee_coin_id`` or, when no
    single fee-pool coin covers it, from several ``fee_coin_ids`` that are
    selected together into the same fee spend.  Supplying both is refused.

    Sage v0.13 exposes ``offer_ids`` as a single RPC effect.  CATalyst builds,
    signs, and submits that one aggregate bundle itself so the exact transaction
    identity is retained for authoritative reconciliation.  Every member gets
    a detached copy of the same typed submission result because all members are
    governed by the same on-chain transaction.

    ``max_workers`` and ``skip_confirmation`` remain accepted only for adapter
    compatibility; confirmation belongs to the durable offer coordinator.
    """
    del max_workers, skip_confirmation
    if not trade_ids:
        return {}

    unique_trade_ids = list(dict.fromkeys(trade_ids))

    def _for_every_member(result):
        try:
            typed = validate_cancel_result(result)
        except (TypeError, ValueError):
            typed = normalize_cancel_response(result, method="bulk_rpc")
        return {trade_id: dict(typed) for trade_id in unique_trade_ids}

    def _submitted_members(result):
        members = _for_every_member(
            normalize_cancel_response(result, method="bulk_rpc")
        )
        expires_at = cancel_transaction_expires_at(result)
        if expires_at is not None and members[unique_trade_ids[0]]["outcome"] in {
            CANCEL_SUBMITTED_UNCONFIRMED,
            CANCEL_UNKNOWN,
        }:
            # One bound for the one shared transaction. OfferManager strips
            # it and journals it on every member.
            members["_catalyst_transaction_expires_at"] = expires_at
        return members

    def _unsigned_refusal():
        return {
            "success": False,
            "error_code": "REJECTED",
            "reason": "SAGE_BULK_CANCEL_UNSIGNED_UNSAFE",
        }

    def _validate_unsigned_component(result, expected_fee, expected_root_ids=None):
        """Use the same executable boundary for priced and ordinary cohorts."""
        return _validate_cancel_unsigned_component(
            result, expected_fee, expected_root_ids
        )

    if not _require_signing_capability():
        return _for_every_member(
            cancellation_result(
                CANCEL_FAILED,
                method="bulk_rpc",
                raw_response={"success": False, "error_code": "REJECTED"},
                error="REJECTED",
            )
        )

    resolved_fee = (
        0
        if not secure
        else (
            max(0, int(fee_mojos))
            if fee_mojos is not None
            else get_effective_transaction_fee_mojos()
        )
    )
    normalized_source_ids = None
    normalized_fee_coin_ids = None
    if source_coin_ids is not None:
        if type(source_coin_ids) is not list:
            return _for_every_member(_unsigned_refusal())
        normalized_source_ids = [_canonical_hex(value) for value in source_coin_ids]
        if (
            len(normalized_source_ids) != len(unique_trade_ids)
            or len(set(normalized_source_ids)) != len(normalized_source_ids)
            or any(
                not re.fullmatch(r"[0-9a-f]{64}", value)
                for value in normalized_source_ids
            )
        ):
            return _for_every_member(_unsigned_refusal())
    if fee_coin_id is not None and fee_coin_ids is not None:
        return _for_every_member(_unsigned_refusal())
    if fee_coin_id is not None:
        normalized_fee_coin_ids = [_canonical_hex(fee_coin_id)]
    elif fee_coin_ids is not None:
        if type(fee_coin_ids) is not list or not fee_coin_ids:
            return _for_every_member(_unsigned_refusal())
        normalized_fee_coin_ids = [_canonical_hex(value) for value in fee_coin_ids]
    if normalized_fee_coin_ids is not None and (
        any(
            not re.fullmatch(r"[0-9a-f]{64}", value)
            for value in normalized_fee_coin_ids
        )
        or len(set(normalized_fee_coin_ids)) != len(normalized_fee_coin_ids)
    ):
        return _for_every_member(_unsigned_refusal())

    composite_fee = (
        len(unique_trade_ids) > 1
        and resolved_fee > 0
        and normalized_source_ids is not None
        and normalized_fee_coin_ids is not None
    )
    if composite_fee and set(normalized_fee_coin_ids).intersection(
        normalized_source_ids
    ):
        return _for_every_member(_unsigned_refusal())
    payload = {
        "offer_ids": unique_trade_ids,
        "fee": "0" if composite_fee else str(int(resolved_fee)),
        "auto_submit": False,
    }
    rpc_timeout = 120 if len(unique_trade_ids) > 10 else 60

    if _identity_recheck is not None:
        _identity_recheck("cancel_offers")
    try:
        if _validated_unsigned is not None:
            expected_root_ids = list(normalized_source_ids or [])
            if resolved_fee:
                if normalized_fee_coin_ids is None:
                    return _for_every_member(_unsigned_refusal())
                expected_root_ids.extend(normalized_fee_coin_ids)
            core = (
                {
                    "summary": _validated_unsigned.get("summary"),
                    "coin_spends": _validated_unsigned.get("coin_spends"),
                }
                if type(_validated_unsigned) is dict
                else None
            )
            expected_digest = (
                hashlib.sha256(
                    _json.dumps(
                        core,
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode("utf-8")
                ).hexdigest()
                if core is not None
                else None
            )
            exact_cost = (
                _validated_unsigned.get("_catalyst_exact_unsigned_cost")
                if type(_validated_unsigned) is dict
                else None
            )
            if (
                type(_validated_unsigned) is not dict
                or _validated_unsigned.get("_catalyst_validated_cancel_unsigned")
                is not True
                or type(exact_cost) is not int
                or isinstance(exact_cost, bool)
                or exact_cost <= 0
                or _validated_unsigned.get("_catalyst_cancel_unsigned_digest")
                != expected_digest
                or not expected_root_ids
            ):
                return _for_every_member(_unsigned_refusal())
            checked = _validate_cancel_unsigned_component(
                core,
                resolved_fee,
                expected_root_ids,
            )
            if (
                type(checked) is not dict
                or checked.get("success") is False
                or checked.get("error")
                or not checked.get("coin_spends")
            ):
                return _for_every_member(_unsigned_refusal())
            if _identity_recheck is not None:
                _identity_recheck("cancel_offers:sealed_submit")
            result = _submit_coin_spends_if_needed(
                _validated_unsigned,
                "cancel_offers",
                _identity_recheck=_identity_recheck,
                _track_pending_identity=True,
            )
            return _submitted_members(result)
        result = _sage_post(
            "cancel_offers",
            payload,
            timeout=rpc_timeout,
            retry_transport_error=False,
            _identity_recheck=_identity_recheck,
        )
        result = _validate_unsigned_component(
            result,
            0 if composite_fee else resolved_fee,
            normalized_source_ids,
        )
        if composite_fee or resolved_fee == 0:
            result = _separate_cancel_returns(
                result,
                unique_trade_ids,
                normalized_source_ids,
                _identity_recheck=_identity_recheck,
            )
        if composite_fee and not (
            type(result) is dict
            and result.get("success") is not False
            and not result.get("error")
            and result.get("coin_spends")
        ):
            return _for_every_member(
                normalize_cancel_response(result, method="bulk_rpc")
            )
        if composite_fee:
            if _identity_recheck is not None:
                _identity_recheck("cancel_offers:fee")
            fee_result = _sage_post(
                "create_transaction",
                {
                    "selected_coin_ids": list(normalized_fee_coin_ids),
                    "actions": [{"type": "fee", "amount": str(resolved_fee)}],
                    "auto_submit": False,
                },
                timeout=60,
                retry_transport_error=False,
                _identity_recheck=_identity_recheck,
            )
            fee_result = _validate_unsigned_component(
                fee_result,
                resolved_fee,
                list(normalized_fee_coin_ids),
            )
            if not (
                type(fee_result) is dict
                and fee_result.get("success") is not False
                and not fee_result.get("error")
                and fee_result.get("coin_spends")
            ):
                return _for_every_member(
                    normalize_cancel_response(fee_result, method="bulk_rpc")
                )
            combined_inputs = list(result["summary"]["inputs"]) + list(
                fee_result["summary"]["inputs"]
            )
            result = {
                "summary": {"fee": resolved_fee, "inputs": combined_inputs},
                "coin_spends": list(result["coin_spends"])
                + list(fee_result["coin_spends"]),
            }
            result = _validate_unsigned_component(
                result,
                resolved_fee,
                [*normalized_source_ids, *normalized_fee_coin_ids],
            )
        result = _submit_coin_spends_if_needed(
            result,
            "cancel_offers",
            _identity_recheck=_identity_recheck,
            _track_pending_identity=True,
        )
        return _submitted_members(result)
    except mutation_gate.MutationBlocked:
        raise
    except SageHTTPError as exc:
        result = normalize_cancel_response(
            {"error_code": exc.error_code, "http_status": exc.status},
            method="bulk_rpc",
            error=exc.error_code,
            http_status=exc.status,
        )
    except SageOperationalError as exc:
        result = normalize_cancel_response(
            {"success": False, "error_code": exc.error_code},
            method="bulk_rpc",
            error=exc.error_code,
            http_status=exc.status,
        )
    except (SageAlreadyIncluding, SageMempoolConflict) as exc:
        result = normalize_cancel_response(
            {"error_code": exc.error_code},
            method="bulk_rpc",
            error=exc.error_code,
        )
    except (SageConnectionError, ConnectionError) as exc:
        result = normalize_cancel_response(
            None,
            method="bulk_rpc",
            error=getattr(exc, "error_code", "SAGE_CONNECTION_ERROR"),
        )
    except Exception:
        result = normalize_cancel_response(
            None,
            method="bulk_rpc",
            error="CANCEL_ERROR_UNCLASSIFIED",
        )
    return _for_every_member(result)


# ============================================================================
# DASHBOARD / NODE QUERIES (Sage stubs — light wallet has no full node)
# ============================================================================


def get_blockchain_state_full():
    """Get blockchain state — Sage has no full node, so we use Coinset API
    if available, otherwise return a minimal status from get_sync_status.
    """
    # Try Coinset API first (if V3 coinset_client is available)
    try:
        from coinset_client import CoinsetClient

        client = CoinsetClient()
        state = client.get_blockchain_state()
        if state:
            return state
    except ImportError:
        pass
    except Exception:
        pass

    # Fallback: get basic info from Sage's own sync status
    try:
        result = rpc("get_sync_status", {}, timeout=5)
        if result and isinstance(result, dict):
            return {
                "success": True,
                "peak_height": result.get("peak_height", 0),
                "peak_timestamp": 0,  # Sage sync status doesn't include this
                "difficulty": 0,  # N/A for light wallet
                "space_bytes": 0,  # N/A for light wallet
                "mempool_size": 0,  # N/A for light wallet
                "synced": result.get("synced", False),
                "syncing": not result.get("synced", False),
                "sync_tip_height": result.get("target_height", 0),
                "sync_progress_height": result.get("peak_height", 0),
            }
    except Exception:
        pass

    return None


def get_peer_connections():
    """Get peer connections — Sage manages its own P2P peers.
    We can list them via get_peers, but the format differs from full node.
    Returns empty list if not available (dashboard shows 0 peers gracefully).
    """
    try:
        result = rpc("get_peers", {}, timeout=5)
        if result and isinstance(result, list):
            peers = []
            for p in result:
                peers.append(
                    {
                        "node_id": str(p.get("ip", ""))[:16],
                        "peer_host": p.get("ip", ""),
                        "peer_port": p.get("port", 0),
                        "type": 1,  # Treat all Sage peers as full_node type for display
                        "bytes_read": 0,
                        "bytes_written": 0,
                        "peak_height": p.get("peak_height", 0),
                        "creation_time": 0,
                    }
                )
            return peers
        elif result and isinstance(result, dict):
            # Might be wrapped in a dict with a "peers" key
            peer_list = result.get("peers", [])
            peers = []
            for p in peer_list:
                peers.append(
                    {
                        "node_id": str(p.get("ip", ""))[:16],
                        "peer_host": p.get("ip", ""),
                        "peer_port": p.get("port", 0),
                        "type": 1,
                        "bytes_read": 0,
                        "bytes_written": 0,
                        "peak_height": p.get("peak_height", 0),
                        "creation_time": 0,
                    }
                )
            return peers
    except Exception:
        pass
    return []


def get_transactions_list(
    wallet_id: int,
    start: int = 0,
    end: int = 50,
    sort_key: str = "CONFIRMED_AT_HEIGHT",
    reverse: bool = True,
):
    """Get transaction history — Sage uses get_transactions endpoint."""
    try:
        result = rpc(
            "get_transactions",
            {
                "offset": start,
                "limit": min(end - start, 50),
                "ascending": not reverse,
            },
            timeout=15,
        )
        if result and isinstance(result, dict):
            txs = result.get("transactions", [])
            return {
                "success": True,
                "transactions": txs,
                "wallet_id": wallet_id,
            }
        elif result and isinstance(result, list):
            return {
                "success": True,
                "transactions": result,
                "wallet_id": wallet_id,
            }
    except Exception:
        pass
    return None


def get_transaction_count(wallet_id: int) -> int:
    """Get total transaction count — Sage uses get_transactions with limit 0."""
    try:
        result = rpc(
            "get_transactions", {"offset": 0, "limit": 1, "ascending": False}, timeout=5
        )
        if result and isinstance(result, dict):
            return result.get("total", 0)
    except Exception:
        pass
    return 0


# REMOVED: duplicate get_pending_transactions() that shadowed the correct
# implementation at line ~833. The correct version uses Sage's documented
# get_pending_transactions endpoint. This duplicate used get_transactions
# with heuristic status filtering.


def get_all_coins_for_wallet(wallet_id: int):
    """Get ALL coins for a wallet including locked ones.
    Returns both spendable and pending coins for the dashboard.
    """
    try:
        if _is_cat_wallet(wallet_id):
            asset_id = _get_cat_asset_id()
            if not asset_id or not asset_id.strip():
                return {"success": True, "confirmed_coins": [], "pending_coins": []}
            result = rpc(
                "get_coins",
                {
                    "asset_id": asset_id,
                    "offset": 0,
                    "limit": 500,
                    "sort_mode": "amount",
                    "filter_mode": "all",
                    "ascending": False,
                },
                timeout=15,
            )
        else:
            result = rpc(
                "get_coins",
                {
                    "asset_id": None,
                    "offset": 0,
                    "limit": 500,
                    "sort_mode": "amount",
                    "filter_mode": "all",
                    "ascending": False,
                },
                timeout=15,
            )

        if result and isinstance(result, dict):
            coins = result.get("coins", [])
            # Wrap in Chia-compatible format
            confirmed = []
            for c in coins:
                confirmed.append(
                    {
                        "coin": c,
                        "confirmed_block_index": c.get("confirmed_block_index", 0),
                        "spent_block_index": c.get("spent_block_index", 0),
                        "coinbase": False,
                        "timestamp": c.get("timestamp", 0),
                    }
                )
            return {
                "confirmed": confirmed,
                "pending_additions": [],
                "pending_removals": [],
            }
        elif result and isinstance(result, list):
            confirmed = []
            for c in result:
                confirmed.append(
                    {
                        "coin": c,
                        "confirmed_block_index": 0,
                        "spent_block_index": 0,
                        "coinbase": False,
                        "timestamp": 0,
                    }
                )
            return {
                "confirmed": confirmed,
                "pending_additions": [],
                "pending_removals": [],
            }
    except Exception as e:
        _console(f"❌ [Sage] get_all_coins_for_wallet failed: {e}")
    return None


def get_owned_coins(wallet_id: int) -> Optional[Dict]:
    """Get all currently held coins (free + offer-locked, not spent).

    Uses filter_mode="owned" which returns only coins we still hold.
    Unlike "all" which includes spent coins and mixes asset types,
    "owned" gives us exactly the coins that exist right now.

    Returns dict: {normalized_coin_id: amount_mojos}
    """
    detailed = get_owned_coins_detailed(wallet_id)
    if detailed is None:
        return None
    return {coin_id: info["amount"] for coin_id, info in detailed.items()}


def get_owned_coins_detailed(wallet_id: int) -> Optional[Dict]:
    """Get all owned coins with full detail including offer_id.

    Same as get_owned_coins but returns richer data per coin, including
    the offer_id (offer_hash) which tells us exactly which offer locked
    a coin. This eliminates the need for unreliable amount-based matching.

    From Sage source (migrations/0002_options.sql):
      - owned_coins view = wallet_coins WHERE spent_height IS NULL
        AND mempool_item_hash IS NULL (includes offer-locked coins)
      - selectable_coins view = same + offer_hash IS NULL (excludes locked)

    The response CoinRecord includes: coin_id, amount, offer_id,
    transaction_id, created_height, spent_height, etc.

    Returns dict: {normalized_coin_id: {amount, offer_id, created_height, spent_height}}
    """
    if _is_cat_wallet(wallet_id):
        asset_id = _get_cat_asset_id()
        if not asset_id:
            return None
    else:
        asset_id = None

    # Paginate through ALL owned coins. Previously we hard-capped at
    # 500, which silently truncated after a long downtime or heavy coin
    # fragmentation — the reconcile path then treated the snapshot as
    # authoritative and rebuilt ladder depth/tiers from a partial view
    # of the wallet. Page through until Sage returns fewer than the page
    # size (natural end) or a safety cap is hit.
    page_size = 500
    max_pages = 40  # 20k coins ceiling
    coin_map: Dict[str, Dict] = {}
    expected_total = None
    for page in range(max_pages):
        offset = page * page_size
        result = rpc(
            "get_coins",
            {
                "asset_id": asset_id,
                "offset": offset,
                "limit": page_size,
                "filter_mode": "owned",
            },
            timeout=15,
        )
        if not _rpc_succeeded(result):
            return None
        coins = next(
            (result[key] for key in ("coins", "records", "data") if key in result),
            None,
        )
        if type(coins) is not list or len(coins) > page_size:
            return None
        reported_total = result.get("total")
        if reported_total is not None:
            if isinstance(reported_total, bool):
                return None
            try:
                reported_total = int(reported_total)
            except (TypeError, ValueError):
                return None
            if reported_total < offset + len(coins) or (
                expected_total is not None and reported_total != expected_total
            ):
                return None
            expected_total = reported_total
        elif expected_total is not None:
            return None
        for c in coins:
            if not isinstance(c, dict) or not isinstance(c.get("coin_id"), str):
                return None
            cid = c["coin_id"].lower()
            if not cid:
                return None
            if not cid.startswith("0x"):
                cid = "0x" + cid
            if cid in coin_map:
                return None
            amount = _exact_positive_atomic_amount(c.get("amount"))
            if amount is None:
                return None
            # Extract offer_id — this is the offer_hash from Sage's DB.
            offer_id = c.get("offer_id") or c.get("offer_hash") or None
            if offer_id and isinstance(offer_id, str):
                offer_id = offer_id.lower()
            coin_map[cid] = {
                "amount": amount,
                "offer_id": offer_id,
                "created_height": c.get("created_height"),
                "spent_height": c.get("spent_height"),
                "transaction_id": c.get("transaction_id"),
            }
        if len(coins) < page_size:
            if expected_total is not None and len(coin_map) != expected_total:
                return None
            return coin_map
    # A full final page cannot prove that there is no next page.
    return None


_MAX_EXACT_ATOMIC_DIGITS = 128
_MAX_EXACT_ATOMIC_BITS = 512
_MAX_AUTHORITATIVE_PROVIDER_SCALAR_CHARS = 4096
_MAX_AUTHORITATIVE_PROVIDER_FIELDS = 64
_MAX_AUTHORITATIVE_PROVIDER_ITEMS = 4096
_MAX_AUTHORITATIVE_PROVIDER_DEPTH = 16
_MAX_AUTHORITATIVE_PROVIDER_NODES = 300_000
_MAX_AUTHORITATIVE_PROVIDER_TEXT_BYTES = 8 * 1024 * 1024


def _authoritative_provider_value_is_bounded(
    value,
    *,
    depth: int = 0,
    state: Optional[Dict[str, int]] = None,
) -> bool:
    """Preflight exact Sage response values before normalization discards fields."""

    if state is None:
        state = {"nodes": 0, "text_bytes_upper": 0}
    state["nodes"] += 1
    if (
        state["nodes"] > _MAX_AUTHORITATIVE_PROVIDER_NODES
        or depth > _MAX_AUTHORITATIVE_PROVIDER_DEPTH
    ):
        return False
    if type(value) is str:
        if len(value) > _MAX_AUTHORITATIVE_PROVIDER_SCALAR_CHARS:
            return False
        state["text_bytes_upper"] += len(value) * 4
        return state["text_bytes_upper"] <= _MAX_AUTHORITATIVE_PROVIDER_TEXT_BYTES
    if type(value) is bytes:
        if len(value) > _MAX_AUTHORITATIVE_PROVIDER_SCALAR_CHARS:
            return False
        state["text_bytes_upper"] += len(value)
        return state["text_bytes_upper"] <= _MAX_AUTHORITATIVE_PROVIDER_TEXT_BYTES
    if type(value) is int:
        return value.bit_length() <= 4096
    if type(value) is float:
        return math.isfinite(value)
    if type(value) is bool or value is None:
        return True
    if type(value) is dict:
        if len(value) > _MAX_AUTHORITATIVE_PROVIDER_ITEMS:
            return False
        for key, item in value.items():
            if (
                type(key) is not str
                or len(key) > _MAX_AUTHORITATIVE_PROVIDER_SCALAR_CHARS
            ):
                return False
            state["text_bytes_upper"] += len(key) * 4
            if (
                state["text_bytes_upper"] > _MAX_AUTHORITATIVE_PROVIDER_TEXT_BYTES
                or not _authoritative_provider_value_is_bounded(
                    item, depth=depth + 1, state=state
                )
            ):
                return False
        return True
    if type(value) is list:
        if len(value) > _MAX_AUTHORITATIVE_PROVIDER_ITEMS:
            return False
        return all(
            _authoritative_provider_value_is_bounded(item, depth=depth + 1, state=state)
            for item in value
        )
    return False


def _exact_positive_atomic_amount(value) -> Optional[int]:
    """Return one exact positive mojo amount without coercive conversion."""

    if type(value) is int:
        return (
            value
            if value > 0 and value.bit_length() <= _MAX_EXACT_ATOMIC_BITS
            else None
        )
    if (
        type(value) is str
        and len(value) <= _MAX_EXACT_ATOMIC_DIGITS
        and value.isascii()
        and value.isdigit()
        and not value.startswith("0")
    ):
        return int(value)
    return None


def _exact_nonnegative_atomic_amount(value) -> Optional[int]:
    """Return an exact nonnegative mojo amount, including a zero balance."""

    if type(value) is int and value == 0:
        return 0
    if type(value) is str and value == "0":
        return 0
    return _exact_positive_atomic_amount(value)


_MAX_GET_COINS_BY_IDS = 4096


def _exact_authoritative_offer_asset_ids(offer_ids: set[str]) -> Dict[str, str]:
    """Resolve omitted coin assets from exact, complete Sage offer records.

    Sage may omit ``asset_id`` on coins locked by an offer.  The offer's maker
    summary is still wallet-owned authority for the asset being spent.  Remain
    fail-closed unless the full local offer table contains exactly one matching
    row whose offered side contains exactly one valid asset.
    """

    if not offer_ids:
        return {}
    history = get_authoritative_offer_history(
        include_completed=True,
        start=0,
        end=max(50, len(offer_ids)),
    )
    if (
        type(history) is not dict
        or history.get("success") is not True
        or history.get("end_of_history") is not True
        or type(history.get("offers")) is not list
        or type(history.get("total")) is not int
        or history["total"] != len(history["offers"])
        or not _authoritative_provider_value_is_bounded(history)
    ):
        return {}

    matches: Dict[str, list] = {offer_id: [] for offer_id in offer_ids}
    ambiguous_ids: set[str] = set()
    for offer in history["offers"]:
        if type(offer) is not dict:
            return {}
        wire_ids = [
            _normalize_offer_lock_id(offer[key])
            for key in ("trade_id", "offer_id")
            if key in offer
        ]
        targeted_ids = {offer_id for offer_id in wire_ids if offer_id in matches}
        if not targeted_ids:
            continue
        if (
            any(
                offer_id is None or re.fullmatch(r"[0-9a-f]{64}", offer_id) is None
                for offer_id in wire_ids
            )
            or len(set(wire_ids)) != 1
        ):
            ambiguous_ids.update(targeted_ids)
            continue
        matches[wire_ids[0]].append(offer)

    resolved: Dict[str, str] = {}
    for offer_id, rows in matches.items():
        if offer_id in ambiguous_ids or len(rows) != 1:
            continue
        summary = rows[0].get("summary")
        offered = summary.get("offered") if type(summary) is dict else None
        if type(offered) is not dict or len(offered) != 1:
            continue
        raw_asset_id, raw_amount = next(iter(offered.items()))
        if (
            _exact_positive_atomic_amount(raw_amount) is None
            or type(raw_asset_id) is not str
        ):
            continue
        asset_id = raw_asset_id.strip().lower()
        if asset_id == "xch":
            resolved[offer_id] = "xch"
            continue
        if asset_id.startswith("0x"):
            asset_id = asset_id[2:]
        if len(asset_id) == 64 and re.fullmatch(r"[0-9a-f]{64}", asset_id):
            resolved[offer_id] = asset_id
    return resolved


def get_coins_by_ids(
    coin_ids: list, *, authoritative_asset_hints: Optional[Dict[str, str]] = None
) -> Optional[Dict]:
    """Get detailed status for specific coins by their IDs.

    Sage endpoint: get_coins_by_ids
    Request: {coin_ids: ["0xabc...", "0xdef..."]}
    Response: {coins: [CoinRecord, ...]}

    Each CoinRecord includes: coin_id, amount, offer_id (if locked),
    spent_height (if spent), created_height, transaction_id.

    Returns dict: {normalized_coin_id: {amount, offer_id, spent_height, created_height}}
    Returns None on RPC failure.
    """
    if type(coin_ids) is not list or len(coin_ids) > _MAX_GET_COINS_BY_IDS:
        return None
    if not coin_ids:
        return {}

    # Normalize IDs for the request — Sage expects hex strings
    normalized = []
    for cid in coin_ids:
        if type(cid) is not str or len(cid) not in {64, 66}:
            return None
        # Remove 0x prefix if present — Sage might want bare hex
        clean = cid.lower()
        if clean.startswith("0x"):
            clean = clean[2:]
        if len(clean) != 64 or re.fullmatch(r"[0-9a-f]{64}", clean) is None:
            return None
        normalized.append(clean)
    if len(set(normalized)) != len(normalized):
        return None

    normalized_asset_hints: Dict[str, str] = {}
    if authoritative_asset_hints is not None:
        if type(authoritative_asset_hints) is not dict or len(
            authoritative_asset_hints
        ) > len(normalized):
            return None
        for raw_coin_id, raw_asset_id in authoritative_asset_hints.items():
            if type(raw_coin_id) is not str or type(raw_asset_id) is not str:
                return None
            clean_hint_coin = raw_coin_id.strip().lower()
            if clean_hint_coin.startswith("0x"):
                clean_hint_coin = clean_hint_coin[2:]
            if clean_hint_coin not in normalized:
                return None
            clean_hint_asset = raw_asset_id.strip().lower()
            if clean_hint_asset.startswith("0x"):
                clean_hint_asset = clean_hint_asset[2:]
            if clean_hint_asset != "xch" and (
                len(clean_hint_asset) != 64
                or re.fullmatch(r"[0-9a-f]{64}", clean_hint_asset) is None
            ):
                return None
            normalized_asset_hints[clean_hint_coin] = clean_hint_asset

    result = rpc(
        "get_coins_by_ids",
        {
            "coin_ids": normalized,
        },
        timeout=15,
    )

    if type(result) is not dict or len(result) > _MAX_AUTHORITATIVE_PROVIDER_FIELDS:
        return None

    coins = None
    for key in ("coins", "records", "data"):
        if key in result and result[key] is not None:
            coins = result[key]
            break
    if type(coins) is not list or len(coins) > _MAX_GET_COINS_BY_IDS:
        return None
    if any(
        type(coin) is not dict or len(coin) > _MAX_AUTHORITATIVE_PROVIDER_FIELDS
        for coin in coins
    ):
        return None
    if not _authoritative_provider_value_is_bounded(result):
        return None
    coin_map = {}
    missing_asset_offer_locks: Dict[str, str] = {}
    for c in coins:
        amount = _exact_positive_atomic_amount(c.get("amount"))
        if amount is None:
            return None
        raw_cid = c.get("coin_id")
        if type(raw_cid) is not str or len(raw_cid) not in {64, 66}:
            return None
        clean_cid = raw_cid.lower()
        if clean_cid.startswith("0x"):
            clean_cid = clean_cid[2:]
        if (
            len(clean_cid) != 64
            or re.fullmatch(r"[0-9a-f]{64}", clean_cid) is None
            or clean_cid not in normalized
        ):
            return None
        cid = "0x" + clean_cid
        if cid in coin_map:
            return None
        if cid:
            offer_id = c.get("offer_id")
            if offer_id is None:
                offer_id = c.get("offer_hash")
            if type(offer_id) is str:
                if len(offer_id) > _MAX_AUTHORITATIVE_PROVIDER_SCALAR_CHARS:
                    return None
                offer_id = offer_id.lower()
            elif offer_id is not None:
                return None
            record = {
                "amount": amount,
                "offer_id": offer_id,
                "spent_height": c.get("spent_height"),
                "created_height": c.get("created_height"),
                "transaction_id": c.get("transaction_id"),
            }
            asset_present = "asset_id" in c
            asset_value = c.get("asset_id")
            if not asset_present and type(c.get("asset")) is dict:
                asset_present = "asset_id" in c["asset"]
                asset_value = c["asset"].get("asset_id")
            if asset_present:
                explicit_asset = "xch" if asset_value is None else asset_value
                if type(explicit_asset) is not str:
                    return None
                normalized_explicit_asset = explicit_asset.strip().lower()
                if normalized_explicit_asset.startswith("0x"):
                    normalized_explicit_asset = normalized_explicit_asset[2:]
                hinted_asset = normalized_asset_hints.get(clean_cid)
                if (
                    hinted_asset is not None
                    and hinted_asset != normalized_explicit_asset
                ):
                    return None
                record["asset_id"] = normalized_explicit_asset
            elif clean_cid in normalized_asset_hints:
                record["asset_id"] = normalized_asset_hints[clean_cid]
            elif offer_id is not None:
                normalized_offer_id = _normalize_offer_lock_id(offer_id)
                if (
                    normalized_offer_id is not None
                    and len(normalized_offer_id) == 64
                    and re.fullmatch(r"[0-9a-f]{64}", normalized_offer_id)
                ):
                    missing_asset_offer_locks[cid] = normalized_offer_id
            owned_value = c.get("owned")
            if "owned" not in c:
                owned_value = c.get("is_owned")
            if type(owned_value) is bool:
                record["owned"] = owned_value
            coin_map[cid] = record
    inferred_assets = _exact_authoritative_offer_asset_ids(
        set(missing_asset_offer_locks.values())
    )
    for cid, offer_id in missing_asset_offer_locks.items():
        asset_id = inferred_assets.get(offer_id)
        if asset_id is not None:
            coin_map[cid]["asset_id"] = asset_id
    return coin_map


def are_coins_spendable(coin_ids: list) -> Optional[bool]:
    """Check if ALL given coins are currently spendable.

    Sage endpoint: get_are_coins_spendable
    Request: {coin_ids: ["0xabc...", "0xdef..."]}
    Response: {spendable: bool} — true only if ALL coins are spendable.

    Returns True/False, or None on RPC failure.
    """
    return _are_coins_spendable_rpc(coin_ids)


def get_selectable_coins_map(wallet_id: int) -> Optional[Dict]:
    """Get all selectable (spendable/free) coins as a map.

    Returns dict: {normalized_coin_id: amount_mojos}
    """
    if _is_cat_wallet(wallet_id):
        asset_id = _get_cat_asset_id()
        if not asset_id:
            return None
    else:
        asset_id = None

    coin_map = {}
    page_size = 500
    expected_total = None
    for page in range(40):
        offset = page * page_size
        result = rpc(
            "get_coins",
            {
                "asset_id": asset_id,
                "offset": offset,
                "limit": page_size,
                "filter_mode": "selectable",
            },
            timeout=15,
        )
        if not _rpc_succeeded(result):
            return None
        coins = next(
            (result[key] for key in ("coins", "records", "data") if key in result),
            None,
        )
        if type(coins) is not list or len(coins) > page_size:
            return None
        reported_total = result.get("total")
        if reported_total is not None:
            if isinstance(reported_total, bool):
                return None
            try:
                reported_total = int(reported_total)
            except (TypeError, ValueError):
                return None
            if reported_total < offset + len(coins) or (
                expected_total is not None and reported_total != expected_total
            ):
                return None
            expected_total = reported_total
        elif expected_total is not None:
            return None
        for c in coins:
            if not isinstance(c, dict) or not isinstance(c.get("coin_id"), str):
                return None
            cid = c["coin_id"].lower()
            if not cid:
                return None
            if not cid.startswith("0x"):
                cid = "0x" + cid
            if cid in coin_map:
                return None
            amount = _exact_positive_atomic_amount(c.get("amount"))
            if amount is None:
                return None
            coin_map[cid] = amount
        if len(coins) < page_size:
            if expected_total is not None and len(coin_map) != expected_total:
                return None
            return coin_map
    return None


# ============================================================================
# SAGE-SPECIFIC FEATURES (not available in Chia wallet)
# ============================================================================


def auto_combine_xch(
    fee_mojos: int = 0, max_coins: int = 500, *, _identity_recheck=None
):
    """Auto-combine small XCH coins into larger ones.
    Sage's smart combining — picks the optimal coins automatically.
    Requires max_coins parameter (max number of coins to combine per call).
    """
    if not _require_signing_capability():
        return {
            "success": False,
            "error": "Watch-only wallet cannot auto-combine XCH coins",
        }
    payload = {
        "fee": str(int(fee_mojos)),
        "max_coins": max_coins,
        "auto_submit": True,  # CRITICAL: without this, Sage plans but never sends
    }
    if _identity_recheck is not None:
        _identity_recheck("auto_combine_xch")
    result = rpc(
        "auto_combine_xch",
        payload,
        timeout=120,
        _identity_recheck=_identity_recheck,
    )
    if WALLET_DEBUG:
        _console(f"  [Sage] auto_combine_xch result: {result}")
    return result


def auto_combine_cat(
    asset_id: str = None,
    fee_mojos: int = 0,
    max_coins: int = 500,
    *,
    _identity_recheck=None,
):
    """Auto-combine small CAT coins into larger ones.
    Sage picks the optimal coins for the given CAT asset.
    Requires max_coins parameter (max number of coins to combine per call).
    """
    if not _require_signing_capability():
        return {
            "success": False,
            "error": "Watch-only wallet cannot auto-combine CAT coins",
        }
    if asset_id is None:
        asset_id = _get_cat_asset_id()
    if not asset_id:
        _console("❌ [Sage] No CAT_ASSET_ID — cannot auto-combine CATs")
        return None

    payload = {
        "asset_id": asset_id,
        "fee": str(int(fee_mojos)),
        "max_coins": max_coins,
        "auto_submit": True,  # CRITICAL: without this, Sage plans but never sends
    }
    if _identity_recheck is not None:
        _identity_recheck("auto_combine_cat")
    result = rpc(
        "auto_combine_cat",
        payload,
        timeout=120,
        _identity_recheck=_identity_recheck,
    )
    if WALLET_DEBUG:
        _console(f"  [Sage] auto_combine_cat result: {result}")
    return result


# ---------------------------------------------------------------------------
# F48 (2026-04-09): Wallet puzzle hash cache for self-spend detection.
#
# Used by fill_tracker to distinguish real fills (MZ added at one of our
# addresses) from cancels (offer coin returned to one of our addresses).
# Sage's get_derivations endpoint returns every derived address in our
# wallet's address book; we decode each bech32 to a puzzle hash and cache
# the set for fast O(1) membership checks.
# ---------------------------------------------------------------------------

_puzzle_hash_cache: set = set()
_puzzle_hash_cache_at: float = 0.0
_PUZZLE_HASH_CACHE_TTL_SECS: float = 600.0  # 10 minutes


def get_wallet_puzzle_hashes(force: bool = False, max_derivations: int = 5000) -> set:
    """F48 (2026-04-09): return the set of puzzle hashes owned by the
    current Sage wallet.

    Walks Sage's get_derivations endpoint (both unhardened and hardened
    keys) and decodes each bech32 address to a 32-byte puzzle hash via
    CATalyst's dependency-light canonical codec. Results are cached for 10
    minutes so repeated
    calls during fill verification are cheap.

    Returns a set of lowercase hex strings WITHOUT the '0x' prefix so
    caller code can do `ph in get_wallet_puzzle_hashes()` after also
    stripping its own prefix.

    Returns an empty set on any failure. Callers must handle that case
    (typically by falling back to the legacy verification path).
    """
    from database import log_event  # F821: not imported at module level in wallet_sage

    global _puzzle_hash_cache, _puzzle_hash_cache_at

    now = time.time()
    if (
        not force
        and _puzzle_hash_cache
        and (now - _puzzle_hash_cache_at) < _PUZZLE_HASH_CACHE_TTL_SECS
    ):
        return _puzzle_hash_cache

    from sage_offer_wire import decode_wallet_puzzle_hash

    collected: set = set()
    page_size = 200

    # Walk both unhardened and hardened derivation trees
    for hardened in (False, True):
        offset = 0
        # Hard cap iterations as a safety net against pathological pagination
        for _ in range(max(1, max_derivations // page_size)):
            try:
                res = rpc(
                    "get_derivations",
                    {"offset": offset, "limit": page_size, "hardened": hardened},
                    timeout=10,
                )
            except Exception as exc:
                log_event(
                    "debug",
                    "puzzle_hash_cache_rpc_error",
                    f"get_derivations(hardened={hardened}, offset={offset}) failed: {exc}",
                )
                break

            if not isinstance(res, dict) or res.get("success") is False:
                break

            derivations = res.get("derivations") or []
            if not derivations:
                break

            for d in derivations:
                addr = str((d or {}).get("address", "")).strip()
                if not addr:
                    continue
                try:
                    ph_bytes = decode_wallet_puzzle_hash(addr)
                    collected.add(ph_bytes.hex().lower())
                except Exception:
                    # Unknown address format — skip, don't raise
                    continue

            if len(derivations) < page_size:
                break
            offset += page_size

    if collected:
        _puzzle_hash_cache = collected
        _puzzle_hash_cache_at = now
        log_event(
            "info",
            "puzzle_hash_cache_loaded",
            f"Loaded {len(collected)} wallet puzzle hashes from Sage "
            f"derivations (used for fill-vs-cancel disambiguation)",
        )
    else:
        log_event(
            "warning",
            "puzzle_hash_cache_empty",
            "get_derivations returned no usable addresses — fill verification "
            "will fall back to legacy paths.",
        )

    return collected


def delete_offer(offer_id: str, *, _identity_recheck=None) -> bool:
    """Delete an offer record from Sage's local database.

    This is a LOCAL operation only — it does NOT cancel the offer on-chain.
    Use this to clean up completed, cancelled, or expired offers that are
    cluttering Sage's offer list. The offer must already be in a terminal
    state (cancelled/completed/expired) before calling this.

    Args:
        offer_id: The offer/trade ID to delete (hex string, with or without 0x)

    Returns:
        True if successfully deleted (or already gone from Sage), False on error.
    """
    bare_id = offer_id.replace("0x", "")
    if _identity_recheck is not None:
        _identity_recheck("delete_offer")
    try:
        result = _sage_post(
            "delete_offer",
            {"offer_id": bare_id},
            timeout=10,
            _identity_recheck=_identity_recheck,
        )
        if WALLET_DEBUG:
            _console(f"   [Sage] delete_offer {bare_id[:16]}... → {result}")
        if result is None:
            # Sage returned no body — this typically means the offer is not in
            # Sage's local DB (already auto-cleaned or never tracked locally).
            # Since delete_offer is a local-only idempotent cleanup, "not found"
            # is effectively success — the offer is already gone.
            if WALLET_DEBUG:
                _console(
                    f"   [Sage] delete_offer {bare_id[:16]}... no response (offer already gone)"
                )
            return True
        if not result.get("success"):
            err = result.get("error", "unknown error")
            if not _quiet_mode:
                _console(
                    f"   ⚠️ [Sage] delete_offer {bare_id[:16]}... returned failure: {err}"
                )
            return False
        return True
    except mutation_gate.MutationBlocked:
        raise
    except Exception as e:
        if not _quiet_mode:
            _console(f"   ⚠️ [Sage] delete_offer {bare_id[:16]}... failed: {e}")
        return False


def delete_offers_batch(offer_ids: list, *, _identity_recheck=None) -> dict:
    """Delete multiple offer records from Sage's local database.

    Iterates through the list and deletes each one. Returns summary.

    Args:
        offer_ids: List of offer/trade IDs to delete

    Returns:
        dict with 'deleted' and 'failed' counts
    """
    deleted = 0
    failed = 0
    for index, oid in enumerate(offer_ids):
        if _identity_recheck is not None:
            _identity_recheck(f"delete_offer:{index}")
        if delete_offer(oid, _identity_recheck=_identity_recheck):
            deleted += 1
        else:
            failed += 1
        time.sleep(0.1)  # Small delay to not hammer Sage
    return {"deleted": deleted, "failed": failed}


# REMOVED: duplicate get_spendable_coin_count() that shadowed the correct
# implementation at line ~796. The correct version uses Sage's documented
# get_spendable_coin_count endpoint. This duplicate used get_coins with
# filter_mode=selectable approximation.


def get_sage_version() -> str:
    """Get Sage wallet version for health diagnostics."""
    try:
        result = rpc("get_version", {}, timeout=3)
        if result and isinstance(result, dict):
            return result.get("version", "unknown")
        elif result and isinstance(result, str):
            return result
    except Exception:
        pass
    return "unknown"


def view_offer(offer_bech32: str):
    """Parse an offer string without importing it.
    Returns the offer details (what's being offered/requested).
    Useful for inspecting incoming Splash/Dexie offers before taking them.
    """
    try:
        result = rpc("view_offer", {"offer": offer_bech32}, timeout=10)
        return result
    except Exception as e:
        _console(f"❌ [Sage] view_offer failed: {e}")
        return None


# ============================================================================
# COIN MANAGEMENT HELPERS
# ============================================================================


def cat_to_mojos(amount: Decimal, decimals: int) -> int:
    """Convert CAT amount to mojos."""
    scale = Decimal(10) ** Decimal(decimals)
    return int((amount * scale).to_integral_value(ROUND_DOWN))


def xch_to_mojos(amount: Decimal) -> int:
    """Convert XCH amount to mojos (1 XCH = 1e12 mojos)."""
    return int((amount * Decimal("1000000000000")).to_integral_value(ROUND_DOWN))
