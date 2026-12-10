"""Encrypted submitter contact email in leaderboard scores packages.

The email is encrypted with age to the maintainer SSH key below, so only the
maintainers can read it from the public package. Validation checks that the
file is an age file addressed to that key; it cannot decrypt it.
"""

from __future__ import annotations

import base64
import hashlib
from pathlib import Path

import pyrage

CONTACT_FILENAME = "contact.age"
# Packages created before this date (``identity.created_at``) predate the
# encrypted contact and are validated without it.
CONTACT_REQUIRED_SINCE = "2026-12-11"

# Maintainer SSH public key. Decrypt with: age -d -i <private key> contact.age
CONTACT_RECIPIENT = (
    "ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABgQCsNEqvA9wCsjul8MXyEi56mRcaPdzB9R"
    "HVGg31IztR4iTPoXTUl/DoBP5KNeEnkjHyOK43ocgzTCgvu837ZjxdHL86eSFRRf61ntSd"
    "Xi4r3ZjwCn18Hd5LeLzyFm1V7grdC28w5fiIK3isX+AJX+vXiunCEFZ018PJbkr/qqhyEH"
    "7CC5agcASwUAzRtrLHhve2sjGQ9a0e5IzWsOqtF7OoQtXl2teBkFsoe4FykvhwitGJpUar"
    "HBgm1OY0n/CxFEEHx+Tn/oQo3Bx1/JuvegLugscQcx12VOJXnRls2Znnt8TbHdMlzPcjmb"
    "fgcXC/4jB6hJUEU2SdY2SFT3TWZA8GHaaZ87IT7eOEJIED9uw3MQsP5EmMsc8qoVULoI3l"
    "d8IX4RE+U5vULOyhLYxGASRIO1kJFTJgMCMYJOdFpWDn81iQVGv7wGvPPjpuBJs77myHbN"
    "GhWqCBntXdpBhn8UQ4xvM9a5cUOgRdSu5uM1pcmO1A79HXi6D206Jhi2twHg0="
)

_ARMOR_BEGIN = "-----BEGIN AGE ENCRYPTED FILE-----"
_ARMOR_END = "-----END AGE ENCRYPTED FILE-----"


def encrypt_contact(email: str) -> str:
    """Return ``email`` as an armored age file for the maintainer key."""
    recipient = pyrage.ssh.Recipient.from_str(CONTACT_RECIPIENT)
    return pyrage.encrypt(email.encode(), [recipient], armored=True).decode()


def _recipient_stanza() -> bytes:
    """age header line for an ``ssh-rsa`` recipient: the tag hashes the key."""
    key = base64.b64decode(CONTACT_RECIPIENT.split()[1])
    tag = base64.b64encode(hashlib.sha256(key).digest()[:4]).rstrip(b"=")
    return b"-> ssh-rsa " + tag + b"\n"


def contact_problem(package_dir: Path) -> str | None:
    """Describe what is wrong with the package's ``contact.age``, if anything."""
    path = package_dir / CONTACT_FILENAME
    if not path.is_file():
        return f"missing {CONTACT_FILENAME}: set info.email and pack again"
    try:
        lines = path.read_text(encoding="utf-8").strip().splitlines()
        if lines[0] != _ARMOR_BEGIN or lines[-1] != _ARMOR_END:
            raise ValueError
        header = base64.b64decode("".join(lines[1:-1]), validate=True)
    except (IndexError, ValueError):
        return f"{CONTACT_FILENAME} is not an armored age file"
    if not header.startswith(b"age-encryption.org/v1\n"):
        return f"{CONTACT_FILENAME} is not an armored age file"
    if _recipient_stanza() not in header.split(b"\n---", 1)[0]:
        return f"{CONTACT_FILENAME} is not encrypted to the NIKA maintainer key"
    return None
