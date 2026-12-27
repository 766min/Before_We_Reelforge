import { useMemo } from "react";
import * as THREE from "three";
import { mergeGeometries } from "three/examples/jsm/utils/BufferGeometryUtils.js";
import type { Lump } from "./cast";
import { dye, plank, puff, spun } from "./craft";
import { plant } from "./furniture";
import { Painted } from "./Painted";
import { cloth, KeyLight } from "./parts";

const CREAM = "#fbf1dc";

const cup = (x: number, color: string) =>
  mergeGeometries([
    spun([[0, 0], [0.085, 0.005], [0.1, 0.07], [0.105, 0.19], [0.085, 0.2], [0.07, 0.17]], color),
    dye(new THREE.TorusGeometry(0.05, 0.02, 8, 16), color).translate(0.12, 0.1, 0),
  ]).translate(x, 1.54, 0.18);

/** 벽에 붙은 것들. 아래쪽 누빔 벽, 커튼을 단 창문, 컵 선반. */
const wall = () =>
  mergeGeometries([
    ...Array.from({ length: 17 }, (_, n) => plank([-3.6 + n * 0.45, 0.53, 0.03], [0.44, 1.12, 0.1], n % 2 ? "#9db48f" : "#8fa883")),
    plank([0, 1.13, 0.06], [7.8, 0.1, 0.16], CREAM),
    plank([-1.15, 1.72, 0.02], [1.36, 0.98, 0.04], "#c6e6ec"),
    puff([[-1.3, 1.62, 0.13], [-1.16, 1.67, 0.17], [-1.0, 1.61, 0.12]].map(([x, y, r]): Lump => ({ at: [x, y, 0.04], r: [r, r * 0.8, 0.03], color: "#ffffff" }))),
    ...[1.24, 2.2].map((y) => plank([-1.15, y, 0.07], [1.52, 0.11, 0.13], CREAM)),
    ...[-1.86, -1.15, -0.44].map((x) => plank([x, 1.72, 0.07], [0.1, 1.0, 0.12], CREAM)),
    // 양쪽으로 묶은 커튼
    puff(
      [-1, 1].flatMap((s) =>
        Array.from({ length: 4 }, (_, n): Lump => ({ at: [-1.15 + s * (0.74 - n * 0.09), 1.8 + n * 0.03, 0.15], r: [0.07, 0.46 - n * 0.07, 0.06], turn: s * n * 0.13, color: n % 2 ? "#f2a187" : "#e88b70" })),
      ),
    ),
    plank([1.2, 1.49, 0.16], [1.75, 0.09, 0.36], "#b98154"),
    ...["#fbf1dc", "#e07b57", "#f3c766", "#6a9c7d"].map((color, n) => cup(0.6 + n * 0.38, color)),
  ]);

const make = () => ({ paper: cloth("#f3e3c6", 8, 4, 0.16), floor: cloth("#d9ad7e", 7, 4), wall: wall(), plant: plant("#dd8f66"), shadow: plant("#dd8f66", 8) });

const light = (
  <>
    <ambientLight color="#ffeeda" intensity={1.7} />
    <KeyLight color="#ffe0ae" intensity={190} at={[-2.4, 4.8, 4.2]} />
  </>
);

/** 햇살이 드는 아침 카페. */
export const Cafe = ({ time }: { time: number }) => {
  const { paper, floor, wall, plant, shadow } = useMemo(make, []);
  return (
    <>
      {light}
      <mesh position={[0, 3, -3.1]} receiveShadow>
        <planeGeometry args={[18, 9]} />
        <meshLambertMaterial map={paper} />
      </mesh>
      <mesh position={[0, 0, 0.4]} rotation={[-Math.PI / 2, 0, 0]} receiveShadow>
        <planeGeometry args={[14, 7]} />
        <meshLambertMaterial map={floor} />
      </mesh>
      <Painted shape={wall} shadow={wall} light={light} at={[0, 0, -3.05]} fur={0.022} dense={8000} wide={0.005} />
      <Painted shape={plant} shadow={shadow} light={light} at={[-1.5, 0, -1.9]} size={1.05} fur={0.025} dense={8000} wide={0.005} sway={0.012 * Math.sin(time * 1.1)} />
    </>
  );
};
