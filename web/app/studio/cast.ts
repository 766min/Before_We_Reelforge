// 영상에 나오는 캐릭터. remotion/src/cast.ts에서 가져왔다
import type { Spot } from "./cloth";

export type Acting = {
  time: number;
  talking: boolean;
  speech: number; // 0~1. 말하는 동안 1이고, 장면의 처음과 끝에서 천천히 바뀐다
  wow: number; // 0~1. 중요한 일이 벌어지면 놀라 뛰어오른다
};

/** 입을 벌린 정도. 0이면 다물고 1이면 활짝 벌린다. 박자가 일정하면 기계처럼 보여서 크기를 바꾼다. */
const mouthAt = ({ time, talking, wow }: Acting) =>
  Math.max(
    talking ? Math.abs(Math.sin(time * 9.5)) * (0.75 + 0.25 * Math.sin(time * 3.7)) : 0,
    wow,
  );

/** 앞쪽에 번지듯 칠한 무늬. */
export type Blob = { at: [number, number]; r: [number, number]; color: string };

/** 따로 움직이는 부위. 이름이 없는 덩어리는 몸통이다. 숫자는 화면에서 왼쪽이 -1, 오른쪽이 1이다. */
export type Part = "head" | "jaw" | "mouth" | "lip" | "candy" | `arm${1 | -1}` | `hand${1 | -1}`;
type Joint = { at: Spot; on?: Part }; // 돌리는 중심과, 함께 따라 움직일 부위
export type Joints = { [part in Part]?: Joint };
export type Pose = { [part in Part]?: { turn?: Spot; move?: Spot; size?: Spot } };

/** 캐릭터를 이루는 덩어리 하나. 뒤에 적은 덩어리가 앞의 것을 덮는다. */
export type Lump = {
  part?: Part;
  at: Spot;
  r: Spot;
  color: string;
  turn?: number; // z축으로 기울인 각도
  yaw?: number; // 옆으로 돌린 각도
  fur?: number; // 털 길이. 0이면 매끈하다
  half?: boolean; // 아래쪽 절반만. 웃는 입에 쓴다
  paint?: Blob[]; // 경계가 흐린 무늬
  keep?: (x: number, y: number, z: number) => number; // 0보다 큰 곳만 남긴다. 0에서 멀수록 큰 값
};

const both = (make: (side: 1 | -1) => Lump[]): Lump[] => [...make(-1), ...make(1)];

const BEAD = "#1f1310";

/** 가는 팔다리. 점들을 이어 구슬처럼 촘촘히 놓는다. */
const limb = (joints: Spot[], r: number, color: string): Lump[] =>
  joints.slice(1).flatMap((to, k) =>
    Array.from({ length: 9 }, (_, n): Lump => {
      const [from, t] = [joints[k], n / 8];
      return {
        at: [
          from[0] + (to[0] - from[0]) * t,
          from[1] + (to[1] - from[1]) * t,
          from[2] + (to[2] - from[2]) * t,
        ],
        r: [r, r, r],
        color,
        fur: 0.012,
      };
    }),
  );

/** 부위 이름을 붙인다. 이미 붙은 것은 그대로 둔다. */
const as = (part: Part, lumps: Lump[]): Lump[] => lumps.map((lump) => ({ part, ...lump }));

/** 어깨, 팔꿈치, 손목을 잇는 팔. 팔꿈치 아래는 따로 움직인다. */
const arm = (
  s: 1 | -1,
  [shoulder, elbow, wrist]: Spot[],
  r: number,
  color: string,
  palm: Lump[] = [],
) => [
  ...as(`arm${s}`, limb([shoulder, elbow], r, color)),
  ...as(`hand${s}`, [...limb([elbow, wrist], r, color), ...palm]),
];
const armJoints = (s: 1 | -1, shoulder: Spot, elbow: Spot): Joints => ({
  [`arm${s}`]: { at: shoulder },
  [`hand${s}`]: { at: elbow, on: `arm${s}` },
});

/** 돌돌이. 바가지 머리에 작은 바나나를 얹은 아기 원숭이. */
const FUR = "#b07a55";
const CREAM = "#fbf0df";
const face: Blob[] = [
  ...[-1, 1].map((s): Blob => ({ at: [s * 0.335, 0.83], r: [0.075, 0.055], color: "#e59a84" })),
  ...[-1, 1].map((s): Blob => ({ at: [s * 0.19, 1.0], r: [0.13, 0.14], color: CREAM })),
  { at: [0, 0.775], r: [0.19, 0.155], color: CREAM },
];
/** 앞머리는 이마 위에서 일자로 자르고, 옆과 뒤는 귀까지 내린다. */
const bowl = (x: number, y: number, z: number) =>
  y -
  (z > 0
    ? 0.9 + 0.4 * Math.sqrt(Math.max(0, 1 - (x / 0.5) ** 4)) + 0.008 * Math.sin(x * 38)
    : 0.9 + 0.5 * z);
const MONKEY_ARMS: Spot[][] = [
  [
    [-0.27, 0.53, 0.05],
    [-0.39, 0.42, 0.11],
    [-0.41, 0.33, 0.16],
  ],
  [
    [0.27, 0.51, 0.05],
    [0.45, 0.47, 0.12],
    [0.54, 0.59, 0.17],
  ],
];
const monkey = (eye: "open" | "shut"): Lump[] => [
  ...Array.from({ length: 34 }, (_, n): Lump => {
    const a = -2.7 + n * 0.115;
    return {
      at: [0.39 + 0.19 * Math.cos(a), 0.31 + 0.19 * Math.sin(a), -0.13],
      r: [0.04, 0.04, 0.04],
      color: FUR,
      fur: 0.016,
    };
  }),
  { at: [0, 0.38, 0], r: [0.355, 0.33, 0.29], color: FUR, fur: 0.02 },
  ...both((s) => [
    { at: [s * 0.17, 0.08, 0.15], r: [0.105, 0.08, 0.15], color: FUR, fur: 0.016 },
    { at: [s * 0.17, 0.085, 0.26], r: [0.074, 0.059, 0.055], color: CREAM, fur: 0.01 },
    ...as("head", [
      { at: [s * 0.52, 0.88, -0.02], r: [0.125, 0.14, 0.07], color: FUR, fur: 0.016 },
      { at: [s * 0.535, 0.88, 0.03], r: [0.08, 0.092, 0.042], color: CREAM, fur: 0.01 },
    ]),
  ]),
  // 한 손은 내리고 한 손은 흔든다
  ...arm(-1, MONKEY_ARMS[0], 0.066, FUR, [
    { at: [-0.41, 0.28, 0.175], r: [0.075, 0.072, 0.068], color: CREAM, fur: 0.01 },
  ]),
  ...arm(1, MONKEY_ARMS[1], 0.066, FUR, [
    { at: [0.56, 0.65, 0.19], r: [0.078, 0.076, 0.068], color: CREAM, fur: 0.01 },
  ]),
  ...as("head", [
    { at: [0, 1.0, 0], r: [0.52, 0.5, 0.47], color: FUR, fur: 0.018, paint: face },
    { at: [0, 0.79, 0.32], r: [0.21, 0.155, 0.15], color: FUR, fur: 0.014, paint: face },
    { at: [0, 1.0, 0], r: [0.555, 0.54, 0.51], color: "#1c1718", fur: 0.026, keep: bowl },
    ...both((s) => [
      { at: [s * 0.034, 0.884, 0.449], r: [0.02, 0.014, 0.012], color: "#17100e" },
      ...(eye === "open"
        ? ([
            {
              at: [s * 0.19, 0.995, 0.43],
              r: [0.073, 0.081, 0.034],
              yaw: s * 0.3,
              color: "#100c0c",
            },
            { at: [s * 0.19 + 0.022, 1.025, 0.457], r: [0.025, 0.026, 0.012], color: "#ffffff" },
            { at: [s * 0.19 - 0.022, 0.962, 0.459], r: [0.012, 0.012, 0.008], color: "#ffffff" },
          ] as Lump[])
        : Array.from({ length: 24 }, (_, n): Lump => {
            const x = 0.12 + n * 0.0061;
            return {
              at: [
                s * x,
                0.985 - 0.012 * (n / 23 - 0.5),
                0.47 * Math.sqrt(1 - (x / 0.52) ** 2) + 0.008,
              ],
              r: [0.0145, 0.0145, 0.012],
              color: "#100c0c",
              fur: 0.004,
            };
          })),
    ]),
    // 입 주위를 두른 선과 멍하게 다문 입
    { part: "lip", at: [0, 0.765, 0.435], r: [0.098, 0.064, 0.055], color: CREAM, fur: 0.008 },
    { part: "mouth", at: [0, 0.767, 0.484], r: [0.04, 0.015, 0.014], color: "#0d0a0a" },
    ...Array.from({ length: 80 }, (_, n): Lump => {
      const a = (n / 80) * Math.PI * 2;
      const wobble = 1 + 0.03 * Math.sin(3 * a + 1);
      const [x, y] = [0.125 * wobble * Math.cos(a), 0.765 + 0.08 * wobble * Math.sin(a)];
      const front = 0.32 + 0.15 * Math.sqrt(1 - (x / 0.21) ** 2 - ((y - 0.79) / 0.155) ** 2);
      const cheek = 0.47 * Math.sqrt(1 - (x / 0.52) ** 2 - ((y - 1) / 0.5) ** 2);
      return {
        at: [x, y, Math.max(front, cheek) + 0.008],
        r: [0.0095, 0.0095, 0.0095],
        color: "#33211a",
        fur: 0.01,
      };
    }),
    // 짧고 통통한 바나나. 작은 얼굴이 있다
    ...Array.from({ length: 34 }, (_, n): Lump => {
      const [t, bend] = [n / 33, -1 + (n / 33) * 2];
      const thick = 0.026 + 0.046 * Math.sin(Math.PI * t) ** 0.7;
      return {
        at: [0.18 * Math.sin(bend), 1.785 - 0.18 * Math.cos(bend), 0.08],
        r: [thick, thick, thick],
        color: "#ffd23f",
        fur: 0.005,
      };
    }),
    { at: [-0.16, 1.697, 0.08], r: [0.02, 0.02, 0.02], color: "#6b4a2b", fur: 0.004 },
    ...limb(
      [
        [0.152, 1.69, 0.08],
        [0.182, 1.742, 0.08],
      ],
      0.0155,
      "#a8a13a",
    ),
    { at: [0.185, 1.748, 0.08], r: [0.018, 0.014, 0.018], color: "#6b4a2b", fur: 0.003 },
    ...both((s) => [
      { at: [s * 0.036, 1.622, 0.148], r: [0.0105, 0.012, 0.007], color: "#2a1a10" },
      { at: [s * 0.066, 1.607, 0.146], r: [0.014, 0.009, 0.007], color: "#f49a62" },
    ]),
    ...Array.from({ length: 9 }, (_, n): Lump => {
      const x = -0.014 + n * 0.0035;
      return { at: [x, 1.6 + 38 * x * x, 0.1515], r: [0.0036, 0.0036, 0.0036], color: "#2a1a10" };
    }),
  ]),
];

/** 수성. 양손을 허리에 얹은 건방진 펭귄이다. */
const penguin = (eye: "open" | "half"): Lump[] => {
  const [coat, white, beak] = ["#2f3a56", "#f7f1e6", "#f39a35"];
  return [
    { at: [0, 0.2, -0.32], r: [0.1, 0.05, 0.13], color: coat, fur: 0.014 },
    { at: [0, 0.47, 0], r: [0.39, 0.42, 0.34], color: coat, fur: 0.02 },
    { at: [0, 0.43, 0.09], r: [0.315, 0.365, 0.285], color: white, fur: 0.018 },
    ...both((s) => [
      {
        at: [s * 0.17, 0.045, 0.13],
        r: [0.13, 0.045, 0.17],
        yaw: s * 0.25,
        color: beak,
        fur: 0.008,
      },
      ...[-0.075, 0, 0.075].map((x): Lump => ({
        at: [s * 0.21 + x, 0.04, 0.29 - Math.abs(x) * 0.4],
        r: [0.042, 0.036, 0.06],
        color: beak,
        fur: 0.008,
      })),
      ...arm(
        s,
        [
          [s * 0.34, 0.68, 0],
          [s * 0.62, 0.52, 0.02],
          [s * 0.4, 0.34, 0.17],
        ],
        0.062,
        coat,
      ),
    ]),
    // 머리와 하트 모양 얼굴
    ...as("head", [
      { at: [0, 1.04, 0], r: [0.47, 0.41, 0.42], color: coat, fur: 0.02 },
      { at: [0, 0.93, 0.06], r: [0.38, 0.26, 0.365], color: white, fur: 0.016 },
      ...both((s) => [
        { at: [s * 0.165, 1.02, 0.22], r: [0.195, 0.215, 0.215], color: white, fur: 0.016 },
        // 눈은 옆을 흘겨본다
        { at: [s * 0.165, 1.04, 0.37], r: [0.112, 0.118, 0.085], color: "#ffffff" },
        { at: [s * 0.165 + 0.028, 1.03, 0.435], r: [0.058, 0.064, 0.03], color: BEAD },
        {
          at: [s * 0.165 + 0.046, eye === "half" ? 1.02 : 1.055, 0.459],
          r: [0.018, 0.019, 0.01],
          color: "#ffffff",
        },
        {
          at: [s * 0.165, eye === "half" ? 1.055 : 1.095, 0.355],
          r: [0.128, eye === "half" ? 0.12 : 0.08, 0.122],
          turn: Math.PI + s * 0.16,
          half: true,
          color: coat,
          fur: 0.008,
        },
      ]),
      // 눈썹 한쪽만 치켜올린다
      ...(eye === "open"
        ? ([
            {
              at: [-0.165, 1.165, 0.4],
              r: [0.135, 0.04, 0.055],
              turn: -0.26,
              color: "#12182a",
              fur: 0.012,
            },
            {
              at: [0.185, 1.235, 0.385],
              r: [0.135, 0.04, 0.055],
              turn: 0.28,
              color: "#12182a",
              fur: 0.012,
            },
          ] as Lump[])
        : []),
      // 한쪽 입꼬리만 올린 부리
      { at: [0.005, 0.868, 0.42], r: [0.115, 0.03, 0.095], turn: 0.16, color: "#5b211c" },
      {
        part: "jaw",
        at: [0.01, 0.855, 0.43],
        r: [0.125, 0.04, 0.11],
        turn: 0.16,
        color: "#d9772a",
        fur: 0.006,
      },
      { at: [0, 0.895, 0.45], r: [0.165, 0.055, 0.15], turn: 0.16, color: beak, fur: 0.008 },
      // 부리 한쪽 끝에 삐딱하게 문 줄무늬 사탕. 빨간 줄은 나선으로 감는다
      ...Array.from({ length: 44 }, (_, n): Lump => ({
        part: "candy",
        at: [0.09 + 0.0026 * n, 0.878 - 0.003 * n, 0.5 + 0.0032 * n],
        r: [0.03, 0.03, 0.03],
        color: "#fffaf2",
      })),
      ...Array.from({ length: 150 }, (_, n): Lump => {
        const [far, x, y] = [0.0015 * n, 0.02 * Math.cos(n * 0.17), 0.02 * Math.sin(n * 0.17)];
        return {
          part: "candy",
          at: [
            0.09 + 0.511 * far + 0.755 * x - 0.412 * y,
            0.878 - 0.589 * far + 0.655 * x + 0.475 * y,
            0.5 + 0.629 * far + 0.779 * y,
          ],
          r: [0.0145, 0.0145, 0.0145],
          color: "#d8263a",
        };
      }),
    ]),
  ];
};

/** 이음. 볼이 빵빵한 아기 병아리가 머리에 새싹을 달고 목도리를 둘렀다. */
const YELLOW = "#ffdd45";
const PINK = "#f592ab";
const ORANGE = "#ee7f36";
const LEAF = "#76bd62";
const SCARF = "#55b3a4";
const duck = (eye: "calm" | "asking"): Lump[] => [
  { at: [0, 0.3, -0.28], r: [0.11, 0.09, 0.12], color: YELLOW, fur: 0.026 },
  { at: [0, 0.37, 0], r: [0.35, 0.33, 0.3], color: YELLOW, fur: 0.028 },
  ...both((s) => [
    {
      at: [s * 0.15, 0.045, 0.12],
      r: [0.085, 0.045, 0.13],
      yaw: s * 0.3,
      color: ORANGE,
      fur: 0.008,
    },
    ...[-1, 0, 1].map((n): Lump => ({
      at: [s * 0.17 + n * 0.055, 0.042, 0.22 - Math.abs(n) * 0.02],
      r: [0.036, 0.038, 0.05],
      color: ORANGE,
      fur: 0.008,
    })),
    {
      part: `arm${s}`,
      at: [s * 0.37, 0.4, 0.07],
      r: [0.085, 0.17, 0.11],
      turn: s * 0.6,
      color: YELLOW,
      fur: 0.026,
    },
  ]),
  // 목도리
  ...Array.from({ length: 64 }, (_, n): Lump => {
    const a = (n / 64) * Math.PI * 2;
    return {
      at: [0.31 * Math.cos(a), 0.605 + 0.012 * Math.sin(a), 0.285 * Math.sin(a) + 0.01],
      r: [0.055, 0.055, 0.055],
      color: SCARF,
      fur: 0.014,
    };
  }),
  ...limb(
    [
      [0.12, 0.6, 0.3],
      [0.17, 0.4, 0.33],
    ],
    0.05,
    SCARF,
  ),
  { at: [0.115, 0.6, 0.31], r: [0.062, 0.058, 0.05], color: SCARF, fur: 0.014 },
  ...as("head", [
    { at: [0, 1.0, 0], r: [0.47, 0.45, 0.42], color: YELLOW, fur: 0.03 },
    // 빵빵한 볼
    ...both((s) => [
      { at: [s * 0.325, 0.85, 0.24], r: [0.185, 0.175, 0.16], color: PINK, fur: 0.036 },
    ]),
    // 작은 점눈
    ...both((s) => [
      { at: [s * 0.155, 1.0, 0.408], r: [0.034, 0.037, 0.03], color: "#17100e" },
      { at: [s * 0.155 + 0.01, 1.013, 0.435], r: [0.008, 0.008, 0.006], color: "#ffffff" },
    ]),
    // 아주 굵은 눈썹. 안쪽 끝은 올라가고 바깥 끝은 휘어 내려와 걱정스럽다. 물을 때는 더 치켜든다
    ...both((s) =>
      Array.from({ length: 24 }, (_, n): Lump => {
        const t = n / 23; // 0은 안쪽, 1은 바깥쪽 끝
        const y = (eye === "asking" ? 1.155 : 1.13) - 0.02 * t - 0.055 * t * t;
        return {
          at: [s * (0.065 + 0.19 * t), y, 0.445 - 0.07 * t * t],
          r: [0.038, 0.038, 0.026],
          color: "#0d0a0a",
          fur: 0.006,
        };
      }),
    ),
    // 두툼하고 넓은 부리. 위아래 사이에 좁고 어두운 선이 보인다
    { part: "mouth", at: [0, 0.868, 0.45], r: [0.11, 0.014, 0.05], color: "#2a0d0a" },
    { part: "jaw", at: [0, 0.832, 0.45], r: [0.125, 0.043, 0.09], color: "#e8722c", fur: 0.007 },
    { at: [0, 0.912, 0.465], r: [0.15, 0.052, 0.105], color: ORANGE, fur: 0.007 },
    // 새싹
    ...limb(
      [
        [0, 1.42, 0.02],
        [0.006, 1.545, 0.03],
      ],
      0.0135,
      LEAF,
    ),
    ...both((s) => [
      {
        at: [s * 0.075, 1.575, 0.03],
        r: [0.085, 0.036, 0.026],
        turn: s * 0.42,
        color: LEAF,
        fur: 0.007,
      },
    ]),
  ]),
];

export type Actor = {
  calm: Lump[];
  asking: Lump[];
  joints: Joints;
  pose: (acting: Acting) => Pose;
};

const HEAD: Joints = { head: { at: [0, 0.6, 0] } };
/** 말하는 동안 고개를 가볍게 끄덕이고 갸웃한다. */
const nod = ({ time, speech }: Acting): Pose => ({
  head: { turn: [0.035 * speech * Math.sin(time * 4.6), 0, 0.045 * speech * Math.sin(time * 2.1)] },
});
/** 0과 1 사이를 천천히 오간다. 1에 잠시 머문다. */
const swing = (time: number, speed: number) => {
  const t = Math.min(1, Math.max(0, 0.5 + 0.9 * Math.sin(time * speed)));
  return t * t * (3 - 2 * t);
};

// 모습이 없는 화자는 배경만 보인다
export const ACTORS: Record<string, Actor | undefined> = {
  doldori: {
    calm: monkey("open"),
    asking: monkey("shut"),
    joints: {
      ...HEAD,
      ...armJoints(-1, MONKEY_ARMS[0][0], MONKEY_ARMS[0][1]),
      ...armJoints(1, MONKEY_ARMS[1][0], MONKEY_ARMS[1][1]),
      lip: { at: [0, 0.765, 0.435], on: "head" },
      mouth: { at: [0, 0.767, 0.484], on: "head" },
    },
    // 한 손은 계속 흔들고, 다른 손은 가끔 들어 설명한다
    pose: (acting) => {
      const { time, speech, wow } = acting;
      const open = mouthAt(acting);
      const chat = speech * (1 - wow); // 놀라면 하던 손짓을 멈추고 두 팔을 번쩍 든다
      const lift = chat * swing(time, 1.9);
      return {
        ...nod(acting),
        arm1: { turn: [0, 0, 0.12 * chat * Math.sin(time * 3) + 0.55 * wow] },
        hand1: { turn: [0, 0, 0.32 * chat * Math.sin(time * 7) - 0.25 * wow] },
        "arm-1": { turn: [0, 0, -0.55 * lift - 1.05 * wow] },
        "hand-1": { turn: [0, 0, -1.5 * lift - 1.5 * wow] },
        lip: { size: [1, 1 + 0.2 * open, 1] },
        mouth: { size: [1 - 0.1 * open, 1 + 3.3 * open, 1 + 0.9 * open] },
      };
    },
  },
  suseong: {
    calm: penguin("open"),
    asking: penguin("half"),
    joints: {
      ...HEAD,
      ...armJoints(-1, [-0.34, 0.68, 0], [-0.62, 0.52, 0.02]),
      ...armJoints(1, [0.34, 0.68, 0], [0.62, 0.52, 0.02]),
      jaw: { at: [0, 0.87, 0.34], on: "head" },
      candy: { at: [0.09, 0.878, 0.5], on: "head" },
    },
    // 한 손은 허리에 둔 채 다른 손을 들어 가르치듯 까딱거린다
    pose: (acting) => {
      const { time, speech, wow } = acting;
      const open = mouthAt(acting);
      const lift = Math.max(speech * swing(time, 1.7), wow);
      return {
        ...nod(acting),
        "arm-1": { turn: [0, 0, -0.45 * lift] },
        "hand-1": { turn: [0, 0, -(3.2 + 0.16 * Math.sin(time * 8)) * lift] },
        arm1: { turn: [0, 0, 0.45 * wow] },
        hand1: { turn: [0, 0, 3.2 * wow] },
        jaw: { turn: [0.55 * open, 0, 0] },
        candy: { turn: [0.2 * open, 0, 0.12 * speech * Math.sin(time * 5)] },
      };
    },
  },
  ieum: {
    calm: duck("calm"),
    asking: duck("asking"),
    joints: {
      ...HEAD,
      "arm-1": { at: [-0.285, 0.52, 0.07] },
      arm1: { at: [0.285, 0.52, 0.07] },
      jaw: { at: [0, 0.875, 0.36], on: "head" },
      mouth: { at: [0, 0.868, 0.45], on: "head" },
    },
    // 신이 나서 두 날개를 파닥거린다
    pose: (acting) => {
      const { time, speech, wow } = acting;
      const open = mouthAt(acting);
      const flap =
        (0.2 + 0.95 * swing(time, 1.6) * Math.abs(Math.sin(time * 6))) * speech + 1.4 * wow;
      return {
        ...nod(acting),
        arm1: { turn: [0, 0, flap] },
        "arm-1": { turn: [0, 0, -flap] },
        jaw: { turn: [0.45 * open, 0, 0], move: [0, -0.015 * open, 0] },
        mouth: { size: [1, 1 + 1.8 * open, 1] },
      };
    },
  },
};
