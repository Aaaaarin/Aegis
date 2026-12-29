"""Signed receipts for audit records.

A hash chain on its own only catches a lazy edit. Someone who can write to the
database can change a record, recompute every hash after it, and the chain
verifies again. What they cannot do is produce a signature: the signing key is
held by the gateway process and never stored beside the log.

So every decision hands back a receipt, `sign(seq, hash)`, which the caller
keeps. A rewritten log no longer matches the receipts already given out, and the
first receipt that disagrees names the record that was changed.
"""
from __future__ import annotations

import base64
from typing import Iterable, Optional

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (Ed25519PrivateKey,
                                                               Ed25519PublicKey)
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat


def _message(seq: int, record_hash: str) -> bytes:
    return f"aegis-receipt-v1:{seq}:{record_hash}".encode()


class ReceiptSigner:
    """`key` is a base64 32-byte Ed25519 seed. Without one a key is generated for
    the life of the process, which is right for a throwaway sandbox and wrong for
    a log that has to be checked next year."""

    def __init__(self, key: Optional[str] = None):
        self._private = (Ed25519PrivateKey.from_private_bytes(base64.b64decode(key))
                         if key else Ed25519PrivateKey.generate())
        self.public_key = base64.b64encode(self._private.public_key().public_bytes(
            Encoding.Raw, PublicFormat.Raw)).decode()

    def sign(self, seq: int, record_hash: str) -> dict:
        sig = self._private.sign(_message(seq, record_hash))
        return {"seq": seq, "hash": record_hash,
                "signature": base64.b64encode(sig).decode()}


def verify_receipt(public_key: str, receipt: dict) -> bool:
    try:
        Ed25519PublicKey.from_public_bytes(base64.b64decode(public_key)).verify(
            base64.b64decode(receipt["signature"]),
            _message(int(receipt["seq"]), str(receipt["hash"])))
        return True
    except (InvalidSignature, ValueError, KeyError, TypeError):
        return False


def check_log(public_key: str, receipts: Iterable[dict], hashes: dict[int, str]) -> Optional[int]:
    """The first sequence number whose stored hash no longer matches a receipt
    that was genuinely signed, or None when every receipt still agrees. A forged
    receipt proves nothing about the log, so it is skipped, not counted."""
    for receipt in sorted(receipts, key=lambda r: r["seq"]):
        if not verify_receipt(public_key, receipt):
            continue
        if hashes.get(receipt["seq"]) != receipt["hash"]:
            return receipt["seq"]
    return None
