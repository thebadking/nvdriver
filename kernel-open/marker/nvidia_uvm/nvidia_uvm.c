// SPDX-License-Identifier: GPL-2.0
// Empty on purpose. NVIDIA's userspace looks for /sys/module/nvidia and /sys/module/nvidia_uvm before it opens a
// device, and on a machine without the stock driver neither exists: nvidia-smi then reports "GPU access blocked by
// the operating system". The driver here is nvidia_rs, so these two modules only carry the names.
#include <linux/module.h>
static int __init marker_init(void) { return 0; }
static void __exit marker_exit(void) { }
module_init(marker_init);
module_exit(marker_exit);
MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("Name marker for NVIDIA userspace; the driver is nvidia_rs");
