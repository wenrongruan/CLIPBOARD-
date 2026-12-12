"""One local TLS identity. Pairing authenticates fingerprints out of band."""
import asyncio
import datetime
import hashlib
import os
import secrets
import ssl
import sys
import tempfile
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

PEM = serialization.Encoding.PEM


def generate():
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, secrets.token_hex(16))])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=3650))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))
    return (cert.public_bytes(PEM) + key.private_bytes(
        PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))


def load_identity():
    # Never fall back to the application's plaintext-compatible credential store.
    if sys.platform == "darwin":
        from keyring.backends.macOS import Keyring
    elif sys.platform == "win32":
        from keyring.backends.Windows import WinVaultKeyring as Keyring
    else:
        raise RuntimeError("Unsupported platform")
    vault = Keyring()
    slot = ("SharedClipboard.LAN", "device-v1")
    value = vault.get_password(*slot)
    if not value:
        value = generate().decode("ascii")
        vault.set_password(*slot, value)
    return value.encode("ascii")


def certificate(identity):
    return x509.load_pem_x509_certificate(identity).public_bytes(PEM).decode("ascii")


def fingerprint(pem):
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).digest()


def context(identity, server, peer):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER if server else ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.check_hostname = False
    if peer:
        ctx.load_verify_locations(cadata=peer)
        ctx.verify_mode = ssl.CERT_REQUIRED
    else:
        # Bootstrap channel only. Never carry input or clipboard over this socket.
        ctx.verify_mode = ssl.CERT_NONE
    # SSLContext needs a filename. Only an encrypted private key touches disk.
    password = secrets.token_bytes(32).hex().encode()
    key = serialization.load_pem_private_key(identity, None)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "identity.pem"
        path.write_bytes(certificate(identity).encode() + key.private_bytes(
            PEM, serialization.PrivateFormat.PKCS8, serialization.BestAvailableEncryption(password)))
        ctx.load_cert_chain(os.fspath(path), password=password)
    return ctx


def check_pin(writer, peer):
    actual = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
    if not actual or not secrets.compare_digest(hashlib.sha256(actual).digest(), fingerprint(peer)):
        raise ValueError("Peer identity changed")


async def pair(reader, writer, local, server, confirm):
    """Commit before revealing nonces so neither endpoint can choose a matching SAS."""
    own = fingerprint(local)
    nonce = secrets.token_bytes(32)
    if server:
        size = int.from_bytes(await reader.readexactly(2), "big")
        if not 200 <= size <= 2048:
            raise ValueError("Invalid certificate size")
        peer = (await reader.readexactly(size)).decode("ascii")
        parsed = x509.load_pem_x509_certificate(peer.encode())
        if not isinstance(parsed.public_key(), ec.EllipticCurvePublicKey):
            raise ValueError("Invalid certificate")
        peer = parsed.public_bytes(PEM).decode("ascii")
        client, host = fingerprint(peer), own
        commit = await reader.readexactly(32)
        writer.write(nonce)
        a, b = await reader.readexactly(32), nonce
        if not secrets.compare_digest(commit, hashlib.sha256(client + host + a).digest()):
            raise ValueError("Invalid commitment")
    else:
        der = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
        peer = ssl.DER_cert_to_PEM_cert(der)
        client, host = own, fingerprint(peer)
        writer.write(len(local).to_bytes(2, "big") + local.encode()
                     + hashlib.sha256(client + host + nonce).digest())
        a, b = nonce, await reader.readexactly(32)
        writer.write(nonce)
    if client == host:
        raise ValueError("Same device")
    digest = hashlib.sha256(b"SC-LAN-v1" + client + host + a + b).digest()
    code = f"{int.from_bytes(digest[:8], 'big') % 1000000:06d}"
    async def local_confirmation():
        accepted = await confirm(code)
        writer.write(b"OK" if accepted else b"NO")
        await writer.drain()
        if not accepted:
            raise ValueError("Pairing rejected")

    async def remote_confirmation():
        if await reader.readexactly(2) != b"OK":
            raise ValueError("Pairing rejected")

    async with asyncio.timeout(60), asyncio.TaskGroup() as group:
        group.create_task(local_confirmation())
        group.create_task(remote_confirmation())
    return peer
