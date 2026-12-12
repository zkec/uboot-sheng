// SPDX-License-Identifier: GPL-2.0-or-later
/* Board-specific direct ABL handoff. Runs before U-Boot relocation, after the
 * private early stack has been established inside the loaded boot image. */
#include <asm/unaligned.h>
#include <linux/libfdt.h>
#include <linux/string.h>
#include <vsprintf.h>
#include "sheng_direct.h"

#define LIMIT_4G 0x100000000ULL
#define PAGE_2M 0x200000ULL
_Static_assert(sizeof(struct sheng_directory) == 200, "SHNGDIR1 layout");
_Static_assert(offsetof(struct sheng_directory, android_load) == 16, "Entry guard layout");
struct span { u64 addr, size; };

static const struct span framebuffer = { 0xb8000000, 0x2b00000 };

static bool valid(struct span s)
{
	return s.size && s.addr <= ~0ULL - s.size;
}

static bool overlap(struct span a, struct span b)
{
	return a.addr < b.addr + b.size && b.addr < a.addr + a.size;
}

static bool contained(struct span s, struct span outer)
{
	return valid(outer) && s.addr >= outer.addr &&
	       s.size <= outer.size && s.addr - outer.addr <= outer.size - s.size;
}

static bool equal_prop(const void *a, int an, const void *b, int bn, const char *name)
{
	int al, bl;
	const void *ap = fdt_getprop(a, an, name, &al);
	const void *bp = fdt_getprop(b, bn, name, &bl);
	return ap && bp && al == bl && !memcmp(ap, bp, al);
}

static bool cells64(const void *tree, int node)
{
	return fdt_address_cells(tree, node) == 2 && fdt_size_cells(tree, node) == 2;
}

static int memory_node(const void *tree)
{
	int node = -1, result = -1, depth = -1, len;
	const char *type;

	while ((node = fdt_next_node(tree, node, &depth)) >= 0) {
		type = fdt_getprop(tree, node, "device_type", &len);
		if (type && len == 7 && !memcmp(type, "memory", 7)) {
			if (depth != 1 || result >= 0)
				return -1;
			result = node;
		}
	}
	return result;
}

static bool in_ram(const void *tree, int memory, struct span area)
{
	int len, i;
	const u8 *banks = fdt_getprop(tree, memory, "reg", &len);

	if (!banks || len <= 0 || len > 24 * 16 || len % 16)
		return false;
	for (i = 0; i < len; i += 16) {
		struct span bank = { get_unaligned_be64(banks + i),
				     get_unaligned_be64(banks + i + 8) };
		if (contained(area, bank))
			return true;
	}
	return false;
}

static bool outside_reserved(const void *tree, struct span area)
{
	int count = fdt_num_mem_rsv(tree), root, node, len, i;
	const u8 *reg;

	if (count < 0 || count > 256)
		return false;
	for (i = 0; i < count; ++i) {
		struct span r;
		if (fdt_get_mem_rsv(tree, i, &r.addr, &r.size) || !valid(r) || overlap(area, r))
			return false;
	}
	root = fdt_path_offset(tree, "/reserved-memory");
	if (root < 0 || !cells64(tree, root))
		return false;
	if (fdt_getprop(tree, root, "ranges", &len) && len)
		return false;
	fdt_for_each_subnode(node, tree, root) {
		reg = fdt_getprop(tree, node, "reg", &len);
		if (!reg)
			continue; /* Dynamic reservations will be assigned by Linux. */
		if (len <= 0 || len % 16)
			return false;
		for (i = 0; i < len; i += 16) {
			struct span r = { get_unaligned_be64(reg + i),
					  get_unaligned_be64(reg + i + 8) };

			/* Xiaomi leaves empty demura placeholders in the live tree. */
			if (!r.addr && !r.size)
				continue;
			if (!valid(r) || overlap(area, r))
				return false;
		}
	}
	return true;
}

static bool same_reservations(const void *a, const void *b)
{
	int ar = fdt_path_offset(a, "/reserved-memory");
	int br = fdt_path_offset(b, "/reserved-memory");
	int n, m, count, i;
	char path[256];
	u64 aa, as, ba, bs;

	if (ar < 0 || br < 0)
		return false;
	fdt_for_each_subnode(n, a, ar) {
		if (fdt_get_path(a, n, path, sizeof(path)))
			return false;
		m = fdt_path_offset(b, path);
		if (m < 0 || (fdt_getprop(a, n, "reg", NULL) && !equal_prop(a, n, b, m, "reg")))
			return false;
	}
	count = fdt_num_mem_rsv(a);
	if (count < 0 || count > 256 || count != fdt_num_mem_rsv(b))
		return false;
	for (i = 0; i < count; ++i)
		if (fdt_get_mem_rsv(a, i, &aa, &as) || fdt_get_mem_rsv(b, i, &ba, &bs) ||
		    aa != ba || as != bs)
			return false;
	return true;
}

static bool android_ramdisk(const void *fdt, int chosen, struct span *r, bool required)
{
	int al, bl;
	const u8 *a = fdt_getprop(fdt, chosen, "linux,initrd-start", &al);
	const u8 *b = fdt_getprop(fdt, chosen, "linux,initrd-end", &bl);
	u64 end;

	if (!a && !b)
		return !required;
	if (!a || !b || al != 8 || bl != 8)
		return false;
	r->addr = get_unaligned_be64(a);
	end = get_unaligned_be64(b);
	if (end <= r->addr)
		return false;
	r->size = end - r->addr;
	return true;
}

static bool valid_directory(uintptr_t base, const struct sheng_directory *d, u64 total)
{
	struct span slots[] = {
		{ d->android_offset, d->android_bytes }, { d->fit_offset, d->fit_bytes },
		{ d->control_offset, d->control_bytes }, { d->reference_offset, d->reference_bytes }
	};
	u64 i, j, text_offset;
	const u8 *stock;

	if (memcmp(d->magic, "SHNGDIR1", 8) || d->total_size != total ||
	    d->android_load != base || d->android_requires_initrd > 1 ||
	    d->android_bytes < 64 || d->android_extent < d->android_bytes ||
	    d->android_extent > total || d->control_bytes > SHENG_FDT_SPACE - 65536 ||
	    d->reference_bytes > SHENG_FDT_SPACE || d->control_bytes < 40 ||
	    d->reference_bytes < 40 || d->fit_bytes < 40 || d->fit_bytes > 0x2000000)
		return false;
	for (i = 0; i < ARRAY_SIZE(slots); i++) {
		if (slots[i].addr < SHENG_DIRECTORY_OFFSET + sizeof(*d) ||
		    (slots[i].addr & 7) || !valid(slots[i]) ||
		    slots[i].addr + slots[i].size > total)
			return false;
		for (j = 0; j < i; j++)
			if (overlap(slots[i], slots[j]))
				return false;
	}
	stock = (const u8 *)(base + d->android_offset);
	text_offset = get_unaligned_le64(stock + 8);
	return !(d->android_offset & 4095) && !memcmp(stock + 56, "ARM\x64", 4) &&
	       get_unaligned_le64(stock + 16) == d->android_extent &&
	       text_offset == get_unaligned_le64((const u8 *)base + 8) &&
	       !((base ^ text_offset) & (PAGE_2M - 1));
}

static bool prop64(const void *fdt, int node, const char *key, u64 expected)
{
	int len;
	const u8 *p = fdt_getprop(fdt, node, key, &len);
	return p && len == 8 && get_unaligned_be64(p) == expected;
}

static bool hex_property(const void *tree, int node, const char *name, u64 value)
{
	int len;
	const char *p = fdt_getprop(tree, node, name, &len);
	char *end;

	return p && len >= 2 && len <= 17 && p[len - 1] == '\0' &&
	       simple_strtoull(p, &end, 16) == value && end == p + len - 1;
}

static bool load_addresses(const struct sheng_directory *d, const void *ctrl, const void *fit)
{
	int chosen = fdt_path_offset(ctrl, "/chosen"), len;
	int kernel = fdt_path_offset(fit, "/images/kernel");
	int ramdisk = fdt_path_offset(fit, "/images/ramdisk");
	const u8 *arena = fdt_getprop(ctrl, chosen, "sheng,uboot-arena", &len);
	int ramdisk_bytes, kernel_bytes;
	const u8 *compressed = fdt_getprop(fit, kernel, "data", &kernel_bytes);
	u64 bootm_low = min(d->linux_load, min(d->linux_dtb, d->linux_initrd));
	u64 bootm_end = max(d->linux_load + d->linux_capacity,
			    max(d->linux_dtb + SHENG_FDT_SPACE, d->linux_initrd + d->initrd_capacity));

	if (!fdt_getprop(fit, ramdisk, "data", &ramdisk_bytes) || ramdisk_bytes <= 0 ||
	    ramdisk_bytes != d->initrd_capacity || !compressed || kernel_bytes < 18 ||
	    get_unaligned_le32(compressed + kernel_bytes - 4) > d->linux_capacity)
		return false;

	return arena && len == 16 && get_unaligned_be64(arena) == d->uboot_arena_start &&
	       get_unaligned_be64(arena + 8) == d->uboot_arena_size &&
	       prop64(ctrl, chosen, "sheng,os-fdt", d->linux_dtb) &&
	       hex_property(ctrl, chosen, "sheng,bootm-low", bootm_low) &&
	       hex_property(ctrl, chosen, "sheng,bootm-size", bootm_end - bootm_low) &&
	       prop64(fit, kernel, "load", d->linux_load) &&
	       prop64(fit, kernel, "entry", d->linux_load) &&
	       prop64(fit, ramdisk, "load", d->linux_initrd);
}

static bool valid_map(const struct sheng_directory *d, const void *original,
		      const void *reference, const void *control, struct span initrd)
{
	struct span blob = { (uintptr_t)original, fdt_totalsize(original) };
	struct span area[] = {
		{d->android_load, d->total_size}, {d->control_dtb, SHENG_FDT_SPACE},
		{d->linux_dtb, SHENG_FDT_SPACE}, {d->linux_load, d->linux_capacity},
		{d->linux_initrd, d->initrd_capacity}, {d->uboot_arena_start, d->uboot_arena_size}
	};
	int sm = memory_node(original), rm = memory_node(reference), cm = memory_node(control);
	int i, j;

	if (sm < 0 || rm < 0 || cm < 0 || !cells64(original, 0) ||
	    !equal_prop(original, sm, reference, rm, "reg") ||
	    !equal_prop(original, sm, control, cm, "reg") ||
	    !equal_prop(original, 0, reference, 0, "compatible") ||
	    !equal_prop(original, 0, reference, 0, "qcom,board-id") ||
	    !equal_prop(original, 0, reference, 0, "qcom,msm-id") ||
	    !same_reservations(original, reference) || !same_reservations(reference, original) ||
	    !in_ram(original, sm, blob) || overlap(blob, framebuffer))
		return false;
	if (initrd.size && (!in_ram(original, sm, initrd) || overlap(initrd, blob) ||
			    overlap(initrd, framebuffer)))
		return false;
	if (d->uboot_arena_size < 0x8000000 || d->uboot_arena_size > 0x20000000 ||
	    ((d->uboot_arena_size | d->uboot_arena_start | d->linux_dtb) & (PAGE_2M - 1)))
		return false;
	for (i = 0; i < ARRAY_SIZE(area); i++) {
		if (!valid(area[i]) || (area[i].addr & 4095) || !in_ram(original, sm, area[i]) ||
		    !outside_reserved(original, area[i]) || !outside_reserved(control, area[i]) ||
		    overlap(area[i], blob) || (initrd.size && overlap(area[i], initrd)))
			return false;
		for (j = 0; j < i; j++)
			if (overlap(area[i], area[j]))
				return false;
	}
	return true;
}

void *sheng_prepare_fdt(const void *original, uintptr_t base)
{
	const struct sheng_directory *d;
	const void *reference, *template, *fit;
	void *control;
	struct span initrd = {0};
	u64 total, input = (uintptr_t)original;
	int chosen, len, reference_memory;
	const char *bootargs;

	if ((base & 4095) || base < 0x80000000 || base > LIMIT_4G - SHENG_DIRECTORY_OFFSET - 4096)
		return NULL;
	total = get_unaligned_le64((const u8 *)base + 16);
	if (total <= SHENG_DIRECTORY_OFFSET + sizeof(*d) || total > SHENG_MAX_BUNDLE ||
	    total > LIMIT_4G - base || (input & 7) || input < 0x80000000 ||
	    input > LIMIT_4G - SHENG_FDT_SPACE ||
	    overlap((struct span){input, SHENG_FDT_SPACE}, framebuffer) ||
	    overlap((struct span){input, SHENG_FDT_SPACE}, (struct span){base, total}))
		return NULL;
	d = (const struct sheng_directory *)(base + SHENG_DIRECTORY_OFFSET);
	if (!valid_directory(base, d, total))
		return NULL;
	reference = (const void *)(base + d->reference_offset);
	template = (const void *)(base + d->control_offset);
	fit = (const void *)(base + d->fit_offset);
	if (fdt_check_full(reference, d->reference_bytes) || fdt_check_full(template, d->control_bytes) ||
	    fdt_check_full(fit, d->fit_bytes) || !load_addresses(d, template, fit) ||
	    fdt_node_check_compatible(template, 0, "xiaomi,sheng"))
		return NULL;
	/* Bound both the header and the declared tree extent against the
	 * captured RAM banks before inspecting data at the incoming pointer. */
	reference_memory = memory_node(reference);
	if (reference_memory < 0 ||
	    !in_ram(reference, reference_memory, (struct span){input, 40}) ||
	    !outside_reserved(reference, (struct span){input, 40}) ||
	    fdt_check_header(original) || fdt_totalsize(original) > SHENG_FDT_SPACE ||
	    !in_ram(reference, reference_memory, (struct span){input, fdt_totalsize(original)}) ||
	    !outside_reserved(reference, (struct span){input, fdt_totalsize(original)}) ||
	    fdt_check_full(original, fdt_totalsize(original)))
		return NULL;
	chosen = fdt_path_offset(original, "/chosen");
	if (chosen < 0 || !android_ramdisk(original, chosen, &initrd, d->android_requires_initrd) ||
	    !valid_map(d, original, reference, template, initrd))
		return NULL;
	bootargs = fdt_getprop(original, chosen, "bootargs", &len);
	if (!bootargs || len < 1 || len > 8192 || bootargs[len - 1])
		return NULL;

	/* Only the separate, validated control destination is writable here. */
	control = (void *)(uintptr_t)d->control_dtb;
	if (fdt_open_into(template, control, SHENG_FDT_SPACE))
		return NULL;
	chosen = fdt_path_offset(control, "/chosen");
	if (chosen < 0 || fdt_setprop(control, chosen, "bootargs", bootargs, len) ||
	    fdt_setprop_u64(control, chosen, "sheng,android-image", base + d->android_offset) ||
	    fdt_setprop_u64(control, chosen, "sheng,android-load", base) ||
	    fdt_setprop_u64(control, chosen, "sheng,android-image-bytes", d->android_bytes) ||
	    fdt_setprop_u64(control, chosen, "sheng,android-fdt", input) ||
	    fdt_setprop_u64(control, chosen, "sheng,linux-fit", (uintptr_t)fit) ||
	    fdt_setprop(control, chosen, "sheng,android-sha256", d->android_sha256, 32) ||
	    fdt_pack(control))
		return NULL;
	return control;
}
