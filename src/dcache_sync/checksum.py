"""Checksums, in the same format as dCache stores them."""

from __future__ import annotations

import hashlib
import zlib
from typing import Callable, Optional

_CHUNK = 1024 * 1024

#: Algorithms we can compute locally, in order of preference. Adler32
#: is dCache's default and much cheaper to compute than MD5.
PREFERRED = ("adler32", "md5")

#: dCache's names for the algorithms.
DCACHE_NAMES = {"ADLER32": "adler32", "MD5_TYPE": "md5", "MD5": "md5"}


def compute(path: str, algorithms: tuple[str, ...] = ("adler32",),
            on_bytes: Optional[Callable[[int], None]] = None) -> dict[str, str]:
    """Compute checksums of a local file in one pass. ``on_bytes`` is called
    with the size of each piece that was read."""
    adler = 1
    md5 = hashlib.md5() if "md5" in algorithms else None
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(_CHUNK), b""):
            if "adler32" in algorithms:
                adler = zlib.adler32(chunk, adler)
            if md5 is not None:
                md5.update(chunk)
            if on_bytes is not None:
                on_bytes(len(chunk))
    result: dict[str, str] = {}
    if "adler32" in algorithms:
        result["adler32"] = format(adler & 0xFFFFFFFF, "08x")
    if md5 is not None:
        result["md5"] = md5.hexdigest()
    return result


def best(checksums: dict[str, str]) -> Optional[str]:
    """The preferred checksum as ``"alg:hex"``, or None."""
    for alg in PREFERRED:
        if alg in checksums:
            return f"{alg}:{checksums[alg]}"
    return None


def same(a: dict[str, str], b: dict[str, str]) -> Optional[bool]:
    """Compare two checksum sets on an algorithm they share.

    Returns None if they have no algorithm in common.
    """
    for alg in PREFERRED:
        if alg in a and alg in b:
            return a[alg].lower() == b[alg].lower()
    return None


def matches(record: Optional[str], checksums: dict[str, str]) -> Optional[bool]:
    """Compare an ``"alg:hex"`` record with a checksum set."""
    if not record:
        return None
    alg, _, value = record.partition(":")
    if alg not in checksums:
        return None
    return checksums[alg].lower() == value.lower()
