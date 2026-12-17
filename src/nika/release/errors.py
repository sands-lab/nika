"""Errors shared by release loading and validation."""

from nika.utils.errors import NikaReleaseError


class ReleaseError(NikaReleaseError, ValueError):
    """Invalid or unavailable benchmark release."""
