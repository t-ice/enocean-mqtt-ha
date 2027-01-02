"""A fixed session with the add-on, recorded as plain data.

Runs against any version since 1.1.1: it only uses the bridge's public construction, the MQTT client
seam and the transport seam. ``baseline_1_1_1.json`` is its output on the tag ``v1.1.1``. To record
it again, copy this file into a checkout of that tag and run
``python -m tests.regression.scenario <out.json>`` there.
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path
from unittest import mock

P = "enocean2mqtt/"
CONF = {
    "mqtt_host": "x",
    "mqtt_port": "1883",
    "mqtt_prefix": P,
    "mqtt_discovery_prefix": "homeassistant/",
    "enocean_port": "socket://127.0.0.1:3000",
}
DEVICES_YAML = """
devices:
  - {name: Blind, address: 0xFF000001, model: eltako/FSB14, sender: 0xFF800001, shut_time: 64}
  - {name: Shutter, address: 0xFF000002, model: eltako/FJ62, sender: 0xFF800002, shut_time: 12}
  - {name: NoTime, address: 0xFF000003, model: eltako/FSB61, sender: 0xFF800003}
  - {name: Other, address: 0xFF000004, model: eltako/TF61J, sender: 0xFF800004, shut_time: 20}
  - {name: Lamp, address: 0xFF000005, model: eltako/FSR14, sender: 0xFF800005}
  - {name: Dimmer, address: 0xFF000006, model: eltako/FUD14, sender: 0xFF800006}
  - {name: Room, address: 0x01000001, eep: A5-10-06}
  - {name: Weather, address: 0x01000002, eep: A5-13-01}
  - {name: Rocker, address: 0x01000003, eep: F6-02-01}
  - {name: Muted, address: 0x01000004, ignore: 1}
"""


def telegram(rorg, payload, sender, status=0):
    from enocean2mqtt.protocol.constants import PACKET
    from enocean2mqtt.protocol.packet import RadioPacket

    data = [rorg, *payload, *sender.to_bytes(4, "big"), status]
    return RadioPacket(PACKET.RADIO_ERP1, data=data, optional=[1, 255, 255, 255, 255, 60, 0])


TELEGRAMS = [
    (0xF6, [0x50], 0xFF000001, 0x30),
    (0xF6, [0x01], 0xFF000001, 0x30),
    (0xA5, [0x02, 0x06, 0x01, 0x0A], 0xFF000001, 0),  # 51.8 s up
    (0xA5, [0x00, 0x64, 0x02, 0x0A], 0xFF000001, 0),  # 10.0 s down
    (0xF6, [0x70], 0xFF000002, 0x30),
    (0xA5, [0x00, 0x1F, 0x02, 0x0A], 0xFF000002, 0),
    (0xA5, [0x00, 0x64, 0x01, 0x0A], 0xFF000003, 0),
    (0xA5, [0x00, 0x64, 0x01, 0x0A], 0xFF000004, 0),
    (0xF6, [0x70], 0xFF000005, 0x30),
    (0xA5, [0x02, 0x64, 0x00, 0x09], 0xFF000006, 0),
    (0xA5, [0x00, 0x80, 0x80, 0x09], 0x01000001, 0),
    (0xA5, [0x10, 0x20, 0x30, 0x18], 0x01000002, 0),
    (0xF6, [0x30], 0x01000003, 0x30),
    (0xF6, [0x30], 0x01000004, 0x30),
    (0xF6, [0x30], 0x0BADCAFE, 0x30),  # unknown sender
]
COMMANDS = [
    ("Blind/a5/req", '{"DB3":"0","DB2":"0","DB1":"1","DB0":"8","send":"clear"}'),
    ("Blind/a5/req", '{"DB3":"2","DB2":"6","DB1":"2","DB0":"10","send":"clear"}'),
    ("Shutter/a5/req", '{"DB3":"0","DB2":"0","DB1":"0","DB0":"8","send":"clear"}'),
    ("Lamp/a5/req", '{"raw_data":"01:00:00:09","send":"clear+raw_data"}'),
    ("Blind/a5/req", '{"raw_data":"FF:F8:0D:80","send":"clear+learn+raw_data"}'),
]


async def record(config=None, devices=DEVICES_YAML, workdir=None):
    """Run the session; return everything published, subscribed and sent, in order."""
    from enocean2mqtt.devices import load_devices_yaml
    from enocean2mqtt.homeassistant.ha_bridge import HomeAssistantBridge

    workdir = Path(workdir or tempfile.mkdtemp())
    (workdir / "devices.yaml").write_text(devices)
    conf = {**CONF, "db_file": str(workdir / "db.json"), **(config or {})}
    bridge = HomeAssistantBridge(conf, load_devices_yaml(str(workdir / "devices.yaml"), P))
    log = []

    async def publish(topic, payload=None, **kwargs):
        log.append(["pub", topic, _normal(payload), bool(kwargs.get("retain"))])

    async def subscribe(topic, **_):
        log.append(["sub", topic])

    async def unsubscribe(topic, **_):
        log.append(["unsub", topic])

    async def send(packet):
        log.append(["tx", packet.build() if isinstance(packet, bytes) else list(packet.data)])

    client = mock.Mock(publish=publish, subscribe=subscribe, unsubscribe=unsubscribe)
    daemon = bridge._daemon
    daemon._client = client
    daemon._transport.send = send
    daemon.enocean_sender = [0xFF, 0x80, 0x00, 0x00]
    daemon.base_id_ready.set()
    daemon._shutdown.set()  # _stats_task publishes exactly one snapshot per call below

    async def stats():
        daemon._shutdown.clear()
        task = asyncio.create_task(daemon._stats_task())
        for _ in range(20):
            await asyncio.sleep(0)
        task.cancel()
        await asyncio.wait({task})

    await daemon._on_broker_connected()
    await stats()
    for rorg, payload, sender, status in TELEGRAMS:
        await daemon._process_transceiver_packet(telegram(rorg, payload, sender, status))
    for topic, payload in COMMANDS:
        await daemon._handle_mqtt(P + topic, payload.encode())
    await daemon._on_broker_connected()  # broker reconnect
    await stats()
    if bridge._seen_migration_task:
        bridge._seen_migration_task.cancel()
    return log


def _normal(payload):
    """Drop what differs between two runs of the same version (clock, package version)."""
    try:
        data = json.loads(payload)
    except (TypeError, ValueError):
        return payload
    if isinstance(data, dict):
        for key in ("_DATE_", "uptime_s", "telegrams_per_min"):
            if key in data:
                data[key] = "*"
        if "origin" in data:
            data["origin"]["sw_version"] = "*"
    return data


if __name__ == "__main__":
    Path(sys.argv[1]).write_text(
        "[\n" + ",\n".join(json.dumps(e) for e in asyncio.run(record())) + "\n]\n"
    )
