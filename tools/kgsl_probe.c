#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>
#include "kgsl_counters.h"

int main(void) {
    int fd = open("/dev/kgsl-3d0", O_RDWR);
    if (fd < 0) { printf("open: %s\n", strerror(errno)); return 1; }
    struct counter_get get = { .group = 10, .countable = 0 };
    if (ioctl(fd, KGSL_GET, &get) < 0) {
        printf("get SP_BUSY_CYCLES: %s\n", strerror(errno));
        close(fd);
        return 2;
    }
    struct counter_item item = { .group = 10, .countable = 0 };
    struct counter_read read = { .items = &item, .count = 1 };
    int read_failed = ioctl(fd, KGSL_READ, &read) < 0;
    if (read_failed) {
        printf("read: %s\n", strerror(errno));
    } else {
        printf("SP_BUSY_CYCLES=%llu\n", (unsigned long long)item.value);
    }
    struct counter_put put = { .group = 10, .countable = 0 };
    if (ioctl(fd, KGSL_PUT, &put) < 0) printf("put: %s\n", strerror(errno));
    close(fd);
    return read_failed ? 3 : 0;
}
