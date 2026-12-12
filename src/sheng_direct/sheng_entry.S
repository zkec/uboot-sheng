/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Called by U-Boot reset before using a stack or writing global state.
 * ABL entered _start with x0 = its own live Android FDT.
 */
.text
.globl sheng_entry_guard
sheng_entry_guard:
	mrs	x4, CurrentEL
	cmp	x4, #4
	b.eq	1f
	cmp	x4, #8
	b.ne	sheng_entry_rejected
	mrs	x4, sctlr_el2
	b	2f
1:	mrs	x4, sctlr_el1
2:	tbnz	x4, #0, sheng_entry_rejected
	tbnz	x4, #2, sheng_entry_rejected
	adr	x5, _start
	tst	x5, #0xfff
	b.ne	sheng_entry_rejected
	mov	x6, #0x80000000
	cmp	x5, x6
	b.lo	sheng_entry_rejected
	tst	x0, #7
	b.ne	sheng_entry_rejected
	cmp	x0, x6
	b.lo	sheng_entry_rejected
	ldr	x7, [x5, #16]		/* declared extent in native ARM64 Image header */
	cmp	x7, #0x300000
	b.ls	sheng_entry_rejected
	mov	x8, #0x6000000
	cmp	x7, x8
	b.hi	sheng_entry_rejected
	adds	x7, x7, x5
	b.cs	sheng_entry_rejected
	mov	x8, #0x100000000
	cmp	x7, x8
	b.hi	sheng_entry_rejected
	adds	x9, x0, #0x200000	/* maximum incoming FDT inspection window */
	b.cs	sheng_entry_rejected
	cmp	x9, x8
	b.hi	sheng_entry_rejected
	cmp	x0, x7
	b.hs	3f
	cmp	x9, x5
	b.hi	sheng_entry_rejected
3:	add	x10, x5, #0x300000
	add	x11, x10, #200
	cmp	x11, x7
	b.hi	sheng_entry_rejected
	ldr	x11, [x10, #16]		/* directory.android_load */
	cmp	x5, x11
	b.ne	sheng_entry_rejected
	b	save_boot_params	/* upstream saves original x0 */
.globl sheng_entry_rejected
sheng_entry_rejected:
	wfe
	b	sheng_entry_rejected
