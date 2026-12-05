"""
Hongguo / Fanqie V5 Playback & Full Episode Catalog Provider.

Fixes two upstream platform restrictions on hongguoduanju.com / fqnovel:
1. Web SSR (`_ROUTER_DATA.loaderData.detail_page.seriesDetail.vid_list`) truncates `vid_list`
   to `accessible_episode_cnt` (3–5 episodes) and only exposes `v1_...` preview tokens.
   -> Resolved via signed `POST /novel/player/video_detail/v1/`, returning all 100+ numeric `vid`s.
2. Legacy V4 (`video_model/v1/` with Argus/Gorgon/Ladon) returns `HTTP 200` with `0 bytes`,
   causing fallback to `changdunovel` zlink 30-second preview clips (`&end=30`).
   -> Resolved via anonymous `POST /service/2/device_register/` + pure-Python V5 `X-Medusa`
      (`field21=312`, `v04.10.03-ml-android`, `7.4.5.32`) + `X-Helios` + `X-Khronos` against
      `POST /novel/player/multi_video_model/preload/v1`, returning full-length 1080p streams.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import os
import random
import re
import secrets
import struct
import threading
import time
import urllib.parse
import uuid
from typing import Any, Dict, List, Optional, Tuple

from Crypto.Cipher import AES
import requests as std_requests

# ==============================================================================
# V5 CRYPTOGRAPHIC PRIMITIVES (SM3, AES-V3, HELIOS, MEDUSA V5)
# ==============================================================================

def _rotl32(x: int, n: int) -> int:
    n &= 31
    return ((x << n) | ((x & 0xFFFFFFFF) >> (32 - n))) & 0xFFFFFFFF


def _rotr32(x: int, n: int) -> int:
    n &= 31
    return (((x & 0xFFFFFFFF) >> n) | (x << (32 - n))) & 0xFFFFFFFF


def _rotr64(x: int, n: int) -> int:
    n &= 63
    return (((x & 0xFFFFFFFFFFFFFFFF) >> n) | (x << (64 - n))) & 0xFFFFFFFFFFFFFFFF


def _s32(x: int) -> int:
    x &= 0xFFFFFFFF
    return x - 0x100000000 if x & 0x80000000 else x


def sm3_digest(msg: bytes) -> bytes:
    iv = [
        0x7380166F, 0x4914B2B9, 0x172442D7, 0xDA8A0600,
        0xA96F30BC, 0x163138AA, 0xE38DEE4D, 0xB0FB0E4E,
    ]
    bit_len = len(msg) * 8
    padded = bytearray(msg)
    padded.append(0x80)
    while (len(padded) % 64) != 56:
        padded.append(0)
    padded.extend(struct.pack(">Q", bit_len))

    v = list(iv)
    for offset in range(0, len(padded), 64):
        block = padded[offset:offset + 64]
        w = list(struct.unpack(">16I", block)) + [0] * 52
        for j in range(16, 68):
            x = w[j - 16] ^ w[j - 9] ^ _rotl32(w[j - 3], 15)
            p1 = x ^ _rotl32(x, 15) ^ _rotl32(x, 23)
            w[j] = (p1 ^ _rotl32(w[j - 13], 7) ^ w[j - 6]) & 0xFFFFFFFF
        w1 = [(w[j] ^ w[j + 4]) & 0xFFFFFFFF for j in range(64)]

        a, b, c, d, e, f, g, h = v
        for j in range(64):
            tj = 0x79CC4519 if j < 16 else 0x7A879D8A
            ss1 = _rotl32((_rotl32(a, 12) + e + _rotl32(tj, j)) & 0xFFFFFFFF, 7)
            ss2 = ss1 ^ _rotl32(a, 12)
            if j < 16:
                ff = a ^ b ^ c
                gg = e ^ f ^ g
            else:
                ff = (a & b) | (a & c) | (b & c)
                gg = (e & f) | ((~e & 0xFFFFFFFF) & g)
            tt1 = (ff + d + ss2 + w1[j]) & 0xFFFFFFFF
            tt2 = (gg + h + ss1 + w[j]) & 0xFFFFFFFF
            d = c
            c = _rotl32(b, 9)
            b = a
            a = tt1
            h = g
            g = _rotl32(f, 19)
            f = e
            e = tt2 ^ _rotl32(tt2, 9) ^ _rotl32(tt2, 17)

        v = [(v[i] ^ cur) & 0xFFFFFFFF for i, cur in enumerate((a, b, c, d, e, f, g, h))]

    return struct.pack(">8I", *v)


V5_MAGIC = bytes.fromhex("2d4b4fca49750d433fb5ae2c226dcc56")
V5_LICENSE = "646637794"
V5_FIELD21 = 312
V5_SIGN_KEY = bytes.fromhex("b23c2a470a20d105dc3f8c4438f8272ed46d6c89ffdcdedd5108698d26e9489d")
V5_SBOX = bytes.fromhex(
    "53290fe9e51f316f90f74a7e034d367784ab49237cd0135cdc632c322fd3be0e2624a417ecd9151a7ff64f60730a87f9445ec6ada2f865d22b696c4188f24c0d"
    "f37b75510b939f6bc2fe6883e68bc8c722181ba0bdb08c9871b50c9a16b46eea8eed20ba4b8a14e0fcf1468dbbef05a93e5a9d7dcf06898635c1fd99f5de287a"
    "80c594daaab19b6279fbd75070cb52eb2555c456e39e7839853874e2f0013ac0b64742d8ca10e4b79c955de8b843ce4ed464a6a72ed508091c92e7b3eedd1e1d"
    "d12afac321618fa3d65f9167c982f43d66a53c6a1997585b346dbf9672ff37cdbc073b2dae11453304df00815476b2a13fccdb30b957a8acafe1274002485912"
    "38922563e36406d37a24100b7902a028044e218453c2a399199c9d13dc40c55ba67e502273850ebdc1a2e2188b8f2d9e3cb909b8c46a2a9f4a6dd93007eafa65"
    "b7b3a881aa908cc74f0ad76bbbb58617c37012ca05a469fd44e62eecf1e4272ce860c0ae5eadf99b20d8f0234174006f3f110d7657d01645d4eff8f71471cbfe"
    "1cb2f52648727bf3c9de55153e031b4d61757db63dbf7782eeafe9018a8891362fb14759ac32bab03b349aeb5a377c5156be4c8dfbe13a684bda39cf836697c8"
    "94545fe0f2491acea9fc6252f4ff1e0fe72bd2df6e67a7f635e5bcc6d1a5dd951d89960887a18eb40c785cdb1f80ed42299333ab98cdd67f316cd54346585dcc"
    "d759fb722789b08807cc0fda293f7e5e1819bb0353517020b31d3d00374952bea2c421e862040a9ec892a05b266b7a0d0cc316f483b81af39715657ffe32ad8d"
    "e0c13077646035236ee5363e5f900e9a7cf850a81cd9960b6df73317226f99eaa6fff15cec34acb98246639b918ab2851466a7cdfc4ad1b52c2ae95a58d3734e"
    "47ddd5b7560193f644ef9c408b7dee39b4d6aabf4de761e3252d4c7ba3843187745d55e6a5db05d42b45caed43c0c5d0b64bfa9d94a4a9d8f2f0e1a108dcfd28"
    "8fd2bc1fc7bd675412138169cb09249875ba3b68cfb11180afae104fc9789571c6dfce02413886796ae21e3c488cc21b9f423a066c2eabf98e2fdeeb5776e4f5"
    "d09a515ba58cbbab3e37b09fd4f6d9244df80512e84cd7956be301cf64f1429d58577cc241f3a2c655144f81aaf95a4e108da894b38970561ae9002619fbbac9"
    "1fa922ed202bfc62cb08e0de2a7f3631435f8b47c8a3c563b4db4071ce74c46da6fa696a9e282d1e825d663b93bfd56c48dce1884bb10fccea063929f746443f"
    "d830a4232e53da21a1f2d1bdfebc3a02c10a1b8ad31d04fd616590d272ac737e98eb33af60528716bee78ec0ee8699031177277d9cff32542c67caf5f4459168"
    "1335ae0e178f3409a7803db83892dde5b9b7f0c750e24aef077badd678a09b850b84ec1597e4963cb5e675df1c0d6fb618496ecd76c35c798325590c2fb27a5e"
)

HASH_TABLE = [
    0xebb64faf, 0x07aadcc2, 0xcf3187bf, 0xe01138ff, 0x6d0bfcff, 0x5a30a3be, 0xb41ad638, 0x34180eb8,
    0xf233eb6f, 0xb1a584cc, 0xccc30dc7, 0x47d1db51, 0xd55653de, 0x70a84fa1, 0x57473c12, 0xf76f0288,
    0x2c077f0a, 0xda0dcad0, 0xfbb86f6c, 0xfdc4cf00, 0x688a020d, 0xe676c6a6, 0x8cd6338b, 0x1a3c8d0e,
    0xcce8b06b, 0x6ad0ed0b, 0xa0522717, 0xdc71ac83, 0x2285db71, 0xd5b4dda6, 0x736f8650, 0x6560306c,
    0x617ce2a6, 0xe423417e, 0x0a40e143, 0x544e4032, 0x88dffb2a, 0x716c1ae0, 0x4c467a88, 0x05b23bb3,
    0xe1d0b866, 0xbaa3dcb8, 0xae3374d3, 0xc3381a50, 0x1702f75b, 0xfe6da368, 0xf0b4cf48, 0x4e0ffbb8,
    0x72aad10d, 0x26c53a3d, 0xf2bce0f6, 0xb4557581, 0x4a257fdd, 0x8c3182a2, 0xab0b3b86, 0x3d5dfb14,
    0x4f103634, 0xd37b52d7, 0x444eff16, 0xeb0a33d1, 0x6ca86f6e, 0x00284ba7, 0x08387cfa, 0x5fb37586,
]

KDF_SALT = bytes.fromhex(
    "4dd4c2e6b83162090e52b3c7a6733ba41cb2462b829ab58a196b39db57177524f49baf7f08e8d68d26a72e37c1a95a2f1f05a51892aef2949732b62a38aadd58"
)


def _varint(n: int) -> bytes:
    out = bytearray()
    while n > 127:
        out.append((n & 127) | 128)
        n >>= 7
    out.append(n)
    return bytes(out)


def _proto(*fields: Tuple[int, Any, str]) -> bytes:
    out = bytearray()
    for tag, value, ftype in fields:
        if ftype == "sint":
            n = int(value)
            zz = (-n * 2 - 1) if n < 0 else (n * 2)
            out.extend(_varint(tag << 3))
            out.extend(_varint(zz))
        elif ftype == "float":
            out.extend(_varint((tag << 3) | 5))
            out.extend(struct.pack("<f", float(value)))
        else:
            b = value if isinstance(value, (bytes, bytearray)) else str(value).encode("utf-8")
            if len(b) > 0:
                out.extend(_varint((tag << 3) | 2))
                out.extend(_varint(len(b)))
                out.extend(b)
    return bytes(out)


def _get_iv(initial: int, data: bytes) -> int:
    val = initial & 0xFFFFFFFF
    for i, b in enumerate(data):
        if (i & 1) == 0:
            val = ((val >> 4) ^ val ^ ((val << 6) & 0xFFFFFFFF) ^ b) & 0xFFFFFFFF
        else:
            val = (~((val >> 7) ^ val ^ (b | ((val << 12) & 0xFFFFFFFF)))) & 0xFFFFFFFF
    return val


def _iv(query_sm3: bytes, body_md5: bytes, ts: int) -> int:
    return _get_iv(_get_iv(_get_iv(0x20230928, query_sm3), body_md5), struct.pack("<I", ts & 0xFFFFFFFF))


def _sum_md5(data: bytes) -> int:
    check = 0x20220420
    for i in range(12):
        shift = 3 if (i & 1) == 0 else 5
        temp = ((check >> shift) ^ check) & 0xFFFFFFFF
        if (i & 1) == 0:
            check = (data[i] ^ ((check << 7) & 0xFFFFFFFF)) & 0xFFFFFFFF
        else:
            check = (~(data[i] | ((check << 11) & 0xFFFFFFFF))) & 0xFFFFFFFF
        check = (check ^ temp) & 0xFFFFFFFF
    return ((check | 4) ^ 0x01000000) & 0xFFFFFFFF


def _hash_f13_v5(query_sm3: bytes, body_md5: bytes, ts: int) -> bytes:
    iv_v1 = 0x9D4A97C2
    count = (iv_v1 + ts) & 0xFFFFFFFF
    tt = [_rotr32(h, (count + 1) & 255) for h in HASH_TABLE]
    shift = (count + 2) & 7
    pad = bytes([(((x | (x << 8)) >> shift) & 0xFF) for x in (0xFA, 0x45, 0x61, 0xD7)])
    data = query_sm3 + body_md5 + struct.pack("<I", ts & 0xFFFFFFFF) + pad + bytes.fromhex("00000000000001a0")
    di = list(struct.unpack(f">{len(data) // 4}I", data))
    for i in range(112):
        x = di[i + 1]
        y = di[i + 14]
        term = (
            di[i]
            + di[i + 9]
            + (_rotl32(x, 14) ^ _rotl32(x, 25) ^ (x >> 3))
            + (_rotl32(y, 13) ^ _rotl32(y, 15) ^ (y >> 10))
        ) & 0xFFFFFFFF
        di.append(term)

    initial_raw = [
        0x7ABA4FC8, 0x67166507, 0x6403FA00, 0x340F512F,
        984304912, 3005047866, 2874125293, 2152413264,
    ]
    initial = [_rotr32(v, count & 31) for v in initial_raw]
    chosen = [96, 1, 3, 4, 0, 6, 5, 2, 0, 7, 7]
    d = list(initial)
    for i in range(chosen[0]):
        base = (iv_v1 + i) & 0xFFFFFFFF
        n1 = (((d[chosen[3]] ^ d[chosen[4]]) & d[chosen[1]]) ^ d[chosen[3]]) & 0xFFFFFFFF
        n2 = (_rotl32(d[chosen[1]], 26) ^ _rotl32(d[chosen[1]], 21) ^ _rotl32(d[chosen[1]], 7)) & 0xFFFFFFFF
        n4 = (di[base & 127] + n1 + n2 + tt[base & 63] + d[chosen[5]]) & 0xFFFFFFFF
        n5 = (_rotl32(d[chosen[2]], 30) ^ _rotl32(d[chosen[2]], 19) ^ _rotl32(d[chosen[2]], 10)) & 0xFFFFFFFF
        n6 = ((d[chosen[2]] & d[chosen[6]]) | ((d[chosen[2]] | d[chosen[6]]) & d[chosen[7]])) & 0xFFFFFFFF
        old = d[chosen[9]]
        last = d.pop(7)
        d.insert(0, last)
        d[chosen[10]] = (n5 + n6 + n4) & 0xFFFFFFFF
        d[chosen[8]] = (old + n4) & 0xFFFFFFFF

    ret = b"".join(struct.pack(">I", (d[i] + initial[i]) & 0xFFFFFFFF) for i in range(8))
    folded = bytes(a ^ b for a, b in zip(ret[:16], ret[16:32]))
    tail = (_sum_md5(folded) | 0x20) & 0xFFFFFFFF
    return folded + struct.pack("<I", tail)


def _xmxor(data: bytes, key: bytes) -> bytes:
    n = len(data)
    encoded = [0] * n
    for i in range(n):
        at = (i * 4) & 28
        d0 = key[at]
        d1 = key[at + 1]
        v = data[i]
        d2 = (((v << 4) | (v >> 4)) & 0xFF) + d0
        d2 = ((~d2) ^ d1) & 0xFF
        d2 = (((d2 << 3) | (d2 >> 5)) & 0xFF)
        d2 = (d2 + d1) & 0xFF
        d2 = (d2 ^ d0) & 0xFF
        encoded[n - i - 1] = (~d2) & 0xFF

    last = encoded[-1] ^ encoded[-2]
    first = encoded[0]
    encoded[0] = ((~last) + first) & 0xFF
    encoded[1] = ((encoded[0] ^ encoded[-1] ^ 254) + encoded[1]) & 0xFF
    encoded[2] = (
        encoded[2]
        + ((last - first) ^ ((((encoded[1] << 3) | (encoded[1] >> 5)) & 0xFF)) ^ 2)
    ) & 0xFF
    for i in range(n - 4):
        temp = ((((encoded[i + 2] << 3) | (encoded[i + 2] >> 5)) & 0xFF) ^ encoded[i + 1] ^ (i + 3))
        encoded[i + 3] = ((~temp) + encoded[i + 3]) & 0xFF
    encoded[-1] = (encoded[-1] ^ encoded[-2]) & 0xFF
    encoded[0] = ((encoded[0] ^ encoded[1]) + sum(encoded[1:])) & 0xFF
    return bytes(encoded)


class _AesV3V5:
    def __init__(self, key: bytes, timestamp: int) -> None:
        word = timestamp & 3
        self.box = list(V5_SBOX[word * 256:(word + 1) * 256])
        self.con = [
            [2, 0, 3, 1],
            [1, 3, 2, 0],
            [3, 2, 1, 0],
            [2, 3, 1, 0],
        ][word]
        self.order = [
            [0, 9, 14, 15, 4, 13, 2, 7, 8, 1, 6, 3, 12, 5, 10, 11],
            [0, 9, 14, 11, 4, 13, 2, 3, 8, 1, 6, 15, 12, 5, 10, 7],
            [0, 9, 14, 3, 4, 13, 2, 15, 8, 1, 6, 11, 12, 5, 10, 7],
            [0, 9, 14, 15, 4, 13, 2, 3, 8, 1, 6, 11, 12, 5, 10, 7],
        ][word]
        initial_u32 = [0xBBB5DE72, 0xD4638D5B, 0x92A5F73B, 0x89F8A1C9][word]
        initial_s32 = _s32(initial_u32)
        init_bytes = struct.pack("<I", initial_u32) * 4
        expanded = [init_bytes[i] ^ key[i] for i in range(16)] + [0] * 32
        rounds = 8
        for i in range(4, 12):
            at = 4 * (i - 1)
            a, b, c, d = expanded[at], expanded[at + 1], expanded[at + 2], expanded[at + 3]
            if (i & 3) == 0:
                t = ((initial_s32 >> (rounds & 24)) ^ self.box[b]) & 0xFF
                b = self.box[c]
                c = self.box[d]
                d = self.box[a]
                a = t
            rounds += 2
            expanded[at + 4] = a ^ expanded[at - 12]
            expanded[at + 5] = b ^ expanded[at - 11]
            expanded[at + 6] = c ^ expanded[at - 10]
            expanded[at + 7] = d ^ expanded[at - 9]
        self.keys = [expanded[k * 4:(k + 1) * 4] for k in range(12)]

    def _block(self, value: bytes) -> bytes:
        rows = [[value[i * 4 + j] for j in range(4)] for i in range(4)]

        def add_con(offset: int) -> None:
            for i in range(4):
                for j in range(4):
                    rows[i][j] ^= self.keys[offset + i][self.con[j]]

        add_con(0)
        for rnd in (1, 2):
            for i in range(4):
                for j in range(4):
                    rows[i][j] = self.box[rows[i][j]]
            before = [list(r) for r in rows]
            for i in range(4):
                rows[i] = list(before[self.con[i]])
            flat = [x for r in rows for x in r]
            for i in range(16):
                rows[i // 4][i % 4] = flat[self.order[i]]
            if rnd == 1:
                for i in range(4):
                    old = list(rows[i])
                    rows[i] = [old[self.con[j]] for j in range(4)]

                def xt(x: int) -> int:
                    return ((x << 1) ^ (0x1B if (x & 128) else 0)) & 0xFF

                for i in range(4):
                    t = rows[0][i] ^ rows[1][i] ^ rows[2][i] ^ rows[3][i]
                    u = rows[0][i]
                    rows[0][i] = rows[0][i] ^ t ^ xt(rows[0][i] ^ rows[1][i])
                    rows[1][i] = rows[1][i] ^ t ^ xt(rows[1][i] ^ rows[2][i])
                    rows[2][i] = rows[2][i] ^ t ^ xt(rows[2][i] ^ rows[3][i])
                    rows[3][i] = rows[3][i] ^ t ^ xt(rows[3][i] ^ u)
            add_con(rnd * 4)

        for i in range(4):
            for j in range(4):
                rows[i][j] ^= self.keys[4 + i][j]
        return bytes(x for r in rows for x in r)

    def encrypt(self, source: bytes, iv: bytes) -> bytes:
        plaintext = bytearray(32)
        wire = [6, 5, 3, 4, 2, 7, 1, 0]
        compact = [1, 7, 3, 6, 2, 0, 4, 5]
        for i in range(31):
            for j in range(8):
                plaintext[i] |= ((source[i * 8 + j] >> wire[j]) & 1) << compact[j]
        plaintext[31] = 1
        first = self._block(bytes(a ^ b for a, b in zip(plaintext[:16], iv)))
        second = self._block(bytes(a ^ b for a, b in zip(plaintext[16:32], first)))
        key = first + second
        out = bytearray(source)
        for i in range(31):
            for j in range(8):
                at = i * 8 + j
                out[at] = (out[at] & (~(1 << wire[j]) & 0xFF)) | (((key[i] >> compact[j]) & 1) << wire[j])
        return bytes([key[-1]]) + bytes(out)


def _helios_v5(ts: int) -> str:
    rnd = random.getrandbits(32)
    ascii_bytes = hashlib.md5(struct.pack("<I", rnd) + b"8662").hexdigest().encode("ascii")
    words = list(struct.unpack("<4Q", ascii_bytes))
    table = [words[0]]
    b0 = words.pop(0)
    b8 = words.pop(0)
    for i in range(34):
        x8 = ((_rotr64(b8, 8) + b0) & 0xFFFFFFFFFFFFFFFF) ^ i
        words.append(x8)
        x8 ^= _rotr64(b0, 61)
        table.append(x8)
        b0 = x8
        b8 = words.pop(0)
    text = f"{ts}-{V5_LICENSE}-8662".encode("utf-8")
    pad_len = 16 - (len(text) % 16)
    data = text + bytes([pad_len] * pad_len)
    out = bytearray(struct.pack("<I", rnd))
    for at in range(0, len(data), 16):
        a, b = struct.unpack("<2Q", data[at:at + 16])
        for i in range(34):
            b = table[i] ^ ((a + _rotr64(b, 8)) & 0xFFFFFFFFFFFFFFFF)
            a = b ^ _rotr64(a, 61)
        out.extend(struct.pack("<2Q", a, b))
    return base64.b64encode(bytes(out)).decode("ascii")


def _decrypt_spade_url(encoded_url: str, seed_b64: str) -> str:
    padded_val = encoded_url.strip() + "=" * ((4 - len(encoded_url.strip()) % 4) % 4)
    raw = base64.b64decode(padded_val)
    if len(raw) < 20 or raw[0] != 0xA8 or raw[2] != 1 or raw[3] != 0:
        return raw.decode("utf-8", errors="ignore")
    padded_seed = seed_b64.strip() + "=" * ((4 - len(seed_b64.strip()) % 4) % 4)
    seed = base64.b64decode(padded_seed)
    h = hashlib.sha512(hashlib.sha512(seed).digest() + KDF_SALT).digest()
    ct_len = ((len(raw) - 4) // 16) * 16
    pt = AES.new(h[:16], AES.MODE_CBC, iv=h[16:32]).decrypt(raw[4:4 + ct_len])
    end = len(pt)
    pad = pt[-1]
    if 1 <= pad <= 16 and pad <= end:
        end -= pad
    while end > 0 and pt[end - 1] == 0:
        end -= 1
    return pt[:end].decode("utf-8", errors="ignore")


class HongguoV5Client:
    """Thread-safe anonymous V5 client for Hongguo & Fanqie full-episode 1080p streams."""

    PLAYBACK_HOSTS = (
        "reading.snssdk.com",
        "api5-normal-lf.fqnovel.com",
        "api5-normal-sinfonlinea.fqnovel.com",
        "api5-normal-sinfonlineb.fqnovel.com",
    )

    APPLOG_REGISTER_URLS = (
        "https://log5-applog-lf.fqnovel.com/service/2/device_register/?tt_data=a&cronet_version=8d40f833_2026-03-03&ttnet_version=4.2.243.31-douyin&use_store_region_cookie=1",
        "https://log-lq.snssdk.com/service/2/device_register/?tt_data=a&cronet_version=8d40f833_2026-03-03&ttnet_version=4.2.243.31-douyin&use_store_region_cookie=1",
    )

    def __init__(self, base_dir: str) -> None:
        self.base_dir = base_dir
        self._device_file = os.path.join(base_dir, "bin", "sign", "v5_device_cache.json")
        self._fallback_devices_file = os.path.join(base_dir, "bin", "sign", "devices.json")
        self._lock = threading.Lock()
        self._device: Optional[Dict[str, str]] = None
        self._last_register_ts: float = 0.0
        self._process_started = int(time.time() * 1000)
        raw_nonce = base64.urlsafe_b64encode(secrets.token_bytes(18)).decode("ascii").rstrip("=")
        self._device_token = "A" + (raw_nonce + "A" * 24)[:24]

    def _load_fallback_seed_device(self) -> Optional[Dict[str, str]]:
        if os.path.exists(self._device_file):
            try:
                with open(self._device_file, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                if saved.get("device_id") and saved.get("iid") and saved.get("cdid"):
                    return {
                        "device_id": str(saved["device_id"]),
                        "iid": str(saved["iid"]),
                        "cdid": str(saved["cdid"]),
                    }
            except Exception:
                pass
        if os.path.exists(self._fallback_devices_file):
            try:
                with open(self._fallback_devices_file, "r", encoding="utf-8") as f:
                    pool = json.load(f)
                if isinstance(pool, list):
                    for entry in pool:
                        q = entry.get("query") if isinstance(entry, dict) else None
                        if isinstance(q, dict) and q.get("device_id") and q.get("iid") and q.get("cdid"):
                            return {
                                "device_id": str(q["device_id"]),
                                "iid": str(q["iid"]),
                                "cdid": str(q["cdid"]),
                            }
            except Exception:
                pass
        return None

    def _load_or_register_device(self, force_new: bool = False) -> Dict[str, str]:
        with self._lock:
            now = time.time()
            if self._device:
                if not force_new or (now - self._last_register_ts) < 30.0:
                    return dict(self._device)
            if not force_new:
                seeded = self._load_fallback_seed_device()
                if seeded:
                    self._device = seeded
                    return dict(seeded)

            try:
                dev = self._register_anonymous_device()
                self._device = dev
                self._last_register_ts = time.time()
                try:
                    os.makedirs(os.path.dirname(self._device_file), exist_ok=True)
                    with open(self._device_file, "w", encoding="utf-8") as f:
                        json.dump(dev, f, indent=2)
                except Exception:
                    pass
                return dict(dev)
            except Exception as reg_exc:
                self._last_register_ts = time.time()
                fallback = self._device or self._load_fallback_seed_device()
                if fallback:
                    self._device = fallback
                    print(f"[HongguoV5] Anonymous device registration degraded ({reg_exc}); reusing cached device {fallback.get('device_id')}.")
                    return dict(fallback)
                raise

    @staticmethod
    def _register_anonymous_device() -> Dict[str, str]:
        now_ms = int(time.time() * 1000)
        cdid = str(uuid.uuid4())
        openudid = uuid.uuid4().hex[:16]
        doc = {
            "magic_tag": "ss_app_log",
            "header": {
                "display_name": "红果免费短剧",
                "update_version_code": 73932,
                "manifest_version_code": 73932,
                "app_version_minor": "7.3.9.32",
                "aid": 8662,
                "channel": "69310258a",
                "package": "com.phoenix.read",
                "app_version": "7.3.9.32",
                "version_code": 73932,
                "sdk_version": "3.7.0-rc.34-fanqie-xiaoshuo",
                "sdk_target_version": 29,
                "git_hash": "3a88f4e",
                "os": "Android",
                "os_version": "16",
                "os_api": 36,
                "device_model": "25053RT47C",
                "device_brand": "Redmi",
                "device_manufacturer": "Redmi",
                "cpu_abi": "arm64-v8a",
                "release_build": "b5e187f",
                "density_dpi": 520,
                "display_density": "mdpi",
                "resolution": "1280x2772",
                "language": "zh",
                "timezone": 8,
                "access": "wifi",
                "not_request_sender": 0,
                "carrier": "CHINA MOBILE",
                "mcc_mnc": "46000",
                "rom": "eng.root.20231116.160340",
                "rom_version": "W528JS release-keys",
                "cdid": cdid,
                "sig_hash": "56a962410c494bbaf0b58dba20cae56f",
                "openudid": openudid,
                "clientudid": str(uuid.uuid4()),
                "ipv6_list": [],
                "region": "CN",
                "tz_name": "Asia/Shanghai",
                "tz_offset": 28800,
                "sim_region": "cn",
                "sim_serial_number": [],
                "oaid_may_support": False,
                "req_id": str(uuid.uuid4()),
                "device_platform": "android",
                "custom": {
                    "account_region_src": "fallback",
                    "host_bit": 64,
                    "account_region": "cn",
                    "dragon_device_type": "phone",
                },
                "pre_installed_channel": "",
                "apk_first_install_time": now_ms,
                "is_system_app": 0,
                "sdk_flavor": "china",
                "guest_mode": 0,
            },
            "_gen_time": now_ms,
        }
        gz = gzip.compress(json.dumps(doc, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
        rnd = secrets.token_bytes(32)
        derived = hashlib.sha512(hashlib.sha512(rnd).digest() + KDF_SALT).digest()
        inner = hashlib.sha512(gz).digest() + gz
        pad = 16 - (len(inner) % 16)
        padded = inner + bytes([pad] * pad)
        enc = AES.new(derived[:16], AES.MODE_CBC, iv=derived[16:32]).encrypt(padded)
        body = bytes([0x74, 0x63, 0x05, 0x10, 0x00, 0x00]) + rnd + enc

        headers = {
            "User-Agent": "com.phoenix.read/74532 (Linux; U; Android 16; zh_CN; 25053RT47C; Build/BP2A.250605.031.A3;tt-ok/3.12.13.20)",
            "Content-Type": "application/octet-stream;tt-data=a",
            "log-encode-type": "gzip",
            "x-ss-dp": "8662",
            "x-ss-req-ticket": str(now_ms),
            "x-vc-bdturing-sdk-version": "4.0.3.cn",
            "lc": "101",
            "sdk-version": "2",
            "passport-sdk-version": "5051452",
            "x-neptune": "-8|50:51:59:30:40:47:49:39",
            "x-ss-stub": hashlib.md5(body).hexdigest().upper(),
        }
        last_err: Optional[Exception] = None
        for reg_url in HongguoV5Client.APPLOG_REGISTER_URLS:
            try:
                resp = std_requests.post(reg_url, headers=headers, data=body, timeout=12)
                if resp.status_code != 200 or not resp.content:
                    last_err = RuntimeError(f"HTTP {resp.status_code} from {reg_url}")
                    continue
                rj = resp.json()
                did = str(rj.get("device_id_str") or rj.get("device_id") or "")
                iid = str(rj.get("install_id_str") or rj.get("install_id") or "")
                if did and did != "0" and iid and iid != "0":
                    return {"device_id": did, "iid": iid, "cdid": cdid}
                last_err = RuntimeError(f"Empty device_id/install_id from {reg_url}")
            except Exception as exc:
                last_err = exc
        raise RuntimeError(f"Hongguo anonymous device registration failed: {last_err}")

    def _medusa_v5(self, url: str, body: bytes, ts: int, who: Dict[str, str]) -> str:
        q_part = url.split("?", 1)[1].encode("utf-8") if "?" in url else b""
        query_sm3 = sm3_digest(q_part)
        body_md5 = hashlib.md5(body).digest()
        f13 = _hash_f13_v5(query_sm3, body_md5, ts)
        flags = bytes.fromhex("4480000000000000")
        version = who["version_name"]
        brand = who.get("device_brand") or "Redmi"
        dtype = who["device_type"]
        env_launch = random.randint(100, 120)
        env_pid = random.randint(10001, 12000)
        now_ms = int(time.time() * 1000)

        device_info = _proto(
            (1, 1, "sint"), (2, 2, "sint"), (3, "8662", "str"), (4, who["device_id"], "str"),
            (5, self._device_token, "str"), (6, "!noperm!", "str"),
            (7, -888888, "sint"), (8, -888888, "sint"), (9, 3, "sint"), (10, -888888, "sint"),
            (11, "!notset!", "str"), (12, "Asia/Shanghai,8", "str"), (13, "zh_CN", "str"), (14, 4, "sint"),
            (16, 0.0, "float"), (17, 0.0, "float"), (18, 0.0, "float"),
            (19, 0.0, "float"), (20, 0.0, "float"), (21, 0.0, "float"),
            (22, who["os_version"], "str"), (23, 41, "sint"), (24, 36, "sint"),
            (25, self._process_started, "sint"), (26, self._process_started, "sint"),
            (27, self._process_started, "sint"), (28, now_ms, "sint"),
            (29, -1, "sint"), (30, dtype, "str"), (31, brand, "str"), (32, dtype, "str"), (33, dtype, "str"),
            (34, brand, "str"), (35, brand, "str"), (36, brand, "str"), (38, 31, "sint"),
        )
        env = _proto(
            (1, env_launch, "sint"), (2, 247235599, "sint"), (3, 247235596, "sint"),
            (5, 7, "sint"), (6, "v04.10.03.04-bugfix", "str"), (7, env_pid, "sint"),
            (8, who["channel"], "str"), (12, device_info, "bytes"),
            (13, _proto((1, ts, "sint"), (2, -2, "sint"), (4, 200, "sint")), "bytes"),
            (14, version, "str"),
        )
        message = _proto(
            (1, V5_MAGIC, "bytes"), (2, 5, "sint"), (3, random.getrandbits(32), "sint"),
            (4, "8662", "str"), (5, who["device_id"], "str"), (6, V5_LICENSE, "str"),
            (7, version, "str"), (8, "v04.10.03-ml-android", "str"), (9, 0x040A0300, "sint"),
            (10, flags, "bytes"), (12, ts, "sint"), (13, f13, "bytes"), (14, query_sm3[:6], "bytes"),
            (15, _proto((1, 305, "sint"), (2, 4, "sint"), (3, 694367, "sint"), (5, 1621072674, "sint")), "bytes"),
            (16, self._device_token, "str"),
            (17, ts, "sint"), (20, "none", "str"), (21, V5_FIELD21, "sint"), (23, env, "bytes"),
            (24, '{"cmr":16777216,"cmr2":16777216,"un_h":11,"vpn":0,"kd":0,"dyn":"","do":1,"tk":true}', "str"),
        )

        nonce = random.getrandbits(32)
        h = sm3_digest(V5_SIGN_KEY + struct.pack("<I", nonce) + V5_SIGN_KEY)
        high = (nonce >> 16) & 255
        seed_u32 = (~(((high << 11) | (nonce >> 24)) ^ (high >> 5) ^ high)) & 0xFFFFFFFF
        seed = struct.pack("<I", seed_u32)
        transformed = bytearray((flags + _xmxor(message, h))[::-1])
        for i in range(len(transformed)):
            transformed[i] ^= seed[(~i) & 3]

        check = (0x18000001 | ((query_sm3[0] & 63) << 14) | ((f13[0] & 63) << 8)) & 0xFFFFFFFF
        packed = (
            bytes([0xCA])
            + struct.pack("<I", random.getrandbits(32))
            + struct.pack("<I", check)
            + bytes(transformed)
            + bytes([(nonce >> 16) & 0xFF, (nonce >> 24) & 0xFF])
        )
        encrypted = _AesV3V5(hashlib.md5(V5_SIGN_KEY[:16]).digest(), ts).encrypt(
            packed, hashlib.md5(V5_SIGN_KEY[16:32]).digest()
        )
        prefix = bytearray(struct.pack("<I", 5) + V5_MAGIC)
        ts_le = struct.pack("<I", ts & 0xFFFFFFFF)
        for i in range(len(prefix)):
            prefix[i] ^= ts_le[i & 3]
        final = bytes(prefix) + bytes([nonce & 0xFF, (nonce >> 8) & 0xFF, 0, 1]) + encrypted
        return base64.b64encode(final).decode("ascii")

    def _sign_v5_request(self, base_url: str, query_values: Dict[str, str], gz_body: bytes) -> Tuple[str, Dict[str, str]]:
        now_ms = int(time.time() * 1000)
        ts = int(now_ms // 1000)
        body_md5 = hashlib.md5(gz_body).digest()
        for offset in range(2048):
            ticket = now_ms + offset
            q_map = dict(query_values)
            q_map["_rticket"] = str(ticket)
            q_str = "&".join(
                f"{urllib.parse.quote(k, safe='-_.~')}={urllib.parse.quote(v, safe='-_.~')}"
                for k, v in q_map.items()
            )
            if (_iv(sm3_digest(q_str.encode("utf-8")), body_md5, ts) & 15) != 12:
                continue
            full_url = f"{base_url}?{q_str}"
            ua_ver = q_map.get("version_code", "74532")
            dtype = q_map.get("device_type", "25053RT47C")
            os_ver = q_map.get("os_version", "16")
            headers = {
                "User-Agent": (
                    f"com.phoenix.read/{ua_ver} "
                    f"(Linux; U; Android {os_ver}; zh_CN; {dtype}; Build/BP2A.250605.031.A3;tt-ok/3.12.13.20)"
                ),
                "Accept": "application/json",
                "Content-Encoding": "gzip",
                "Content-Type": "application/json; charset=utf-8",
                "passport-sdk-version": "5051452",
                "sdk-version": "2",
                "x-ss-dp": str(q_map.get("aid", "8662")),
                "x-tt-store-region": "cn",
                "x-tt-store-region-src": "uid",
                "x-khronos": str(ts),
                "x-helios": _helios_v5(ts),
                "x-medusa": self._medusa_v5(full_url, gz_body, ts, q_map),
                "x-ss-stub": body_md5.hex().upper(),
            }
            if q_map.get("iid"):
                headers["Cookie"] = f"install_id={q_map['iid']}"
            return full_url, headers
        raise RuntimeError("Unable to select V5 digest branch 12.")

    @staticmethod
    def _decode_track_url(raw_val: str, key_seed: str) -> str:
        val = str(raw_val or "").strip()
        if not val:
            return ""
        if not val.startswith("http"):
            try:
                if key_seed:
                    val = _decrypt_spade_url(val, key_seed)
                else:
                    padded = val + "=" * ((4 - len(val) % 4) % 4)
                    val = base64.b64decode(padded).decode("utf-8")
            except Exception:
                return ""
        return val if val.startswith("http") else ""

    @staticmethod
    def _extract_best_track(vmodel: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        vl = vmodel.get("video_list")
        if not vl:
            return None
        items = list(vl.values()) if isinstance(vl, dict) else list(vl)
        key_seed = str(vmodel.get("key_seed") or "").strip()
        model_duration = float(vmodel.get("video_duration") or 0.0)

        scored: List[Tuple[int, Dict[str, Any]]] = []
        for tr in items:
            if not isinstance(tr, dict):
                continue
            meta = tr.get("video_meta") if isinstance(tr.get("video_meta"), dict) else {}
            codec = " ".join([
                str(tr.get("codec_type") or ""),
                str(meta.get("codec_type") or ""),
                str(tr.get("gear_des_key") or ""),
            ]).lower()
            if "bytevc2" in codec or re.search(r"(^|[^a-z0-9])bvc2([^a-z0-9]|$)", codec):
                continue

            raw_url = HongguoV5Client._decode_track_url(
                tr.get("main_url") or tr.get("play_url") or tr.get("backup_url_1") or tr.get("backup_url") or "",
                key_seed,
            )
            if not raw_url:
                continue
            # Never select a truncated 30-second share preview stream
            q_params = urllib.parse.parse_qs(urllib.parse.urlparse(raw_url).query)
            if "end" in q_params and str(q_params["end"][0]).isdigit() and int(q_params["end"][0]) <= 35:
                continue

            backup_url = HongguoV5Client._decode_track_url(
                tr.get("backup_url_1") or tr.get("backup_url") or "",
                key_seed,
            )
            if backup_url == raw_url:
                backup_url = ""

            defn = str(tr.get("definition") or meta.get("definition") or "").lower()
            m_res = re.search(r"(\d+)", defn)
            res_num = int(m_res.group(1)) if m_res else 0
            width = int(tr.get("vwidth") or meta.get("vwidth") or 0)
            height = int(tr.get("vheight") or meta.get("vheight") or 0)
            bitrate = int(tr.get("bitrate") or meta.get("bitrate") or meta.get("real_bitrate") or 0)
            score = res_num * 10_000_000 + width * height + (bitrate // 1000)

            enc = tr.get("encrypt_info") if isinstance(tr.get("encrypt_info"), dict) else {}
            spade_a = str(tr.get("spade_a") or enc.get("spade_a") or "").strip()
            kid = str(tr.get("kid") or enc.get("kid") or "").strip()
            size = int(tr.get("size") or meta.get("size") or 0)
            track_dur = float(tr.get("duration") or meta.get("duration") or model_duration or 0.0)

            scored.append((
                score,
                {
                    "main_url": raw_url,
                    "backup_url": backup_url,
                    "spade_a": spade_a,
                    "kid": kid,
                    "definition": defn or f"{min(width, height)}p",
                    "codec_type": str(tr.get("codec_type") or meta.get("codec_type") or ""),
                    "size": size,
                    "duration": track_dur,
                },
            ))

        if not scored:
            return None
        scored.sort(key=lambda pair: pair[0], reverse=True)
        return scored[0][1]

    def resolve_stream(self, vid: str, session: Optional[std_requests.Session] = None) -> Optional[Dict[str, Any]]:
        vid_clean = str(vid).strip()
        if not vid_clean.isdigit():
            return None

        http = session or std_requests.Session()
        for attempt in range(2):
            dev = self._load_or_register_device(force_new=(attempt > 0))
            q_base = {
                "aid": "8662",
                "app_name": "novelread",
                "version_code": "74532",
                "version_name": "7.4.5.32",
                "update_version_code": "74532",
                "manifest_version_code": "74532",
                "os": "android",
                "ssmix": "a",
                "channel": "update_64",
                "device_platform": "android",
                "device_type": "25053RT47C",
                "device_brand": "Redmi",
                "os_version": "16",
                "os_api": "36",
                "ac": "wifi",
                "language": "zh",
                "host_abi": "arm64-v8a",
                "iid": dev["iid"],
                "cdid": dev["cdid"],
                "device_id": dev["device_id"],
            }
            payload = {
                "biz_param": {
                    "detail_page_version": 0,
                    "device_level": 4,
                    "disable_digg_stat": False,
                    "disable_video_relate_book": False,
                    "need_all_video_definition": True,
                    "need_mp4_align": False,
                    "use_os_player": False,
                    "use_server_dns": False,
                    "video_platform": 1024,
                },
                "mixed_video_id_map": {"1004": [vid_clean]},
                "dr_scene": "preload",
            }
            gz_body = gzip.compress(json.dumps(payload, separators=(",", ":")).encode("utf-8"))

            for host in self.PLAYBACK_HOSTS:
                try:
                    endpoint = f"https://{host}/novel/player/multi_video_model/preload/v1"
                    signed_url, headers = self._sign_v5_request(endpoint, q_base, gz_body)
                    resp = http.post(signed_url, headers=headers, data=gz_body, timeout=15)
                    if resp.status_code != 200 or not resp.content:
                        continue
                    rj = resp.json()
                    if rj.get("code") not in (0, None):
                        continue
                    data_block = rj.get("data") or {}
                    entries = data_block.get("1004") if isinstance(data_block.get("1004"), dict) else data_block
                    entry = entries.get(vid_clean) if isinstance(entries, dict) else None
                    if not isinstance(entry, dict):
                        continue
                    vmodel_raw = entry.get("video_model")
                    vmodel = json.loads(vmodel_raw) if isinstance(vmodel_raw, str) else vmodel_raw
                    if not isinstance(vmodel, dict):
                        continue

                    best = self._extract_best_track(vmodel)
                    if not best:
                        # ByteVC2-only fallback via VOD fallback_api
                        fb_raw = vmodel.get("fallback_api")
                        fb_url = fb_raw.get("fallback_api") if isinstance(fb_raw, dict) else (fb_raw if isinstance(fb_raw, str) else "")
                        if fb_url and fb_url.startswith("https://"):
                            for codec_id in ("1", "3"):
                                sep = "&" if "?" in fb_url else "?"
                                r_fb = http.get(f"{fb_url}{sep}codec_type={codec_id}", headers={"Accept": "application/json"}, timeout=12)
                                if r_fb.status_code == 200 and r_fb.content:
                                    fb_data = r_fb.json().get("video_info", {}).get("data")
                                    if isinstance(fb_data, dict):
                                        best = self._extract_best_track(fb_data)
                                        if best:
                                            break
                    if best:
                        best["expire_time"] = int(entry.get("expire_time") or 0)
                        if not best.get("duration") and vmodel.get("video_duration"):
                            try:
                                best["duration"] = float(vmodel["video_duration"])
                            except Exception:
                                pass
                        return best
                except Exception as exc:
                    print(f"[HongguoV5] Host {host} error for vid {vid_clean}: {exc}")
                    continue
        return None


def fetch_full_series_detail(series_id: str, sign_fn: Any, session: Optional[std_requests.Session] = None) -> Optional[Dict[str, Any]]:
    """
    Calls signed `POST /novel/player/video_detail/v1/` to fetch the complete episode list
    (all 100+ numeric `vid`s, titles, durations, and HD cover) instead of the 5-EP web preview.
    """
    sid = str(series_id).strip()
    if not sid.isdigit():
        return None

    http = session or std_requests.Session()
    for aid, app_name, ua, host in (
        (
            1967,
            "novelapp",
            "com.dragon.read/73532 (Linux; U; Android 12; en_US; SM-F956B; Build/V417IR;tt-ok/3.12.13.20)",
            "api5-normal-sinfonlineb.fqnovel.com",
        ),
        (
            8662,
            "fqnovel_hongguo",
            "com.hongguo.novel/7.3.7.32 (Linux; Android 13; SM-G991B)",
            "api5-normal-sinfonlinea.fqnovel.com",
        ),
    ):
        try:
            d_params = (
                f"iid=885566277457258&device_id=7269718763266737669&ac=wifi&channel=googleplay"
                f"&aid={aid}&app_name={app_name}&version_code=73532&version_name=7.3.5.32"
                f"&device_platform=android&os=android&device_type=SM-F956B&device_brand=Samsung"
                f"&language=en&os_api=32&os_version=12"
            )
            payload_dict = {
                "biz_param": {
                    "detail_page_version": 1,
                    "disable_digg_stat": False,
                    "disable_video_relate_book": False,
                    "need_all_video_definition": False,
                    "need_mp4_align": False,
                    "screen_width_px": "900",
                    "source": 5,
                    "use_os_player": False,
                    "use_server_dns": False,
                    "video_id_type": 1,
                },
                "series_id": sid,
            }
            payload_str = json.dumps(payload_dict)
            sigs = sign_fn(d_params, int(aid), data=payload_str)
            if not sigs:
                continue
            detail_api = f"https://{host}/novel/player/video_detail/v1/?{d_params}"
            headers_auth = {
                "User-Agent": ua,
                "Accept": "application/json",
                "Content-Type": "application/json; charset=utf-8",
                "x-argus": sigs.get("x-argus", ""),
                "x-gorgon": sigs.get("x-gorgon", ""),
                "x-ladon": sigs.get("x-ladon", ""),
                "x-khronos": sigs.get("x-khronos", ""),
                "x-ss-req-ticket": sigs.get("x-ss-req-ticket", ""),
                "x-ss-stub": sigs.get("x-ss-stub", ""),
            }
            resp = http.post(detail_api, headers=headers_auth, data=payload_str, timeout=12)
            if resp.status_code != 200 or not resp.content:
                continue
            v_data = resp.json().get("data", {}).get("video_data", {})
            v_list = v_data.get("video_list") or []
            if v_list:
                return v_data
        except Exception as exc:
            print(f"[HongguoDetail] AID {aid} lookup error for {sid}: {exc}")
    return None
