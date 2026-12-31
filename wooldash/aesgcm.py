"""纯 Python 的 AES-256-GCM 解密（零依赖，供 /usr/bin/python3 使用）。

只实现解密：cockpit-tools 的账号文件是 `AES-256-GCM` 信封
（base64(nonce 12B) + base64(ciphertext||tag16)），密钥在
`~/.cockpit_tools/secure-account-storage.key`（base64，32 字节）。
"""
from __future__ import annotations

import base64

_SBOX = [
    0x63, 0x7C, 0x77, 0x7B, 0xF2, 0x6B, 0x6F, 0xC5, 0x30, 0x01, 0x67, 0x2B, 0xFE, 0xD7, 0xAB, 0x76,
    0xCA, 0x82, 0xC9, 0x7D, 0xFA, 0x59, 0x47, 0xF0, 0xAD, 0xD4, 0xA2, 0xAF, 0x9C, 0xA4, 0x72, 0xC0,
    0xB7, 0xFD, 0x93, 0x26, 0x36, 0x3F, 0xF7, 0xCC, 0x34, 0xA5, 0xE5, 0xF1, 0x71, 0xD8, 0x31, 0x15,
    0x04, 0xC7, 0x23, 0xC3, 0x18, 0x96, 0x05, 0x9A, 0x07, 0x12, 0x80, 0xE2, 0xEB, 0x27, 0xB2, 0x75,
    0x09, 0x83, 0x2C, 0x1A, 0x1B, 0x6E, 0x5A, 0xA0, 0x52, 0x3B, 0xD6, 0xB3, 0x29, 0xE3, 0x2F, 0x84,
    0x53, 0xD1, 0x00, 0xED, 0x20, 0xFC, 0xB1, 0x5B, 0x6A, 0xCB, 0xBE, 0x39, 0x4A, 0x4C, 0x58, 0xCF,
    0xD0, 0xEF, 0xAA, 0xFB, 0x43, 0x4D, 0x33, 0x85, 0x45, 0xF9, 0x02, 0x7F, 0x50, 0x3C, 0x9F, 0xA8,
    0x51, 0xA3, 0x40, 0x8F, 0x92, 0x9D, 0x38, 0xF5, 0xBC, 0xB6, 0xDA, 0x21, 0x10, 0xFF, 0xF3, 0xD2,
    0xCD, 0x0C, 0x13, 0xEC, 0x5F, 0x97, 0x44, 0x17, 0xC4, 0xA7, 0x7E, 0x3D, 0x64, 0x5D, 0x19, 0x73,
    0x60, 0x81, 0x4F, 0xDC, 0x22, 0x2A, 0x90, 0x88, 0x46, 0xEE, 0xB8, 0x14, 0xDE, 0x5E, 0x0B, 0xDB,
    0xE0, 0x32, 0x3A, 0x0A, 0x49, 0x06, 0x24, 0x5C, 0xC2, 0xD3, 0xAC, 0x62, 0x91, 0x95, 0xE4, 0x79,
    0xE7, 0xC8, 0x37, 0x6D, 0x8D, 0xD5, 0x4E, 0xA9, 0x6C, 0x56, 0xF4, 0xEA, 0x65, 0x7A, 0xAE, 0x08,
    0xBA, 0x78, 0x25, 0x2E, 0x1C, 0xA6, 0xB4, 0xC6, 0xE8, 0xDD, 0x74, 0x1F, 0x4B, 0xBD, 0x8B, 0x8A,
    0x70, 0x3E, 0xB5, 0x66, 0x48, 0x03, 0xF6, 0x0E, 0x61, 0x35, 0x57, 0xB9, 0x86, 0xC1, 0x1D, 0x9E,
    0xE1, 0xF8, 0x98, 0x11, 0x69, 0xD9, 0x8E, 0x94, 0x9B, 0x1E, 0x87, 0xE9, 0xCE, 0x55, 0x28, 0xDF,
    0x8C, 0xA1, 0x89, 0x0D, 0xBF, 0xE6, 0x42, 0x68, 0x41, 0x99, 0x2D, 0x0F, 0xB0, 0x54, 0xBB, 0x16,
]
_RCON = [0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36, 0x6C, 0xD8, 0xAB, 0x4D]


def _xtime(a: int) -> int:
    a <<= 1
    if a & 0x100:
        a ^= 0x11B
    return a & 0xFF


def _expand_key(key: bytes) -> list[list[int]]:
    nk, nr = 8, 14  # AES-256
    w = [list(key[i:i + 4]) for i in range(0, len(key), 4)]
    for i in range(nk, 4 * (nr + 1)):
        t = list(w[i - 1])
        if i % nk == 0:
            t = t[1:] + t[:1]
            t = [_SBOX[b] for b in t]
            t[0] ^= _RCON[i // nk - 1]
        elif i % nk == 4:
            t = [_SBOX[b] for b in t]
        w.append([w[i - nk][j] ^ t[j] for j in range(4)])
    return [sum(w[r * 4:(r + 1) * 4], []) for r in range(nr + 1)]


def _encrypt_block(rk: list[list[int]], block: bytes) -> bytes:
    s = [block[i] ^ rk[0][i] for i in range(16)]
    for r in range(1, len(rk)):
        # SubBytes + ShiftRows
        t = [_SBOX[s[(i + (i % 4) * 4) % 16]] for i in range(16)]
        if r < len(rk) - 1:
            # MixColumns
            for c in range(0, 16, 4):
                a0, a1, a2, a3 = t[c], t[c + 1], t[c + 2], t[c + 3]
                x = a0 ^ a1 ^ a2 ^ a3
                t[c] = a0 ^ x ^ _xtime(a0 ^ a1)
                t[c + 1] = a1 ^ x ^ _xtime(a1 ^ a2)
                t[c + 2] = a2 ^ x ^ _xtime(a2 ^ a3)
                t[c + 3] = a3 ^ x ^ _xtime(a3 ^ a0)
        k = rk[r]
        s = [t[i] ^ k[i] for i in range(16)]
    return bytes(s)


def _gf_mul(x: int, y: int) -> int:
    z = 0
    v = y
    for i in range(127, -1, -1):
        if (x >> i) & 1:
            z ^= v
        if v & 1:
            v = (v >> 1) ^ 0xE1000000000000000000000000000000
        else:
            v >>= 1
    return z


def _ghash(h: int, aad: bytes, ct: bytes) -> bytes:
    data = aad + b"\x00" * ((16 - len(aad) % 16) % 16) + ct + b"\x00" * ((16 - len(ct) % 16) % 16)
    data += (len(aad) * 8).to_bytes(8, "big") + (len(ct) * 8).to_bytes(8, "big")
    y = 0
    for i in range(0, len(data), 16):
        y = _gf_mul(y ^ int.from_bytes(data[i:i + 16], "big"), h)
    return y.to_bytes(16, "big")


def encrypt(key: bytes, nonce: bytes, plaintext: bytes, aad: bytes = b"") -> bytes:
    """AES-256-GCM 加密；返回 ciphertext||tag（tag 为末尾 16 字节）。"""
    if len(key) != 32 or len(nonce) != 12:
        raise ValueError("参数长度无效")
    rk = _expand_key(key)
    h = int.from_bytes(_encrypt_block(rk, b"\x00" * 16), "big")
    s0 = _encrypt_block(rk, nonce + b"\x00\x00\x00\x01")
    out = bytearray()
    ctr = 2
    for i in range(0, len(plaintext), 16):
        ks = _encrypt_block(rk, nonce + ctr.to_bytes(4, "big"))
        chunk = plaintext[i:i + 16]
        out.extend(a ^ b for a, b in zip(chunk, ks))
        ctr += 1
    ct = bytes(out)
    tag = bytes(a ^ b for a, b in zip(s0, _ghash(h, aad, ct)))
    return ct + tag


def decrypt(key: bytes, nonce: bytes, ciphertext: bytes, aad: bytes = b"") -> bytes:
    """AES-256-GCM 解密；ciphertext 需包含末尾 16 字节 tag。"""
    if len(key) != 32 or len(nonce) != 12 or len(ciphertext) < 16:
        raise ValueError("参数长度无效")
    rk = _expand_key(key)
    h = int.from_bytes(_encrypt_block(rk, b"\x00" * 16), "big")
    ct, tag = ciphertext[:-16], ciphertext[-16:]
    j0 = nonce + b"\x00\x00\x00\x01"
    s0 = _encrypt_block(rk, j0)
    expected = bytes(a ^ b for a, b in zip(s0, _ghash(h, aad, ct)))
    if expected != tag:
        raise ValueError("GCM tag 校验失败")
    out = bytearray()
    ctr = 2
    for i in range(0, len(ct), 16):
        ks = _encrypt_block(rk, nonce + ctr.to_bytes(4, "big"))
        chunk = ct[i:i + 16]
        out.extend(a ^ b for a, b in zip(chunk, ks))
        ctr += 1
    return bytes(out)


def decrypt_cockpit_envelope(envelope: dict, key_b64: str) -> bytes:
    """解开 cockpit 的 SecureAccountEnvelope（version=1, AES-256-GCM）。"""
    if int(envelope.get("version") or 0) != 1 or envelope.get("algorithm") != "AES-256-GCM":
        raise ValueError("不支持的账号文件加密格式")
    key = base64.b64decode(key_b64.strip())
    nonce = base64.b64decode(envelope["nonce"])
    ct = base64.b64decode(envelope["ciphertext"])
    return decrypt(key, nonce, ct)


def _selftest():  # pragma: no cover
    # NIST GCM test case: key=0*32, nonce=0*12, empty aad, pt=empty -> tag=530f8afbc74536b9a963b4f1c4cb738b
    key = b"\x00" * 32
    tag = decrypt(key, b"\x00" * 12, bytes.fromhex("530f8afbc74536b9a963b4f1c4cb738b")) if False else None
    rk = _expand_key(key)
    h = int.from_bytes(_encrypt_block(rk, b"\x00" * 16), "big")
    s0 = _encrypt_block(rk, b"\x00" * 12 + b"\x00\x00\x00\x01")
    tag = bytes(a ^ b for a, b in zip(s0, _ghash(h, b"", b"")))
    assert tag.hex() == "530f8afbc74536b9a963b4f1c4cb738b", tag.hex()
    return True