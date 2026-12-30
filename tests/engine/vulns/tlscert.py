"""A self-signed TLS certificate made at run time with the standard library, so no private key is committed."""

import base64
import hashlib
import random
from datetime import UTC, datetime, timedelta
from pathlib import Path

_SMALL_PRIMES = [n for n in range(3, 2000, 2) if all(n % d for d in range(3, int(n**0.5) + 1, 2))]
_NULL = b"\x05\x00"
_EXPONENT = 65537


def _der(tag: int, *parts: bytes) -> bytes:
    body = b"".join(parts)
    size = len(body)
    if size < 128:
        return bytes([tag, size]) + body
    length = size.to_bytes((size.bit_length() + 7) // 8)
    return bytes([tag, 0x80 | len(length)]) + length + body


def _sequence(*parts: bytes) -> bytes:
    return _der(0x30, *parts)


def _integer(value: int) -> bytes:
    return _der(0x02, value.to_bytes(value.bit_length() // 8 + 1))


def _oid(dotted: str) -> bytes:
    first, second, *rest = map(int, dotted.split("."))
    out = bytearray([first * 40 + second])
    for arc in rest:
        groups = [arc & 0x7F]
        while arc := arc >> 7:
            groups.append(0x80 | (arc & 0x7F))
        out.extend(reversed(groups))
    return _der(0x06, bytes(out))


def _extension(dotted: str, value: bytes, *, critical: bool = False) -> bytes:
    return _sequence(_oid(dotted), b"\x01\x01\xff" if critical else b"", _der(0x04, value))


def _prime(rng: random.Random) -> int:
    while True:
        candidate = rng.getrandbits(1024) | (3 << 1022) | 1
        if (
            all(candidate % small for small in _SMALL_PRIMES)
            and (candidate - 1) % _EXPONENT
            and all(pow(base, candidate - 1, candidate) == 1 for base in (2, 3, 5, 7))
        ):
            return candidate


def _pem(label: str, der: bytes) -> str:
    text = base64.encodebytes(der).decode("ascii")
    return f"-----BEGIN {label}-----\n{text}-----END {label}-----\n"


def write_certificate(directory: Path, subject_alt_name: bytes) -> tuple[Path, Path]:
    """The certificate and key files of a self-signed authority that is also the server's certificate."""
    rng = random.Random(7)  # a fixed seed keeps the run time the same; the key protects nothing
    p, q = _prime(rng), _prime(rng)
    modulus, private = p * q, pow(_EXPONENT, -1, (p - 1) * (q - 1))
    public_key = _sequence(_integer(modulus), _integer(_EXPONENT))
    key_id = hashlib.sha1(public_key, usedforsecurity=False).digest()
    algorithm = _sequence(_oid("1.2.840.113549.1.1.11"), _NULL)
    name = _sequence(_der(0x31, _sequence(_oid("2.5.4.3"), _der(0x0C, b"sharpit test"))))
    now = datetime.now(UTC)
    validity = [
        _der(0x17, f"{now + timedelta(days=days):%y%m%d%H%M%SZ}".encode()) for days in (-1, 1)
    ]  # yesterday to tomorrow
    extensions = _sequence(
        _extension("2.5.29.19", _sequence(b"\x01\x01\xff"), critical=True),  # basicConstraints CA:TRUE
        _extension("2.5.29.15", _der(0x03, b"\x02\x84"), critical=True),  # digitalSignature, keyCertSign
        _extension("2.5.29.14", _der(0x04, key_id)),
        _extension("2.5.29.35", _sequence(_der(0x80, key_id))),
        _extension("2.5.29.17", _sequence(subject_alt_name)),
    )
    body = _sequence(
        _der(0xA0, _integer(2)),
        _integer(1),
        algorithm,
        name,
        _sequence(*validity),
        name,
        _sequence(_sequence(_oid("1.2.840.113549.1.1.1"), _NULL), _der(0x03, b"\x00", public_key)),
        _der(0xA3, extensions),
    )
    digest = _sequence(_sequence(_oid("2.16.840.1.101.3.4.2.1"), _NULL), _der(0x04, hashlib.sha256(body).digest()))
    padded = b"\x00\x01" + b"\xff" * (256 - 3 - len(digest)) + b"\x00" + digest
    signature = pow(int.from_bytes(padded), private, modulus).to_bytes(256)
    certificate = _sequence(body, algorithm, _der(0x03, b"\x00", signature))
    key = _sequence(
        *map(
            _integer,
            (0, modulus, _EXPONENT, private, p, q, private % (p - 1), private % (q - 1), pow(q, -1, p)),
        )
    )
    cert_file, key_file = directory / "cert.pem", directory / "key.pem"
    cert_file.write_text(_pem("CERTIFICATE", certificate), encoding="ascii")
    key_file.write_text(_pem("RSA PRIVATE KEY", key), encoding="ascii")
    return cert_file, key_file


def ip_name(address: bytes) -> bytes:
    return _der(0x87, address)


def dns_name(name: str) -> bytes:
    return _der(0x82, name.encode("ascii"))
