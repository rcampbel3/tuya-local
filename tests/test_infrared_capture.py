"""Tests for the infrared receiver, learning switch and learning window."""

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.tuya_local.const import (
    CONF_DEVICE_ID,
    CONF_PROTOCOL_VERSION,
    CONF_TYPE,
    DOMAIN,
)
from custom_components.tuya_local.helpers.device_config import TuyaEntityConfig
from custom_components.tuya_local.helpers.infrared_capture import (
    CAPTURE_WINDOW,
    get_capture_window,
)
from custom_components.tuya_local.infrared import (
    TuyaLocalInfrared,
    TuyaLocalInfraredReceiver,
    TuyaRemoteCommand,
    decode_learned_code,
)
from custom_components.tuya_local.infrared import (
    async_setup_entry as infrared_setup_entry,
)
from custom_components.tuya_local.remote import TuyaLocalRemote
from custom_components.tuya_local.switch import (
    TuyaLocalInfraredLearningSwitch,
)
from custom_components.tuya_local.switch import (
    async_setup_entry as switch_setup_entry,
)

from .helpers import assert_device_properties_set, mock_device

# The start of a learned code in Tuya's uncompressed base64 format.
LEARNED_CODE = "mhGyETgCsQYxAqsGOgKqBjoCSgIxAlACMAJPAjICSAI4AlACLwLFBjUCsgYeAr4G"

SINGLE_DP_DPS = [
    {"id": "201", "name": "send", "type": "string", "optional": True},
    {
        "id": "202",
        "name": "receive",
        "type": "string",
        "optional": True,
        "persist": False,
    },
]
RECEIVER_CONFIG = {"entity": "infrared", "class": "receiver", "dps": SINGLE_DP_DPS}
SWITCH_CONFIG = {
    "entity": "switch",
    "translation_key": "ir_learning",
    "dps": [
        {"id": "201", "name": "learn", "type": "string", "optional": True},
        SINGLE_DP_DPS[1],
    ],
}
MULTI_DP_RECEIVER_CONFIG = {
    "entity": "infrared",
    "class": "receiver",
    "dps": [
        {"id": "1", "name": "control", "type": "string"},
        {"id": "2", "name": "send", "type": "string"},
        {"id": "7", "name": "receive", "type": "string", "persist": False},
    ],
}


async def _noop(*args):
    pass


def make_device(hass, mocker, dps=None):
    """A mock device whose cache the window can clear."""
    state = dps if dps is not None else {"201": None, "202": None}
    device = mock_device(state, mocker)
    device._hass = hass
    device.infrared_capture_window = None
    device.anticipate_property_value.side_effect = state.__setitem__
    # Plain mocks returning coroutines, like assert_device_properties_set uses
    device.async_set_property = mocker.MagicMock(side_effect=_noop)
    device.async_set_properties = mocker.MagicMock(side_effect=_noop)
    device.async_unregister_entity = mocker.AsyncMock()
    device.state = state
    return device


def make_receiver(hass, mocker, device, config=RECEIVER_CONFIG):
    receiver = TuyaLocalInfraredReceiver(
        device, TuyaEntityConfig(mocker.MagicMock(), config)
    )
    receiver.hass = hass
    receiver.entity_id = "infrared.test_receiver"
    receiver.async_write_ha_state = mocker.Mock()
    return receiver


def make_switch(hass, mocker, device):
    switch = TuyaLocalInfraredLearningSwitch(
        device, TuyaEntityConfig(mocker.MagicMock(), SWITCH_CONFIG)
    )
    switch.hass = hass
    switch.entity_id = "switch.test_ir_learning"
    switch.async_write_ha_state = mocker.Mock()
    return switch


def subscribe(receiver):
    received = []
    receiver.async_subscribe_received_signal(lambda s: received.append(s) or True)
    return received


@pytest.mark.asyncio
async def test_basic_ir_remote_creates_receiver_and_switch(hass, mocker):
    """The basic IR remote config gets an emitter, receiver and switch."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_TYPE: "basic_ir_remote",
            CONF_DEVICE_ID: "dummy",
            CONF_PROTOCOL_VERSION: "auto",
        },
    )
    hass.data[DOMAIN] = {"dummy": {"device": mocker.AsyncMock()}}

    await infrared_setup_entry(hass, entry, mocker.Mock())
    await switch_setup_entry(hass, entry, mocker.Mock())

    data = hass.data[DOMAIN]["dummy"]
    assert type(data["infrared"]) is TuyaLocalInfrared
    assert type(data["infrared_receiver"]) is TuyaLocalInfraredReceiver
    assert type(data["switch_ir_learning"]) is TuyaLocalInfraredLearningSwitch


def test_decode_learned_code():
    """Codes decode to pulses and spaces, without the trailing space."""
    raw = TuyaRemoteCommand(code=LEARNED_CODE).get_raw_timings()
    timings = decode_learned_code(LEARNED_CODE)
    assert timings == (raw[:-1] if raw[-1] < 0 else raw)
    assert timings[0] > 0 and timings[1] < 0 and timings[-1] > 0


@pytest.mark.parametrize("code", ["not base64!", "QUJD", "!!!!", "AAAA"])
def test_decode_rejects_bad_codes(code):
    """Invalid, odd-length and empty codes are rejected without raising."""
    assert decode_learned_code(code) is None


@pytest.mark.asyncio
async def test_receiver_reports_learned_code(hass, mocker):
    """A learned code is passed on as a received signal."""
    device = make_device(hass, mocker)
    receiver = make_receiver(hass, mocker, device)
    received = subscribe(receiver)

    receiver.on_receive({"202": LEARNED_CODE}, False)
    await hass.async_block_till_done()

    assert len(received) == 1
    assert received[0].timings == decode_learned_code(LEARNED_CODE)
    assert received[0].modulation is None


@pytest.mark.asyncio
async def test_receiver_ignores_empty_codes_and_other_dps(hass, mocker):
    device = make_device(hass, mocker)
    receiver = make_receiver(hass, mocker, device)
    received = subscribe(receiver)

    receiver.on_receive({"202": ""}, False)
    receiver.on_receive({"202": None}, False)
    receiver.on_receive({"201": "ignored"}, False)
    await hass.async_block_till_done()

    assert received == []


@pytest.mark.asyncio
async def test_receiver_reports_full_poll_codes_only_while_learning(hass, mocker):
    """A full poll is reported while learning (poll-only devices), not after."""
    device = make_device(hass, mocker)
    receiver = make_receiver(hass, mocker, device)
    received = subscribe(receiver)
    window = get_capture_window(device, None)

    receiver.on_receive({"202": LEARNED_CODE}, True)
    assert received == []

    await window.async_open()
    receiver.on_receive({"202": LEARNED_CODE}, True)
    await hass.async_block_till_done()
    assert len(received) == 1
    assert not window.is_open


@pytest.mark.asyncio
async def test_undecodable_code_still_closes_window(hass, mocker):
    """The blaster has left learning mode, so the window closes anyway."""
    device = make_device(hass, mocker)
    receiver = make_receiver(hass, mocker, device)
    received = subscribe(receiver)
    window = get_capture_window(device, None)
    await window.async_open()

    receiver.on_receive({"202": "QUJD"}, False)
    await hass.async_block_till_done()

    assert received == []
    assert not window.is_open


@pytest.mark.asyncio
async def test_window_attributes_and_single_dp_commands(hass, mocker):
    """Opening and closing the window sends study commands as JSON."""
    device = make_device(hass, mocker)
    receiver = make_receiver(hass, mocker, device)
    window = get_capture_window(device, None)

    attrs = receiver.extra_state_attributes
    assert attrs["capturing"] is False
    assert attrs["capture_mode"] == "single"
    assert attrs["window_ends_at"] is None
    assert "capture_switch" not in attrs
    assert "send" not in attrs and "receive" not in attrs

    async with assert_device_properties_set(device, {"201": '{"control": "study"}'}):
        await window.async_open()

    attrs = receiver.extra_state_attributes
    assert attrs["capturing"] is True
    assert dt_util.parse_datetime(attrs["window_ends_at"]) > dt_util.utcnow()

    async with assert_device_properties_set(
        device, {"201": '{"control": "study_exit"}'}
    ):
        await window.async_close()

    assert receiver.extra_state_attributes["capturing"] is False


@pytest.mark.asyncio
async def test_window_multi_dp_commands(hass, mocker):
    """Blasters with a control dp get plain study commands there."""
    device = make_device(hass, mocker, {"1": None, "2": None, "7": None})
    make_receiver(hass, mocker, device, MULTI_DP_RECEIVER_CONFIG)
    window = get_capture_window(device, None)

    async with assert_device_properties_set(device, {"1": "study"}):
        await window.async_open()
    async with assert_device_properties_set(device, {"1": "study_exit"}):
        await window.async_close()


@pytest.mark.asyncio
async def test_window_closes_on_code_and_consumes_it(hass, mocker):
    """A heard code closes the window and is cleared from the cache."""
    device = make_device(hass, mocker)
    receiver = make_receiver(hass, mocker, device)
    window = get_capture_window(device, None)
    await window.async_open()

    device.state["202"] = LEARNED_CODE
    receiver.on_receive({"202": LEARNED_CODE}, False)
    await hass.async_block_till_done()

    assert not window.is_open
    assert device.state["202"] is None
    assert receiver.async_write_ha_state.called


@pytest.mark.asyncio
async def test_open_clears_a_stale_code(hass, mocker):
    """A code left in the cache is cleared when a window opens."""
    device = make_device(hass, mocker)
    make_receiver(hass, mocker, device)
    device.state["202"] = LEARNED_CODE

    window = get_capture_window(device, None)
    await window.async_open()

    assert device.state["202"] is None
    await window.async_close()


@pytest.mark.asyncio
async def test_window_times_out(hass, mocker):
    """The window closes by itself when the time runs out."""
    device = make_device(hass, mocker)
    make_receiver(hass, mocker, device)
    window = get_capture_window(device, None)
    await window.async_open()

    async_fire_time_changed(
        hass, dt_util.utcnow() + CAPTURE_WINDOW + timedelta(seconds=1)
    )
    await hass.async_block_till_done()

    assert not window.is_open


@pytest.mark.asyncio
async def test_concurrent_open_and_close(hass, mocker):
    """Two opens make one window, and a close while opening wins."""
    device = make_device(hass, mocker)
    make_receiver(hass, mocker, device)
    window = get_capture_window(device, None)
    sent = []

    async def slow_send(props):
        # study is slower than study_exit, so without serialised sends the
        # blaster would be left learning after the close.
        await asyncio.sleep(0.02 if "study_exit" not in str(props) else 0)
        sent.append(props)

    device.async_set_properties.side_effect = slow_send

    await asyncio.gather(window.async_open(), window.async_open())
    assert sent == [{"201": '{"control": "study"}'}]
    assert window._cancel_timeout is not None

    await window.async_close()
    sent.clear()
    await asyncio.gather(window.async_open(), window.async_close())
    assert not window.is_open
    assert window._cancel_timeout is None
    assert sent == [
        {"201": '{"control": "study"}'},
        {"201": '{"control": "study_exit"}'},
    ]


@pytest.mark.asyncio
async def test_failed_open_rolls_back(hass, mocker):
    """If study cannot be sent, the window does not stay open."""
    device = make_device(hass, mocker)
    make_receiver(hass, mocker, device)
    window = get_capture_window(device, None)

    async def fail(props):
        raise AttributeError("cannot be set")

    device.async_set_properties.side_effect = fail
    with pytest.raises(AttributeError):
        await window.async_open()

    assert not window.is_open
    assert window._cancel_timeout is None


@pytest.mark.asyncio
async def test_remote_learning_takes_over_and_clears_code(hass, mocker):
    """learn_command closes the switch's window and never reads its code."""
    device = make_device(hass, mocker)
    receiver = make_receiver(hass, mocker, device)
    switch = make_switch(hass, mocker, device)
    window = get_capture_window(device, None)
    await switch.async_turn_on()
    device.state["202"] = LEARNED_CODE

    await window.async_begin_remote_learning(False, timedelta(seconds=30))

    assert not window.is_open
    assert device.state["202"] is None
    assert receiver.extra_state_attributes["capturing"] is True
    assert switch.is_on is True
    with pytest.raises(HomeAssistantError):
        await switch.async_turn_on()

    # The receiver reports the remote's code but leaves it for the remote.
    received = subscribe(receiver)
    device.state["202"] = LEARNED_CODE
    receiver.on_receive({"202": LEARNED_CODE}, False)
    assert len(received) == 1
    assert device.state["202"] == LEARNED_CODE

    window.end_remote_learning()
    assert receiver.extra_state_attributes["capturing"] is False


@pytest.mark.asyncio
async def test_rf_learning_is_not_reported_as_ir(hass, mocker):
    device = make_device(hass, mocker)
    receiver = make_receiver(hass, mocker, device)
    received = subscribe(receiver)
    window = get_capture_window(device, None)

    await window.async_begin_remote_learning(True, timedelta(seconds=30))
    receiver.on_receive({"202": LEARNED_CODE}, False)

    assert received == []
    assert receiver.extra_state_attributes["capturing"] is False
    window.end_remote_learning()


@pytest.mark.asyncio
async def test_remote_learn_command_uses_the_window(hass, mocker):
    """learn_command clears a stale code, then hands the blaster back."""
    device = make_device(hass, mocker)
    remote_config = {"entity": "remote", "dps": SINGLE_DP_DPS}
    with patch("custom_components.tuya_local.remote.Store"):
        remote = TuyaLocalRemote(
            device, TuyaEntityConfig(mocker.MagicMock(), remote_config)
        )
    remote._storage_loaded = True
    remote._code_storage = mocker.MagicMock(async_save=AsyncMock())
    window = get_capture_window(device, None)
    device.state["202"] = "STALE"
    seen = []

    async def fake_sleep(_):
        seen.append((window.remote_learning, device.state["202"]))
        device.state["202"] = LEARNED_CODE

    with (
        patch("custom_components.tuya_local.remote.persistent_notification"),
        patch("custom_components.tuya_local.remote.asyncio.sleep", fake_sleep),
    ):
        await remote.async_learn_command(
            command=["power"], device="tv", alternative=False
        )

    assert seen == [("ir", None)]
    assert remote._codes["tv"]["power"] == LEARNED_CODE
    assert window.remote_learning is None


@pytest.mark.asyncio
async def test_learning_switch_controls_window(hass, mocker):
    """The switch opens and closes the shared window."""
    device = make_device(hass, mocker)
    receiver = make_receiver(hass, mocker, device)
    switch = make_switch(hass, mocker, device)
    assert switch.is_on is False

    async with assert_device_properties_set(device, {"201": '{"control": "study"}'}):
        await switch.async_turn_on()
    assert switch.is_on is True
    assert receiver.extra_state_attributes["capturing"] is True

    async with assert_device_properties_set(
        device, {"201": '{"control": "study_exit"}'}
    ):
        await switch.async_turn_off()
    assert switch.is_on is False


@pytest.mark.asyncio
async def test_learning_switch_refuses_when_unavailable(hass, mocker):
    device = make_device(hass, mocker)
    switch = make_switch(hass, mocker, device)
    device.has_returned_state = False

    with pytest.raises(HomeAssistantError):
        await switch.async_turn_on()
    assert switch.is_on is False


@pytest.mark.asyncio
async def test_learning_switch_is_declared_capture_switch(hass, mocker):
    """The receiver names the switch while the switch is added."""
    device = make_device(hass, mocker)
    receiver = make_receiver(hass, mocker, device)
    switch = make_switch(hass, mocker, device)

    await receiver.async_added_to_hass()
    await switch.async_added_to_hass()
    assert receiver.extra_state_attributes["capture_switch"] == switch.entity_id
    assert receiver.async_write_ha_state.called

    await switch.async_will_remove_from_hass()
    assert "capture_switch" not in receiver.extra_state_attributes


@pytest.mark.asyncio
async def test_learning_switch_closes_window_on_code(hass, mocker):
    """The switch turns off when a code arrives, even without a receiver."""
    device = make_device(hass, mocker)
    switch = make_switch(hass, mocker, device)
    await switch.async_turn_on()

    switch.on_receive({"202": LEARNED_CODE}, False)
    await hass.async_block_till_done()

    assert switch.is_on is False


@pytest.mark.asyncio
async def test_one_end_command_per_code(hass, mocker):
    """Receiver and switch both see a code, but study_exit is sent once."""
    device = make_device(hass, mocker)
    receiver = make_receiver(hass, mocker, device)
    switch = make_switch(hass, mocker, device)
    await switch.async_turn_on()
    device.async_set_properties.reset_mock()

    receiver.on_receive({"202": LEARNED_CODE}, False)
    switch.on_receive({"202": LEARNED_CODE}, False)
    await hass.async_block_till_done()

    assert device.async_set_properties.call_count == 1


@pytest.mark.asyncio
async def test_window_is_released_when_entities_are_removed(hass, mocker):
    """Unloading the entities cancels an open window's timer."""
    device = make_device(hass, mocker)
    receiver = make_receiver(hass, mocker, device)
    switch = make_switch(hass, mocker, device)
    await receiver.async_added_to_hass()
    await switch.async_added_to_hass()
    await switch.async_turn_on()
    window = get_capture_window(device, None)
    assert window.is_open

    for entity in (receiver, switch):
        await entity.async_will_remove_from_hass()
        for remove in entity._on_remove or []:
            remove()

    assert not window.is_open
    assert window._cancel_timeout is None


def test_window_lives_on_the_device(hass, mocker):
    """The window belongs to its device, not to a module-level cache."""
    device = make_device(hass, mocker)
    window = get_capture_window(device, None)
    assert device.infrared_capture_window is window
    assert get_capture_window(device, None) is window
