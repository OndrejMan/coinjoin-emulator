"""Ordering of the Wasabi versions a scenario may name.

A version is a directory under ``containers/wasabi-clients`` named by a release
number such as ``2.0.4.1`` or ``2.6.0``. Plain string comparison put "2.10" before
"2.6", so versions are compared as number tuples.
"""


def version_key(version: str) -> tuple[float, ...]:
    """Return a sort key for a Wasabi version."""
    try:
        return tuple(float(int(part)) for part in version.split("."))
    except ValueError as error:
        raise ValueError(f"unknown Wasabi version {version!r}: expected X.Y.Z") from error


def version_at_least(version: str, minimum: str) -> bool:
    return version_key(version) >= version_key(minimum)


def version_below(version: str, limit: str) -> bool:
    return version_key(version) < version_key(limit)
