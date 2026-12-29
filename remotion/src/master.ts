// cast.ts가 이 파일을 부르므로 cast.ts에서는 타입만 가져온다
import type { Actor, Blob, Lump, Part } from "./cast";
import { mouthAt } from "./character";
import type { Spot } from "./parts";

/** 마스터. 코드 괄호 모양 뿔이 난 둥근 연보라 인형. 머리와 몸이 한 덩어리다. */
const LAVENDER = "#bda6e8";
const DEEP = "#a78dd9";
const HORN = "#7650bd";
const GOLD = "#f4c542";
const INK = "#1b1029";
const belly: Blob[] = [{ at: [0, 0.6], r: [0.4, 0.46], color: "#fbf3e6" }];

/** 몸 앞면에서 살짝 뜬 곳. 이마와 얼굴의 무늬를 붙인다. */
const onFace = (x: number, y: number, lift: number): Spot => [x, y, 0.45 * Math.sqrt(1 - (x / 0.57) ** 2 - ((y - 0.78) / 0.6) ** 2) + lift];

/** 점들을 따라 구슬을 촘촘히 놓는다. */
const stroke = (spots: Spot[], r: number, color: string, part: Part, fur = 0.008): Lump[] =>
  spots.slice(1).flatMap((to, k) =>
    Array.from({ length: 11 }, (_, n): Lump => {
      const [x, y, z] = spots[k].map((from, i) => from + (to[i] - from) * (n / 10));
      return { part, at: [x, y, z], r: [r, r, r], color, fur };
    }),
  );

const model = (lid: number): Lump[] => [
  ...[-1, 1].map((s): Lump => ({ part: `leg${s as 1 | -1}`, at: [s * 0.2, 0.135, 0.17], r: [0.135, 0.13, 0.19], color: DEEP, fur: 0.016 })),
  { part: "head", at: [0, 0.78, 0], r: [0.57, 0.6, 0.45], color: LAVENDER, fur: 0.022, paint: belly },
  // 왼쪽은 <, 오른쪽은 > 모양이고 꼭짓점이 바깥을 향한다
  ...[-1, 1].flatMap((s) => stroke([[s * 0.2, 1.66, 0], [s * 0.5, 1.48, 0], [s * 0.27, 1.28, 0]], 0.082, HORN, "head", 0.014)),
  // 화면에서 이마 오른쪽의 번개
  ...stroke([onFace(0.21, 1.31, 0.022), onFace(0.15, 1.22, 0.022), onFace(0.21, 1.225, 0.022), onFace(0.16, 1.14, 0.022)], 0.018, GOLD, "head", 0.004),
  ...[-1, 1].flatMap((s): Lump[] => [
    { part: `eye${s as 1 | -1}`, at: [s * 0.185, 0.95, 0.385], r: [0.098, 0.115, 0.055], yaw: s * 0.3, color: INK },
    { part: `eye${s as 1 | -1}`, at: [s * 0.188, 0.91, 0.425], r: [0.064, 0.05, 0.022], yaw: s * 0.3, color: "#4f2d86" },
    { part: `eye${s as 1 | -1}`, at: [s * 0.185 - 0.028, 0.978, 0.45], r: [0.03, 0.033, 0.012], color: "#ffffff" },
    { part: `eye${s as 1 | -1}`, at: [s * 0.185 + 0.032, 0.905, 0.452], r: [0.013, 0.013, 0.008], color: "#ffffff" },
    // 안쪽이 낮은 눈꺼풀. 자신만만하고 장난스럽게 보인다
    { part: "head", at: [s * 0.185, lid, 0.39], r: [0.104, 0.048, 0.075], turn: Math.PI + s * 0.33, half: true, color: LAVENDER, fur: 0.006 },
    // 앞에 모은 작은 두 손
    ...stroke([[s * 0.47, 0.66, 0.18], [s * 0.35, 0.48, 0.43]], 0.058, DEEP, `arm${s as 1 | -1}`, 0.014),
    ...stroke([[s * 0.35, 0.48, 0.43], [s * 0.1, 0.52, 0.47]], 0.055, DEEP, `hand${s as 1 | -1}`, 0.014),
    { part: `hand${s as 1 | -1}`, at: [s * 0.075, 0.525, 0.48], r: [0.072, 0.068, 0.062], color: DEEP, fur: 0.012 },
  ]),
  // 한쪽 입꼬리를 올린 입과 송곳니 하나
  { part: "mouth", at: [0.01, 0.785, 0.43], r: [0.115, 0.058, 0.04], half: true, color: "#52193a" },
  ...stroke([[-0.105, 0.762, 0.462], [0.01, 0.784, 0.474], [0.122, 0.808, 0.46], [0.15, 0.838, 0.448]], 0.01, INK, "head", 0.002),
  ...[0, 1, 2, 3, 4].map((n): Lump => ({ part: "head", at: [0.058, 0.782 - 0.009 * n, 0.492], r: [0.02 - 0.0038 * n, 0.012, 0.01], color: "#ffffff", fur: 0.002 })),
];

const joints: Actor["joints"] = {
  head: { at: [0, 0.3, 0] },
  mouth: { at: [0.01, 0.785, 0.43], on: "head" },
  leg1: { at: [0.2, 0.26, 0.08] },
  "leg-1": { at: [-0.2, 0.26, 0.08] },
  eye1: { at: [0.185, 0.95, 0.4], on: "head" },
  "eye-1": { at: [-0.185, 0.95, 0.4], on: "head" },
  "arm-1": { at: [-0.47, 0.66, 0.18], on: "head" },
  arm1: { at: [0.47, 0.66, 0.18], on: "head" },
  "hand-1": { at: [-0.35, 0.48, 0.43], on: "arm-1" },
  hand1: { at: [0.35, 0.48, 0.43], on: "arm1" },
};

export const MASTER: Actor = {
  calm: model(1.033),
  asking: model(1.078),
  joints,
  // 모은 손 가운데 오른쪽을 펴서 설명하고, 강조할 때는 두 손을 번쩍 편다
  pose: (acting) => {
    const { time, speech, wow } = acting;
    const open = mouthAt(acting);
    const lift = Math.max(speech * (0.55 + 0.35 * Math.sin(time * 1.7)), wow);
    return {
      head: { turn: [0.03 * speech * Math.sin(time * 4.6), 0, 0.04 * speech * Math.sin(time * 2.1)] },
      arm1: { turn: [0, 0, 0.25 * lift] },
      hand1: { turn: [0, 0, -(2.4 + 0.15 * Math.sin(time * 7)) * lift + 0.6 * wow] },
      "arm-1": { turn: [0, 0, -0.25 * wow] },
      "hand-1": { turn: [0, 0, 1.8 * wow] },
      // 늘린 뒤에 기울여야 입선과 어긋나지 않는다
      mouth: { turn: [0, 0, 0.2], size: [1, 1 + 1.1 * open, 1 + 0.6 * open] },
    };
  },
};
