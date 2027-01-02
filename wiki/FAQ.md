# FAQ

**"The add-on won't install or won't start on a recent Home Assistant."**
Install it from **this** add-on repository, make sure **Mosquitto** is installed, and remove Home
Assistant's **built-in EnOcean integration** (it grabs the USB stick). See
[[Troubleshooting]].

**"Pairing / 'learn' does nothing for my sensor."**
Sensors don't pair — just list them with an `eep`. Only actuators (relays, dimmers, blinds) are
paired; see [[Eltako Setup]].

**"Is my Eltako FSB14 / FUD14 / FSB61 / FD62 supported?"**
Yes — use `model: eltako/…` (see [[Supported Devices]]).

**"My weather station / window handle isn't in the model list."**
That's expected — non-actuators are added by `eep`, not `model` (a Hoppe handle is `eep: F6-10-00`,
an FWG14MS weather station is `eep: A5-13-01`).

**"Is device X supported?"**
Almost the whole EnOcean range decodes out of the box — including **D2-01-11** (Omnio in-wall
actuators), added as a standard single-channel D2-01 switch. If a specific multi-channel or metering
variant misbehaves, capture a telegram (see [[Configuration (devices.yaml)]]) and open an issue.

**"Do I have to configure my secure / encrypted switch by hand?"**
No — turn on the **LEARN** switch and teach it in. A secure (`SEC_TI`) device is learned automatically
(its key + rolling code) and appended to `devices.yaml`. You can also add one by hand with
`security: true` + `key:` — see [[Configuration (devices.yaml)]]. For a PSK-protected teach-in, set the
`secure_psk` add-on option.

**"Will a secure device stop working after I restart?"**
No — rolling codes are persisted, so a secure device keeps working across restarts (no re-sync needed).

**"Where do I see the transceiver's status (repeater, duty-cycle)?"**
On the **bridge** device: it exposes firmware/chip-id, repeater level, available TX duty-cycle % and a
transmit-failures counter as diagnostic sensors.

**"What's the difference between Chip ID and Base ID — and which one is the `sender`?"**
The **Chip ID** is the stick's fixed, unique factory identity. The **Base ID** is a separate,
(re-)writable range the stick may **transmit** from: its Base ID plus an offset of **0–127** (128
addresses; offset 0 is the Base ID itself, your actuators use **1–127**). A device's `sender` is always **Base ID + offset** — never the Chip ID, never the
actuator's own address, and never the ID a wall switch broadcasts. When you pair an actuator you teach
it that `sender` address to obey. See [[Eltako Setup]].

**"Do I have to pick the `sender` addresses myself?"**
No — from version 1.1.0 you can write `sender: auto` and the add-on picks a free one at the next start, writes it into your
`devices.yaml` and shows it in the log. You still have to teach it into the actuator. See
[[Eltako Setup]].

**"I removed a device. Does `sender: auto` give its address to the next new device?"**
No, on purpose. The removed actuator still obeys its old sender, so re-using it would switch both. New
addresses are always above the highest one ever used; with 127 of them that is rarely a limit. If you
really want an old address back, write it as a fixed `sender` yourself.

**"What happens to the senders when I replace the USB stick?"**
A new stick has a different Base ID, so **all** existing `sender` addresses become invalid — the
add-on (from version 1.1.0) warns about each one at startup (*"outside this transceiver's range"*). Either re-pair the
actuators with senders from the new range, or write the old Base ID to the new stick (possible only a
few times per stick). This is the same with hand-picked and automatic senders.

**"My blind doesn't stop exactly where I want it."**
Set `shut_time` to the measured travel time first. From version 1.2.0 you can also switch on
`precise_position` and set a separate `open_time`. See [[Supported Devices]].

**"Can I control the slat angle of a venetian blind?"**
Yes, from version 1.2.0 for FSB14, FSB61 and FJ62: set `tilt_time` to the seconds the slats need to turn.
See [[Supported Devices]].

**"Can I be warned when a sensor's battery is empty?"**
From version 1.2.0: set `max_silence` (minutes) on the sensor. The entity `silent` then reports a
problem when nothing was received for that long. See [[Configuration (devices.yaml)]].

**"Can I use this without Mosquitto?"**
No — an MQTT broker (Mosquitto or another) is required; it's how the add-on talks to Home Assistant.

**"Some commands are lost when I trigger many blinds/lights at once."**
Leave the **Send interval** option at its default (100 ms) — it spaces radio commands so none are
dropped. See [[Troubleshooting]].
