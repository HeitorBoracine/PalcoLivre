"""Self-signed LAN HTTPS certificate generator for Palco Livre.

Modern mobile browsers (Android Chrome, iOS Safari) block microphone and camera
access (`navigator.mediaDevices.getUserMedia`) on non-localhost HTTP origins.
Generating a local self-signed certificate with Subject Alternative Names (SAN)
covering `localhost`, `127.0.0.1`, and the host's LAN IP enables a companion
HTTPS server so guests can use their phone microphone on `/mic` over Wi-Fi.
"""

from __future__ import annotations

import datetime
import ipaddress
import logging
import os

from pikaraoke.lib.get_platform import get_data_directory


def ensure_local_cert(lan_ip: str | None = None, cert_dir: str | None = None) -> tuple[str, str] | None:
    """Return `(cert_path, key_path)` for a valid self-signed LAN certificate.

    Reuses the cached certificate on disk unless missing or the LAN IP changed.
    Returns None if `cryptography` is unavailable.
    """
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID
    except ImportError:
        logging.warning("cryptography not installed; LAN HTTPS companion server disabled.")
        return None

    target_dir = cert_dir or os.path.join(get_data_directory(), "ssl")
    os.makedirs(target_dir, exist_ok=True)
    cert_path = os.path.join(target_dir, "palcolivre-cert.pem")
    key_path = os.path.join(target_dir, "palcolivre-key.pem")
    meta_path = os.path.join(target_dir, "palcolivre-ip.txt")

    ip_tag = (lan_ip or "127.0.0.1").strip()
    if (
        os.path.isfile(cert_path)
        and os.path.isfile(key_path)
        and os.path.isfile(meta_path)
    ):
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                if f.read().strip() == ip_tag:
                    return cert_path, key_path
        except OSError:
            pass

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    subject = issuer = x509.Name(
        [
            x509.NameAttribute(NameOID.COUNTRY_NAME, "BR"),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Palco Livre Karaoke"),
            x509.NameAttribute(NameOID.COMMON_NAME, ip_tag),
        ]
    )

    san_entries: list[x509.GeneralName] = [
        x509.DNSName("localhost"),
        x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
    ]
    if lan_ip:
        try:
            san_entries.append(x509.IPAddress(ipaddress.ip_address(lan_ip)))
        except ValueError:
            san_entries.append(x509.DNSName(lan_ip))

    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1095))
        .add_extension(x509.SubjectAlternativeName(san_entries), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )

    with open(key_path, "wb") as f:
        f.write(
            key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.TraditionalOpenSSL,
                encryption_algorithm=serialization.NoEncryption(),
            )
        )

    with open(cert_path, "wb") as f:
        f.write(cert.public_bytes(serialization.Encoding.PEM))

    with open(meta_path, "w", encoding="utf-8") as f:
        f.write(ip_tag)

    logging.info(f"Generated local HTTPS certificate for {ip_tag} at {cert_path}")
    return cert_path, key_path


_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "[::1]"})
_HTTPS_REDIRECT_EXEMPT_PREFIXES = (
    "/splash",
    "/stream/",
    "/subtitle/",
    "/bg_music/",
    "/socket.io",
    "/api/",
    "/static/",
    "/qrcode",
    "/logo",
)


def build_lan_https_redirect_url(req, https_port: int | None) -> str | None:
    """Return an HTTPS redirect URL for LAN browser page loads over plain HTTP.

    Leaves localhost/127.0.0.1, TV `/splash`, media streams, Socket.IO, and API/XHR
    requests untouched so the host TV never sees a certificate warning while mobile
    devices on Wi-Fi automatically land on HTTPS with microphone access unlocked.
    """
    if not https_port:
        return None
    if getattr(req, "scheme", "https") != "http":
        return None
    if getattr(req, "method", "GET") not in ("GET", "HEAD"):
        return None
    headers = getattr(req, "headers", None) or {}
    if headers.get("X-Requested-With") == "XMLHttpRequest":
        return None

    raw_host = (getattr(req, "host", "") or "").strip()
    if not raw_host:
        return None
    # Strip port from host (IPv6 bracketed or IPv4/hostname)
    if raw_host.startswith("["):
        hostname = raw_host.split("]", 1)[0] + "]"
    else:
        hostname = raw_host.split(":", 1)[0]
    if not hostname or hostname.lower() in _LOOPBACK_HOSTS:
        return None

    path = getattr(req, "path", "/") or "/"
    if any(path.startswith(prefix) for prefix in _HTTPS_REDIRECT_EXEMPT_PREFIXES):
        return None

    full_path = getattr(req, "full_path", path) or path
    if full_path.endswith("?"):
        full_path = full_path[:-1]
    return f"https://{hostname}:{int(https_port)}{full_path}"
