// Read-only request mode for the same per-session executable as the KGSL sampler.
// The desktop owns stdin. Nothing is read while idle and no KGSL fd is acquired.
#include <dirent.h>
#include <stdlib.h>
#include <ctype.h>
#include <sys/wait.h>

static int read_value(const char *path, char *buf, size_t size) {
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    if (fd < 0) return 0;
    ssize_t n = read(fd, buf, size - 1);
    close(fd);
    if (n <= 0) return 0;
    while (n && isspace((unsigned char)buf[n - 1])) --n;
    buf[n] = 0;
    return n > 0;
}

static void cpu_values(const char *fields, unsigned cores) {
    char path[160], value[128];
    puts("@cpu");
    if (strchr(fields, 'F')) {
        for (unsigned i = 0; i < cores; ++i) {
            snprintf(path, sizeof(path), "/sys/devices/system/cpu/cpu%u/cpufreq/scaling_cur_freq", i);
            puts(read_value(path, value, sizeof(value)) ? value : "NA");
        }
    }
    puts("STAT");
    if (strpbrk(fields, "SK")) {
        FILE *f = fopen("/proc/stat", "r");
        if (f) {
            char line[512];
            while (fgets(line, sizeof(line), f) && !strncmp(line, "cpu", 3)) {
                fputs(line, stdout);
                if (!strchr(fields, 'K')) break;
            }
            fclose(f);
        }
    }
    if (!strchr(fields, 'L')) return;
    puts("@limits");
    int missing = 0;
    for (unsigned i = 0; i < cores; ++i) {
        snprintf(path, sizeof(path), "/sys/devices/system/cpu/cpu%u/cpufreq/scaling_max_freq", i);
        if (read_value(path, value, sizeof(value))) printf("CPU%u=%s\n", i, value);
        else missing = 1;
    }
    if (!missing) return;
    for (unsigned i = 0; i < cores; ++i) {
        char related[256];
        snprintf(path, sizeof(path), "/sys/devices/system/cpu/cpufreq/policy%u/scaling_max_freq", i);
        if (!read_value(path, value, sizeof(value))) continue;
        snprintf(path, sizeof(path), "/sys/devices/system/cpu/cpufreq/policy%u/related_cpus", i);
        if (!read_value(path, related, sizeof(related))) continue;
        for (char *p = strtok(related, " \t"); p; p = strtok(NULL, " \t")) {
            unsigned c = (unsigned)strtoul(p, NULL, 10);
            if (c < cores) printf("CPU_POLICY%u=%s\n", c, value);
        }
    }
}

// Keep PID, comm, utime, stime and the start time. No other process details
// need to cross ADB. A comm may contain spaces, right parentheses or newlines.
static void emit_ticks(const char *path) {
    char row[4096];
    if (!read_value(path, row, sizeof(row))) return;
    char *end = strrchr(row, ')');
    if (!end) return;
    for (char *c = row; c < end; ++c)
        if (*c == '\n' || *c == '\r') *c = ' ';
    *end++ = 0;
    char *token = strtok(end, " ");
    uint64_t ticks = 0;
    for (int k = 3; k <= 22 && token; ++k) {
        if (k == 14 || k == 15) ticks += strtoull(token, NULL, 10);
        if (k == 22) printf("%s) %" PRIu64 " %s\n", row, ticks, token);
        token = strtok(NULL, " ");
    }
}

static void process_values(const char *fields, unsigned pid) {
    char path[128];
    puts("@app");
    if (!pid) return;
    snprintf(path, sizeof(path), "/proc/%u/stat", pid);
    if (access(path, F_OK)) return;
    printf("APP_PID\n%u\n", pid);
    if (strchr(fields, 'A')) {
        puts("APP_STAT");
        emit_ticks(path);
    }
    snprintf(path, sizeof(path), "/proc/%u/status", pid);
    FILE *f = fopen(path, "r");
    if (f) {
        puts("APP_STATUS");
        char row[256];
        while (fgets(row, sizeof(row), f)) {
            if (!strncmp(row, "Threads:", 8) || !strncmp(row, "VmRSS:", 6) ||
                !strncmp(row, "VmSize:", 7)) fputs(row, stdout);
        }
        fclose(f);
    }
    if (!strchr(fields, 'T')) return;
    puts("APP_THREADS");
    snprintf(path, sizeof(path), "/proc/%u/task", pid);
    DIR *dir = opendir(path);
    if (!dir) return;
    struct dirent *entry;
    while (!stopped && (entry = readdir(dir))) {
        unsigned tid = (unsigned)strtoul(entry->d_name, NULL, 10);
        if (!tid) continue;
        snprintf(path, sizeof(path), "/proc/%u/task/%u/stat", pid, tid);
        emit_ticks(path);
    }
    closedir(dir);
}

static void gpu_values(const char *fields) {
    // Keep discovery and units in the desktop parser. For unsupported devices
    // the desktop probes the other devfreq and Mali nodes through the shell.
    const char *paths[] = {
        "/sys/kernel/gpu/gpu_clock", "/sys/class/kgsl/kgsl-3d0/clock_mhz",
        "/sys/class/kgsl/kgsl-3d0/gpuclk",
        "/sys/class/devfreq/5000000.qcom,kgsl-3d0/cur_freq",
        "/sys/class/devfreq/3d00000.qcom,kgsl-3d0/cur_freq",
        "/sys/kernel/gpu/gpu_busy", "/sys/class/kgsl/kgsl-3d0/gpu_busy_percentage",
        "/sys/class/kgsl/kgsl-3d0/devfreq/gpu_load", "/sys/class/kgsl/kgsl-3d0/gpubusy"
    };
    puts("@gpu");
    for (unsigned i = 0; i < LENGTH(paths); ++i) {
        if (!strchr(fields, i < 5 ? 'G' : 'U')) continue;
        char value[128];
        if (read_value(paths[i], value, sizeof(value))) printf("%s=%s\n", paths[i], value);
    }
}

static void thermal_values(void) {
    static struct { unsigned id; char name[80]; } sensors[256];
    static int count = -1;
    char path[128], value[80];
    puts("@thermal");
    if (count < 0) {
        count = 0;
        DIR *dir = opendir("/sys/class/thermal");
        if (!dir) return;
        struct dirent *entry;
        while (count < (int)LENGTH(sensors) && (entry = readdir(dir))) {
            unsigned id;
            if (sscanf(entry->d_name, "thermal_zone%u", &id) != 1) continue;
            snprintf(path, sizeof(path), "/sys/class/thermal/thermal_zone%u/type", id);
            if (!read_value(path, value, sizeof(value))) continue;
            if (strncasecmp(value, "cpu", 3) && strncasecmp(value, "gpu", 3) &&
                strncasecmp(value, "batt", 4)) continue;
            sensors[count].id = id;
            strcpy(sensors[count++].name, value);
        }
        closedir(dir);
    }
    for (int i = 0; i < count; ++i) {
        snprintf(path, sizeof(path), "/sys/class/thermal/thermal_zone%u/temp", sensors[i].id);
        if (read_value(path, value, sizeof(value)))
            printf("thermal_zone%u %s %s\n", sensors[i].id, sensors[i].name, value);
    }
}

static uint64_t system_ns(clockid_t clock) {
    struct timespec t;
    if (clock_gettime(clock, &t)) return 0;
    return (uint64_t)t.tv_sec * 1000000000u + t.tv_nsec;
}

// Only the two existing, read-only BatteryManager queries. No command text
// comes from the host. Keep charging state and voltage from the same dump.
static int battery_output(const char *txn) {
    // Execute directly instead of creating a shell on each sample.
    int pipefd[2];
    if (pipe(pipefd)) return 0;
    pid_t child = fork();
    if (!child) {
        close(STDIN_FILENO);
        close(pipefd[0]);
        if (dup2(pipefd[1], STDOUT_FILENO) < 0) _exit(126);
        close(pipefd[1]);
        if (txn)
            execl("/system/bin/service", "service", "call", "batteryproperties",
                  txn, "i32", "2", (char *)NULL);
        else
            execl("/system/bin/dumpsys", "dumpsys", "battery", (char *)NULL);
        _exit(127);
    }
    close(pipefd[1]);
    char buf[512];
    ssize_t n;
    do {
        n = read(pipefd[0], buf, sizeof(buf));
        if (n > 0) fwrite(buf, 1, (size_t)n, stdout);
    } while (n > 0 || (n < 0 && errno == EINTR));
    close(pipefd[0]);
    if (child < 0) return 0;
    int status;
    while (waitpid(child, &status, 0) < 0)
        if (errno != EINTR) return 0;
    return n == 0 && WIFEXITED(status) && !WEXITSTATUS(status);
}

static int serve_system(void) {
    puts("SYS2");
    fflush(stdout);
    struct pollfd input = {.fd = STDIN_FILENO, .events = POLLIN};
    char line[96], fields[16];
    unsigned pid, cores;
    while (!stopped && poll(&input, 1, 20000) > 0 && (input.revents & POLLIN)) {
        uint64_t due = 0;
        if (!fgets(line, sizeof(line), stdin) ||
            sscanf(line, "%15s %u %u %" SCNu64, fields, &cores, &pid, &due) < 3 ||
            !cores || cores > 256 || fields[strspn(fields, "FSKLATVGUHCBIJ")]) break;
        // Only the next request is armed. A pause or closed pipe cannot
        // leave an autonomous sampler running. Never wait for a stale epoch.
        uint64_t now = system_ns(CLOCK_BOOTTIME);
        if (due > now && due - now <= 1200000000ULL) {
            struct timespec at = {(time_t)(due / 1000000000), (long)(due % 1000000000)};
            while (!stopped && clock_nanosleep(CLOCK_BOOTTIME, TIMER_ABSTIME, &at, NULL) == EINTR) {}
        }
        if (stopped || poll(&input, 1, 0) > 0) break;  // Cancelled while asleep.
        uint64_t start = system_ns(CLOCK_BOOTTIME);
        uint64_t mono = system_ns(CLOCK_MONOTONIC);
        uint64_t real = system_ns(CLOCK_REALTIME);
        if (strpbrk(fields, "FSKL")) cpu_values(fields, cores);
        if (strpbrk(fields, "ATV")) process_values(fields, pid);
        uint64_t gpu = system_ns(CLOCK_BOOTTIME);
        if (strpbrk(fields, "GU")) gpu_values(fields);
        uint64_t thermal = system_ns(CLOCK_BOOTTIME);
        if (strchr(fields, 'H')) thermal_values();
        uint64_t power = system_ns(CLOCK_BOOTTIME);
        if (strpbrk(fields, "BIJ")) {
            puts("@battery");
            int ok = 1;
            if (strpbrk(fields, "IJ")) {
                ok = battery_output(strchr(fields, 'J') ? "3" : "1");
                power += (system_ns(CLOCK_BOOTTIME) - power) / 2;
                putchar('\n');
            }
            if (!battery_output(NULL) || !ok) puts("\n@battery_error");
            putchar('\n');
        }
        printf("@clock\n%" PRIu64 " %" PRIu64 " %" PRIu64 " %" PRIu64
               " %" PRIu64 " %" PRIu64 " %" PRIu64 "\n",
               start, mono, real, gpu, thermal, power, system_ns(CLOCK_BOOTTIME));
        puts("@end");
        if (fflush(stdout) || ferror(stdout)) break;
    }
    return 0;
}
