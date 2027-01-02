"""The opt-in cover features, wired to MQTT, store and transceiver (see ``cover_motion``)."""

from __future__ import annotations

import json
import logging
import math

from enocean2mqtt.domain.sensor import device_base_name
from enocean2mqtt.homeassistant import cover_motion as motion
from enocean2mqtt.homeassistant.device_topics import (
    POSITION_SET_SUBTOPIC,
    POSITION_SET_TOPIC,
    RUN_SUBTOPIC,
    RUN_TOPIC,
    TILT_SET_SUBTOPIC,
    TILT_SET_TOPIC,
    TILT_SUBTOPIC,
    TILT_TOPIC,
)

logger = logging.getLogger("enocean2mqtt.homeassistant.cover_control")


class CoverControl:
    """Holds every cover that uses at least one of the options; empty for an unchanged setup."""

    def __init__(self, daemon, store, conf, models):
        self._daemon = daemon
        self._store = store
        self._covers = {}  # device topic -> (its A5 sensor, CoverOptions)
        self._last_run = {}  # device topic -> payload, re-published after a broker reconnect
        for sensor in daemon.sensors:
            if sensor.model not in models or sensor.rorg != 0xA5:
                continue
            base = device_base_name(sensor.name)
            options, warning = motion.resolve_options(
                sensor,
                precise_default=conf.precise_position,
                run_time_default=conf.run_time_sensor,
            )
            if warning:
                logger.warning("%s: %s", base, warning)
            if options.precise or options.run_time_sensor:
                self._covers[base] = (sensor, options)

    def options(self, sensor) -> motion.CoverOptions:
        entry = self._covers.get(device_base_name(sensor.name))
        return entry[1] if entry else motion.CoverOptions()

    def extra_topics(self) -> dict[str, set[str]]:
        """``{device topic: retained topics it uses only because of an option}``."""
        topics = {}
        for base, (_, options) in self._covers.items():
            topics[base] = {
                base + sub
                for sub, used in (
                    (TILT_SUBTOPIC, options.tilt_time),
                    (RUN_SUBTOPIC, options.run_time_sensor),
                )
                if used
            }
        return topics

    # --- discovery ------------------------------------------------------------------------------
    def customize(self, sensor, entities):
        """Adapt a cover's entity list (topics still relative to the device topic)."""
        options = self.options(sensor)
        if options.precise:
            for entity in entities:
                if entity["component"] == "cover":
                    config = entity["config"]
                    config["set_position_topic"] = POSITION_SET_TOPIC
                    config.pop("set_position_template", None)
                    if options.tilt_time:
                        config["tilt_command_topic"] = TILT_SET_TOPIC
                        config["tilt_status_topic"] = TILT_TOPIC
        if options.run_time_sensor:
            entities.append(
                {
                    "component": "sensor",
                    "name": "run_time",
                    "config": {
                        "state_topic": RUN_TOPIC,
                        "value_template": "{{ value_json.TIME }}",
                        "json_attributes_topic": RUN_TOPIC,
                        "json_attributes_template": (
                            "{{ {'direction': value_json.DIR} | tojson }}"
                        ),
                        "device_class": "duration",
                        "unit_of_measurement": "s",
                        "state_class": "measurement",
                        "entity_category": "diagnostic",
                    },
                }
            )

    # --- MQTT -----------------------------------------------------------------------------------
    async def subscribe(self):
        """Listen for commands (once; the daemon repeats subscriptions after a reconnect)."""
        for base, (_, options) in self._covers.items():
            if options.precise:
                await self._daemon.subscribe(base + POSITION_SET_SUBTOPIC)
            if options.tilt_time:
                await self._daemon.subscribe(base + TILT_SET_SUBTOPIC)

    async def republish(self):
        """After a (re)connect: what the broker may have missed or lost."""
        for base, (sensor, options) in self._covers.items():
            if options.tilt_time:
                await self._publish_tilt(base, self._state(sensor.address).tilt)
            if base in self._last_run:
                await self._daemon.publish(base + RUN_SUBTOPIC, self._last_run[base], retain=True)

    async def handle(self, topic, payload, retain) -> bool:
        """Claim and execute a position/tilt command; False if *topic* is none."""
        for suffix, execute in (
            (POSITION_SET_SUBTOPIC, self._set_position),
            (TILT_SET_SUBTOPIC, self._set_tilt),
        ):
            base = topic.removesuffix(suffix)
            if base == topic or base not in self._covers:
                continue
            if retain:
                # Replayed on every (re)connect: executing it would move the cover out of the blue.
                logger.warning("Ignoring the retained command on %s", topic)
            elif payload:
                await execute(base, payload)
            return True
        return False

    async def _set_position(self, base, payload):
        sensor, options = self._covers[base]
        target = _percent(payload)
        if not options.precise:
            return
        if target is None:
            logger.warning("Ignoring position %r for %s: expected 0..100", payload, base)
            return
        state = self._state(sensor.address)
        if state.position is None and 0 < target < 100:
            logger.warning(
                "The position of %s is not known yet, assuming it is closed — drive it fully open "
                "or closed once",
                base,
            )
        await self._send(sensor, motion.plan_position(state, target, options))

    async def _set_tilt(self, base, payload):
        sensor, options = self._covers[base]
        if not options.tilt_time:
            return
        if payload.strip().upper() == b"STOP":  # Home Assistant's "stop tilt"
            await self._send(sensor, motion.STOP)
            return
        target = _percent(payload)
        if target is None:
            logger.warning("Ignoring tilt %r for %s: expected 0..100", payload, base)
            return
        state = self._state(sensor.address)
        move = motion.plan_tilt(state, target, options)
        if move is not None:
            await self._send(sensor, move)
        elif state.tilt is None:
            logger.warning(
                "The slat angle of %s is not known yet — open or close the slats fully first", base
            )

    async def _send(self, sensor, move):
        await self._daemon.command(sensor.name + "/req", move.fields())

    # --- telegrams ------------------------------------------------------------------------------
    def on_telegram(self, sensor, mqtt_json):
        """Update the exact state from a telegram. Returns the whole percent to publish, or None.

        Publishes nothing (see :meth:`publish_state`): a broker that is just going away must not
        keep a movement from being stored.
        """
        base = device_base_name(sensor.name)
        options = self.options(sensor)
        raw = mqtt_json.get("_RAW_DATA_")
        if options.run_time_sensor and (run := motion.parse_run(raw, mqtt_json)) is not None:
            direction = "up" if run.direction == motion.UP else "down"
            self._last_run[base] = json.dumps({"TIME": run.seconds, "DIR": direction})
        if not options.precise:
            return None
        state = motion.after_telegram(self._state(sensor.address), raw, mqtt_json, options)
        if state is None or state.position is None:
            return None
        position = motion.shown(state.position)
        self._store.set_cover_state(sensor.address, position, state.position, state.tilt)
        return position

    async def publish_state(self, sensor, mqtt_json):
        """Publish what :meth:`on_telegram` took from a telegram besides the position."""
        base = device_base_name(sensor.name)
        options = self.options(sensor)
        raw = mqtt_json.get("_RAW_DATA_")
        if options.run_time_sensor and motion.parse_run(raw, mqtt_json) is not None:
            await self._daemon.publish(base + RUN_SUBTOPIC, self._last_run[base], retain=True)
        if options.tilt_time:
            await self._publish_tilt(base, self._state(sensor.address).tilt)

    def _state(self, address) -> motion.CoverState:
        """The stored state; the exact values only count if they match the whole percent.

        Another version (or a run with the option off) updates only the latter — then it is newer.
        """
        position, exact, tilt = self._store.get_cover_state(address)
        if position is None:
            return motion.CoverState()
        if exact is None or motion.shown(exact) != position:
            return motion.CoverState(float(position))
        return motion.CoverState(exact, tilt)

    async def _publish_tilt(self, base, tilt):
        if tilt is not None:
            await self._daemon.publish(base + TILT_SUBTOPIC, motion.shown(tilt), retain=True)


def _percent(payload) -> float | None:
    try:
        value = float(payload)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) and 0 <= value <= 100 else None
