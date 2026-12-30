// src/storyboard/direction.py가 세운 연출 계획을 프레임으로 푼다.
// 리모션은 프레임을 순서 없이 그리므로 모든 값은 계획과 프레임만으로 정해져야 한다
import { beatsOf, resultOf } from "./beats.ts";
import type { Scene } from "./props";

export type At = [on: "step" | "result" | "caption", n: number, part: number];
export type Floor = [x: number, z: number];
export type Cue = { at: At; do: string; prop?: string; to?: string | Floor; soft?: boolean };
export type PropPlan = { id: string; kind: string; label: string; at: Floor | null; from: At | null; in?: string };
export type ShotPlan = { at: At; size: "close" | "detail" | "medium" | "wide"; on: string; with?: string; move: string; high: number; soft?: boolean };
export type Direction = {
  place: string;
  purpose: string;
  beats: number[]; // 단계마다 시작할 자막의 번호
  parts?: number[][]; // 단계마다 화살표 토막이 나올 때(0~1)
  mood: string;
  middle: number;
  start: Floor;
  props: PropPlan[];
  cues: Cue[];
  shots: ShotPlan[];
  words: string;
  transition: string;
};

export type Act = { do: string; prop?: string; to?: string; start: number; end: number };
type Move = { from: Floor; to: Floor; start: number; end: number };
type Turn = { yaw: number; start: number };
type Cut = ShotPlan & { from: number; to: number };
export type Resolved = { plan: Direction; frames: number; acts: Act[]; moves: Move[]; turns: Turn[]; cuts: Cut[]; from: Map<string, number> };

const WALK = 2.1; // 1초에 걷는 거리
/** 행동마다 자연스러운 길이(프레임). 다음 행동이 가까우면 함께 줄인다. */
const LONG: Record<string, number> = { hold: 8, put: 18, push: 24, point: 24, look: 30, think: 34, gasp: 26, shrug: 30, cheer: 30, self: 30, sit: 34, nod: 26, wave: 28 };
const STAY = new Set(["point", "look", "sit", "think"]);
const SHORT = 36; // 이보다 짧은 컷은 만들지 않는다
export const HIT = 0.4; // 미는 동작에서 손이 닿는 때

const clamp = (value: number, low = 0, high = 1) => Math.min(high, Math.max(low, value));
export const ease = (t: number) => {
  const x = clamp(t);
  return x * x * (3 - 2 * x);
};
export const mix = (a: number, b: number, t: number) => a + (b - a) * t;

/** 아직 없거나 이미 사라진 소품의 빈자리를 비추지 않게, 그런 동안은 화자를 비춘다. */
const shown = (cuts: Cut[], plan: Direction, acts: Act[], born: Map<string, number>): Cut[] => {
  const goneAt = (id: string) => {
    const act = acts.find((one) => one.prop === id && (one.do === "push" || one.do === "vanish"));
    if (!act) return Infinity;
    return Math.round(act.do === "push" ? mix(act.start, act.end, HIT) + 26 : act.start + 10); // propAt에서 크기가 0이 되는 때
  };
  // 놓인 자리가 없는 작은 것은 원래 화자를 비춘다
  const floor = new Set(plan.props.filter(({ at }) => at).map(({ id }) => id));
  const seen = (id: string | undefined, at: number) => !id || !floor.has(id) || ((born.get(id) ?? 0) <= at + 8 && at < goneAt(id));
  const left = (id: string | undefined) => (id && floor.has(id) ? goneAt(id) : Infinity);
  // 도중에 사라지면 SHORT를 채운 뒤에 나눈다. 나눈 뒤쪽에서 남은 것이 또 사라지면 다시 나눈다(대상이 둘이라 두 번까지)
  const split = (shot: Cut): Cut[] => {
    const at = Math.max(Math.min(left(shot.on), left(shot.with)), shot.from + SHORT);
    if (shot.to - at < SHORT) return [shot]; // 사라진 자리를 잠깐 보는 것은 둔다
    const gone = left(shot.on) <= at;
    return [{ ...shot, to: at }, ...split({ ...shot, on: gone ? "actor" : shot.on, with: gone || left(shot.with) <= at ? undefined : shot.with, from: at })];
  };
  // 컷을 시작할 때 없는 것은 처음부터 뺀다
  return cuts.flatMap((cut) => split({ ...cut, on: seen(cut.on, cut.from) ? cut.on : "actor", with: seen(cut.on, cut.from) && seen(cut.with, cut.from) ? cut.with : undefined }));
};

export const resolve = (scene: Scene, plan: Direction): Resolved => {
  const beats = beatsOf(scene);
  const when = ([on, n, part]: At) => {
    if (on === "caption") return scene.captions[n]?.from ?? 0;
    if (on === "result") return resultOf(scene, n);
    const start = beats[n] ?? 0;
    return Math.round(mix(n ? start : 0, beats[n + 1] ?? scene.frames, part));
  };
  const hard = plan.cues.filter(({ soft }) => !soft);
  const times = [...new Set(hard.map(({ at }) => when(at)))].sort((a, b) => a - b);
  const spots = new Map(plan.props.map((prop) => [prop.id, prop.at]));

  const [acts, moves, turns]: [Act[], Move[], Turn[]] = [[], [], [{ yaw: 0, start: 0 }]];
  let here = plan.start;
  const face = (to: Floor, start: number, most: number) => {
    turns.push({ yaw: clamp(Math.atan2(to[0] - here[0], to[1] - here[1]), -most, most), start });
  };
  times.forEach((time, k) => {
    const group = hard.filter(({ at }) => when(at) === time);
    let [spot, sum] = [here, 0];
    const wants = group.map((cue) => {
      if (!Array.isArray(cue.to)) return LONG[cue.do] ?? 0;
      const far = Math.hypot(cue.to[0] - spot[0], cue.to[1] - spot[1]);
      spot = cue.to;
      return Math.max(12, (far / WALK) * 30);
    });
    for (const want of wants) sum += want;
    const room = (times[k + 1] ?? scene.frames - 6) - time;
    const fit = Math.min(1, room / Math.max(1, sum)); // 다음 단계가 시작되기 전에 끝낸다
    let now = time;
    group.forEach((cue, n) => {
      const [start, end] = [now, now + wants[n] * fit];
      now = end;
      if (Array.isArray(cue.to)) {
        face(cue.to, start, 1.2);
        moves.push({ from: here, to: cue.to, start, end });
        here = cue.to;
        turns.push({ yaw: 0, start: end });
        return;
      }
      const target = spots.get((typeof cue.to === "string" ? cue.to : cue.prop) ?? "");
      if (target && LONG[cue.do]) face(target, start, cue.do === "push" ? 1.3 : 0.75); // 얼굴이 보이게 덜 돌아선다
      else if (LONG[cue.do] && cue.do !== "hold") turns.push({ yaw: 0, start });
      acts.push({ do: cue.do, prop: cue.prop, to: cue.to as string | undefined, start, end });
    });
  });
  // 말투에 반응하는 몸짓은 물건을 다루거나 걷는 중이면 뺀다
  for (const cue of plan.cues.filter(({ soft }) => soft)) {
    const start = when(cue.at);
    const end = start + LONG[cue.do];
    const busy = [...acts.filter((act) => LONG[act.do]), ...moves].some((one) => start < one.end + 4 && one.start < end + 4);
    if (!busy && end < scene.frames) acts.push({ do: cue.do, start, end });
  }
  acts.sort((a, b) => a.start - b.start);
  // 가리키거나 앉은 모습은 다음 일을 시작할 때까지 잠시 둔다
  for (const act of acts.filter(({ do: what }) => STAY.has(what))) {
    const next = [...acts.filter((one) => LONG[one.do]), ...moves].map(({ start }) => start).filter((start) => start > act.start);
    act.end = Math.max(act.end, Math.min(act.start + 72, ...next, scene.frames));
  }
  turns.sort((a, b) => a.start - b.start);

  // 물건을 크게 볼 때는 화자가 그 앞을 다 지나간 뒤에 다가간다
  const arrive = (from: number) => moves.find((move) => move.start <= from + 30 && from < move.end)?.end ?? from;
  const fixed = plan.shots.filter(({ soft }) => !soft).map((shot) => ({ ...shot, from: shot.size === "detail" ? Math.round(arrive(when(shot.at))) : when(shot.at) }));
  const wanted = [...fixed, ...plan.shots.filter(({ soft }) => soft).map((shot) => ({ ...shot, from: when(shot.at) })).filter(({ from }) => fixed.every((one) => Math.abs(one.from - from) >= SHORT))].sort((a, b) => a.from - b.from);
  // 처음 볼 물건이 아직 나오지 않았으면 그때까지 화자를 비춘다. 없으면 빈 배경만 보인다
  const [opening] = wanted;
  if (opening && opening.on !== "all" && opening.from >= SHORT) wanted.unshift({ at: ["step", 0, 0], size: "medium", on: "actor", move: "push", high: 0.15, from: 0 });
  const cuts: Cut[] = [];
  wanted.forEach((shot, n) => {
    const last = cuts.at(-1);
    const from = last ? Math.max(shot.from, last.from + SHORT + 6) : 0;
    const next = wanted.slice(n + 1).find((one) => one.from > shot.from && scene.frames - one.from >= SHORT)?.from ?? scene.frames;
    if (last && next - from < SHORT) return;
    if (last) last.to = from;
    cuts.push({ ...shot, from, to: scene.frames });
  });
  const from = new Map(plan.props.map((prop) => [prop.id, prop.from ? when(prop.from) : -99]));
  return { plan, frames: scene.frames, acts, moves, turns, cuts: shown(cuts, plan, acts, from), from };
};

export type ActorState = { at: Floor; yaw: number; pace: number; stride: number; act?: Act; since: number; holding?: string };

/** 화자가 서 있는 곳, 보는 방향, 하고 있는 일. pace는 0이면 서고 1이면 걷고 2에 가까우면 뛴다. */
export const actorAt = ({ plan, acts, moves, turns }: Resolved, frame: number): ActorState => {
  let [at, pace, stride] = [plan.start, 0, 0];
  for (const { from, to, start, end } of moves) {
    if (frame < start) break;
    const far = Math.hypot(to[0] - from[0], to[1] - from[1]);
    const t = clamp((frame - start) / Math.max(1, end - start));
    const eased = mix(t, ease(t), 0.6);
    at = [mix(from[0], to[0], eased), mix(from[1], to[1], eased)];
    stride += far * eased;
    pace = t < 1 ? Math.min(2, ((far / (end - start)) * 30) / WALK) * Math.min(1, Math.min(t, 1 - t) * 8) : 0;
  }
  let yaw = 0;
  for (const turn of turns) {
    if (frame < turn.start) break;
    yaw = mix(yaw, turn.yaw, ease((frame - turn.start) / 9));
  }
  const act = acts.findLast((one) => LONG[one.do] && one.do !== "hold" && one.start <= frame && frame < one.end + 5);
  const held = acts.findLast((one) => one.do === "hold" && one.start <= frame);
  const put = held && acts.find((one) => one.do === "put" && one.prop === held.prop && one.start >= held.start);
  const holding = held && (!put || frame < mix(put.start, put.end, 0.45)) ? held.prop : undefined;
  return { at, yaw, pace, stride, act, since: act ? frame - act.start : 0, holding };
};

export type PropState = { size: number; tilt: number; glow: number; shake: number; dim: number; fade: number; on?: string; drop: number };

/** 소품의 지금 모습. on은 담긴 곳이고 drop은 그 안으로 들어간 정도다. */
export const propAt = (scene: Resolved, prop: PropPlan, frame: number): PropState => {
  const born = scene.from.get(prop.id) ?? 0;
  const pop = clamp((frame - born) / 10);
  const state: PropState = { size: pop <= 0 ? 0 : 1 - (1 - pop) ** 3 + 0.22 * Math.sin(Math.PI * pop), tilt: 0, glow: 0, shake: 0, dim: 0, fade: 1, drop: prop.in ? 1 : 0, on: prop.in };
  for (const act of scene.acts) {
    if (frame < act.start) break;
    const since = frame - act.start;
    if (act.do === "put" && act.prop === prop.id) {
      state.on = act.to;
      state.drop = clamp((frame - mix(act.start, act.end, 0.45)) / 8);
    }
    if (act.prop !== prop.id) continue;
    if (act.do === "push") {
      const fall = (frame - mix(act.start, act.end, HIT)) / 14;
      state.tilt = 1.45 * clamp(fall) ** 2;
      state.size *= 1 - ease((fall - 1.1) / 0.7);
    }
    if (act.do === "vanish") state.size *= 1 - ease(since / 10);
    if (act.do === "glow") state.glow = ease(since / 10);
    if (act.do === "pop") state.size *= 1 + 0.2 * Math.sin(Math.PI * clamp(since / 12));
    if (act.do === "pop") state.dim = 0;
    if (act.do === "sleep") state.dim = ease(since / 14);
    if (act.do === "shake") state.shake = Math.sin(since * 1.4) * Math.exp(-since / 16);
    if (act.do === "waver") state.fade = 0.6 + 0.4 * Math.cos(since / 4); // 사라질 수도 있다
  }
  return state;
};

/** 밀려 넘어진 것이 바닥에 닿은 뒤 지난 프레임. 카메라와 화면이 흔들린다. */
export const crashAt = ({ acts }: Resolved, frame: number) => {
  const since = acts.filter(({ do: what }) => what === "push").map(({ start, end }) => frame - mix(start, end, HIT) - 13);
  return Math.min(...since.filter((one) => one >= 0), Infinity);
};

export type Line = { kind: "link" | "send" | "loop"; from: string; to: string; grown: number; done: boolean };
/** 두 곳을 잇는 줄, 날아가는 편지, 자기에게 돌아오는 화살표. 화자가 걸어가는 만큼 늘어난다. */
export const linesAt = ({ acts, moves }: Resolved, frame: number): Line[] =>
  acts.flatMap((act): Line[] => {
    if (!["link", "send", "loop"].includes(act.do) || frame < act.start || !act.prop) return [];
    const walk = moves.find(({ start }) => start >= act.start - 1);
    const long = act.do !== "loop" && walk ? walk.end - act.start : 24;
    const t = clamp((frame - act.start) / Math.max(1, long));
    return [{ kind: act.do as Line["kind"], from: act.prop, to: act.to ?? act.prop, grown: t, done: t >= 1 }];
  });

export type Lens = { eye: [number, number, number]; look: [number, number, number] };
export const TAN = Math.tan((21 * Math.PI) / 180) * (1080 / 1920); // 거리 1에서 보이는 폭의 절반

/** 컷마다 카메라가 있을 곳과 볼 곳. */
export const lensAt = (scene: Resolved, frame: number): Lens & { cut: Cut } => {
  const { plan, cuts } = scene;
  const cut = cuts.findLast(({ from }) => from <= frame) ?? cuts[0];
  const n = cuts.indexOf(cut);
  const t = (frame - cut.from) / Math.max(1, cut.to - cut.from);
  // 걷는 화자를 따라갈 때 걸음마다 덜컹거리지 않게 앞뒤를 고르게 섞는다
  const follow = (at: number): Floor => {
    const spots = [-12, -6, 0, 6, 12].map((off) => actorAt(scene, at + off).at);
    return [spots.reduce((sum, [x]) => sum + x / 5, 0), spots.reduce((sum, [, z]) => sum + z / 5, 0)];
  };
  const actor = follow(frame);
  const place = (id: string) => plan.props.find((prop) => prop.id === id)?.at ?? actor;
  const all = plan.props.flatMap(({ at }) => (at ? [at] : []));
  const xs = [...all.map(([x]) => x), actor[0]];
  let [x, z, half] = [plan.middle, -0.3, 0.8];
  if (cut.on === "all") {
    const [low, high] = [Math.min(...xs), Math.max(...xs)];
    [x, half] = [(low + high) / 2, (high - low) / 2 + 0.75];
  } else if (cut.on === "actor") [x, z] = actor;
  else {
    const [a, b] = [place(cut.on), cut.with ? (cut.with === "actor" ? actor : place(cut.with)) : place(cut.on)];
    [x, z] = [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2];
    half = Math.abs(a[0] - b[0]) / 2 + 0.85;
    if (cut.move === "track") [x, half] = [mix(x, actor[0], 0.7), 1.1];
  }
  const near = { close: 3.3, detail: 3.7, medium: 5, wide: 7.2 }[cut.size];
  let far = clamp(Math.max(near, half / TAN), near, 11) * (plan.purpose === "compare" ? 1.2 : 1); // 비교는 글이 많아 물러선다
  // 놓인 것이 화면보다 넓게 퍼져 있어도 화자는 늘 보인다
  const room = Math.max(0, far * TAN * 0.86 - 0.85);
  if (cut.on === "all" || (cut.with === "actor" && cut.move !== "track")) x = clamp(x, actor[0] - room, actor[0] + room);
  // 물건만 비추다 화자가 화면 끝에 반쯤 걸리면 함께 담는다. 컷 안에서 튀지 않게 컷이 끝날 때의 자리로 정한다
  if (cut.on !== "all" && cut.on !== "actor" && !cut.with) {
    const stands = actorAt(scene, cut.to - 1).at[0];
    const off = Math.abs(stands - x);
    if (off > far * TAN - 0.55 && off < far * TAN + 0.6) [x, far] = [(x + stands) / 2, clamp(Math.max(far, (off / 2 + 0.8) / TAN), near, 11)];
  }
  // 빨리 건너가는 화자는 평균 위치보다 앞서 화면 끝에 잘린다. 컷 안에서 튀지 않게 컷 전체를 같은 거리만큼 물러선다
  if (cut.with === "actor" && cut.move !== "track") {
    let off = 0;
    for (let at = cut.from; at < cut.to; at += 2) off = Math.max(off, Math.abs(actorAt(scene, at).at[0] - (follow(at)[0] + place(cut.on)[0]) / 2));
    far = clamp(Math.max(far, (off + 0.75) / TAN), near, 11);
  }
  // 얼굴이 보이는 쪽에 선다. 걷는 동안 뒤집히지 않게 컷이 끝날 때의 자리로 정한다
  const turned = actorAt(scene, (cut.from + cut.to) / 2).yaw;
  const side = cut.on === "actor" || cut.on === "all" ? (Math.abs(turned) > 0.2 ? Math.sign(turned) : n % 2 ? 1 : -1) : actorAt(scene, cut.to - 1).at[0] < place(cut.on)[0] ? 1 : -1;
  let angle = side * { close: 0.2, detail: 0.3, medium: 0.22, wide: 0.12 }[cut.size];
  let up = 1.25 + 1.5 * cut.high;
  const slow = ease(t);
  if (cut.move === "push") far *= mix(1.06, 0.88, slow);
  if (cut.move === "pull") far *= mix(0.86, 1.08, slow);
  if (cut.move === "orbit") angle += side * mix(-0.34, 0.16, slow);
  if (cut.move === "crane") up += mix(2.2, 0, ease(t * 1.6));
  const tall = { close: 1.12, detail: 0.62, medium: 0.88, wide: 0.95 }[cut.size];
  const crash = crashAt(scene, frame);
  const jolt = crash < 20 ? 0.09 * Math.exp(-crash / 4) * Math.sin(crash * 2.2) : 0;
  return { cut, look: [x, tall + jolt, z], eye: [x + far * Math.sin(angle), up + jolt, z + far * Math.cos(angle)] };
};
