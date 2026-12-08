"""Tests for the Backhaul type sensor value."""

import pytest

from custom_components.tplink_deco.sensor import backhaul_type


@pytest.mark.parametrize(
    ("connection_type", "expected"),
    [
        (["band2_4", "band5"], "band2_4, band5"),
        (["band5", "band2_4"], "band5, band2_4"),
        (["band5"], "band5"),
        ("band5", "band5"),
        ("wired", "wired"),
        ([], None),
        (None, None),
        ([None, "band5", ""], "band5"),
    ],
)
def test_backhaul_type(connection_type, expected):
    """Every reported band is kept, in order."""
    assert backhaul_type(connection_type) == expected
