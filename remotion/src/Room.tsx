import { useMemo } from "react";
import * as THREE from "three";
import { mergeGeometries } from "three/examples/jsm/utils/BufferGeometryUtils.js";
import { dye, plank, puff } from "./craft";
import { board, books, lampPole, lampShade, plant, rack, windowFrame } from "./furniture";
import { Painted } from "./Painted";
import { cloth, Glow, KeyLight } from "./parts";

const WOOD = "#c79a72";
const LEVELS = [0.1, 0.56, 1.02, 1.48];

/** 노을이 보이는 창문. */
const glass = () =>
  mergeGeometries([
    plank([0, 0.24, 0], [1.24, 0.5, 0.04], "#f6c9b0"),
    plank([0, -0.22, 0], [1.24, 0.5, 0.04], "#ffe0b8"),
    puff([
      { at: [0.28, -0.12, 0.02], r: [0.13, 0.13, 0.04], color: "#ffb27a" },
      { at: [-0.32, 0.2, 0.03], r: [0.16, 0.06, 0.03], color: "#fff1e4" },
      { at: [-0.2, 0.25, 0.03], r: [0.12, 0.07, 0.03], color: "#fff1e4" },
    ]),
  ]);

/** 벽에 붙여 둔 침대. */
const bed = () =>
  mergeGeometries([
    plank([0, 0.2, 0], [2.3, 0.24, 1.0], WOOD),
    plank([-1.14, 0.48, 0], [0.12, 0.9, 1.0], WOOD),
    plank([0, 0.4, 0], [2.2, 0.24, 0.94], "#f7f0e4"),
    plank([0.36, 0.47, 0.03], [1.5, 0.22, 1.0], "#e79c86"),
    plank([-0.36, 0.52, 0.03], [0.24, 0.2, 1.01], "#f6d9c8"),
    puff([{ at: [-0.8, 0.6, 0.08], r: [0.26, 0.13, 0.34], color: "#ffffff" }]),
  ]);

/** 노트북과 컵이 놓인 책상. */
const desk = () =>
  mergeGeometries([
    plank([0, 0.78, 0], [1.6, 0.09, 0.68], WOOD),
    ...[-0.7, 0.7].map((x) => plank([x, 0.38, 0], [0.1, 0.76, 0.56], "#b5865f")),
    plank([-0.12, 0.85, 0.08], [0.62, 0.05, 0.4], "#dfe3ea"),
    plank([0, 0, 0], [0.62, 0.42, 0.05], "#dfe3ea").rotateX(-0.2).translate(-0.12, 1.07, -0.16),
    plank([0, 0, 0], [0.5, 0.31, 0.03], "#5f77a8").rotateX(-0.2).translate(-0.12, 1.075, -0.13),
    dye(new THREE.CylinderGeometry(0.08, 0.07, 0.17, 18), "#e0795c").translate(-0.6, 0.91, 0.1),
  ]);

const bookcase = () => mergeGeometries([rack(1.1, LEVELS, 0.36, WOOD), ...LEVELS.slice(0, 3).map((y, n) => books(`room${n}`, 1.1, y, ["#d98873", "#8fb0a4", "#e8c37f", "#8d9cc4", "#f0e2cd"]))]);

const make = () => ({
  wall: cloth("#b7c6de", 8, 4, 0.16),
  floor: cloth("#d3aa80", 7, 4),
  glass: glass(),
  frame: windowFrame("#fbf3e6", ["#f3e3cf", "#e9d3ba"]),
  bed: bed(),
  desk: desk(),
  board: board("#d8b48c", ["#fff3b8", "#ffd2c2", "#cfe6d4", "#cfdcf4", "#fff3b8", "#ffd2c2"]),
  bookcase: bookcase(),
  plant: plant("#f3e3cf"),
  pole: lampPole(0.36, "#8d7a72"),
  shade: lampShade("#ffdca4"),
});

const light = (
  <>
    <ambientLight color="#eef0ff" intensity={1.55} />
    <KeyLight color="#ffd9b0" intensity={185} at={[-2.4, 4.8, 4.2]} />
    <pointLight position={[2.0, 1.45, -1.9]} intensity={5} color="#ffb870" />
  </>
);
const FUR = { fur: 0.022, dense: 8000, wide: 0.005 };

/** 해 질 무렵의 내 방. */
export const Room = ({ time }: { time: number }) => {
  const { wall, floor, glass, frame, bed, desk, board, bookcase, plant, pole, shade } = useMemo(make, []);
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
      <Painted shape={glass} at={[-1.15, 1.72, -3.06]} {...FUR} />
      <Painted shape={frame} shadow={frame} light={light} at={[-1.15, 1.72, -3.02]} {...FUR} />
      <Painted shape={board} shadow={board} light={light} at={[1.1, 1.82, -3.05]} {...FUR} />
      <Painted shape={bookcase} shadow={bookcase} light={light} at={[3.1, 0, -2.75]} {...FUR} />
      <Painted shape={plant} shadow={plant} light={light} at={[-3.1, 0, -2.4]} size={1.1} {...FUR} sway={0.012 * Math.sin(time * 1.1)} />
      <Painted shape={bed} shadow={bed} light={light} at={[-1.5, 0, -2.4]} {...FUR} />
      <Painted shape={desk} shadow={desk} light={light} at={[1.45, 0, -2.5]} {...FUR} />
      <Painted shape={pole} shadow={pole} light={light} at={[2.0, 0.82, -2.45]} size={0.8} {...FUR} />
      <Painted shape={shade} at={[2.0, 1.18, -2.44]} size={0.62} {...FUR} />
      <Glow at={[2.0, 1.3, -2.2]} size={1.7} color="#ffb060" strength={0.35} />
    </>
  );
};
