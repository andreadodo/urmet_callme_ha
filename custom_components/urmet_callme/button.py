import asyncio

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.exceptions import HomeAssistantError

from .entity import CallMeEntity, add_per_module
from .lib.client import DOOR, GATE, MAIN, NEXT_CAMERA, OPEN_AUDIO, STAIRS
from .lib.sip import SipError

# chiave -> azione
ACTIONS = {
    "door": lambda c, mac: c.open_panel(mac, MAIN),
    "door_stairs": lambda c, mac: c.open_panel(mac, STAIRS),
    "open_both": lambda c, mac: c.open_both(mac),
    "open_caller": lambda c, mac: c.open_caller(mac),
    "view_main": lambda c, mac: c.view(mac, MAIN),
    "view_stairs": lambda c, mac: c.view(mac, STAIRS),
    "view_caller": lambda c, mac: c.view_caller(mac),
    "next_camera": lambda c, mac: c.next_camera(mac),
    "hangup": lambda c, mac: c.close_view(),
}

# toni grezzi per le prove, disabilitati di default ("gate" è la chiave storica del tono 2)
DEBUG_DIGITS = {"dtmf_door": DOOR, "gate": GATE, "dtmf_next_camera": NEXT_CAMERA,
                "dtmf_audio": OPEN_AUDIO}
ACTIONS.update({key: lambda c, mac, digit=digit: c.debug_dtmf(mac, digit)
                for key, digit in DEBUG_DIGITS.items()})


async def async_setup_entry(hass, entry, async_add_entities):
    add_per_module(entry, async_add_entities,
                   lambda client, mac: [ActionButton(client, mac, key) for key in ACTIONS])


class ActionButton(CallMeEntity, ButtonEntity):
    def __init__(self, client, mac, key):
        super().__init__(client, mac, key)
        self.key = key
        if key in DEBUG_DIGITS:
            self._attr_entity_registry_enabled_default = False
            self._attr_entity_category = EntityCategory.DIAGNOSTIC

    async def async_press(self) -> None:
        try:
            await ACTIONS[self.key](self.client, self.mac)
        except (SipError, OSError, asyncio.TimeoutError) as err:
            raise HomeAssistantError(f"Comando non riuscito: {err}") from err
