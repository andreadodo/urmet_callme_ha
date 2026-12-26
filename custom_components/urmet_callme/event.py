from homeassistant.components.event import EventDeviceClass, EventEntity
from homeassistant.core import callback

from .entity import CallMeEntity, add_per_module


async def async_setup_entry(hass, entry, async_add_entities):
    add_per_module(entry, async_add_entities,
                   lambda client, mac: [Doorbell(client, mac, "doorbell")])


class Doorbell(CallMeEntity, EventEntity):
    _attr_device_class = EventDeviceClass.DOORBELL
    _attr_event_types = ["ring", "ring_end"]

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # entità creata proprio da uno squillo: non perderlo
        if self.client.ringing(self.mac):
            self._trigger_event("ring")
            self.async_write_ha_state()

    @callback
    def _handle_event(self, event, mac, data):
        if mac == self.mac and event in ("ring", "ring_end"):
            self._trigger_event(event, data)
        super()._handle_event(event, mac, data)
