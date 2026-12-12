# Restore the previous boot image

A `fastboot boot` trial loads the menu into RAM. If a trial fails, restart normally to use the installed image.

To undo an install, start native Linux on Sheng with slot **A** active. From the repo, use the capture made before the install and the exact candidate you installed.

```sh
sudo python3 tools/install.py --capture private/capture --candidate private/candidate --restore
```

If the menu fails to start Linux, use bootloader fastboot to load the same verified candidate or your working native Linux image into RAM, then run the restore command on Sheng.

If firmware has changed since you made the backup, check the [installer error](TROUBLESHOOTING.md) before trying to restore.
