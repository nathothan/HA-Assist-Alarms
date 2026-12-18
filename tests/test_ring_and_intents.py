"""Tests for the ring loop, stop/cancel/snooze intents and device settings.

Home Assistant is not installed for these tests, so the few names the
integration imports from it are replaced with small stand-ins.
"""

import asyncio
import importlib
import re
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_PKG = _ROOT / "custom_components" / "ha_alarms"
_SENTENCES = _ROOT / "config" / "custom_sentences" / "en" / "ha_alarms.yaml"


def _module(name, **attrs):
    mod = types.ModuleType(name)
    mod.__dict__.update(attrs)
    sys.modules[name] = mod
    return mod


class _IntentHandler:
    pass


_intent = _module(
    "homeassistant.helpers.intent", IntentHandler=_IntentHandler,
    Intent=object, IntentResponse=object, async_register=MagicMock(),
)
_er = _module("homeassistant.helpers.entity_registry", async_get=MagicMock(),
              async_entries_for_device=MagicMock(return_value=[]))
_dt = _module("homeassistant.util.dt", UTC=timezone.utc,
              now=lambda: datetime.now(timezone.utc))
_module("homeassistant")
_module("homeassistant.core", HomeAssistant=object, callback=lambda f: f)
_module("homeassistant.config_entries", ConfigEntry=object)
_module("homeassistant.helpers", intent=_intent, entity_registry=_er)
_module("homeassistant.helpers.event",
        async_track_state_change_event=None, async_track_point_in_time=MagicMock())
_module("homeassistant.helpers.dispatcher", async_dispatcher_send=MagicMock())
_module("homeassistant.helpers.storage", Store=MagicMock())
_module("homeassistant.util", dt=_dt)
# Load submodules without running the integration's __init__.py.
_module("ha_alarms_under_test", __path__=[str(_PKG)])

const = importlib.import_module("ha_alarms_under_test.const")
announcer = importlib.import_module("ha_alarms_under_test.announcer")
handlers = importlib.import_module("ha_alarms_under_test.intent_handler")

SAT = "assist_satellite.kitchen_voice_assistant_assist_satellite"
PLAYER = "media_player.kitchen_voice_assistant"


# ---------------------------------------------------------------------------
# Ring loop, driven by a simulated clock
# ---------------------------------------------------------------------------

class _State:
    def __init__(self, state, **attributes):
        self.state = state
        self.attributes = attributes


class _Ring:
    """Runs Announcer.ring with a fake clock; `script` maps seconds to actions."""

    def __init__(self, monkeypatch, *, media=True):
        self.now = 0.0
        self.calls = []
        self.script = {}
        self.listener = None
        self.states = {SAT: _State("idle"), PLAYER: _State("playing", volume_level=0.4)}
        self.hass = MagicMock()
        self.hass.states.get = self.states.get
        self.hass.services.async_call = self._service
        self.hass.async_create_task = lambda coro: asyncio.ensure_future(coro)
        self.announcer = announcer.Announcer(self.hass)
        real_sleep = asyncio.sleep

        async def sleep(seconds):
            await real_sleep(0)
            self.now += seconds
            for when in sorted(t for t in self.script if t <= self.now):
                self.script.pop(when)()

        loop = types.SimpleNamespace(time=lambda: self.now)
        fake = types.SimpleNamespace(
            sleep=sleep, Event=asyncio.Event, get_event_loop=lambda: loop)
        monkeypatch.setattr(announcer, "asyncio", fake)
        monkeypatch.setattr(announcer, "_get_media_player_id",
                            lambda *_: PLAYER if media else None)
        monkeypatch.setattr(announcer, "async_track_state_change_event", self._track)

    def _track(self, _hass, _ids, listener):
        self.listener = listener
        return lambda: None

    async def _service(self, domain, service, data, blocking):
        self.calls.append((self.now, service, data))

    def satellite(self, state):
        self.states[SAT] = _State(state)
        self.listener(types.SimpleNamespace(data={"new_state": self.states[SAT]}))

    def at(self, when, state):
        self.script[when] = lambda: self.satellite(state)

    def stop_at(self, when):
        self.script[when] = lambda: self.announcer.stop(SAT)

    def run(self, **item):
        item.setdefault("volume_start", 0.1)
        item.setdefault("volume_end", 0.6)
        asyncio.run(self.announcer.ring(SAT, item))

    def times(self, service):
        return [t for t, s, _ in self.calls if s == service]

    def volumes(self):
        return [d["volume_level"] for _, s, d in self.calls if s == "volume_set"]


@pytest.mark.parametrize("busy", ["listening", "processing"])
def test_sound_stays_off_while_satellite_is_in_use_then_resumes(monkeypatch, busy):
    ring = _Ring(monkeypatch)
    ring.at(10, "listening")
    if busy == "processing":
        ring.at(12, "processing")
    ring.at(20, "idle")  # no spoken reply: keep ringing
    ring.script[14] = lambda: ring.states.update({PLAYER: _State("idle", volume_level=0.1)})
    ring.stop_at(30)
    ring.run()

    assert ring.times("media_stop")[0] == 10
    assert not [t for t in ring.times("play_media") if 10 < t < 20]
    assert 20 <= min(t for t in ring.times("play_media") if t > 10) <= 20.5


def test_finished_spoken_reply_ends_ring_and_restores_volume(monkeypatch):
    ring = _Ring(monkeypatch)
    ring.at(10, "listening")
    ring.at(12, "processing")
    ring.at(13, "responding")
    ring.at(18, "idle")
    ring.run()

    assert ring.now == 18
    assert not [t for t in ring.times("play_media") if t > 10]
    assert ring.volumes()[-1] == 0.4


def test_reply_is_not_cut_off_by_media_stop(monkeypatch):
    ring = _Ring(monkeypatch)
    ring.at(10, "responding")  # an announcement, with no listening first
    ring.at(18, "idle")
    ring.run()

    assert ring.times("media_stop") == [18]  # only the end-of-ring cleanup
    assert not [t for t in ring.times("play_media") if t > 10]


def test_no_sound_started_while_satellite_already_listening(monkeypatch):
    ring = _Ring(monkeypatch)
    ring.states[SAT] = _State("listening")
    ring.at(10, "idle")
    ring.stop_at(20)
    ring.run()

    assert ring.times("play_media")[0] >= 10


@pytest.mark.parametrize("media", [True, False])
def test_ring_stops_at_max_ring_time(monkeypatch, media):
    ring = _Ring(monkeypatch, media=media)
    ring.run()

    assert const.MAX_RING_SECONDS == 15 * 60
    assert const.MAX_RING_SECONDS <= ring.now <= const.MAX_RING_SECONDS + 1
    if media:
        assert ring.times("media_stop")
        assert ring.volumes()[-1] == 0.4


def test_max_ring_time_applies_even_if_satellite_stays_busy(monkeypatch):
    ring = _Ring(monkeypatch)
    ring.at(10, "listening")
    ring.run()

    assert ring.now <= const.MAX_RING_SECONDS + 1


def test_tts_only_mode_does_not_announce_over_a_listening_satellite(monkeypatch):
    ring = _Ring(monkeypatch, media=False)
    ring.at(5, "listening")
    ring.stop_at(60)
    ring.run()

    assert ring.times("announce") == [0]


def test_kitchen_volume_matches_bedroom():
    kitchen = const.DEVICE_CONFIG[SAT]
    assert (kitchen["volume_start"], kitchen["volume_end"]) == (0.1, 0.6)


def test_kitchen_ramp_never_exceeds_ceiling(monkeypatch):
    ring = _Ring(monkeypatch)
    ring.stop_at(200)
    ring.run(**const.DEVICE_CONFIG[SAT])

    assert ring.volumes()[:-1] == [0.1, 0.3, 0.5, 0.6]


# ---------------------------------------------------------------------------
# Intent handlers
# ---------------------------------------------------------------------------

def _item(item_id, item_type, status, minutes=0):
    return {"id": item_id, "type": item_type, "status": status, "label": item_id,
            "satellite": SAT,
            "scheduled_at": datetime(2026, 1, 1, tzinfo=timezone.utc)
            + timedelta(minutes=minutes)}


class _Coordinator:
    def __init__(self, items):
        self.items = items
        self.stopped, self.cancelled, self.snoozed = [], [], []

    def get_items(self):
        return self.items

    async def stop_all_active(self, item_type=None):
        self.stopped.append(item_type)

    async def cancel_next_scheduled(self, item_type, satellite_id):
        self.cancelled.append(item_type)
        return None

    async def snooze_item(self, item_id, minutes):
        self.snoozed.append((item_id, minutes))


def _handle(monkeypatch, handler, items, slots=None):
    coordinator = _Coordinator(items)
    monkeypatch.setattr(handlers, "_get_coordinator", lambda _h: coordinator)
    monkeypatch.setattr(handlers, "_extract_satellite_id", lambda _i: SAT)
    monkeypatch.setattr(handlers, "_slot", lambda _i, name: (slots or {}).get(name))
    spoken = []
    intent_obj = MagicMock()
    intent_obj.create_response.return_value.async_set_speech = spoken.append
    asyncio.run(handler().async_handle(intent_obj))
    return coordinator, spoken[0]


@pytest.mark.parametrize("handler,kind", [
    (handlers.StopAlarmHandler, "alarm"), (handlers.StopReminderHandler, "reminder")])
def test_stop_with_nothing_ringing_cancels_nothing(monkeypatch, handler, kind):
    coordinator, speech = _handle(monkeypatch, handler, [_item("a", kind, "scheduled")])
    assert speech == f"No {kind} is ringing."
    assert coordinator.cancelled == coordinator.stopped == []


@pytest.mark.parametrize("handler,kind", [
    (handlers.StopAlarmHandler, "alarm"), (handlers.StopReminderHandler, "reminder")])
def test_stop_stops_the_ringing_item(monkeypatch, handler, kind):
    coordinator, _ = _handle(monkeypatch, handler, [_item("a", kind, "active")])
    assert coordinator.stopped == [kind]


def test_cancel_without_label_cancels_next_scheduled(monkeypatch):
    coordinator, _ = _handle(monkeypatch, handlers.CancelReminderHandler,
                             [_item("a", "reminder", "scheduled")])
    assert coordinator.cancelled == ["reminder"]


def test_cancel_while_ringing_stops_that_one_and_keeps_the_next(monkeypatch):
    coordinator, _ = _handle(monkeypatch, handlers.CancelReminderHandler, [
        _item("a", "reminder", "active"), _item("b", "reminder", "scheduled")])
    assert coordinator.stopped == ["reminder"]
    assert coordinator.cancelled == []


@pytest.mark.parametrize("kind", ["alarm", "reminder"])
def test_bare_snooze_snoozes_whatever_is_ringing(monkeypatch, kind):
    coordinator, _ = _handle(monkeypatch, handlers.SnoozeHandler,
                             [_item("a", kind, "active")], {"minutes": "7"})
    assert coordinator.snoozed == [("a", 7)]


def test_bare_snooze_with_nothing_ringing(monkeypatch):
    coordinator, speech = _handle(monkeypatch, handlers.SnoozeHandler, [])
    assert speech == "Nothing is currently ringing."
    assert coordinator.snoozed == []


# ---------------------------------------------------------------------------
# Sentences
# ---------------------------------------------------------------------------

def _templates():
    """Intent name -> sentence templates, read without a YAML library."""
    found, name = {}, None
    for line in _SENTENCES.read_text().splitlines():
        if match := re.match(r"  (HaAlarms\w+):$", line):
            name = match[1]
        elif name and (match := re.match(r'\s+- "(.*)"$', line)):
            found.setdefault(name, []).append(match[1])
    return found


def _matching(sentence):
    """Intents whose templates match the sentence exactly, ignoring free-text slots."""
    result = set()
    for name, templates in _templates().items():
        for template in templates:
            if "{label}" in template:
                continue
            pattern = ""
            for token in re.split(r"(\[[^\]]*\]|\([^)]*\)|\{\w+\}| )", template):
                if not token:
                    continue
                if token == " ":
                    pattern += " "
                elif token[0] == "[":
                    pattern += f"(?:{token[1:-1]})?"
                elif token[0] == "(":
                    pattern += f"(?:{token[1:-1]})"
                elif token[0] == "{":
                    pattern += r"\d+"
                else:
                    pattern += token
            squash = lambda text: " ".join(text.split())
            options = re.compile(pattern.replace(" ", " ?"))
            if options.fullmatch(squash(sentence)):
                result.add(name)
    return result


@pytest.mark.parametrize("sentence,intent_name", [
    ("stop the reminder", "HaAlarmsStopReminder"),
    ("dismiss the reminder", "HaAlarmsStopReminder"),
    ("dismiss reminder", "HaAlarmsStopReminder"),
    ("stop the alarm", "HaAlarmsStopAlarm"),
    ("cancel the reminder", "HaAlarmsCancelReminder"),
    ("cancel the alarm", "HaAlarmsCancelAlarm"),
    ("snooze", "HaAlarmsSnooze"),
    ("snooze for 10 minutes", "HaAlarmsSnooze"),
    ("snooze the alarm", "HaAlarmsSnoozeAlarm"),
    ("snooze the reminder", "HaAlarmsSnoozeReminder"),
])
def test_sentence_maps_to_one_intent(sentence, intent_name):
    assert _matching(sentence) == {intent_name}


def test_bare_stop_is_left_for_music():
    assert _matching("stop") == set()


def test_every_sentence_intent_has_a_handler():
    registered = {
        value for key, value in vars(handlers).items() if key.startswith("INTENT_")}
    assert set(_templates()) <= registered
