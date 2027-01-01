"""纯 Python 本地加解密与 P-256 工具（零第三方依赖）。

提供三处通用能力：
1. AES-128-CBC 加解密（PKCS7），供 TRAE iCube 登录态信封、Chromium Cookie 解密等使用；
2. Electron safeStorage「v10」加密（AES-128-CBC，密钥由 macOS 钥匙串口令经
   PBKDF2-HMAC-SHA1 / 1003 次派生，IV 为 16 个空格），供 WorkBuddy Code
   state.vscdb 登录态读写使用；
3. EC P-256（ES256）密钥生成与公钥推导，供 TRAE 设备密钥使用。

仅在本机使用；不联网、不落盘。
"""
from __future__ import annotations

import base64
import hashlib
import secrets

from .aesgcm import _RCON, _SBOX, _xtime

# ---------- AES-128-CBC ----------

_INV_SBOX = [0] * 256
for _i, _v in enumerate(_SBOX):
    _INV_SBOX[_v] = _i


def _expand_key128(key: bytes) -> list[list[int]]:
    nk, nr = 4, 10
    w = [list(key[i:i + 4]) for i in range(0, 16, 4)]
    for i in range(nk, 4 * (nr + 1)):
        t = list(w[i - 1])
        if i % nk == 0:
            t = t[1:] + t[:1]
            t = [_SBOX[b] for b in t]
            t[0] ^= _RCON[i // nk - 1]
        w.append([w[i - nk][j] ^ t[j] for j in range(4)])
    return [sum(w[r * 4:(r + 1) * 4], []) for r in range(nr + 1)]


def _gmul(a: int, b: int) -> int:
    out = 0
    while b:
        if b & 1:
            out ^= a
        a = _xtime(a)
        b >>= 1
    return out


def _decrypt_block(rk: list[list[int]], block: bytes) -> bytes:
    s = [block[i] ^ rk[10][i] for i in range(16)]
    for r in range(9, -1, -1):
        # InvShiftRows + InvSubBytes（状态布局与 aesgcm 一致：idx = 4*col + row）
        t = [_INV_SBOX[s[(i - 4 * (i % 4)) % 16]] for i in range(16)]
        k = rk[r]
        t = [t[i] ^ k[i] for i in range(16)]
        if r > 0:
            u = [0] * 16
            for c in range(0, 16, 4):
                a0, a1, a2, a3 = t[c], t[c + 1], t[c + 2], t[c + 3]
                u[c] = _gmul(a0, 14) ^ _gmul(a1, 11) ^ _gmul(a2, 13) ^ _gmul(a3, 9)
                u[c + 1] = _gmul(a0, 9) ^ _gmul(a1, 14) ^ _gmul(a2, 11) ^ _gmul(a3, 13)
                u[c + 2] = _gmul(a0, 13) ^ _gmul(a1, 9) ^ _gmul(a2, 14) ^ _gmul(a3, 11)
                u[c + 3] = _gmul(a0, 11) ^ _gmul(a1, 13) ^ _gmul(a2, 9) ^ _gmul(a3, 14)
            t = u
        s = t
    return bytes(s)


def aes128_cbc_decrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    if len(key) != 16 or len(iv) != 16:
        raise ValueError("AES-128-CBC 参数长度无效")
    if len(data) == 0 or len(data) % 16:
        raise ValueError("密文长度无效")
    rk = _expand_key128(key)
    out = bytearray()
    prev = iv
    for i in range(0, len(data), 16):
        cur = data[i:i + 16]
        plain = _decrypt_block(rk, cur)
        out.extend(a ^ b for a, b in zip(plain, prev))
        prev = cur
    return bytes(out)


def _encrypt_block128(rk: list[list[int]], block: bytes) -> bytes:
    s = [block[i] ^ rk[0][i] for i in range(16)]
    for r in range(1, len(rk)):
        t = [_SBOX[s[(i + (i % 4) * 4) % 16]] for i in range(16)]
        if r < len(rk) - 1:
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


def _pad_pkcs7(data: bytes) -> bytes:
    pad = 16 - (len(data) % 16)
    return data + bytes([pad]) * pad


def aes128_cbc_encrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    if len(key) != 16 or len(iv) != 16:
        raise ValueError("AES-128-CBC 参数长度无效")
    rk = _expand_key128(key)
    plain = _pad_pkcs7(bytes(data))
    out = bytearray()
    prev = iv
    for i in range(0, len(plain), 16):
        block = bytes(a ^ b for a, b in zip(plain[i:i + 16], prev))
        cur = _encrypt_block128(rk, block)
        out.extend(cur)
        prev = cur
    return bytes(out)


def _unpad_pkcs7(data: bytes) -> bytes:
    if not data:
        return data
    pad = data[-1]
    if pad < 1 or pad > 16 or data[-pad:] != bytes([pad]) * pad:
        raise ValueError("PKCS7 填充无效")
    return data[:-pad]


def electron_safe_storage_decrypt(blob: bytes, passwords: list[str]) -> bytes:
    """解开 Electron safeStorage 的 `v10` 密文；passwords 依次尝试（原文 / base64 解码）。"""
    if not isinstance(blob, (bytes, bytearray)) or blob[:3] != b"v10":
        raise ValueError("不是 Electron safeStorage v10 密文")
    payload = bytes(blob[3:])
    last_err: Exception | None = None
    for pw in passwords:
        if not pw:
            continue
        candidates = [pw.encode("utf-8")]
        try:
            raw = base64.b64decode(pw.strip(), validate=True)
            if raw and raw not in candidates:
                candidates.append(raw)
        except Exception:
            pass
        for cand in candidates:
            key = hashlib.pbkdf2_hmac("sha1", cand, b"saltysalt", 1003, 16)
            try:
                plain = aes128_cbc_decrypt(key, b" " * 16, payload)
                return _unpad_pkcs7(plain)
            except Exception as exc:  # 口令不对时填充校验失败，换下一个
                last_err = exc
    raise ValueError(f"无法解密 safeStorage 数据：{last_err or '口令无效'}")


def electron_safe_storage_encrypt(plaintext: bytes, password: str) -> bytes:
    """按 Electron safeStorage 的 macOS v10 布局加密（AES-128-CBC / PBKDF2-1003）。"""
    if not password:
        raise ValueError("缺少 safeStorage 口令")
    key = hashlib.pbkdf2_hmac("sha1", password.encode("utf-8"), b"saltysalt", 1003, 16)
    return b"v10" + aes128_cbc_encrypt(key, b" " * 16, plaintext)


# ---------- P-256 / ES256 ----------

_P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
_A = _P - 3
_B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
_G = (
    0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296,
    0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5,
)
_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551


def _point_add(p, q):
    if p is None:
        return q
    if q is None:
        return p
    x1, y1 = p
    x2, y2 = q
    if x1 == x2 and (y1 + y2) % _P == 0:
        return None
    if p == q:
        lam = (3 * x1 * x1 + _A) * pow(2 * y1, _P - 2, _P) % _P
    else:
        lam = (y2 - y1) * pow(x2 - x1, _P - 2, _P) % _P
    x3 = (lam * lam - x1 - x2) % _P
    y3 = (lam * (x1 - x3) - y1) % _P
    return (x3, y3)


def _point_mul(k: int, p=_G):
    r = None
    addend = p
    while k:
        if k & 1:
            r = _point_add(r, addend)
        addend = _point_add(addend, addend)
        k >>= 1
    return r


def generate_p256_keypair_pem() -> tuple[str, str]:
    """纯 Python 生成 P-256 密钥对，返回 PKCS#8 私钥 PEM 与 SPKI 公钥 PEM。"""
    d = secrets.randbelow(_N - 1) + 1
    x, y = _point_mul(d, _G)
    priv_bytes = d.to_bytes(32, "big")
    pub_bytes = b"\x04" + x.to_bytes(32, "big") + y.to_bytes(32, "big")

    # ECPrivateKey（RFC 5915）：version=1, privateKey, [1] publicKey
    ec_priv = bytes.fromhex("020101") + b"\x04\x20" + priv_bytes + b"\xa1\x44" + b"\x03\x42\x00" + pub_bytes
    ec_priv_seq = b"\x30\x6b" + ec_priv  # 内容 0x6b（107）字节
    # PKCS#8 PrivateKeyInfo
    alg = bytes.fromhex("301306072a8648ce3d020106082a8648ce3d030107")
    priv_info = b"\x02\x01\x00" + alg + b"\x04\x6d" + ec_priv_seq
    pkcs8 = b"\x30\x81\x87" + priv_info
    # SubjectPublicKeyInfo
    bitstr = b"\x03\x42\x00" + pub_bytes
    spki = b"\x30\x59" + alg + bitstr

    def pem(label: str, der: bytes) -> str:
        b64 = base64.b64encode(der).decode("ascii")
        lines = [b64[i:i + 64] for i in range(0, len(b64), 64)]
        return f"-----BEGIN {label}-----\n" + "\n".join(lines) + f"\n-----END {label}-----\n"

    return pem("PRIVATE KEY", pkcs8), pem("PUBLIC KEY", spki)


def _der_read(data: bytes, pos: int) -> tuple[int, bytes, int]:
    tag = data[pos]
    pos += 1
    length = data[pos]
    pos += 1
    if length & 0x80:
        width = length & 0x7F
        length = int.from_bytes(data[pos:pos + width], "big")
        pos += width
    return tag, data[pos:pos + length], pos + length


def _p256_private_scalar(pem_text: str) -> int:
    text = str(pem_text or "").strip()
    if "-----BEGIN PRIVATE KEY-----" not in text:
        raise ValueError("仅支持 PKCS#8 私钥 PEM")
    body = "".join(line.strip() for line in text.splitlines() if not line.startswith("-----"))
    der = base64.b64decode(body)
    tag, seq, _ = _der_read(der, 0)
    if tag != 0x30:
        raise ValueError("私钥 PEM 结构无效")
    _t, _version, pos = _der_read(seq, 0)
    _t, _alg, pos = _der_read(seq, pos)
    t, ec_der, _ = _der_read(seq, pos)
    if t != 0x04:
        raise ValueError("私钥 PEM 缺少 EC 私钥数据")
    t, ec_seq, _ = _der_read(ec_der, 0)
    if t != 0x30:
        raise ValueError("EC 私钥结构无效")
    _t, _ec_version, p = _der_read(ec_seq, 0)
    t, key_bytes, _ = _der_read(ec_seq, p)
    if t != 0x04 or len(key_bytes) != 32:
        raise ValueError("EC 私钥长度无效")
    d = int.from_bytes(key_bytes, "big")
    if not (1 <= d < _N):
        raise ValueError("P-256 私钥无效")
    return d


def _der_int(value: int) -> bytes:
    raw = value.to_bytes(max(1, (value.bit_length() + 7) // 8), "big")
    if raw[0] & 0x80:
        raw = b"\x00" + raw
    return b"\x02" + bytes([len(raw)]) + raw


def p256_sign_der_from_private_pem(pem_text: str, message: bytes) -> bytes:
    """纯 Python ECDSA P-256/SHA-256 签名，返回 ASN.1 DER 编码。"""
    d = _p256_private_scalar(pem_text)
    z = int.from_bytes(hashlib.sha256(bytes(message)).digest(), "big")
    while True:
        k = secrets.randbelow(_N - 1) + 1
        rx, _ry = _point_mul(k, _G)
        r = rx % _N
        if r == 0:
            continue
        s = (pow(k, -1, _N) * (z + r * d)) % _N
        if s == 0:
            continue
        body = _der_int(r) + _der_int(s)
        return b"\x30" + bytes([len(body)]) + body


def p256_public_pem_from_private_pem(pem_text: str) -> str:
    """从 PKCS#8 的 P-256 私钥 PEM 推导 SPKI 公钥 PEM（纯 Python，不依赖 openssl）。"""
    text = str(pem_text or "").strip()
    if "-----BEGIN PRIVATE KEY-----" not in text:
        raise ValueError("仅支持 PKCS#8 私钥 PEM")
    body = "".join(line.strip() for line in text.splitlines() if not line.startswith("-----"))
    der = base64.b64decode(body)
    tag, seq, _ = _der_read(der, 0)
    if tag != 0x30:
        raise ValueError("私钥 PEM 结构无效")
    _t, _version, pos = _der_read(seq, 0)
    _t, _alg, pos = _der_read(seq, pos)
    t, ec_der, _ = _der_read(seq, pos)
    if t != 0x04:
        raise ValueError("私钥 PEM 缺少 EC 私钥数据")
    t, ec_seq, _ = _der_read(ec_der, 0)
    if t != 0x30:
        raise ValueError("EC 私钥结构无效")
    _t, _ec_version, p = _der_read(ec_seq, 0)
    t, key_bytes, _ = _der_read(ec_seq, p)
    if t != 0x04 or len(key_bytes) != 32:
        raise ValueError("EC 私钥长度无效")
    d = int.from_bytes(key_bytes, "big")
    if not (1 <= d < _N):
        raise ValueError("P-256 私钥无效")
    x, y = _point_mul(d, _G)
    pub_bytes = b"\x04" + x.to_bytes(32, "big") + y.to_bytes(32, "big")
    alg = bytes.fromhex("301306072a8648ce3d020106082a8648ce3d030107")
    spki = b"\x30\x59" + alg + b"\x03\x42\x00" + pub_bytes
    b64 = base64.b64encode(spki).decode("ascii")
    lines = [b64[i:i + 64] for i in range(0, len(b64), 64)]
    return "-----BEGIN PUBLIC KEY-----\n" + "\n".join(lines) + "\n-----END PUBLIC KEY-----\n"
