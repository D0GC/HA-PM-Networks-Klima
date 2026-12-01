"""Lüftungserkennung ohne Fensterkontakt und Ofenmodus."""

from __future__ import annotations

from typing import Any

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.pm_heizung.const import DOMAIN, SUBENTRY_ROOM

from .conftest import (
    advance,
    backend_state,
    base_options,
    room_data,
    set_home_states,
    set_schedule,
    settle,
)

CLIMATE = "climate.pm_wohnzimmer"
GRUND = "sensor.pm_wohnzimmer_grund"
RAUMSENSOR = "sensor.raum_wohnzimmer"
FEUCHTE = "sensor.feuchte_wohnzimmer"
FUEHLER = "sensor.ofenrohr"
OFEN = "switch.pm_ofen"


def attrs(hass: HomeAssistant, entity: str = CLIMATE) -> dict:
    return dict(hass.states.get(entity).attributes)


def set_temp(hass: HomeAssistant, value: float, entity: str = RAUMSENSOR) -> None:
    hass.states.async_set(entity, str(value), {"unit_of_measurement": "°C"})


async def temps(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, values: list[float], step: float = 60
) -> None:
    """Messwerte des Raumsensors im Abstand von `step` Sekunden."""
    for value in values:
        set_temp(hass, value)
        await hass.async_block_till_done()
        await advance(hass, freezer, step)


def vent_room(**overrides: Any) -> dict[str, Any]:
    """Raum ohne Fensterkontakt, mit externem Raumsensor."""
    return room_data(fenstersensoren=[], temperatursensor=RAUMSENSOR, **overrides)


# --- Teil A: Lüften ---------------------------------------------------------
async def test_vent_detected_and_ended_by_rise(
    hass: HomeAssistant, setup_integration, freezer
) -> None:
    """Sturz um 0,8 K in 5 min -> Frostschutz; Wiederanstieg 0,3 K für 3 min -> Ende."""
    set_temp(hass, 21.0)
    events: list[dict] = []
    hass.bus.async_listen(f"{DOMAIN}_lueften", lambda e: events.append(dict(e.data)))
    await setup_integration(data=vent_room())
    await settle(hass, freezer)
    assert backend_state(hass) == ("heat", 21.0)
    assert hass.states.get("binary_sensor.pm_wohnzimmer_fenster_offen").state == "off"

    await temps(hass, freezer, [20.8, 20.5, 20.1])
    await settle(hass, freezer)
    assert hass.states.get(GRUND).state == "lueften"
    assert backend_state(hass) == ("heat", 7.0)
    assert attrs(hass)["lueften_quelle"] == "erkannt"
    assert attrs(hass)["anzeige"].startswith("Gelüftet · Frostschutz bis ")
    window = hass.states.get("binary_sensor.pm_wohnzimmer_fenster_offen")
    assert window.state == "on" and window.attributes["quelle"] == "erkannt"
    assert events[-1]["aktiv"] is True

    await temps(hass, freezer, [19.6, 19.4])  # fällt weiter: Minimum 19,4
    await temps(hass, freezer, [19.8])  # +0,4 K über dem Minimum
    await advance(hass, freezer, 200)
    await settle(hass, freezer)
    assert hass.states.get(GRUND).state == "zeitplan"
    assert backend_state(hass) == ("heat", 21.0)
    assert events[-1] == {**events[-1], "aktiv": False, "grund": "wiederanstieg"}


async def test_vent_ignores_slow_cooling_jumps_and_mild_weather(
    hass: HomeAssistant, setup_integration, freezer
) -> None:
    """Langsames Abkühlen, Messsprünge und milde Außentemperatur lösen nichts aus."""
    set_temp(hass, 21.0)
    await setup_integration(data=vent_room())
    await settle(hass, freezer)
    await temps(hass, freezer, [20.9, 20.8, 20.7, 20.6, 20.5, 20.4], step=120)
    assert hass.states.get(GRUND).state == "zeitplan"
    await temps(hass, freezer, [16.0])  # Sprung > 3 K = Messfehler
    assert hass.states.get(GRUND).state == "zeitplan"
    hass.states.async_set("sensor.aussentemperatur", "15.0")
    await temps(hass, freezer, [20.4, 19.0])
    assert hass.states.get(GRUND).state == "zeitplan"


async def test_vent_after_shower_needs_stronger_drop(
    hass: HomeAssistant, setup_integration, freezer
) -> None:
    """Nach dem Duschen (Feuchte +10 %) gilt mindestens 2 K."""
    set_temp(hass, 24.0)
    hass.states.async_set(FEUCHTE, "55", {"unit_of_measurement": "%"})
    await setup_integration(data=vent_room(feuchtesensor=FEUCHTE))
    await settle(hass, freezer)
    hass.states.async_set(FEUCHTE, "80", {"unit_of_measurement": "%"})
    await hass.async_block_till_done()
    await temps(hass, freezer, [24.0, 23.4, 22.8])  # 1,2 K: nach dem Duschen normal
    assert hass.states.get(GRUND).state == "zeitplan"
    await temps(hass, freezer, [22.0, 21.0])  # 3 K in 2 min
    assert hass.states.get(GRUND).state == "lueften"


async def test_vent_button_service_false_alarm_and_operation(
    hass: HomeAssistant, setup_integration, freezer
) -> None:
    """Taste und Dienst; Fehlalarm hebt die Schwelle; Bedienung beendet das Lüften."""
    set_temp(hass, 21.0)
    await setup_integration(data=vent_room())
    await settle(hass, freezer)

    await hass.services.async_call(
        "button", "press", {"entity_id": "button.pm_wohnzimmer_lueften"}, blocking=True
    )
    await settle(hass, freezer)
    assert hass.states.get(GRUND).state == "lueften"
    assert attrs(hass)["anzeige"].startswith("Lüften · Frostschutz bis ")
    await advance(hass, freezer, 15 * 60)
    await settle(hass, freezer)
    assert hass.states.get(GRUND).state == "zeitplan"  # Dauer abgelaufen

    await temps(hass, freezer, [20.8, 20.1])  # erkannt
    assert hass.states.get(GRUND).state == "lueften"
    await hass.services.async_call(
        DOMAIN, "lueften_beenden", {"entity_id": CLIMATE, "fehlalarm": True}, blocking=True
    )
    await hass.async_block_till_done()
    assert hass.states.get(GRUND).state == "zeitplan"
    await advance(hass, freezer, 600)
    await temps(hass, freezer, [20.2, 19.4])  # 0,8 K reicht jetzt nicht mehr (Schwelle 1,0)
    assert hass.states.get(GRUND).state == "zeitplan"

    await hass.services.async_call(DOMAIN, "lueften", {"entity_id": CLIMATE}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(GRUND).state == "lueften"
    await hass.services.async_call(
        "climate", "set_temperature", {"entity_id": CLIMATE, "temperature": 22}, blocking=True
    )
    await hass.async_block_till_done()
    assert hass.states.get(GRUND).state == "manuell"


async def test_vent_detection_off_with_window_contact(
    hass: HomeAssistant, setup_integration, freezer
) -> None:
    """Mit Fensterkontakt ist die Erkennung standardmäßig aus."""
    set_temp(hass, 21.0)
    await setup_integration(data=room_data(temperatursensor=RAUMSENSOR))
    await settle(hass, freezer)
    assert attrs(hass)["lueftungserkennung"] is False
    await temps(hass, freezer, [20.5, 19.8])
    assert hass.states.get(GRUND).state == "zeitplan"


# --- Teil B: Ofen -----------------------------------------------------------
async def test_stove_switch_base_tail_and_return(
    hass: HomeAssistant, setup_integration, freezer
) -> None:
    """Schalter: Grundlast; aus -> Nachlauf, solange der Raum warm ist; dann Zeitplan."""
    set_temp(hass, 21.0)
    set_schedule(hass, True, 21.0, next_in_min=600)
    await setup_integration(data=room_data(temperatursensor=RAUMSENSOR, ofen_rolle="ofenraum"))
    await settle(hass, freezer)
    assert hass.states.get(OFEN).state == "off"

    await hass.services.async_call("switch", "turn_on", {"entity_id": OFEN}, blocking=True)
    await settle(hass, freezer)
    assert hass.states.get(GRUND).state == "ofen"
    assert backend_state(hass) == ("heat", 17.0)
    assert attrs(hass)["anzeige"] == "Ofen · 17 °C"
    assert attrs(hass, OFEN)["quelle"] == "schalter"

    await temps(hass, freezer, [23.0, 24.5])
    await hass.services.async_call("switch", "turn_off", {"entity_id": OFEN}, blocking=True)
    await settle(hass, freezer)
    assert hass.states.get(GRUND).state == "ofen"  # Nachlauf: 24,5 > 21 + 0,5
    assert attrs(hass)["anzeige"] == "Ofen-Nachlauf · 17 °C"

    await temps(hass, freezer, [22.0, 21.4])
    await settle(hass, freezer)
    assert hass.states.get(GRUND).state == "zeitplan"
    assert backend_state(hass) == ("heat", 21.0)


async def test_stove_sensor_and_cooling_end(
    hass: HomeAssistant, setup_integration, freezer
) -> None:
    """Fühler über 45 °C -> an; unter 35 °C -> aus. Handwert hat Vorrang."""
    set_temp(hass, 21.0)
    set_temp(hass, 20.0, FUEHLER)
    await setup_integration(
        data=room_data(temperatursensor=RAUMSENSOR, ofen_rolle="ofenraum", ofen_fuehler=FUEHLER)
    )
    await settle(hass, freezer)
    set_temp(hass, 60.0, FUEHLER)
    await settle(hass, freezer)
    assert hass.states.get(OFEN).state == "on"
    assert attrs(hass, OFEN)["quelle"] == "fuehler"
    assert backend_state(hass) == ("heat", 17.0)

    set_temp(hass, 30.0, FUEHLER)
    await settle(hass, freezer)
    assert hass.states.get(OFEN).state == "off"
    assert hass.states.get(GRUND).state == "zeitplan"  # Raum nicht wärmer als geplant

    set_temp(hass, 70.0, FUEHLER)
    await settle(hass, freezer)
    await hass.services.async_call(
        "climate", "set_temperature", {"entity_id": CLIMATE, "temperature": 22}, blocking=True
    )
    await settle(hass, freezer)
    assert hass.states.get(GRUND).state == "manuell"
    assert backend_state(hass) == ("heat", 22.0)


async def test_stove_without_sensor_ends_on_cooling_and_max(
    hass: HomeAssistant, setup_integration, freezer
) -> None:
    """Ohne Fühler: Ende bei 1 K unter dem Höchstwert (nach 60 min) bzw. nach 8 h."""
    set_temp(hass, 21.0)
    await setup_integration(data=room_data(temperatursensor=RAUMSENSOR, ofen_rolle="ofenraum"))
    await settle(hass, freezer)
    await hass.services.async_call("switch", "turn_on", {"entity_id": OFEN}, blocking=True)
    await temps(hass, freezer, [22.0, 23.0, 24.0], step=600)
    await temps(hass, freezer, [23.5, 22.9], step=1800)
    assert hass.states.get(OFEN).state == "off"

    await hass.services.async_call("switch", "turn_on", {"entity_id": OFEN}, blocking=True)
    await advance(hass, freezer, 8 * 3600 + 5)
    assert hass.states.get(OFEN).state == "off"


async def test_stove_suspect_event(hass: HomeAssistant, setup_integration, freezer) -> None:
    """Ohne Fühler: ungeheizter Anstieg um 1,5 K -> nur Verdacht, keine Umschaltung."""
    set_temp(hass, 20.0)
    set_schedule(hass, False)  # Eco 18 °C -> Thermostat heizt nicht
    events: list[dict] = []
    hass.bus.async_listen(f"{DOMAIN}_ofen_verdacht", lambda e: events.append(dict(e.data)))
    await setup_integration(data=room_data(temperatursensor=RAUMSENSOR, ofen_rolle="ofenraum"))
    await settle(hass, freezer)
    await temps(hass, freezer, [20.5, 21.0, 21.6], step=300)
    assert events and events[0]["raum"] == "Wohnzimmer"
    assert hass.states.get(OFEN).state == "off"
    assert attrs(hass, OFEN)["verdacht"] is True


async def test_stove_neighbor_room(hass: HomeAssistant, backend, freezer) -> None:
    """Nachbarraum: Zeitplan minus 1 K, sobald er 0,5 K wärmer ist als beim Ofenstart."""
    set_home_states(hass, True)
    set_schedule(hass, True, 21.0, next_in_min=600)
    set_temp(hass, 21.0)
    set_temp(hass, 20.0, "sensor.raum_kueche")
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="PM Klima",
        unique_id=DOMAIN,
        data={},
        options=base_options(),
        subentries_data=[
            {
                "data": room_data(temperatursensor=RAUMSENSOR, ofen_rolle="ofenraum"),
                "subentry_type": SUBENTRY_ROOM,
                "title": "Wohnzimmer",
                "unique_id": "wohnzimmer",
            },
            {
                "data": room_data(
                    klimageraete=["climate.kueche_fehlt"],
                    fenstersensoren=[],
                    temperatursensor="sensor.raum_kueche",
                    ofen_rolle="nachbarraum",
                ),
                "subentry_type": SUBENTRY_ROOM,
                "title": "Küche",
                "unique_id": "kuche",
            },
        ],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await settle(hass, freezer)
    kueche = "climate.pm_kuche"
    await hass.services.async_call("switch", "turn_on", {"entity_id": OFEN}, blocking=True)
    await settle(hass, freezer)
    assert attrs(hass, kueche)["grund"] == "zeitplan"  # noch nicht wärmer
    set_temp(hass, 20.6, "sensor.raum_kueche")
    await settle(hass, freezer)
    assert attrs(hass, kueche)["grund"] == "ofen"
    assert hass.states.get(kueche).attributes["temperature"] == 20.0
    assert attrs(hass, kueche)["anzeige"] == "Ofen (Nachbarraum) · 20 °C"
    await hass.services.async_call("switch", "turn_off", {"entity_id": OFEN}, blocking=True)
    await settle(hass, freezer)
    assert attrs(hass, kueche)["grund"] == "zeitplan"
