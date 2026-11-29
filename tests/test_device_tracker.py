"""Tests for the Deco device tracker."""

import importlib
import sys

import homeassistant.const

import custom_components.tplink_deco as integration
from custom_components.tplink_deco import const

MODULE = "custom_components.tplink_deco.device_tracker"


def test_version_attribute_names_are_unchanged():
    # The names are also used to restore the versions after a restart.
    assert const.ATTR_HW_VERSION == "hw_version"
    assert const.ATTR_SW_VERSION == "sw_version"


def test_import_without_home_assistant_version_constants(monkeypatch):
    # Deprecated in Home Assistant 2026.12 and removed in 2027.12.
    # Deprecated constants are served by the module's __getattr__.
    def no_deprecated_constants(name):
        raise AttributeError(name)

    ha_const = homeassistant.const
    monkeypatch.delitem(vars(ha_const), "ATTR_HW_VERSION", raising=False)
    monkeypatch.delitem(vars(ha_const), "ATTR_SW_VERSION", raising=False)
    monkeypatch.setattr(ha_const, "__getattr__", no_deprecated_constants, raising=False)

    current = importlib.import_module(MODULE)
    monkeypatch.setattr(integration, "device_tracker", current)
    monkeypatch.delitem(sys.modules, MODULE)

    module = importlib.import_module(MODULE)

    assert module.ATTR_HW_VERSION == "hw_version"
    assert module.ATTR_SW_VERSION == "sw_version"
