#version 450
precision highp float;
precision highp int;

layout(binding = 0) uniform sampler2D tex;
layout(location = 0) out vec4 color;
layout(constant_id = 0) const uint mode = 0;

void main() {
    if (mode == 1) {
        color = texelFetch(tex, ivec2(gl_FragCoord.xy), 0);
        return;
    }
    if (mode == 2) {
        color = vec4(fract(gl_FragCoord.xy * 0.03), 0, 0.05);
        return;
    }
    vec2 uv = gl_FragCoord.xy / 512.0;
    // Matched geometry, no texture fetch. Keep every iteration dependent
    // on the previous one. The raw SP events tell us what the driver issued.
    if (mode == 3) {
        vec4 x = uv.xyxy + vec4(0.2, 0.4, 0.6, 0.8);
        for (int i = 0; i < 48; i++)
            x = inversesqrt(x.yzwx + uv.xyxy * 0.5);
        color = x * 0.7;
        return;
    }
    if (mode == 4) {
        vec4 x = uv.xyxy + vec4(0.2, 0.4, 0.6, 0.8);
        for (int i = 0; i < 48; i++)
            x = fract(x.yzwx * 1.019 + uv.xyxy);
        color = x;
        return;
    }
    if (mode == 5) {
        mediump vec4 addend = uv.xyxy;
        mediump vec4 x = addend + vec4(0.2, 0.4, 0.6, 0.8);
        for (int i = 0; i < 48; i++)
            x = fract(x.yzwx * 1.019 + addend);
        color = x;
        return;
    }
    vec4 sum = vec4(uv, 0, 1);
    for (int i = 0; i < 12; i++) {
        sum = fract(sum * 1.019 + texture(tex, uv + sum.xy * 0.37));
    }
    color = sum;
}
