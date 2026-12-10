# GT-P1010 Froyo 2.2.1 → SM-T113 port

Hybrid port, same method as the SM-T110 Gingerbread port: **stock SM-T113 kernel (3.10.17, sc8830)
+ Froyo ramdisk (Froyo `init`/`adbd`) + GT-P1010 UJKB4 `/system`**, with OMAP-only parts removed.

Status: **v1 = bring-up build, not tested on hardware yet.** Goal of v1: boot to the Froyo UI and get
a root ADB shell, so the rest can be debugged on the device.

## Layout

| Path | What |
|---|---|
| `tools/bootimg.py` | Android boot.img + newc cpio read/write |
| `tools/rfs.py` | Samsung RFS (FAT32) reader incl. RFS symlink records |
| `tools/ext4img.py` | ext4 reader that works directly on sparse `system.img` |
| `tools/build.py` | builds `out/T113-Froyo-2.2.1-v<N>.zip` |
| `ramdisk-src/init.rc`, `default.prop` | Froyo-syntax init for the T113 |
| `system-overlay/` | files replacing P1010 ones (`vold.fstab`, software-only `egl.cfg`) |
| `installer/update-binary` | TWRP shell installer |
| `work/p1010_system/` (+ `.manifest.json`) | extracted P1010 `system.rfs` (generated, not in git) |
| `work/t113_pick/` | files taken from the T113 `system.img`: key layouts, bcmdhd firmware (generated, not in git) |

This repository holds only the build scripts and the files written for the port. No Samsung or
Broadcom binaries are included: `work/` and `out/` are generated from the stock firmware (see below).

## Inputs

- GT-P1010 stock firmware **P1010UJKB4** (Froyo 2.2.1): `system.rfs` and `normalboot.img`
- SM-T113 stock firmware **T113NUUBU0AQB1** (KitKat 4.4.4): `boot.img` and `system.img`
- Python 3 (standard library only)

## What the build changes

- **Kernel**: T113 stock, untouched. Ramdisk is an **uncompressed** cpio, so `init.rc` sits at fixed
  offsets in `boot.img`.
- **Partitions**: Froyo init can't create `by-name` links, so `init.rc` holds fixed-width
  placeholders (`/dev/block/__SYSTEM__` …). The installer resolves
  `/dev/block/platform/sprd-sdhci.3/by-name/{system,userdata,CSC}` in TWRP and writes the
  real `/dev/block/mmcblk0pN` paths into `boot.img` with `dd` (offsets in `placeholders.txt`), then verifies them.
- **/dbdata, /efs**: Samsung's Froyo framework and `installd` hardcode `/dbdata/databases`
  (`settings.db`), and DRM writes to `/efs`. Both are symlinked into `/data`. The real T113
  `/efs` partition is **never mounted**.
- **Graphics**: PowerVR libs, `gralloc.omap3`, `overlay.omap3` removed → `gralloc.default` on
  `/dev/graphics/fb0` + `libGLES_android` (software).
- **Removed HALs**: `lights.omap3`, `sensors.GT-P1010/P1003`. TI services (DSP, OMX policy, tiwlan,
  btips, GPS, RIL) aren't started.
- **build.prop**: `ro.board.platform=sc8830`, `ro.sf.hwrotation=270` (T113 value), `wifi.interface=wlan0`, RIL props dropped.
- **USB/ADB**: android_usb gadget set to `04E8:6860` functions `mtp,adb` (the same IDs as stock
  KitKat, so the Samsung driver binds). `ro.secure=0`, so adbd runs as root and always starts.
- **SD card**: Samsung vold, `/devices/sprd-sdhci.0/mmc_host/mmc1` → `/mnt/sdcard`.

## Known gaps (expected in v1)

1. **Touch will not work.** Melfas MMS400 is built into the kernel and (almost certainly) reports
   multitouch protocol B. Froyo's Java `KeyInputQueue` only handles single-touch / protocol A.
   Fix: a small uinput bridge daemon (needs an ARM toolchain), or a kernel rebuild.
   Use `adb shell input keyevent …` / `am start …` meanwhile.
2. **Wi-Fi**: bcmdhd is cfg80211/nl80211-only. The P1010 `wpa_supplicant` only speaks TI's driver.
   Needs a static nl80211 `wpa_supplicant`. Firmware is already in `/system/etc/wifi/`.
3. **Audio**: the P1010 `libaudio` targets OMAP/TWL4030. If it fails `initCheck`, Froyo falls back to
   a silent stub. If `mediaserver` crash-loops instead, that is the first thing to fix.
4. **Backlight**: no Froyo lights HAL for `/sys/class/backlight/panel` (brightness slider has no effect).
5. **Colours/pixel format**: if `sprdfb` rejects RGB565, `gralloc.default` falls back to 32bpp. If red and blue
   come out swapped, that's the cause.
6. Sensors, camera, Bluetooth, hardware video decode: not supported.

## Build

From this folder (PowerShell). Paths are the stock boot images, as unpacked from the firmware tars:

```powershell
python -I tools/build.py --t113-boot <path to T113 boot.img> --p1010-boot <path to P1010 normalboot.img> --version 2
```

Re-create `work/` from the firmware (only needed once):

```powershell
python -I tools/rfs.py extract <path to P1010 system.rfs> work/p1010_system
```
```powershell
python -I tools/ext4img.py get <path to T113 system.img> usr/keylayout/gpio-keys.kl work/t113_pick/usr/keylayout/gpio-keys.kl
```
(repeat `get` for `sci-keypad.kl`, `etc/wifi/bcmdhd_sta.bin`, `bcmdhd_apsta.bin`, `nvram_net.txt`).

## Flash (TWRP on the SM-T113)

1. In TWRP, make a **Backup** of Boot, System and Data first. The installer also saves the stock
   KERNEL partition once to `/data/media/0/T113-stock-KERNEL.img`.
2. Install `out/T113-Froyo-2.2.1-v1.zip`.
3. **Wipe → Factory reset** (KitKat `/data` will not work with Froyo).
4. Reboot. First boot runs dexopt on everything and can take several minutes.

## First-boot debugging

```powershell
adb devices
```
```powershell
adb shell dmesg > dmesg.txt
```
```powershell
adb logcat -v time > logcat.txt
```
```powershell
adb shell getevent -p
```
```powershell
adb shell cat /sys/class/graphics/fb0/bits_per_pixel /sys/class/graphics/fb0/virtual_size
```

If ADB never shows up, the device didn't get as far as `on boot`. Restore Boot from the TWRP backup
and check `/proc/last_kmsg` (if the kernel provides it) from TWRP.

## Restore stock

Restore the TWRP backup, or flash the stock `T113NUUBU0AQB1` firmware with Odin.
