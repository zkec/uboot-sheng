#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Exercise the actual direct-entry ARM64 U-Boot routines with synthetic hardware handoffs."""
import sys
if not __debug__:
    raise SystemExit("Refusing optimized Python: verification checks must stay enabled")

import argparse
import gc
import gzip
import hashlib
import json
import re
from pathlib import Path
import struct
import subprocess

from unicorn import Uc, UC_ARCH_ARM64, UC_MODE_ARM, UC_HOOK_CODE, UC_HOOK_MEM_READ
from unicorn import arm64_const as reg

from fdt import properties
from build_direct_menu import direct_payload
from build_uboot import DIRECT_BUILD
from layout import DT_BYTES, FB, initrd_range, overlaps, tree_ranges


U64 = struct.Struct('>Q')
# Independent consumer of the documented wire format.
DIRECTORY = struct.Struct('<8s20Q32s')
FIELDS = (
    'total_size android_load android_offset android_bytes android_extent '
    'control_offset control_bytes reference_offset reference_bytes fit_offset fit_bytes '
    'control_dtb linux_dtb linux_load linux_capacity linux_initrd initrd_capacity '
    'uboot_arena_start uboot_arena_size android_requires_initrd'
).split()
VALID = ('normal', 'el1t', 'el2h', 'el2t', 'live-bootargs', 'linux-load')


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read_symbols(elf):
    output = subprocess.check_output(['llvm-nm', '-n', elf], text=True)
    syms = {s[2]: int(s[0], 16) for line in output.splitlines()
            if len(s := line.split()) == 3}
    return {name: address - syms['_start'] for name, address in syms.items()}


def set_property(tree, path, name, value):
    """Update a single same-size property while leaving FDT structure intact."""
    data = bytearray(tree)
    h = struct.unpack_from('>10I', data)
    pos = h[2]
    strings = data[h[3]:h[3]+h[8]]
    nodes = []
    while pos < h[2]+h[9]:
        token, = struct.unpack_from('>I', data, pos)
        pos += 4
        if token == 1:
            end = data.index(0, pos)
            nodes.append(data[pos:end].decode())
            pos = (end+4) & ~3
        elif token == 2:
            nodes.pop()
        elif token == 3:
            size, off = struct.unpack_from('>II', data, pos)
            pos += 8
            key = strings[off:].split(b'\0', 1)[0].decode()
            if '/' + '/'.join(nodes[1:]) == path and key == name:
                assert len(value) == size
                data[pos:pos+size] = value
                return bytes(data)
            pos = (pos+size+3) & ~3
        elif token == 9:
            break
    raise AssertionError((path, name, 'not found'))


class Package:
    def __init__(self, out, build):
        self.report = r = json.loads((out/'report.json').read_text())
        image = (out/'selector.img').read_bytes()
        assert r['device'] == 'sheng' and r['boot_mode'] == 'direct-uboot'
        assert r['ram_test_required'] and r['installation_supported'] == (not (r['synthetic'] or r['slot_switch_enabled']))
        assert digest(image) == r['image_sha256']
        self.image, ramdisk, compressed = direct_payload(image)
        assert compressed == r['android_kernel_was_gzip']
        assert digest(ramdisk) == r['android_ramdisk_sha256']
        self.directory_offset = 0x300000
        magic, *data, sha256 = DIRECTORY.unpack_from(self.image, self.directory_offset)
        self.d = d = dict(zip(FIELDS, data, strict=True))
        assert magic == b'SHNGDIR1' and d['total_size'] == len(self.image)
        assert sha256.hex() == r['original_android_kernel_sha256']
        assert all(r['bundle'][key] == value for key, value in d.items())
        self.base = d['android_load']
        self.symbols = read_symbols(build/'u-boot')
        # Use this build's global-data layout when invoking the real menu command.
        debug = subprocess.check_output(['llvm-dwarfdump', '--name=fdt_blob', build/'u-boot'], text=True)
        gd_member = next(block for block in debug.split('DW_TAG_member')
                         if 'asm-generic/global_data.h' in block)
        self.gd_fdt = int(re.search(r'DW_AT_data_member_location\s+\((0x[0-9a-f]+)\)', gd_member)[1], 16)
        generated = (build/'include/generated/generic-asm-offsets.h').read_text()
        self.gd_flags = int(re.search(r'#define GD_FLAGS (\d+)', generated)[1])
        self.uboot = (out/'build/u-boot.bin').read_bytes()
        assert self.uboot == (build/'u-boot-nodtb.bin').read_bytes()
        native_cmd = next(v for v in self.uboot.split(b'\0') if v.startswith(b'native='))
        assert b'bootm ${sheng_linux_fit}#native ${sheng_linux_fit}:ramdisk ${fdt_addr_r}' in native_cmd
        assert b'fdt get value bootargs /chosen sheng,linux-bootargs' in native_cmd
        assert digest(self.uboot) == r['u_boot_sha256']
        # The outer Image header carries Android's load alignment and the bundle size.
        assert self.image[:8] == self.uboot[:8]
        assert self.image[24:len(self.uboot)] == self.uboot[24:]
        assert struct.unpack_from('<Q', self.image, 16)[0] == len(self.image)
        self.stock = self.part('android')
        self.tree = self.part('reference')
        self.control = self.part('control')
        self.fit = self.part('fit')
        assert digest(self.stock) == r['original_android_kernel_sha256']
        assert self.image[8:16] == self.stock[8:16]
        assert digest(self.tree) == r['android_handoff_dtb_sha256']
        assert digest(self.control) == r['control_dtb_sha256']
        assert digest(self.fit) == r['fit_sha256']
        fit = properties(self.fit)
        for name, role in (('kernel', 'kernel'), ('ramdisk', 'ramdisk')):
            assert fit[('/configurations/native', role)] == name.encode() + b'\0'
            blob = fit[('/images/' + name, 'data')]
            assert fit[('/images/' + name + '/hash', 'value')] == hashlib.sha256(blob).digest()
        assert digest(gzip.decompress(fit[('/images/kernel', 'data')])) == r['linux_kernel_sha256']
        assert digest(fit[('/images/ramdisk', 'data')]) == r['initramfs_sha256']
        props, banks, reserved, self.memory_node = tree_ranges(self.tree)
        self.props = props
        self.initrd = initrd_range(props)
        occupied = [*reserved, (self.base, len(self.image)), (d['control_dtb'], DT_BYTES),
                    (d['linux_dtb'], DT_BYTES), (d['linux_load'], d['linux_capacity']),
                    (d['linux_initrd'], d['initrd_capacity']),
                    (d['uboot_arena_start'], d['uboot_arena_size'])]
        if self.initrd:
            occupied.append(self.initrd)
        self.dt = next(a for start, size in banks
                       for a in range((max(start, 0x80000000)+4095) & ~4095, min(start+size, 1<<32)-DT_BYTES+1, DT_BYTES)
                       if all(not overlaps((a, DT_BYTES), r) for r in occupied))

    def part(self, name):
        offset, size = self.d[name+'_offset'], self.d[name+'_bytes']
        assert offset >= self.directory_offset + DIRECTORY.size
        assert 0 < size <= len(self.image)-offset
        return self.image[offset:offset+size]


class Arm:
    """A sparse RAM map and calls into the linked U-Boot ELF, without MMIO models."""
    def __init__(self, package, base):
        self.package = package
        self.base = base
        self.u = Uc(UC_ARCH_ARM64, UC_MODE_ARM)
        self.pages = set()
        self.load(base, package.image)
        self.registers = [reg.UC_ARM64_REG_X0, reg.UC_ARM64_REG_X1,
                          reg.UC_ARM64_REG_X2, reg.UC_ARM64_REG_X3]

    def map(self, addr, size):
        assert size > 0
        first, end = addr & ~4095, (addr+size+4095) & ~4095
        start = None
        for page in range(first, end, 4096):
            if page not in self.pages:
                self.pages.add(page)
                if start is None:
                    start = page
            elif start is not None:
                self.u.mem_map(start, page-start)
                start = None
        if start is not None:
            self.u.mem_map(start, end-start)

    def load(self, addr, data):
        self.map(addr, len(data))
        self.u.mem_write(addr, data)

    def read(self, addr, size):
        return bytes(self.u.mem_read(addr, size))

    def address(self, symbol, base=None):
        return (self.base if base is None else base) + self.package.symbols[symbol]

    def run_until(self, addr, stops, *, timeout=20_000_000):
        hooks = []
        def stop(uc, address, size, user):
            uc.emu_stop()
        try:
            for dest in stops:
                hooks.append(self.u.hook_add(UC_HOOK_CODE, stop, begin=dest, end=dest))
            self.u.emu_start(addr, 0, timeout=timeout)
        finally:
            for hook in hooks:
                self.u.hook_del(hook)
        pc = self.u.reg_read(reg.UC_ARM64_REG_PC)
        assert pc in stops, ('execution did not reach expected point', hex(pc), [hex(s) for s in stops])
        return pc

    def call(self, symbol, *args, code_base=None, timeout=20_000_000):
        for register, value in zip(self.registers, args, strict=False):
            self.u.reg_write(register, value)
        # A mapped sentinel PC, with a hook that runs before its instruction.
        return_pc = self.package.d['uboot_arena_start'] + 4096
        self.map(return_pc, 4)
        self.u.reg_write(reg.UC_ARM64_REG_LR, return_pc)
        self.run_until(self.address(symbol, code_base), {return_pc}, timeout=timeout)
        return self.u.reg_read(reg.UC_ARM64_REG_X0)

    def model_entry_registers(self, level, sctlr):
        # Unicorn's PSTATE setter can change the visible bits while its CPU
        # continues to report EL1 through MRS CurrentEL. For alternate startup
        # states supply the two architectural inputs, with the real guard and
        # its branches left in place.
        start = self.address('sheng_entry_guard')
        end = self.address('sheng_entry_rejected')
        code = self.read(start, end-start)
        instructions = {0xd5384244: level << 2,   # mrs x4, CurrentEL
                        0xd5381004: sctlr,        # mrs x4, SCTLR_EL1
                        0xd53c1004: sctlr}        # mrs x4, SCTLR_EL2
        for opcode, value in instructions.items():
            matches = [start+i for i in range(0, len(code), 4)
                       if struct.unpack_from('<I', code, i)[0] == opcode]
            assert len(matches) == 1, ('missing or ambiguous guard MRS', hex(opcode))
            def read_register(uc, address, size, value):
                uc.reg_write(reg.UC_ARM64_REG_X4, value)
                uc.reg_write(reg.UC_ARM64_REG_PC, address+4)
            self.u.hook_add(UC_HOOK_CODE, read_register, value, begin=matches[0], end=matches[0])

    def prepare_linux_board(self):
        # Call the actual board hook, including its DRAM discovery and control
        # FDT selection. Model only the SMCCC call to query the firmware.
        arena = self.package.d['uboot_arena_start']
        gd, result = arena+0x110000, arena+0x100000
        self.map(gd, 4096)
        self.load(result, bytes(8))
        self.u.reg_write(reg.UC_ARM64_REG_X18, gd)
        def psci_version(uc, address, size, user):
            assert uc.reg_read(reg.UC_ARM64_REG_X0) == 0x84000000
            sp = uc.reg_read(reg.UC_ARM64_REG_SP)
            destination, = struct.unpack('<Q', self.read(sp, 8))
            uc.mem_write(destination, struct.pack('<4Q', 0x10001, 0, 0, 0))
            uc.reg_write(reg.UC_ARM64_REG_PC, uc.reg_read(reg.UC_ARM64_REG_LR))
        smc = self.address('__arm_smccc_smc')
        hook = self.u.hook_add(UC_HOOK_CODE, psci_version, begin=smc, end=smc)
        try:
            assert self.call('board_fdt_blob_setup', result) == 0
            assert self.call('dram_init_banksize') == 0
        finally:
            self.u.hook_del(hook)
        return struct.unpack('<Q', self.read(result, 8))[0]

    def load_linux(self, relocated, control):
        p = self.package
        d = p.d
        fit, = U64.unpack(self.prop_tree(control)[('/chosen', 'sheng,linux-fit')])
        arena = d['uboot_arena_start']
        gd, scratch, heap = arena+0x110000, arena+0x100000, arena+0x400000
        self.u.mem_write(gd+p.gd_flags, struct.pack('<Q', 0x201))  # GD_FLG_RELOC | FULL_MALLOC_INIT
        self.map(heap, 0x100000)
        self.call('mem_malloc_init', heap, 0x100000, code_base=relocated)
        name = scratch + 64
        self.load(name, b'/images/kernel\0')
        node = self.call('fdt_path_offset', fit, name, code_base=relocated)
        assert node < 1 << 31
        self.load(name, b'data\0')
        data = self.call('fdt_getprop', fit, node, name, scratch, code_base=relocated)
        length, = struct.unpack('<I', self.read(scratch, 4))
        assert fit < data < data + length <= fit + d['fit_bytes']
        self.load(scratch, struct.pack('<Q', length))
        self.map(d['linux_load'], d['linux_capacity'])
        assert self.call('gunzip', d['linux_load'], d['linux_capacity'], data, scratch,
                         code_base=relocated) == 0
        decoded_size, = struct.unpack('<Q', self.read(scratch, 8))
        assert 64 <= decoded_size <= d['linux_capacity']
        assert digest(self.read(d['linux_load'], decoded_size)) == p.report['linux_kernel_sha256']
        assert self.call('booti_setup', d['linux_load'], scratch, scratch+8, 0,
                         code_base=relocated) == 0
        assert struct.unpack('<QQ', self.read(scratch, 16)) == (d['linux_load'], d['linux_capacity'])

    def boot_android(self, relocated, control, original_dt):
        # Provide only the relocated global-data fields read by the real command.
        gd = self.package.d['uboot_arena_start'] + 0x110000
        self.map(gd, 4096)
        self.u.mem_write(gd+self.package.gd_fdt, struct.pack('<Q', control))
        self.u.mem_write(gd+self.package.gd_flags, struct.pack('<Q', 1))  # GD_FLG_RELOC
        self.u.reg_write(reg.UC_ARM64_REG_X18, gd)
        # Console/device removal and cache operations run on the tablet. Model
        # their return here; leave OS_GO and the final ARM64 branch executable.
        hooks = []
        def platform_return(uc, address, size, user):
            uc.reg_write(reg.UC_ARM64_REG_PC, uc.reg_read(reg.UC_ARM64_REG_LR))
        try:
            for name in ('bootm_final', 'cleanup_before_linux'):
                address = self.address(name, relocated)
                hooks.append(self.u.hook_add(UC_HOOK_CODE, platform_return, begin=address, end=address))
            entry = self.address('do_sheng_android', relocated)
            self.run_until(entry, {self.base}, timeout=60_000_000)
            actual = [self.u.reg_read(regid) for regid in self.registers]
            assert actual == [original_dt, 0, 0, 0], ('Android kernel entry registers', actual)
        finally:
            for hook in hooks:
                self.u.hook_del(hook)

    def prop_tree(self, addr):
        size, = struct.unpack_from('>I', self.read(addr, 8), 4)
        assert 40 <= size <= DT_BYTES
        return properties(self.read(addr, size))


def one_case(p, case):
    d = p.d
    valid = case in VALID or case == 'corrupt-stock'
    base = p.base + {'wrong-load': 0x200000, 'unaligned-load': 4}.get(case, 0)
    arm = Arm(p, base)
    tree = p.tree
    tree_addr = p.dt
    if case == 'bad-dtb':
        tree = b'BAD!' + tree[4:]
    elif case == 'oversized-dtb':
        tree = tree[:4] + struct.pack('>I', DT_BYTES+4) + tree[8:]
    elif case == 'foreign-board':
        tree = set_property(tree, '/', 'qcom,board-id', struct.pack('>II', 0x10009, 0))
    elif case == 'changed-ram':
        banks = p.props[(p.memory_node, 'reg')]
        tree = set_property(tree, p.memory_node, 'reg', banks[:-1] + bytes([banks[-1] ^ 1]))
    elif case == 'new-reservation':
        path = next(path for (path, key), value in p.props.items()
                    if path.startswith('/reserved-memory/') and key == 'reg' and len(value) == 16)
        tree = set_property(tree, path, 'reg', struct.pack('>QQ', d['control_dtb'], DT_BYTES))
    elif case == 'live-bootargs':
        old = p.props.get(('/chosen', 'bootargs'))
        if old and len(old) > 1:
            # A different slot specifically detects stale use of the build-time capture.
            new = old.replace(b'slot_suffix=_a', b'slot_suffix=_b')
            if new == old:
                new = (b'X' if old[:1] != b'X' else b'Y') + old[1:]
            tree = set_property(tree, '/chosen', 'bootargs', new)
    elif case.startswith('dt-in-'):
        target = {'dt-in-image': base+0x280000, 'dt-in-control': d['control_dtb'],
                  'dt-in-linux': d['linux_load'], 'dt-in-arena': d['uboot_arena_start'],
                  'dt-in-framebuffer': FB[0]}
        tree_addr = target[case]
    elif case.startswith('initrd-in-'):
        start = {'initrd-in-control': d['control_dtb'], 'initrd-in-image': base+0x280000,
                 'initrd-in-tree': tree_addr, 'initrd-in-framebuffer': FB[0]}[case]
        tree = set_property(tree, '/chosen', 'linux,initrd-start', U64.pack(start))
        tree = set_property(tree, '/chosen', 'linux,initrd-end', U64.pack(start + 4096))
    elif case == 'missing-initrd':
        tree = tree.replace(b'linux,initrd-start\0', b'linux,initrd-starx\0')
    elif case in ('fit-out-of-bounds', 'aliased-components'):
        key, value = (('fit_offset', len(p.image)) if case == 'fit-out-of-bounds'
                      else ('reference_offset', d['control_offset']))
        arm.load(base+p.directory_offset+8*(1+FIELDS.index(key)), struct.pack('<Q', value))
    elif case == 'corrupt-stock':
        arm.load(base + d['android_offset'] + 60, bytes([p.stock[60] ^ 1]))
    elif case == 'bad-directory':
        arm.load(base + p.directory_offset, b'Q')

    arm.load(tree_addr, tree)
    if case == 'dt-in-framebuffer':
        # Reject the firmware-reserved address before even reading the DT header.
        def forbid_read(uc, access, addr, size, value, user):
            raise AssertionError(('read firmware framebuffer', hex(addr), size))
        arm.u.hook_add(UC_HOOK_MEM_READ, forbid_read, begin=FB[0], end=FB[0]+FB[1]-1)
    # Populate both ends of the runtime initramfs with synthetic ABL handoff data.
    # Mapping these pages also makes unintended modifications observable.
    sentinels = []
    if p.initrd:
        start, size = p.initrd
        tag = b'ABL ramdisk'
        sentinels = [(start, tag[:min(len(tag), size)])]
        if size >= 64:
            sentinels.append((start+size-32, b'androidboot.slot_suffix=_b\n'))
        for addr, data in sentinels:
            arm.load(addr, data)
    arm.map(d['control_dtb'], DT_BYTES)
    pstate = {'el1t': 0x3c4, 'el2h': 0x3c9, 'el2t': 0x3c8, 'el3': 0x3cd}
    arm.u.reg_write(reg.UC_ARM64_REG_PSTATE, pstate.get(case, 0x3c5))
    modeled = {'el2h': (2, 0), 'el2t': (2, 0), 'el3': (3, 0),
               'mmu-enabled': (1, 1), 'dcache-enabled': (1, 4)}
    if case in modeled:
        arm.model_entry_registers(*modeled[case])
    x0 = tree_addr + int(case == 'unaligned-dtb')
    arm.u.reg_write(reg.UC_ARM64_REG_X0, x0)
    reject = arm.address('sheng_entry_rejected')
    after_fixups = arm.address('pie_fixup_done')
    reached = arm.run_until(base, {reject, after_fixups})
    prepared = 0
    if reached != reject:
        # Exercise the upstream save_boot_params and position-independent fixups
        # before calling the board validation routine, with MMIO never invoked.
        stack = base + 0x280000
        arm.u.reg_write(reg.UC_ARM64_REG_SP, stack)
        prev = arm.call('get_prev_bl_fdt_addr')
        assert prev == x0, (case, 'lost ABL register x0')
        if case == 'linux-load':
            prepared = arm.prepare_linux_board()
        else:
            prepared = arm.call('sheng_prepare_fdt', prev, base)
    assert bool(prepared) == valid, (case, 'unexpected acceptance', hex(prepared))
    target = 'refused'
    if valid:
        assert prepared == d['control_dtb']
        props = arm.prop_tree(prepared)
        for key, expected in [('sheng,android-image', base+d['android_offset']),
                              ('sheng,android-load', base),
                              ('sheng,android-fdt', tree_addr),
                              ('sheng,linux-fit', base+d['fit_offset'])]:
            assert props[('/chosen', key)] == U64.pack(expected), (case, key)
        assert props[('/chosen', 'sheng,android-sha256')].hex() == p.report['original_android_kernel_sha256']
        live = properties(tree)
        if ('/chosen', 'bootargs') in live:
            assert props[('/chosen', 'bootargs')] == live[('/chosen', 'bootargs')]
        assert props[('/chosen', 'sheng,linux-bootargs')] == properties(p.control)[('/chosen', 'sheng,linux-bootargs')]
        assert arm.read(base+d['fit_offset'], d['fit_bytes']) == p.fit
        target = 'prepared'
        if case in ('normal', 'corrupt-stock', 'linux-load'):
            # Run the linked ARM64 relocation routine, then execute the actual
            # Android choice's hash/copy helper from the relocated U-Boot.
            arena = d['uboot_arena_start']
            relocated = arena + 0x200000
            stack = arena + 0x1f0000
            arm.map(stack-0x20000, 0x20000)
            arm.map(relocated, max(p.symbols['__bss_end'], len(p.uboot)))
            arm.u.reg_write(reg.UC_ARM64_REG_SP, stack)
            arm.call('relocate_code', relocated)
            outputs = arena + 0x100000
            arm.load(outputs, bytes(16))
            original_front = arm.read(base, 256)
            if case == 'linux-load':
                arm.load_linux(relocated, prepared)
                target = 'linux-fit-decompressed-and-entry-verified'
            elif case == 'normal':
                arm.boot_android(relocated, prepared, tree_addr)
                assert arm.read(base, len(p.stock)) == p.stock
                target = 'stock-kernel-entry-with-live-fdt'
            else:
                status = arm.call('sheng_copy_android', prepared, outputs, outputs+8,
                                  code_base=relocated, timeout=60_000_000)
                assert status and arm.read(outputs, 16) == bytes(16)
                assert arm.read(base, 256) == original_front
                target = 'android-hash-refused'
    assert arm.read(tree_addr, len(tree)) == tree, (case, 'modified the incoming FDT')
    for address, sentinel in sentinels:
        assert arm.read(address, len(sentinel)) == sentinel, (case, 'modified the incoming initrd')
    return {'case': case, 'result': target, 'modeled_entry_registers': case in modeled}


def check(out, build):
    p = Package(out, build)
    cases = [*VALID, 'wrong-load', 'unaligned-load', 'el3', 'mmu-enabled', 'dcache-enabled', 'unaligned-dtb', 'bad-dtb', 'oversized-dtb',
             'foreign-board', 'changed-ram', 'new-reservation', 'dt-in-image', 'dt-in-control',
             'dt-in-linux', 'dt-in-arena', 'dt-in-framebuffer', 'bad-directory',
             'fit-out-of-bounds', 'aliased-components', 'corrupt-stock']
    if p.initrd:
        cases.extend(['initrd-in-control', 'initrd-in-image', 'initrd-in-tree',
                      'initrd-in-framebuffer', 'missing-initrd'])
    results = []
    for case in cases:
        result = one_case(p, case)
        print('PASS', case, result['result'], flush=True)
        results.append(result)
        gc.collect()
    (out/'qa.json').write_text(json.dumps({'image_sha256': p.report['image_sha256'],
                                          'cases': results, 'hardware_tested': False}, indent=2)+'\n')
    p.report['direct_entry_qa_passed'] = True
    (out/'report.json').write_text(json.dumps(p.report, indent=2)+'\n')
    print(f'PASS {len(results)} ARM64 cases. No OS boot or hardware execution.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory', type=Path, required=True)
    parser.add_argument('--u-boot-build', type=Path, default=DIRECT_BUILD,
                        help='Matching unstripped U-Boot build with symbols and generated headers')
    args = parser.parse_args()
    check(args.directory.resolve(), args.u_boot_build.resolve())
