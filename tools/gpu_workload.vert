#version 450

void main() {
#ifdef MPM_GRID
    const vec2 corners[6] = vec2[](vec2(0, 0), vec2(1, 0), vec2(0, 1),
                                    vec2(1, 0), vec2(1, 1), vec2(0, 1));
    int cell = gl_VertexIndex / 6;
    vec2 xy = vec2(cell % MPM_GRID, cell / MPM_GRID) + corners[gl_VertexIndex % 6];
    gl_Position = vec4(xy * (2.0 / float(MPM_GRID)) - 1.0, 0, 1);
#else
    const vec2 corners[3] = vec2[](vec2(-1, -1), vec2(3, -1), vec2(-1, 3));
    gl_Position = vec4(corners[gl_VertexIndex], 0, 1);
#endif
}
