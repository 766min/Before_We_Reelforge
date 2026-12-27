import { useMemo } from "react";
import { mergeGeometries } from "three/examples/jsm/utils/BufferGeometryUtils.js";
import { plank } from "./craft";
import { parcels, rack } from "./furniture";
import { Painted } from "./Painted";
import { cloth, KeyLight } from "./parts";

// 이야기에 나오는 상자와 헷갈리지 않게 뒤쪽 짐은 모두 빛바랜 색으로 둔다
const DUSTY = ["#b39a78", "#a58c6b", "#c0aa8a", "#ad9880"];
const LEVELS = [0.12, 0.78, 1.44];

const shelf = (seed: string) => mergeGeometries([rack(1.6, LEVELS, 0.56, "#6f8790"), ...LEVELS.map((y, n) => parcels(`${seed}${n}`, 1.6, y, DUSTY, "#d6cbb2"))]);

/** 내려 둔 셔터. */
const shutter = () =>
  mergeGeometries([
    ...Array.from({ length: 11 }, (_, n) => plank([0, 0.1 + n * 0.19, 0], [1.66, 0.185, 0.07], n % 2 ? "#dcd9cb" : "#d2cfc0")),
    ...[-0.9, 0.9].map((x) => plank([x, 1.08, 0.03], [0.14, 2.2, 0.14], "#8fa19f")),
    plank([0, 2.24, 0.05], [1.98, 0.26, 0.2], "#8fa19f"),
  ]);

const make = () => ({ wall: cloth("#c3d0c9", 8, 4, 0.16), floor: cloth("#b9b3a4", 7, 4, 0.26), shutter: shutter(), shelves: ["a", "b", "c", "d"].map(shelf) });

const light = (
  <>
    <ambientLight color="#eaf2f2" intensity={1.6} />
    <KeyLight color="#fff0d2" intensity={185} at={[2.4, 4.8, 4.2]} />
  </>
);

/** 낮에 빛이 드는 창고. */
export const Warehouse = () => {
  const { wall, floor, shutter, shelves } = useMemo(make, []);
  return (
    <>
      {light}
      <mesh position={[0, 3, -3.1]} receiveShadow>
        <planeGeometry args={[18, 9]} />
        <meshLambertMaterial map={wall} />
      </mesh>
      <mesh position={[0, 0, 0.4]} rotation={[-Math.PI / 2, 0, 0]} receiveShadow>
        <planeGeometry args={[14, 7]} />
        <meshLambertMaterial map={floor} />
      </mesh>
      <Painted shape={shutter} shadow={shutter} light={light} at={[0, 0, -3]} fur={0.022} dense={8000} wide={0.005} />
      {[-1.75, 1.75, -3.45, 3.45].map((x, n) => (
        <Painted key={x} shape={shelves[n]} shadow={shelves[n]} light={light} at={[x, 0, -2.6]} fur={0.022} dense={8000} wide={0.005} />
      ))}
    </>
  );
};
