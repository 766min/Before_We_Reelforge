import { createPortal, useThree } from "@react-three/fiber";
import { createContext, type ReactNode, useContext, useLayoutEffect, useMemo } from "react";
import * as THREE from "three";
import { Woolly } from "./craft";
import type { Spot } from "./parts";

/** 지금 컷에서 카메라가 있는 곳과 뒤쪽의 선명한 정도(0~1). 컷이 바뀔 때만 달라져야 한다. 카메라가 계속 움직이면 null이다. */
export const Eye = createContext<{ at: Spot; sharp: number } | null>({ at: [0, 1.3, 6], sharp: 1 });

const MAX = 4096; // 그림의 가로세로 최대 크기
const FINE = (1.3 * 1920) / (2 * Math.tan(THREE.MathUtils.degToRad(21))); // 거리 1에서 길이 1을 나누는 점의 수. 화면보다 조금 촘촘하다

type Props = {
  shape: THREE.BufferGeometry;
  at: Spot;
  turn?: Spot;
  size?: number;
  fur?: number;
  dense?: number;
  wide?: number;
  light?: ReactNode; // 무대의 빛. 없으면 빛을 받지 않고 제 색으로 보인다
  shadow?: THREE.BufferGeometry; // 그림자를 만들 모양
  sway?: number; // 매 프레임 바꿔도 다시 그리지 않는다
};

/**
 * 뒤쪽에 서는 펠트 소품. 컷마다 한 번만 그려 두고 그 그림을 세워 놓는다.
 * 털을 매번 다시 그리면 영상 만드는 시간이 두 배가 넘는다.
 */
export const Painted = (props: Props) => {
  const eye = useContext(Eye);
  return eye ? <Card {...props} eye={eye} /> : <Solid {...props} />;
};

/** 카메라가 돌아도 납작해 보이지 않게 모양 그대로 세운다. 대신 털을 성기게 심는다. */
const Solid = ({ shape, at, turn = [0, 0, 0], size = 1, fur = 0.03, dense = 5000, light, sway = 0 }: Props) => (
  <group position={at} rotation={[0, 0, sway]}>
    <group rotation={turn} scale={size}>
      <Woolly shape={shape} fur={fur} dense={dense * 0.25} wide={0.012} far={!light} />
    </group>
  </group>
);

const Card = ({ shape, at, turn = [0, 0, 0], size = 1, fur = 0.03, dense = 5000, wide = 0.007, light, shadow, sway = 0, eye }: Props & { eye: { at: Spot; sharp: number } }) => {
  const gl = useThree((state) => state.gl);
  const scene = useMemo(() => new THREE.Scene(), []);
  const { target, material, camera, middle, wideAll, highAll } = useMemo(() => {
    const from = new THREE.Vector3(...eye.at);
    // 카메라에서 볼 때 소품이 다 들어가는 네모
    shape.computeBoundingBox();
    const { min, max } = shape.boundingBox as THREE.Box3;
    const place = new THREE.Matrix4().compose(new THREE.Vector3(...at), new THREE.Quaternion().setFromEuler(new THREE.Euler(...turn)), new THREE.Vector3(size, size, size));
    const view = new THREE.Box2();
    const deep = from.z - at[2];
    for (const x of [min.x, max.x])
      for (const y of [min.y, max.y])
        for (const z of [min.z, max.z]) {
          const p = new THREE.Vector3(x, y, z).applyMatrix4(place).sub(from);
          view.expandByPoint(new THREE.Vector2(p.x, p.y).multiplyScalar(deep / -p.z));
        }
    view.expandByScalar(2 * fur * size);
    const [wideAll, highAll] = view.getSize(new THREE.Vector2()).toArray();

    const camera = new THREE.PerspectiveCamera();
    const near = 0.5 / deep;
    camera.position.copy(from);
    camera.updateMatrixWorld();
    camera.projectionMatrix.makePerspective(view.min.x * near, view.max.x * near, view.max.y * near, view.min.y * near, 0.5, 60);
    camera.projectionMatrixInverse.copy(camera.projectionMatrix).invert();

    const fine = Math.min((FINE * eye.sharp) / deep, MAX / Math.max(wideAll, highAll));
    const target = new THREE.WebGLRenderTarget(Math.round(wideAll * fine), Math.round(highAll * fine), { samples: 4, type: THREE.HalfFloatType, generateMipmaps: true, minFilter: THREE.LinearMipmapLinearFilter });
    const material = new THREE.MeshBasicMaterial({ map: target.texture, transparent: true, depthWrite: false, toneMapped: !!light });
    // 그려 둔 색에는 투명도가 이미 곱해져 있어 되돌린다. 그대로 쓰면 털끝이 하얗게 뜬다
    material.onBeforeCompile = (shader) => {
      shader.fragmentShader = shader.fragmentShader.replace("#include <map_fragment>", "#include <map_fragment>\n  diffuseColor.rgb /= max(diffuseColor.a, 0.001);");
    };
    const center = view.getCenter(new THREE.Vector2());
    const middle: Spot = [center.x + from.x - at[0], center.y + from.y - at[1], 0];
    return { target, material, camera, middle, wideAll, highAll };
  }, [eye]);
  useLayoutEffect(() => {
    const alpha = gl.getClearAlpha();
    gl.setClearAlpha(0);
    gl.setRenderTarget(target);
    gl.clear();
    gl.render(scene, camera);
    gl.setRenderTarget(null);
    gl.setClearAlpha(alpha);
    return () => {
      target.dispose();
      material.dispose();
    };
  }, [target]);
  return (
    <group position={at} rotation={[0, 0, sway]}>
      {createPortal(
        <>
          {light}
          <group position={at} rotation={turn} scale={size}>
            <Woolly shape={shape} fur={fur} dense={dense} wide={wide} far={!light} />
          </group>
        </>,
        scene,
      )}
      <mesh position={middle} material={material}>
        <planeGeometry args={[wideAll, highAll]} />
      </mesh>
      {/* 그림은 그림자를 만들지 못해서 털 없는 모양으로 그림자만 만든다 */}
      {shadow && (
        <mesh geometry={shadow} rotation={turn} scale={size} castShadow>
          <meshBasicMaterial colorWrite={false} depthWrite={false} />
        </mesh>
      )}
    </group>
  );
};
