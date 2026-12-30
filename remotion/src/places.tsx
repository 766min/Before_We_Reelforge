import { type ReactNode, useMemo } from "react";
import { random } from "remotion";
import * as THREE from "three";
import { mergeGeometries } from "three/examples/jsm/utils/BufferGeometryUtils.js";
import { Cafe } from "./Cafe";
import type { Lump } from "./cast";
import { cutout, dye, plank, puff, spun } from "./craft";
import { books, lampPole, parcels, rack } from "./furniture";
import { Office } from "./Office";
import { cloth, paint } from "./parts";
import { Room } from "./Room";
import { once } from "./things";
import { Warehouse } from "./Warehouse";

/** 옆으로 끝없이 이어지는 곳. 폭 WIDE짜리 칸 세 가지를 번갈아 놓아 걸어가도 같은 모습이 이어지지 않는다. */
type Open = {
  sky?: [string, string]; // 위와 지평선의 색
  wall?: string;
  floor: string;
  ambient: [string, number];
  key: [string, number];
  back: (n: number) => THREE.BufferGeometry[]; // 후경
  front: (n: number) => THREE.BufferGeometry[]; // 전경. 화면 아래 구석에 걸친다
  sway?: boolean; // 화자가 지나가면 전경이 흔들린다
};
const WIDE = 5.2;
const KINDS = 3;

const leafy = (x: number, y: number, z: number, r: number, color: string): Lump => ({ at: [x, y, z], r: [r, r * 0.86, r * 0.8], color });
const trunk = (x: number, tall: number, z: number) => dye(new THREE.CapsuleGeometry(0.1, tall, 4, 10), "#83603f").translate(x, tall / 2, z);
const pick = <T,>(from: T[], seed: string) => from[Math.floor(random(seed) * from.length)];

const cargo = (x: number, y: number, z: number, color: string) =>
  mergeGeometries([plank([x, y + 0.42, z], [1.9, 0.82, 0.8], color, 0.08), ...[-0.75, -0.45, -0.15, 0.15, 0.45, 0.75].map((at) => plank([x + at, y + 0.42, z + 0.41], [0.08, 0.74, 0.05], new THREE.Color(color).multiplyScalar(0.8).getStyle(), 0.2))]);
const CARGO = ["#b9604a", "#c99a4b", "#6b8f7a", "#8c7196", "#b88a78"];

const home = (n: number, x: number, z: number) => {
  const [wall, roof] = [pick(["#e9d3b4", "#d8dfd2", "#ecc9b2", "#cfd8e4"], `w${n}${x}`), pick(["#a86250", "#7d8fa8", "#8c7a5e"], `r${n}${x}`)];
  const tall = 1.3 + 0.6 * random(`t${n}${x}`);
  return mergeGeometries([
    plank([x, tall / 2, z], [1.5, tall, 1], wall, 0.08),
    cutout([[x - 0.95, tall], [x + 0.95, tall], [x, tall + 0.75]], 1.1, roof).translate(0, 0, z - 0.55),
    ...[-0.4, 0.4].map((at) => plank([x + at, tall * 0.62, z + 0.51], [0.32, 0.36, 0.04], "#ffe3a0", 0.2)),
    plank([x, 0.32, z + 0.51], [0.34, 0.62, 0.04], "#76513b", 0.2),
  ]);
};
const lamp = (x: number, z: number) => mergeGeometries([lampPole(1.7, "#5d6473").translate(x, 0, z), puff([{ at: [x, 1.95, z], r: [0.17, 0.19, 0.17], color: "#ffe6a6" }])]);

const OPEN: Record<string, Open> = {
  harbor: {
    sky: ["#7fb6d6", "#f6dfc0"],
    floor: "#b98f68",
    ambient: ["#dfeaf6", 1.5],
    key: ["#ffe9c4", 200],
    back: (n) => [
      // 부두의 끝, 뒤쪽 바다 위에 쌓인 짐, 크레인
      ...[0, 1, 2, 3].map((k) => plank([-2 + k * 1.33, 0.17, -2.6], [0.16, 0.5, 0.16], "#7a5b41")),
      ...[...Array(2 + (n % 2))].map((_, k) => cargo(-1.4 + 0.25 * n, 0.82 * k, -4.3, pick(CARGO, `c${n}${k}`))),
      ...[...Array(1 + ((n + 1) % 3))].map((_, k) => cargo(1.0 + 0.2 * n, 0.82 * k, -4.9, pick(CARGO, `d${n}${k}`))),
      ...(n === 1 ? [plank([1.9, 2.3, -6.4], [0.24, 4.6, 0.24], "#d3843e"), plank([0.9, 4.5, -6.4], [3.4, 0.2, 0.22], "#d3843e"), plank([-0.5, 3.6, -6.4], [0.04, 1.8, 0.04], "#59463a")] : []),
      ...(n === 2 ? [cutout([[-1.2, 0.15], [1.2, 0.15], [1.5, 0.75], [-1.5, 0.75]], 0.5, "#f0ebe0").translate(-0.2, 0, -8), plank([-0.4, 1.0, -7.8], [0.8, 0.5, 0.4], "#c65f45")] : []),
    ],
    front: (n) => [spun([[0, 0], [0.13, 0], [0.12, 0.22], [0.18, 0.27], [0.17, 0.36], [0, 0.38]], "#4d5363").translate(-2.3, 0, 2), ...(n ? [puff([...Array(9)].map((_, k): Lump => ({ at: [-1.75 + 0.17 * Math.cos(k * 0.7), 0.06 + 0.012 * k, 1.9 + 0.17 * Math.sin(k * 0.7)], r: [0.08, 0.05, 0.08], color: "#d9c08c" })))] : [])],
  },
  town: {
    sky: ["#8ec3e6", "#fbe9d2"],
    floor: "#a9bf83",
    ambient: ["#eaf0fa", 1.5],
    key: ["#fff0d0", 200],
    back: (n) => [
      home(n, -1.5, -4.2),
      home(n + 7, 0.9 + 0.3 * n, -5),
      plank([0, 0.012, -1.9], [WIDE + 0.1, 0.03, 0.9], "#d9ccb4", 0.3), // 마을 길
      ...[-1.9, -0.6, 0.7, 2].map((x) => plank([x, 0.03, -1.9], [0.5, 0.02, 0.07], "#f7efe0", 0.3)),
      lamp(2.25, -2.7),
      trunk(-2.5, 0.9, -3.4),
      puff([leafy(-2.5, 1.35, -3.4, 0.55, "#7fae68"), leafy(-2.1, 1.1, -3.4, 0.35, "#6f9f5c")]),
    ],
    front: (n) => [puff([leafy(-2.35, 0.12, 2, 0.3, "#6f9f5c"), leafy(-2.05, 0.08, 2.05, 0.2, "#86b56e"), ...[0, 1, 2].map((k) => leafy(-2.4 + 0.17 * k, 0.36 - 0.05 * k, 2.2, 0.05, ["#f2a3b5", "#ffe08a", "#ffffff"][(k + n) % 3]))])],
    sway: true,
  },
  orchard: {
    sky: ["#a7c7df", "#ffe3bd"],
    floor: "#93a866",
    ambient: ["#eef2e2", 1.45],
    key: ["#ffe2a8", 210],
    back: (n) => [
      ...[-1.9, 0.1, 1.9].flatMap((x, k) => {
        const [z, tall] = [-2.9 - 1.3 * random(`oz${n}${k}`), 1 + 0.5 * random(`ot${n}${k}`)];
        const green = pick(["#7ba05b", "#8fae5e", "#648f58"], `og${n}${k}`);
        return [trunk(x, tall, z), puff([leafy(x, tall + 0.5, z, 0.72, green), leafy(x - 0.45, tall + 0.2, z + 0.1, 0.42, green), leafy(x + 0.45, tall + 0.25, z + 0.1, 0.44, green), ...[0, 1, 2, 3].map((f) => leafy(x - 0.4 + 0.27 * f, tall + 0.2 + 0.35 * random(`of${n}${k}${f}`), z + 0.62, 0.08, "#d9503f"))])];
      }),
      ...[-2.2, -1.1, 0, 1.1, 2.2].map((x) => plank([x, 0.3, -2.2], [0.09, 0.6, 0.07], "#c9a77c")),
      ...[0.22, 0.45].map((y) => plank([0, y, -2.2], [WIDE + 0.05, 0.07, 0.05], "#d6b88e")),
      puff([{ at: [0, -0.6, -10], r: [4, 2.4, 1], color: "#a9bd82" }]),
    ],
    front: (n) => [spun([[0, 0], [0.24, 0], [0.3, 0.26], [0.27, 0.28], [0, 0.22]], "#b98a55").translate(-2.3, 0, 2), puff([0, 1, 2, 3].map((k) => leafy(-2.42 + 0.09 * k, 0.29 + 0.03 * (k % 2), 1.95 + 0.06 * ((k + n) % 2), 0.08, "#d9503f")))],
    sway: true,
  },
  library: {
    wall: "#7d5b4a",
    floor: "#9a6d50",
    ambient: ["#f2dcc4", 1.25],
    key: ["#ffd9a0", 190],
    back: (n) => {
      const levels = [0.1, 0.62, 1.14, 1.66, 2.18, 2.7];
      const colors = ["#a8564a", "#c99a4b", "#5f8576", "#5f7396", "#8c6a94", "#d8c49a"];
      return [
        ...[-1.35, 1.2].map((x, k) => mergeGeometries([rack(2.1, levels, 0.4, "#8a5b3d"), ...levels.slice(0, 5).map((y, m) => books(`lib${n}${k}${m}`, 2.1, y, colors))]).translate(x, 0, -2.8)),
        ...(n === 1 ? [plank([0, 0, 0], [0.07, 2.9, 0.07], "#d8b483").rotateX(-0.16).translate(0.3, 1.4, -2.2), plank([0, 0, 0], [0.07, 2.9, 0.07], "#d8b483").rotateX(-0.16).translate(0.85, 1.4, -2.2), ...[0.4, 0.8, 1.2, 1.6, 2, 2.4].map((y) => plank([0.58, y, -1.98 - 0.16 * y], [0.55, 0.06, 0.06], "#d8b483"))] : []),
        ...(n === 2 ? [plank([-0.1, 0.5, -1.9], [1.3, 0.09, 0.6], "#a9744f"), ...[-0.65, 0.45].map((x) => plank([x, 0.25, -1.9], [0.09, 0.5, 0.5], "#8c5d3e")), ...["#a8564a", "#5f8576", "#c99a4b"].map((c, k) => plank([0.1, 0.6 + 0.1 * k, -1.9], [0.5 - 0.05 * k, 0.09, 0.36], c))] : []),
      ];
    },
    front: (n) => ["#5f7396", "#c99a4b", "#a8564a"].slice(0, 2 + (n % 2)).map((color, k) => plank([0, 0, 0], [0.55, 0.11, 0.4], color).rotateY(0.3 * k).translate(-2.3, 0.06 + 0.11 * k, 2)),
  },
  workshop: {
    wall: "#8fa3a0",
    floor: "#8d8076",
    ambient: ["#e6eef0", 1.4],
    key: ["#fff1d6", 190],
    back: (n) => [
      plank([-0.2, 1.75, -2.75], [3, 1.3, 0.08], "#c8a678", 0.2), // 공구판
      ...[...Array(5)].map((_, k) => mergeGeometries([plank([-1.35 + 0.56 * k, 1.8, -2.66], [0.08, 0.6, 0.07], pick(["#c65f45", "#3f6f8c", "#6b8f5a"], `h${n}${k}`)), plank([-1.35 + 0.56 * k, 2.12, -2.65], [k % 2 ? 0.3 : 0.16, 0.13, 0.09], "#d5d9de")])),
      plank([-0.2, 0.72, -2.2], [3.2, 0.12, 0.8], "#a9744f", 0.2),
      ...[-1.6, 1.2].map((x) => plank([x, 0.35, -2.2], [0.14, 0.7, 0.65], "#8c5d3e", 0.2)),
      dye(new THREE.TorusGeometry(0.25, 0.09, 8, 9), "#d3a13e").translate(-1 + 0.7 * n, 1.05, -2.2),
      dye(new THREE.TorusGeometry(0.16, 0.07, 8, 7), "#9aa4ae").translate(-0.55 + 0.7 * n, 0.95, -2.1),
      parcels(`shop${n}`, 1.1, 0, ["#7f98a3", "#b58a66"], "#e2d6bd").translate(2, 0, -2.2),
    ],
    front: () => [plank([-2.3, 0.15, 2], [0.55, 0.3, 0.3], "#c65f45", 0.2), plank([-2.3, 0.36, 2], [0.34, 0.06, 0.06], "#3a3f4a")],
  },
};

/** 벽으로 막힌 곳. 영상 하나를 한 곳에서 찍을 때 쓰던 배경과, 카메라가 물러설 때 앞쪽에 이어 깔 바닥의 색이다. */
const ROOMS: Record<string, [(props: { time: number }) => ReactNode, string]> = { room: [Room, "#d3aa80"], office: [Office, "#7c625e"], warehouse: [Warehouse, "#b9b3a4"], cafe: [Cafe, "#d9ad7e"] };

// 기분에 따라 같은 곳의 빛도 달라진다: 큰 빛의 세기, 두루 비치는 빛의 세기, 두루 비치는 색
const MOODS: Record<string, [number, number, string]> = { calm: [1, 1, "#ffffff"], curious: [1, 1, "#ffffff"], confident: [1.12, 1.05, "#fff0dc"], worried: [0.82, 0.95, "#cfd8f0"] };

export const PLACE_NAMES = [...Object.keys(OPEN), ...Object.keys(ROOMS)];

const gradient = ([top, low]: [string, string]) =>
  paint(4, 512, (pen) => {
    const fill = pen.createLinearGradient(0, 0, 0, 512);
    fill.addColorStop(0, top);
    fill.addColorStop(0.72, low);
    pen.fillStyle = fill;
    pen.fillRect(0, 0, 4, 512);
  });
const nap = () => cloth("#ffffff", 1, 1, 0.2); // 소품에 덮는 천의 결. 털보다 훨씬 싸다

/** 카메라를 따라 움직이며 늘 화면 가운데를 비추는 큰 빛. */
const Sun = ({ x, color, power }: { x: number; color: string; power: number }) => {
  const target = useMemo(() => new THREE.Object3D(), []);
  return (
    <>
      <primitive object={target} position={[x, 0, -0.6]} />
      <directionalLight target={target} position={[x + 3, 7, 6]} intensity={power / 72} color={color} castShadow shadow-mapSize={[2048, 2048]} shadow-bias={-0.002}>
        <orthographicCamera attach="shadow-camera" args={[-8, 8, 8, -8, 0.5, 26]} />
      </directionalLight>
    </>
  );
};

/** 장소. x는 카메라가 보는 곳, actor는 화자가 있는 곳이다. */
export const Place = ({ name, time, x, actor, mood, near }: { name: string; time: number; x: number; actor: number; mood: string; near: boolean }) => {
  if (ROOMS[name]) {
    const [Inside, floor] = ROOMS[name];
    return (
      <>
        <Inside time={time} />
        <mesh position={[0, -0.004, 8.4]} rotation={[-Math.PI / 2, 0, 0]} receiveShadow>
          <planeGeometry args={[24, 10]} />
          <meshLambertMaterial map={once(`floor-${name}`, () => cloth(floor, 12, 5))} />
        </mesh>
      </>
    );
  }
  const open = OPEN[name];
  if (!open) throw new Error(`없는 장소: ${name}`);
  const [key, ambient, tint] = MOODS[mood] ?? MOODS.calm;
  const map = once("nap", nap);
  const cells = [-1, 0, 1].map((off) => Math.round(x / WIDE) + off);
  return (
    <>
      <ambientLight color={new THREE.Color(open.ambient[0]).multiply(new THREE.Color(tint))} intensity={open.ambient[1] * ambient} />
      <Sun x={x} color={open.key[0]} power={open.key[1] * key} />
      {open.sky && (
        <mesh position={[x, 4, -14]}>
          <planeGeometry args={[40, 18]} />
          <meshBasicMaterial map={once(`sky-${name}`, () => gradient(open.sky as [string, string]))} color={mood === "worried" ? "#ccd4e6" : "#ffffff"} toneMapped={false} />
        </mesh>
      )}
      {/* 카메라가 높이 올라가도 벽 위가 보이지 않는 높이 */}
      {open.wall && (
        <mesh position={[0, 5, -3.1]} receiveShadow>
          <planeGeometry args={[160, 12]} />
          <meshLambertMaterial map={once(`wall-${name}`, () => cloth(open.wall as string, 64, 6, 0.12))} />
        </mesh>
      )}
      <mesh position={[0, 0, name === "harbor" ? 5.6 : 3]} rotation={[-Math.PI / 2, 0, 0]} receiveShadow>
        <planeGeometry args={[160, name === "harbor" ? 16.8 : 30]} />
        <meshLambertMaterial map={once(`floor-${name}`, () => cloth(open.floor, 80, name === "harbor" ? 9 : 16, 0.24))} />
      </mesh>
      {name === "harbor" &&
        [0, 1, 2, 3, 4].map((row) => (
          <mesh key={row} position={[x + 0.35 * Math.sin(time * 0.9 + row * 1.7), -0.35 + 0.05 * Math.sin(time * 1.3 + row), -3.4 - 1.9 * row]} rotation={[-1.35, 0, 0]}>
            <planeGeometry args={[30, 2.6]} />
            <meshLambertMaterial map={map} color={["#5b9bb5", "#66a5bd", "#74b0c5", "#84bbcc", "#98c7d2"][row]} />
          </mesh>
        ))}
      {cells.map((cell) => {
        const n = ((cell % KINDS) + KINDS) % KINDS;
        const back = once(`${name}-back-${n}`, () => mergeGeometries(open.back(n)));
        const front = once(`${name}-front-${n}`, () => mergeGeometries(open.front(n)));
        const [at, close] = [cell * WIDE, cell * WIDE - 2.3 - actor];
        const stir = open.sway ? 0.02 * Math.sin(time * 1.6 + cell) + 0.1 * Math.exp(-close * close) * Math.sin(time * 9) : 0;
        return (
          <group key={cell} position={[at, 0, 0]}>
            <mesh geometry={back} castShadow receiveShadow>
              <meshLambertMaterial vertexColors map={map} side={THREE.DoubleSide} />
            </mesh>
            {!near && (
              <mesh geometry={front} rotation={[0, 0, stir]}>
                <meshLambertMaterial vertexColors map={map} />
              </mesh>
            )}
          </group>
        );
      })}
    </>
  );
};
