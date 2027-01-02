"""Opt-in per-device diagnostics: telegram statistics and a warning when a sensor falls silent.

Neither makes an entity unavailable — automations keep the last value; the warning is an entity of
its own. Published at most once a minute (:meth:`DeviceMonitor.tick`), not per telegram: a weather
station alone sends every few seconds.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass

from enocean2mqtt.config import as_bool
from enocean2mqtt.domain.sensor import owner_topic
from enocean2mqtt.homeassistant.device_topics import (
    SILENT_SUBTOPIC,
    SILENT_TOPIC,
    STATS_SUBTOPIC,
    STATS_TOPIC,
)


@dataclass
class _Device:
    stats: bool
    max_silence: float | None  # seconds
    count: int = 0
    first: float = 0.0
    last: float | None = None
    silent: bool | None = None  # None until a telegram or a full silent period decides it
    changed: bool = False

    def payload(self) -> str:
        interval = None
        if self.last is not None and self.count > 1:
            interval = (self.last - self.first) / (self.count - 1)
        return json.dumps(
            {"COUNT": self.count, "INTERVAL": None if interval is None else round(interval, 1)}
        )


class DeviceMonitor:
    """Watches the devices that asked for it; empty (and idle) without the options."""

    def __init__(self, daemon, device_stats):
        self._daemon = daemon
        self._clock = time.monotonic  # injectable for tests
        self._devices: dict[str, _Device] = {}
        for sensor in daemon.sensors:
            if as_bool(sensor.ignore) or as_bool(sensor.virtual):
                continue
            minutes = sensor.get("max_silence")
            if device_stats or minutes is not None:
                self._devices[owner_topic(sensor)] = _Device(
                    device_stats, None if minutes is None else minutes * 60
                )

    def extra_topics(self) -> dict[str, set[str]]:
        """``{device topic: retained topics it uses only because of an option}``."""
        return {
            base: {
                base + sub
                for sub, used in (
                    (STATS_SUBTOPIC, device.stats),
                    (SILENT_SUBTOPIC, device.max_silence is not None),
                )
                if used
            }
            for base, device in self._devices.items()
        }

    def customize(self, sensor, entities):
        """Append the diagnostic entities (topics relative to the device topic)."""
        device = self._devices.get(owner_topic(sensor))
        if device is None:
            return
        if device.stats:
            common = {"state_topic": STATS_TOPIC, "entity_category": "diagnostic"}
            entities.append(
                {
                    "component": "sensor",
                    "name": "telegrams",
                    "config": {
                        **common,
                        "value_template": "{{ value_json.COUNT }}",
                        "state_class": "total_increasing",
                        "icon": "mdi:counter",
                    },
                }
            )
            entities.append(
                {
                    "component": "sensor",
                    "name": "interval",
                    "config": {
                        **common,
                        "value_template": "{{ value_json.INTERVAL }}",
                        "device_class": "duration",
                        "unit_of_measurement": "s",
                        "state_class": "measurement",
                    },
                }
            )
        if device.max_silence is not None:
            entities.append(
                {
                    "component": "binary_sensor",
                    "name": "silent",
                    "config": {
                        "state_topic": SILENT_TOPIC,
                        "device_class": "problem",
                        "entity_category": "diagnostic",
                    },
                }
            )

    def record(self, sensor) -> bool:
        """Count a telegram; True if the silence warning changed (then :meth:`publish_silent`)."""
        device = self._devices.get(owner_topic(sensor))
        if device is None:
            return False
        now = self._clock()
        if device.count == 0:
            device.first = now
        device.count += 1
        device.last = now
        device.changed = True
        if device.max_silence is None or device.silent is False:
            return False
        device.silent = False
        return True

    async def publish_silent(self, sensor):
        base = owner_topic(sensor)
        await self._publish_silent(base, self._devices[base])

    async def tick(self):
        """Once a minute: publish changed statistics, find devices silent for too long."""
        now = self._clock()
        link_up_since = self._daemon.transceiver_up_since
        for base, device in self._devices.items():
            if device.stats and device.changed:
                device.changed = False
                await self._daemon.publish(base + STATS_SUBTOPIC, device.payload(), retain=True)
            # Without the transceiver nothing can arrive: the clock starts over once it is back
            # (and at the start of the add-on), so an outage does not raise a flood of warnings.
            if device.max_silence is None or link_up_since is None:
                continue
            heard = link_up_since if device.last is None else max(device.last, link_up_since)
            if now - heard >= device.max_silence and not device.silent:
                device.silent = True
                await self._publish_silent(base, device)

    async def republish(self):
        """After a (re)connect: states the broker may have missed."""
        for base, device in self._devices.items():
            if device.silent is not None:
                await self._publish_silent(base, device)
            if device.stats and device.count:
                await self._daemon.publish(base + STATS_SUBTOPIC, device.payload(), retain=True)

    async def _publish_silent(self, base, device):
        await self._daemon.publish(
            base + SILENT_SUBTOPIC, "ON" if device.silent else "OFF", retain=True
        )
