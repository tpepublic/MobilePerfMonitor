// Public KGSL performance counter ABI shared by the probe and service.
#pragma once
#include <stdint.h>
#include <sys/ioctl.h>

struct counter_get { uint32_t group, countable, lo, hi, pad; };
struct counter_put { uint32_t group, countable, pad[2]; };
struct counter_item { uint32_t group, countable; uint64_t value; };
struct counter_read { struct counter_item *items; uint32_t count, pad[2]; };

#define KGSL_GET _IOWR(0x09, 0x38, struct counter_get)
#define KGSL_PUT _IOW(0x09, 0x39, struct counter_put)
#define KGSL_READ _IOWR(0x09, 0x3B, struct counter_read)
