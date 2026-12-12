#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Manual prefix install/restore, preserving GPT, UFS state and boot B."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import time
from common import require,digest,save_json
from device import snapshot,same_device

def prefix_digest(image, original):
    """Hash the installed prefix together with the original partition tail."""
    result = hashlib.sha256()
    with image.open('rb') as source, original.open('rb') as partition:
        partition.seek(image.stat().st_size)
        for stream in (source, partition):
            for block in iter(lambda: stream.read(1024 * 1024), b''):
                result.update(block)
    return result.hexdigest()

def write_file(fd,source,limit):
    offset=0
    with open(source,'rb') as f:
        while b:=f.read(1024*1024):
            require(offset+len(b)<=limit,'Write exceeds approved extent')
            done=0
            while done<len(b):
                n=os.pwrite(fd,b[done:],offset+done);require(n>0,'Short boot write');done+=n
            offset+=len(b)
    os.fsync(fd)
    return offset

def transactional_write(node,target,expected,before_image,source_expected,limit):
    """Only boot A is opened writable; every reported write error restores it."""
    fd=os.open(node,os.O_RDWR|os.O_CLOEXEC)
    try:
        try:
            write_file(fd,target,limit)
            require(digest(node)==expected,'Full boot-A readback failed')
        except BaseException:
            write_file(fd,before_image,limit)
            require(digest(node)==source_expected,'ROLLBACK FAILED: keep the running session alive and use its backups')
            raise
    finally:os.close(fd)

def main(a):
    capture=a.capture.resolve();candidate=a.candidate.resolve()
    r=json.loads((candidate/'report.json').read_text())
    base=json.loads((capture/'capture.json').read_text())
    require(r['slot_switch_enabled'] is False, 'Use the normal menu for this installer')
    image=candidate/'selector.img'
    capacity=base['partitions']['boot_a']['bytes']
    require(0<image.stat().st_size==r['image_bytes']<=capacity,'Invalid candidate size')
    require(r['image_sha256']==digest(image),'Candidate image changed')
    for slot in 'ab':
        name = 'boot_' + slot
        backup = capture / (name + '.img')
        require(backup.stat().st_size == base['partitions'][name]['bytes'] and
                digest(backup) == base['firmware_hashes'][name], 'Recovery backup changed')
    original_a=base['firmware_hashes']['boot_a']
    if r.get('boot_mode') == 'direct-uboot':
        require(base.get('device') == r.get('device') == 'sheng' and r.get('synthetic') is False and
                r.get('installation_supported') is True and r.get('boot_capacity') == capacity,
                'Expected a direct Sheng build for this boot partition')
        require(r.get('direct_entry_qa_passed') is True, 'Run tools/verify_direct_arm64.py before installation')
        qa=json.loads((candidate/'qa.json').read_text())
        require(qa.get('image_sha256') == r['image_sha256'], 'ARM64 test report belongs to a different image')
        installed_a=prefix_digest(image, capture/'boot_a.img')
    else:
        require(not r.get('ram_only'), 'This candidate is for a one-time fastboot boot')
        require(r['source_capture_sha256']==digest(capture/'capture.json'),'Candidate belongs to another capture')
        require(r.get('wrapper_qa_passed') is True,'Run tools/verify_arm64.py before installation')
        require(r['original_android_boot_sha256']==original_a,'Android source is not the captured A image')
        installed_a=r['full_partition_sha256']
    source_a=installed_a if a.restore else original_a
    before=snapshot();same_device(before,base,source_a)
    if not (a.install or a.restore):
        print('Checks passed. Use --install after booting both systems with fastboot boot.');return
    operation=capture/'operations'/str(time.time_ns());operation.mkdir(parents=True,mode=0o700)
    preimage=operation/'boot_a_before.img'
    with open(before['partitions']['boot_a']['path'],'rb',buffering=0) as src,preimage.open('xb') as dst:
        shutil.copyfileobj(src,dst,1024*1024);dst.flush();os.fsync(dst.fileno())
    require(digest(preimage)==source_a,'Pre-write recovery copy failed')
    save_json(operation/'before.json',before)
    target=capture/'boot_a.img' if a.restore else image
    expected=original_a if a.restore else installed_a
    node=before['partitions']['boot_a']['path'];limit=capacity
    try:
        transactional_write(node,target,expected,preimage,source_a,limit)
        same_device(snapshot(),base,expected)
        save_json(operation/'result.json',{'operation':'restore' if a.restore else 'install','boot_a_sha256':expected,'boot_b_unchanged':True,'gpt_unchanged':True,'updater_installed':False})
    except BaseException:
        # Also roll back a failure detected by the complete post-write audit.
        fd=os.open(node,os.O_RDWR|os.O_CLOEXEC)
        try:write_file(fd,preimage,limit)
        finally:os.close(fd)
        require(digest(node)==source_a,'ROLLBACK FAILED; keep this session running')
        same_device(snapshot(),base,source_a)
        raise
    print('Boot A readback verified.')
    return operation

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--capture',type=Path,required=True);p.add_argument('--candidate',type=Path,required=True)
    g=p.add_mutually_exclusive_group();g.add_argument('--install',action='store_true');g.add_argument('--restore',action='store_true')
    main(p.parse_args())
