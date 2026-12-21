// Foreground launcher for Android's vendor Perfetto GPU counter producer.
// Mirrors the public start() interface used by AOSP gpu_counter_producer.
#include <dlfcn.h>
#include <stdio.h>

int main(void) {
    void *lib = dlopen("libgpudataproducer.so", RTLD_NOW | RTLD_GLOBAL);
    if (!lib)
        lib = dlopen("/vendor/lib64/libgpudataproducer.so", RTLD_NOW | RTLD_GLOBAL);
    if (!lib) {
        fprintf(stderr, "%s\n", dlerror());
        return 1;
    }
    void (*start)(void) = (void (*)(void))dlsym(lib, "start");
    if (!start) {
        fprintf(stderr, "%s\n", dlerror());
        return 2;
    }
    start();
    return 0;
}
