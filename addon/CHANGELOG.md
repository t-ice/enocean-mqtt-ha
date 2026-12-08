# Changelog

## 1.1.1 — Eltako "last seen" no longer jumps back after a restart, removed devices are cleaned up

- **Fix:** The *Last seen* and *RSSI* sensors of Eltako `model:` devices (FSB14, FSR14, FUD14 …)
  could jump back in time after a Home Assistant or broker restart — e.g. from 09:01 to 06:43. They
  read the device's per-RORG state topics (`/a5`, `/f6`) through a wildcard; each is retained with
  its own timestamp, and on every resubscribe the broker replays them in no particular order, so
  the older one could win. These sensors now read a single topic, `<device>/_ha/seen`, written from
  every received telegram, stored in the add-on's database and re-published on every connect. On
  the first start after the update it is filled from the newest of the retained state topics, so
  the sensors keep their value instead of reading "unknown" until the device next sends. EEP
  devices (`eep:`) are unchanged.
- **Fix:** Removing a device from `devices.yaml` deleted only its Home Assistant entities; the
  values the add-on kept for it on the MQTT broker (state, cover position, travel time) stayed
  forever, and a later device with the same name started with that stale data. They are now
  cleared too — also for the old name when a device is renamed (the renamed device keeps its
  entities, history and cover position). A name still used by another configured device, or by a
  device set to `ignore`, is never touched. Not covered: channel topics such as
  `enocean2mqtt/Wetter/ID…` (weather stations and other devices that group values by channel),
  whose names the add-on does not keep. Leftovers from earlier versions are not known to the add-on
  either; delete them once by hand (see *Configuration → Removing or renaming a device*).
- **Fix:** If storing a model device's cover position or last-seen time failed (e.g. a full or
  read-only disk), the telegram itself was not published either. It now is; the failure is logged
  and counted in `processing_errors`.
- **Changed:** One new retained topic per model device, `<device>/_ha/seen`, next to the existing
  `_ha/pos` / `_ha/shut_time`. Only relevant if you read the add-on's topics outside Home Assistant.

## 1.1.0 — no more crashes on bad commands or link drops, real `offline` state, `sender: auto`

- **Fix:** The bridge never reported `offline`. The state only existed as the MQTT last will, which
  the broker discards on a clean disconnect — and the add-on disconnects cleanly on every way out
  (stop, update, crash). Home Assistant therefore kept every device available while the add-on was
  not running. The daemon now publishes `offline` itself before it leaves the broker.
- **Fix:** Encrypted devices (secure telegrams) never reached Home Assistant. Teach-in worked, but
  every decrypted telegram failed with `'NoneType' object has no attribute 'isoformat'` because the
  decrypted copy lost its receive time — and each failure re-dialled the transceiver, so telegrams
  from other devices were missed too. Decrypted telegrams now keep their receive time and are
  published normally. (#72)
- **Fix:** Several inputs ended the whole add-on: a JSON command with a non-numeric value, `null`
  or a list; any command arriving while the transceiver was reconnecting (Pi reboot, ser2net
  restart); one device that could not be announced to Home Assistant. Now the bad field, the
  command or the device is skipped with a log line and everything else keeps working. A command
  sent while the stick is offline is dropped on purpose, not queued — a blind moving half a minute
  late is worse. An error while handling one telegram skips that telegram instead of re-dialling
  the transceiver.
- **Fix:** A broker restart no longer disconnects the transceiver. Telegrams during the broker
  pause used to be lost — for Eltako blinds a missed run-time telegram meant a wrong position until
  the next end stop. The stick now stays connected, telegrams keep being decoded, and cover
  positions are published again once the broker is back. After every broker reconnect all topics
  are subscribed again (before, LEARN and per-device system topics were lost after a clean-session
  reconnect).
- **Fix:** A half-open link (the Pi lost power) blocked the add-on forever while it still showed
  `online`. After 2 minutes without a packet the add-on now pings the stick (a local command, no
  radio) and reconnects if it does not answer within 10 s.
- **Fix:** A stray `0x55` byte with a junk length — e.g. right after a ser2net connect — held back
  every telegram until up to 64 KB had arrived. The header CRC is now checked before the length is
  trusted, so the stream resynchronises at once.
- **Fix:** Transceiver answers are matched to commands by order. A radio telegram during the
  handshake, or one lost answer, used to shift every later answer onto the wrong command (e.g. the
  repeater setting read as the duty cycle) until the next reconnect. Every write now books its
  answer, and an answer still missing after 5 s is dropped.
- **Fix:** A Base ID arriving later than 10 s after start left the LEARN switch and the diagnostics
  unpublished for the whole run; devices taught in at runtime got entities but no command
  subscription until the next restart. Both now happen as soon as possible.
- **Fix:** An unhandled error now exits with status 1 instead of 0, so the Supervisor watchdog
  sees a failure rather than a clean stop. The container healthcheck now reads a heartbeat the
  daemon writes from its event loop every 15 s, so a hung daemon turns unhealthy too, not only a
  dead one. **Turn on the add-on's Watchdog switch** to have it restarted in either case.
- **Fix:** `A5-20-04` (radiator valve) showed the room temperature scaled twice (20.0 °C appeared
  as 11.6 °C), and its failure-code sensors (measurement error, battery empty, frost protection,
  blocked valve, end point, no valve) could never turn on. `A5-13-06` (geographic position) showed
  wrong coordinates (38.44° as 30.03°). On `A5-20-04` / `A5-20-06` a kept temperature was
  truncated (21.4 → 21).
- **Fix:** An MQTT password containing ` #` or ` ;` was cut off when the generated config file was
  read. `secure_psk` is now masked in the debug log, like the MQTT password.
- **New:** `sender: auto` in `devices.yaml`. Once the transceiver has reported its Base ID, the
  add-on assigns the next free sender address, writes it back into `devices.yaml` (comments kept)
  and logs it, so you can teach it into the actuator. It is assigned once and never re-used, even
  after a device is removed (a removed actuator still obeys its old sender). Every configured
  `sender` outside Base ID + 0…127 is now warned about at startup.
- **New:** A device whose sender changes (corrected sender, replaced stick) keeps its unique id, so
  its entities, history, cover position and rolling codes stay. Existing ids do not change.
- **New:** Diagnostic sensors `processing_errors`, `commands_dropped` and "Transceiver responses
  missed" on the bridge device (also on `bridge/stats`). Every new log line is listed in
  *Troubleshooting → Connection and robustness messages*.
- **Changed — check if you consume these directly:**
  - `_DATE_` in the state payloads now carries its UTC offset, e.g.
    `2026-11-14T20:41:14.578+01:00` instead of a naive local time. The add-on's own `last_seen`
    sensor is unaffected.
  - `A5-20-04`: `TMPFC` carries the failure code (not a bogus temperature) when `FL = 1`.
    `A5-13-06`: `LAT(LSB)` / `LOT(LSB)` carry the raw byte (not a bogus angle). Both old values
    were wrong.
  - A hand-written `.conf` with a comment after a value (`key = value  # note`) now reads the
    comment as part of the value. The file the add-on generates has none.
- Dependency refresh: `cryptography` 50.0.2 (the AES/CMAC primitives behind secure telegrams) and
  the pinned `uv` builder image 0.13.10 for the add-on build; the rest (`pytest`, `hypothesis`,
  `ruff`, `types-pyyaml`, `github/codeql-action`) are dev/CI tooling with no effect on the shipped
  add-on.

## 1.0.9 — window handles (F6-10-00) report their real position

- **Fix:** Window handles using EEP `F6-10-00` (e.g. Hoppe SecuSignal / FHF) never showed the right
  state in Home Assistant: `state_2p` was always "open" and `state_3p` always `on`, no matter how
  the handle was turned. The bridge decoded the telegrams correctly and published the raw handle
  byte (`WIN` = 240 / 224 / 208), but the discovery templates compared it against `3` and `1` and
  so never matched. Both entities now evaluate the handle position properly: handle down = closed,
  horizontal (either side) = open, up = tilt. (#49)
- **Changed:** `state_3p` now reports `closed` / `tilt` / `open` instead of `off` / `tilt` / `on`,
  the same wording the A5 window contacts use. Since the entity could only ever show `on` before,
  no working automation depends on the old values — but if you built a workaround on them, adjust
  it.

## 1.0.8 — dependency refresh, documentation now searchable

- **Docs:** The user guides (Getting Started, Eltako setup, Supported devices, Troubleshooting) are
  now also published as an indexable website at <https://t-ice.github.io/enocean-mqtt-ha/>. GitHub
  hides wiki pages from search engines, so until now they could only be found from inside the repo.
- Dependency refresh: the pinned `uv` builder image for the add-on build moves to 0.13.6; the rest
  (`ruff` 0.17.3, `mypy` 2.4.1, `pre-commit` 4.7.0, `mkdocs-material` 9.8.0, `types-pyyaml`,
  `github/codeql-action` 4.39.1) are dev/CI tooling with no effect on the shipped add-on. No
  behaviour change and no user action needed.

## 1.0.7 — the container healthcheck actually reports a dead daemon now

- **Fix:** The add-on's healthcheck never worked, and always reported healthy. It ran
  `pgrep -f enocean2mqtt`, which Docker executes as `/bin/sh -c "pgrep -f enocean2mqtt …"` — and
  since `pgrep -f` scans full command lines, the check found its own wrapper shell and exited 0 no
  matter what. A container with the daemon killed, or with no daemon at all, stayed healthy
  indefinitely, so Home Assistant had no way to notice the bridge had died. The pattern is now
  `'[e]nocean2mqtt'`, which the wrapper's own command line does not contain, so only the real
  process counts; a container flips to unhealthy one interval (60 s) after the daemon stops. No
  user action is needed.
- Dependency refresh: `cryptography` 50.0.1 (the AES/CMAC primitives behind secure telegrams) and
  the pinned `uv` builder image 0.12.10 for the add-on build; the rest are dev/CI tooling with no
  effect on the shipped add-on.

## 1.0.6 — move the blind travel-time topic off the state wildcard too

- **Fix:** Same defect as 1.0.5, at the second topic the bridge publishes under a device. A blind's
  configured travel time went to `{device}/shut_time` as a bare retained number (e.g. `25`), one
  level below the device base — so the `+` wildcard delivered it to the cover and to the `rssi` /
  `last_seen` diagnostic sensors, and none of their value templates can parse a plain integer.
  Every add-on connect republishes all travel times, and every Home Assistant reconnect replays the
  retained ones, so each event produced a burst of `Payload is not supported` / `'int object' has no
  attribute '_RSSI_'` / `… no attribute '_RAW_DATA_'` errors — roughly three per configured blind.
  The travel time now goes to `{device}/_ha/shut_time`, which `+` cannot match, and the legacy topic
  is cleared on connect. `json_attributes_topic` follows, so the `shut_time` attribute that
  `set_position_template` reads is unchanged. No user action is needed.
- A regression test now asserts that *every* topic the bridge publishes below a device sits more
  than one level deep, so this class of bug cannot come back at a third topic.

## 1.0.5 — stop the blind position topic from flooding the Home Assistant log

- **Fix:** The dedicated cover position topic introduced in 1.0.4 sat one level below the device
  base (`…/pos`) and was therefore matched by the `+` wildcard that three entities on the same
  device subscribe to: the cover itself (`state_topic: '+'`) and the `rssi` / `last_seen`
  diagnostic sensors. Every position update was delivered to all three, and none of their value
  templates can read `{"POS": n}` — Home Assistant logged `Payload is not supported` for the cover,
  a missing `_RSSI_` for one sensor and an `as_local(None)` crash for the other. On a busy
  installation this produced well over a thousand errors within a few days. The position now goes
  to `…/_ha/pos`: MQTT's `+` matches exactly one level, so the topic is invisible to those
  subscribers. The old `…/pos` topic is cleared (empty retained message) on connect, so the broker
  stops replaying it. No user action is needed and blind positions still survive a restart.

## 1.0.4 — fix Eltako blind position wrong after a Home Assistant restart

- **Fix:** An Eltako blind/shutter (FSB14, FSB61, FSB61NP, FJ62, TF61J) could come back showing the
  wrong position after a Home Assistant restart — e.g. reporting the shaded position (10 %) while
  physically fully open. The cover's `position_topic` was the `+` wildcard, which also matches the
  device's `…/a5` and `…/f6` state topics; each carries its own retained `POS` (from set_position,
  and from the F6 end-position telegrams respectively). After a full open the fresh `POS=100` landed
  on `…/f6` while a stale `POS` from the last set_position stayed retained on `…/a5`; on a restart
  both retained messages replayed and the last one to arrive won the position restore. The absolute
  position is now published to a single dedicated retained `…/pos` topic — on every change and, from
  the store, on connect — and `position_topic` points at it, so the restored value is deterministic.
- **Fix:** `db_upsert_device` rebuilt the device row from scratch on every discovery run (each
  reconnect), wiping runtime state not part of the discovered identity — the persisted cover
  `position` and secure `rlc`/`rlc_snd`. It now merges onto the existing row, so that state survives
  a reconnect.

## 1.0.3 — fix Eltako blind opening fully when re-commanded to its current position

- **Fix:** The server-side `set_position_template` for Eltako blind/shutter actuators (FSB14,
  FSB61, FSB61NP, FJ62, TF61J) derived the movement direction from `step = target − current`. When
  the target equalled the current position (`step == 0`) it emitted an *up* command (`DB1=1`) with a
  drive time of 0 — and a zero drive time makes the actuator run to the endstop, so the blind fully
  opened instead of staying put. Re-commanding a blind to the position it already held (e.g. a
  shading automation firing while the blind was already shaded) drove it fully open. The template
  now emits a stop payload for `step == 0` and clamps the drive time to a minimum of 1 (0.1 s) so a
  tiny step can never round down to a run-to-endstop command.

## 1.0.2 — fix duplicate MQTT discovery for Eltako actuators

- **Fix:** Multi-RORG model devices (Eltako FSB14/FSR14 and their Series-61/TF61 siblings) expand
  into two derived sensors (`…/a5` + `…/f6`) that share one device id. Discovery published each
  config topic twice, producing duplicated "device database" log lines and redundant retained MQTT
  publishes on every startup. Discovery now runs once per device; entities are unchanged.

## 1.0.1

Maintenance release — no functional changes to the add-on.

- **Dependencies:** cryptography 49.0.0, ruamel.yaml 0.19.1.
- **CI / build tooling:** GitHub Actions (docker build-push v7, login/buildx/codeql v4,
  hadolint-action 3.3.0) and the uv builder image (0.11.28); pre-commit hooks refreshed
  (ruff, yamllint, hadolint, shellcheck, pre-commit-hooks v6).
- **Tests / docs:** run.sh guard-test assertions now actually fail on regression (bats SC2314) and
  the .bats file is shellchecked again; documented the VAES ECB block primitive as a CodeQL false
  positive.

## 1.0.0

A Home Assistant add-on that bridges **EnOcean** devices to **MQTT**.

- **Whole EEP range decoded** — RPS `F6`, 1BS `D5`, 4BS `A5` and VLD `D2`, from a code-defined EEP
  engine validated against the official EnOcean certification vectors. Entities auto-appear via
  **MQTT discovery**.
- **First-class Eltako support** — one-line `model: eltako/…` entries for FSR14 relays/lights, FUD14
  dimmers and FSB14 blinds/covers (plus their Series-61/TF61 siblings), including **cover-position
  tracking that survives restarts**.
- **Transmit / control** — Eltako A5-38-08 switch/light + A5-3F-7F covers, D2-05 blinds, D2-01
  relays/dimmers, and F6 rocker emulation with one-click momentary **AI / AO / BI / BO** press buttons.
- **Secure telegrams (AES/VAES)** per *Security of EnOcean Radio Networks v3.02* — decode
  (VAES + AES-CMAC + rolling-code replay protection, 24/32-bit RLC, 3/4-byte CMAC), hands-free
  **teach-in** (`SEC_TI`, incl. the PSK path via the `secure_psk` option), **transmit**, and
  **durable rolling codes** that survive restarts. Configure a device by hand with `security: true` +
  `key:`, or let learn mode provision it.
- **Transceiver connection** — a local USB stick (`device` serial path, e.g. `/dev/ttyUSB0`) **or** a
  remote ser2net endpoint (`tcp` `host:port`, e.g. a Raspberry Pi); TCP wins if both are set. No `socat`/PTY bridge; the
  daemon self-heals transceiver and MQTT drops with exponential-backoff reconnect.
- **Teach-in** via a Home Assistant LEARN button (auto-off timeout for safety): UTE and secure devices
  are auto-provisioned and appended to your `devices.yaml` (comments/formatting preserved).
- **Transceiver diagnostics** — firmware/chip-id, repeater level (with a `repeater` option), available
  TX duty-cycle % and a transmit-failures counter, published as diagnostic sensors.
- **Availability (LWT), RSSI and last-seen** per device; YAML device list with load-time validation.
- **Ships as a prebuilt multi-arch image** (`aarch64`, `amd64`) from GHCR with a signed
  build-provenance attestation, and runs confined by an **AppArmor** profile.
