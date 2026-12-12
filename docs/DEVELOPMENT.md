# Development

`make build` applies the Sheng patches to the pinned U-Boot source and produces `.build/u-boot-direct/u-boot-nodtb.bin`. See the [image build](DIRECT-BOOT.md) for the rest of the steps.

```sh
make test
make test-slot
make public-check
make source-release
```

Run `tools/verify_direct_arm64.py` on each candidate before the [hardware tests](INSTALL.md). It checks the direct entry and both kernel handoffs in Unicorn.

- `src/sheng_direct/` contains the direct entry code.
- `src/sheng_menu/` contains the on-screen menu and controls.
- `tools/` contains the image builder, verifier, and installer.
