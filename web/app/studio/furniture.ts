import { random } from "./cloth";
import * as THREE from "three";
import { mergeGeometries } from "three/examples/jsm/utils/BufferGeometryUtils.js";
import type { Lump } from "./cast";
import { dye, plank, puff, spun } from "./craft";

/** 창틀과 양쪽으로 묶은 커튼. 유리는 폭 1.24, 높이 0.94다. */
export const windowFrame = (color: string, curtain: [string, string]) =>
  mergeGeometries([
    ...[-0.48, 0.48].map((y) => plank([0, y, 0.05], [1.4, 0.1, 0.12], color)),
    ...[-0.65, 0, 0.65].map((x) => plank([x, 0, 0.05], [0.09, 0.96, 0.11], color)),
    puff(
      [-1, 1].flatMap((s) =>
        Array.from({ length: 3 }, (_, n): Lump => ({
          at: [s * (0.7 - n * 0.09), 0.04 + n * 0.03, 0.13],
          r: [0.07, 0.5 - n * 0.07, 0.06],
          turn: s * n * 0.13,
          color: curtain[n % 2],
        })),
      ),
    ),
  ]);

/** 기둥 네 개에 판을 얹은 선반. */
export const rack = (wide: number, levels: number[], deep: number, color: string) => {
  const top = levels[levels.length - 1] + 0.1;
  return mergeGeometries([
    ...levels.map((y) => plank([0, y, 0], [wide, 0.07, deep], color)),
    ...[-1, 1].flatMap((x) =>
      [-1, 1].map((z) =>
        plank([(x * wide) / 2, top / 2, z * (deep / 2 - 0.04)], [0.08, top, 0.08], color),
      ),
    ),
  ]);
};

/** 선반 한 칸에 폭과 높이가 조금씩 다른 것들을 늘어놓는다. */
const row = (
  seed: string,
  wide: number,
  [thin, thick]: [number, number],
  [low, high]: [number, number],
  make: (x: number, w: number, h: number, pick: number) => THREE.BufferGeometry[],
) => {
  const done: THREE.BufferGeometry[] = [];
  for (let x = -wide / 2 + 0.07, n = 0; ; n++) {
    const [w, h, pick] = ["w", "h", "c"].map((name) => random(`${seed}${name}${n}`));
    const size = thin + (thick - thin) * w;
    if (x + size > wide / 2 - 0.05) return mergeGeometries(done);
    done.push(...make(x + size / 2, size, low + (high - low) * h, pick));
    x += size + 0.02;
  }
};
export const books = (seed: string, wide: number, y: number, colors: string[]) =>
  row(seed, wide, [0.06, 0.11], [0.24, 0.36], (x, w, h, pick) => [
    plank([x, y + 0.04 + h / 2, 0], [w, h, 0.24], colors[Math.floor(pick * colors.length)]),
  ]);

/** 화분. */
export const plant = (pot: string, fine?: number) =>
  mergeGeometries([
    spun(
      [
        [0, 0],
        [0.17, 0.01],
        [0.21, 0.15],
        [0.25, 0.32],
        [0.29, 0.36],
        [0.28, 0.44],
        [0.2, 0.43],
        [0, 0.4],
      ],
      pot,
    ),
    puff(
      Array.from({ length: 11 }, (_, n): Lump => {
        const [lean, long] = [(n - 5) * 0.24, 0.42 - Math.abs(n - 5) * 0.025];
        return {
          at: [
            Math.sin(lean) * long * 1.1,
            0.42 + Math.cos(lean) * long,
            ((n * 7) % 5) * 0.05 - 0.1,
          ],
          r: [0.12, long, 0.05],
          turn: -lean,
          color: ["#5d9a68", "#78b37a", "#4b8359"][n % 3],
        };
      }),
      fine,
    ),
  ]);

/** 쪽지를 붙인 게시판. */
export const board = (color: string, notes: string[]) =>
  mergeGeometries([
    plank([0, 0, 0], [1.1, 0.8, 0.05], color),
    ...notes.map((note, n) =>
      plank([0, 0, 0], [0.24, 0.24, 0.03], note)
        .rotateZ((random(`note${n}`) - 0.5) * 0.3)
        .translate(-0.33 + (n % 3) * 0.33, n < 3 ? 0.17 : -0.17, 0.05),
    ),
  ]);

/** 스탠드의 기둥과 갓. */
export const lampPole = (tall: number, color: string) =>
  mergeGeometries([
    spun(
      [
        [0, 0],
        [0.2, 0.01],
        [0.21, 0.05],
        [0.05, 0.09],
        [0, 0.09],
      ],
      color,
    ),
    dye(new THREE.CapsuleGeometry(0.035, tall, 6, 12), color).translate(0, tall / 2 + 0.07, 0),
  ]);
export const lampShade = (color: string) =>
  spun(
    [
      [0.4, 0],
      [0.42, 0.03],
      [0.32, 0.22],
      [0.2, 0.42],
      [0.17, 0.45],
      [0, 0.46],
    ],
    color,
  );
