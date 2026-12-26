from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.core import callback
from homeassistant.const import EntityCategory


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([Connection(entry)])


class Connection(BinarySensorEntity):
    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "connection"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, entry):
        self.client = entry.runtime_data
        self._attr_unique_id = f"{entry.unique_id}_connection"

    @property
    def is_on(self):
        return self.client.sip.registered.is_set()

    async def async_added_to_hass(self):
        @callback
        def update(event, mac, data):
            if event == "connection":
                self.async_write_ha_state()

        self.async_on_remove(self.client.add_listener(update))
