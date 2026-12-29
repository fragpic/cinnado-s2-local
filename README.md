# Cinnado S2 / Wansview AJCloud — 100% Local Solar Camera Firmware & HA/Frigate Bridge

Run **Cinnado S2** (Wansview / AJCloud platform — **Ingenic T23ZN + OS02G10 + AltoBeam ATBM6441**) solar battery cameras **100% locally** with **zero cloud traffic**, while preserving **native solar charging, ATBM6441 microamp deep-sleep, PIR motion wake, and on-demand remote wake**.

![Cinnado S2 Mainboard Overview](docs/images/pcb_back_testpads.jpg)
*Full PCB pinouts, test pads, and disassembly/recovery notes: see [**`docs/HARDWARE.md`**](docs/HARDWARE.md).*

## What This Gives You
- **2K Local RTSP** (`rtsp://<cam-ip>:10554/live/ch0` 2304×1296 H.264 + AAC) with **live encoder tuning** (`s2_tune` bumps stock `1024 kbps / minQp 34` → **`3072 kbps / minQp 24`**, ~11× more detail with 0 dropped frames).
- **100% Local On-Demand Remote Wake (`Wake Camera` button in HA):** `s2_keepalive` configures the ATBM6441 MCU (`ioctl /dev/atbm_ioctl`, `0x80047934` op 4) to hold a microamp TCP keepalive to your local bridge (`:12911`), and sending `wakeup` cold-boots the camera in ~6 seconds — even on pure battery with PIR disabled.
- **21 Home Assistant MQTT Discovery Entities** via `bridge/s2_bridge.py`:
  - Battery %, Voltage (V), Charging, Awake, Motion Wake, Wake Link, Last Seen, Agent Version, Settings Pending, **Latest Wake** JPEG snapshot camera
  - **Wake Camera**, **Extend Wake**, **Sleep Now**, **Floodlight** (0–100% PWM dimmable, holds awake while ON), **Trigger Siren** (hardened auto-off watchdog)
  - **Awake Duration** (10–300s), **PIR Sensitivity** (1–3), **Motion Alerts**, **Video Bitrate** (512–4096 kbps), **Video Min QP** (20–36), **Timezone**
- **Frigate 0.18+ Integration (Zero Offline Log Spam):** Bridge dynamically toggles `frigate/<cam>/enabled/set` (`ON` on wake, `OFF` on sleep) using a single `go2rtc` 2K stream.
- **Key-Only Dropbear SSH (`:22`)** + **Factory-Reset-Proof Hook (`/system/bin/insmod_vfat`)** + **Atomic A/B OTA Rollback** + **Zero Cloud Egress** (router WAN/DNS block).

---

## Quick start: microSD install (v1.0.0-beta)

> [!WARNING]
> **Untested on hardware. Use at your own risk.** Only the earlier personalized build ran on two cameras. This beta is for the **Cinnado S2, board `25-BC06JG2101`** ([board photos](docs/HARDWARE.md)). It overwrites the **entire flash**, including your camera’s identity and calibration, with donor hardware settings and a zeroed device ID. It may brick the camera or require physical recovery. If you need to preserve your factory data, do not install this image.

Download these three files from [v1.0.0-beta](https://github.com/fragpic/cinnado-s2-local/releases/tag/v1.0.0-beta), not the source archives:

| File | When to use it |
| --- | --- |
| [s2full.bin](https://github.com/fragpic/cinnado-s2-local/releases/download/v1.0.0-beta/s2full.bin) | Step 1: full firmware image (16,777,216 bytes) |
| [upgrade.conf](https://github.com/fragpic/cinnado-s2-local/releases/download/v1.0.0-beta/upgrade.conf) | Step 1 only: triggers the full flash |
| [setup.conf](https://github.com/fragpic/cinnado-s2-local/releases/download/v1.0.0-beta/setup.conf) | Step 2 only: blank Wi-Fi and bridge settings |

Before starting, [deploy the bridge](#deploying-cinnado-s2-bridge--frigate-018) and register your camera’s Wi-Fi MAC. The camera needs access to the bridge on TCP ports `8765` (agent download and settings) and `12911` (wake). The repository’s `local_agent.sh` uses `192.168.1.100` for wake; if your bridge uses another address, change the IP in `arm_keepalive` before building the bridge.

### 1. Flash the camera

1. Check the SHA-256 of `s2full.bin` against the [release notes](https://github.com/fragpic/cinnado-s2-local/releases/tag/v1.0.0-beta). Use a microSD card with an MBR partition table and FAT32 as the first partition.
2. **Copy** `s2full.bin` and `upgrade.conf` to the card’s top level, keeping those exact names. Do **not** write the `.bin` as a disk image. Leave `setup.conf` on your computer for now.
3. Connect stable USB-C power. Wake the camera **without the card**, wait 10–15 seconds, then insert it. Do not interrupt power or remove the card during the write.
4. The earlier build flashed for about 45–90 seconds with a fast blinking red LED. **Remove the card when the camera reboots** (IR-cut click or blue LED), not just when time has elapsed. Leaving `upgrade.conf` on the card can trigger another flash.

### 2. Configure Wi-Fi and the bridge

1. On your computer, **delete `upgrade.conf` and `s2full.bin` from the card**. Setup will not run while `upgrade.conf` is present.
2. Edit `setup.conf` as plain text. Replace the examples below with your own values. Use no surrounding quotes, no colon in the network name, and a numeric IPv4 address without `http://` or a port.

   ```ini
   WIFI_SSID=YourNetwork
   WIFI_PASS=YourWiFiPassword
   BRIDGE_IP=192.168.1.100
   ```

3. Copy only `setup.conf` to the card’s top level. Wake the camera and insert the card within the first minute. If the first setup window has passed, wake it again with the setup card inserted.
4. Check your router for a DHCP lease and the bridge for a check-in. The first wake may only download the agent; wake the camera again to start it. Once configured, remove the card and erase `setup.conf` from it: **it contains your Wi-Fi password in plain text**.

Setup is a first-run import, not a way to overwrite existing settings. For later changes, see [microSD recovery](docs/HARDWARE.md#recovery-notes). The beta does not include an authorized SSH key, so do not rely on SSH for recovery.

---

## Architecture

```text
Cinnado S2 (T23ZN + ATBM6441)
  ├── /etc/init.d/rcS (stock rootfs) -> PATH puts /system/bin ahead of /usr/bin
  │     └── /system/bin/insmod_vfat -> ensures storage_config.ini PIR policy + launches ajcloud --launcher
  ├── /system/bin/ajcloud (--launcher): 600s hard battery deadline, s2_hold wakelock, Dropbear SSH, A/B OTA supervision, PIR-enabled poweroff
  ├── /config/local_agent.sh: 2s HTTP sync loop -> clock/TZ, s2_keepalive, s2_tune, floodlight PWM, siren IPC, /s2/bye
  └── ATBM6441 MCU (while T23ZN is off): DTIM=600ms deep-sleep + raw TCP keepalive -> bridge:12911 (b"wakeup" wakes T23ZN)
        │
        ▼ (LAN only, WAN + DNS blocked at router)
cinnado-s2-bridge (Docker container: HTTP :8765 + WakeServer :12911)
  ├── Mosquitto MQTT -> Home Assistant (21 auto-discovered entities per camera)
  ├── MQTT frigate/<cam>/enabled/set -> Frigate 0.18+ (single-2K go2rtc stream)
  └── Serves /s2/agent.sh, /s2/s2_keepalive, /s2/s2_tune over Wi-Fi OTA
```

---

## Key Firmware Discoveries (Ingenic T23ZN + ATBM6441 `1.2.6u6`)
1. **Local Binding (`1_tag` `ENVI`):** `lp_mgr` checks `cmdline_get_env("IOT", "access_key")` — **`access_key=local` must be inside `[IOT]`** (not `[P2P]`) in both Copy A (`0x3000`) and Copy B (`0xa000`), with hex-encoded `SSID2`. Never overwrite past the first 64 KB of `mtd1` (RISC-V firmware starts at `0x10000`).
2. **Preventing 5–10s Auto-Sleep (`s2_hold.c`):** `lp_mgr`'s `IBT_Power_Off_Task` sleeps when all 64 internal wakelocks are free (RTSP viewers take none). Sending System V IPC `rtty_config` (`127.0.0.1:9`) to `/tmp/msgq.iotech` (key 10) takes the stock `rtty_client` wakelock.
3. **Keeping PIR Alive (`storage_config.ini`):** At sleep, `lp_mgr` disables PIR unless `/config/profiles/storage_config.ini` has an active `[STORAGE] alarm=...` policy. `insmod_vfat` seeds an all-day policy if missing, and `ajcloud` runs `mcu_test --pir_enable` before `--master_poweroff`.
4. **Factory-Reset Immunity (`insmod_vfat`):** `/etc/init.d/rcS` calls `insmod_vfat` via `PATH` after mounting `/system`, so `/system/bin/insmod_vfat` runs on every boot even after a 5-second factory reset (and `ajcloud` restores `1_tag` via `tag_generator --update`).
5. **Local ATBM6441 Remote Wake (`s2_keepalive.c`):** `lp_mgr` rejects RFC1918 IPs in `KeepAliveUrl`, but the ATBM6441 MCU itself accepts any non-zero IP/port via `ioctl("/dev/atbm_ioctl", 0x80047934, frame)` (op `4`, CRC32 without final XOR, host-order port). It sends your payload (`s2`) every 60s over raw TCP and wakes the T23ZN CPU on the exact 6 bytes `wakeup` (never send anything else on that socket!).
6. **Live Bitrate & Min-QP Tuning (`s2_tune.c`):** Stock `VideoSetBitRate` is a stub and `/dev/isp-m0` is exclusive-open, but `lp_mgr` runs Ingenic's built-in shared-memory debug server (`/dev/shm/imp_deubg_shm`, intentional `deubg` typo). `s2_tune` uses it to adjust Channel 0 `maxBitRate` (offset `0x1c`) and `minQp` (offset `0x14`) live.

---

## Building the Static MIPS32LE Helpers

```bash
docker run --rm -v "$PWD:/src" muslcc/x86_64:mipsel-linux-muslsf sh -c '
  for f in s2_hold s2_ipc s2_keepalive s2_tune; do
    gcc -static -Os -s /src/${f}.c -o /src/${f}
  done
'
```

## Deploying `cinnado-s2-bridge` & Frigate 0.18+

1. Copy `bridge/cameras.example.json` → `/path/to/data/cameras.json` and fill in your camera MAC(s), static LAN IP(s), and Frigate name(s).
2. Place compiled `s2_keepalive` and `s2_tune` binaries in the build context alongside `local_agent.sh` and `bridge/`, then deploy:
   ```yaml
   cinnado-s2-bridge:
     image: cinnado-s2-bridge:local
     restart: unless-stopped
     environment:
       TZ: America/Phoenix
       HTTP_PORT: "8765"
       WAKE_PORT: "12911"
       MQTT_HOST: mosquitto
       MQTT_PORT: "1883"
       BRIDGE_PUBLIC_URL: http://192.168.1.100:8765
       ALLOWED_SUBNET: 192.168.1.0/24
       OTA_ENABLED: "true"
     ports:
       - "8765:8765"
       - "12911:12911"
     volumes:
       - /path/to/data:/data
   ```
3. Add a single-stream `go2rtc` camera to Frigate 0.18+ `config.yml`:
   ```yaml
   go2rtc:
     streams:
       cam_front:
         - rtsp://192.168.1.180:10554/live/ch0
   cameras:
     cam_front:
       enabled: true  # toggled ON/OFF via MQTT frigate/cam_front/enabled/set
       ffmpeg:
         inputs:
           - path: rtsp://127.0.0.1:8554/cam_front
             input_args: preset-rtsp-restream
             roles: [record]
       detect:
         enabled: false
       record:
         enabled: true
         continuous:
           days: 14
       live:
         streams:
           Main: cam_front
   ```
4. Block each camera's MAC from WAN egress and router DNS (`53/udp`, `53/tcp`) on your router.

## Credits
- `CapnRon/un-jzlzma` for unpacking Ingenic `jzlzma` rootfs images
- `themactep/thingino-firmware` for Ingenic T23 community references

## License
MIT
