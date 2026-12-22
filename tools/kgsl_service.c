// Per-recording Adreno collector. The controlling ADB session owns stdin.
// No listener, background daemon or third-party components.
#include "kgsl_counters.h"
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <poll.h>
#include <signal.h>
#include <stdio.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

// KGSL group IDs and countables, not Perfetto metric IDs. See docs/ADRENO730.md.
struct event { const char *key; uint32_t group, event; };
static const struct event a650[] = {
    {"cp", 0, 0}, {"quads", 4, 8},
    {"vs_full", 10, 35}, {"vs_efu", 10, 34},
    {"fs_full", 10, 40}, {"fs_half", 10, 41}, {"fs_efu", 10, 39},
    {"requests", 9, 6}, {"misses", 9, 7},
    {"axi0", 13, 34}, {"axi1", 13, 35}, {"tp", 8, 4},
    {"cmp0", 26, 30}, {"cmp1", 26, 31},
    {"input_prims", 6, 6},  // TSE_INPUT_PRIM, before hardware clipping.
#ifdef MPM_CALIBRATE
    {"ccu", 26, 3}, {"cmp", 26, 7},
#endif
};
static const struct event a730[] = {
    {"always", 27, 0},  // ALWAYSON must be requested before the workload events.
    {"cp", 0, 0}, {"pixels", 10, 101},
    {"vs_full", 10, 35}, {"vs_efu", 10, 34},
    {"bv_vs_full", 49, 35}, {"bv_vs_efu", 49, 34},
    {"fs_full", 10, 40}, {"fs_half", 10, 41}, {"fs_efu", 10, 39},
    {"requests", 9, 6}, {"misses", 9, 7},
    {"bv_requests", 48, 6}, {"bv_misses", 48, 7},
    {"axi0", 13, 34}, {"axi1", 13, 35}, {"tp", 8, 4}, {"cmp", 26, 7},
    {"input_prims", 6, 6},
};
#define LENGTH(a) (sizeof(a) / sizeof((a)[0]))
enum { COUNT = LENGTH(a730) };
_Static_assert(LENGTH(a650) <= COUNT, "counter array too small");
static volatile sig_atomic_t stopped;

static void stop(int sig) {
    (void)sig;
    stopped = 1;
}

#include "system_sampler.h"

static int gpu_model(void) {
    FILE *f = fopen("/sys/class/kgsl/kgsl-3d0/gpu_model", "r");
    if (!f) return 0;
    char model[64] = {0};
    int ok = fscanf(f, "%63s", model) == 1;
    fclose(f);
    if (!ok || (model[9] && (model[9] != 'v' || !model[10] ||
        model[10 + strspn(model + 10, "0123456789")]))) return 0;
    if (!strncmp(model, "Adreno650", 9)) return 650;
    if (!strncmp(model, "Adreno730", 9)) return 730;
    return 0;
}

// Optional metadata. Never use this ceiling as an observed clock rate.
static int max_clock(uint64_t *hz) {
    FILE *f = fopen("/sys/class/kgsl/kgsl-3d0/max_gpuclk", "r");
    if (!f) return errno;
    int ok = fscanf(f, "%" SCNu64, hz) == 1;
    fclose(f);
    return ok ? 0 : EINVAL;
}

static const char switch_path[] = "/sys/class/kgsl/kgsl-3d0/perfcounter";

// -1 marks an unknown value or an operation that did not run. Preserve the
// original errno at each syscall, before close/readback can overwrite it.
static int switch_value(int *error) {
    int fd = open(switch_path, O_RDONLY | O_CLOEXEC);
    if (fd < 0) { *error = errno; return -1; }
    char buf[8];
    ssize_t n = read(fd, buf, sizeof(buf));
    *error = n < 0 ? errno : 0;
    close(fd);
    if (n > 0 && buf[n - 1] == '\n') --n;
    if (n == 1) {
        if (buf[0] == '1' || buf[0] == 'Y') return 1;
        if (buf[0] == '0' || buf[0] == 'N') return 0;
    }
    return -1;
}

static int set_perfcounter(int enable) {
    int before_errno, after_errno;
    int before = switch_value(&before_errno);
    int open_errno = -1, write_errno = -1, close_errno = -1;
    ssize_t written = -1;
    if (before != enable) {
        int fd = open(switch_path, O_WRONLY | O_CLOEXEC);
        open_errno = fd < 0 ? errno : 0;
        if (fd >= 0) {
            // The setting is device-wide. Only change a known initial state
            // so this session can undo its own change on shutdown.
            if (!enable || (before == 0 && !stopped)) {
                written = write(fd, enable ? "1" : "0", 1);
                write_errno = written < 0 ? errno : 0;
            }
            close_errno = close(fd) < 0 ? errno : 0;
        }
    }
    int after = switch_value(&after_errno);
    printf("perfcounter %s before=%d before_errno=%d open_errno=%d"
           " write_result=%zd write_errno=%d close_errno=%d after=%d after_errno=%d\n",
           enable ? "enable" : "restore", before, before_errno, open_errno,
           written, write_errno, close_errno, after, after_errno);
    return written == 1;
}

// Without arguments retain the all-events protocol used by the standalone
// probes. The desktop passes only event names from its two built-in tables.
static int requested(const char *key, int argc, char **argv) {
    if (argc == 1 || !strcmp(key, "always")) return 1;
    for (int i = 1; i < argc; ++i)
        if (!strcmp(key, argv[i])) return 1;
    return 0;
}

int main(int argc, char **argv) {
    signal(SIGPIPE, SIG_IGN);
    signal(SIGTERM, stop);
    signal(SIGINT, stop);
    signal(SIGHUP, stop);
    // Group up to eight A730 reads in one ADB write. Send the first
    // sample immediately so the owner can unlink the temporary executable.
    static char buffer[4096];
    setvbuf(stdout, buffer, _IOFBF, sizeof(buffer));
    puts("MPM");
    fflush(stdout);
    if (argc == 2 && !strcmp(argv[1], "--system")) return serve_system();
    int model = gpu_model();
    if (!model) { puts("error model 0"); return 1; }
    const struct event *events = model == 730 ? a730 : a650;
    unsigned length = model == 730 ? LENGTH(a730) : LENGTH(a650);
    uint64_t max_hz = 0;
    int max_errno = model == 730 ? max_clock(&max_hz) : 0;
    int fd = open("/dev/kgsl-3d0", O_RDWR | O_CLOEXEC);
    if (fd < 0) { printf("error open %d\n", errno); return 1; }
#ifdef MPM_COMPARE_A730
    // A separate short-lived comparison build only observes an enabled
    // session. Never write the switch owned by the reference recorder.
    int switch_errno = EINVAL;
    if (model != 730 || switch_value(&switch_errno) != 1) {
        printf("error switch %d\n", switch_errno);
        close(fd);
        return 1;
    }
    const int restore = 0;
    const int period_ms = 5;
#else
    int restore = model == 730 && !stopped && set_perfcounter(1);
    const int period_ms = 250;
#endif
    struct counter_item items[COUNT] = {0};
    const char *keys[COUNT];
    unsigned count = 0;
    // Intermediate A730 samples only need ALWAYSON and the paired GBIF
    // channels. Keep the full GET/PUT lifecycle on the original array.
    enum { TIMER, AXI0, AXI1, FAST_COUNT };
    struct counter_item fast[FAST_COUNT] = {0};
    int failure = 0;
    int errors[COUNT] = {0};
    for (unsigned i = 0; i < length && !stopped; ++i) {
        if (!requested(events[i].key, argc, argv)) continue;
#ifdef MPM_COMPARE_A730
        // Omit VS and cache events so this probe only shares the two
        // selected groups' counters, plus the time and alignment signals.
        if (events[i].group == 48 || events[i].group == 49 || events[i].group == 9 ||
            events[i].group == 6 ||
            events[i].group == 0 || (events[i].group == 10 && events[i].event < 39)) {
            errors[i] = ECANCELED;
            continue;
        }
#endif
        struct counter_get get = {.group = events[i].group, .countable = events[i].event};
        if (ioctl(fd, KGSL_GET, &get) < 0) {
            // One exhausted block must not prevent independent counters.
            errors[i] = errno;
            if (!failure) failure = errors[i];
            continue;
        }
        keys[count] = events[i].key;
        struct counter_item item = {get.group, get.countable, 0};
        items[count++] = item;
        if (get.group == 27 && get.countable == 0) fast[TIMER] = item;
        if (get.group == 13 && get.countable == 34) fast[AXI0] = item;
        if (get.group == 13 && get.countable == 35) fast[AXI1] = item;
    }
    if (model == 730 && !stopped) {
        // Report GET independently of READ, even when the first READ is denied.
        printf("init A730v1 max_hz=%" PRIu64 " max_errno=%d", max_hz, max_errno);
        for (unsigned i = 0; i < length; ++i)
            if (requested(events[i].key, argc, argv))
                printf(" %s=%d", events[i].key, errors[i]);
        putchar('\n');
    }
    struct counter_read request = {.items = items, .count = count};
    struct counter_read paired = {.items = fast, .count = FAST_COUNT};
    struct pollfd control = {.fd = STDIN_FILENO, .events = POLLIN};
    // On the tested A730, 250 ms gaps between reads regularly lose GBIF
    // state at idle. Keep full snapshots a quarter second apart, but take
    // four timestamped samples if both read channels are available.
    const unsigned batch = model == 730 && fast[AXI0].group && fast[AXI1].group &&
                           period_ms == 250 ? 4 : 1;
    // Two full snapshots per flush match the shortest UI interval (500 ms).
    // All other profiles, including the calibration probe, flush every read.
    const unsigned report_every = batch == 4 ? 8 : 1;
    const uint64_t step_ns = (uint64_t)period_ms * 1000000 / batch;
    uint64_t due = 0;
    unsigned sequence = 0;
    int result = 0, code = 0;
    const char *stage = NULL;
    if (!stopped && (!count || (model == 730 && !errors[0] && count == 1))) {
        stage = "get";
        code = failure;
        result = 2;
    }
    while (!result && !stopped) {
        // Without ALWAYSON, retain the original full snapshots at 16 Hz.
        int short_read = fast[TIMER].group && sequence % batch;
        if (ioctl(fd, KGSL_READ, short_read ? &paired : &request) < 0) {
            stage = "read";
            code = errno;
            result = 3;
            break;
        }
        struct timespec now;
        if (clock_gettime(CLOCK_BOOTTIME, &now)) {
            stage = "clock";
            code = errno;
            result = 4;
            break;
        }
        uint64_t ns = (uint64_t)now.tv_sec * 1000000000 + now.tv_nsec;
        if (short_read) {
            printf("axi %" PRIu64 " %" PRIu64 " %" PRIu64 " %" PRIu64 "\n",
                   ns, fast[TIMER].value, fast[AXI0].value, fast[AXI1].value);
        } else {
            printf("A%dv1 %" PRIu64, model, ns);
            for (unsigned j = 0; j < count; ++j)
                printf(" %s=%" PRIu64, keys[j], items[j].value);
            putchar('\n');
        }
        if (sequence++ % report_every == 0 && fflush(stdout)) break;
        int wait_ms = period_ms;
        if (batch > 1) {
            // Anchor to device time to avoid accumulating ioctl/poll delay.
            // After a long stall, rebase instead of issuing catch-up reads.
            if (!due || ns > due + step_ns / 2) due = ns;
            due += step_ns;
            wait_ms = (int)((due - ns + 999999) / 1000000);
        }
        // Stop on the first control byte, EOF, broken ADB channel or signal.
        if (ferror(stdout) || poll(&control, 1, wait_ms) != 0) break;
    }
    for (unsigned j = 0; j < count; ++j) {
        struct counter_put put = {.group = items[j].group, .countable = items[j].countable};
        ioctl(fd, KGSL_PUT, &put);
    }
    if (restore) set_perfcounter(0);
    close(fd);
    if (stage) printf("error %s %d\n", stage, code);
    return result;
}
