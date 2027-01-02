# Configuration (devices.yaml)

Two things to configure: the **add-on options** (in the HA UI) and your **device list**
(`devices.yaml`).

## Add-on options

Set these on the add-on's **Configuration** tab:

| Option | Required | What it does |
|---|---|---|
| `device` | one of two | Local USB stick's serial path (e.g. `/dev/ttyUSB0`). The startup log lists the available serial devices. Leave empty when using `tcp`. |
| `tcp` | one of two | Remote ser2net as `host:port` (e.g. `192.168.1.50:3000`). If both set, TCP wins. |
| `device_file` | yes | Path to your device list. Default `/config/enocean2mqtt/devices.yaml`. |
| `send_interval_ms` | no | Min ms between transmitted telegrams so command bursts aren't dropped. Default `100`; `0` disables. |
| `repeater` | no | Transceiver repeater: `off` (default), or level `1`/`2` for extra range. |
| `secure_psk` | no | Pre-shared key (32 hex) for decrypting a device's **PSK-protected** secure teach-in. |
| `log_level` | no | `error`, `warning`, `info` (default) or `debug`. `debug` also logs every raw telegram (handy for finding addresses). |
| `log_file` | no | Daemon log path. |
| `mqtt_host` / `mqtt_port` / `mqtt_user` / `mqtt_pwd` | no | Explicit broker; leave **blank** to auto-use the Supervisor `mqtt` service. |
| `mqtt_ssl` / `mqtt_ssl_ca_certs` / `mqtt_ssl_certfile` / `mqtt_ssl_keyfile` / `mqtt_ssl_insecure` | no | TLS to the broker: set `mqtt_ssl` true and give the CA (and client cert/key for mutual TLS) as paths under `/ssl` or `/config`. `mqtt_ssl_insecure` skips verification (testing only). |

### Optional features

Available from version 1.2.0. All of them are **off** unless you switch them on; without them the
add-on behaves as before. Switching one off again removes its entities.

| Option | What it does |
|---|---|
| `precise_position` | Keeps the position of Eltako covers exactly instead of in whole percent, see [[Supported Devices]]. Can be overridden per device. |
| `run_time_sensor` | Adds a `run_time` sensor to each Eltako cover: seconds and direction of the last run. Can be overridden per device. |
| `config_check` | Checks the device list at startup, logs entries that cannot work as intended (e.g. a cover without `shut_time`) and shows their number as the sensor *Configuration warnings*. |
| `device_stats` | Adds two sensors to every device: `telegrams` (received since the add-on started) and `interval` (average seconds between them). Updated at most once a minute. |
| `suggest_unknown` | Adds the sensor *Unknown devices*. Its attributes list up to 50 senders that are not in your device list, each with possible EEP profiles and a `devices.yaml` template. Only a teach-in telegram names the profile for certain (`certain: true`); everything else is a guess. Nothing is added automatically. |

> **Device not decoded or mapped?** [Open a device support request](https://github.com/t-ice/enocean-mqtt-ha/issues/new/choose)
> so it's added to the shipped catalog and everyone benefits.

## devices.yaml

Lives at `/config/enocean2mqtt/devices.yaml`. Edit it with the **File editor** add-on or a Samba
share, then restart the add-on. One entry per device:

| Key | Means | When |
|---|---|---|
| `name` | A label you choose — **no spaces** (use `_` / `-` / `/`). | Always |
| `address` | The device's own EnOcean ID, e.g. `0x059ED79A`. | Always |
| `eep` | An EnOcean profile like `A5-13-01`. For sensors, handles, weather, contacts… | Sensors |
| `model` | An Eltako model like `eltako/fsb14`. | Eltako actuators |
| `sender` | Your stick's Base ID **+ a unique offset** (1–127) per device — or `auto` (from version 1.1.0) to let the add-on pick a free one once and write it back into this file (see [[Eltako Setup]]). | With `model` |
| `shut_time` | Seconds for a full open→close. | Covers/blinds |
| `open_time` | Seconds for a full close→open, if it differs from `shut_time`. Switches on `precise_position` for this cover. | Optional, Eltako covers (1.2.0) |
| `tilt_time` | Seconds the slats need to turn completely (0.1–10). Adds tilt control and switches on `precise_position` for this cover. | Optional, Eltako blinds (1.2.0) |
| `precise_position` / `run_time_sensor` | `true` / `false` to override the add-on option for this cover. | Optional, Eltako covers (1.2.0) |
| `max_silence` | Minutes without a telegram after which the entity `silent` reports a problem. For sensors that send regularly — use several times their usual interval. The other entities stay available. | Optional, sensors (1.2.0) |
| `security` | `true` to decode this device's **secure** (AES/VAES) telegrams. Requires `key`. | Secure devices |
| `key` | The device's 16-byte AES key as **32 hex chars**. | With `security` |
| `rlc` / `slf` | Starting rolling code and Security-Level-Format byte (defaults to `0x8B` = 24-bit implicit RLC + 3-byte CMAC, what PTM215 switches use). | Optional, secure |
| `key_snd` / `rlc_snd` | Separate outbound key / rolling code for **sending** secure telegrams to the device. | Optional, secure TX |
| `publish_json` | MQTT state payload format (advanced). Default (`true` in the add-on) = one **JSON** object per telegram, which the HA entities read; `false` = one topic per field (`enocean2mqtt/<name>/<FIELD>`). Only set `false` if you consume MQTT yourself — it breaks the auto-created HA entities. | Optional |
| `ignore` | `true` to **drop** all telegrams from this address (e.g. suppress a device you don't want, or your own transmit echo). | Optional |

Every device needs `name` + `address` + **exactly one** of `eep` or `model`.

> 🔒 **Secure (AES/VAES) devices** are usually added hands-free: with the **LEARN** switch on, a
> secure teach-in (`SEC_TI`) is learned and the device is written into this file automatically (see
> [[Teach In]]). To add one by hand, set `security: true` + `key:` (the 32-hex AES key); `rlc`/`slf`
> and the `_snd` keys are optional. For a PSK-protected teach-in, set the add-on's `secure_psk` option.

```yaml
devices:
  - name: Wetterstation        # sensor by EEP — no pairing, no sender
    address: 0x059ED79A
    eep: A5-13-01

  - name: Licht_Kueche         # Eltako relay/light by model — needs a sender
    address: 0xFF94CEA0
    model: eltako/fsr14
    sender: 0xFFAE7C90

  - name: Rollo_Wohnzimmer     # Eltako blind — add shut_time for position
    address: 0xFF94CE9C
    model: eltako/fsb14
    sender: 0xFFAE7C81
    shut_time: 64

  - name: Taster_Flur          # secure (AES/VAES) rocker configured by hand
    address: 0x0512ABCD
    eep: F6-02-01
    security: true
    key: 0123456789ABCDEF0123456789ABCDEF   # the device's 32-hex AES key
```

> ⚠️ **Common mistakes:** spaces in `name`; setting **both** `eep` and `model`; a `model` with no
> `sender`; the **same** `sender` on two devices (each must be unique).

> 💡 **Find a device's address:** set **`log_level: debug`**, restart, trigger the device (press the
> switch, open the window). In the **Log**, a `received:` line shows the id, e.g. `05:9E:D7:9A` →
> write it as `0x059ED79A`. Turn it back off afterwards.

### Removing or renaming a device

Delete its entry (or change its `name`) and restart the add-on. Its entities disappear from (or are
renamed in) Home Assistant, and — from version 1.1.1 — the add-on also clears the values it kept
for the old name on the MQTT broker, so a later device with that name doesn't start with stale data.
Renaming keeps the entities, their history and a cover's position. Two things stay behind and can
be deleted once by hand, e.g. with MQTT Explorer (everything under `enocean2mqtt/<old name>`):
channel topics like `enocean2mqtt/Wetter/ID…` (weather stations and other devices that group values
by channel), and anything left by versions before 1.1.1.

See [[supported devices|Supported Devices]] for the model list and
[[device examples|Examples]] for ready-made entries.
