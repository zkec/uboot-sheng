# Test and install

Use an unlocked **Sheng** with Android on slot **A** and working native Linux on an ext4 partition named `linux`. [Build your image](DIRECT-BOOT.md) first.

## 1. Try both systems

Enter bootloader fastboot with **Volume Down + Power**. On your computer, run these commands. Continue if the product is `sheng` and the current slot is `a`.

```sh
fastboot getvar product
fastboot getvar current-slot
fastboot boot .build/sheng-direct/selector.img
```

Choose **Android** with the Volume and Power buttons. Confirm it starts. Return to fastboot and run the same boot command, then choose **Linux** and confirm it reaches the login or desktop.

## 2. Back up and install

In Linux on Sheng, clone the repo and make a private backup.

```sh
git clone https://github.com/zkec/uboot-sheng.git
cd uboot-sheng
mkdir -p private/candidate
sudo python3 tools/capture_device.py --output private/capture
```

Keep a copy of `private/capture` off the tablet. It contains your original boot images. Copy the tested `selector.img`, `report.json`, and `qa.json` into `private/candidate` on Sheng, then run this command there.

```sh
sudo python3 tools/install.py --capture private/capture --candidate private/candidate --install
```

The installer writes the image to `boot_a` and checks the result. After **Boot A readback verified**, restart normally and try both choices from the installed menu. Keep the backup and candidate for [recovery](RECOVERY.md).
