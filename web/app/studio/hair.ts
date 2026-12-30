import * as THREE from "three";

/**
 * 털에 쓰는 가벼운 칠. 빛과 그림자를 점마다 계산하지 않고 가닥의 세 꼭짓점에서만 계산한다.
 * 가닥이 아주 가늘어 똑같이 보이는데, 털이 영상 만드는 시간의 절반을 넘게 써서 따로 두었다.
 * 식은 MeshStandardMaterial(roughness 1)과 같고, 그림자는 spotLight 하나(KeyLight)만 만든다.
 */
export const hairPaint = new THREE.ShaderMaterial({
  lights: true,
  fog: true,
  uniforms: {
    ...THREE.UniformsUtils.merge([THREE.UniformsLib.lights, THREE.UniformsLib.fog]),
    toScreen: { value: true },
  },
  vertexShader: /* glsl */ `
    #include <common>
    #include <lights_pars_begin>
    ${THREE.ShaderChunk.shadowmap_pars_fragment.replaceAll("gl_FragCoord.xy", "(position.xy * 9000.0)")}
    #include <tonemapping_pars_fragment>
    #if NUM_SPOT_LIGHT_COORDS > 0
      uniform mat4 spotLightMatrix[NUM_SPOT_LIGHT_COORDS];
    #endif
    #ifdef USE_FOG
      uniform vec3 fogColor;
      uniform float fogNear;
      uniform float fogFar;
    #endif
    uniform bool toScreen;
    attribute vec3 color;
    varying vec3 tint;

    vec3 lit(IncidentLight light, vec3 n, vec3 v) {
      float nl = saturate(dot(n, light.direction));
      float nv = saturate(dot(n, v));
      float shine = 0.04 + 0.96 * pow(1.0 - saturate(dot(v, normalize(light.direction + v))), 5.0);
      return nl * light.color * RECIPROCAL_PI * (color * (1.0 - shine) + shine * 0.5 / max(nl + nv, EPSILON));
    }

    void main() {
      vec4 world = modelMatrix * vec4(position, 1.0);
      vec4 seen = viewMatrix * world;
      gl_Position = projectionMatrix * seen;
      vec3 n = normalize(normalMatrix * normal);
      vec3 v = normalize(-seen.xyz);
      IncidentLight light;
      vec3 sum = ambientLightColor * RECIPROCAL_PI * (color * 0.964 + 0.036); // 0.036은 거친 표면이 주변 빛을 되비치는 양
      #if NUM_SPOT_LIGHTS > 0
        vec4 spot;
        #pragma unroll_loop_start
        for (int i = 0; i < NUM_SPOT_LIGHTS; i++) {
          getSpotLightInfo(spotLights[i], seen.xyz, light);
          #if defined(USE_SHADOWMAP) && (UNROLLED_LOOP_INDEX < NUM_SPOT_LIGHT_SHADOWS)
            spot = spotLightMatrix[i] * world;
            light.color *= getShadow(spotShadowMap[i], spotLightShadows[i].shadowMapSize, spotLightShadows[i].shadowIntensity, spotLightShadows[i].shadowBias, spotLightShadows[i].shadowRadius, spot);
          #endif
          sum += lit(light, n, v);
        }
        #pragma unroll_loop_end
      #endif
      #if NUM_POINT_LIGHTS > 0
        #pragma unroll_loop_start
        for (int i = 0; i < NUM_POINT_LIGHTS; i++) {
          getPointLightInfo(pointLights[i], seen.xyz, light);
          sum += lit(light, n, v);
        }
        #pragma unroll_loop_end
      #endif
      #if NUM_DIR_LIGHTS > 0
        #pragma unroll_loop_start
        for (int i = 0; i < NUM_DIR_LIGHTS; i++) {
          getDirectionalLightInfo(directionalLights[i], light);
          sum += lit(light, n, v);
        }
        #pragma unroll_loop_end
      #endif
      if (toScreen) {
        sum = ACESFilmicToneMapping(sum);
        sum = mix(sum * 12.92, 1.055 * pow(sum, vec3(1.0 / 2.4)) - 0.055, step(0.0031308, sum));
      }
      #ifdef USE_FOG
        sum = mix(sum, fogColor, smoothstep(fogNear, fogFar, -seen.z));
      #endif
      tint = sum;
    }
  `,
  fragmentShader: /* glsl */ `
    varying vec3 tint;
    void main() {
      gl_FragColor = vec4(tint, 1.0);
    }
  `,
});
// 미리 그려 둘 때(Painted)는 화면색으로 바꾸지 않은 빛의 세기를 남긴다
hairPaint.onBeforeRender = (gl) => {
  hairPaint.uniforms.toScreen.value = gl.getRenderTarget() === null;
  hairPaint.uniformsNeedUpdate = true;
};
