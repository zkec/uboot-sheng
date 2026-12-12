#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Fetch the pinned upstream source, apply the board patch, and build U-Boot."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
from common import ROOT,require,run,save_json,digest

COMMIT='5508406582f6f7120dce0c4b3059819a41788db2'
DIRECT_BUILD = ROOT / '.build/u-boot-direct'

def main(a):
    out = DIRECT_BUILD if a.direct else ROOT / '.build/u-boot'
    source = out.with_name(out.name + '-source')
    out.mkdir(parents=True, exist_ok=True)
    if not source.exists():
        if a.source:
            local = a.source.resolve()
            require(run(['git', '-C', local, 'cat-file', '-t', COMMIT]).strip() == 'commit',
                    'Local source does not contain the pinned revision')
            run(['git', 'clone', '--shared', '--no-checkout', '--', local, source], timeout=600)
            run(['git', '-C', source, 'checkout', '--detach', COMMIT], timeout=600)
        else:
            run(['git','clone','--depth','1','--branch','v2026.10',a.repository,source],timeout=600)
    require(run(['git','-C',source,'rev-parse','HEAD']).strip()==COMMIT,'Wrong U-Boot revision')
    patches = [ROOT / 'patches/0001-sheng-platform.patch']
    if a.direct:
        patches += [ROOT / 'patches/0002-sheng-direct-entry.patch',
                    ROOT / 'patches/0003-sheng-hall-input.patch']
    for patch in patches:
        check = subprocess.run(['git', '-C', source, 'apply', '--check', str(patch)], capture_output=True)
        if check.returncode == 0:
            run(['git', '-C', source, 'apply', patch])
        else:
            run(['git', '-C', source, 'apply', '--reverse', '--check', patch])
    for f in (ROOT/'src/sheng_menu').glob('*'):
        if f.is_file():shutil.copyfile(f,source/'cmd'/f.name)
    if a.direct:
        for f in (ROOT / 'src/sheng_direct').iterdir():
            shutil.copyfile(f, source / 'cmd' / f.name)
    ui=source/'cmd/sheng-menu-ui';ui.mkdir(exist_ok=True)
    for n in ['menu-art.h','menu-render.h']:shutil.copyfile(ROOT/'assets'/n,ui/n)
    (ui/'build-options.h').write_text('#define SHENG_MENU_SLOT_SWITCH '+str(int(a.experimental_slot_switch))+'\n')
    makefile=source/'cmd/Makefile';text=makefile.read_text();anchor='# SHENG-BOOT-MENU-BEGIN\n'
    end = '# SHENG-BOOT-MENU-END\n'
    objects = 'obj-y += sheng_android.o sheng_menu.o sheng_power.o'
    if a.direct:
        objects += ' sheng_direct.o sheng_entry.o'
    if anchor in text:
        before, after = text.split(anchor, 1)
        _, after = after.split(end, 1)
    else:
        before, after = text + '\n', ''
    makefile.write_text(before + anchor + objects + '\n' + end + after)
    environment = (ROOT / ('configs/sheng-direct.env' if a.direct else 'configs/sheng.env')).read_text()
    if not a.experimental_slot_switch:
        environment='\n'.join(line for line in environment.splitlines() if not line.startswith(('slotswitch=','bootmenu_5=')))+'\n'
    (source/'board/qualcomm/sheng-test.env').write_text(environment)
    config_path = out / '.config'
    if a.direct or not config_path.exists():
        shutil.copy2(ROOT / 'configs/sheng.config', config_path)
    if a.direct:
        run([source / 'scripts/config', '--file', config_path, '--enable', 'SHENG_DIRECT_MENU',
             '--disable', 'SAVE_PREV_BL_INITRAMFS_START_ADDR', '--disable', 'USB',
             '--disable', 'FASTBOOT', '--disable', 'QCOM_GENI',
             '--set-str', 'LOCALVERSION', '-sheng-direct'])
    env=dict(os.environ,SOURCE_DATE_EPOCH='0')
    base=['make','-C',source,'O='+str(out),'CROSS_COMPILE='+a.cross_compile]
    # Inherit the build log; compiler failures remain visible.
    subprocess.run([str(x) for x in base]+['olddefconfig'],env=env,check=True)
    config = config_path.read_text()
    forbidden = ['EFI_LOADER','FASTBOOT_FLASH','UFS','SCSI','DFU','CMD_USB_MASS_STORAGE']
    if a.direct:
        forbidden += ['FASTBOOT', 'USB', 'QCOM_GENI', 'SAVE_PREV_BL_INITRAMFS_START_ADDR']
        require(all('CONFIG_' + name + '=y' in config for name in
                    ('SHENG_DIRECT_MENU', 'SAVE_PREV_BL_FDT_ADDR', 'POSITION_INDEPENDENT',
                     'MMU_PGPROT', 'VIDEO_SIMPLE')),
                'Direct entry, ABL FDT capture, protected MMU mappings and video must be enabled')
    for name in forbidden:
        require('CONFIG_'+name+'=y' not in config,'Unexpected enabled U-Boot option: '+name)
    subprocess.run([str(x) for x in base]+['-j'+str(a.jobs)],env=env,check=True)
    manifest = {'commit': COMMIT, 'slot_switch': a.experimental_slot_switch,
                'u_boot_sha256': digest(out / 'u-boot-nodtb.bin'), 'config_sha256': digest(config_path),
                'patch_sha256': digest(patches[0])}
    if a.direct:
        manifest.update(device='sheng', direct_bundle_version=1,
                        patches_sha256={patch.name: digest(patch) for patch in patches})
    save_json(out / 'build-manifest.json', manifest)
    print('Built',out/'u-boot-nodtb.bin')

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--jobs',type=int,default=4)
    p.add_argument('--cross-compile',default='aarch64-linux-gnu-');p.add_argument('--repository',default='https://github.com/u-boot/u-boot.git')
    p.add_argument('--source', type=Path, help='Read the pinned revision from a local U-Boot repository')
    p.add_argument('--direct', action='store_true', help='Build U-Boot for direct ABL entry')
    p.add_argument('--experimental-slot-switch',action='store_true',help='Developer-only UI; requires the independently qualified helper initramfs and private profile')
    a=p.parse_args();require(1<=a.jobs<=128,'Invalid jobs');main(a)
