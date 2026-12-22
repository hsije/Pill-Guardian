"""MAP device-binding request signing: RFC 9421 with ecdsa-p256-sha256, label `maix`.

Written against "MaixCAM 设备绑定对接指南" (maixcam-device-binding.md, 2026-11-11). Only the Python standard
library and the `openssl` command are used, because the MaixCAM2 image has no `cryptography` package but does
have OpenSSL 3.0.2 (measured on a real board). The private key never leaves the device and is never logged.

Wire format (all of it comes from the guide):
  covered fields, in order:  "@method" "@authority" "@path" "@query"  [+ "authorization"]  [+ "content-type" "content-digest"]
  Signature-Input:           maix=(<fields>);created=<unix s>;nonce="<16 random bytes, base64url, no padding>";alg="ecdsa-p256-sha256"
  signature base:            one `"name": value` line per field, then `"@signature-params": <the params above>`,
                             joined with LF, no trailing newline
  signature:                 r (32 bytes, big endian) || s (32 bytes), standard Base64, header `Signature: maix=:<b64>:`
  public key for the claim:  SubjectPublicKeyInfo DER of the P-256 key, base64url without `=`

This module builds and signs requests; it does not send them. What the guide leaves open (signing of
/v1/audio/speech, of the realtime WebSocket upgrade whose URL has a query string, the MaixCAM2 model label,
whether the factory device list is still used) is deliberately not guessed here: see INTEGRATION.md.
"""
import base64
import hashlib
import json
import os
import secrets
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

ALG = "ecdsa-p256-sha256"
LABEL = "maix"
SPKI_P256_LENGTH = 91
SPKI_PREFIX = bytes.fromhex("3059301306072a8648ce3d020106082a8648ce3d030107034200")  # SEQUENCE{ id-ecPublicKey, prime256v1, BIT STRING }
MAX_SIGNATURE_AGE_S = 60
MAX_FUTURE_SKEW_S = 10
OPENSSL = "openssl"


class SignatureError(RuntimeError):
    """Something prevents a valid signature. The message never contains a key, nonce, ticket or signature."""


def b64url(data):
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def b64url_decode(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


# ---------------------------------------------------------------- DER <-> r||s (the part that is easy to get wrong)

def _read_length(data, i):
    if i >= len(data):
        raise SignatureError("truncated DER")
    first = data[i]
    if first < 0x80:
        return first, i + 1
    n = first & 0x7F
    if n == 0 or n > 2 or i + 1 + n > len(data):
        raise SignatureError("unsupported DER length")
    return int.from_bytes(data[i + 1:i + 1 + n], "big"), i + 1 + n


def _read_integer(data, i):
    if i >= len(data) or data[i] != 0x02:
        raise SignatureError("expected a DER INTEGER")
    length, i = _read_length(data, i + 1)
    value = data[i:i + length]
    if len(value) != length or length == 0:
        raise SignatureError("truncated DER INTEGER")
    return int.from_bytes(value, "big"), i + length


def der_to_raw(der):
    """ECDSA-Sig-Value (DER SEQUENCE of two INTEGERs) -> 32-byte big-endian r || 32-byte big-endian s."""
    if not der or der[0] != 0x30:
        raise SignatureError("not a DER SEQUENCE")
    length, i = _read_length(der, 1)
    if i + length != len(der):
        raise SignatureError("DER length does not match")
    r, i = _read_integer(der, i)
    s, i = _read_integer(der, i)
    if i != len(der):
        raise SignatureError("trailing bytes after the signature")
    if not (0 < r < 1 << 256 and 0 < s < 1 << 256):
        raise SignatureError("r or s out of range for P-256")
    return r.to_bytes(32, "big") + s.to_bytes(32, "big")


def raw_to_der(raw):
    """The inverse, used by tests and by self-verification."""
    if len(raw) != 64:
        raise SignatureError("a raw ECDSA P-256 signature is 64 bytes")

    def integer(value):
        body = value.to_bytes(32, "big").lstrip(b"\x00") or b"\x00"
        if body[0] & 0x80:
            body = b"\x00" + body
        return b"\x02" + bytes([len(body)]) + body
    body = integer(int.from_bytes(raw[:32], "big")) + integer(int.from_bytes(raw[32:], "big"))
    return b"\x30" + (bytes([len(body)]) if len(body) < 0x80 else b"\x81" + bytes([len(body)])) + body


# ---------------------------------------------------------------- the device key

def _run(args, input_bytes=None):
    try:
        r = subprocess.run([OPENSSL, *args], input=input_bytes, capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise SignatureError(f"openssl is not usable: {type(e).__name__}")
    if r.returncode:
        raise SignatureError("openssl failed: " + r.stderr.decode(errors="replace").strip().splitlines()[-1][:120])
    return r.stdout


@dataclass
class DeviceKey:
    """A P-256 private key in a file that only the app can read (mode 0600, kept out of backups and exports)."""
    path: Path

    @classmethod
    def load_or_create(cls, path):
        path = Path(path)
        if not path.is_file():
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".%d.tmp" % os.getpid())
            os.close(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))  # private from the first byte
            try:
                tmp.write_bytes(_run(["ecparam", "-name", "prime256v1", "-genkey", "-noout"]))
                os.chmod(tmp, 0o600)
                os.replace(tmp, path)
            finally:
                if tmp.exists():
                    tmp.unlink()
        key = cls(path)
        key.public_spki()  # fail now, not at the first request, if the file is not a P-256 key
        return key

    def public_spki(self):
        der = _run(["ec", "-in", str(self.path), "-pubout", "-outform", "DER"])
        if len(der) != SPKI_P256_LENGTH or not der.startswith(SPKI_PREFIX):
            raise SignatureError("the device key is not a P-256 key")
        return der

    def public_key_for_claim(self):
        return b64url(self.public_spki())

    def sign(self, message):
        """Raw 64-byte r||s over `message` (SHA-256 is applied by openssl).

        The message goes to openssl on standard input, never through a file: for an authenticated request it
        contains the device API key (the `authorization` line of the signature base)."""
        return der_to_raw(_run(["dgst", "-sha256", "-sign", str(self.path)], input_bytes=message))


# ---------------------------------------------------------------- building one signed request

@dataclass
class SignedRequest:
    method: str
    url: str
    headers: dict
    body: bytes | None   # the exact bytes that were signed and must be sent, or None for GET


def canonical_body(payload):
    """The one serialisation that is both digested and sent. Compact, UTF-8, not escaped, no spaces."""
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def build(key, method, url, payload=None, api_key=None, now=None, nonce=None, body=None, sign_query=None):
    """Sign one request. `payload` is a dict for POST (`{}` is sent as the two bytes `{}`); pass `body` to sign
    exact pre-serialised bytes. `sign_query` signs a URL that HAS a query string (the realtime WebSocket handshake):
    it must be exactly '?' plus the URL's own query. Returns the headers and the body bytes to send."""
    method = method.upper()
    parts = urlsplit(url)
    if method not in ("GET", "POST") or parts.scheme != "https" or not parts.hostname:
        raise SignatureError("only https GET and POST requests are signed")
    if parts.fragment or parts.username or parts.password or "#" in url:
        raise SignatureError("the signed URL must have no fragment or credentials")
    if sign_query is None:
        if parts.query or "?" in url:
            raise SignatureError("the signed URL must have no query; pass sign_query='?' plus the query to sign one")
        query = "?"
    else:
        if parts.query and sign_query != "?" + parts.query:
            raise SignatureError("sign_query must be '?' plus exactly the URL's own query string")
        if not parts.query and sign_query != "?":
            raise SignatureError("a URL without a query is signed with sign_query='?'")
        query = sign_query
    components = [("@method", method), ("@authority", parts.netloc.lower()), ("@path", parts.path), ("@query", query)]
    headers = {}
    if api_key is not None:
        headers["Authorization"] = "Bearer " + api_key
        components.append(("authorization", headers["Authorization"]))
    raw = None
    if method == "POST":
        raw = body if body is not None else canonical_body(payload if payload is not None else {})
        digest = base64.b64encode(hashlib.sha256(raw).digest()).decode("ascii")
        headers["Content-Type"] = "application/json"
        headers["Content-Digest"] = f"sha-256=:{digest}:"
        components += [("content-type", headers["Content-Type"]), ("content-digest", headers["Content-Digest"])]
    elif payload is not None or body is not None:
        raise SignatureError("a GET request has no body")
    fields = " ".join(f'"{name}"' for name, _ in components)
    nonce = nonce or b64url(secrets.token_bytes(16))
    created = int(time.time() if now is None else now)
    params = f'({fields});created={created};nonce="{nonce}";alg="{ALG}"'
    base = "\n".join([f'"{name}": {value}' for name, value in components] + [f'"@signature-params": {params}'])
    headers["Signature-Input"] = f"{LABEL}={params}"
    headers["Signature"] = f"{LABEL}=:{base64.b64encode(key.sign(base.encode('utf-8'))).decode('ascii')}:"
    return SignedRequest(method, url, headers, raw)


def clock_looks_valid(now=None):
    """The server accepts a signature for at most 60 s and tolerates 10 s of future skew, so a board whose
    clock was never set cannot sign. 2026-01-01 is a cheap lower bound; the real test is the server's answer."""
    return (time.time() if now is None else now) >= 1_767_225_600
