#!/usr/bin/env python3
"""Executable cryptographic and state-machine reference model for MSC4499 Appendix A.

Zero external dependencies (Python 3.10+ stdlib only). Implements:
- RFC 8032 Ed25519 signing and full ZIP-215 cofactor-8 signature validation
- Raw JSON duplicate-key/float rejection, safe-integer range, Matrix Canonical JSON
- Canonical unpadded base64url round-trip validation and _matrix-key DNS TXT parsing
- verify_transition, verify_record, tree-based common-prefix fork resolution, orphans
- H1-H28 conformance suite + `--vectors` deterministic vector dump
"""

from __future__ import annotations

import base64
import hashlib
import itertools
import json
import re
import sys
from dataclasses import dataclass, field
from enum import Enum
from typing import TypeGuard

SAFE_MAX = (1 << 53) - 1
MAX_TRANSITIONS = 32
MAX_RECORDS = 256
MAX_EXTENSION_BYTES = 131_072
MAX_ORPHANS = 64

TAG_MASTER_COMMIT = b"matrix-key-master-commit-v1\0"
TAG_KEY_BODY = b"matrix-key-body-v1\0"
TAG_ROT_SIG = b"matrix-key-rotation-v1\0"
TAG_ROT_REC = b"matrix-key-rotation-rec-v1\0"
TAG_TX_OLD = b"matrix-key-master-tx-old-v1\0"
TAG_TX_NEW = b"matrix-key-master-tx-new-v1\0"
TAG_TX_REC = b"matrix-key-master-tx-rec-v1\0"

# --- Pure-Python RFC 8032 + ZIP-215 Ed25519 ---

P_ED = (1 << 255) - 19
L_ED = (1 << 252) + 27742317777372353535851937790883648493
D_ED = (-121665 * pow(121666, P_ED - 2, P_ED)) % P_ED
TWO_D_ED = (2 * D_ED) % P_ED
I_ED = pow(2, (P_ED - 1) // 4, P_ED)

Point = tuple[int, int, int, int]
IDENT_ED: Point = (0, 1, 1, 0)


def _recover_x(y: int, x_0: int) -> int | None:
    u = (y * y - 1) % P_ED
    v = (D_ED * y * y + 1) % P_ED
    w = (u * pow(v, P_ED - 2, P_ED)) % P_ED
    x = pow(w, (P_ED + 3) // 8, P_ED)
    if (x * x - w) % P_ED != 0:
        x = (x * I_ED) % P_ED
    if (x * x - w) % P_ED != 0:
        return None
    if (x & 1) != x_0:
        x = (P_ED - x) % P_ED
    return x


_BY = (4 * pow(5, P_ED - 2, P_ED)) % P_ED
_BX = _recover_x(_BY, 0)
assert _BX is not None
BASE_ED: Point = (_BX, _BY, 1, (_BX * _BY) % P_ED)


def point_add(p1: Point, p2: Point) -> Point:
    x1, y1, z1, t1 = p1
    x2, y2, z2, t2 = p2
    a = ((y1 - x1) * (y2 - x2)) % P_ED
    b = ((y1 + x1) * (y2 + x2)) % P_ED
    c = (t1 * TWO_D_ED * t2) % P_ED
    d = (2 * z1 * z2) % P_ED
    e = (b - a) % P_ED
    f = (d - c) % P_ED
    g = (d + c) % P_ED
    h = (b + a) % P_ED
    return ((e * f) % P_ED, (g * h) % P_ED, (f * g) % P_ED, (e * h) % P_ED)


def point_neg(pt: Point) -> Point:
    x, y, z, t = pt
    return ((-x) % P_ED, y, z, (-t) % P_ED)


def point_mul(k: int, pt: Point) -> Point:
    res = IDENT_ED
    cur = pt
    while k > 0:
        if k & 1:
            res = point_add(res, cur)
        cur = point_add(cur, cur)
        k >>= 1
    return res


def point_encode(pt: Point) -> bytes:
    x, y, z, _ = pt
    zi = pow(z, P_ED - 2, P_ED)
    xp = (x * zi) % P_ED
    yp = (y * zi) % P_ED
    return (yp | ((xp & 1) << 255)).to_bytes(32, "little")


def point_decode_zip215(raw: bytes) -> Point | None:
    if len(raw) != 32:
        return None
    n = int.from_bytes(raw, "little")
    # ZIP-215 allows non-canonical y in [P_ED, 2^255 - 1] (reduced mod P_ED)
    # and allows (x == 0, x_0 == 1).
    y = (n & ((1 << 255) - 1)) % P_ED
    x_0 = (n >> 255) & 1
    x = _recover_x(y, x_0)
    if x is None:
        return None
    return (x, y, 1, (x * y) % P_ED)


def ed25519_pubkey(seed: bytes) -> bytes:
    assert len(seed) == 32
    h = bytearray(hashlib.sha512(seed).digest()[:32])
    h[0] &= 248
    h[31] &= 127
    h[31] |= 64
    s = int.from_bytes(h, "little")
    return point_encode(point_mul(s, BASE_ED))


def ed25519_sign(seed: bytes, msg: bytes) -> bytes:
    assert len(seed) == 32
    d = hashlib.sha512(seed).digest()
    a = bytearray(d[:32])
    a[0] &= 248
    a[31] &= 127
    a[31] |= 64
    s = int.from_bytes(a, "little")
    pub = point_encode(point_mul(s, BASE_ED))
    r = int.from_bytes(hashlib.sha512(d[32:64] + msg).digest(), "little") % L_ED
    r_bytes = point_encode(point_mul(r, BASE_ED))
    k = int.from_bytes(hashlib.sha512(r_bytes + pub + msg).digest(), "little") % L_ED
    sig_s = (r + k * s) % L_ED
    return r_bytes + sig_s.to_bytes(32, "little")


def ed25519_verify_zip215(pubkey: bytes, msg: bytes, sig: bytes) -> bool:
    if len(pubkey) != 32 or len(sig) != 64:
        return False
    s = int.from_bytes(sig[32:64], "little")
    if s >= L_ED:
        return False
    a_pt = point_decode_zip215(pubkey)
    r_pt = point_decode_zip215(sig[0:32])
    if a_pt is None or r_pt is None:
        return False
    k = (
        int.from_bytes(hashlib.sha512(sig[0:32] + pubkey + msg).digest(), "little")
        % L_ED
    )
    rhs = point_add(r_pt, point_mul(k, a_pt))
    diff = point_add(point_mul(s, BASE_ED), point_neg(rhs))
    for _ in range(3):  # cofactor 8
        diff = point_add(diff, diff)
    return (diff[0] % P_ED == 0) and ((diff[1] - diff[2]) % P_ED == 0)


# --- Canonical JSON, base64url, server_name, and DNS TXT ---

_B64U_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_HOST_RE = re.compile(r"^[a-z0-9.-]+$")
_IPV4_RE = re.compile(r"^\d+\.\d+\.\d+\.\d+$")


def b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64u_decode_canonical(val: object, expected_len: int | None = None) -> bytes | None:
    if not isinstance(val, str) or not val or not _B64U_RE.match(val):
        return None
    if len(val) % 4 == 1:
        return None
    pad = "=" * ((4 - (len(val) % 4)) % 4)
    try:
        raw = base64.urlsafe_b64decode(val + pad)
    except Exception:
        return None
    if b64u_encode(raw) != val:
        return None
    if expected_len is not None and len(raw) != expected_len:
        return None
    return raw


def is_safe_int(val: object) -> TypeGuard[int]:
    return isinstance(val, int) and not isinstance(val, bool) and 0 <= val <= SAFE_MAX


def _no_dup_object_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    out: dict[str, object] = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"duplicate JSON member: {k!r}")
        out[k] = v
    return out


def _reject_non_int_number(token: str) -> object:
    raise ValueError(f"rejected non-integer JSON token: {token!r}")


def parse_strict_json(raw: str | bytes) -> object:
    text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    return json.loads(
        text,
        object_pairs_hook=_no_dup_object_pairs,
        parse_float=_reject_non_int_number,
        parse_constant=_reject_non_int_number,
    )


def canonical_json(obj: object) -> bytes:
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def valid_server_name(name: object, allow_ip: bool = True) -> bool:
    if not isinstance(name, str) or not name or len(name.encode("utf-8")) > 255:
        return False
    if name.startswith("["):
        return allow_ip
    host, sep, port = name.partition(":")
    if sep:
        if not port.isdigit() or port.startswith("0") or not (1 <= int(port) <= 65535):
            return False
    if _IPV4_RE.match(host):
        return allow_ip
    return (
        bool(_HOST_RE.match(host))
        and not host.startswith(".")
        and not host.endswith(".")
        and ".." not in host
    )


def dns_owner_name(server_name: str) -> str:
    if not valid_server_name(server_name, allow_ip=False):
        raise ValueError(f"DNS master binding unavailable for {server_name!r}")
    host, sep, port = server_name.partition(":")
    return f"_{port}._matrix-key.{host}." if sep else f"_matrix-key.{host}."


def clamp_dns_ttl(ttl: int) -> int:
    return max(60, min(86_400, ttl))


def master_commit(next_pub: bytes) -> str:
    return b64u_encode(hashlib.sha256(TAG_MASTER_COMMIT + next_pub).digest())


def compute_key_digest(
    server_name: str, key_id: str, pubkey_bytes: bytes
) -> str | None:
    if (
        not isinstance(key_id, str)
        or not (1 <= len(key_id.encode("utf-8")) <= 255)
        or ":" not in key_id
    ):
        return None
    alg, _, ver = key_id.partition(":")
    if alg != "ed25519" or not ver:
        return None
    body = {
        "algorithm": alg,
        "key_id": key_id,
        "public_key": b64u_encode(pubkey_bytes),
        "server_name": server_name,
    }
    return b64u_encode(hashlib.sha256(TAG_KEY_BODY + canonical_json(body)).digest())


@dataclass(frozen=True)
class DnsRecord:
    generation: int
    status: str  # "active" | "retired"
    master_key: bytes | None = None
    next_master_commit: str | None = None


def parse_dns_rrset(txt_records: list[str]) -> list[DnsRecord]:
    parsed: list[DnsRecord] = []
    by_gen: dict[int, DnsRecord] = {}
    for txt in txt_records:
        parts = [p.strip() for p in txt.split(";") if p.strip()]
        if not parts:
            continue
        first_k, eq, first_v = parts[0].partition("=")
        if not eq or first_k.strip() != "v":
            continue
        if first_v.strip() != "matrix-key-v1":
            continue
        tags: dict[str, str] = {}
        for item in parts:
            k, eq2, v = item.partition("=")
            if not eq2:
                raise ValueError("malformed TXT tag")
            k, v = k.strip(), v.strip()
            if k in tags:
                raise ValueError(f"duplicate TXT tag: {k!r}")
            tags[k] = v
        gen_s = tags.get("gen")
        if (
            gen_s is None
            or not gen_s.isdigit()
            or (len(gen_s) > 1 and gen_s.startswith("0"))
        ):
            raise ValueError("invalid gen tag")
        gen = int(gen_s)
        if not (0 <= gen <= SAFE_MAX):
            raise ValueError("gen out of safe range")
        status = tags.get("status", "active")
        if status == "active":
            if "key" not in tags or "next" not in tags:
                raise ValueError("active TXT requires key and next")
            pub = b64u_decode_canonical(tags["key"], 32)
            nxt = b64u_decode_canonical(tags["next"], 32)
            if pub is None or nxt is None:
                raise ValueError("invalid key or next encoding")
            rec = DnsRecord(gen, "active", pub, tags["next"])
        elif status == "retired":
            if "key" in tags or "next" in tags:
                raise ValueError("retired TXT must omit key and next")
            rec = DnsRecord(gen, "retired", None, None)
        else:
            raise ValueError(f"invalid status: {status!r}")
        if gen in by_gen and by_gen[gen] != rec:
            raise ValueError("conflicting TXT records for same gen")
        if gen not in by_gen:
            by_gen[gen] = rec
            parsed.append(rec)
    if len(parsed) > 8:
        raise ValueError("too many v=matrix-key-v1 TXT records")
    return sorted(parsed, key=lambda r: r.generation)


# --- Transitions and Rotation Records ---

TX_BODY_KEYS = frozenset(
    {
        "version",
        "server_name",
        "action",
        "from_generation",
        "to_generation",
        "from_master_key",
        "to_master_key",
        "to_next_master_commit",
        "final_sequence",
        "final_record_digest",
    }
)
TX_SIGNED_KEYS = TX_BODY_KEYS | {"old_signature", "new_signature"}

REC_BODY_KEYS = frozenset(
    {
        "version",
        "server_name",
        "master_generation",
        "sequence",
        "previous",
        "previous_transition",
        "action",
        "min_active_sequence",
        "target_sequence",
        "key_id",
        "public_key",
        "key_digest",
    }
)
REC_SIGNED_KEYS = REC_BODY_KEYS | {"signature"}


def transition_digest(tx: dict[str, object]) -> str:
    body = {k: tx[k] for k in TX_BODY_KEYS}
    return b64u_encode(hashlib.sha256(TAG_TX_REC + canonical_json(body)).digest())


def record_digest(rec: dict[str, object]) -> str:
    body = {k: rec[k] for k in REC_BODY_KEYS}
    return b64u_encode(hashlib.sha256(TAG_ROT_REC + canonical_json(body)).digest())


@dataclass(frozen=True)
class MasterBinding:
    server_name: str
    generation: int
    status: str  # "active" | "retired"
    master_key: bytes | None
    next_master_commit: str | None


def verify_transition(tx: object, binding: MasterBinding) -> MasterBinding | None:
    if not isinstance(tx, dict) or set(tx.keys()) != TX_SIGNED_KEYS:
        return None
    if tx["version"] != 1 or isinstance(tx["version"], bool):
        return None
    if binding.status != "active" or binding.master_key is None:
        return None
    if tx["server_name"] != binding.server_name:
        return None
    if (
        not is_safe_int(tx["from_generation"])
        or tx["from_generation"] != binding.generation
    ):
        return None
    from_pub = b64u_decode_canonical(tx["from_master_key"], 32)
    to_pub = b64u_decode_canonical(tx["to_master_key"], 32)
    if from_pub != binding.master_key or to_pub is None or to_pub == from_pub:
        return None
    if master_commit(to_pub) != binding.next_master_commit:
        return None
    new_sig = b64u_decode_canonical(tx["new_signature"], 64)
    if new_sig is None:
        return None
    body_bytes = canonical_json({k: tx[k] for k in TX_BODY_KEYS})
    if not ed25519_verify_zip215(to_pub, TAG_TX_NEW + body_bytes, new_sig):
        return None

    action = tx["action"]
    f_seq, f_dig = tx["final_sequence"], tx["final_record_digest"]
    if action == "rotate":
        if (
            not is_safe_int(tx["to_generation"])
            or tx["to_generation"] != binding.generation + 1
        ):
            return None
        if b64u_decode_canonical(tx["to_next_master_commit"], 32) is None:
            return None
        if not (
            (f_seq is None and f_dig is None)
            or (
                is_safe_int(f_seq)
                and f_seq < MAX_RECORDS
                and b64u_decode_canonical(f_dig, 32) is not None
            )
        ):
            return None
        old_sig = b64u_decode_canonical(tx["old_signature"], 64)
        if old_sig is None or not ed25519_verify_zip215(
            from_pub, TAG_TX_OLD + body_bytes, old_sig
        ):
            return None
        return MasterBinding(
            binding.server_name,
            int(tx["to_generation"]),
            "active",
            to_pub,
            str(tx["to_next_master_commit"]),
        )

    if action == "recover":
        if (
            not is_safe_int(tx["to_generation"])
            or tx["to_generation"] != binding.generation + 1
        ):
            return None
        if b64u_decode_canonical(tx["to_next_master_commit"], 32) is None:
            return None
        if tx["old_signature"] is not None or f_seq is not None or f_dig is not None:
            return None
        return MasterBinding(
            binding.server_name,
            int(tx["to_generation"]),
            "active",
            to_pub,
            str(tx["to_next_master_commit"]),
        )

    if action == "retire":
        if tx["to_generation"] is not None or tx["to_next_master_commit"] is not None:
            return None
        if not (
            (f_seq is None and f_dig is None)
            or (
                is_safe_int(f_seq)
                and f_seq < MAX_RECORDS
                and b64u_decode_canonical(f_dig, 32) is not None
            )
        ):
            return None
        if tx["old_signature"] is not None:
            old_sig = b64u_decode_canonical(tx["old_signature"], 64)
            if old_sig is None or not ed25519_verify_zip215(
                from_pub, TAG_TX_OLD + body_bytes, old_sig
            ):
                return None
        return MasterBinding(
            binding.server_name, binding.generation, "retired", None, None
        )

    return None


@dataclass(frozen=True)
class ChainStepState:
    records: tuple[dict[str, object], ...]
    digests: tuple[str, ...]
    min_active_sequence: int
    auth_by_seq: dict[
        int, tuple[str, bytes, str]
    ]  # seq -> (key_id, pub_bytes, key_digest)
    pub_by_key_id: dict[str, bytes]
    revoked_pubs: frozenset[bytes]

    def active_keys(self) -> set[tuple[str, bytes]]:
        return {
            (kid, pub)
            for seq, (kid, pub, _) in self.auth_by_seq.items()
            if seq >= self.min_active_sequence and pub not in self.revoked_pubs
        }


def advance_chain_step(
    rec: dict[str, object],
    rec_dig: str,
    prefix: ChainStepState | None,
    gen: int,
    expected_tx_digest: str | None,
    prior_gen_key_ids: dict[str, bytes],
) -> ChainStepState | None:
    if not is_safe_int(rec["sequence"]) or not is_safe_int(rec["min_active_sequence"]):
        return None
    seq = rec["sequence"]
    min_seq = rec["min_active_sequence"]
    action = rec["action"]

    if seq == 0:
        if (
            prefix is not None
            or rec["previous"] is not None
            or action != "authorize"
            or min_seq != 0
        ):
            return None
        prev_tx = rec["previous_transition"]
        if gen == 0:
            if prev_tx is not None:
                return None
        else:
            if b64u_decode_canonical(prev_tx, 32) is None:
                return None
            if expected_tx_digest is not None and prev_tx != expected_tx_digest:
                return None
        base_min = 0
        auth_by_seq: dict[int, tuple[str, bytes, str]] = {}
        pub_by_id: dict[str, bytes] = {}
        revoked_pubs: frozenset[bytes] = frozenset()
        prev_recs: tuple[dict[str, object], ...] = ()
        prev_digs: tuple[str, ...] = ()
    else:
        if prefix is None or seq != len(prefix.records):
            return None
        if (
            rec["previous"] != prefix.digests[-1]
            or rec["previous_transition"] is not None
        ):
            return None
        base_min = prefix.min_active_sequence
        auth_by_seq = dict(prefix.auth_by_seq)
        pub_by_id = dict(prefix.pub_by_key_id)
        revoked_pubs = prefix.revoked_pubs
        prev_recs = prefix.records
        prev_digs = prefix.digests

    if action == "authorize":
        if rec["target_sequence"] is not None or not (base_min <= min_seq <= seq):
            return None
        kid = rec["key_id"]
        pub = b64u_decode_canonical(rec["public_key"], 32)
        kdig = rec["key_digest"]
        if (
            not isinstance(kid, str)
            or pub is None
            or b64u_decode_canonical(kdig, 32) is None
        ):
            return None
        expected_kdig = compute_key_digest(str(rec["server_name"]), kid, pub)
        if expected_kdig is None or kdig != expected_kdig:
            return None
        if kid in pub_by_id or pub in revoked_pubs:
            return None
        if kid in prior_gen_key_ids and prior_gen_key_ids[kid] != pub:
            return None
        auth_by_seq[seq] = (kid, pub, str(kdig))
        pub_by_id[kid] = pub
        return ChainStepState(
            prev_recs + (rec,),
            prev_digs + (rec_dig,),
            min_seq,
            auth_by_seq,
            pub_by_id,
            revoked_pubs,
        )

    if action == "cutoff":
        if seq == 0:
            return None
        if (
            rec["target_sequence"] is not None
            or rec["key_id"] is not None
            or rec["public_key"] is not None
            or rec["key_digest"] is not None
        ):
            return None
        if not (base_min < min_seq <= seq):
            return None
        return ChainStepState(
            prev_recs + (rec,),
            prev_digs + (rec_dig,),
            min_seq,
            auth_by_seq,
            pub_by_id,
            revoked_pubs,
        )

    if action == "revoke":
        if seq == 0 or rec["key_id"] is not None or rec["public_key"] is not None:
            return None
        if min_seq != base_min or not is_safe_int(rec["target_sequence"]):
            return None
        target = int(rec["target_sequence"])
        if not (0 <= target < seq) or target not in auth_by_seq:
            return None
        _, target_pub, target_kdig = auth_by_seq[target]
        if rec["key_digest"] != target_kdig:
            return None
        return ChainStepState(
            prev_recs + (rec,),
            prev_digs + (rec_dig,),
            min_seq,
            auth_by_seq,
            pub_by_id,
            revoked_pubs | {target_pub},
        )

    return None


# --- Receiver State Machine ---


class BindingState(str, Enum):
    ABSENT = "absent"
    ACTIVE = "active"
    FORKED = "forked"
    DISCONTINUOUS = "discontinuous"
    RETIRED = "retired"


class DnssecOutcome(str, Enum):
    SECURE = "secure"
    SECURE_NODATA = "secure_nodata"
    INSECURE = "insecure"
    BOGUS = "bogus"


def verify_incoming_transition_for_cold_gen(
    tx: object, target_binding: MasterBinding
) -> str | None:
    """Verify an incoming transition into a DNSSEC-anchored cold generation."""
    if not isinstance(tx, dict) or set(tx.keys()) != TX_SIGNED_KEYS:
        return None
    if tx["version"] != 1 or isinstance(tx["version"], bool):
        return None
    if (
        target_binding.status != "active"
        or target_binding.master_key is None
        or target_binding.generation == 0
    ):
        return None
    g = target_binding.generation
    if (
        tx["server_name"] != target_binding.server_name
        or tx["from_generation"] != g - 1
        or tx["to_generation"] != g
    ):
        return None
    from_pub = b64u_decode_canonical(tx["from_master_key"], 32)
    to_pub = b64u_decode_canonical(tx["to_master_key"], 32)
    if (
        from_pub is None
        or to_pub != target_binding.master_key
        or from_pub == to_pub
        or tx["to_next_master_commit"] != target_binding.next_master_commit
    ):
        return None
    new_sig = b64u_decode_canonical(tx["new_signature"], 64)
    if new_sig is None:
        return None
    body_bytes = canonical_json({k: tx[k] for k in TX_BODY_KEYS})
    if not ed25519_verify_zip215(to_pub, TAG_TX_NEW + body_bytes, new_sig):
        return None
    action = tx["action"]
    f_seq, f_dig = tx["final_sequence"], tx["final_record_digest"]
    if action == "rotate":
        if not (
            (f_seq is None and f_dig is None)
            or (
                is_safe_int(f_seq)
                and f_seq < MAX_RECORDS
                and b64u_decode_canonical(f_dig, 32) is not None
            )
        ):
            return None
        old_sig = b64u_decode_canonical(tx["old_signature"], 64)
        if old_sig is None or not ed25519_verify_zip215(
            from_pub, TAG_TX_OLD + body_bytes, old_sig
        ):
            return None
        return transition_digest(tx)
    if action == "recover":
        if tx["old_signature"] is not None or f_seq is not None or f_dig is not None:
            return None
        return transition_digest(tx)
    return None


def verify_record_signature_and_stateless_shape(
    rec: object, binding: MasterBinding
) -> tuple[dict[str, object], str] | None:
    """Validate a record's signature and local shape before chain linkage."""
    if not isinstance(rec, dict) or set(rec.keys()) != REC_SIGNED_KEYS:
        return None
    if rec["version"] != 1 or isinstance(rec["version"], bool):
        return None
    if binding.status != "active" or binding.master_key is None:
        return None
    if rec["server_name"] != binding.server_name:
        return None
    if (
        not is_safe_int(rec["master_generation"])
        or rec["master_generation"] != binding.generation
    ):
        return None
    if not is_safe_int(rec["sequence"]) or not is_safe_int(rec["min_active_sequence"]):
        return None
    seq = rec["sequence"]
    min_seq = rec["min_active_sequence"]
    if seq >= MAX_RECORDS or min_seq > seq:
        return None
    action = rec["action"]
    if seq == 0:
        if rec["previous"] is not None or action != "authorize" or min_seq != 0:
            return None
        if binding.generation == 0 and rec["previous_transition"] is not None:
            return None
        if (
            binding.generation > 0
            and b64u_decode_canonical(rec["previous_transition"], 32) is None
        ):
            return None
    elif (
        b64u_decode_canonical(rec["previous"], 32) is None
        or rec["previous_transition"] is not None
    ):
        return None

    if action == "authorize":
        if rec["target_sequence"] is not None:
            return None
        kid = rec["key_id"]
        pub = b64u_decode_canonical(rec["public_key"], 32)
        kdig = rec["key_digest"]
        if (
            not isinstance(kid, str)
            or pub is None
            or b64u_decode_canonical(kdig, 32) is None
        ):
            return None
        if compute_key_digest(binding.server_name, kid, pub) != kdig:
            return None
    elif action == "cutoff":
        if (
            seq == 0
            or min_seq == 0
            or rec["target_sequence"] is not None
            or rec["key_id"] is not None
            or rec["public_key"] is not None
            or rec["key_digest"] is not None
        ):
            return None
    elif action == "revoke":
        target = rec["target_sequence"]
        if (
            seq == 0
            or rec["key_id"] is not None
            or rec["public_key"] is not None
            or not is_safe_int(target)
            or not (0 <= target < seq)
            or b64u_decode_canonical(rec["key_digest"], 32) is None
        ):
            return None
    else:
        return None
    sig = b64u_decode_canonical(rec["signature"], 64)
    if sig is None:
        return None
    body_bytes = canonical_json({k: rec[k] for k in REC_BODY_KEYS})
    if not ed25519_verify_zip215(binding.master_key, TAG_ROT_SIG + body_bytes, sig):
        return None
    return rec, record_digest(rec)


@dataclass
class ReceiverOrigin:
    server_name: str
    state: BindingState = BindingState.ABSENT
    active_binding: MasterBinding | None = None
    bindings: dict[int, MasterBinding] = field(default_factory=dict)
    transitions: dict[int, tuple[str, dict[str, object]]] = field(default_factory=dict)
    validated_transitions: dict[
        int, dict[str, tuple[dict[str, object], MasterBinding]]
    ] = field(default_factory=dict)
    validated_pool: dict[int, dict[str, tuple[dict[str, object], ChainStepState]]] = (
        field(default_factory=dict)
    )
    orphan_pool: dict[int, dict[str, dict[str, object]]] = field(default_factory=dict)
    fork_proofs: list[tuple[int, int, str, str]] = field(default_factory=list)
    transition_fork_proofs: list[tuple[int, str, str]] = field(default_factory=list)
    tx_mismatch_proofs: list[tuple[int, str, str]] = field(default_factory=list)
    audit_anomalies: list[tuple[int, str]] = field(default_factory=list)
    crypto_discontinuous: bool = False
    prior_continuity_known: bool = True

    def observe_dns(
        self, outcome: DnssecOutcome, txt_records: list[str] | None = None
    ) -> None:
        if outcome == DnssecOutcome.BOGUS:
            return
        if outcome == DnssecOutcome.INSECURE:
            if self.state != BindingState.ABSENT:
                self.state = BindingState.DISCONTINUOUS
            return
        if outcome == DnssecOutcome.SECURE_NODATA:
            if self.state in (BindingState.ACTIVE, BindingState.FORKED):
                self.state = BindingState.DISCONTINUOUS
            return

        assert outcome == DnssecOutcome.SECURE
        try:
            rrset = parse_dns_rrset(txt_records or [])
        except ValueError:
            return
        if not rrset:
            self.observe_dns(DnssecOutcome.SECURE_NODATA)
            return

        top = rrset[-1]
        if self.state == BindingState.ABSENT:
            b = MasterBinding(
                self.server_name,
                top.generation,
                top.status,
                top.master_key,
                top.next_master_commit,
            )
            self.bindings[top.generation] = b
            self.active_binding = b
            self.prior_continuity_known = top.generation == 0
            self.state = (
                BindingState.RETIRED if top.status == "retired" else BindingState.ACTIVE
            )
            return

        assert self.active_binding is not None
        matching = [r for r in rrset if r.generation == self.active_binding.generation]
        if matching:
            cur = matching[0]
            if (
                cur.status == self.active_binding.status
                and cur.master_key == self.active_binding.master_key
                and cur.next_master_commit == self.active_binding.next_master_commit
            ):
                if (
                    self.state == BindingState.DISCONTINUOUS
                    and cur.status == "active"
                    and not self.crypto_discontinuous
                ):
                    self.state = BindingState.ACTIVE
                    self._promote_from_orphans(cur.generation)
                    self._recompute_active_or_forked()
                return
        self.state = BindingState.DISCONTINUOUS

    def operator_reset(self, dns_txt_records: list[str]) -> None:
        rrset = parse_dns_rrset(dns_txt_records)
        self.crypto_discontinuous = False
        self.transition_fork_proofs.clear()
        self.transitions.clear()
        self.validated_transitions.clear()
        if not rrset:
            self.state = BindingState.ABSENT
            self.active_binding = None
            self.bindings.clear()
            return
        top = rrset[-1]
        self.tx_mismatch_proofs = [
            p for p in self.tx_mismatch_proofs if p[0] != top.generation
        ]
        b = MasterBinding(
            self.server_name,
            top.generation,
            top.status,
            top.master_key,
            top.next_master_commit,
        )
        self.bindings = {top.generation: b}
        self.active_binding = b
        self.prior_continuity_known = False
        self.state = (
            BindingState.RETIRED if top.status == "retired" else BindingState.ACTIVE
        )
        if self.state == BindingState.ACTIVE:
            self._promote_from_orphans(top.generation)
            self._recompute_active_or_forked()

    def ingest_key_response_json(
        self,
        raw_payload: str | bytes,
        dns_outcome: DnssecOutcome | None = None,
        dns_txt: list[str] | None = None,
    ) -> tuple[bool, bool]:
        """Parse full key payload JSON; returns (payload_admissible_for_events, ext_ok)."""
        try:
            payload = parse_strict_json(raw_payload)
        except ValueError:
            return False, False
        if (
            not isinstance(payload, dict)
            or payload.get("server_name") != self.server_name
        ):
            return False, False
        has_stable = "rotation_history" in payload
        has_unstable = "tk.nutra.msc4499.rotation_history" in payload
        if not has_stable and not has_unstable:
            return True, False
        if has_stable and has_unstable:
            if canonical_json(payload["rotation_history"]) != canonical_json(
                payload["tk.nutra.msc4499.rotation_history"]
            ):
                return True, False
        ext = (
            payload["rotation_history"]
            if has_stable
            else payload["tk.nutra.msc4499.rotation_history"]
        )
        return True, self.ingest_extension(
            ext, dns_outcome=dns_outcome, dns_txt=dns_txt
        )

    def ingest_extension(
        self,
        ext_raw: object,
        dns_outcome: DnssecOutcome | None = None,
        dns_txt: list[str] | None = None,
    ) -> bool:
        if not isinstance(ext_raw, dict):
            return False
        if len(canonical_json(ext_raw)) > MAX_EXTENSION_BYTES:
            return False
        if set(ext_raw.keys()) != {"version", "master_transitions", "records"}:
            return False
        if ext_raw["version"] != 1 or isinstance(ext_raw["version"], bool):
            return False
        tx_list = ext_raw["master_transitions"]
        rec_list = ext_raw["records"]
        if (
            not isinstance(tx_list, list)
            or not isinstance(rec_list, list)
            or len(tx_list) > MAX_TRANSITIONS
            or len(rec_list) > MAX_RECORDS
        ):
            return False

        dns_rrset: list[DnsRecord] = []
        if dns_outcome == DnssecOutcome.SECURE and dns_txt is not None:
            try:
                dns_rrset = parse_dns_rrset(dns_txt)
            except ValueError:
                dns_rrset = []

        if self.active_binding is not None and self.state in (
            BindingState.ACTIVE,
            BindingState.FORKED,
            BindingState.DISCONTINUOUS,
        ):
            self._process_transitions(tx_list, dns_rrset)

        if self.active_binding is not None and self.state in (
            BindingState.ACTIVE,
            BindingState.FORKED,
            BindingState.DISCONTINUOUS,
        ):
            g = self.active_binding.generation
            for r in rec_list:
                self._stage_candidate_record(r)
            self._promote_from_orphans(g)
            self._prune_orphans(g)
            self._recompute_active_or_forked()
        return True

    def _record_transition_fork(self, fg: int, d0: str, d1: str) -> None:
        proof = (fg, d0, d1)
        if proof not in self.transition_fork_proofs:
            self.transition_fork_proofs.append(proof)
        self.transitions.pop(fg, None)
        self.crypto_discontinuous = True
        self.state = BindingState.DISCONTINUOUS

    def _revalidate_roots_against_incoming_tx(self, gen: int, expected_tx: str) -> None:
        vpool = self.validated_pool.get(gen, {})
        bad_roots = [
            rdig
            for rdig, (rec, _) in vpool.items()
            if rec["sequence"] == 0 and rec["previous_transition"] != expected_tx
        ]
        if not bad_roots:
            return
        for rdig in bad_roots:
            proof = (gen, rdig, expected_tx)
            if proof not in self.tx_mismatch_proofs:
                self.tx_mismatch_proofs.append(proof)
        for rdig in [d for d, (_, st) in vpool.items() if st.digests[0] in bad_roots]:
            del vpool[rdig]
        self.crypto_discontinuous = True
        self.state = BindingState.DISCONTINUOUS

    def _process_transitions(
        self, tx_list: list[object], dns_rrset: list[DnsRecord]
    ) -> None:
        assert self.active_binding is not None
        if self.transition_fork_proofs:
            self.crypto_discontinuous = True
            self.state = BindingState.DISCONTINUOUS
            return

        g_cur = self.active_binding.generation

        # 1. Cold-bootstrap incoming transition check when g_cur - 1 was never anchored
        if (
            g_cur > 0
            and (g_cur - 1) not in self.bindings
            and self.active_binding.status == "active"
        ):
            vt_cold = self.validated_transitions.setdefault(g_cur - 1, {})
            for item in tx_list:
                tdig_in = verify_incoming_transition_for_cold_gen(
                    item, self.active_binding
                )
                if tdig_in is None:
                    continue
                assert isinstance(item, dict)
                if tdig_in not in vt_cold and len(vt_cold) < 2:
                    vt_cold[tdig_in] = (item, self.active_binding)
            if len(vt_cold) >= 2:
                digs = sorted(vt_cold.keys())
                self._record_transition_fork(g_cur - 1, digs[0], digs[1])
                return
            if len(vt_cold) == 1:
                tdig_in, (tx_in, _) = next(iter(vt_cold.items()))
                self.transitions[g_cur - 1] = (tdig_in, tx_in)
                self._revalidate_roots_against_incoming_tx(g_cur, tdig_in)

        # 2. Check all cached bindings for order-independent transition equivocation
        for item in tx_list:
            if not isinstance(item, dict):
                continue
            fg_val = item.get("from_generation")
            if not is_safe_int(fg_val) or fg_val not in self.bindings:
                continue
            nxt = verify_transition(item, self.bindings[fg_val])
            if nxt is None:
                continue
            tdig = transition_digest(item)
            vt = self.validated_transitions.setdefault(fg_val, {})
            if tdig not in vt and len(vt) < 2:
                vt[tdig] = (item, nxt)
            if len(vt) >= 2:
                digs = sorted(vt.keys())
                self._record_transition_fork(fg_val, digs[0], digs[1])
                return

        # 3. Walk forward unambiguously from active_binding, detecting multi-hop forks
        cur = self.active_binding
        staged: list[tuple[int, str, dict[str, object], MasterBinding]] = []
        needs_active_dns = self.state == BindingState.DISCONTINUOUS
        needs_retired_dns = False

        while cur.status == "active":
            fg = cur.generation
            vt = dict(self.validated_transitions.get(fg, {}))
            for item in tx_list:
                if not isinstance(item, dict) or item.get("from_generation") != fg:
                    continue
                nxt = verify_transition(item, cur)
                if nxt is None:
                    continue
                tdig = transition_digest(item)
                if tdig not in vt and len(vt) < 2:
                    vt[tdig] = (item, nxt)
            if vt:
                self.validated_transitions[fg] = vt
            if len(vt) >= 2:
                digs = sorted(vt.keys())
                self._record_transition_fork(fg, digs[0], digs[1])
                return
            if not vt:
                break
            tdig, (item, nxt) = next(iter(vt.items()))
            if item["action"] == "recover":
                needs_active_dns = True
            if item["action"] == "retire":
                needs_retired_dns = True
            staged.append((fg, tdig, item, nxt))
            cur = nxt
            if len(staged) > MAX_TRANSITIONS:
                return

        if not staged:
            return

        terminal = staged[-1][3]
        if needs_retired_dns:
            if not any(
                r.generation == terminal.generation and r.status == "retired"
                for r in dns_rrset
            ):
                return
        elif needs_active_dns:
            if not any(
                r.generation == terminal.generation
                and r.status == "active"
                and r.master_key == terminal.master_key
                and r.next_master_commit == terminal.next_master_commit
                for r in dns_rrset
            ):
                return

        for fg, tdig, item, nxt in staged:
            self.transitions[fg] = (tdig, item)
            f_dig = item["final_record_digest"]
            if isinstance(f_dig, str) and fg in self.validated_pool:
                pinned = self.validated_pool[fg].get(f_dig)
                for rdig in self.validated_pool[fg]:
                    if pinned is None or rdig not in pinned[1].digests:
                        self.audit_anomalies.append((fg, rdig))
            if nxt.status == "active":
                self.bindings[nxt.generation] = nxt

        self.active_binding = terminal
        if terminal.status == "retired":
            self.crypto_discontinuous = False
            self.state = BindingState.RETIRED
            return

        incoming = self.transitions.get(terminal.generation - 1)
        if incoming is not None:
            self._revalidate_roots_against_incoming_tx(terminal.generation, incoming[0])
        if any(p[0] == terminal.generation for p in self.tx_mismatch_proofs):
            self.crypto_discontinuous = True
            self.state = BindingState.DISCONTINUOUS
        else:
            self.crypto_discontinuous = False
            self.state = BindingState.ACTIVE

    def _stage_candidate_record(self, rec_obj: object) -> None:
        assert self.active_binding is not None
        g = self.active_binding.generation
        checked = verify_record_signature_and_stateless_shape(
            rec_obj, self.active_binding
        )
        if checked is None:
            return
        rec, rdig = checked
        if rdig in self.validated_pool.get(g, {}) or rdig in self.orphan_pool.get(
            g, {}
        ):
            return
        self.orphan_pool.setdefault(g, {})[rdig] = rec

    def _prior_linked_keys(self, target_gen: int) -> dict[str, bytes]:
        chain_gens: list[int] = []
        g = target_gen - 1
        while g >= 0 and g in self.transitions:
            chain_gens.append(g)
            g -= 1
        out: dict[str, bytes] = {}
        for gen_idx in reversed(chain_gens):
            vpool = self.validated_pool.get(gen_idx, {})
            chains = self._maximal_chains(gen_idx)
            if len(chains) == 1:
                out.update(chains[0].pub_by_key_id)
            elif len(chains) >= 2:
                min_len = min(len(c.digests) for c in chains)
                d = 0
                while d < min_len and len({c.digests[d] for c in chains}) == 1:
                    d += 1
                if d > 0:
                    out.update(vpool[chains[0].digests[d - 1]][1].pub_by_key_id)
        return out

    def _promote_from_orphans(self, gen: int) -> None:
        opool = self.orphan_pool.setdefault(gen, {})
        vpool = self.validated_pool.setdefault(gen, {})
        expected_tx = (
            self.transitions[gen - 1][0] if (gen - 1) in self.transitions else None
        )
        prior_keys = self._prior_linked_keys(gen)

        if expected_tx is not None:
            self._revalidate_roots_against_incoming_tx(gen, expected_tx)

        for rdig in sorted([d for d, r in opool.items() if r["sequence"] == 0]):
            rec = opool.pop(rdig)
            if expected_tx is not None and rec["previous_transition"] != expected_tx:
                proof = (gen, rdig, expected_tx)
                if proof not in self.tx_mismatch_proofs:
                    self.tx_mismatch_proofs.append(proof)
                self.crypto_discontinuous = True
                self.state = BindingState.DISCONTINUOUS
                continue
            st = advance_chain_step(rec, rdig, None, gen, expected_tx, prior_keys)
            if st is None:
                continue
            if sum(1 for r, _ in vpool.values() if r["sequence"] == 0) < 2:
                vpool[rdig] = (rec, st)

        progress = True
        while progress:
            progress = False
            for rdig in sorted(list(opool.keys())):
                rec = opool[rdig]
                parent_dig = str(rec["previous"])
                if parent_dig not in vpool:
                    continue
                opool.pop(rdig)
                parent_rec, parent_st = vpool[parent_dig]
                seq = rec["sequence"]
                if not is_safe_int(seq) or parent_rec["sequence"] != seq - 1:
                    continue
                st = advance_chain_step(
                    rec, rdig, parent_st, gen, expected_tx, prior_keys
                )
                if st is None:
                    continue
                if sum(1 for r, _ in vpool.values() if r["sequence"] == seq) < 2:
                    vpool[rdig] = (rec, st)
                    progress = True

    def _prune_orphans(self, gen: int) -> None:
        opool = self.orphan_pool.get(gen, {})
        if len(opool) <= MAX_ORPHANS:
            return
        orphans: list[tuple[int, int, str]] = []
        for digest, rec in opool.items():
            master_generation = rec["master_generation"]
            sequence = rec["sequence"]
            assert is_safe_int(master_generation) and is_safe_int(sequence)
            orphans.append((master_generation, sequence, digest))
        orphans.sort(key=lambda x: (x[0], x[1], x[2]))
        while len(orphans) > MAX_ORPHANS:
            min_gs = (orphans[0][0], orphans[0][1])
            candidates = [x for x in orphans if (x[0], x[1]) == min_gs]
            victim = max(candidates, key=lambda x: x[2])
            orphans.remove(victim)
            del opool[victim[2]]

    def _maximal_chains(self, gen: int) -> list[ChainStepState]:
        vpool = self.validated_pool.get(gen, {})
        if not vpool:
            return []
        parents_with_children = {
            str(rec["previous"])
            for rec, _ in vpool.values()
            if rec["previous"] is not None
        }
        return [
            st
            for rdig, (_, st) in sorted(vpool.items())
            if rdig not in parents_with_children
        ]

    def _resolve_active_prefix(self) -> ChainStepState | None:
        if self.active_binding is None:
            return None
        g = self.active_binding.generation
        vpool = self.validated_pool.get(g, {})
        chains = self._maximal_chains(g)
        if not chains:
            return None
        if len(chains) == 1:
            return chains[0]

        min_len = min(len(c.digests) for c in chains)
        d = 0
        while d < min_len and len({c.digests[d] for c in chains}) == 1:
            d += 1
        div_digs = sorted({c.digests[d] for c in chains if len(c.digests) > d})
        if len(div_digs) >= 2:
            proof = (g, d, div_digs[0], div_digs[1])
            if proof not in self.fork_proofs:
                self.fork_proofs.append(proof)
        if d == 0:
            return None
        return vpool[chains[0].digests[d - 1]][1]

    def _recompute_active_or_forked(self) -> None:
        if self.active_binding is None or self.state not in (
            BindingState.ACTIVE,
            BindingState.FORKED,
        ):
            return
        g = self.active_binding.generation
        chains = self._maximal_chains(g)
        if len(chains) >= 2:
            self.state = BindingState.FORKED
            self._resolve_active_prefix()
        elif any(p[0] == g for p in self.fork_proofs):
            self.state = BindingState.FORKED
        else:
            self.state = BindingState.ACTIVE

    def request_allowed(
        self,
        key_id: str,
        pubkey_bytes: bytes,
        live_verify_keys: dict[str, bytes],
        expired_ts_by_pub: dict[bytes, int] | None = None,
        now_ms: int = 0,
    ) -> bool:
        if live_verify_keys.get(key_id) != pubkey_bytes:
            return False
        if expired_ts_by_pub and pubkey_bytes in expired_ts_by_pub:
            if now_ms > expired_ts_by_pub[pubkey_bytes]:
                return False
        if self.state in (BindingState.ABSENT, BindingState.RETIRED):
            return True
        if self.state == BindingState.DISCONTINUOUS:
            return False
        prefix = self._resolve_active_prefix()
        if prefix is None:
            return False
        return (key_id, pubkey_bytes) in prefix.active_keys()

    @staticmethod
    def event_allowed_msc4499(
        event_ts: int,
        pubkey_bytes: bytes,
        admitted_candidates: dict[bytes, tuple[int | None, int | None]],
    ) -> bool:
        """MSC4499 event eligibility (verify_until_ts, expired_ts) is unaffected by Appendix A."""
        if pubkey_bytes not in admitted_candidates:
            return False
        valid_until_ts, expired_ts = admitted_candidates[pubkey_bytes]
        if expired_ts is not None:
            return event_ts <= expired_ts
        return valid_until_ts is not None and valid_until_ts >= event_ts


# --- Builders for Signed Test Objects ---


def make_seed(byte_val: int) -> bytes:
    return bytes([byte_val]) * 32


def sign_record(
    master_seed: bytes,
    server_name: str,
    gen: int,
    seq: int,
    previous: str | None,
    action: str,
    min_active_sequence: int,
    *,
    previous_transition: str | None = None,
    target_sequence: int | None = None,
    key_id: str | None = None,
    online_pub: bytes | None = None,
    revoke_key_digest: str | None = None,
) -> dict[str, object]:
    if action == "authorize":
        assert key_id is not None and online_pub is not None
        pub_s: str | None = b64u_encode(online_pub)
        kdig: str | None = compute_key_digest(server_name, key_id, online_pub)
    elif action == "cutoff":
        pub_s, kdig = None, None
    elif action == "revoke":
        pub_s, kdig = None, revoke_key_digest
    else:
        raise ValueError(action)

    body: dict[str, object] = {
        "version": 1,
        "server_name": server_name,
        "master_generation": gen,
        "sequence": seq,
        "previous": previous,
        "previous_transition": previous_transition,
        "action": action,
        "min_active_sequence": min_active_sequence,
        "target_sequence": target_sequence,
        "key_id": key_id,
        "public_key": pub_s,
        "key_digest": kdig,
    }
    sig = ed25519_sign(master_seed, TAG_ROT_SIG + canonical_json(body))
    return {**body, "signature": b64u_encode(sig)}


def sign_transition(
    server_name: str,
    action: str,
    from_gen: int,
    to_gen: int | None,
    old_seed: bytes | None,
    old_pub: bytes,
    new_seed: bytes,
    next_next_pub: bytes | None,
    final_seq: int | None = None,
    final_dig: str | None = None,
) -> dict[str, object]:
    new_pub = ed25519_pubkey(new_seed)
    body: dict[str, object] = {
        "version": 1,
        "server_name": server_name,
        "action": action,
        "from_generation": from_gen,
        "to_generation": to_gen,
        "from_master_key": b64u_encode(old_pub),
        "to_master_key": b64u_encode(new_pub),
        "to_next_master_commit": (
            master_commit(next_next_pub) if next_next_pub is not None else None
        ),
        "final_sequence": final_seq,
        "final_record_digest": final_dig,
    }
    wire = canonical_json(body)
    old_sig = (
        b64u_encode(ed25519_sign(old_seed, TAG_TX_OLD + wire))
        if old_seed is not None
        else None
    )
    new_sig = b64u_encode(ed25519_sign(new_seed, TAG_TX_NEW + wire))
    return {**body, "old_signature": old_sig, "new_signature": new_sig}


def fmt_dns_active(gen: int, master_pub: bytes, next_pub: bytes) -> str:
    return (
        f"v=matrix-key-v1; gen={gen}; status=active; "
        f"key={b64u_encode(master_pub)}; next={master_commit(next_pub)}"
    )


# --- Conformance Suite (H1-H28) ---


def run_suite() -> None:
    srv = "example.org"
    m0_s, m1_s, m2_s = make_seed(0x01), make_seed(0x02), make_seed(0x03)
    m3_s = make_seed(0x04)
    m0_p, m1_p, m2_p, m3_p = (
        ed25519_pubkey(m0_s),
        ed25519_pubkey(m1_s),
        ed25519_pubkey(m2_s),
        ed25519_pubkey(m3_s),
    )
    k0_p = ed25519_pubkey(make_seed(0x11))
    k1_p = ed25519_pubkey(make_seed(0x12))
    k2_p = ed25519_pubkey(make_seed(0x13))
    kevil_p = ed25519_pubkey(make_seed(0xEE))

    # H22: Verify exact 00FC Appendix A.1 seed public keys and ZIP-215 edge cases
    assert (
        m0_p.hex() == "8a88e3dd7409f195fd52db2d3cba5d72ca6709bf1d94121bf3748801b40f6f5c"
    )
    assert (
        m1_p.hex() == "8139770ea87d175f56a35466c34c7ecccb8d8a91b4ee37a25df60f5b8fc9b394"
    )
    assert (
        m2_p.hex() == "ed4928c628d1c2c6eae90338905995612959273a5c63f93636c14614ac8737d1"
    )
    assert (
        m3_p.hex() == "ca93ac1705187071d67b83c7ff0efe8108e8ec4530575d7726879333dbdabe7c"
    )
    # ZIP-215 torsion point T_2 = (0, -1): [8]T_2 == O accepts with S=0 even when k is even
    t2_bytes = (P_ED - 1).to_bytes(32, "little")
    assert ed25519_verify_zip215(t2_bytes, b"zip215-torsion", t2_bytes + b"\x00" * 32)
    # Non-canonical y = P_ED + 1 (< 2^255) decodes to identity (0, 1) under ZIP-215
    noncanon_id = (P_ED + 1).to_bytes(32, "little")
    assert ed25519_verify_zip215(noncanon_id, b"zip215-y", noncanon_id + b"\x00" * 32)
    # Non-canonical scalar S == L_ED is rejected
    assert not ed25519_verify_zip215(
        noncanon_id, b"zip215-s", noncanon_id + L_ED.to_bytes(32, "little")
    )

    # H1: No DNS record or Insecure DNS keeps state ABSENT
    r = ReceiverOrigin(srv)
    r.observe_dns(DnssecOutcome.INSECURE, [fmt_dns_active(0, m0_p, m1_p)])
    assert r.state == BindingState.ABSENT
    assert r.request_allowed("ed25519:0", k0_p, {"ed25519:0": k0_p})

    # H2 & H3: Secure gen=0 bootstrap + overlapping keys k0, k1 (min_active_sequence=0)
    r = ReceiverOrigin(srv)
    dns0 = [fmt_dns_active(0, m0_p, m1_p)]
    r.observe_dns(DnssecOutcome.SECURE, dns0)
    assert r.state == BindingState.ACTIVE
    # H7: Stripped / missing rotation_history while ACTIVE rejects X-Matrix!
    assert not r.request_allowed("ed25519:0", k0_p, {"ed25519:0": k0_p})

    rec0 = sign_record(
        m0_s, srv, 0, 0, None, "authorize", 0, key_id="ed25519:0", online_pub=k0_p
    )
    rec1 = sign_record(
        m0_s,
        srv,
        0,
        1,
        record_digest(rec0),
        "authorize",
        0,
        key_id="ed25519:1",
        online_pub=k1_p,
    )
    assert r.ingest_extension(
        {"version": 1, "master_transitions": [], "records": [rec0, rec1]}
    )
    live01 = {"ed25519:0": k0_p, "ed25519:1": k1_p}
    assert r.request_allowed("ed25519:0", k0_p, live01)
    assert r.request_allowed("ed25519:1", k1_p, live01)

    # H6: Compromised online key injects unrecorded kevil -> rejected for X-Matrix, ok for events
    assert not r.request_allowed("ed25519:evil", kevil_p, {"ed25519:evil": kevil_p})
    assert r.event_allowed_msc4499(1000, kevil_p, {kevil_p: (2000, None)})

    # H4 & H8: Cutoff raises floor to 1 -> k0 rejected even on stale live payload; events still ok
    rec2_cut = sign_record(m0_s, srv, 0, 2, record_digest(rec1), "cutoff", 1)
    assert r.ingest_extension(
        {"version": 1, "master_transitions": [], "records": [rec0, rec1, rec2_cut]}
    )
    assert not r.request_allowed("ed25519:0", k0_p, {"ed25519:0": k0_p})
    assert r.request_allowed("ed25519:1", k1_p, {"ed25519:1": k1_p})
    assert r.event_allowed_msc4499(1500, k0_p, {k0_p: (2000, 1800)})

    # H5: Immediate cutoff on authorize (min_active_sequence == sequence == 3)
    rec3_imm = sign_record(
        m0_s,
        srv,
        0,
        3,
        record_digest(rec2_cut),
        "authorize",
        3,
        key_id="ed25519:2",
        online_pub=k2_p,
    )
    assert r.ingest_extension(
        {
            "version": 1,
            "master_transitions": [],
            "records": [rec0, rec1, rec2_cut, rec3_imm],
        }
    )
    assert not r.request_allowed("ed25519:1", k1_p, {"ed25519:1": k1_p})
    assert r.request_allowed("ed25519:2", k2_p, {"ed25519:2": k2_p})

    # H12: Compromised M0 tries rotate with wrong next key or retire without M1 -> rejected
    bad_tx = sign_transition(
        srv,
        "rotate",
        0,
        1,
        m0_s,
        m0_p,
        make_seed(0x99),
        m2_p,
        3,
        record_digest(rec3_imm),
    )
    r.ingest_extension({"version": 1, "master_transitions": [bad_tx], "records": []})
    assert r.active_binding is not None and r.active_binding.generation == 0

    # H9: Planned rotate gen 0 -> 1 (accepted before DNS TTL update), carrying over ed25519:2
    tx01 = sign_transition(
        srv, "rotate", 0, 1, m0_s, m0_p, m1_s, m2_p, 3, record_digest(rec3_imm)
    )
    g1_r0 = sign_record(
        m1_s,
        srv,
        1,
        0,
        None,
        "authorize",
        0,
        previous_transition=transition_digest(tx01),
        key_id="ed25519:2",
        online_pub=k2_p,
    )
    assert r.ingest_extension(
        {"version": 1, "master_transitions": [tx01], "records": [g1_r0]}
    )
    assert r.active_binding.generation == 1 and r.state == BindingState.ACTIVE
    assert r.request_allowed("ed25519:2", k2_p, {"ed25519:2": k2_p})
    # Cross-generation reuse of ed25519:2 with DIFFERENT key bytes must be rejected
    g1_bad_reuse = sign_record(
        m1_s,
        srv,
        1,
        1,
        record_digest(g1_r0),
        "authorize",
        0,
        key_id="ed25519:2",
        online_pub=k0_p,
    )
    r.ingest_extension(
        {"version": 1, "master_transitions": [], "records": [g1_r0, g1_bad_reuse]}
    )
    assert r.state == BindingState.ACTIVE  # Invalid record ignored, not admitted

    # H10 & H11: recover requires DNSSEC corroboration; recovers even from FORKED state
    f = ReceiverOrigin(srv)
    f.observe_dns(DnssecOutcome.SECURE, dns0)
    f_b1 = sign_record(
        m0_s,
        srv,
        0,
        1,
        record_digest(rec0),
        "authorize",
        0,
        key_id="ed25519:evil",
        online_pub=kevil_p,
    )
    f.ingest_extension(
        {"version": 1, "master_transitions": [], "records": [rec0, rec1, f_b1]}
    )
    # H13a: Fork at s=1 -> state is FORKED, AND request_allowed STILL admits k0 at prefix s=0!
    assert f.state == BindingState.FORKED
    assert f.request_allowed("ed25519:0", k0_p, {"ed25519:0": k0_p})
    assert not f.request_allowed("ed25519:1", k1_p, {"ed25519:1": k1_p})
    assert not f.request_allowed("ed25519:evil", kevil_p, {"ed25519:evil": kevil_p})

    tx_rec01 = sign_transition(srv, "recover", 0, 1, None, m0_p, m1_s, m2_p)
    # H11: Without DNSSEC gen=1 corroboration, recover is rejected!
    f.ingest_extension({"version": 1, "master_transitions": [tx_rec01], "records": []})
    assert f.active_binding is not None and f.active_binding.generation == 0
    # H10: With DNSSEC gen=1 corroboration, recover advances to gen=1 ACTIVE!
    dns1 = [fmt_dns_active(1, m1_p, m2_p)]
    g1_rec_r0 = sign_record(
        m1_s,
        srv,
        1,
        0,
        None,
        "authorize",
        0,
        previous_transition=transition_digest(tx_rec01),
        key_id="ed25519:10",
        online_pub=k1_p,
    )
    f.ingest_extension(
        {"version": 1, "master_transitions": [tx_rec01], "records": [g1_rec_r0]},
        dns_outcome=DnssecOutcome.SECURE,
        dns_txt=dns1,
    )
    assert f.state == BindingState.ACTIVE and f.active_binding.generation == 1
    assert f.request_allowed("ed25519:10", k1_p, {"ed25519:10": k1_p})

    # H13b: Fork at sequence == 0 fails closed completely!
    z = ReceiverOrigin(srv)
    z.observe_dns(DnssecOutcome.SECURE, dns0)
    rec0_alt = sign_record(
        m0_s, srv, 0, 0, None, "authorize", 0, key_id="ed25519:alt", online_pub=kevil_p
    )
    z.ingest_extension(
        {"version": 1, "master_transitions": [], "records": [rec0, rec0_alt]}
    )
    assert z.state == BindingState.FORKED
    assert not z.request_allowed("ed25519:0", k0_p, {"ed25519:0": k0_p})
    assert not z.request_allowed("ed25519:alt", kevil_p, {"ed25519:alt": kevil_p})

    # H14: Clean retire requires M1 (opening C0) + DNSSEC status=retired; later NODATA stays RETIRED
    ret = ReceiverOrigin(srv)
    ret.observe_dns(DnssecOutcome.SECURE, dns0)
    ret.ingest_extension({"version": 1, "master_transitions": [], "records": [rec0]})
    tx_ret = sign_transition(
        srv, "retire", 0, None, None, m0_p, m1_s, None, 0, record_digest(rec0)
    )
    ret.ingest_extension(
        {"version": 1, "master_transitions": [tx_ret], "records": []},
        dns_outcome=DnssecOutcome.SECURE_NODATA,
    )
    assert ret.state == BindingState.ACTIVE  # NODATA alone cannot authorize retire!
    ret.ingest_extension(
        {"version": 1, "master_transitions": [tx_ret], "records": []},
        dns_outcome=DnssecOutcome.SECURE,
        dns_txt=["v=matrix-key-v1; gen=0; status=retired"],
    )
    assert ret.state == BindingState.RETIRED
    ret.observe_dns(DnssecOutcome.SECURE_NODATA)
    assert ret.state == BindingState.RETIRED
    assert ret.request_allowed("ed25519:legacy", kevil_p, {"ed25519:legacy": kevil_p})

    # H15 & H16: Bogus preserves ACTIVE; unannounced NODATA/Insecure -> DISCONTINUOUS (fails closed)
    disc = ReceiverOrigin(srv)
    disc.observe_dns(DnssecOutcome.SECURE, dns0)
    disc.ingest_extension({"version": 1, "master_transitions": [], "records": [rec0]})
    disc.observe_dns(DnssecOutcome.BOGUS)
    assert disc.state == BindingState.ACTIVE
    disc.observe_dns(DnssecOutcome.SECURE_NODATA)
    assert disc.state == BindingState.DISCONTINUOUS
    assert not disc.request_allowed("ed25519:0", k0_p, {"ed25519:0": k0_p})
    disc.observe_dns(
        DnssecOutcome.SECURE, dns0
    )  # Restoring expected DNSSEC binding recovers
    assert disc.state == BindingState.ACTIVE
    assert disc.request_allowed("ed25519:0", k0_p, {"ed25519:0": k0_p})
    disc.observe_dns(DnssecOutcome.INSECURE)
    assert disc.state == BindingState.DISCONTINUOUS
    disc.operator_reset(dns1)
    assert disc.state == BindingState.ACTIVE and disc.active_binding.generation == 1

    # H17: Port-scoped DNS owner names, IP-literal rejection, dual-TXT rollover, TTL clamping
    assert dns_owner_name("example.org") == "_matrix-key.example.org."
    assert dns_owner_name("example.org:8448") == "_8448._matrix-key.example.org."
    assert clamp_dns_ttl(5) == 60 and clamp_dns_ttl(999_999) == 86_400
    dual = parse_dns_rrset([dns1[0], dns0[0]])
    assert [d.generation for d in dual] == [0, 1]
    for ip_lit in ("192.0.2.1", "[2001:db8::1]:8448"):
        try:
            dns_owner_name(ip_lit)
            raise AssertionError("IP literal accepted for DNS owner")
        except ValueError:
            pass

    # H18: Strict JSON / base64url / range / schema negative checks
    for bad_json in ('{"a":1,"a":2}', '{"v":1.0}', '{"v":1e3}', '{"v":NaN}'):
        try:
            parse_strict_json(bad_json)
            raise AssertionError(f"accepted bad JSON: {bad_json}")
        except ValueError:
            pass
    assert (
        not is_safe_int(True) and not is_safe_int(SAFE_MAX + 1) and not is_safe_int(-1)
    )
    assert b64u_decode_canonical("A" * 42 + "B", 32) is None  # non-zero trailing bits
    assert b64u_decode_canonical("A" * 43 + "=", 32) is None  # padding rejected

    # H19: Per-key revoke in 3-key overlap + block re-authorizing revoked pubkey bytes
    rv = ReceiverOrigin(srv)
    rv.observe_dns(DnssecOutcome.SECURE, dns0)
    r_a0 = sign_record(
        m0_s, srv, 0, 0, None, "authorize", 0, key_id="ed25519:0", online_pub=k0_p
    )
    r_a1 = sign_record(
        m0_s,
        srv,
        0,
        1,
        record_digest(r_a0),
        "authorize",
        0,
        key_id="ed25519:1",
        online_pub=k1_p,
    )
    r_a2 = sign_record(
        m0_s,
        srv,
        0,
        2,
        record_digest(r_a1),
        "authorize",
        0,
        key_id="ed25519:2",
        online_pub=k2_p,
    )
    r_rev1 = sign_record(
        m0_s,
        srv,
        0,
        3,
        record_digest(r_a2),
        "revoke",
        0,
        target_sequence=1,
        revoke_key_digest=str(r_a1["key_digest"]),
    )
    # Attempt to sneak revoked k1_p back in under a brand-new key_id ed25519:99!
    r_sneak = sign_record(
        m0_s,
        srv,
        0,
        4,
        record_digest(r_rev1),
        "authorize",
        0,
        key_id="ed25519:99",
        online_pub=k1_p,
    )
    rv.ingest_extension(
        {
            "version": 1,
            "master_transitions": [],
            "records": [r_a0, r_a1, r_a2, r_rev1, r_sneak],
        }
    )
    live_all = {
        "ed25519:0": k0_p,
        "ed25519:1": k1_p,
        "ed25519:2": k2_p,
        "ed25519:99": k1_p,
    }
    assert rv.request_allowed("ed25519:0", k0_p, live_all)
    assert not rv.request_allowed("ed25519:1", k1_p, live_all)
    assert rv.request_allowed("ed25519:2", k2_p, live_all)
    assert not rv.request_allowed("ed25519:99", k1_p, live_all)

    # H20: Exhaustive 24-permutation arrival test (orphans + cutoff + fork at s=1)
    # Branch A: r_a0 (s=0) -> r_a1 (s=1) -> cut_a2 (s=2, min_active=1)
    # Branch B: r_a0 (s=0) -> cut_b1 (s=1, cutoff min_active=1! Fork between authorize & cutoff!)
    cut_a2 = sign_record(m0_s, srv, 0, 2, record_digest(r_a1), "cutoff", 1)
    cut_b1 = sign_record(m0_s, srv, 0, 1, record_digest(r_a0), "cutoff", 1)
    bundle = [r_a0, r_a1, cut_a2, cut_b1]
    # Check orphan isolation first: delivering only cut_a2 (seq 2) without seq 0..1 admits nothing
    orphan_only = ReceiverOrigin(srv)
    orphan_only.observe_dns(DnssecOutcome.SECURE, dns0)
    orphan_only.ingest_extension(
        {"version": 1, "master_transitions": [], "records": [cut_a2]}
    )
    assert not orphan_only.request_allowed("ed25519:0", k0_p, live_all)
    for perm in itertools.permutations(bundle):
        po = ReceiverOrigin(srv)
        po.observe_dns(DnssecOutcome.SECURE, dns0)
        for item in perm:
            po.ingest_extension(
                {"version": 1, "master_transitions": [], "records": [item]}
            )
        assert po.state == BindingState.FORKED
        # Frozen at s=0 (before divergence at s=1): neither cut_a2 nor cut_b1 cuts off k0!
        assert po.request_allowed("ed25519:0", k0_p, live_all)
        assert not po.request_allowed("ed25519:1", k1_p, live_all)

    # H21: Cold bootstrap at gen=2 (requires non-null previous_transition) + multi-hop 0->1->2
    dns2 = [fmt_dns_active(2, m2_p, m3_p)]
    tx12 = sign_transition(srv, "rotate", 1, 2, m1_s, m1_p, m2_s, m3_p)
    g2_null_pt = sign_record(
        m2_s,
        srv,
        2,
        0,
        None,
        "authorize",
        0,
        previous_transition=None,
        key_id="ed25519:20",
        online_pub=k2_p,
    )
    g2_good = sign_record(
        m2_s,
        srv,
        2,
        0,
        None,
        "authorize",
        0,
        previous_transition=transition_digest(tx12),
        key_id="ed25519:20",
        online_pub=k2_p,
    )
    cold = ReceiverOrigin(srv)
    cold.observe_dns(DnssecOutcome.SECURE, dns2)
    assert not cold.prior_continuity_known
    cold.ingest_extension(
        {"version": 1, "master_transitions": [], "records": [g2_null_pt]}
    )
    assert not cold.request_allowed(
        "ed25519:20", k2_p, {"ed25519:20": k2_p}
    )  # null rejected!
    cold.ingest_extension(
        {"version": 1, "master_transitions": [], "records": [g2_good]}
    )
    assert cold.request_allowed("ed25519:20", k2_p, {"ed25519:20": k2_p})

    hop = ReceiverOrigin(srv)
    hop.observe_dns(DnssecOutcome.SECURE, dns0)
    hop.ingest_extension(
        {"version": 1, "master_transitions": [tx_rec01, tx12], "records": [g2_good]},
        dns_outcome=DnssecOutcome.SECURE,
        dns_txt=dns2,
    )
    assert hop.state == BindingState.ACTIVE and hop.active_binding.generation == 2
    assert hop.request_allowed("ed25519:20", k2_p, {"ed25519:20": k2_p})

    # H23: Exiting DISCONTINUOUS via rotate requires fresh Secure DNSSEC corroboration
    disc_exit = ReceiverOrigin(srv)
    disc_exit.observe_dns(DnssecOutcome.SECURE, dns0)
    disc_exit.ingest_extension(
        {"version": 1, "master_transitions": [], "records": [rec0]}
    )
    disc_exit.observe_dns(DnssecOutcome.INSECURE)
    assert disc_exit.state == BindingState.DISCONTINUOUS
    disc_exit.ingest_extension(
        {"version": 1, "master_transitions": [tx01], "records": [g1_r0]}
    )
    assert disc_exit.state == BindingState.DISCONTINUOUS  # Blocked without Secure DNS!
    disc_exit.ingest_extension(
        {"version": 1, "master_transitions": [tx01], "records": [g1_r0]},
        dns_outcome=DnssecOutcome.SECURE,
        dns_txt=dns1,
    )
    assert (
        disc_exit.state == BindingState.ACTIVE
        and disc_exit.active_binding.generation == 1
    )

    # H24: Orphans and invalid children cannot squat on validated (g, s) slots
    sq = ReceiverOrigin(srv)
    sq.observe_dns(DnssecOutcome.SECURE, dns0)
    orphan_x = sign_record(
        m0_s,
        srv,
        0,
        1,
        b64u_encode(b"\xaa" * 32),
        "authorize",
        0,
        key_id="ed25519:x",
        online_pub=k1_p,
    )
    orphan_y = sign_record(
        m0_s,
        srv,
        0,
        1,
        b64u_encode(b"\xbb" * 32),
        "authorize",
        0,
        key_id="ed25519:y",
        online_pub=k2_p,
    )
    bad_dup = sign_record(
        m0_s,
        srv,
        0,
        1,
        record_digest(r_a0),
        "authorize",
        0,
        key_id="ed25519:0",
        online_pub=kevil_p,
    )
    sq.ingest_extension(
        {
            "version": 1,
            "master_transitions": [],
            "records": [r_a0, orphan_x, orphan_y, bad_dup, r_a1],
        }
    )
    assert sq.state == BindingState.ACTIVE
    assert sq.request_allowed("ed25519:1", k1_p, live_all)

    # H25: Cold-bootstrap retroactive previous_transition mismatch + dual wire-field check
    cold_bad = ReceiverOrigin(srv)
    cold_bad.observe_dns(DnssecOutcome.SECURE, dns2)
    g2_wrong_pt = sign_record(
        m2_s,
        srv,
        2,
        0,
        None,
        "authorize",
        0,
        previous_transition=b64u_encode(b"\xcc" * 32),
        key_id="ed25519:20",
        online_pub=k2_p,
    )
    cold_bad.ingest_extension(
        {"version": 1, "master_transitions": [], "records": [g2_wrong_pt]}
    )
    assert cold_bad.request_allowed("ed25519:20", k2_p, {"ed25519:20": k2_p})
    cold_bad.ingest_extension(
        {"version": 1, "master_transitions": [tx12], "records": []}
    )
    assert cold_bad.state == BindingState.DISCONTINUOUS
    assert not cold_bad.request_allowed("ed25519:20", k2_p, {"ed25519:20": k2_p})

    ev_ok, ext_ok = sq.ingest_key_response_json(
        json.dumps(
            {
                "server_name": srv,
                "rotation_history": {
                    "version": 1,
                    "master_transitions": [],
                    "records": [r_a0],
                },
                "tk.nutra.msc4499.rotation_history": {
                    "version": 1,
                    "master_transitions": [],
                    "records": [],
                },
            }
        )
    )
    assert (
        ev_ok and not ext_ok
    )  # Conflicting stable/unstable extension ignored; events preserved

    # H26: Routine Secure DNS refresh MUST NOT clear cryptographic DISCONTINUOUS from H25
    cold_bad.observe_dns(DnssecOutcome.SECURE, dns2)
    assert cold_bad.state == BindingState.DISCONTINUOUS
    assert not cold_bad.request_allowed("ed25519:20", k2_p, {"ed25519:20": k2_p})

    # H27: Same-payload conflicting transitions [tx_a, tx_b] & [tx_b, tx_a] both enter DISCONTINUOUS
    tx01_alt = sign_transition(
        srv, "rotate", 0, 1, m0_s, m0_p, m1_s, m3_p, 2, record_digest(rec2_cut)
    )
    for pair in ([tx01, tx01_alt], [tx01_alt, tx01]):
        tf = ReceiverOrigin(srv)
        tf.observe_dns(DnssecOutcome.SECURE, dns0)
        tf.ingest_extension(
            {"version": 1, "master_transitions": pair, "records": [rec0, g1_r0]},
            dns_outcome=DnssecOutcome.SECURE,
            dns_txt=dns1,
        )
        assert tf.state == BindingState.DISCONTINUOUS
        assert len(tf.transition_fork_proofs) == 1
        tf.observe_dns(DnssecOutcome.SECURE, dns0)
        assert tf.state == BindingState.DISCONTINUOUS  # Survives DNS refresh!

    tf_split = ReceiverOrigin(srv)
    tf_split.observe_dns(DnssecOutcome.SECURE, dns0)
    for tx in (tx01, tx01_alt):
        tf_split.ingest_extension(
            {"version": 1, "master_transitions": [tx], "records": []}
        )
    assert tf_split.state == BindingState.DISCONTINUOUS
    assert len(tf_split.transition_fork_proofs) == 1

    # H28: operator_reset isolates key_id history across an unlinked generation jump
    iso = ReceiverOrigin(srv)
    iso.observe_dns(DnssecOutcome.SECURE, dns0)
    iso.ingest_extension(
        {"version": 1, "master_transitions": [tx01], "records": [rec0, g1_r0]}
    )
    dns5 = [fmt_dns_active(5, m3_p, m0_p)]
    iso.operator_reset(dns5)
    assert not iso.transitions and not iso.validated_transitions
    g5_r0 = sign_record(
        m3_s,
        srv,
        5,
        0,
        None,
        "authorize",
        0,
        previous_transition=b64u_encode(b"\x55" * 32),
        key_id="ed25519:0",
        online_pub=k2_p,
    )
    iso.ingest_extension({"version": 1, "master_transitions": [], "records": [g5_r0]})
    assert iso.state == BindingState.ACTIVE
    assert iso.request_allowed("ed25519:0", k2_p, {"ed25519:0": k2_p})

    print(
        "MSC4499 Appendix A reference model: H1-H28 + 24-permutation & ZIP-215 checks PASSED"
    )


def dump_vectors() -> None:
    srv = "example.org"
    m0_s, m1_s, m2_s = make_seed(0x01), make_seed(0x02), make_seed(0x03)
    m0_p, m1_p, m2_p = ed25519_pubkey(m0_s), ed25519_pubkey(m1_s), ed25519_pubkey(m2_s)
    k0_p, k1_p = ed25519_pubkey(make_seed(0x11)), ed25519_pubkey(make_seed(0x12))
    r0 = sign_record(
        m0_s, srv, 0, 0, None, "authorize", 0, key_id="ed25519:0", online_pub=k0_p
    )
    r1 = sign_record(
        m0_s,
        srv,
        0,
        1,
        record_digest(r0),
        "authorize",
        0,
        key_id="ed25519:1",
        online_pub=k1_p,
    )
    r2 = sign_record(m0_s, srv, 0, 2, record_digest(r1), "cutoff", 1)
    tx01 = sign_transition(
        srv, "rotate", 0, 1, m0_s, m0_p, m1_s, m2_p, 2, record_digest(r2)
    )
    out = {
        "dns_gen0": fmt_dns_active(0, m0_p, m1_p),
        "records_gen0": [r0, r1, r2],
        "record_digests_gen0": [
            record_digest(r0),
            record_digest(r1),
            record_digest(r2),
        ],
        "transition_0_to_1": tx01,
        "transition_0_to_1_digest": transition_digest(tx01),
    }
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    if "--vectors" in sys.argv:
        dump_vectors()
    else:
        run_suite()
