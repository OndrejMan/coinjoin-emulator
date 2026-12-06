"""Ordering of the Wasabi versions a scenario may name."""

import pytest

from manager.wasabi_versions import version_at_least, version_below, version_key


def test_versions_compare_as_numbers() -> None:
    assert version_below("2.6.0", "2.10.0")
    assert version_below("2.0.4", "2.0.4.1")
    assert version_at_least("2.6.0", "2.0.5")
    assert sorted(["2.6.0", "2.0.4.1", "2.0.4"], key=version_key) == ["2.0.4", "2.0.4.1", "2.6.0"]
    with pytest.raises(ValueError, match="unknown Wasabi version"):
        version_key("joinmarket")


def test_latest_is_newer_than_every_numbered_version() -> None:
    assert version_at_least("latest", "2.6.0")
    assert sorted(["latest", "2.6.0", "2.10.0"], key=version_key) == ["2.6.0", "2.10.0", "latest"]
