// SPDX-License-Identifier: GPL-2.0-or-later
/* Launch the unmodified stock kernel with the byte-for-byte live ABL FDT. */
#include <bootm.h>
#include <command.h>
#include <cpu_func.h>
#include <image.h>
#include <asm/global_data.h>
#include <asm/unaligned.h>
#include <linux/libfdt.h>
#include <u-boot/sha256.h>
#include "sheng_direct.h"

DECLARE_GLOBAL_DATA_PTR;

static int read_u64(const void *fdt, int node, const char *name, u64 *value)
{
	int len;
	const void *p = fdt_getprop(fdt, node, name, &len);

	if (!p || len != 8)
		return -EINVAL;
	*value = get_unaligned_be64(p);
	return 0;
}

/* The caller has relocated outside the combined image before calling here.
 * The source can overlap its original kernel address. All checks, including
 * the hash, finish before the old U-Boot staging region is overwritten. */
int sheng_copy_android(const void *control, uintptr_t *entry, const void **original)
{
	const struct sheng_directory *d;
	u64 image, target, fdt_addr, bytes, total;
	int node, len;
	const u8 *expected;
	u8 digest[SHA256_SUM_LEN];
	const void *fdt;

	node = fdt_path_offset(control, "/chosen");
	if (node < 0 || read_u64(control, node, "sheng,android-image", &image) ||
	    read_u64(control, node, "sheng,android-load", &target) ||
	    read_u64(control, node, "sheng,android-fdt", &fdt_addr) ||
	    read_u64(control, node, "sheng,android-image-bytes", &bytes))
		return -EINVAL;
	if ((target & 4095) || target < 0x80000000ULL ||
	    target > 0x100000000ULL - SHENG_DIRECTORY_OFFSET - 4096 ||
	    (fdt_addr & 7) || fdt_addr < 0x80000000ULL || fdt_addr > 0x100000000ULL - SHENG_FDT_SPACE)
		return -EINVAL;
	total = get_unaligned_le64((const u8 *)(uintptr_t)target + 16);
	if (total < SHENG_DIRECTORY_OFFSET + sizeof(*d) || total > SHENG_MAX_BUNDLE ||
	    total > 0x100000000ULL - target)
		return -EINVAL;
	d = (const void *)(uintptr_t)(target + SHENG_DIRECTORY_OFFSET);
	if (memcmp(d->magic, "SHNGDIR1", 8) || d->android_load != target ||
	    d->total_size != total || d->android_bytes != bytes || bytes < 64 ||
	    bytes > d->android_extent || d->android_extent > total ||
	    d->android_offset < SHENG_DIRECTORY_OFFSET + sizeof(*d) ||
	    d->android_offset > total - bytes || image != target + d->android_offset ||
	    (fdt_addr < target + total && fdt_addr + SHENG_FDT_SPACE > target))
		return -EINVAL;
	expected = fdt_getprop(control, node, "sheng,android-sha256", &len);
	if (!expected || len != SHA256_SUM_LEN || memcmp(expected, d->android_sha256, len))
		return -EINVAL;
	fdt = (const void *)(uintptr_t)fdt_addr;
	if (fdt_check_header(fdt) || fdt_totalsize(fdt) > SHENG_FDT_SPACE ||
	    fdt_check_full(fdt, fdt_totalsize(fdt)))
		return -EINVAL;
	sha256_csum_wd((const u8 *)(uintptr_t)image, bytes, digest, CHUNKSZ_SHA256);
	if (memcmp(digest, expected, sizeof(digest)))
		return -EINVAL;
	memmove((void *)(uintptr_t)target, (const void *)(uintptr_t)image, bytes);
	*entry = target;
	*original = fdt;
	return 0;
}

static int do_sheng_android(struct cmd_tbl *cmdtp, int flag, int argc, char *const argv[])
{
	struct bootm_headers handoff = { 0 };
	struct bootm_info bmi;
	const void *fdt;
	uintptr_t entry;

	if (!(gd->flags & GD_FLG_RELOC) || (gd->flags & GD_FLG_SKIP_RELOC) ||
	    sheng_copy_android(gd->fdt_blob, &entry, &fdt)) {
		puts("Android handoff validation failed.\n");
		return CMD_RET_FAILURE;
	}
	bootm_init(&bmi);
	bmi.images = &handoff;
	handoff.ep = entry;
	handoff.ft_addr = (void *)fdt;
	handoff.ft_len = fdt_totalsize(fdt);
	handoff.os.arch = IH_ARCH_ARM64;
	bootm_disable_interrupts();
	/* OS_GO performs device quiescence and cache/MMU teardown. OS_PREP
	 * would rewrite the exact tree and initrd handoff delivered by ABL. */
	do_bootm_linux(BOOTM_STATE_OS_GO, &bmi);
	panic("Android kernel returned");
}

U_BOOT_CMD(sheng_android, 1, 0, do_sheng_android,
	   "boot stock Android with the original ABL device tree", "");
