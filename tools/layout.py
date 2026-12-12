# SPDX-License-Identifier: GPL-3.0-only
"""Explicit, evidence-backed RAM plans. There is no default physical layout."""
import struct
from common import require
from fdt import properties

DT_BYTES = 0x200000
FB = (0xb8000000, 0x2b00000)
LIMIT = 1 << 64

def integer(value):
    require(isinstance(value, (int, str)) and not isinstance(value, bool), 'Address must be an integer or hexadecimal string')
    try:
        n = int(value, 0) if isinstance(value, str) else value
    except ValueError:
        raise ValueError('Invalid address') from None
    require(0 <= n < LIMIT, 'Address is out of range')
    return n

def interval(start, size):
    require(0 <= start < LIMIT and 0 < size < LIMIT and start + size <= LIMIT, 'Invalid memory interval')
    return start, size

def overlaps(a, b):
    return a[0] < b[0]+b[1] and b[0] < a[0]+a[1]

def contained(region, banks):
    return any(a <= region[0] and region[0]+region[1] <= a+n for a,n in banks)

def pairs(raw):
    require(raw and len(raw)%16 == 0, 'Only 64-bit address/size DT reg tuples are supported')
    return [interval(a,n) for a,n in struct.iter_unpack('>QQ',raw) if (a,n) != (0,0)]

def tree_ranges(data):
    props=properties(data)
    require(props.get(('/','#address-cells')) == struct.pack('>I',2) and
            props.get(('/','#size-cells')) == struct.pack('>I',2), 'Expected 64-bit root DT cells')
    memories=[p for (p,k),v in props.items() if k=='device_type' and v==b'memory\0']
    require(len(memories)==1, 'Exactly one populated memory node is supported')
    memory=memories[0];raw=props.get((memory,'reg'),b'')
    require(raw and len(raw)%16==0,'Malformed memory reg')
    entries=list(struct.iter_unpack('>QQ',raw))
    require(len(entries)<=24, 'Too many memory banks')
    banks=[interval(a,n) for a,n in entries if n]
    require(all(not overlaps(a,b) for i,a in enumerate(banks) for b in banks[i+1:]), 'Overlapping memory banks')
    reservations=[]
    if any(p.startswith('/reserved-memory/') for p,k in props):
        require(props.get(('/reserved-memory','#address-cells'))==struct.pack('>I',2) and
                props.get(('/reserved-memory','#size-cells'))==struct.pack('>I',2) and
                not props.get(('/reserved-memory','ranges'),b''), 'Unsupported reserved-memory bus')
        for (p,k),v in props.items():
            if p.startswith('/reserved-memory/') and p.count('/')==2 and k=='reg':
                reservations+=pairs(v)
    # The reservation block is independent of /reserved-memory.
    off=struct.unpack_from('>I',data,16)[0]
    total=struct.unpack_from('>I',data,4)[0]
    require(40<=off<total and off%8==0, 'Bad FDT reservation block')
    while off+16<=total:
        a,n=struct.unpack_from('>QQ',data,off);off+=16
        if a==n==0:break
        reservations.append(interval(a,n))
    else:require(False,'Unterminated FDT reservation block')
    return props,banks,reservations,memory

def initrd_range(props):
    values=[props.get(('/chosen','linux,initrd-'+key)) for key in ('start','end')]
    if values==[None,None]:return None
    require(all(v is not None and len(v)==8 for v in values),'Unsupported Android initrd pointer width')
    a,b=(struct.unpack('>Q',v)[0] for v in values)
    return interval(a,b-a)

def parse_plan(plan):
    require(plan.get('schema')==1 and plan.get('device')=='sheng','Need a schema-1 sheng RAM plan')
    keys=('android_load','control_dtb','linux_dtb','linux_load','linux_initrd','uboot_arena_start','uboot_arena_size')
    require(set(plan)==set(keys)|{'schema','device'},'Unknown or missing RAM-plan field')
    p={k:integer(plan[k]) for k in keys}
    require(all(p[k]%4096==0 for k in keys), 'RAM plan must use page-aligned addresses/sizes')
    require(0x8000000<=p['uboot_arena_size']<=0x20000000,'U-Boot needs an isolated arena of 128 MiB to 512 MiB')
    require(all(p[k]%0x200000==0 for k in ('linux_dtb','uboot_arena_start','uboot_arena_size')),
            'The Linux DTB and U-Boot arena must be 2 MiB aligned')
    return p

def validate(plan, android_dtb, linux_dtb, sizes):
    p = parse_plan(plan)
    ap,banks,ar,_=tree_ranges(android_dtb)
    lp,_,lr,_=tree_ranges(linux_dtb)
    require(b'xiaomi,sheng' in lp.get(('/','compatible'),b'').split(b'\0'), 'Native DTB is not sheng')
    # ABL's stock tree often names the Qualcomm reference platform, not Xiaomi.
    require(b'qcom,kalama' in ap.get(('/','compatible'),b'').split(b'\0'), 'Android DTB is not an SM8550 handoff')
    board = struct.pack('>II', 0x10008, 0)
    require(ap.get(('/','qcom,board-id'))==lp.get(('/','qcom,board-id'))==board and
            ap.get(('/','qcom,msm-id')), 'Need matching Sheng board and SoC IDs')
    for props,reservations in ((ap,ar),(lp,lr)):
        require(props.get(('/reserved-memory/splash_region','reg'))==struct.pack('>QQ',*FB),
                'Missing Sheng splash framebuffer reservation')
        require(not any(r!=FB and overlaps(r,FB) for r in reservations),'Framebuffer overlaps another firmware reservation')
    regions={
        'direct U-Boot image':interval(p['android_load'],sizes['wrapped']),
        'control DTB':interval(p['control_dtb'],DT_BYTES),
        'Linux DTB':interval(p['linux_dtb'],DT_BYTES),
        'Linux kernel':interval(p['linux_load'],sizes['linux']),
        'Linux initramfs':interval(p['linux_initrd'],sizes['initrd']),
        'U-Boot relocation/heap/stack':interval(p['uboot_arena_start'],p['uboot_arena_size'])}
    for name,region in regions.items():
        require(contained(region,banks),name+' is not inside reported Android RAM')
        require(not any(overlaps(region,x) for x in ar+lr),name+' overlaps firmware/native reserved memory')
    for i,(name,a) in enumerate(regions.items()):
        for name2,b in list(regions.items())[i+1:]:require(not overlaps(a,b),name+' overlaps '+name2)
    initrd=initrd_range(ap)
    if initrd:
        require(contained(initrd,banks),'Android initrd is not in RAM')
        require(not overlaps(initrd,FB),'Framebuffer overlaps Android ramdisk')
        require(not any(overlaps(initrd,r) for r in regions.values()),'Planned write overlaps Android ramdisk/bootconfig')
    require(p['android_load']<0x100000000 and p['android_load']+sizes['wrapped']<=0x100000000,'Direct boot image must be below 4 GiB')
