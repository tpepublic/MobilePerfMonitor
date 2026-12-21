// Query the performance interfaces advertised to our own offscreen contexts.
#include <EGL/egl.h>
#include <GLES2/gl2.h>
#include <stdio.h>
#include <string.h>
#include <vulkan/vulkan.h>

static void query_gles(EGLDisplay dpy, int version) {
    EGLint config_attrs[] = {EGL_SURFACE_TYPE, EGL_PBUFFER_BIT, EGL_RENDERABLE_TYPE,
                            version == 2 ? EGL_OPENGL_ES2_BIT : EGL_OPENGL_ES3_BIT, EGL_NONE};
    EGLConfig config;
    EGLint count;
    if (!eglChooseConfig(dpy, config_attrs, &config, 1, &count) || !count) return;
    EGLint pbuffer_attrs[] = {EGL_WIDTH, 4, EGL_HEIGHT, 4, EGL_NONE};
    EGLint attrs[] = {EGL_CONTEXT_CLIENT_VERSION, version, EGL_NONE};
    EGLSurface surface = eglCreatePbufferSurface(dpy, config, pbuffer_attrs);
    EGLContext ctx = eglCreateContext(dpy, config, EGL_NO_CONTEXT, attrs);
    if (surface && ctx && eglMakeCurrent(dpy, surface, surface, ctx)) {
        const char *ext = (const char *)glGetString(GL_EXTENSIONS);
        printf("GLES%d: %s\n", version, glGetString(GL_VERSION));
        printf("extensions:");
        while (ext && *ext) {
            size_t len = strcspn(ext, " ");
            if (len && len < 255) {
                char name[256];
                memcpy(name, ext, len);
                name[len] = 0;
                if (strstr(name, "perf") || strstr(name, "counter") || strstr(name, "timer_query"))
                    printf(" %s", name);
            }
            ext += len;
            ext += strspn(ext, " ");
        }
        putchar('\n');
        eglMakeCurrent(dpy, EGL_NO_SURFACE, EGL_NO_SURFACE, EGL_NO_CONTEXT);
    }
    if (ctx) eglDestroyContext(dpy, ctx);
    if (surface) eglDestroySurface(dpy, surface);
}

int main(void) {
    EGLDisplay display = eglGetDisplay(EGL_DEFAULT_DISPLAY);
    if (display != EGL_NO_DISPLAY && eglInitialize(display, NULL, NULL)) {
        query_gles(display, 2);
        query_gles(display, 3);
        eglTerminate(display);
    }
    VkInstance instance;
    VkInstanceCreateInfo ci = {.sType = VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO};
    if (vkCreateInstance(&ci, NULL, &instance) != VK_SUCCESS) return 1;
    uint32_t count = 1;
    VkPhysicalDevice gpu;
    VkResult result = vkEnumeratePhysicalDevices(instance, &count, &gpu);
    if (!count || (result != VK_SUCCESS && result != VK_INCOMPLETE)) return 2;
    VkPhysicalDeviceFeatures features;
    vkGetPhysicalDeviceFeatures(gpu, &features);
    VkExtensionProperties extensions[256];
    count = 256;
    if (vkEnumerateDeviceExtensionProperties(gpu, NULL, &count, extensions) != VK_SUCCESS)
        return 3;
    printf("Vulkan: %u extensions, pipelineStatisticsQuery=%u\n", count,
           features.pipelineStatisticsQuery);
    printf("extensions:");
    for (uint32_t i = 0; i < count; ++i) {
        const char *name = extensions[i].extensionName;
        if (strstr(name, "performance") || strstr(name, "counter") || strstr(name, "executable"))
            printf(" %s", name);
    }
    putchar('\n');
    vkDestroyInstance(instance, NULL);
    return 0;
}
