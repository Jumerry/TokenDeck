"""华为云码道本地登录态的纯 Python 加解密与 DPoP 签名（零第三方依赖）。

用到两处密码学能力：
1. Electron safeStorage「v10」加密（AES-128-CBC，密钥由 macOS 钥匙串口令经
   PBKDF2-HMAC-SHA1 / 1003 次派生，IV 为 16 个空格），用于解开 CodeArts Agent
   state.vscdb 里的 HuaweiCloudSession。
2. EC P-256（ES256）签名，用于刷新临时凭据时构造 DPoP proof（RFC 9449）。

只实现解密/签名，且仅在本机使用；不联网、不落盘。
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time

from .aesgcm import _RCON, _SBOX, _xtime

# ---------- AES-128-CBC 解密 ----------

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


# ---------- P-256 / ES256（DPoP） ----------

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


def _b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64u_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def ecdsa_p256_sign(private_d: int, message: bytes) -> bytes:
    """ES256 签名，返回 64 字节 raw(r||s)。"""
    if not (1 <= private_d < _N):
        raise ValueError("P-256 私钥无效")
    digest = hashlib.sha256(message).digest()
    e = int.from_bytes(digest, "big")
    while True:
        k = secrets.randbelow(_N - 1) + 1
        point = _point_mul(k, _G)
        if not point:
            continue
        r = point[0] % _N
        if r == 0:
            continue
        s = (pow(k, _N - 2, _N) * (e + r * private_d)) % _N
        if s == 0:
            continue
        if s > _N // 2:
            s = _N - s
        return r.to_bytes(32, "big") + s.to_bytes(32, "big")


def generate_p256_jwk() -> dict:
    """生成 P-256 JWK 密钥对（供华为云 IAM DPoP 登录/续期使用）。"""
    d = secrets.randbelow(_N - 1) + 1
    x, y = _point_mul(d, _G)
    priv = {"kty": "EC", "crv": "P-256", "x": _b64u(x.to_bytes(32, "big")),
            "y": _b64u(y.to_bytes(32, "big")), "d": _b64u(d.to_bytes(32, "big"))}
    pub = {"kty": "EC", "crv": "P-256", "x": _b64u(x.to_bytes(32, "big")),
           "y": _b64u(y.to_bytes(32, "big"))}
    return {"privateKeyJwk": priv, "publicKeyJwk": pub}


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


def jwk_to_private_int(jwk: dict) -> int:
    d = str((jwk or {}).get("d") or "")
    if not d:
        raise ValueError("缺少 EC 私钥 d")
    return int.from_bytes(_b64u_decode(d), "big")


def make_dpop_proof(private_jwk: dict, public_jwk: dict, method: str, url: str) -> str:
    """构造 DPoP proof JWT（ES256，alg/typ/jwk + htm/htu/iat/jti）。"""
    d = jwk_to_private_int(private_jwk)
    pub = {k: public_jwk[k] for k in ("kty", "crv", "x", "y") if k in (public_jwk or {})}
    if not pub:
        pub = {k: private_jwk[k] for k in ("kty", "crv", "x", "y") if k in (private_jwk or {})}
    header = {"alg": "ES256", "typ": "dpop+jwt", "jwk": pub}
    payload = {
        "htm": method.upper(),
        "htu": url,
        "iat": int(time.time()),
        "jti": secrets.token_hex(32),
    }
    h64 = _b64u(json.dumps(header, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    p64 = _b64u(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    signing_input = f"{h64}.{p64}".encode("ascii")
    sig = ecdsa_p256_sign(d, signing_input)
    return f"{h64}.{p64}.{_b64u(sig)}"


def verify_dpop_proof(proof: str) -> bool:  # 供自检/单测使用
    try:
        h64, p64, s64 = proof.split(".")
        header = json.loads(_b64u_decode(h64))
        jwk = header.get("jwk") or {}
        x = int.from_bytes(_b64u_decode(jwk["x"]), "big")
        y = int.from_bytes(_b64u_decode(jwk["y"]), "big")
        sig = _b64u_decode(s64)
        if len(sig) != 64:
            return False
        r = int.from_bytes(sig[:32], "big")
        s = int.from_bytes(sig[32:], "big")
        if not (1 <= r < _N and 1 <= s < _N):
            return False
        e = int.from_bytes(hashlib.sha256(f"{h64}.{p64}".encode("ascii")).digest(), "big")
        w = pow(s, _N - 2, _N)
        u1, u2 = (e * w) % _N, (r * w) % _N
        pt = _point_add(_point_mul(u1, _G), _point_mul(u2, (x, y)))
        return bool(pt) and pt[0] % _N == r
    except Exception:
        return False


def jwt_payload(token: str) -> dict:
    """只读解析 JWT payload（不验签），用于读取 client_id / exp 等字段。"""
    try:
        parts = str(token or "").split(".")
        if len(parts) < 2:
            return {}
        obj = json.loads(_b64u_decode(parts[1]))
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _selftest():  # pragma: no cover
    # AES-128-CBC 已知向量（FIPS-197 示例）：key/iv 0，明文 AES 加密结果由外部校验
    pw = "test-password"
    key = hashlib.pbkdf2_hmac("sha1", pw.encode(), b"saltysalt", 1003, 16)
    # FIPS-197 Appendix C.1: key=0001..0f, plaintext=00112233445566778899aabbccddeeff
    rk = _expand_key128(bytes.fromhex("000102030405060708090a0b0c0d0e0f"))
    got = _decrypt_block(rk, bytes.fromhex("69c4e0d86a7b0430d8cdb78070b4c55a"))
    assert got.hex() == "00112233445566778899aabbccddeeff", got.hex()
    assert len(key) == 16
    # ECDSA 自检
    proof = make_dpop_proof(
        {"kty": "EC", "crv": "P-256", "d": _b64u((123456789).to_bytes(32, "big")),
         "x": _b64u(_point_mul(123456789)[0].to_bytes(32, "big")),
         "y": _b64u(_point_mul(123456789)[1].to_bytes(32, "big"))},
        {},
        "POST", "https://sts.cn-north-4.myhuaweicloud.com/v1/oauth2/tokens",
    )
    assert verify_dpop_proof(proof)


if __name__ == "__main__":  # pragma: no cover
    _selftest()
    print("ok")
