"""Check that the local connection reads the stove and routes commands safely."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from custom_components.maestro_mcz.maestro.cloud.controller.controller import (
    MaestroConnectionException,
)
from custom_components.maestro_mcz.maestro.cloud.requests.activate_program import (
    ProgramCommand,
)
from custom_components.maestro_mcz.maestro.cloud.responses.model import Model
from custom_components.maestro_mcz.maestro.cloud.responses.state import State
from custom_components.maestro_mcz.maestro.cloud.responses.status import Status
from custom_components.maestro_mcz.maestro.local.controller import LocalController

from .test_local_protocol import REAL_EXTRA, REAL_FRAME


@pytest.fixture
def model_payload():
    """A tiny Cloud model with one locally known and one Cloud-only control."""

    def control(name, mappings=None):
        return {
            "SensorName": name,
            "Type": "Int",
            "Visible": True,
            "Variants": None,
            "SensorId": f"id-{name}",
            "Enabled": True,
            "Min": None,
            "Max": None,
            "Mappings": mappings,
        }

    return {
        "ModelName": "Test stove",
        "ModelId": "model-1",
        "SensorSetTypeId": "sensors-1",
        "SensorIds": [],
        "Properties": [],
        "ModelConfigurations": [
            {
                "Timed": False,
                "ConfigurationName": "Settings",
                "ConfigurationId": "cfg",
                "Limitations": None,
                "Configurations": [
                    control("set_amb1"),
                    control("rit_usc_standby"),
                    control("m1_set_vent_v1", {"auto": 6}),
                ],
            }
        ],
    }


def make_controller(model_payload, replies):
    """Build a local controller with a fake stove socket and a fake Cloud."""
    ws = MagicMock()
    ws.closed = False
    ws.send_str = AsyncMock()
    ws.close = AsyncMock()
    ws.receive = AsyncMock(
        side_effect=[
            SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data=reply)
            for reply in replies
        ]
    )
    session = MagicMock()
    session.ws_connect = AsyncMock(return_value=ws)
    cloud = AsyncMock()
    cloud.get_stove_model_for_stove.return_value = Model(model_payload)
    cloud.get_stove_status_for_stove.return_value = Status({})
    cloud.get_stove_state_for_stove.return_value = State({})
    return LocalController(session, "192.168.120.1", cloud), ws, cloud


async def test_readings_ask_the_stove_once_per_frame(model_payload) -> None:
    """Status and State are read together, so each frame is asked for only once.

    Asking again for the State would double the traffic on the stove's small
    Wi-Fi module for no benefit. The settings frame is read for the Status.
    """
    # 1. The stove answers the live frame (after an unrelated alarm reply)
    #    and then the settings frame.
    controller, ws, _ = make_controller(
        model_payload, ["0A|00", REAL_FRAME, REAL_EXTRA]
    )

    # 2. Home Assistant refreshes Status and State.
    status = await controller.get_stove_status_for_stove("dev", "Stove")
    state = await controller.get_stove_state_for_stove("dev", "Stove")

    # 3. Live values and the standby delay are local; each frame was asked once.
    assert status is not None
    assert status.stato_stufa == 0
    assert status.rit_ing_standby == 300
    assert state is not None
    assert state.temp_amb_install == 22.5
    sent = [call.args[0] for call in ws.send_str.await_args_list]
    assert sent == ["C|RecuperoInfo", "C|RecuperoParametriExtra"]


async def test_settings_missing_locally_come_from_the_cloud(model_payload) -> None:
    """The local reply lacks some settings, such as the bootloader version.

    Those come from the Cloud, but a local reading always wins, so live values
    never fall back to the Cloud's older copy.
    """
    # 1. The Cloud knows the bootloader and an older room temperature.
    controller, _, cloud = make_controller(model_payload, [REAL_FRAME, REAL_EXTRA])
    cloud.get_stove_status_for_stove.return_value = Status(
        {"sm_vs_bootloader": "1.2", "temp_amb_install": 19.0}
    )

    # 2. Read the stove.
    status = await controller.get_stove_status_for_stove("dev", "Stove")

    # 3. The bootloader is filled in; the room temperature stays local.
    assert status is not None
    assert status.sm_vs_bootloader == "1.2"
    assert status.temp_amb_install == 22.5


async def test_cloud_outage_keeps_local_readings(model_payload) -> None:
    """Without the Cloud the stove must still be read locally."""
    controller, _, cloud = make_controller(model_payload, [REAL_FRAME, REAL_EXTRA])
    cloud.get_stove_status_for_stove.side_effect = MaestroConnectionException("down")

    status = await controller.get_stove_status_for_stove("dev", "Stove")

    assert status is not None
    assert status.stato_stufa == 0


async def test_known_commands_go_local_and_unknown_ones_to_the_cloud(
    model_payload,
) -> None:
    """Set point changes stay local; a control without a local number uses the Cloud."""
    controller, ws, cloud = make_controller(model_payload, [])
    model = await controller.get_stove_model_for_stove("model-1", "Stove")
    ids = {
        config.sensor_name: config.sensor_id
        for group in model.model_configurations
        for config in group.configurations
    }
    done = MagicMock()

    await controller.activate_program_with_commands_for_stove(
        "dev", "model-1", "cfg", "set", [ProgramCommand(ids["set_amb1"], 21.0)], done
    )
    ws.send_str.assert_awaited_once_with("C|WriteParametri|42|42")
    done.assert_called_once()
    cloud.activate_program_with_commands_for_stove.assert_not_awaited()

    await controller.activate_program_with_commands_for_stove(
        "dev", "model-1", "cfg", "set", [ProgramCommand(ids["rit_usc_standby"], 15)]
    )
    cloud.activate_program_with_commands_for_stove.assert_awaited_once()


async def test_fan_auto_is_sent_as_the_models_number(model_payload) -> None:
    """Choosing "auto" for a fan must reach the stove as level 6.

    The Cloud takes the word "auto"; the stove only understands the number the
    stove's model assigns to it. A real test on the stove failed on this.
    """
    # 1. Load the model, which maps "auto" to 6 for this fan.
    controller, ws, cloud = make_controller(model_payload, [])
    await controller.get_stove_model_for_stove("model-1", "Stove")

    # 2. Ask for automatic fan speed.
    command = ProgramCommand("id-m1_set_vent_v1", "auto")
    await controller.activate_program_with_commands_for_stove(
        "dev", "model-1", "cfg", "set", [command]
    )

    # 3. The stove receives level 6 locally; the Cloud is not involved.
    ws.send_str.assert_awaited_once_with("C|WriteParametri|37|6")
    cloud.activate_program_with_commands_for_stove.assert_not_awaited()


async def test_unreachable_stove_reports_a_connection_problem(model_payload) -> None:
    """A stove that cannot be reached must show as offline, not crash the setup."""
    controller, _, _ = make_controller(model_payload, [])
    controller._session.ws_connect.side_effect = aiohttp.ClientConnectionError("down")

    with pytest.raises(MaestroConnectionException):
        await controller.get_stove_status_for_stove("dev", "Stove")


async def test_read_request_returns_all_replies(model_payload) -> None:
    """A read command returns every reply part, so long tables arrive complete.

    This lets us read the stove's parameter table to find setting numbers.
    """
    # 1. The stove answers a parameter request in two parts.
    controller, ws, _ = make_controller(model_payload, ["00|01|02", "00|03|04"])
    ws.receive.side_effect = [
        *ws.receive.side_effect,
        TimeoutError(),  # the stove goes quiet
    ]

    # 2. Ask for the parameter table.
    replies = await controller.request("C|RecuperoParametri")

    # 3. Both parts come back, and only the read command was sent.
    assert replies == ["00|01|02", "00|03|04"]
    ws.send_str.assert_awaited_once_with("C|RecuperoParametri")


async def test_request_refuses_write_commands(model_payload) -> None:
    """The diagnostic request must never change a setting on the stove."""
    controller, ws, _ = make_controller(model_payload, [])

    with pytest.raises(ValueError):
        await controller.request("C|WriteParametri|42|40")

    ws.send_str.assert_not_awaited()


async def test_settings_are_not_asked_for_on_every_poll(model_payload) -> None:
    """The stove beeps on each settings request, so it must not be polled.

    A real stove beeped every few seconds when the settings were read on each
    refresh. They are read once, and again only after a local command.
    """
    # 1. Two refreshes; the live frame has gone stale in between.
    controller, ws, _ = make_controller(
        model_payload, [REAL_FRAME, REAL_EXTRA, REAL_FRAME, REAL_FRAME, REAL_EXTRA]
    )
    await controller.get_stove_status_for_stove("dev", "Stove")
    controller._frames.pop("01|")  # simulate the live frame getting old
    await controller.get_stove_status_for_stove("dev", "Stove")

    # 2. A local command, then another refresh.
    await controller.get_stove_model_for_stove("model-1", "Stove")
    await controller.activate_program_with_commands_for_stove(
        "dev", "model-1", "cfg", "set", [ProgramCommand("id-set_amb1", 21.0)]
    )
    await controller.get_stove_status_for_stove("dev", "Stove")

    # 3. Settings were asked for once at the start and once after the command.
    sent = [call.args[0] for call in ws.send_str.await_args_list]
    settings_requests = sent.count("C|RecuperoParametriExtra")
    live_requests = sent.count("C|RecuperoInfo")
    assert settings_requests == 2
    assert live_requests == 3
