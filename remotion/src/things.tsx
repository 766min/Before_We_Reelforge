import { useMemo } from "react";
import * as THREE from "three";
import { mergeGeometries } from "three/examples/jsm/utils/BufferGeometryUtils.js";
import type { Lump } from "./cast";
import { cutout, dye, plank, puff, spun, Woolly } from "./craft";
import { rack } from "./furniture";
import { paint, wool } from "./parts";
import { FONT } from "./theme";

/** 설명하는 물건. 바닥이 0이고 폭은 1쯤이다. top은 담은 것이 놓이는 높이, out은 그만큼 앞으로 내는 거리, tag는 이름표의 [높이, 앞]이다. */
type Thing = { make: () => THREE.BufferGeometry; top: number; out?: number; tag: [number, number] };

const box = () => {
  const [main, rib] = ["#3f86a8", "#357391"];
  return mergeGeometries([
    plank([0, 0.05, 0], [1.1, 0.1, 0.78], rib, 0.2),
    plank([0, 0.36, 0.36], [1.1, 0.6, 0.07], main, 0.2),
    plank([0, 0.36, -0.36], [1.1, 0.6, 0.07], main, 0.2),
    ...[-0.52, 0.52].map((x) => plank([x, 0.36, 0], [0.07, 0.6, 0.78], main, 0.2)),
    ...[-0.52, -0.35, 0.35, 0.52].map((x) => plank([x, 0.36, 0.4], [0.07, 0.64, 0.05], rib, 0.3)),
  ]);
};
const drum = () =>
  mergeGeometries([
    spun([[0, 0], [0.4, 0], [0.45, 0.05], [0.45, 0.4], [0.45, 0.72], [0.4, 0.78], [0.3, 0.74], [0, 0.72]], "#e2a13c"),
    ...[0.2, 0.62].map((y) => dye(new THREE.TorusGeometry(0.45, 0.03, 8, 36), "#b9772a").rotateX(Math.PI / 2).translate(0, y, 0)),
  ]);
const house = () =>
  mergeGeometries([
    plank([0, 0.42, 0], [1.05, 0.84, 0.8], "#f3dfc0", 0.12),
    cutout([[-0.68, 0.8], [0.68, 0.8], [0, 1.36]], 0.86, "#c65f45").translate(0, 0, -0.43),
    plank([-0.24, 0.3, 0.41], [0.28, 0.5, 0.05], "#7b5138", 0.2),
    plank([0.26, 0.38, 0.41], [0.3, 0.26, 0.04], "#8fc4d8", 0.2),
    plank([0.34, 1.25, -0.1], [0.14, 0.4, 0.14], "#9c5a45", 0.2),
  ]);
const tree = () =>
  mergeGeometries([
    dye(new THREE.CapsuleGeometry(0.09, 0.9, 6, 12), "#8a6244").translate(0, 0.45, 0),
    puff([[0, 1.2, 0, 0.42], [-0.32, 1.0, 0.05, 0.28], [0.33, 1.03, 0.05, 0.3]].map(([x, y, z, r]): Lump => ({ at: [x, y, z], r: [r, r * 0.88, r], color: "#69a85c" }))),
  ]);
const server = () =>
  mergeGeometries([
    plank([0, 0.62, 0], [0.78, 1.24, 0.62], "#56607a", 0.12),
    ...[0.24, 0.5, 0.76, 1.02].flatMap((y, n) => [plank([0, y, 0.32], [0.64, 0.17, 0.04], "#333b52", 0.3), puff([{ at: [0.23, y, 0.35], r: [0.03, 0.03, 0.02], color: n % 2 ? "#ffcf5c" : "#7fe39a" }])]),
  ]);
const laptop = () => mergeGeometries([plank([0, 0.34, 0], [1.0, 0.08, 0.7], "#a9744f", 0.2), ...[-0.42, 0.42].map((x) => plank([x, 0.16, 0], [0.08, 0.32, 0.6], "#8c5d3e", 0.2)), plank([0, 0.41, 0.08], [0.78, 0.05, 0.46], "#cfd5e2"), plank([0, 0.68, -0.18], [0.8, 0.54, 0.05], "#4a5370", 0.3), plank([0, 0.68, -0.15], [0.68, 0.42, 0.03], "#23304f", 0.3), ...[0, 1, 2].map((n) => plank([-0.12 + 0.06 * n, 0.79 - 0.1 * n, -0.13], [0.34, 0.035, 0.02], ["#7fd1ff", "#ffb86b", "#a5e075"][n]))]);
const gauge = () => mergeGeometries([spun([[0, 0], [0.3, 0], [0.3, 0.06], [0.07, 0.12], [0.06, 0.55], [0, 0.55]], "#6e7687"), dye(new THREE.CylinderGeometry(0.38, 0.38, 0.14, 36), "#f4ead6").rotateX(Math.PI / 2).translate(0, 0.86, 0), dye(new THREE.TorusGeometry(0.38, 0.045, 8, 36), "#c65f45").translate(0, 0.86, 0.06), plank([0, 0, 0], [0.05, 0.3, 0.04], "#2f3446").translate(0, 0.12, 0).rotateZ(-0.6).translate(0, 0.86, 0.1)]);
const mold = () => mergeGeometries(["#7fb3c8", "#e2a13c", "#c65f45", "#69a85c"].map((color, n) => plank([0, 0.12 + 0.17 * n, 0], [0.95 - 0.06 * n, 0.15, 0.7], color)));
const block = () => mergeGeometries([plank([0, 0.4, 0], [0.8, 0.8, 0.7], "#8f7fc0", 0.16), plank([0, 0.4, 0.34], [0.6, 0.6, 0.05], "#a99bd4", 0.2)]);

const file = () => mergeGeometries([cutout([[-0.17, 0], [0.17, 0], [0.17, 0.32], [0.07, 0.42], [-0.17, 0.42]], 0.03, "#fffaf0"), ...[0.1, 0.19, 0.28].map((y) => plank([-0.01, y, 0.07], [0.22, 0.03, 0.02], "#5b8fd0"))]);
const letter = () => mergeGeometries([plank([0, 0.16, 0], [0.46, 0.3, 0.05], "#fff3da", 0.2), cutout([[-0.2, 0.3], [0.2, 0.3], [0, 0.13]], 0.01, "#e58a6e").translate(0, 0, 0.03), puff([{ at: [0, 0.16, 0.08], r: [0.04, 0.04, 0.02], color: "#b8402c" }])]);
const fruit = () => puff([{ at: [0, 0.16, 0], r: [0.17, 0.16, 0.16], color: "#d9503f" }, { at: [0.06, 0.35, 0], r: [0.08, 0.03, 0.03], turn: 0.5, color: "#69a85c" }]);
const key = () => mergeGeometries([dye(new THREE.TorusGeometry(0.1, 0.035, 8, 24), "#e8b23a").translate(0, 0.32, 0), plank([0, 0.11, 0], [0.06, 0.26, 0.06], "#e8b23a"), ...[0.02, 0.1].map((y) => plank([0.06, y, 0], [0.1, 0.045, 0.05], "#e8b23a"))]);
const bug = () => puff([{ at: [0, 0.14, 0], r: [0.2, 0.14, 0.15], color: "#c8433a" }, { at: [0, 0.17, 0.13], r: [0.09, 0.08, 0.07], color: "#2b2024" }, ...[-0.1, 0.1].map((x): Lump => ({ at: [x, 0.24, 0.05], r: [0.04, 0.03, 0.04], color: "#2b2024" }))]);

export const THINGS: Record<string, Thing> = {
  container: { make: box, top: 0.34, tag: [0.37, 0.44] },
  drum: { make: drum, top: 0.74, tag: [0.42, 0.48] },
  house: { make: house, top: 1.2, tag: [0.8, 0.5] },
  shelf: { make: () => rack(0.95, [0.1, 0.5, 0.9], 0.45, "#a9744f"), top: 0.54, tag: [0.96, 0.26] },
  tree: { make: tree, top: 0.92, out: 0.62, tag: [0.36, 0.2] },
  server: { make: server, top: 1.24, tag: [1.24, 0.34] },
  laptop: { make: laptop, top: 0.44, tag: [0.2, 0.36] },
  gauge: { make: gauge, top: 1.2, tag: [0.32, 0.2] },
  mold: { make: mold, top: 0.72, tag: [0.36, 0.4] },
  block: { make: block, top: 0.8, tag: [0.4, 0.4] },
  file: { make: file, top: 0, tag: [0, 0] },
  letter: { make: letter, top: 0, tag: [0, 0] },
  fruit: { make: fruit, top: 0, tag: [0, 0] },
  key: { make: key, top: 0, tag: [0, 0] },
  bug: { make: bug, top: 0, tag: [0, 0] },
};

const made = new Map<string, unknown>();
/** 브라우저 탭마다 한 번만 만든다. */
export const once = <T,>(name: string, make: () => T): T => {
  if (!made.has(name)) made.set(name, make());
  return made.get(name) as T;
};

/** 크림색 천에 쓴 이름표. */
export const Tag = ({ text }: { text: string }) => {
  const { map, wide } = useMemo(
    () =>
      once(`tag-${text}`, () => {
        const long = 140 + [...text].reduce((sum, one) => sum + (one.charCodeAt(0) > 255 ? 66 : 40), 0);
        const map = wool(long, 160, (pen) => {
          pen.beginPath();
          pen.roundRect(0, 0, long, 160, 60);
          pen.clip(); // 둥근 모서리 밖은 비워 둔다
          pen.fillStyle = "#fff6e2";
          pen.fillRect(0, 0, long, 160);
          pen.strokeStyle = "#c9a87a";
          pen.lineWidth = 4;
          pen.setLineDash([18, 12]); // 바느질
          pen.beginPath();
          pen.roundRect(13, 13, long - 26, 134, 47);
          pen.stroke();
          pen.setLineDash([]);
          pen.fillStyle = pen.strokeStyle = "#3a2a20";
          pen.font = `520 70px ${FONT}`;
          pen.lineWidth = 3.2; // 자막처럼 획의 모서리를 둥글게 한다
          pen.lineJoin = "round";
          pen.textAlign = "center";
          pen.textBaseline = "middle";
          pen.fillText(text, long / 2, 84);
          pen.strokeText(text, long / 2, 84);
        }, 8, 0.05);
        return { map, wide: long / 160 };
      }),
    [text],
  );
  return (
    <mesh castShadow>
      <planeGeometry args={[wide * 0.24, 0.24]} />
      <meshLambertMaterial map={map} alphaTest={0.5} side={THREE.DoubleSide} />
    </mesh>
  );
};

/** 물건 하나. 털은 가까이서도 성기지 않게 심는다. */
export const Body = ({ kind }: { kind: string }) => {
  const shape = once(`thing-${kind}`, (THINGS[kind] ?? THINGS.block).make);
  return <Woolly shape={shape} fur={0.016} dense={7000} wide={0.005} />;
};

/** 발밑에 이는 먼지와 반짝임에 쓰는 동그란 점. */
export const dot = () =>
  once("dot", () =>
    paint(64, 64, (pen) => {
      const fill = pen.createRadialGradient(32, 32, 0, 32, 32, 32);
      fill.addColorStop(0, "rgba(255,255,255,1)");
      fill.addColorStop(0.5, "rgba(255,255,255,0.7)");
      fill.addColorStop(1, "rgba(255,255,255,0)");
      pen.fillStyle = fill;
      pen.fillRect(0, 0, 64, 64);
    }),
  );
