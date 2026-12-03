"""trv_model: the panel's dynamic Z2M photo hook (2026-12-03 design).

The room card shows each TRV's real product photo; the model comes from
the HA device registry. With mocked registries (unit-test hass) the
lookup must return None cleanly — imagery is cosmetic and must never
disturb the status payload.
"""
from unittest.mock import MagicMock

from custom_components.home_climate_control.websocket_api import _trv_device_model


def test_trv_model_none_without_entity():
    assert _trv_device_model(MagicMock(), None) is None
    assert _trv_device_model(MagicMock(), "") is None
    assert _trv_device_model(MagicMock(), 123) is None


def test_trv_model_none_when_mock_registry_returns_mocks():
    # MagicMock chains: every attribute exists but nothing is a str —
    # exactly the unit-test environment; must not raise or return garbage
    assert _trv_device_model(MagicMock(), "climate.r_trv") is None


def test_trv_model_returns_model_id_when_str():
    hass = MagicMock()
    with __import__("unittest").mock.patch(
        "homeassistant.helpers.entity_registry.async_get"
    ) as erget, __import__("unittest").mock.patch(
        "homeassistant.helpers.device_registry.async_get"
    ) as drget:
        ent = MagicMock(); ent.device_id = "dev1"
        erget.return_value.async_get.return_value = ent
        dev = MagicMock()
        dev.model_id = "TS0601_trv"
        dev.model = "Sonoff TRVZB"
        drget.return_value.async_get.return_value = dev
        assert _trv_device_model(hass, "climate.r_trv") == "TS0601_trv"


def test_trv_model_falls_back_to_model_when_no_model_id():
    hass = MagicMock()
    with __import__("unittest").mock.patch(
        "homeassistant.helpers.entity_registry.async_get"
    ) as erget, __import__("unittest").mock.patch(
        "homeassistant.helpers.device_registry.async_get"
    ) as drget:
        ent = MagicMock(); ent.device_id = "dev1"
        erget.return_value.async_get.return_value = ent
        dev = MagicMock()
        dev.model_id = None
        dev.model = "TRVZB"
        drget.return_value.async_get.return_value = dev
        assert _trv_device_model(hass, "climate.r_trv") == "TRVZB"
