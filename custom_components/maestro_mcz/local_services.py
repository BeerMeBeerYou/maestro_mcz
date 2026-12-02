"""Diagnostic service for the local stove connection (fork addition, not upstream)."""

from __future__ import annotations

import probatio as vol
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from .const import DOMAIN
from .maestro.cloud.controller.controller import MaestroConnectionException
from .maestro.local.controller import LocalController

SERVICE_LOCAL_REQUEST = "local_request"


def async_register_local_request(
    hass: HomeAssistant, controller: LocalController
) -> None:
    """Let an admin read raw stove replies, e.g. C|RecuperoParametri.

    shortcut: one service for the last set-up local entry; fine for a single
    stove, needs an entry/device field once several local stoves exist.
    """

    async def handle(call: ServiceCall) -> ServiceResponse:
        try:
            replies = await controller.request(call.data["command"])
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err
        except MaestroConnectionException as err:
            raise HomeAssistantError(str(err)) from err
        return {"replies": [*replies]}

    hass.services.async_register(
        DOMAIN,
        SERVICE_LOCAL_REQUEST,
        handle,
        schema=vol.Schema({vol.Required("command"): str}),
        supports_response=SupportsResponse.ONLY,
    )
