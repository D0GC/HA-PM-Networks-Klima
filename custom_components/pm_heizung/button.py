"""Tasten je Raum: „Lüften“ (Heizung pausiert wie bei offenem Fenster)."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import slugify

from . import PmHeizungConfigEntry
from .entity import RoomEntity
from .room import RoomController

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PmHeizungConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Taste „Lüften“ für jeden Raum anlegen."""
    for subentry_id, room in entry.runtime_data.rooms.items():
        async_add_entities([VentButton(room)], config_subentry_id=subentry_id)


class VentButton(RoomEntity, ButtonEntity):
    """Meldet Lüften: Heizung pausiert, bis die Temperatur wieder steigt (höchstens 15 min)."""

    _attr_translation_key = "lueften"

    def __init__(self, room: RoomController) -> None:
        """Initialisieren."""
        super().__init__(room, "lueften")
        self.entity_id = f"button.pm_{slugify(room.name)}_lueften"

    async def async_press(self) -> None:
        """Lüften beginnen."""
        self.room.start_vent(None, "manuell")
