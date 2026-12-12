// SPDX-License-Identifier: GPL-2.0-or-later
#ifndef SHENG_DIRECT_H
#define SHENG_DIRECT_H

#include <linux/types.h>

/* Little-endian ARM64. Offsets are relative to the first U-Boot instruction. */
#define SHENG_DIRECTORY_OFFSET 0x300000UL
#define SHENG_MAX_BUNDLE 0x6000000UL
#define SHENG_FDT_SPACE 0x200000UL
struct sheng_directory {
	char magic[8];
	u64 total_size, android_load, android_offset, android_bytes, android_extent;
	u64 control_offset, control_bytes, reference_offset, reference_bytes;
	u64 fit_offset, fit_bytes, control_dtb, linux_dtb;
	u64 linux_load, linux_capacity, linux_initrd, initrd_capacity;
	u64 uboot_arena_start, uboot_arena_size, android_requires_initrd;
	u8 android_sha256[32];
};

void *sheng_prepare_fdt(const void *input, uintptr_t image_base);
int sheng_copy_android(const void *control, uintptr_t *entry, const void **original);
#endif
