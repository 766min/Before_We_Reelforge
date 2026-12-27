import { useMemo } from "react";
import { random } from "remotion";
import * as THREE from "three";
import { Mat, type Spot } from "./parts";

export const STANDS_AT: Spot = [-0.72, 0.8, -0.25];

/** 각진 돌멩이. 같은 자리의 꼭짓점은 똑같이 움직여야 틈이 안 생긴다. */
const stone = () => {
  const shape = new THREE.IcosahedronGeometry(0.62, 2);
  const spots = shape.getAttribute("position");
  for (let n = 0; n < spots.count; n++) {
    const [x, y, z] = [spots.getX(n), spots.getY(n), spots.getZ(n)];
    const push = 0.94 + 0.13 * random(`${x.toFixed(2)},${y.toFixed(2)},${z.toFixed(2)}`);
    spots.setXYZ(n, x * push * 1.08, y * push * (y < 0 ? 0.88 : 1.02), z * push * 0.92);
  }
  shape.computeVertexNormals();
  return shape;
};

/** 돌돌이 임시 모습. 팀에서 정한 그림이 생기면 바꾼다. */
export const Doldori = ({
  time,
  talking,
  asking,
  turn,
}: {
  time: number;
  talking: boolean;
  asking: boolean; // 물어보는 말이면 눈썹을 올리고 고개를 기울인다
  turn: number;
}) => {
  const shape = useMemo(stone, []);
  const blink = time % 3.2 > 3.05 ? 0.1 : 1;
  const mouth = talking ? 0.35 + 0.75 * Math.abs(Math.sin(time * 10)) : 0.22;
  const wave = Math.sin(time * 2.6);
  const [x, y, z] = STANDS_AT;
  return (
    <group
      position={[x, y + 0.018 * Math.sin(time * 4), z]}
      rotation={[0, turn + 0.05 * wave, (asking ? 0.13 : 0) + 0.03 * wave]}
    >
      <mesh geometry={shape} castShadow receiveShadow>
        <Mat color="#b9ab98" />
      </mesh>
      {[-1, 1].map((side) => (
        <group key={side}>
          <mesh position={[side * 0.2, 0.08, 0.53]} scale={[1, 1.35 * blink, 0.5]}>
            <sphereGeometry args={[0.062, 16, 12]} />
            <meshStandardMaterial color="#14110f" roughness={0.15} />
          </mesh>
          {blink === 1 && (
            <mesh position={[side * 0.2 + 0.02, 0.12, 0.568]}>
              <sphereGeometry args={[0.017, 8, 8]} />
              <meshBasicMaterial color="white" />
            </mesh>
          )}
          <mesh
            position={[side * 0.2, asking ? 0.27 : 0.225, 0.535]}
            rotation={[0, 0, side * (asking ? -0.32 : -0.08)]}
          >
            <boxGeometry args={[0.15, 0.032, 0.04]} />
            <Mat color="#4a4038" />
          </mesh>
          <mesh position={[side * 0.33, -0.07, 0.45]} scale={[1.3, 0.7, 0.3]}>
            <sphereGeometry args={[0.055, 10, 8]} />
            <meshStandardMaterial color="#d98f78" roughness={1} />
          </mesh>
          <mesh
            position={[side * 0.69, -0.12 + 0.05 * wave * side, 0.12]}
            rotation={[0.3, 0, side * (0.7 + 0.18 * wave)]}
            castShadow
          >
            <capsuleGeometry args={[0.055, 0.26, 2, 6]} />
            <Mat color="#8f8374" />
          </mesh>
          <mesh position={[side * 0.22, -0.66, 0.05]} castShadow>
            <cylinderGeometry args={[0.075, 0.09, 0.28, 6]} />
            <Mat color="#8f8374" />
          </mesh>
        </group>
      ))}
      <mesh position={[0, -0.12, 0.56]} scale={[1, mouth, 0.4]}>
        <sphereGeometry args={[0.075, 14, 10]} />
        <meshStandardMaterial color="#3a1714" roughness={0.6} />
      </mesh>
    </group>
  );
};
