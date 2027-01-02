"""Bridge-owned topics below a device base: the ``last_seen``/``rssi`` source and the cleanup list.

Pure helpers (no MQTT, no DB) so they can be unit-tested on their own.
"""

from __future__ import annotations

import datetime

from enocean2mqtt.homeassistant.cover import (
    LEGACY_POSITION_SUBTOPIC,
    LEGACY_SHUT_TIME_SUBTOPIC,
    POSITION_SUBTOPIC,
    SHUT_TIME_SUBTOPIC,
)
from enocean2mqtt.protocol.constants import RORG

#: Sub-topic (below a *model* device's base) carrying ``{"_DATE_": …, "_RSSI_": …}`` of the last
#: received telegram, retained. The ``rssi`` and ``last_seen`` sensors of model devices read only
#: this topic. They used to subscribe to ``<device>/+``, which matches every per-RORG state topic
#: (``/a5``, ``/f6``) — each retained with its own ``_DATE_`` — so on every resubscribe (HA or
#: broker restart) the broker replayed both and whichever arrived last won: ``last_seen`` jumped
#: back in time. Two levels deep for the same reason as ``_ha/pos``: ``+`` must not match it.
SEEN_TOPIC = "_ha/seen"
SEEN_SUBTOPIC = "/" + SEEN_TOPIC

# Topics of the opt-in features (not used unless the matching option is on). ``…/set`` are commands.
POSITION_SET_TOPIC = "_ha/pos/set"
POSITION_SET_SUBTOPIC = "/" + POSITION_SET_TOPIC
TILT_TOPIC = "_ha/tilt"
TILT_SUBTOPIC = "/" + TILT_TOPIC
TILT_SET_TOPIC = "_ha/tilt/set"
TILT_SET_SUBTOPIC = "/" + TILT_SET_TOPIC
RUN_TOPIC = "_ha/run"
RUN_SUBTOPIC = "/" + RUN_TOPIC
STATS_TOPIC = "_ha/stats"
STATS_SUBTOPIC = "/" + STATS_TOPIC
SILENT_TOPIC = "_ha/silent"
SILENT_SUBTOPIC = "/" + SILENT_TOPIC


def parse_date(value):
    """Parse a ``_DATE_`` value into an aware datetime (None if it isn't one).

    1.1.0+ publishes ``_DATE_`` with its UTC offset; older versions published naive local time,
    which is read as local time here (what it meant).
    """
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.astimezone()


def is_newer(candidate, current):
    """True if the ``_DATE_`` string *candidate* is later than *current* (or *current* is unset)."""
    new = parse_date(candidate)
    if new is None:
        return False
    old = parse_date(current)
    return old is None or new > old


def retained_device_topics(base):
    """Every retained topic the bridge may have written for the device at topic *base*.

    Used to clear them when the device is removed from the configuration or renamed. MQTT has no
    wildcard delete, so the list names each topic: the base itself (EEP devices publish their state
    there), one state topic per RORG (model devices publish ``<base>/<rorg>``), the bridge topics
    under ``_ha/`` and their single-level predecessors. Clearing a topic that holds nothing is a
    no-op on the broker. Channel-grouped topics (``<base>/ID2`` …) are not covered: their names
    depend on telegram content and are not recorded.
    """
    rorg_topics = sorted({f"{base}/{int(rorg):02x}" for rorg in RORG if rorg != RORG.UNDEFINED})
    bridge_topics = [
        base + suffix
        for suffix in (
            POSITION_SUBTOPIC,
            SHUT_TIME_SUBTOPIC,
            SEEN_SUBTOPIC,
            TILT_SUBTOPIC,
            RUN_SUBTOPIC,
            STATS_SUBTOPIC,
            SILENT_SUBTOPIC,
            LEGACY_POSITION_SUBTOPIC,
            LEGACY_SHUT_TIME_SUBTOPIC,
        )
    ]
    return [base, *rorg_topics, *bridge_topics]
