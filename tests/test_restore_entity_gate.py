"""THE RESTORE GATE: RestoreEntity must stay in ZoneClimateEntity's bases.

The 2026-12-21 split rewrote the class header as
(ZoneValveMixin, ZoneScheduleMixin, ZoneSensorMixin, ClimateEntity) and
dropped RestoreEntity — async_get_last_state() vanished from the MRO,
the restore block's best-effort swallow ate the AttributeError, and the
b41 restart reset every room to OFF + the creation-time setpoints. The
owner noticed the heat; the setpoints reset silently.

The original class (c07e08d) was (ClimateEntity, RestoreEntity) — the
gate below pins RestoreEntity's presence AND position in the MRO so no
future header rewrite can drop it again.
"""
from homeassistant.components.climate import ClimateEntity
from homeassistant.helpers.restore_state import RestoreEntity

from custom_components.home_climate_control.zone import ZoneClimateEntity


def test_restore_entity_is_in_the_bases():
    assert issubclass(ZoneClimateEntity, RestoreEntity), (
        "RestoreEntity dropped from ZoneClimateEntity — restarts will "
        "reset every room's mode and setpoint (the 2026-12-21 b41 "
        "regression: the split's header rewrite)"
    )


def test_restore_entity_survives_the_mixin_front():
    # The mixins sit in front of ClimateEntity in the header; RestoreEntity
    # must come AFTER ClimateEntity (the original order), so the climate
    # surface wins conflicts and the restore machinery sits behind it.
    mro = list(ZoneClimateEntity.__mro__)
    assert ClimateEntity in mro and RestoreEntity in mro
    assert mro.index(ClimateEntity) < mro.index(RestoreEntity), (
        f"unexpected MRO order: {[c.__name__ for c in mro]}"
    )


def test_the_restore_method_exists_on_a_real_instance():
    """The method the restore block calls must exist on the class —
    hasattr is what the swallow was hiding the absence of."""
    assert hasattr(ZoneClimateEntity, "async_get_last_state"), (
        "async_get_last_state missing from the MRO — the restore block "
        "would fail and be eaten by its own best-effort except"
    )
