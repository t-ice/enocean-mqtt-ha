# EnOcean MQTT for Home Assistant (Beta)

Test versions of the **EnOcean MQTT for Home Assistant** add-on. Expect bugs; use the stable add-on if
you just want things to work. Options, `devices.yaml` and MQTT topics are described in the
[documentation](https://t-ice.github.io/enocean-mqtt-ha/); what is new is in the *Changelog*.

The new options are described in the documentation of the beta:
[optional features](https://github.com/t-ice/enocean-mqtt-ha/blob/release/1.2.0/wiki/Configuration-(devices.yaml).md#optional-features) and
[exact position, separate times and slat angle](https://github.com/t-ice/enocean-mqtt-ha/blob/release/1.2.0/wiki/Supported-Devices.md#exact-position-separate-times-and-slat-angle-optional).

> **Never run the stable and the beta add-on at the same time.** They use the same transceiver, the
> same MQTT client and the same topics, and would keep disconnecting each other.

## What is shared, what is not

| | |
|---|---|
| `devices.yaml`, log file (under `/config`) | shared — both add-ons use the same files by default |
| Entities in Home Assistant | shared — the beta publishes the same topics |
| Add-on options | separate — copy them once |
| Internal database (cover positions, last seen, learned secure rolling codes, automatic senders) | separate — the beta starts empty |

**Do not use the beta with secure (encrypted) devices or with `sender: auto`**: their rolling codes and
assigned senders are in the stable add-on's database and are not carried over. The same applies if you
replaced your transceiver in the past: entities could then be created a second time.

## Switching to the beta

1. Create a Home Assistant backup that includes the stable add-on, and copy your `devices.yaml`.
2. Stop the stable add-on and turn off its **Start on boot** and **Watchdog** switches. Do not
   uninstall it.
3. Copy the options (*Configuration* → ⋮ → *Edit in YAML*) to the beta add-on.
4. Start the beta add-on. Turn on its **Start on boot** and **Watchdog** switches; start on boot is off
   by default so that the two add-ons never start together by accident.
5. Drive every cover fully open or closed once, before any automation uses an intermediate position:
   the beta does not know the current positions yet.

## Going back

1. Switch the optional features off while the beta is still in use: in its options, and by removing
   `open_time`, `tilt_time`, `precise_position`, `run_time_sensor` and `max_silence` from
   `devices.yaml`. Change any decimal `shut_time` back to a whole number: the stable add-on may not
   start with one.
2. Restart the beta once. It now removes the additional entities; the stable add-on does not know
   them, so they would otherwise stay in Home Assistant with their last value.
3. Stop the beta add-on and turn off its **Start on boot** and **Watchdog** switches.
4. Start the stable add-on and turn its switches on again.
5. Drive every cover fully open or closed once: the stable add-on still has the positions from before
   the switch.

Found a problem? Please [open an issue](https://github.com/t-ice/enocean-mqtt-ha/issues/new/choose) and
mention the beta version.
