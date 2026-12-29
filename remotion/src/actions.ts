import * as THREE from "three";
import type { Actor, Part, Pose } from "./cast";
import type { ActorState } from "./direction";
import type { Spot } from "./parts";

// 팔을 내린 모습이 캐릭터마다 달라서 각도 대신 "손이 향할 방향"으로 행동을 적는다.
// 방향은 몸에서 본 것이다: x는 화면 오른쪽, y는 위, z는 앞
type Reach = Partial<Record<1 | -1, Spot>>;
type Doing = {
  arms?: Reach;
  head?: Spot; // 고개를 더 돌리는 각도
  lean?: number; // 앞으로 숙이는 정도
  up?: number; // 뛰어오르거나 앉은 높이
  squash?: number; // 몸을 위로 늘이는 정도. 0보다 작으면 웅크린다
  legs?: number; // 두 다리를 앞으로 드는 각도
  eyes?: number; // 눈 크기
  gaze?: [number, number];
};

const wave = (t: number, speed: number) => Math.sin(t * speed);

/** 행동 모음. t는 시작한 뒤 지난 초, to는 대상이 있는 방향이다. */
export const ACTIONS: Record<string, (t: number, to: Spot) => Doing> = {
  point: (t, to) => {
    const side = to[0] < 0 ? -1 : 1;
    return { arms: { [side]: to }, head: [0, 0.35 * side, 0], lean: 0.06, gaze: [0.6 * side, 0], squash: 0.03 * Math.exp(-t * 6) * wave(t, 20) };
  },
  hold: (t) => ({ arms: { 1: [-0.25, -0.3, 1], [-1]: [0.25, -0.3, 1] }, head: [0.12, 0, 0], gaze: [0, -0.5], up: 0.01 * wave(t, 6) }),
  put: () => ({ arms: { 1: [-0.1, 0.35, 1], [-1]: [0.1, 0.35, 1] }, lean: 0.24, head: [0.15, 0, 0], gaze: [0, -0.7] }),
  push: (t) => {
    const hit = Math.min(1, t / 0.32);
    return { arms: { 1: [0, 0.15, 1], [-1]: [0, 0.15, 1] }, lean: hit < 1 ? -0.22 + 0.62 * hit ** 3 : 0.4 * Math.exp(-(t - 0.32) * 3), eyes: 0.75 };
  },
  look: (t) => ({ arms: { 1: [0.2, 0.75, 0.8] }, lean: 0.32, squash: -0.07, head: [0.1, 0.2 * wave(t, 3), 0], eyes: 1.12, gaze: [0.7 * wave(t, 3), -0.4] }),
  think: (t) => ({ arms: { 1: [-0.55, 0.75, 0.85] }, head: [-0.12, 0.12, 0.17 + 0.03 * wave(t, 3)], gaze: [0.7, 0.9] }),
  gasp: (t) => ({ arms: { 1: [0.8, 0.9, 0.25], [-1]: [-0.8, 0.9, 0.25] }, lean: -0.16, up: 0.22 * Math.max(0, wave(Math.min(t, 0.4), 7.85)), squash: 0.07 * Math.exp(-t * 3), eyes: 1.28, head: [-0.08, 0, 0] }),
  shrug: (t) => ({ arms: { 1: [1, 0.25, 0.5], [-1]: [-1, 0.25, 0.5] }, head: [0, 0, 0.2 * Math.min(1, t * 5)], squash: -0.03, gaze: [-0.5, 0.3] }),
  cheer: (t) => ({ arms: { 1: [0.5, 1, 0.1], [-1]: [-0.5, 1, 0.1] }, up: 0.16 * Math.abs(wave(t, 8)), squash: 0.05 * wave(t, 16), head: [-0.1, 0, 0] }),
  self: (t) => ({ arms: { 1: [-0.75, -0.05, 0.75], [-1]: [0.75, -0.05, 0.75] }, eyes: 1.18, head: [0.16, 0, 0.08 * wave(t, 5)], gaze: [0, -0.8] }),
  sit: (t) => ({ up: -0.1, legs: -1.25, squash: -0.05, arms: { 1: [0.5, -0.7, 0.5], [-1]: [-0.5, -0.7, 0.5] }, head: [0.05, 0, 0.07 * wave(t, 1.8)], eyes: 0.7 }),
  nod: (t) => ({ head: [0.2 * wave(t, 9), 0, 0], lean: 0.05 }),
  wave: (t) => ({ arms: { 1: [0.65, 1, 0.3 + 0.3 * wave(t, 11)] }, lean: 0.08, head: [0, 0, -0.08] }),
};

const quat = (turn: Spot = [0, 0, 0]) => new THREE.Quaternion().setFromEuler(new THREE.Euler(...turn));
const spot = (q: THREE.Quaternion): Spot => {
  const { x, y, z } = new THREE.Euler().setFromQuaternion(q);
  return [x, y, z];
};
const way = (from: Spot, to: Spot) => new THREE.Vector3(...to).sub(new THREE.Vector3(...from)).normalize();

/** 어깨와 팔꿈치를 돌려 손이 to를 향하게 한다. */
const reach = ({ joints, calm }: Actor, side: 1 | -1, to: Spot, much: number, pose: Pose) => {
  const [arm, hand]: Part[] = [`arm${side}`, `hand${side}`];
  const [shoulder, elbow] = [joints[arm]?.at, joints[hand]?.at];
  if (!shoulder) return;
  const tip = calm.findLast(({ part }) => part === (elbow ? hand : arm))?.at ?? shoulder;
  const upper = way(shoulder, elbow ?? tip);
  const aim = new THREE.Quaternion().setFromUnitVectors(upper, new THREE.Vector3(...to).normalize());
  pose[arm] = { ...pose[arm], turn: spot(quat(pose[arm]?.turn).slerp(aim, much)) };
  // 팔꿈치는 거의 펴되 조금 남겨 막대처럼 보이지 않게 한다
  if (elbow) pose[hand] = { ...pose[hand], turn: spot(quat(pose[hand]?.turn).slerp(new THREE.Quaternion().setFromUnitVectors(way(elbow, tip), upper), 0.85 * much)) };
};

export type Body = { up: number; lean: number; roll: number; squash: number };

/** 말하는 몸짓 위에 걷기, 행동, 표정을 겹친다. */
export const perform = (actor: Actor, base: Pose, state: ActorState, to: Spot, time: number, mood: string): { pose: Pose; body: Body } => {
  const pose: Pose = { ...base };
  const { act, pace, stride, since, holding } = state;
  const life = act ? act.end - act.start : 0;
  const much = act ? Math.min(1, since / 6, Math.max(0, (life + 5 - since) / 6)) : 0;
  const doing = act ? ACTIONS[act.do](since / 30, to) : {};
  const carry = holding && act?.do !== "put" ? ACTIONS.hold(time, to) : undefined;

  const step = stride * 8.5; // 한 걸음의 길이는 빨라도 같다
  const walk = Math.min(1, pace);
  for (const side of [1, -1] as const) {
    if (walk && !carry) reach(actor, side, [0.45 * side, -0.55, 0.9 * side * Math.sin(step)], 0.85 * walk, pose);
    const arm = carry?.arms?.[side] ?? doing.arms?.[side];
    if (arm) reach(actor, side, arm, carry ? 1 : much, pose);
    const swing = 0.75 * walk * Math.sin(step + (side > 0 ? 0 : Math.PI));
    pose[`leg${side}`] = { turn: [swing + (doing.legs ?? 0) * much, 0, 0], move: [0, 0.09 * walk * Math.max(0, -Math.cos(step + (side > 0 ? 0 : Math.PI))), 0] };
  }

  const [hx, hy, hz] = pose.head?.turn ?? [0, 0, 0];
  const [dx, dy, dz] = doing.head ?? [0, 0, 0];
  const droop = mood === "worried" ? 0.07 : mood === "confident" ? -0.05 : 0;
  pose.head = { ...pose.head, turn: [hx + dx * much + droop, hy + dy * much, hz + dz * much] };

  const blink = time % 3.3 < 0.13 ? 0.12 : 1;
  const open = mood === "worried" ? 0.92 : 1;
  const eyes = open * (1 + ((doing.eyes ?? 1) - 1) * much);
  const [gx, gy] = doing.gaze ?? [0, 0];
  for (const side of [1, -1] as const) pose[`eye${side}`] = { size: [eyes, eyes * blink, 1], move: [0.022 * gx * much, 0.018 * gy * much, 0] };

  return {
    pose,
    body: {
      up: (doing.up ?? 0) * much + walk * (0.03 + 0.05 * Math.max(0, pace - 1)) * Math.abs(Math.sin(step)),
      lean: (doing.lean ?? 0) * much + 0.07 * walk + 0.16 * Math.max(0, pace - 1),
      roll: 0.07 * walk * Math.sin(step),
      squash: (doing.squash ?? 0) * much,
    },
  };
};
