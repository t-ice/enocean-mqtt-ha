# Troubleshooting

## No feedback from actuators / "Data CRC error"

Home Assistant's **built-in `enocean` integration** opens the same USB transceiver this add-on uses.
Two processes on one serial device cause garbled reads ("Data CRC error!", missing feedback).

Fix — make sure only **one** thing owns the stick:

- **Remove the built-in `enocean` integration** (Settings → Devices & services), or
- Use the **remote ser2net topology**: keep the USB stick on a Raspberry Pi running ser2net and set
  the `tcp` option to `host:3000`. The add-on then never touches the HA host's serial port, so the two
  can't collide. See [[Raspberry Pi Transceiver]].

The daemon itself is resilient to occasional CRC errors — it logs and skips the bad frame, then
resyncs — so a few under heavy RF traffic are harmless; a *continuous* stream means contention.

![CRC-error diagnosis flowchart: for continuous 'Data CRC error' or no actuator feedback — first
check whether HA's built-in 'enocean' integration is installed (if so, remove it, as it fights the
add-on for the USB stick); otherwise check for another add-on/process on the same serial device (stop
it, or move the stick to a Pi + ser2net); otherwise check whether bridge/stats shows telegrams
arriving — if not, verify 'connection' and RF range; occasional errors are harmless as the daemon
resyncs.](https://raw.githubusercontent.com/t-ice/enocean-mqtt-ha/master/docs/img/crc-diagnosis.png)


## Add-on won't start: "Waiting for device base ID" loops / "Serial port exception"

The daemon asks the transceiver for its Base ID at startup; the loop means it never got a valid
reply. Usual causes:

- **Another process holds the port** — see the section above (built-in `enocean` integration, or a
  second add-on). "Serial port exception (multiple access on port)" is the giveaway.
- **Wrong transceiver setting** — check the `device` path (`/dev/ttyUSB0`) or the `tcp` `host:port`.
  See "Which serial device do I use?" below.
- **Transient after a host reboot** — the add-on now self-heals (bounded Base-ID wait + exponential
  backoff reconnect), so it should recover on its own without needing manual stop/start cycles.

The Base-ID parse also accepts transceivers that append a "remaining write cycles" byte — see
[esp3-compliance.md](https://github.com/t-ice/enocean-mqtt-ha/blob/master/docs/esp3-compliance.md).

## Which serial device do I use? / "Serial device '…' not found"

For a **local** stick (no `tcp` set), the add-on lists the serial devices it can see at startup:

```
Available serial devices:
  - /dev/serial/by-id/usb-EnOcean_GmbH_EnOcean_USB_300_DA...-if00-port0
  - /dev/ttyUSB0
```

Copy one of those paths into the **Device** option. Prefer the `/dev/serial/by-id/…` form — it's
stable across reboots and re-plugging, unlike `/dev/ttyUSB0` (whose number can change).

- **"Serial device '…' not found"** at startup means the `Device` value isn't one of the listed paths
  (a typo, or the stick isn't plugged into the Home Assistant host). Fix the path, or plug the stick in.
- **"Available serial devices: none found"** means no EnOcean stick is attached to the HA host — plug
  one in, or if the stick is on a Raspberry Pi, use the `tcp` (ser2net) option instead
  (see [[Raspberry Pi Transceiver]]).
- When `tcp` is set, the add-on uses that and skips the serial list entirely.

## A device doesn't appear, or an entity stays *unknown*

EnOcean is **not** plug-and-play like Zigbee/Z-Wave — there is no automatic discovery of the device
itself. Work through this in order:

1. **Is the telegram arriving at all?** Set `log_level: debug`, restart, and trigger the device. A
   `received:` line with its address means the radio path works. Nothing at all → RF range, the wrong
   transceiver setting, or the device simply isn't transmitting.
   From version 1.2.0 the option `suggest_unknown` lists such senders with possible profiles, see
   [[Configuration (devices.yaml)]].
2. **Is it declared?** An address not in `devices.yaml` (or with the wrong `eep`/`model`) logs
   *"message not interpretable"* / *"unknown sender"* and creates **no** entity. Add it with the right
   profile — see the *How to find your device's EEP* note in [[Supported Devices]].
3. **Teach-in telegrams are not turned into entities.** A brand-new device often first sends only a
   **teach-in** frame, which is filtered — nothing appears until a *data* telegram arrives. For
   self-describing devices (UTE, secure `SEC_TI`) turn on the **LEARN** switch first (see [[Teach In]]);
   plain rockers / contacts you must add by hand.
4. **A new entity reads *unknown* until its first real telegram.** Most EnOcean devices report only *on
   change*, so a freshly added entity has no state until you actually press the button / open the
   window / move the blind. That is expected — not a configuration error.

## Sender problems: an actuator doesn't react / `sender: auto` isn't replaced

The add-on checks the `sender` addresses at startup. Search the **Log** for these messages (the
range check and everything about `sender: auto` need version 1.1.0 or newer):

| Log message | Meaning | What to do |
|---|---|---|
| `Assigned sender 0x… to <name> and saved it to devices.yaml` | A `sender: auto` device got its address. | Teach this address into the actuator ([[Eltako Setup]]). |
| `Sender 0x… of <name> is outside this transceiver's range` | The address isn't Base ID + 0…127 of the connected stick, so the device will most likely not react. | Typo in the `sender`? Or the stick was replaced — see the [[FAQ]]. |
| `Duplicate sender 0x… used by multiple devices` | Two entries share one address; both actuators react to each command. | Give each device its own `sender`. |
| `Cannot assign a sender to <name>: saving it to … failed` | `devices.yaml` couldn't be written (read-only, or no longer valid YAML). The device stays inactive. | Fix the file/permissions and restart, or set a fixed `sender`. |
| `No Base ID yet — devices with 'sender: auto' stay inactive` | The stick didn't answer in time. Assignment happens as soon as it does. | If it never does, see *"Waiting for device base ID"* above. |
| `No free sender left for <name>` | All addresses above the highest one ever used are taken. | Set a fixed `sender` (a free offset you know is unused). |
| `Not sending to <name>: its automatic sender has not been assigned yet` | A command was sent to a `sender: auto` device that has no address yet. | Resolve the cause shown by one of the messages above. |

A device with an unresolved `sender: auto` creates **no entities** until the address is assigned —
that is intentional: the sender is part of the entity's unique id, so announcing it earlier would
leave orphaned entities behind.

Once a device is known, its unique id **stays** — also when its `sender` changes later (a corrected
address, a replaced stick). Home Assistant keeps the entities with their names and history, and
covers keep their position. The same goes for the bridge device (LEARN switch, diagnostics): it
stays registered under the Base ID of the first stick.

The last assignment is also published (retained) on `<prefix>bridge/last_assigned_sender` as
`{"name": "…", "sender": "0x…"}`.

## Connection and robustness messages

The add-on keeps running through bad input and connection drops; these lines tell you what it
skipped. Search the **Log** for:

| Log message | Meaning | What to do |
|---|---|---|
| `Error handling MQTT message on <topic> — message ignored` | A command could not be processed (the log shows why). Only this message was skipped. | Check the automation/template that publishes to `<topic>`. If it looks correct, open an issue with the log lines. |
| `Command for <name> not sent: transceiver offline` | A command arrived while the transceiver was reconnecting (Pi reboot, ser2net restart). It is dropped on purpose, not delayed — a blind moving half a minute late is worse. | Nothing, if it is rare. Often: check the Pi / network. |
| `Error processing telegram … — skipped` | A received telegram could not be decoded (the log shows why). The connection stays up. | Open an issue with the log lines — this points to a decoding bug. |
| `Transceiver not responding … — reconnecting` | No packet for 2 minutes and no answer to a ping: the link was dead (e.g. the Pi lost power). The add-on reconnects by itself. | Check power / network of the Pi if this repeats. |
| `Transceiver rejected a telegram (…)` | The stick refused to transmit (busy, duty-cycle limit). | Rare on its own; many of them mean too much traffic at once. |
| `Transceiver reported no Base ID yet` | The stick didn't answer within 10 s of the broker connect. The LEARN switch and the diagnostics are added as soon as it does; the add-on asks again every 30 s. | If it never does, see *"Waiting for device base ID"* above. |
| `Telegram not published: MQTT connection lost` | The broker went away while a telegram was being published. The add-on reconnects to the broker; the link to the stick stays up. | Nothing, if it only shows around a broker restart. |
| `Discovery for <name> failed — the device is skipped` | This one device could not be announced to Home Assistant (the log shows why). All other devices work. | Open an issue with the log lines. |
| `MQTT connection error (…); reconnecting in …s` with growing pauses | The broker keeps closing the connection right after it is made. | Wrong password? A second copy of the add-on (same client id) connected to the same broker? |
| `Cannot write heartbeat file … — the container healthcheck will report unhealthy` | The add-on proves it is alive by touching a file every 15 s; it could not. The bridge itself keeps working, but the add-on shows as unhealthy and, with the **Watchdog** switch on, gets restarted. Logged once; `Heartbeat file … is writable again` when it recovers. | Open an issue with the log lines (the reason is in the message). |

These messages come from the optional features (version 1.2.0), see [[Configuration (devices.yaml)]]:

| Log message | Meaning | What to do |
|---|---|---|
| `Configuration check: <name>: …` | `config_check` found an entry that cannot work as intended; the text says why. | Correct the entry in `devices.yaml`. |
| `The position of <cover> is not known yet, assuming it is closed` | A target between 1 and 99 was set before the cover reported an end position. | Drive it fully open or closed once. |
| `The slat angle of <cover> is not known yet` | A partial angle was requested, but the angle is unknown. | Open or close the slats fully first. |
| `Ignoring the retained command on <topic>` | A position or tilt command was published with the *retain* flag. It would move the cover again after every reconnect, so it is not executed. | Publish commands without *retain* and clear the topic. |
| `Unknown device 0x…: possible profiles (a guess): …` | `suggest_unknown` received a sender that is not in `devices.yaml`. | If it is yours, add it. If it is a neighbour's, ignore it. |

The counters `processing_errors` and `commands_dropped` on `bridge/stats` (and as diagnostic
sensors on the bridge device) show how often the first two happened since the last start;
`responses_missed` counts writes the stick never acknowledged.

While the **broker** is away the add-on stays connected to the stick: telegrams are still decoded
(cover positions stay correct and are published again after the reconnect), but they are not
published late — a button press replayed half a minute later would trigger automations out of time.

## Some commands are ignored when triggering many devices at once

Firing e.g. `cover.close_cover` at many covers in one automation can drop telegrams: an EnOcean ERP1
telegram is sent as up to 3 subtelegrams over a ~40 ms TX window and receivers collect them over a
100 ms RX maturity time, so back-to-back writes overrun the transceiver.

The add-on paces transmitted telegrams by `send_interval_ms` (default **100 ms**), which fixes this
out of the box. If your setup is reliable and you want snappier bursts, lower it (e.g. `50`); `0`
disables pacing entirely.

## Wrong or inverted values (temperature, set point, on/off swapped)

A decoded value that's consistently off usually means the **wrong EEP type** is configured. Within a
family the field layout differs by type — e.g. `A5-10-03` vs `A5-10-06` invert the temperature scale,
and several `A5-10-xx` types differ only in which fields they carry. Double-check the device's exact
EEP (datasheet / label), then set the matching `eep:`. If it still looks wrong, capture a telegram
(procedure in [[Supported Devices]]) and open an issue with the raw bytes.

## A cover stops a few percent off, or creeps with every command

By default the position is kept in whole percent, so small rounding errors add up until the cover reaches
an end position. From version 1.2.0 `precise_position` avoids that; `open_time` helps if the cover opens
and closes at different speeds. See *Exact position, separate times and slat angle* in
[[Supported Devices]].

## The entity `silent` reports a problem

The device has not sent for longer than its `max_silence`. Check battery and range. If it clears by
itself again and again, the value is too short: use several times the usual interval, which
`device_stats` shows. Time without a connection to the transceiver does not count.

## Diagnostics

- `enocean2mqtt/bridge/state` — retained `online` / `offline` availability. It turns `offline`
  whenever the add-on is not running: stopped, updating, restarting or crashed.
- `enocean2mqtt/bridge/stats` — retained JSON: uptime, telegrams/min, unknown-sender count, reconnect
  counts, skipped messages (`processing_errors`), commands dropped while the transceiver was offline
  (`commands_dropped`), writes the stick never acknowledged (`responses_missed`), and the transceiver's `base_id` + firmware version (handy to confirm the
  stick is talking).
- `enocean2mqtt/<device>/_ha/seen` — retained `{"_DATE_": …, "_RSSI_": …}` of the last telegram
  received from a `model:` device (Eltako); its *Last seen* and *RSSI* sensors read this topic. If a
  model device shows "unknown" there right after updating to 1.1.1, it has never sent since — switch
  it once.
- With `device_stats`, `max_silence`, `config_check` or `suggest_unknown` (version 1.2.0) there are more
  diagnostic entities; all topics are listed in the add-on's *Documentation* tab.
- `log_level: debug` logs every raw telegram (see the capture procedure in
  [[Supported Devices]]).
