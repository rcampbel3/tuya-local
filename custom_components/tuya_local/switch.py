"""
Setup for different kinds of Tuya switch devices
"""

import logging

from homeassistant.components.switch import SwitchDeviceClass, SwitchEntity
from homeassistant.exceptions import HomeAssistantError

from .device import TuyaLocalDevice
from .entity import TuyaLocalEntity
from .helpers.config import async_tuya_setup_platform
from .helpers.device_config import TuyaEntityConfig
from .helpers.infrared_capture import get_capture_window

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass, config_entry, async_add_entities):
    config = {**config_entry.data, **config_entry.options}
    await async_tuya_setup_platform(
        hass,
        async_add_entities,
        config,
        "switch",
        create_switch_entity,
    )


def create_switch_entity(device: TuyaLocalDevice, config: TuyaEntityConfig):
    """Create a switch, or an infrared learning switch for a learn dp."""
    if config.find_dps("learn"):
        return TuyaLocalInfraredLearningSwitch(device, config)
    return TuyaLocalSwitch(device, config)


class TuyaLocalSwitch(TuyaLocalEntity, SwitchEntity):
    """Representation of a Tuya Switch"""

    def __init__(self, device: TuyaLocalDevice, config: TuyaEntityConfig):
        """
        Initialize the switch.
        Args:
            device (TuyaLocalDevice): The device API instance.
        """
        super().__init__()
        dps_map = self._init_begin(device, config)
        self._switch_dps = dps_map.pop("switch")
        self._init_end(dps_map)

    @property
    def device_class(self):
        """Return the class of this device"""
        dclass = self._config.device_class
        try:
            return SwitchDeviceClass(dclass)
        except ValueError:
            if dclass:
                _LOGGER.warning(
                    "%s/%s: Unrecognised switch device class of %s ignored",
                    self._config._device.config,
                    self.name or "switch",
                    dclass,
                )

    @property
    def is_on(self):
        """Return whether the switch is on or not."""
        # if there is no switch, it is always on if available.
        if self._switch_dps is None:
            return self.available
        return self._switch_dps.get_value(self._device)

    async def async_turn_on(self, **kwargs):
        """Turn the switch on"""
        _LOGGER.info("%s turning on", self._config.config_id)
        await self._switch_dps.async_set_value(self._device, True)

    async def async_turn_off(self, **kwargs):
        """Turn the switch off"""
        _LOGGER.info("%s turning off", self._config.config_id)
        await self._switch_dps.async_set_value(self._device, False)


class TuyaLocalInfraredLearningSwitch(TuyaLocalEntity, SwitchEntity):
    """Switch that opens and closes an IR blaster's learning window.

    On while the blaster is learning, off once the window closes, whether
    it heard a code, timed out or was turned off. The infrared receiver on
    the same device reports the codes heard and names this switch as its
    capture switch.
    """

    def __init__(self, device: TuyaLocalDevice, config: TuyaEntityConfig):
        """Initialize the learning switch."""
        super().__init__()
        dps_map = self._init_begin(device, config)
        learn_dp = dps_map.pop("learn")
        self._receive_dp = dps_map.pop("receive", None)
        control_dp = dps_map.pop("control", None)
        self._init_end(dps_map)
        self._window = get_capture_window(
            device, learn_dp, control_dp, self._receive_dp
        )

    async def async_added_to_hass(self):
        """Follow the learning window, and declare this as its switch."""
        await super().async_added_to_hass()
        self.async_on_remove(self._window.add_listener(self.async_write_ha_state))
        self._window.capture_switch = self.entity_id
        self._window.async_notify()

    async def async_will_remove_from_hass(self):
        """Stop declaring this as the window's switch."""
        if self._window.capture_switch == self.entity_id:
            self._window.capture_switch = None
            self._window.async_notify()
        await super().async_will_remove_from_hass()

    @property
    def is_on(self):
        """Return whether the blaster is learning."""
        return self._window.is_listening

    async def async_turn_on(self, **kwargs):
        """Start learning."""
        if not self.available:
            raise HomeAssistantError(f"{self._device.name} is not available")
        _LOGGER.info("%s starting infrared learning", self._config.config_id)
        await self._window.async_open()

    async def async_turn_off(self, **kwargs):
        """Stop learning."""
        _LOGGER.info("%s stopping infrared learning", self._config.config_id)
        await self._window.async_close()

    def on_receive(self, dps, full_poll):
        """Close the window when the blaster reports a code."""
        if self._receive_dp is None:
            return
        if dps.get(self._receive_dp.id) and self._window.should_report(full_poll):
            self._window.code_received()
