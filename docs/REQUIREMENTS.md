# Build requirements

Use a Linux computer with Python 3.10 or newer and at least 4 GB of free space. On Debian or Ubuntu, install the build and USB tools.

```sh
sudo apt update
sudo apt install git build-essential bc bison flex \
  libssl-dev libgnutls28-dev python3 python3-venv python3-dev \
  python3-pyelftools swig gcc-aarch64-linux-gnu binutils-aarch64-linux-gnu \
  clang lld llvm device-tree-compiler u-boot-tools xxd adb fastboot
```

From the [cloned repository](DIRECT-BOOT.md), set up the ARM64 verifier.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-test.txt
```

The tablet-side installer uses Python and `findmnt`.
