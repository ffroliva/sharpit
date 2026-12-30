"""The library functions the security checks watch, and what the arguments of one call ask for.

Each reader answers what its row names, or None when there is nothing to report. A reader is given what its watch names
and nothing else: a parsed document, digested data, a key, an initialization vector or a text is never named here. No
library is imported, and one that is not loaded is waited for.
"""

from __future__ import annotations

import re
from functools import partial

from sharpit.engine.sensors.sinks.watch import Argument, Watch

# ``xml.sax.handler.feature_external_ges``: a name that is compared, never an address that is opened
EXTERNAL_ENTITIES = "http://xml.org/sax/features/external-general-entities"  # NOSONAR - importing it loads xml.sax


def external_entities(parser: str, name: str, state: bool) -> str | None:
    """``parser`` when the call turns external entity resolution on. Python's parsers leave it off by default."""
    return parser if state and name == EXTERNAL_ENTITIES else None


def _set_feature(module: str, parser: str) -> Watch:
    read = partial(external_entities, f"{module}.{parser}")
    return Watch(module, f"{parser}.setFeature", read, (Argument("name"), Argument("state", (bool, int))))


# a filter hands the call on from the standard library, where it would only be counted, so it is watched itself
XML_PARSERS = (_set_feature("xml.sax.expatreader", "ExpatParser"), _set_feature("xml.sax.saxutils", "XMLFilterBase"))


# BootUI's names: MD5, MD2, SHA-1, SHA1, and SHA, or their object identifiers, with or without ``OID.``
_WEAK_DIGEST = re.compile(
    r"(OID\.)?(MD5|MD2|SHA|SHA-?1|1\.2\.840\.113549\.2\.[52]|1\.3\.14\.3\.2\.26)", re.ASCII | re.IGNORECASE
)


def weak_digest(name: str, usedforsecurity: bool | None) -> str | None:
    """``name`` when it is a weak digest's, unless the call says ``usedforsecurity=False``."""
    return None if usedforsecurity is False or not _WEAK_DIGEST.fullmatch(name) else name


# only the literal False says that a digest is not for security, so a value of another type still gives a row
_FOR_SECURITY = Argument("usedforsecurity", (bool,), optional=True, any_type=True)
DIGESTS = (Watch("hashlib", "new", weak_digest, (Argument("name"), _FOR_SECURITY)),)


# BootUI's weak ciphers, by the names the libraries give them: weak in any mode, and weak in ECB mode
_WEAK_CIPHERS = frozenset(("DES", "DES3", "TripleDES", "ARC4"))
_BLOCK_CIPHERS = frozenset(("AES", "AES128", "AES256", "Blowfish", "RC2", "ARC2"))
_MODES = {1: "ECB", 2: "CBC", 3: "CFB", 5: "OFB", 6: "CTR", 7: "OPENPGP", 9: "EAX"}  # PyCryptodome's, of DES and DES3


def weak_cipher(algorithm: str, mode: str | None) -> str | None:
    """What the call asks for when it is DES, Triple DES or RC4 in any mode, or a block cipher in ECB mode."""
    if algorithm in _WEAK_CIPHERS or (mode == "ECB" and algorithm in _BLOCK_CIPHERS):
        return algorithm if mode is None else f"{algorithm}/{mode}"
    return None


def _cipher_object(algorithm: str, mode: str) -> str | None:
    """Both by the names of their classes; a stream cipher is given None as its mode."""
    return weak_cipher(algorithm, None if mode == "NoneType" else mode)


def _new_cipher(algorithm: str, mode: int | None = None) -> str | None:
    return weak_cipher(algorithm, None if mode is None else _MODES.get(mode))


# ``own_calls=False``: PyCryptodome makes its GCM and other modes from AES in ECB mode
CRYPTOGRAPHY = (
    Watch(
        "cryptography.hazmat.primitives.ciphers.base",
        "Cipher.__init__",
        _cipher_object,
        (Argument("algorithm", None), Argument("mode", None)),
        own_calls=False,
    ),
)


def _pycryptodome(package: str) -> tuple[Watch, ...]:
    def new(cipher: str, *mode: Argument) -> Watch:
        return Watch(f"{package}.Cipher.{cipher}", "new", partial(_new_cipher, cipher), mode, own_calls=False)

    blocks = ("DES", "DES3", "AES", "Blowfish", "ARC2")
    return (*(new(cipher, Argument("mode", (int,))) for cipher in blocks), new("ARC4"))


CRYPTO, CRYPTODOME = _pycryptodome("Crypto"), _pycryptodome("Cryptodome")


# the one copy of what the checks see and what they do not: the sensor's limitation and the tool's text both use it
CHECKS_SCOPE = (
    "A weak digest is seen where hashlib.new is asked for MD5, MD2, or SHA-1; hashlib.md5(), hashlib.sha1(),"
    " hashlib.file_digest(), hmac, and the digests of other libraries are not seen. The Security advisor rule"
    " SEC-SRC-002 reads the application's source for hashlib.md5() and hashlib.sha1(). A weak cipher is seen where"
    " Cipher of cryptography, or new of DES, DES3, ARC4, AES, Blowfish, or ARC2 in Crypto.Cipher or Cryptodome.Cipher,"
    " is asked for DES, Triple DES, or RC4 in any mode, or for AES, Blowfish, or RC2 in ECB mode; another cipher in ECB"
    " mode, a constructor written in C or Rust such as AESGCM, what these libraries ask of themselves, and the ciphers"
    " of other libraries are not seen. An XML parser is seen where setFeature turns external entities on for an xml.sax"
    " parser or filter; lxml, another SAX reader, and a handler set on a pyexpat parser are not seen."
)
