"""Tests for the boiler catalog / member-ID mapping."""

from custom_components.home_climate_control.boilers import (
    BOILER_CATALOG,
    MEMBER_ID_TO_MAKE,
    catalog_payload,
    make_for_member,
    models_for_make,
)


def test_vitodens_maps_to_viessmann():
    assert make_for_member(33) == "Viessmann"


def test_sat_known_ids_resolve():
    assert make_for_member(11).startswith("Remeha")
    assert make_for_member(173) == "Intergas"
    assert make_for_member(6) == "Ideal"
    assert make_for_member(27).startswith("Immergas")


def test_unknown_and_zero_are_none():
    assert make_for_member(None) is None
    assert make_for_member(0) is None
    assert make_for_member(250) is None


def test_models_lookup():
    assert "Vitodens 100-W B1KF" in models_for_make("Viessmann")
    assert models_for_make("Nope") == []


def test_composite_makes_expand_to_models():
    # A composite MemberID (11, 27) must still populate the model dropdown.
    assert models_for_make("Remeha / De Dietrich")
    assert "Avanta CW5" in models_for_make("Remeha / De Dietrich")
    assert models_for_make("Immergas / Sime / Baxi")
    assert "Victrix Omnia" in models_for_make("Immergas / Sime / Baxi")


def test_catalog_payload_shape():
    p = catalog_payload()
    assert isinstance(p["makes"], list) and p["makes"]
    assert str(33) in p["member_map"]
    assert set(p["models"].keys()) == set(BOILER_CATALOG.keys())


def test_update_version_compare():
    from custom_components.home_climate_control.update_checker import (
        is_newer,
        version_tuple,
    )

    assert version_tuple("v0.9.2") == ((0, 1, 0), (9, 1, 0), (2, 1, 0))
    assert is_newer("v0.10.0", "0.9.2")
    assert is_newer("1.0", "0.99.9")
    assert not is_newer("v0.9.2", "0.9.2")
    assert not is_newer(None, "0.9.2")
    assert not is_newer("garbage", "0.9.2")

def test_update_checker_fetch_path():
    """async_check end-to-end with mocked GitHub response."""
    import asyncio
    from unittest.mock import AsyncMock, MagicMock, patch

    from custom_components.home_climate_control.update_checker import (
        UpdateChecker,
    )

    payload = {
        "tag_name": "v1.0.2",
        "name": "v1.0.2 — bug fixes",
        "body": "- fix A",
        "html_url": "https://example.com/rel",
        "published_at": "2026-08-23T00:00:00Z",
    }
    resp = MagicMock()
    resp.status = 200
    resp.json = AsyncMock(return_value=payload)
    session = MagicMock()
    session.get = AsyncMock(return_value=resp)

    hass = MagicMock()
    uc = UpdateChecker(hass)
    # deterministic "long since the last check": on a fresh CI container the
    # monotonic clock starts below MIN_CHECK_INTERVAL_S and the cached
    # early-out would own the call.
    uc._last_fetch = -1e9
    uc._outdated_devices = lambda latest: [
        {"node_id": "n1", "version": "1.0.0"}
    ]

    with patch(
        "custom_components.home_climate_control.update_checker.aiohttp_client"
    ) as ac:
        ac.async_get_clientsession.return_value = session
        info = asyncio.run(uc.async_check())

    assert info["available"] is True
    assert info["latest_version"] == "1.0.2"
    assert info["outdated_devices"][0]["node_id"] == "n1"


def test_version_tuple_beta_aware():
    """The beta suffix must count: 2.0.0b4 < 2.0.0b5 < 2.0.0 < 2.0.1.

    The old parser dropped the suffix in update_checker (b5 == b4, so a
    beta release was never 'available') and crashed int() in
    firmware_manager ('0b5' → ValueError → (0,0,0), which ranked every
    beta BELOW 1.5.37 and froze the mirror's latest.json)."""
    from custom_components.home_climate_control.firmware_manager import (
        _ver_tuple,
    )
    from custom_components.home_climate_control.update_checker import (
        is_newer,
        version_tuple,
    )

    assert version_tuple("2.0.0b4") < version_tuple("2.0.0b5")
    assert version_tuple("2.0.0b5") < version_tuple("2.0.0")
    assert version_tuple("2.0.0") < version_tuple("2.0.1")
    assert is_newer("2.0.0b5", "2.0.0b4")
    assert not is_newer("2.0.0b5", "2.0.0b5")
    assert is_newer("2.0.0b4", "1.5.37")
    assert not is_newer("1.5.37", "2.0.0b4")
    # firmware_manager's copy (the mirror's newest-per-board pick)
    assert _ver_tuple("2.0.0b4") < _ver_tuple("2.0.0b5")
    assert _ver_tuple("2.0.0b5") < _ver_tuple("2.0.0")
    assert _ver_tuple("1.5.37") < _ver_tuple("2.0.0b4")
    assert _ver_tuple("v2.0.0b5") == _ver_tuple("2.0.0b5")
