import { useMemo } from "react";
import { random } from "remotion";
import { mergeGeometries } from "three/examples/jsm/utils/BufferGeometryUtils.js";
import { cutout, plank, puff } from "./craft";
import { board, books, lampPole, lampShade, plant, rack, windowFrame } from "./furniture";
import { Painted } from "./Painted";
import { cloth, codeScreen, Glow, KeyLight, type Spot } from "./parts";

const LEVELS = [0.1, 0.56, 1.02, 1.48, 1.94];

/** 가운데가 [x, y]인 별. */
const star = (x: number, y: number, size: number, color: string) =>
  cutout(Array.from({ length: 10 }, (_, n): [number, number] => {
    const [a, r] = [(n * Math.PI) / 5 + Math.PI / 2, n % 2 ? size * 0.5 : size];
    return [x + r * Math.cos(a), y + r * Math.sin(a)];
  }), 0.02, color);

/** 달이 보이는 창문. */
const glass = () => mergeGeometries([plank([0, 0, 0], [1.24, 0.94, 0.04], "#27306a"), puff([{ at: [-0.3, 0.14, 0.03], r: [0.15, 0.15, 0.04], color: "#ffedb5" }]), star(0.2, 0.24, 0.05, "#ffe9a8"), star(0.42, -0.02, 0.035, "#ffe9a8"), star(0.12, -0.2, 0.03, "#ffe9a8")]);
const monitor = () => mergeGeometries([plank([0, 0.04, 0.02], [0.56, 0.08, 0.36], "#4a4560"), plank([0, 0.28, -0.05], [0.12, 0.46, 0.09], "#4a4560"), plank([0, 0.9, 0], [1.56, 1.02, 0.12], "#565073")]);

const pile = () =>
  mergeGeometries(
    ["#c26a55", "#e0a95f", "#6c9a8f", "#8d76a8", "#d8c49a"].map((color, n) =>
      plank([0, 0, 0], [0.64, 0.12, 0.46], color).rotateY((random(`bt${n}`) - 0.5) * 0.4).translate((random(`bx${n}`) - 0.5) * 0.08, 0.06 + n * 0.12, 0),
    ),
  );

const make = () => ({
  paper: cloth("#4d4866", 8, 4, 0.08),
  desk: cloth("#7c625e", 6, 4, 0.2),
  screens: [codeScreen("left"), codeScreen("right")],
  glass: glass(),
  frame: windowFrame("#8d8094", ["#6f6486", "#605676"]),
  monitor: monitor(),
  pile: pile(),
  bookcase: mergeGeometries([rack(1.2, LEVELS, 0.36, "#7d6358"), ...LEVELS.slice(0, 4).map((y, n) => books(`office${n}`, 1.2, y, ["#8f6f7c", "#6f7f98", "#a08a72", "#6b8480"]))]),
  board: board("#8a7263", ["#d8cfa4", "#c9a69c", "#a3b8ae", "#a7b0cc", "#d8cfa4"]),
  plant: plant("#8a7a8c"),
  stand: lampPole(1.0, "#7a5a55"),
  shade: lampShade("#eeb574"),
});

const light = (
  <>
    <ambientLight color="#6a5a92" intensity={0.9} />
    <KeyLight color="#ffcf9f" intensity={140} at={[2.3, 4.4, 4.2]} />
    <pointLight position={[1.28, 1.2, -1.6]} intensity={11} color="#ffa65c" />
  </>
);
const MONITORS: { at: Spot; turn: Spot }[] = [
  { at: [-0.98, 0, -1.8], turn: [0, 0.12, 0] },
  { at: [0.62, 0, -1.85], turn: [0, -0.16, 0] },
];

/** 스탠드 하나만 켜 둔 밤의 작업실. */
export const Office = ({ time }: { time: number }) => {
  const { paper, desk, screens, glass, frame, monitor, pile, bookcase, board, plant, stand, shade } = useMemo(make, []);
  return (
    <>
      {light}
      <pointLight position={[-0.4, 1.0, -1.2]} intensity={5 + 0.3 * Math.sin(time * 7)} color="#7fa8ff" />
      <mesh position={[0, 2.5, -2.6]} receiveShadow>
        <planeGeometry args={[16, 9]} />
        <meshLambertMaterial map={paper} />
      </mesh>
      <mesh position={[0, 0, 0.6]} rotation={[-Math.PI / 2, 0, 0]} receiveShadow>
        <planeGeometry args={[12, 6.4]} />
        <meshLambertMaterial map={desk} />
      </mesh>
      <Painted shape={glass} at={[-1.3, 1.66, -2.56]} fur={0.022} dense={8000} wide={0.005} />
      <Painted shape={frame} shadow={frame} light={light} at={[-1.3, 1.66, -2.52]} fur={0.022} dense={8000} wide={0.005} />
      {MONITORS.map(({ at, turn }, n) => (
        <group key={n}>
          <Painted shape={monitor} shadow={monitor} light={light} at={at} turn={turn} fur={0.02} dense={10000} wide={0.005} />
          <group position={at} rotation={turn}>
            <mesh position={[0, 0.9, 0.075]}>
              <planeGeometry args={[1.38, 0.84]} />
              <meshBasicMaterial map={screens[n]} color="#7d859a" />
            </mesh>
          </group>
        </group>
      ))}
      <Painted shape={pile} shadow={pile} light={light} at={[-1.6, 0, -1.3]} fur={0.018} dense={11000} wide={0.005} />
      <Painted shape={stand} shadow={stand} light={light} at={[1.28, 0, -1.2]} fur={0.018} dense={11000} wide={0.005} />
      <Painted shape={shade} at={[1.28, 1.03, -1.19]} fur={0.025} dense={9000} wide={0.005} />
      <Glow at={[1.28, 1.2, -0.9]} size={3.2} color="#ff9440" strength={0.42} />
      <Painted shape={bookcase} shadow={bookcase} light={light} at={[2.7, 0, -2.3]} fur={0.02} dense={9000} wide={0.005} />
      <Painted shape={board} shadow={board} light={light} at={[-2.9, 1.7, -2.56]} fur={0.02} dense={9000} wide={0.005} />
      <Painted shape={plant} shadow={plant} light={light} at={[-2.6, 0, -2]} fur={0.025} dense={8000} wide={0.005} />
    </>
  );
};
