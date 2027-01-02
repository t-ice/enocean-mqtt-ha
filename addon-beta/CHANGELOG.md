# Changelog (Beta)

Changes of the stable add-on are listed in its own changelog.

## 1.2.0-beta.1 — exact cover position, slat angle, diagnostics (all optional)

Everything new is **off by default**; without new options the add-on behaves like 1.1.1. Read the
*Documentation* tab before you switch: stop the stable add-on first, and drive every cover to an end
position once.

- **New:** `precise_position` keeps the position of Eltako covers (FSB14, FSB61, FJ62) exactly. Until now
  it was cut to whole percent after every run, so a cover could stop a few percent off after several
  runs, and repeating the same target moved it a little each time. This error remains while the option
  is off.
- **New:** `open_time` per cover, for covers that open and close at different speeds. `shut_time` and
  `open_time` accept decimals with the exact position.
- **New:** `tilt_time` per cover adds slat control (tilt) in Home Assistant.
- **New:** `run_time_sensor` adds a sensor with duration and direction of a cover's last run, which makes
  measuring the travel times easy.
- **New:** `config_check` reports device list entries that cannot work as intended.
- **New:** `device_stats` adds the number of telegrams and their average interval to every device.
- **New:** `max_silence` per device reports a problem when a sensor has been silent for too long.
- **New:** `suggest_unknown` lists unknown senders with possible EEP profiles.
- **Changed:** Updated dependencies (paho-mqtt 2.2.0, cryptography 51.0.1, PyYAML 6.0.5).
