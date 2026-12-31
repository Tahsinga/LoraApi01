"""Quantum POS password encryption, so a restore script can create users who can log in.

Same as Quantum PublicFunctions.Encrypt (and POSViewer EncryptQuantumPassword):
AES-256-CBC with PKCS7 padding, key and IV from PBKDF2-SHA1 of "gRACE{coid}gLORY",
over the password as UTF-16LE, written as base64. Plain Python, no extra packages.
"""
import base64
import hashlib

_SALT = bytes([73, 118, 97, 110, 32, 77, 101, 100, 118, 101, 100, 101, 118])


def _sbox():
    box = [0] * 256
    p = q = 1
    while True:
        p = p ^ ((p << 1) & 0xFF) ^ (0x1B if p & 0x80 else 0)
        q ^= q << 1
        q ^= q << 2
        q ^= q << 4
        q &= 0xFF
        if q & 0x80:
            q ^= 0x09
        x = q ^ ((q << 1) | (q >> 7)) ^ ((q << 2) | (q >> 6)) ^ ((q << 3) | (q >> 5)) ^ ((q << 4) | (q >> 4))
        box[p] = (x ^ 0x63) & 0xFF
        if p == 1:
            break
    box[0] = 0x63
    return box


SBOX = _sbox()


def _xtime(a):
    return ((a << 1) ^ 0x1B) & 0xFF if a & 0x80 else a << 1


def _expand_key(key):
    words = [list(key[i:i + 4]) for i in range(0, 32, 4)]
    rcon = 1
    for i in range(8, 60):
        temp = list(words[i - 1])
        if i % 8 == 0:
            temp = temp[1:] + temp[:1]
            temp = [SBOX[b] for b in temp]
            temp[0] ^= rcon
            rcon = _xtime(rcon)
        elif i % 8 == 4:
            temp = [SBOX[b] for b in temp]
        words.append([a ^ b for a, b in zip(words[i - 8], temp)])
    return [sum(words[r * 4:r * 4 + 4], []) for r in range(15)]


def _encrypt_block(block, round_keys):
    s = [b ^ k for b, k in zip(block, round_keys[0])]
    for rnd in range(1, 15):
        s = [SBOX[b] for b in s]
        s = [s[(i + 4 * (i % 4)) % 16] for i in range(16)]  # shift rows (column-major state)
        if rnd != 14:
            mixed = []
            for c in range(4):
                a = s[c * 4:c * 4 + 4]
                t = a[0] ^ a[1] ^ a[2] ^ a[3]
                mixed += [a[i] ^ t ^ _xtime(a[i] ^ a[(i + 1) % 4]) for i in range(4)]
            s = mixed
        s = [b ^ k for b, k in zip(s, round_keys[rnd])]
    return s


def encrypt_quantum_password(clear_text, coid):
    derived = hashlib.pbkdf2_hmac('sha1', f'gRACE{int(coid)}gLORY'.encode('utf-8'), _SALT, 1000, 48)
    round_keys = _expand_key(derived[:32])
    previous = list(derived[32:48])
    data = str(clear_text).encode('utf-16-le')
    pad = 16 - len(data) % 16
    data += bytes([pad]) * pad
    out = bytearray()
    for start in range(0, len(data), 16):
        block = [b ^ p for b, p in zip(data[start:start + 16], previous)]
        previous = _encrypt_block(block, round_keys)
        out += bytes(previous)
    return base64.b64encode(bytes(out)).decode('ascii')
