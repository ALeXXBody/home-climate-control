"""WS handlers reload themselves. A config-entry update listener must not
also reload — that nested unload is what emptied every room after save.
"""
import custom_components.home_climate_control as hcc
from custom_components.home_climate_control.const import INTEGRATION_VERSION
from custom_components.home_climate_control import websocket_api


def test_no_update_listener_that_double_reloads():
    assert not hasattr(hcc, "_async_update_listener")


def test_running_version_comes_from_the_loader_not_a_literal():
    # The b0 incident: const.py hardcoded INTEGRATION_VERSION = "2.0.0b0"
    # and the footer reported it forever while the Marketplace had
    # installed b6. The running version is now resolved from HA's loader
    # during setup (set_running_version); const's value is a fallback
    # only, and the on-disk manifest must never be a placeholder.
    import json
    from pathlib import Path
    manifest = json.loads(
        (Path(hcc.__file__).parent / "manifest.json").read_text()
    )
    assert manifest["version"] not in ("", "0.0.0", "1.0.0")
    assert INTEGRATION_VERSION == "0.0.0"  # fallback only

    before = websocket_api.INTEGRATION_VERSION
    websocket_api.set_running_version(manifest["version"])
    assert websocket_api.INTEGRATION_VERSION == manifest["version"]
    websocket_api.set_running_version("")  # empty must not clobber
    assert websocket_api.INTEGRATION_VERSION == manifest["version"]
    websocket_api.set_running_version(before)
