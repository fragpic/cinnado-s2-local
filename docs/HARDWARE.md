# Cinnado S2 Hardware Reference (`25-BC06JG2101`)

## Mainboard Components
- **SoC:** Ingenic **T23ZN** (MIPS32r2, 64 MB RAM)
- **Image Sensor:** OmniVision **OS02G10** (2304×1296 @ 15 fps)
- **Wi-Fi / Power MCU:** AltoBeam **ATBM6441** (handles Wi-Fi, DTIM=600ms deep-sleep, PIR wake, battery ADC, and hardware WDT; stock FW `1.2.6u6`)
- **SPI NOR Flash:** `MD 25Q128SIG` (16 MB)

## Back of Mainboard (SoC, Flash, ATBM6441, Test Pads)
![Cinnado S2 PCB Back with Test Pads](images/pcb_back_testpads.jpg)

| Pad / Connector | Function | Notes |
|---|---|---|
| `1T` | T23ZN UART TX (115200 8N1) | Connect to USB-TTL / Raspberry Pi **RX** (e.g. Pi Pin 10) |
| `1R` | T23ZN UART RX (115200 8N1) | Connect to USB-TTL / Raspberry Pi **TX** (e.g. Pi Pin 8) |
| `G` / `GND` | Ground | Common ground for UART / DFU |
| `3V` | 3.3V rail | Test point only — do not backfeed |
| `BOOTSET` | Ingenic USB Boot (DFU) | Short to `GND` while tapping `RST` to enter USB DFU (`a108:c309`) |
| `DM` / `DP` | USB D- / D+ | Note: The external USB-C port is **charge-only** (no data lines); USB DFU uses the internal `DM`/`DP` pads |
| `BAT` | Li-Ion Battery | 3-pin JST (`BAT+`, `NTC`, `BAT-`); `NTC`↔`BAT-` low resistance is normal by design |
| `Solar input` | 5V Solar Panel | Charges battery cleanly (`charge_status=1`) |
| `SPK` | Speaker | Driven by `lp_mgr` (`s2_ipc siren_control`) |

## Front of Mainboard (Image Sensor, Buttons, IR-Cut)
![Cinnado S2 PCB Front with Sensor and Buttons](images/pcb_front_sensor.jpg)

> **Warning:** Keep the exposed **OS02G10** sensor glass clean and protected whenever the lens mount is removed. When reassembling, make sure the two lens-mount screws are tightened completely flat against the PCB — even a 0.2 mm gap throws infinity focus off!

## SPI Flash & ATBM6441 Close-Up
![SPI Flash 25Q128SIG and ATBM6441 Close-Up](images/chip_closeup.jpg)

## Recovery Notes
- **External microSD Recovery (`S2_RECOVER`):** Once running our custom `/system`, create an empty file `S2_RECOVER` on a FAT32 microSD card alongside `wifi.conf`, `local.conf`, or `local_agent.sh` to recover without opening the housing.
- **USB DFU Watchdog:** In USB DFU mode, the ATBM6441 watchdog cuts off power after ~15–20 seconds. Keep DFU writes small (64 KB `1_tag` shell boot takes ~2s), then boot `rdinit=/bin/sh`, run `mcu_test --wdt_disable`, and flash `/dev/mtd6` over Wi-Fi via `/sbin/flashcp -v`.
