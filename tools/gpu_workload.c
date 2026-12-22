// Small, bounded, offscreen Vulkan control workload for checking Android GPU
// counter availability. Pipeline statistics describe only our own draws.
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#include <vulkan/vulkan.h>

#define CHECK(call) do { VkResult rc = (call); if (rc != VK_SUCCESS) { \
    fprintf(stderr, "line %d: %s returned %d\n", __LINE__, #call, rc); exit(1); } } while (0)
static uint32_t side = 512;
enum { SHADER, TEXTURE, COLOR, EFU, ALU, HALF_ALU };
static uint32_t mode;
static const uint32_t vert[] =
#include "gpu_workload.vert.inc"
;
static const uint32_t frag[] =
#include "gpu_workload.frag.inc"
;

static VkDevice device;
static VkPhysicalDevice gpu;
static const VkImageSubresourceRange color_range = {VK_IMAGE_ASPECT_COLOR_BIT, 0, 1, 0, 1};
typedef struct { VkImage img; VkDeviceMemory memory; VkImageView view; } Target;

static double now(void) {
    struct timespec t;
    clock_gettime(CLOCK_BOOTTIME, &t);
    return t.tv_sec + 1e-9 * t.tv_nsec;
}

static void make_target(Target *t, VkImageUsageFlags usage) {
    VkImageCreateInfo ci = {
        .sType = VK_STRUCTURE_TYPE_IMAGE_CREATE_INFO, .imageType = VK_IMAGE_TYPE_2D,
        .format = VK_FORMAT_R8G8B8A8_UNORM, .extent = {side, side, 1}, .mipLevels = 1,
        .arrayLayers = 1, .samples = VK_SAMPLE_COUNT_1_BIT, .usage = usage};
    CHECK(vkCreateImage(device, &ci, NULL, &t->img));
    VkMemoryRequirements req;
    VkPhysicalDeviceMemoryProperties mp;
    vkGetImageMemoryRequirements(device, t->img, &req);
    vkGetPhysicalDeviceMemoryProperties(gpu, &mp);
    uint32_t type = 0;
    while (type < mp.memoryTypeCount && (!(req.memoryTypeBits & (1u << type)) ||
           !(mp.memoryTypes[type].propertyFlags & VK_MEMORY_PROPERTY_DEVICE_LOCAL_BIT))) ++type;
    if (type == mp.memoryTypeCount) exit(2);
    VkMemoryAllocateInfo alloc = {.sType = VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO,
                                   .allocationSize = req.size, .memoryTypeIndex = type};
    CHECK(vkAllocateMemory(device, &alloc, NULL, &t->memory));
    CHECK(vkBindImageMemory(device, t->img, t->memory, 0));
    VkImageViewCreateInfo vi = {.sType = VK_STRUCTURE_TYPE_IMAGE_VIEW_CREATE_INFO,
        .image = t->img, .format = ci.format, .viewType = VK_IMAGE_VIEW_TYPE_2D,
        .subresourceRange = color_range};
    CHECK(vkCreateImageView(device, &vi, NULL, &t->view));
}

static void free_target(Target *t) {
    vkDestroyImageView(device, t->view, NULL);
    vkDestroyImage(device, t->img, NULL);
    vkFreeMemory(device, t->memory, NULL);
}

static VkPipeline pipeline(VkPipelineLayout layout, VkRenderPass pass) {
    VkSpecializationMapEntry entry = {0, 0, sizeof(mode)};
    VkSpecializationInfo spec = {1, &entry, sizeof(mode), &mode};
    VkShaderModuleCreateInfo shader = {.sType = VK_STRUCTURE_TYPE_SHADER_MODULE_CREATE_INFO,
                                         .codeSize = sizeof(vert), .pCode = vert};
    VkPipelineShaderStageCreateInfo stages[] = {
        {.sType = VK_STRUCTURE_TYPE_PIPELINE_SHADER_STAGE_CREATE_INFO,
         .stage = VK_SHADER_STAGE_VERTEX_BIT, .pName = "main"},
        {.sType = VK_STRUCTURE_TYPE_PIPELINE_SHADER_STAGE_CREATE_INFO,
         .stage = VK_SHADER_STAGE_FRAGMENT_BIT, .pName = "main", .pSpecializationInfo = &spec}};
    CHECK(vkCreateShaderModule(device, &shader, NULL, &stages[0].module));
    shader.pCode = frag;
    shader.codeSize = sizeof(frag);
    CHECK(vkCreateShaderModule(device, &shader, NULL, &stages[1].module));
    VkPipelineVertexInputStateCreateInfo vin = {
        .sType = VK_STRUCTURE_TYPE_PIPELINE_VERTEX_INPUT_STATE_CREATE_INFO};
    VkPipelineInputAssemblyStateCreateInfo ia = {
        .sType = VK_STRUCTURE_TYPE_PIPELINE_INPUT_ASSEMBLY_STATE_CREATE_INFO,
        .topology = VK_PRIMITIVE_TOPOLOGY_TRIANGLE_LIST};
    VkViewport vp = {0, 0, side, side, 0, 1};
    VkRect2D area = {{0, 0}, {side, side}};
    VkPipelineViewportStateCreateInfo viewport = {
        .sType = VK_STRUCTURE_TYPE_PIPELINE_VIEWPORT_STATE_CREATE_INFO,
        .viewportCount = 1, .pViewports = &vp, .scissorCount = 1, .pScissors = &area};
    VkPipelineRasterizationStateCreateInfo raster = {
        .sType = VK_STRUCTURE_TYPE_PIPELINE_RASTERIZATION_STATE_CREATE_INFO, .lineWidth = 1};
    VkPipelineMultisampleStateCreateInfo ms = {
        .sType = VK_STRUCTURE_TYPE_PIPELINE_MULTISAMPLE_STATE_CREATE_INFO,
        .rasterizationSamples = VK_SAMPLE_COUNT_1_BIT};
    VkPipelineColorBlendAttachmentState output = {.colorWriteMask = mode == COLOR ? 1 : 0xf,
        .blendEnable = VK_TRUE, .srcColorBlendFactor = VK_BLEND_FACTOR_ONE,
        .dstColorBlendFactor = VK_BLEND_FACTOR_ONE_MINUS_SRC_ALPHA,
        .srcAlphaBlendFactor = VK_BLEND_FACTOR_ONE};
    VkPipelineColorBlendStateCreateInfo blend = {
        .sType = VK_STRUCTURE_TYPE_PIPELINE_COLOR_BLEND_STATE_CREATE_INFO,
        .attachmentCount = 1, .pAttachments = &output};
    VkGraphicsPipelineCreateInfo ci = {.sType = VK_STRUCTURE_TYPE_GRAPHICS_PIPELINE_CREATE_INFO,
        .stageCount = 2, .pStages = stages, .pVertexInputState = &vin, .pInputAssemblyState = &ia,
        .pViewportState = &viewport, .pRasterizationState = &raster, .pMultisampleState = &ms,
        .pColorBlendState = &blend, .layout = layout, .renderPass = pass};
    VkPipeline result;
    CHECK(vkCreateGraphicsPipelines(device, VK_NULL_HANDLE, 1, &ci, NULL, &result));
    for (int i = 0; i < 2; i++) vkDestroyShaderModule(device, stages[i].module, NULL);
    return result;
}

// Upload once, before the timed loop. Varying only alpha makes the second
// texture compressible. COLOR reads the attachment without sampling a texture.
static void upload(VkQueue queue, VkCommandPool pool, VkCommandBuffer cmd,
                   VkImage texture, VkImage target, int compressible) {
    VkBuffer buffer;
    VkBufferCreateInfo ci = {.sType = VK_STRUCTURE_TYPE_BUFFER_CREATE_INFO,
        .size = side * side * 4, .usage = VK_BUFFER_USAGE_TRANSFER_SRC_BIT};
    CHECK(vkCreateBuffer(device, &ci, NULL, &buffer));
    VkMemoryRequirements req;
    VkPhysicalDeviceMemoryProperties mp;
    vkGetBufferMemoryRequirements(device, buffer, &req);
    vkGetPhysicalDeviceMemoryProperties(gpu, &mp);
    uint32_t type = 0;
    VkMemoryPropertyFlags flags = VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT | VK_MEMORY_PROPERTY_HOST_COHERENT_BIT;
    while (type < mp.memoryTypeCount && (!(req.memoryTypeBits & (1u << type)) ||
           (mp.memoryTypes[type].propertyFlags & flags) != flags)) ++type;
    if (type == mp.memoryTypeCount) exit(6);
    VkMemoryAllocateInfo alloc = {.sType = VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO,
        .allocationSize = req.size, .memoryTypeIndex = type};
    VkDeviceMemory memory;
    CHECK(vkAllocateMemory(device, &alloc, NULL, &memory));
    CHECK(vkBindBufferMemory(device, buffer, memory, 0));
    void *ptr;
    CHECK(vkMapMemory(device, memory, 0, VK_WHOLE_SIZE, 0, &ptr));
    uint32_t seed = 1;
    for (uint32_t i = 0; i < side * side; ++i) {
        seed = seed * 1664525u + 1013904223u;
        ((uint32_t *)ptr)[i] = compressible ? seed & 0xff000000u : seed;
    }
    vkUnmapMemory(device, memory);
    VkCommandBufferBeginInfo begin = {.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO};
    CHECK(vkBeginCommandBuffer(cmd, &begin));
    VkBufferImageCopy region = {.imageSubresource = {VK_IMAGE_ASPECT_COLOR_BIT, 0, 0, 1},
                                 .imageExtent = {side, side, 1}};
    for (int color = 0; color <= (mode == COLOR); ++color) {
        VkImageMemoryBarrier barrier = {.sType = VK_STRUCTURE_TYPE_IMAGE_MEMORY_BARRIER,
            .oldLayout = VK_IMAGE_LAYOUT_UNDEFINED, .newLayout = VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL,
            .srcQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED, .dstQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED,
            .image = color ? target : texture, .subresourceRange = color_range,
            .dstAccessMask = VK_ACCESS_TRANSFER_WRITE_BIT};
        vkCmdPipelineBarrier(cmd, VK_PIPELINE_STAGE_TOP_OF_PIPE_BIT, VK_PIPELINE_STAGE_TRANSFER_BIT,
                             0, 0, NULL, 0, NULL, 1, &barrier);
        vkCmdCopyBufferToImage(cmd, buffer, barrier.image, barrier.newLayout, 1, &region);
        barrier.oldLayout = barrier.newLayout;
        barrier.newLayout = color ? VK_IMAGE_LAYOUT_COLOR_ATTACHMENT_OPTIMAL : VK_IMAGE_LAYOUT_SHADER_READ_ONLY_OPTIMAL;
        barrier.srcAccessMask = VK_ACCESS_TRANSFER_WRITE_BIT;
        barrier.dstAccessMask = color ? VK_ACCESS_COLOR_ATTACHMENT_READ_BIT | VK_ACCESS_COLOR_ATTACHMENT_WRITE_BIT
                                      : VK_ACCESS_SHADER_READ_BIT;
        vkCmdPipelineBarrier(cmd, VK_PIPELINE_STAGE_TRANSFER_BIT,
                             color ? VK_PIPELINE_STAGE_COLOR_ATTACHMENT_OUTPUT_BIT : VK_PIPELINE_STAGE_FRAGMENT_SHADER_BIT,
                             0, 0, NULL, 0, NULL, 1, &barrier);
    }
    CHECK(vkEndCommandBuffer(cmd));
    VkSubmitInfo submit = {.sType = VK_STRUCTURE_TYPE_SUBMIT_INFO,
                           .commandBufferCount = 1, .pCommandBuffers = &cmd};
    CHECK(vkQueueSubmit(queue, 1, &submit, VK_NULL_HANDLE));
    CHECK(vkQueueWaitIdle(queue));
    CHECK(vkResetCommandPool(device, pool, 0));
    vkDestroyBuffer(device, buffer, NULL);
    vkFreeMemory(device, memory, NULL);
}

int main(int argc, char **argv) {
    const int seconds = argc > 1 ? atoi(argv[1]) : 4;
    const int stats = argc > 2 && !strcmp(argv[2], "stats");
    const int compressible = argc > 2 && !strcmp(argv[2], "compressed");
    if (compressible || (argc > 2 && !strcmp(argv[2], "texture"))) mode = TEXTURE;
    if (argc > 2 && !strcmp(argv[2], "color")) mode = COLOR;
    if (argc > 2 && !strcmp(argv[2], "efu")) mode = EFU;
    if (argc > 2 && !strcmp(argv[2], "alu")) mode = ALU;
    if (argc > 2 && !strcmp(argv[2], "half")) mode = HALF_ALU;
    if (mode == TEXTURE || mode == COLOR) side = 2048;
    const int layers = argc > 3 ? atoi(argv[3]) : 3;
    if (seconds < 1 || seconds > 15 || layers < 1 || layers > 8) return 2;
    VkInstance inst;
    VkInstanceCreateInfo instance = {.sType = VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO};
    CHECK(vkCreateInstance(&instance, NULL, &inst));
    uint32_t count = 1;
    VkResult rc = vkEnumeratePhysicalDevices(inst, &count, &gpu);
    if (!count || (rc != VK_SUCCESS && rc != VK_INCOMPLETE)) return 3;
    VkPhysicalDeviceFeatures f;
    VkPhysicalDeviceProperties props;
    vkGetPhysicalDeviceFeatures(gpu, &f);
    vkGetPhysicalDeviceProperties(gpu, &props);
    printf("gpu=%s pipeline_stats=%u query=%d layers=%d\n", props.deviceName,
           f.pipelineStatisticsQuery, stats, layers);
    if (stats && !f.pipelineStatisticsQuery) return 4;
    VkQueueFamilyProperties queues[16];
    count = 16;
    vkGetPhysicalDeviceQueueFamilyProperties(gpu, &count, queues);
    uint32_t family = 0;
    while (family < count && !(queues[family].queueFlags & VK_QUEUE_GRAPHICS_BIT)) ++family;
    if (family == count) return 5;
    float priority = 0.5f;
    VkDeviceQueueCreateInfo qci = {.sType = VK_STRUCTURE_TYPE_DEVICE_QUEUE_CREATE_INFO,
        .queueFamilyIndex = family, .queueCount = 1, .pQueuePriorities = &priority};
    VkPhysicalDeviceFeatures enabled = {.pipelineStatisticsQuery = stats};
    VkDeviceCreateInfo dc = {.sType = VK_STRUCTURE_TYPE_DEVICE_CREATE_INFO,
        .queueCreateInfoCount = 1, .pQueueCreateInfos = &qci, .pEnabledFeatures = &enabled};
    CHECK(vkCreateDevice(gpu, &dc, NULL, &device));
    VkQueue queue;
    vkGetDeviceQueue(device, family, 0, &queue);
    Target texture, target;
    make_target(&texture, VK_IMAGE_USAGE_TRANSFER_DST_BIT | VK_IMAGE_USAGE_SAMPLED_BIT);
    make_target(&target, VK_IMAGE_USAGE_COLOR_ATTACHMENT_BIT |
                (mode == COLOR ? VK_IMAGE_USAGE_TRANSFER_DST_BIT : 0));
    VkSampler sampler;
    VkSamplerCreateInfo sci = {.sType = VK_STRUCTURE_TYPE_SAMPLER_CREATE_INFO};
    CHECK(vkCreateSampler(device, &sci, NULL, &sampler));
    VkDescriptorSetLayoutBinding binding = {0, VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER,
                                            1, VK_SHADER_STAGE_FRAGMENT_BIT, NULL};
    VkDescriptorSetLayoutCreateInfo dli = {.sType = VK_STRUCTURE_TYPE_DESCRIPTOR_SET_LAYOUT_CREATE_INFO,
                                           .bindingCount = 1, .pBindings = &binding};
    VkDescriptorSetLayout dlayout;
    CHECK(vkCreateDescriptorSetLayout(device, &dli, NULL, &dlayout));
    VkDescriptorPoolSize capacity = {binding.descriptorType, 1};
    VkDescriptorPoolCreateInfo dpi = {.sType = VK_STRUCTURE_TYPE_DESCRIPTOR_POOL_CREATE_INFO,
        .maxSets = 1, .poolSizeCount = 1, .pPoolSizes = &capacity};
    VkDescriptorPool pool;
    CHECK(vkCreateDescriptorPool(device, &dpi, NULL, &pool));
    VkDescriptorSetAllocateInfo dai = {.sType = VK_STRUCTURE_TYPE_DESCRIPTOR_SET_ALLOCATE_INFO,
        .descriptorPool = pool, .descriptorSetCount = 1, .pSetLayouts = &dlayout};
    VkDescriptorSet set;
    CHECK(vkAllocateDescriptorSets(device, &dai, &set));
    VkDescriptorImageInfo image = {sampler, texture.view, VK_IMAGE_LAYOUT_SHADER_READ_ONLY_OPTIMAL};
    VkWriteDescriptorSet update = {.sType = VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET,
        .dstSet = set, .descriptorType = binding.descriptorType, .descriptorCount = 1,
        .pImageInfo = &image};
    vkUpdateDescriptorSets(device, 1, &update, 0, NULL);
    VkPipelineLayout layout;
    VkPipelineLayoutCreateInfo pl = {.sType = VK_STRUCTURE_TYPE_PIPELINE_LAYOUT_CREATE_INFO,
                                      .setLayoutCount = 1, .pSetLayouts = &dlayout};
    CHECK(vkCreatePipelineLayout(device, &pl, NULL, &layout));
    VkAttachmentDescription att = {.format = VK_FORMAT_R8G8B8A8_UNORM,
        .samples = VK_SAMPLE_COUNT_1_BIT, .loadOp = VK_ATTACHMENT_LOAD_OP_CLEAR,
        .storeOp = VK_ATTACHMENT_STORE_OP_STORE, .finalLayout = VK_IMAGE_LAYOUT_COLOR_ATTACHMENT_OPTIMAL};
    if (mode == COLOR) {
        att.loadOp = VK_ATTACHMENT_LOAD_OP_LOAD;
        att.initialLayout = att.finalLayout;
    }
    VkAttachmentReference ref = {0, att.finalLayout};
    VkSubpassDescription subpass = {.pipelineBindPoint = VK_PIPELINE_BIND_POINT_GRAPHICS,
                                     .colorAttachmentCount = 1, .pColorAttachments = &ref};
    VkRenderPassCreateInfo rp = {.sType = VK_STRUCTURE_TYPE_RENDER_PASS_CREATE_INFO,
        .attachmentCount = 1, .pAttachments = &att, .subpassCount = 1, .pSubpasses = &subpass};
    VkRenderPass pass;
    CHECK(vkCreateRenderPass(device, &rp, NULL, &pass));
    VkFramebufferCreateInfo fb = {.sType = VK_STRUCTURE_TYPE_FRAMEBUFFER_CREATE_INFO,
        .renderPass = pass, .attachmentCount = 1, .pAttachments = &target.view,
        .width = side, .height = side, .layers = 1};
    VkFramebuffer framebuffer;
    CHECK(vkCreateFramebuffer(device, &fb, NULL, &framebuffer));
    VkPipeline graphics = pipeline(layout, pass);
    VkQueryPool queries = VK_NULL_HANDLE;
    if (stats) {
        VkQueryPoolCreateInfo qi = {.sType = VK_STRUCTURE_TYPE_QUERY_POOL_CREATE_INFO,
            .queryType = VK_QUERY_TYPE_PIPELINE_STATISTICS, .queryCount = 1,
            .pipelineStatistics = VK_QUERY_PIPELINE_STATISTIC_VERTEX_SHADER_INVOCATIONS_BIT |
                                  VK_QUERY_PIPELINE_STATISTIC_FRAGMENT_SHADER_INVOCATIONS_BIT};
        CHECK(vkCreateQueryPool(device, &qi, NULL, &queries));
    }
    VkCommandPool cp;
    VkCommandPoolCreateInfo cpi = {.sType = VK_STRUCTURE_TYPE_COMMAND_POOL_CREATE_INFO,
                                     .queueFamilyIndex = family};
    CHECK(vkCreateCommandPool(device, &cpi, NULL, &cp));
    VkCommandBuffer cmd;
    VkCommandBufferAllocateInfo cai = {.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO,
        .commandPool = cp, .level = VK_COMMAND_BUFFER_LEVEL_PRIMARY, .commandBufferCount = 1};
    CHECK(vkAllocateCommandBuffers(device, &cai, &cmd));
    if (mode) upload(queue, cp, cmd, texture.img, target.img, compressible);
    VkCommandBufferBeginInfo begin = {.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO};
    CHECK(vkBeginCommandBuffer(cmd, &begin));
    if (!mode) {
        VkImageMemoryBarrier barrier = {.sType = VK_STRUCTURE_TYPE_IMAGE_MEMORY_BARRIER,
            .oldLayout = VK_IMAGE_LAYOUT_UNDEFINED, .newLayout = VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL,
            .image = texture.img, .subresourceRange = color_range,
            .srcQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED, .dstQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED,
            .dstAccessMask = VK_ACCESS_TRANSFER_WRITE_BIT};
        vkCmdPipelineBarrier(cmd, VK_PIPELINE_STAGE_TOP_OF_PIPE_BIT, VK_PIPELINE_STAGE_TRANSFER_BIT,
                             0, 0, NULL, 0, NULL, 1, &barrier);
        VkClearColorValue pattern = {.float32 = {0.217f, 0.456f, 0.789f, 1}};
        vkCmdClearColorImage(cmd, texture.img, barrier.newLayout, &pattern, 1, &color_range);
        barrier.oldLayout = barrier.newLayout;
        barrier.newLayout = image.imageLayout;
        barrier.srcAccessMask = VK_ACCESS_TRANSFER_WRITE_BIT;
        barrier.dstAccessMask = VK_ACCESS_SHADER_READ_BIT;
        vkCmdPipelineBarrier(cmd, VK_PIPELINE_STAGE_TRANSFER_BIT, VK_PIPELINE_STAGE_FRAGMENT_SHADER_BIT,
                             0, 0, NULL, 0, NULL, 1, &barrier);
    }
    VkClearValue clear = {.color = {.float32 = {0, 0, 0, 1}}};
    VkRenderPassBeginInfo render = {.sType = VK_STRUCTURE_TYPE_RENDER_PASS_BEGIN_INFO,
        .renderPass = pass, .framebuffer = framebuffer, .renderArea = {{0, 0}, {side, side}},
        .clearValueCount = 1, .pClearValues = &clear};
    if (stats) {
        vkCmdResetQueryPool(cmd, queries, 0, 1);
        vkCmdBeginQuery(cmd, queries, 0, 0);
    }
    vkCmdBeginRenderPass(cmd, &render, VK_SUBPASS_CONTENTS_INLINE);
    vkCmdBindPipeline(cmd, VK_PIPELINE_BIND_POINT_GRAPHICS, graphics);
    vkCmdBindDescriptorSets(cmd, VK_PIPELINE_BIND_POINT_GRAPHICS, layout, 0, 1, &set, 0, NULL);
#ifdef MPM_GRID
    vkCmdDraw(cmd, 6 * MPM_GRID * MPM_GRID, layers, 0, 0);
#else
    vkCmdDraw(cmd, 3, layers, 0, 0);
#endif
    vkCmdEndRenderPass(cmd);
    if (stats) vkCmdEndQuery(cmd, queries, 0);
    CHECK(vkEndCommandBuffer(cmd));
    VkSubmitInfo submission = {.sType = VK_STRUCTURE_TYPE_SUBMIT_INFO,
                                .commandBufferCount = 1, .pCommandBuffers = &cmd};
    double t0 = now(), last = t0;
    unsigned frames = 0;
    uint64_t vs = 0, fs = 0;
    while (now() < t0 + seconds) {
        CHECK(vkQueueSubmit(queue, 1, &submission, VK_NULL_HANDLE));
        CHECK(vkQueueWaitIdle(queue));
        if (stats) {
            uint64_t counts[2] = {0};
            CHECK(vkGetQueryPoolResults(device, queries, 0, 1, sizeof(counts), counts, sizeof(counts),
                                        VK_QUERY_RESULT_64_BIT | VK_QUERY_RESULT_WAIT_BIT));
            vs += counts[0];
            fs += counts[1];
        }
        ++frames;
        usleep(mode ? 4500 : 1500);
        double end = now();
        if (end - last >= 0.5 || end >= t0 + seconds) {
            printf("boot_s=%.6f window_s=%.6f draws=%u", end, end - last, frames);
            if (stats) printf(" vs_invocations=%" PRIu64 " fs_invocations=%" PRIu64, vs, fs);
            putchar('\n');
            fflush(stdout);
            last = end;
            vs = fs = frames = 0;
        }
    }
    vkDestroyCommandPool(device, cp, NULL);
    if (stats) vkDestroyQueryPool(device, queries, NULL);
    vkDestroyPipeline(device, graphics, NULL);
    vkDestroyFramebuffer(device, framebuffer, NULL);
    vkDestroyRenderPass(device, pass, NULL);
    vkDestroyPipelineLayout(device, layout, NULL);
    vkDestroyDescriptorPool(device, pool, NULL);
    vkDestroyDescriptorSetLayout(device, dlayout, NULL);
    vkDestroySampler(device, sampler, NULL);
    free_target(&target);
    free_target(&texture);
    vkDestroyDevice(device, NULL);
    vkDestroyInstance(inst, NULL);
    return 0;
}
