import asyncio

from homeassistant.components.button import ButtonEntity
from homeassistant.exceptions import HomeAssistantError

from .entity import CallMeEntity, add_per_module
from .lib.client import GATE, MAIN, STAIRS
from .lib.sip import SipError

# chiave -> azione
ACTIONS = {
    "door": lambda c, mac: c.open_panel(mac, MAIN),
    "door_stairs": lambda c, mac: c.open_panel(mac, STAIRS),
    "open_caller": lambda c, mac: c.open_caller(mac),
    "view_main": lambda c, mac: c.view(mac, MAIN),
    "view_stairs": lambda c, mac: c.view(mac, STAIRS),
    "view_caller": lambda c, mac: c.view_caller(mac),
    "next_camera": lambda c, mac: c.next_camera(mac),
    "hangup": lambda c, mac: c.close_view(),
    "gate": lambda c, mac: c.command(mac, GATE),
}


async def async_setup_entry(hass, entry, async_add_entities):
    add_per_module(entry, async_add_entities,
                   lambda client, mac: [ActionButton(client, mac, key) for key in ACTIONS])


class ActionButton(CallMeEntity, ButtonEntity):
    def __init__(self, client, mac, key):
        super().__init__(client, mac, key)
        self.key = key
        # secondo relè: non cablato in tutti gli impianti
        self._attr_entity_registry_enabled_default = key != "gate"

    async def async_press(self) -> None:
        try:
            await ACTIONS[self.key](self.client, self.mac)
        except (SipError, OSError, asyncio.TimeoutError) as err:
            raise HomeAssistantError(f"Comando non riuscito: {err}") from err
