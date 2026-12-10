"""Certificate reissue for the campus lab PKI."""

from datetime import datetime

from cryptography import x509
from cryptography.hazmat.primitives import hashes


def reissue_certificate(
    source: x509.Certificate,
    issuer: x509.Certificate,
    issuer_key,
    *,
    not_before: datetime,
    not_after: datetime,
) -> x509.Certificate:
    """Copy the leaf identity and extensions into a newly signed certificate."""
    source.verify_directly_issued_by(issuer)
    builder = (
        x509.CertificateBuilder()
        .subject_name(source.subject)
        .issuer_name(source.issuer)
        .public_key(source.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(not_before)
        .not_valid_after(not_after)
    )
    for extension in source.extensions:
        builder = builder.add_extension(extension.value, critical=extension.critical)
    return builder.sign(issuer_key, hashes.SHA256())
