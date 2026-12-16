"""
Shared infrared learning window for Tuya IR blasters.

Tuya IR blasters only report the codes they hear while they are in
learning ("study") mode. This module keeps one learning window per
device, shared by the infrared receiver entity, which reports the codes,
the learning switch, which opens and closes the window, and the remote
entity's learn_command, which takes the blaster over while it learns.
The receiver publishes the window's state as the `capturing`,
`capture_switch`, `capture_mode` and `window_ends_at` attributes, so
consumers such as HAIR can open a window, wait for a code and see when
the window ends.
"""

import asyncio
import json
import logging
from collections.abc import Callable
from datetime import datetime, timedelta

from homeassistant.core import CALLBACK_TYPE, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

_LOGGER = logging.getLogger(__name__)

# Same commands and timeout as the remote entity's learn_command.
CMD_LEARN = "study"
CMD_ENDLEARN = "study_exit"
CAPTURE_WINDOW = timedelta(seconds=30)

# The blaster leaves learning mode after its first code, so a window
# closes as soon as it hears one.
CAPTURE_MODE = "single"

REMOTE_IR = "ir"
REMOTE_RF = "rf"


def get_capture_window(device, send_dp, control_dp=None, receive_dp=None):
    """Return the device's learning window, creating it if needed.

    The window lives on the device, so it goes away with the device when
    the config entry is unloaded.
    """
    window = getattr(device, "infrared_capture_window", None)
    if isinstance(window, InfraredCaptureWindow):
        window.check_dps(send_dp, control_dp, receive_dp)
        return window
    window = InfraredCaptureWindow(device, send_dp, control_dp, receive_dp)
    device.infrared_capture_window = window
    return window


def _dp_id(dp):
    return dp.id if dp else None


class InfraredCaptureWindow:
    """The learning window of one Tuya IR blaster."""

    def __init__(self, device, send_dp, control_dp=None, receive_dp=None):
        """Initialise the window for a device.

        Args:
            device (TuyaLocalDevice): the IR blaster.
            send_dp (TuyaDpsConfig): the dp that takes JSON commands.
            control_dp (TuyaDpsConfig): the dp that takes plain commands, on
                blasters that split commands from codes.
            receive_dp (TuyaDpsConfig): the dp the learned code arrives on.
        """
        self._device = device
        self._send_dp = send_dp
        self._control_dp = control_dp
        self._receive_dp = receive_dp
        self._ends_at: datetime | None = None
        self._cancel_timeout: CALLBACK_TYPE | None = None
        self._remote_learning: str | None = None
        self._remote_ends_at: datetime | None = None
        self._listeners: set[Callable[[], None]] = set()
        self._send_lock = asyncio.Lock()
        self.capture_switch: str | None = None

    def check_dps(self, send_dp, control_dp, receive_dp):
        """Warn when another entity configures the learning dps differently."""
        if self._receive_dp is None and receive_dp is not None:
            self._receive_dp = receive_dp
        if _dp_id(send_dp) != _dp_id(self._send_dp) or _dp_id(control_dp) != _dp_id(
            self._control_dp
        ):
            _LOGGER.warning(
                "%s: infrared learning entities use different send/control dps",
                self._device.name,
            )

    @property
    def is_open(self) -> bool:
        """Return whether a learning window opened by the switch is open."""
        return self._ends_at is not None

    @property
    def is_listening(self) -> bool:
        """Return whether the blaster is learning IR, for any caller."""
        return self.is_open or self._remote_learning == REMOTE_IR

    @property
    def remote_learning(self) -> str | None:
        """Return "ir" or "rf" while the remote entity is learning."""
        return self._remote_learning

    @property
    def attributes(self) -> dict:
        """Return the capture attributes for the receiver entity."""
        ends_at = self._ends_at or (
            self._remote_ends_at if self._remote_learning == REMOTE_IR else None
        )
        attrs = {
            "capturing": self.is_listening,
            "capture_mode": CAPTURE_MODE,
            "window_ends_at": (
                ends_at.isoformat(timespec="milliseconds") if ends_at else None
            ),
        }
        if self.capture_switch:
            attrs["capture_switch"] = self.capture_switch
        return attrs

    @callback
    def add_listener(self, listener: Callable[[], None]) -> CALLBACK_TYPE:
        """Call listener whenever the window changes."""
        self._listeners.add(listener)

        @callback
        def remove_listener() -> None:
            self._listeners.discard(listener)
            if not self._listeners:
                self._release()

        return remove_listener

    @callback
    def async_notify(self) -> None:
        """Tell the listeners that the window changed."""
        for listener in tuple(self._listeners):
            listener()

    @callback
    def _release(self) -> None:
        """Forget an open window once no entity follows it (on unload).

        The blaster leaves learning mode by itself when its own timeout
        runs out, and the device may already be closing, so nothing is
        sent.
        """
        self._close_state()

    @callback
    def should_report(self, full_poll: bool) -> bool:
        """Return whether a code on the receive dp is a new IR code."""
        if self._remote_learning == REMOTE_RF:
            return False
        if full_poll:
            # A full poll only carries a fresh code while learning, as
            # the code is cleared whenever learning starts or ends.
            return self.is_listening
        return True

    @callback
    def code_received(self) -> None:
        """Close the window once a code is heard, and consume the code."""
        if self._remote_learning is None:
            # The remote entity reads the code itself while it learns.
            self._clear_received_code()
        if self._close_state():
            self.async_notify()
            self._device._hass.async_create_task(self._async_send_end())

    async def async_open(self) -> None:
        """Put the blaster into learning mode for CAPTURE_WINDOW."""
        if self._remote_learning:
            raise HomeAssistantError(
                f"{self._device.name} is already learning a remote command"
            )
        if self.is_open:
            return
        _LOGGER.debug("%s opening infrared learning window", self._device.name)
        # Set the state before awaiting, so a second open or a close while
        # the command is sent sees the window as open.
        self._clear_received_code()
        self._ends_at = dt_util.utcnow() + CAPTURE_WINDOW
        self._cancel_timeout = async_call_later(
            self._device._hass,
            CAPTURE_WINDOW,
            self._async_timeout,
        )
        self.async_notify()
        try:
            await self._async_send(CMD_LEARN)
        except Exception:
            if self._close_state():
                self.async_notify()
            raise

    async def async_close(self) -> None:
        """Take the blaster out of learning mode."""
        if not self._close_state():
            return
        _LOGGER.debug("%s closing infrared learning window", self._device.name)
        self.async_notify()
        await self._async_send_end()

    async def async_begin_remote_learning(
        self, is_rf: bool, timeout: timedelta
    ) -> None:
        """Hand the blaster to the remote entity's learn_command.

        Closes an open window first, so the remote entity never reads a code
        learned for something else.
        """
        await self.async_close()
        self._remote_learning = REMOTE_RF if is_rf else REMOTE_IR
        self._remote_ends_at = dt_util.utcnow() + timeout
        self._clear_received_code()
        self.async_notify()

    @callback
    def end_remote_learning(self) -> None:
        """Take the blaster back once learn_command is done."""
        self._remote_learning = None
        self._remote_ends_at = None
        self.async_notify()

    @callback
    def _close_state(self) -> bool:
        """Mark the window closed; return whether it was open."""
        if self._cancel_timeout:
            self._cancel_timeout()
            self._cancel_timeout = None
        if self._ends_at is None:
            return False
        self._ends_at = None
        return True

    @callback
    def _clear_received_code(self) -> None:
        """Forget a cached learned code, so it is not read twice."""
        if self._receive_dp:
            self._device.anticipate_property_value(self._receive_dp.id, None)

    async def _async_timeout(self, _now) -> None:
        """Close the window when it runs out."""
        self._cancel_timeout = None
        await self.async_close()

    async def _async_send_end(self) -> None:
        """Send the end of learning, logging rather than raising."""
        try:
            await self._async_send(CMD_ENDLEARN)
        except Exception as e:
            # The window is closed on our side either way; the blaster
            # also leaves learning mode by itself after a code or timeout.
            _LOGGER.warning(
                "%s failed to end infrared learning: %s", self._device.name, e
            )

    async def _async_send(self, command: str) -> None:
        """Send a learning command the way the remote entity does."""
        async with self._send_lock:
            if self._control_dp:
                await self._control_dp.async_set_value(self._device, command)
            else:
                await self._send_dp.async_set_value(
                    self._device,
                    json.dumps({"control": command}),
                )
