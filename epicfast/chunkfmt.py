"""Decoder for Epic's .chunk container (header v1-v4): [header][zlib/AES-GCM payload].

Self-contained so the engine does not need the legendary package at runtime. The
format matches legendary.models.chunk.Chunk (tests cross-check against it).
"""

from __future__ import annotations

import struct
import zlib
from typing import Dict, Optional

MAGIC = 0xB1FE3AA2


class ChunkError(ValueError):
    pass


def decode_chunk(raw: bytes, secrets: Optional[Dict[str, str]] = None) -> bytes:
    """Return the uncompressed chunk payload."""
    mv = memoryview(raw)
    if len(mv) < 41:
        raise ChunkError("chunk too short")
    magic, version, header_size, _comp_size = struct.unpack_from("<IIII", mv, 0)
    if magic != MAGIC:
        raise ChunkError("bad chunk magic")
    pos = 16 + 16 + 8                      # guid + rolling hash
    stored_as = mv[pos]
    pos += 1
    sha = b""
    if version >= 2:
        sha = bytes(mv[pos:pos + 20])
        pos += 21                          # sha1 + hash_type
    if version >= 3:
        pos += 4                           # uncompressed size
    secret_guid = tag = None
    if version >= 4:
        secret_guid = struct.unpack_from("<IIII", mv, pos)
        pos += 16
        tag = bytes(mv[pos:pos + 16])
        pos += 16
    if pos != header_size:
        raise ChunkError(f"chunk header size mismatch ({pos} != {header_size})")

    payload = bytes(mv[header_size:])
    if stored_as & 0x2:                    # AES-GCM encrypted
        from Cryptodome.Cipher import AES  # lazy: only needed for encrypted builds
        key_hex = (secrets or {}).get("".join(f"{g:08X}" for g in secret_guid))
        if not key_hex:
            raise ChunkError("encrypted chunk but no key available")
        payload = AES.new(bytes.fromhex(key_hex), AES.MODE_GCM, nonce=sha[:12]) \
            .decrypt_and_verify(payload, tag)
    if stored_as & 0x1:
        payload = zlib.decompress(payload)
    return payload
