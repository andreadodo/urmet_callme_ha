import asyncio

from homeassistant.components.button import ButtonEntity
from homeassistant.exceptions import HomeAssistantError

from .entity import CallMeEntity, add_per_module
from .lib.client import DOOR, GATE
from .lib.sip import SipError


async def async_setup_entry(hass, entry, async_add_entities):
    add_per_module(entry, async_add_entities, lambda client, mac: [
        OpenButton(client, mac, "door", DOOR), OpenButton(client, mac, "gate", GATE)])


class OpenButton(CallMeEntity, ButtonEntity):
    def __init__(self, client, mac, key, digit):
        super().__init__(client, mac, key)
        self.digit = digit
        # il secondo relè non è cablato in tutti gli impianti
        self._attr_entity_registry_enabled_default = digit == DOOR

    async def async_press(self) -> None:
        try:
            await self.client.open(self.mac, self.digit)
        except (SipError, OSError, asyncio.TimeoutError) as err:
            raise HomeAssistantError(f"Apertura non riuscita: {err}") from err
