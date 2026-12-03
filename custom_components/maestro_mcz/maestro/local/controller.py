"""Read and control the stove over its local WebSocket, Cloud for the rest.

The Cloud still supplies the account, the stove model, statistics and any
command without a known local parameter. Live readings and known commands use
the stove's own WebSocket, so daily control keeps working without the Cloud.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import math
import time
from collections.abc import Callable
from datetime import date

import aiohttp

from ..cloud.controller.controller import (
    MaestroAuthenticationException,
    MaestroConnectionException,
)
from ..cloud.controller.controller_interface import MaestroControllerInterface
from ..cloud.requests.activate_program import ProgramCommand
from ..cloud.responses.consumption import ConsumptionHistory
from ..cloud.responses.counters import Counters
from ..cloud.responses.model import Model
from ..cloud.responses.state import State
from ..cloud.responses.status import Status
from ..cloud.responses.stove_info import StoveInfo
from .protocol import (
    EXTRA_PREFIX,
    GET_EXTRA,
    GET_INFO,
    INFO_PREFIX,
    encode_command,
    parse_frame,
    to_cloud_json,
    to_counters_json,
)

_LOGGER = logging.getLogger(__name__)
_PORT = 81
_TIMEOUT = 10
# Status and State are requested together; both reuse one frame.
_FRAME_MAX_AGE = 2.0
# Diagnostic requests: read commands only, so nothing on the stove can change.
_READ_PREFIXES = ("C|Recupero", "C|Recupera")
_QUIET = 1.5  # a multi-part reply is complete once the stove is silent this long
# Settings missing from the frame change rarely; ask the Cloud every 5 minutes.
_EXTRAS_MAX_AGE = 300.0


def _fill_missing[ResponseT: (Status, State)](
    local: ResponseT, cloud: ResponseT | None
) -> ResponseT:
    """Copy Cloud values only into fields the local frame did not provide."""
    if cloud is not None:
        for field in dataclasses.fields(local):
            if getattr(local, field.name) is None:
                setattr(local, field.name, getattr(cloud, field.name))
    return local


class LocalController(MaestroControllerInterface):
    """Serve live readings locally and delegate account data to the Cloud.

    shortcut: one host for the whole account, so only single-stove accounts
    are supported; add a per-stove host when someone has two stoves.
    """

    def __init__(
        self,
        session: aiohttp.ClientSession,
        host: str,
        cloud: MaestroControllerInterface,
    ) -> None:
        """Connect lazily to ws://host:81 and keep the Cloud for the rest."""
        self._session = session
        self._url = f"ws://{host}:{_PORT}"
        self._cloud = cloud
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._lock = asyncio.Lock()
        # Last reply per frame type ("01|" info, "03|" extra) with its read time.
        self._frames: dict[str, tuple[float, list[int]]] = {}
        self._sensor_names: dict[str, str] = {}
        # The Cloud accepts variant names such as "auto"; the stove needs the number.
        self._mappings: dict[str, dict[str, int | str]] = {}
        self._extras_lock = asyncio.Lock()
        self._extras: tuple[Status | None, State | None] = (None, None)
        self._extras_at = -math.inf

    @property
    def is_authenticated(self) -> bool:
        """Return the Cloud login state; the local socket has no login."""
        return self._cloud.is_authenticated

    async def make_request(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        body: object = None,
    ) -> object:
        """Pass raw Cloud requests through."""
        return await self._cloud.make_request(method, url, headers, body)

    async def retrieve_linked_stove_infos(
        self, *, require_unique_codes: bool = False
    ) -> list[StoveInfo]:
        """List the account's stoves from the Cloud."""
        return await self._cloud.retrieve_linked_stove_infos(
            require_unique_codes=require_unique_codes
        )

    async def do_ping_for_stove(self, device_id: str, device_name: str) -> None:
        """Skip the Cloud wake-up ping; the local socket answers directly."""

    async def get_stove_model_for_stove(
        self, model_id: str, device_name: str
    ) -> Model | None:
        """Fetch the model from the Cloud and remember its command names."""
        model = await self._cloud.get_stove_model_for_stove(model_id, device_name)
        if model is not None:
            for group in model.model_configurations or []:
                for config in group.configurations or []:
                    if config.sensor_id and config.sensor_name:
                        self._sensor_names[config.sensor_id] = config.sensor_name
                        self._mappings[config.sensor_id] = config.mappings or {}
        return model

    async def get_stove_status_for_stove(
        self, device_id: str, device_name: str
    ) -> Status | None:
        """Read Status locally; fields the frame lacks come from the Cloud."""
        fields = await self._read_fields()
        # The stove beeps on every settings request, so ask only at start and after
        # a local command (which clears the cache), never on each poll.
        # shortcut: a change made on the stove panel shows after the next command
        # or restart; poll rarely instead if that matters.
        extra = await self._read_fields(GET_EXTRA, EXTRA_PREFIX, max_age=math.inf)
        status, _ = to_cloud_json(fields, extra)
        cloud_status, _ = await self._cloud_extras(device_id, device_name)
        return _fill_missing(Status(status), cloud_status)

    async def get_stove_state_for_stove(
        self, device_id: str, device_name: str
    ) -> State | None:
        """Read State locally; fields the frame lacks come from the Cloud."""
        _, state = to_cloud_json(await self._read_fields())
        _, cloud_state = await self._cloud_extras(device_id, device_name)
        return _fill_missing(State(state), cloud_state)

    async def _cloud_extras(
        self, device_id: str, device_name: str
    ) -> tuple[Status | None, State | None]:
        """Return Cloud replies at most every few minutes, the last ones on failure.

        They only fill settings the local frame lacks (mode, bootloader,
        hysteresis …); a Cloud outage must not stop the local readings.
        """
        async with self._extras_lock:
            if time.monotonic() - self._extras_at > _EXTRAS_MAX_AGE:
                try:
                    self._extras = (
                        await self._cloud.get_stove_status_for_stove(
                            device_id, device_name
                        ),
                        await self._cloud.get_stove_state_for_stove(
                            device_id, device_name
                        ),
                    )
                    self._extras_at = time.monotonic()
                except (
                    MaestroConnectionException,
                    MaestroAuthenticationException,
                ) as err:
                    _LOGGER.debug("Cloud extras unavailable, keeping last: %s", err)
            return self._extras

    async def get_consumption_for_stove(
        self, unique_code: str, anchor_date: date
    ) -> ConsumptionHistory:
        """Consumption history only exists in the Cloud."""
        return await self._cloud.get_consumption_for_stove(unique_code, anchor_date)

    async def get_counters_for_stove(
        self, device_id: str, device_name: str
    ) -> Counters:
        """Read lifetime counters from the local info frame."""
        return Counters(to_counters_json(await self._read_fields()))

    async def activate_program_with_commands_for_stove(
        self,
        device_id: str,
        model_id: str,
        configuration_id: str | None,
        sensor_set_type_id: str,
        commands: list[ProgramCommand],
        callback_on_success: Callable[[], None] | None = None,
    ) -> None:
        """Send the batch locally when every command is known, else via the Cloud.

        A batch is never split, so it either runs locally or in the Cloud as a whole.
        """
        last_info = self._frames.get(INFO_PREFIX)
        local = [
            encode_command(
                self._sensor_names.get(command.SensorId or "", ""),
                self._wire_value(command),
                last_info[1] if last_info is not None else None,
            )
            for command in commands
        ]
        if not commands or None in local:
            await self._cloud.activate_program_with_commands_for_stove(
                device_id,
                model_id,
                configuration_id,
                sensor_set_type_id,
                commands,
                callback_on_success,
            )
            self._extras_at = -math.inf  # show the Cloud-side change soon
            return
        async with self._lock:
            for message in local:
                assert message is not None
                await self._send(message)
            self._frames.clear()  # force fresh readings after the change
        if callback_on_success is not None:
            callback_on_success()

    async def request(self, command: str) -> list[str]:
        """Send one read command and return every reply until the stove goes quiet.

        For finding parameter numbers; write commands are refused.
        """
        if not command.startswith(_READ_PREFIXES):
            raise ValueError("Only read commands (C|Recupero…) are allowed")
        replies: list[str] = []
        async with self._lock:
            await self._send(command)
            assert self._ws is not None
            try:
                async with asyncio.timeout(_TIMEOUT):
                    while True:
                        try:
                            async with asyncio.timeout(_QUIET):
                                message = await self._ws.receive()
                        except TimeoutError:
                            if replies:
                                return replies
                            continue
                        if message.type is not aiohttp.WSMsgType.TEXT:
                            await self._close()
                            raise MaestroConnectionException(
                                f"Local stove socket closed ({message.type.name})"
                            )
                        _LOGGER.debug("Local stove -> %s", message.data)
                        replies.append(message.data)
            except TimeoutError:
                return replies

    def _wire_value(self, command: ProgramCommand) -> object:
        """Translate a Cloud variant name ("auto") into the model's number (6)."""
        value = command.Value
        if isinstance(value, str):
            return self._mappings.get(command.SensorId or "", {}).get(value, value)
        return value

    async def _read_fields(
        self,
        command: str = GET_INFO,
        prefix: str = INFO_PREFIX,
        max_age: float = _FRAME_MAX_AGE,
    ) -> list[int]:
        """Return a recent frame, asking the stove only when the last one is stale."""
        async with self._lock:
            cached = self._frames.get(prefix)
            if cached is not None and time.monotonic() - cached[0] < max_age:
                return cached[1]
            await self._send(command)
            assert self._ws is not None
            try:
                async with asyncio.timeout(_TIMEOUT):
                    while True:
                        message = await self._ws.receive()
                        if message.type is not aiohttp.WSMsgType.TEXT:
                            raise MaestroConnectionException(
                                f"Local stove socket closed ({message.type.name})"
                            )
                        if message.data.startswith(prefix):
                            _LOGGER.debug("Local stove -> %s", message.data)
                            fields = parse_frame(message.data, prefix)
                            self._frames[prefix] = (time.monotonic(), fields)
                            return fields
            except (TimeoutError, ValueError, aiohttp.ClientError) as err:
                await self._close()
                raise MaestroConnectionException(
                    f"No valid reply from the local stove: {err}"
                ) from err
            except MaestroConnectionException:
                await self._close()
                raise

    async def _send(self, message: str) -> None:
        """Send one text command, opening the socket when needed (lock held)."""
        try:
            async with asyncio.timeout(_TIMEOUT):
                if self._ws is None or self._ws.closed:
                    self._ws = await self._session.ws_connect(self._url)
                _LOGGER.debug("Local stove <- %s", message)
                await self._ws.send_str(message)
        except (TimeoutError, aiohttp.ClientError) as err:
            await self._close()
            raise MaestroConnectionException(
                f"Cannot reach the local stove at {self._url}: {err}"
            ) from err

    async def _close(self) -> None:
        if self._ws is not None:
            await self._ws.close()
            self._ws = None
