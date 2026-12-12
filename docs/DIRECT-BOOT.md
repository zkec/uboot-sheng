# Build the direct boot image

Work on a [Linux computer](REQUIREMENTS.md).

```sh
git clone https://github.com/zkec/uboot-sheng.git
cd uboot-sheng
mkdir -p private/linux
make build
```

## Gather your inputs

- Save the unwrapped `boot.img` for your current Android firmware as `private/android-boot.img`. Keep the matching Android companion partitions on Sheng.
- Save the live Android device tree as `private/android-handoff.dtb`. With rooted Android and USB debugging, run `adb exec-out su -c 'cat /sys/firmware/fdt' > private/android-handoff.dtb`.
- Put your working native `Image.gz`, `initramfs.gz`, `linux.dtb`, and `cmdline.txt` in `private/linux`. To extract them from a supported native boot image, use `python3 tools/extract_linux.py --boot private/linux-native.img --output private/native` and use `--linux private/native` below.
- Save your reviewed RAM layout as `private/layout.json`. The example below was tested on Sheng with HyperOS `OS3.0.305.0.WNXMIXM`. Check it against your firmware and Linux image.

```json
{
  "schema": 1,
  "device": "sheng",
  "android_load": "0xa8000000",
  "control_dtb": "0xb4000000",
  "linux_dtb": "0xb4200000",
  "linux_load": "0xbc000000",
  "linux_initrd": "0xb2000000",
  "uboot_arena_start": "0xc0000000",
  "uboot_arena_size": "0x08000000"
}
```

## Build and verify

Get the byte capacity from `fastboot getvar partition-size:boot_a` and use that value in the command below.

```sh
BOOT_CAPACITY=0xc000000 # Replace with your reported capacity
python3 tools/build_direct_menu.py \
  --android private/android-boot.img --android-dtb private/android-handoff.dtb \
  --linux private/linux --layout private/layout.json --boot-capacity "$BOOT_CAPACITY"
.venv/bin/python tools/verify_direct_arm64.py --directory .build/sheng-direct
(cd .build/sheng-direct && sha256sum -c selector.img.sha256)
```

Take the verified `.build/sheng-direct/selector.img` to [test and install](INSTALL.md).
