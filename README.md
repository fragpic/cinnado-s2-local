# Cinnado S2 / Wansview AJCloud — 100% Local Solar Camera Firmware & HA/Frigate Bridge

Run **Cinnado S2** (Wansview / AJCloud platform — **Ingenic T23ZN + OS02G10 + AltoBeam ATBM6441**) solar battery cameras **100% locally** with **zero cloud traffic**, while preserving **native solar charging, ATBM6441 microamp deep-sleep, PIR motion wake, and on-demand remote wake**.

## What This Gives You
- **2K Local RTSP** (`rtsp://<cam-ip>:10554/live/ch0` 2304×1296 H.264 + AAC, `/live/ch1` 640×360) with **live encoder tuning** (`s2_tune` raises stock `1024 kbps / minQp 34` → **`3072 kbps / minQp 24`**, ~11× more frame detail with 0 dropped frames).
- **100% Local On-Demand Remote Wake (`Wake Camera` button in HA):** `s2_keepalive` uses ATBM6441 general command 4 (`ioctl /dev/atbm_ioctl`, `0x80047934`) so the Wi-Fi MCU holds a microamp TCP keepalive to your local bridge (`:12911`), and sending the 6-byte payload `wakeup` cold-boots the T23ZN CPU in ~6 seconds — even on pure battery with PIR disabled.
- **21 Home Assistant MQTT Discovery Entities** via `bridge/s2_bridge.py`:
  - Battery %, Battery Voltage (V), Charging, Awake, Motion Wake, Wake Link, Last Seen, Agent Version, Settings Pending
  - **Latest Wake** retained JPEG snapshot camera
  - **Wake Camera** button, **Extend Wake** switch, **Sleep Now** button
  - **Floodlight** (0–100% PWM dimmable light via `/sys/class/pwm/pwmchip0/pwm3`, holds camera awake while ON)
  - **Trigger Siren** button (hardened non-overlapping watchdog via `s2_ipc siren_control`)
  - **Awake Duration** (10–300s), **PIR Sensitivity** (1–3), **Motion Alerts**, **Video Bitrate** (512–4096 kbps), **Video Min QP** (20–36), and **Timezone** (`MST7`, etc.)
- **Frigate 0.18+ Integration (Zero Offline Log Spam):** Bridge dynamically toggles `frigate/<cam>/enabled/set` (`ON` on wake, `OFF` on `/s2/bye` sleep) with a single `go2rtc` 2K stream.
- **Key-Only Static Dropbear SSH** (`:22`, `mipsel-linux-muslsf`) + **Factory-Reset-Proof `/system/bin/insmod_vfat` Hook** + **Atomic A/B OTA Rollback** + external **microSD `S2_RECOVER`**.
- **Zero Cloud Egress:** Block camera MAC WAN egress + router DNS (`53/udp`, `53/tcp`) on your router; camera syncs UTC clock + timezone directly from the local bridge.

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

## Hardware & Flash Layout (`MD 25Q128SIG` 16 MB SPI NOR)

| MTD | Offset | Size | Name | Notes |
|---|---:|---:|---|---|
| `mtd0` | `0x000000` | 256K | `boot` | Stock U-Boot (`bootdelay=0`) |
| `mtd1` | `0x040000` | 352K | `tag` | First 64 KB = active/backup `CMDL`/`ENVI`/`USR0` (Copies A at `0x3000`, B at `0xa000`). RISC-V firmware starts at `0x10000` — **never overwrite past 64 KB!** |
| `mtd2` | `0x098000` | 2560K | `kernel` | `Linux-3.10.14-Archon` (`jzlzma`) |
| `mtd3` | `0x318000` | 5M | `rootfs` | `jzlzma` CPIO (unpackable with `CapnRon/un-jzlzma`) |
| `mtd4` | `0x818000` | 2560K | `recovery` | Stock recovery |
| `mtd5` | `0xA98000` | 672K | `common` | SquashFS XZ (`curl`, `mbedtls`, `nghttp2`) |
| `mtd6` | `0xB40000` | 4M | `system` | SquashFS XZ 128K — **where our custom launcher/SSH/helpers live** |
| `mtd7` | `0xF40000` | 768K | `config` | Writable JFFS2 (`/config`) |
| `mtd8` | `0x000000` | 16M | `all` | Full 16 MB flash |

### Key Firmware Discoveries (Ingenic T23ZN + ATBM6441 1.2.6u6)
1. **Local Binding (`1_tag` `ENVI`):** `lp_mgr` checks `cmdline_get_env("IOT", "access_key")` — **`access_key=local` must be inside `[IOT]`** (not `[P2P]`) in both Copy A (`0x3000`) and Copy B (`0xa000`), with hex-encoded `SSID2`.
2. **Preventing 5–10s Auto-Sleep (`s2_hold.c`):** `lp_mgr`'s `IBT_Power_Off_Task` sleeps when all 64 internal wakelocks are free (RTSP viewers take none). Sending System V IPC `rtty_config` (`127.0.0.1:9`) to `/tmp/msgq.iotech` (key 10) acquires the stock `rtty_client` wakelock so `ajcloud` owns sleep timing.
3. **Keeping PIR Alive (`storage_config.ini`):** At sleep, `lp_mgr` disables PIR unless `/config/profiles/storage_config.ini` has an active `[STORAGE] alarm=...` policy. `insmod_vfat` writes an all-day policy if the file is missing, and `ajcloud` runs `mcu_test --pir_enable` before `--master_poweroff`.
4. **Factory-Reset Immunity (`insmod_vfat`):** `/etc/init.d/rcS` sets `PATH=/common/bin:/system/bin:...` and calls `insmod_vfat` on every boot after mounting `/system`, so `/system/bin/insmod_vfat` launches `/bin/ash /system/bin/ajcloud --launcher` even after a 5-second factory reset (and `ajcloud` restores `1_tag` via `tag_generator --update`).
5. **Local ATBM6441 Remote Wake (`s2_keepalive.c`):** `lp_mgr` rejects RFC1918 IPs in `KeepAliveUrl`, but the ATBM6441 MCU itself accepts any non-zero IP/port via `ioctl("/dev/atbm_ioctl", 0x80047934, frame)` (op `4`, CRC32 without final XOR, host-order port). The MCU connects out over raw TCP, sends your payload (e.g. `s2`) every 60s, and powers on the T23ZN CPU when it receives the exact 6 bytes `wakeup` (never send anything else on that socket!).
6. **Live Bitrate & Min-QP Tuning (`s2_tune.c`):** Stock `VideoSetBitRate` is a stub, and `/dev/isp-m0` enforces exclusive open, but `lp_mgr` runs Ingenic's built-in shared-memory debug server (`/dev/shm/imp_deubg_shm`, intentional `deubg` typo). `s2_tune` uses it to adjust Channel 0 `maxBitRate` (offset `0x1c`) and `minQp` (offset `0x14`) live.
7. **Tool-Free SD Card Flash (`[BURNROM]`):** Stock `/usr/bin/fsck_mount_mmc.sh` runs `/system/bin/sd_upgrade` when `upgrade.conf` is on FAT32 MBR `mmcblk0p1`. With `[BURNROM] VERSION=99.00.00.01 BIN_FILE=s2full.bin`, it flashes a full 16 MB image to `/dev/mtd8` and reboots (keep on USB-C during flash and remove the SD card immediately on reboot!).

---

## Building the Static MIPS32LE Helpers

All C helpers (`s2_hold.c`, `s2_ipc.c`, `s2_keepalive.c`, `s2_tune.c`) and static `dropbearmulti` compile cleanly with `muslcc/x86_64:mipsel-linux-muslsf`:

```bash
docker run --rm -v "$PWD:/src" muslcc/x86_64:mipsel-linux-muslsf sh -c '
  for f in s2_hold s2_ipc s2_keepalive s2_tune; do
    gcc -static -Os -s /src/${f}.c -o /src/${f}
  done
'
```

> **Note:** This repository contains **only original open-source scripts, C helpers, and bridge code** — no proprietary vendor binaries, stock flash dumps, Wi-Fi passwords, or SSH keys are included. Dump your own 16 MB stock flash first before flashing!

---

## Deploying `cinnado-s2-bridge` & Frigate 0.18+

1. Copy `bridge/cameras.example.json` → `/path/to/data/cameras.json` and fill in your camera MAC(s), static LAN IP(s), and Frigate name(s).
2. Place compiled `s2_keepalive` and `s2_tune` binaries in the build context alongside `local_agent.sh` and `bridge/`, then build & run:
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
       enabled: true  # dynamically toggled ON/OFF via MQTT frigate/cam_front/enabled/set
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
- `themactep/thingino-firmware` & `thingino-dfu` for T23 USB DFU bootstrap tooling
- `CapnRon/un-jzlzma` for unpacking Ingenic `jzlzma` rootfs images

## License
MIT
