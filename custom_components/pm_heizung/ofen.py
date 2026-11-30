"""Ofenmodus: Holz- oder Kaminofen in einem Raum erkennen und die Heizung zurücknehmen.

Der Ofen wird nie gesteuert. Diese Klasse ermittelt nur, ob er brennt:

* Ofenfühler (Temperatur am Ofenrohr/Gehäuse): an ab ``STOVE_ON_TEMP``, aus unter
  ``STOVE_OFF_TEMP`` (nachdem er einmal heiß war).
* Schalter ``switch.pm_ofen`` (Panel, App, Sprachassistent).
* Ohne Fühler endet ein per Schalter gemeldeter Ofen, wenn der Ofenraum nach mindestens
  ``STOVE_COOL_MIN_MINUTES`` um ``STOVE_COOL_DROP`` unter seinen Höchstwert fällt.
* Spätestens nach ``STOVE_MAX_HOURS`` endet der Ofenmodus von selbst.
* Ohne Fühler: steigt der Ofenraum ungeheizt deutlich an, gibt es nur einen Verdacht
  (Ereignis ``pm_heizung_ofen_verdacht``), keine stille Umschaltung.

Wie die Räume darauf reagieren, entscheidet ``RoomController.compute``.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from datetime import datetime, timedelta
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.components.climate import HVACAction
from homeassistant.core import (
    CALLBACK_TYPE,
    Event,
    EventStateChangedData,
    HomeAssistant,
    callback,
)
from homeassistant.helpers.event import async_track_point_in_time, async_track_state_change_event
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    CONF_STOVE_SENSOR,
    CONF_TEMP_SENSOR,
    DOMAIN,
    EVENT_STOVE,
    EVENT_STOVE_SUSPECT,
    STORAGE_VERSION,
    STOVE_COOL_DROP,
    STOVE_COOL_MIN_MINUTES,
    STOVE_MAX_HOURS,
    STOVE_OFF_TEMP,
    STOVE_ON_TEMP,
    STOVE_SUSPECT_HOLD_MINUTES,
    STOVE_SUSPECT_MINUTES,
    STOVE_SUSPECT_RISE,
)

if TYPE_CHECKING:
    from .room import RoomController

_LOGGER = logging.getLogger(__name__)

SOURCE_SENSOR = "fuehler"
SOURCE_SWITCH = "schalter"


def _float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _parse(value: Any) -> datetime | None:
    if isinstance(value, str) and (parsed := dt_util.parse_datetime(value)):
        return dt_util.as_utc(parsed)
    return None


class Stove:
    """Zustand des Ofens (an/aus, Quelle, Verdacht), neustartsicher gespeichert."""

    def __init__(self, hass: HomeAssistant, entry_id: str, room: RoomController) -> None:
        """Initialisieren."""
        self.hass = hass
        self.room = room
        self.active = False
        self.since: datetime | None = None
        self.source: str | None = None
        self.peak: float | None = None  # Höchstwert im Ofenraum seit dem Start
        self.sensor_hot = False  # Fühler war seit dem Start über der Einschaltschwelle
        self.suspect_since: datetime | None = None
        self._temps: deque[tuple[datetime, float]] = deque(maxlen=200)
        self._listeners: list[Callable[[], None]] = []
        self._unsubs: list[CALLBACK_TYPE] = []
        self._max_timer: CALLBACK_TYPE | None = None
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.ofen"
        )

    # --- Konfiguration ---------------------------------------------------
    @property
    def sensor(self) -> str | None:
        """Ofenfühler (Temperatursensor am Ofen) oder None."""
        return self.room.data.get(CONF_STOVE_SENSOR) or None

    def sensor_value(self) -> float | None:
        if not self.sensor:
            return None
        st = self.hass.states.get(self.sensor)
        return _float(st.state) if st else None

    @property
    def until(self) -> datetime | None:
        """Spätestes Ende."""
        return self.since + timedelta(hours=STOVE_MAX_HOURS) if self.since else None

    # --- Lebenszyklus ----------------------------------------------------
    async def async_load(self) -> None:
        """Gespeicherten Zustand laden (ein abgelaufener Ofen bleibt aus)."""
        data = await self._store.async_load() or {}
        since = _parse(data.get("since"))
        if (
            data.get("active")
            and since
            and since + timedelta(hours=STOVE_MAX_HOURS) > dt_util.utcnow()
        ):
            self.active = True
            self.since = since
            self.source = data.get("source")
            self.peak = _float(data.get("peak"))
            self.sensor_hot = bool(data.get("sensor_hot"))

    def _save(self) -> None:
        self._store.async_delay_save(
            lambda: {
                "active": self.active,
                "since": self.since.isoformat() if self.since else None,
                "source": self.source,
                "peak": self.peak,
                "sensor_hot": self.sensor_hot,
            },
            1.0,
        )

    @callback
    def async_start(self) -> None:
        """Auf Fühler und Raumsensor hören."""
        tracked = [e for e in (self.sensor, self.room.data.get(CONF_TEMP_SENSOR)) if e]
        if tracked:
            self._unsubs.append(
                async_track_state_change_event(self.hass, tracked, self._async_on_state)
            )
        if (value := self.room.current_temperature()) is not None:
            self._temps.append((dt_util.utcnow(), value))  # Ausgangswert für den Verdacht
        self._arm_max()
        self._check_sensor()

    @callback
    def async_stop(self) -> None:
        """Listener und Timer lösen."""
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        if self._max_timer:
            self._max_timer()
            self._max_timer = None

    @callback
    def add_listener(self, cb: Callable[[], None]) -> CALLBACK_TYPE:
        """Listener für Zustandswechsel (Räume, Entitäten)."""
        self._listeners.append(cb)

        @callback
        def _remove() -> None:
            if cb in self._listeners:
                self._listeners.remove(cb)

        return _remove

    def _notify(self) -> None:
        for cb in list(self._listeners):
            cb()

    # --- Bedienung -------------------------------------------------------
    @callback
    def turn_on(self, source: str = SOURCE_SWITCH) -> None:
        """Ofen als brennend melden."""
        if self.active:
            return
        now = dt_util.utcnow()
        self.active = True
        self.since = now
        self.source = source
        self.peak = self.room.current_temperature()
        value = self.sensor_value()
        self.sensor_hot = value is not None and value >= STOVE_ON_TEMP
        self.suspect_since = None
        _LOGGER.info("%s: Ofen an (%s)", self.room.name, source)
        self._arm_max()
        self._save()
        self.hass.bus.async_fire(
            EVENT_STOVE, {"raum": self.room.name, "aktiv": True, "quelle": source}
        )
        self._notify()

    @callback
    def turn_off(self, reason: str = SOURCE_SWITCH) -> None:
        """Ofen ist aus."""
        if not self.active:
            return
        self.active = False
        self.since = None
        self.source = None
        self.peak = None
        self.sensor_hot = False
        _LOGGER.info("%s: Ofen aus (%s)", self.room.name, reason)
        self._arm_max()
        self._save()
        self.hass.bus.async_fire(
            EVENT_STOVE, {"raum": self.room.name, "aktiv": False, "grund": reason}
        )
        self._notify()

    # --- Erkennung -------------------------------------------------------
    def _arm_max(self) -> None:
        if self._max_timer:
            self._max_timer()
            self._max_timer = None
        if self.active and (until := self.until) is not None:

            @callback
            def _fire(_now: datetime) -> None:
                self._max_timer = None
                self.turn_off("hoechstdauer")

            self._max_timer = async_track_point_in_time(self.hass, _fire, until)

    @callback
    def _async_on_state(self, event: Event[EventStateChangedData]) -> None:
        if event.data["entity_id"] == self.sensor:
            self._check_sensor()
        else:
            self._check_room()

    def _check_sensor(self) -> None:
        value = self.sensor_value()
        if value is None:
            return
        if value >= STOVE_ON_TEMP:
            if not self.active:
                self.turn_on(SOURCE_SENSOR)
            elif not self.sensor_hot:
                self.sensor_hot = True
                self._save()
        elif self.active and self.sensor_hot and value < STOVE_OFF_TEMP:
            self.turn_off("fuehler")

    def _check_room(self) -> None:
        value = self.room.current_temperature()
        if value is None:
            return
        now = dt_util.utcnow()
        self._temps.append((now, value))
        horizon = now - timedelta(minutes=STOVE_SUSPECT_MINUTES)
        while len(self._temps) > 2 and self._temps[1][0] < horizon:
            self._temps.popleft()  # den letzten Wert vor dem Zeitfenster behalten
        if self.active:
            if self.peak is None or value > self.peak:
                self.peak = value
                self._save()
            elif (
                not self.sensor
                and self.since is not None
                and now - self.since >= timedelta(minutes=STOVE_COOL_MIN_MINUTES)
                and value <= self.peak - STOVE_COOL_DROP
            ):
                self.turn_off("abkuehlung")
            return
        self._check_suspect(now, value)

    def _check_suspect(self, now: datetime, value: float) -> None:
        """Ohne Fühler: deutlicher Anstieg ohne Heizen -> Verdacht melden (einmal je Stunde)."""
        if self.sensor:
            return
        if self.suspect_since and now - self.suspect_since < timedelta(
            minutes=STOVE_SUSPECT_HOLD_MINUTES
        ):
            return
        lowest = min(v for _t, v in self._temps)
        if value - lowest < STOVE_SUSPECT_RISE:
            return
        if self.room.hvac_action() == HVACAction.HEATING:
            return
        self.suspect_since = now
        _LOGGER.info("%s: Ofen vermutet (Anstieg %.1f K)", self.room.name, value - lowest)
        self.hass.bus.async_fire(
            EVENT_STOVE_SUSPECT,
            {"raum": self.room.name, "anstieg": round(value - lowest, 1)},
        )
        self._notify()

    @property
    def suspected(self) -> bool:
        return self.suspect_since is not None and dt_util.utcnow() - self.suspect_since < timedelta(
            minutes=STOVE_SUSPECT_HOLD_MINUTES
        )

    def attributes(self) -> dict[str, Any]:
        """Attribute für switch.pm_ofen."""
        return {
            "raum": self.room.name,
            "quelle": self.source,
            "seit": self.since.isoformat() if self.since else None,
            "bis_spaetestens": self.until.isoformat() if self.until else None,
            "fuehler": self.sensor,
            "fuehler_temperatur": self.sensor_value(),
            "hoechstwert_raum": self.peak,
            "verdacht": self.suspected,
        }
