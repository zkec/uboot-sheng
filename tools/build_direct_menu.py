#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Package a direct ABL → U-Boot menu from private sheng firmware and Linux inputs."""
import argparse
import gzip
import json
import os
from pathlib import Path
import re
import struct

from build_menu import static_arm64
from build_uboot import DIRECT_BUILD
from common import ROOT, require, run, sha
from fdt import prepare_control, properties
from formats import MAX_KERNEL, align, android_boot, arm64_image, read_cpio, validate_dtb
from layout import DT_BYTES, initrd_range, parse_plan, tree_ranges, validate

# Wire format shared with the early Qualcomm U-Boot board code. U-Boot text,
# relocation records, BSS and initial stack all fit below the directory.
DIRECTORY_OFFSET = 0x300000
MAGIC = b'SHNGDIR1'
FIELDS = (
    'total_size', 'android_load', 'android_offset', 'android_bytes', 'android_extent',
    'control_offset', 'control_bytes', 'reference_offset', 'reference_bytes',
    'fit_offset', 'fit_bytes', 'control_dtb', 'linux_dtb', 'linux_load', 'linux_capacity',
    'linux_initrd', 'initrd_capacity', 'uboot_arena_start', 'uboot_arena_size',
    'android_requires_initrd',
)
DIRECTORY = struct.Struct('<8s20Q32s')
PAGE = 0x1000
BLOCK = 0x200000


def validate_linux_load(kernel, load, banks):
    """Reject a second, unplanned kernel move by U-Boot's arm64 booti_setup."""
    text_offset = struct.unpack_from('<Q', kernel, 8)[0]
    flags = struct.unpack_from('<Q', kernel, 24)[0]
    if flags & (1 << 3):
        require(text_offset <= load, 'Linux ARM64 text_offset exceeds its load address')
        base = load - text_offset
    else:
        base = min(start for start, _ in banks)
    destination = align(base, BLOCK) + text_offset
    require(destination == load, 'U-Boot would relocate the Linux Image outside its reviewed load address')


def cells(raw):
    return ' '.join(f'0x{cell:x}' for (cell,) in struct.iter_unpack('>I', raw))


def direct_control(source, cmdline, work, layout, reference):
    dtc = DIRECT_BUILD / 'scripts/dtc/dtc'
    control = prepare_control(source, cmdline, work, dtc, preserve_switches=True)
    _, _, _, memory = tree_ranges(control)
    android_props, _, _, android_memory = tree_ranges(reference)
    banks = android_props[android_memory, 'reg']
    low = min(layout[key] for key in ('linux_load', 'linux_initrd', 'linux_dtb'))
    end = max(layout['linux_load'] + layout['linux_capacity'],
              layout['linux_initrd'] + layout['initrd_capacity'],
              layout['linux_dtb'] + DT_BYTES)
    arena = struct.pack('>QQ', layout['uboot_arena_start'], layout['uboot_arena_size'])
    os_fdt = struct.pack('>Q', layout['linux_dtb'])
    source = work / 'control.dts'
    with source.open('a') as dts:
        dts.write(f'''
&{{{memory}}} {{ reg = <{cells(banks)}>; }};
&{{/chosen}} {{
    sheng,bootm-low = "{low:x}";
    sheng,bootm-size = "{end - low:x}";
    sheng,uboot-arena = <{cells(arena)}>;
    sheng,os-fdt = <{cells(os_fdt)}>;
    /delete-property/ linux,initrd-start;
    /delete-property/ linux,initrd-end;
}};
''')
    run([dtc, '-I', 'dts', '-O', 'dtb', '-o', work / 'control.dtb', source])
    output = (work / 'control.dtb').read_bytes()
    expected = properties(control)
    expected.pop(('/chosen', 'linux,initrd-start'), None)
    expected.pop(('/chosen', 'linux,initrd-end'), None)
    expected.update({
        (memory, 'reg'): banks,
        ('/chosen', 'sheng,bootm-low'): f'{low:x}\0'.encode(),
        ('/chosen', 'sheng,bootm-size'): f'{end - low:x}\0'.encode(),
        ('/chosen', 'sheng,uboot-arena'): arena,
        ('/chosen', 'sheng,os-fdt'): os_fdt,
    })
    require(properties(output) == expected, 'Direct control tree contains unexpected changes')
    return output


def make_linux_fit(work, compressed, initrd, layout):
    for name, data in (('native-Image.gz', compressed), ('initramfs.gz', initrd)):
        (work / name).write_bytes(data)

    def address(key):
        return cells(struct.pack('>Q', layout[key]))

    its = f'''/dts-v1/;
/ {{
    description = "Xiaomi Pad 6S Pro native Linux"; #address-cells = <2>;
    images {{
        kernel {{
            data = /incbin/("native-Image.gz"); type = "kernel"; arch = "arm64";
            os = "linux"; compression = "gzip";
            load = <{address('linux_load')}>; entry = <{address('linux_load')}>;
            hash {{ algo = "sha256"; }};
        }};
        ramdisk {{
            data = /incbin/("initramfs.gz"); type = "ramdisk"; arch = "arm64";
            os = "linux"; compression = "none"; load = <{address('linux_initrd')}>;
            hash {{ algo = "sha256"; }};
        }};
    }};
    configurations {{ default = "native"; native {{ kernel = "kernel"; ramdisk = "ramdisk"; }}; }};
}};
'''
    (work / 'native.its').write_text(its)
    env = dict(os.environ, SOURCE_DATE_EPOCH='0',
               PATH=str(DIRECT_BUILD / 'scripts/dtc') + os.pathsep + os.environ['PATH'])
    run([DIRECT_BUILD / 'tools/mkimage', '-f', 'native.its', 'native.itb'], cwd=work, env=env)
    fit = (work / 'native.itb').read_bytes()
    require(len(fit) <= 0x2000000, 'FIT exceeds the supported staging capacity')
    props = properties(fit)
    for name, data in (('kernel', compressed), ('ramdisk', initrd)):
        node = '/images/' + name
        require(props[(node, 'data')] == data and
                props[(node + '/hash', 'value')] == bytes.fromhex(sha(data)),
                'FIT readback failed for ' + name)
    return fit


def read_uboot(path):
    data = path.read_bytes()
    manifest = json.loads((DIRECT_BUILD / 'build-manifest.json').read_text())
    require(manifest.get('device') == 'sheng' and manifest.get('direct_bundle_version') == 1,
            'Rebuild U-Boot with the Sheng direct-entry integration')
    require(sha(data) == manifest['u_boot_sha256'], 'U-Boot image differs from its build manifest')
    _, extent, compressed = arm64_image(data)
    names = run(['llvm-nm', DIRECT_BUILD / 'u-boot']).splitlines()
    symbols = {parts[2]: int(parts[0], 16) for line in names if len(parts := line.split()) == 3}
    config = (DIRECT_BUILD / '.config').read_text()
    early_stack = symbols['__bss_start'] - symbols['_start'] + int(
        re.search(r'^CONFIG_SYS_INIT_SP_BSS_OFFSET=(0x[0-9a-fA-F]+)$', config, re.M)[1], 16)
    end = symbols['__rel_dyn_end'] - symbols['_start']
    require(not compressed and struct.unpack_from('<Q', data, 8)[0] == 0 and
            max(early_stack, end, len(data), extent) <= DIRECTORY_OFFSET,
            'U-Boot early stack/BSS or image overlaps the bundle directory')
    return data, manifest['slot_switch']


def build_bundle(uboot, stock, layout, control, reference, fit):
    text_offset = struct.unpack_from('<Q', stock.kernel, 8)[0]
    require(text_offset <= layout['android_load'] and layout['android_load'] % BLOCK == text_offset % BLOCK,
            'Android load address does not match its ARM64 text_offset')
    require(len(control) <= DT_BYTES - 0x10000, 'Control DTB is too large for runtime fixups')

    parts = (('control', control), ('reference', reference), ('fit', fit), ('android', stock.kernel))
    fields = dict(layout, android_extent=stock.extent,
                  android_requires_initrd=int(bool(stock.ramdisk) or initrd_range(properties(reference)) is not None))
    position = DIRECTORY_OFFSET + DIRECTORY.size
    for name, data in parts:
        position = align(position, PAGE)
        fields[name + '_offset'] = position
        fields[name + '_bytes'] = len(data)
        position += len(data)

    size = align(max(position, stock.extent), BLOCK)
    require(size <= MAX_KERNEL, 'Direct image exceeds the supported 96 MiB kernel extent')
    fields['total_size'] = size
    bundle = bytearray(size)
    bundle[:len(uboot)] = uboot
    # Adjust only load metadata in U-Boot's ARM64 Image header. Both entry
    # instructions remain as linked. Android's own full header stays untouched.
    struct.pack_into('<QQ', bundle, 8, text_offset, size)
    DIRECTORY.pack_into(bundle, DIRECTORY_OFFSET, MAGIC, *(fields[key] for key in FIELDS),
                        bytes.fromhex(sha(stock.kernel)))
    for name, data in parts:
        offset = fields[name + '_offset']
        bundle[offset:offset + len(data)] = data
    return bytes(bundle), {key: fields[key] for key in FIELDS}


def direct_payload(image):
    require(len(image) >= PAGE and image[:8] == b'ANDROID!', 'Invalid Android boot container')
    kernel_bytes, initrd_bytes = struct.unpack_from('<II', image, 8)
    initrd_start = PAGE + align(kernel_bytes, PAGE)
    require(kernel_bytes > 0 and align(initrd_start + initrd_bytes, PAGE) == len(image),
            'Invalid direct boot image extent')
    payload, extent, compressed = arm64_image(image[PAGE:PAGE + kernel_bytes])
    require(extent == len(payload) and payload[DIRECTORY_OFFSET:DIRECTORY_OFFSET + 8] == MAGIC,
            'Expected a Sheng direct-entry U-Boot image')
    return payload, image[initrd_start:initrd_start + initrd_bytes], compressed


def pack_android(stock, payload):
    kernel = gzip.compress(payload, mtime=0) if stock.compressed else payload
    header = bytearray(stock.header)
    struct.pack_into('<I', header, 8, len(kernel))
    if stock.version == 4:
        struct.pack_into('<I', header, 1580, 0)
    return bytes(header) + kernel + bytes(-len(kernel) % PAGE) + stock.ramdisk + bytes(-len(stock.ramdisk) % PAGE)


def build(args):
    output = args.output.resolve()
    require(not output.exists(), 'Output directory must not already exist')
    output.mkdir(mode=0o700, parents=True)
    work = output / 'build'
    work.mkdir()
    stock = android_boot(args.android.read_bytes())
    require(4096 <= args.boot_capacity <= 0x10000000 and args.boot_capacity % PAGE == 0,
            'Invalid boot partition capacity')
    reference = args.android_dtb.read_bytes()
    android_props, banks, _, _ = tree_ranges(reference)
    require(('/chosen', 'sheng,native-boot') not in android_props and
            initrd_range(android_props) is not None, 'An Android ABL handoff with initramfs is required')
    require(len(reference) == struct.unpack_from('>I', reference, 4)[0] and
            len(reference) <= DT_BYTES - PAGE, 'Expected one bounded Android handoff DTB')
    plan = json.loads(args.layout.read_text())
    layout = parse_plan(plan)
    uboot, slot_switch = read_uboot(args.u_boot)

    compressed = (args.linux / 'Image.gz').read_bytes()
    linux, extent, is_gzip = arm64_image(compressed)
    release = re.search(rb'Linux version ([^\s\0]+)', linux)
    require(release is not None and len(linux) <= extent, 'Expected a bounded native Linux Image')
    if not is_gzip:
        compressed = gzip.compress(linux, mtime=0)
    validate_linux_load(linux, layout['linux_load'], banks)
    initrd = (args.linux / 'initramfs.gz').read_bytes()
    entries = {entry.name.removeprefix('./'): entry for entry in read_cpio(initrd)}
    require('init' in entries, 'Native initramfs needs /init')
    if slot_switch:
        require('slot-helper' in entries and b'SHENG-SELF-CONTAINED-SLOT-BEGIN' in entries['init'].data,
                'Advanced slot build requires a separately qualified helper initramfs')
        static_arm64(entries['slot-helper'].data)
    source_dtb = validate_dtb((args.linux / 'linux.dtb').read_bytes())
    cmdline = (args.linux / 'cmdline.txt').read_text().strip()
    layout.update(linux_capacity=extent, initrd_capacity=len(initrd))
    control = direct_control(source_dtb, cmdline, work, layout, reference)
    fit = make_linux_fit(work, compressed, initrd, layout)
    bundle, fields = build_bundle(uboot, stock, layout, control, reference, fit)
    validate(plan, reference, control, {'wrapped': len(bundle), 'linux': extent, 'initrd': len(initrd)})
    image = pack_android(stock, bundle)
    require(len(image) <= args.boot_capacity, 'Combined image exceeds the supplied boot partition capacity')

    # Unpack the actual deliverable with the same checks as an original boot.img.
    require(direct_payload(image) == (bundle, stock.ramdisk, stock.compressed),
            'Repacked Android container did not round-trip')
    for name, data in (('u-boot.bin', uboot), ('reference.dtb', reference)):
        (work / name).write_bytes(data)
    (output / 'selector.img').write_bytes(image)
    synthetic = b'SYNTHETIC_DO_NOT_BOOT' in reference or b'Linux version synthetic-' in linux
    if synthetic:
        (output / 'DO-NOT-BOOT.txt').write_text('Synthetic host-test fixture. Never boot or flash this image.\n')
    report = dict(schema=2, device='sheng', synthetic=synthetic, boot_mode='direct-uboot',
                  uefi_loader=False, installation_supported=not (synthetic or slot_switch), ram_test_required=True,
                  image_sha256=sha(image), image_bytes=len(image), kernel_offset=PAGE,
                  boot_capacity=args.boot_capacity, layout=layout, bundle=fields,
                  directory_offset=DIRECTORY_OFFSET, wrapped_kernel_bytes=len(bundle),
                  android_signature_valid=False,
                  android_gki_signature_removed=stock.version == 4 and bool(struct.unpack_from('<I', stock.header, 1580)[0]),
                  android_header_version=stock.version, original_android_boot_sha256=sha(stock.original),
                  original_android_kernel_sha256=sha(stock.kernel), original_kernel_bytes=len(stock.kernel),
                  original_image_size=stock.extent, android_ramdisk_sha256=sha(stock.ramdisk),
                  android_kernel_was_gzip=stock.compressed, linux_kernel_sha256=sha(linux),
                  linux_dtb_sha256=sha(source_dtb), kernel_release=release.group(1).decode(),
                  initramfs_sha256=sha(initrd), fit_sha256=sha(fit), u_boot_sha256=sha(uboot),
                  control_dtb_sha256=sha(control), hardware_tested=False,
                  requires_matching_android_companions=True, requires_installed_updater=False,
                  android_handoff_dtb_sha256=sha(reference), ram_plan_sha256=sha(args.layout.read_bytes()),
                  slot_switch_enabled=slot_switch, initramfs_unchanged=True)
    (output / 'report.json').write_text(json.dumps(report, indent=2) + '\n')
    (output / 'selector.img.sha256').write_text(report['image_sha256'] + '  selector.img\n')
    print(json.dumps({k: report[k] for k in ('image_sha256', 'image_bytes', 'kernel_release')}, indent=2))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--android', type=Path, required=True, help='Exact stock Android boot.img for this firmware')
    parser.add_argument('--android-dtb', type=Path, required=True, help='Live handoff DTB captured from Android')
    parser.add_argument('--layout', type=Path, required=True, help='Reviewed physical RAM plan for this tablet')
    parser.add_argument('--boot-capacity', type=lambda s: int(s, 0), required=True, help='Boot partition size in bytes')
    parser.add_argument('--linux', type=Path, required=True, help='Directory with Image.gz, linux.dtb, initramfs.gz and cmdline.txt')
    parser.add_argument('--u-boot', type=Path, default=DIRECT_BUILD / 'u-boot-nodtb.bin')
    parser.add_argument('--output', type=Path, default=ROOT / '.build/sheng-direct')
    build(parser.parse_args())
