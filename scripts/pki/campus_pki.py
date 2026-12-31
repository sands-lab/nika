"""Issue and verify certificates for the campus_lan lab PKI.

Lab-only. The CA is trusted only inside NIKA lab containers.
"""

from __future__ import annotations

import argparse
import datetime as dt
import ipaddress
import subprocess
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from nika.config import pkg_path
from nika.failures.endpoint_application.tls_pki import reissue_certificate


def _time(text: str) -> dt.datetime:
    return dt.datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(dt.UTC)


def _new_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _write_key(key, path: Path) -> None:
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )


def _write_cert(cert: x509.Certificate, path: Path) -> None:
    path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))


def _load_key(path: Path) -> rsa.RSAPrivateKey:
    key = serialization.load_pem_private_key(path.read_bytes(), None)
    if not isinstance(key, rsa.RSAPrivateKey):
        raise TypeError(f"Expected RSA private key in {path}, got {type(key).__name__}")
    return key


def _load_cert(path: Path) -> x509.Certificate:
    return x509.load_pem_x509_certificate(path.read_bytes())


def _validity(args: argparse.Namespace) -> tuple[dt.datetime, dt.datetime]:
    now = dt.datetime.now(dt.UTC)
    return (
        _time(args.not_before) if args.not_before else now - dt.timedelta(days=365),
        _time(args.not_after) if args.not_after else now + dt.timedelta(days=36_500),
    )


def make_ca(args: argparse.Namespace) -> None:
    key = _new_key()
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, args.cn)])
    ski = x509.SubjectKeyIdentifier.from_public_key(key.public_key())
    not_before, not_after = _validity(args)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(not_before)
        .not_valid_after(not_after)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(ski, critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ski),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    _write_key(key, Path(args.key))
    _write_cert(cert, Path(args.cert))


def issue_server(args: argparse.Namespace) -> None:
    ca_key, ca_cert = _load_key(Path(args.ca_key)), _load_cert(Path(args.ca_cert))
    key_path = Path(args.key)
    if args.reuse_key:
        key = _load_key(key_path)
    else:
        key = _new_key()
        _write_key(key, key_path)
    sans = [x509.DNSName(d) for d in args.dns] + [
        x509.IPAddress(ipaddress.ip_address(i)) for i in args.ip
    ]
    ca_ski = ca_cert.extensions.get_extension_for_class(x509.SubjectKeyIdentifier)
    not_before, not_after = _validity(args)
    if not args.not_before:
        not_before = max(not_before, ca_cert.not_valid_before_utc)
    if not args.not_after:
        not_after = min(not_after, ca_cert.not_valid_after_utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, args.cn)]))
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(not_before)
        .not_valid_after(not_after)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=True,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
        )
        .add_extension(x509.SubjectAlternativeName(sans), critical=False)
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(
                ca_ski.value
            ),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    _write_cert(cert, Path(args.cert))


def reissue(args: argparse.Namespace) -> None:
    """Copy a certificate with a new serial and the given fields changed, signed by the CA."""
    ca_key, ca_cert = _load_key(Path(args.ca_key)), _load_cert(Path(args.ca_cert))
    src = _load_cert(Path(args.cert))
    cert = reissue_certificate(
        src,
        ca_cert,
        ca_key,
        not_before=_time(args.not_before)
        if args.not_before
        else src.not_valid_before_utc,
        not_after=_time(args.not_after) if args.not_after else src.not_valid_after_utc,
    )
    _write_cert(cert, Path(args.out))


def verify_server(args: argparse.Namespace) -> None:
    ca = _load_cert(args.ca_cert)
    staged = _load_cert(args.cert)
    deployed = _load_cert(args.reference_cert)

    if staged.not_valid_before_utc < ca.not_valid_before_utc:
        raise SystemExit("Server certificate becomes valid before the CA certificate")
    if staged.not_valid_after_utc > ca.not_valid_after_utc:
        raise SystemExit("Server certificate expires after the CA certificate")

    try:
        staged_sans = staged.extensions.get_extension_for_class(
            x509.SubjectAlternativeName
        ).value
        deployed_sans = deployed.extensions.get_extension_for_class(
            x509.SubjectAlternativeName
        ).value
    except x509.ExtensionNotFound as exc:
        raise SystemExit("Both server certificates must have SANs") from exc
    if set(staged_sans) != set(deployed_sans):
        raise SystemExit("Staged SANs differ from the reference server certificate")

    result = subprocess.run(
        ["openssl", "verify", "-CAfile", args.ca_cert, args.cert], check=False
    )
    if result.returncode:
        raise SystemExit(result.returncode)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(required=True)

    ca = sub.add_parser("ca", help="Create a self-signed CA key and certificate.")
    ca.add_argument("--cn", default="NIKA Campus CA")
    ca.add_argument("--not-before")
    ca.add_argument("--not-after")
    ca.add_argument("--key", required=True)
    ca.add_argument("--cert", required=True)
    ca.set_defaults(func=make_ca)

    srv = sub.add_parser("server", help="Issue a CA-signed TLS server certificate.")
    srv.add_argument("--ca-key", default=pkg_path("net_env/campus_lan/campus-ca.key"))
    srv.add_argument("--ca-cert", default=pkg_path("net_env/campus_lan/campus-ca.crt"))
    srv.add_argument("--cn", required=True)
    srv.add_argument("--dns", action="append", default=[])
    srv.add_argument("--ip", action="append", default=[])
    srv.add_argument("--not-before")
    srv.add_argument("--not-after")
    srv.add_argument("--key", required=True, help="Server key to write or reuse.")
    srv.add_argument("--reuse-key", action="store_true")
    srv.add_argument("--cert", required=True)
    srv.set_defaults(func=issue_server)

    re = sub.add_parser("reissue", help="Re-issue a certificate with a new serial.")
    re.add_argument("--ca-key", default=pkg_path("net_env/campus_lan/campus-ca.key"))
    re.add_argument("--ca-cert", default=pkg_path("net_env/campus_lan/campus-ca.crt"))
    re.add_argument("--cert", required=True, help="Certificate to copy.")
    re.add_argument("--not-before")
    re.add_argument("--not-after")
    re.add_argument("--out", required=True)
    re.set_defaults(func=reissue)

    verify = sub.add_parser("verify", help="Verify a staged campus server certificate.")
    verify.add_argument("--cert", type=Path, required=True)
    verify.add_argument(
        "--ca-cert", type=Path, default=pkg_path("net_env/campus_lan/campus-ca.crt")
    )
    verify.add_argument(
        "--reference-cert",
        type=Path,
        default=pkg_path("net_env/campus_lan/campus-repository.crt"),
        help="Deployed server certificate to compare SANs with.",
    )
    verify.set_defaults(func=verify_server)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
