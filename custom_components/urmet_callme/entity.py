from __future__ import annotations

from homeassistant.core import callback
from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC, DeviceInfo, format_mac
from homeassistant.helpers.entity import Entity

from .const import DOMAIN


@callback
def add_per_module(entry, async_add_entities, factory) -> None:
    """Crea le entità per i moduli noti e per quelli scoperti in seguito."""
    client = entry.runtime_data
    known: set[str] = set()

    @callback
    def add(mac: str) -> None:
        if mac not in known:
            known.add(mac)
            async_add_entities(factory(client, mac))

    @callback
    def on_event(event, mac, data) -> None:
        if mac and event in ("new_module", "module", "ring") and mac in client.modules:
            add(mac)

    entry.async_on_unload(client.add_listener(on_event))
    for mac in list(client.modules):
        add(mac)


class CallMeEntity(Entity):
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, client, mac: str, key: str) -> None:
        self.client, self.mac = client, mac
        self._attr_unique_id = f"{mac}_{key}"
        self._attr_translation_key = key
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, mac)}, connections={(CONNECTION_NETWORK_MAC, format_mac(mac))},
            manufacturer="Urmet", model="CallMe 1083/58A", name=client.modules[mac].name)

    @property
    def available(self) -> bool:
        return self.client.sip.registered.is_set()

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self.client.add_listener(self._handle_event))

    @callback
    def _handle_event(self, event: str, mac: str | None, data: dict) -> None:
        if event == "connection" or mac == self.mac:
            self.async_write_ha_state()
