"""Windows & cross-platform SSL certificate helper.

On Windows Python 3.9, `certifi`'s bundled CA file can miss root certificates
installed in the Windows Certificate Store (causing `CERTIFICATE_VERIFY_FAILED`
on outbound `httpx`, OpenStreetMap, Gemini API, and rental-site requests).

This module loads Windows `ROOT` and `CA` certificate stores into an `ssl.SSLContext`
and can materialize a combined PEM file for libraries that read `SSL_CERT_FILE`.
"""

from functools import lru_cache
import logging
import os
from pathlib import Path
import ssl
from typing import Optional

logger = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def build_ssl_context() -> ssl.SSLContext:
    """Create a standard verified SSLContext enriched with Windows Root/CA certs."""
    ctx = ssl.create_default_context()
    if hasattr(ssl, "enum_certificates"):
        for store_name in ("ROOT", "CA"):
            try:
                for cert_bytes, encoding, _ in ssl.enum_certificates(store_name):
                    if encoding == "x509_asn":
                        try:
                            pem = ssl.DER_cert_to_PEM_cert(cert_bytes)
                            ctx.load_verify_locations(cadata=pem)
                        except ssl.SSLError:
                            continue
            except Exception as exc:
                logger.debug("Could not enumerate Windows %s store: %s", store_name, exc)
    return ctx


@lru_cache(maxsize=1)
def ensure_ca_bundle_env() -> Optional[str]:
    """Export Windows + certifi CA certificates to a local PEM and set SSL_CERT_FILE.

    This allows `httpx` / `google-genai` / `requests` to validate TLS using the
    host OS's trusted root certificates without disabling verification.
    """
    if os.environ.get("SSL_CERT_FILE") and Path(os.environ["SSL_CERT_FILE"]).exists():
        return os.environ["SSL_CERT_FILE"]

    if not hasattr(ssl, "enum_certificates"):
        return None

    pem_blocks: list[str] = []
    try:
        import certifi

        certifi_path = Path(certifi.where())
        if certifi_path.exists():
            pem_blocks.append(certifi_path.read_text(encoding="utf-8", errors="ignore"))
    except Exception:
        pass

    for store_name in ("ROOT", "CA"):
        try:
            for cert_bytes, encoding, _ in ssl.enum_certificates(store_name):
                if encoding == "x509_asn":
                    pem_blocks.append(ssl.DER_cert_to_PEM_cert(cert_bytes))
        except Exception:
            continue

    if not pem_blocks:
        return None

    bundle_path = Path("data") / "ca_bundle.pem"
    try:
        bundle_path.parent.mkdir(parents=True, exist_ok=True)
        bundle_path.write_text("\n".join(pem_blocks), encoding="utf-8")
        resolved = str(bundle_path.resolve())
        os.environ.setdefault("SSL_CERT_FILE", resolved)
        os.environ.setdefault("REQUESTS_CA_BUNDLE", resolved)
        return resolved
    except Exception as exc:
        logger.debug("Failed writing CA bundle: %s", exc)
        return None
