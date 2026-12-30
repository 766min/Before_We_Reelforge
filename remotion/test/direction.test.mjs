import assert from "node:assert/strict";
import { test } from "node:test";
import { actorAt, lensAt, propAt, resolve, TAN } from "../src/direction.ts";

const box = (id, x) => ({ id, kind: "container", label: id, at: [x, -0.4], from: null });
const plan = {
  place: "harbor", purpose: "explain", beats: [0, 3], mood: "calm", middle: 0, start: [-2, 0.9], words: "rise", transition: "cut",
  props: [box("a", 1), { id: "file", kind: "file", label: "파일", at: null, from: null }],
  cues: [
    { at: ["step", 0, 0], do: "hold", prop: "file" },
    { at: ["step", 0, 0], do: "walk", to: [0, 0.3] },
    { at: ["step", 0, 0], do: "put", prop: "file", to: "a" },
    { at: ["step", 1, 0], do: "push", prop: "a" },
  ],
  shots: [{ at: ["step", 0, 0], size: "wide", on: "all", move: "crane", high: 0.8 }, { at: ["step", 1, 0], size: "medium", on: "a", with: "actor", move: "push", high: 0 }],
};
const sceneOf = (frames) => ({
  frames,
  captions: [0, 1, 2, 3, 4, 5].map((n) => ({ from: Math.floor((n * frames) / 6), to: 0, text: "말." })),
  visual: { kind: "flow", steps: ["가", "나"], highlight_steps: [1] },
  direction: plan,
});

test("시간이 모자라도 앞 단계의 일이 다음 단계 전에 끝난다", () => {
  for (const frames of [46, 60, 120, 400]) {
    const scene = resolve(sceneOf(frames), plan);
    const push = scene.acts.find((act) => act.do === "push");
    for (const one of [...scene.moves, ...scene.acts.filter((act) => act !== push)]) assert(one.end <= push.start + 0.01, `${frames}`);
    assert(push.end <= frames, `${frames}`);
  }
});

test("든 물건은 담은 뒤 손에서 떠나고, 담긴 곳이 넘어지면 사라진다", () => {
  const scene = resolve(sceneOf(300), plan);
  const put = scene.acts.find((act) => act.do === "put");
  assert.equal(actorAt(scene, put.start - 1).holding, "file");
  assert.equal(actorAt(scene, put.end).holding, undefined);
  assert.equal(propAt(scene, plan.props[1], 299).on, "a");
  assert.equal(propAt(scene, plan.props[0], 299).size, 0);
});

test("화자와 카메라는 한 컷 안에서 순간 이동하지 않는다", () => {
  const scene = resolve(sceneOf(300), plan);
  const far = (a, b) => Math.hypot(...a.map((one, n) => one - b[n]));
  for (let frame = 1; frame < 300; frame++) {
    assert(far(actorAt(scene, frame).at, actorAt(scene, frame - 1).at) < 0.2, `화자 ${frame}`);
    const [now, before] = [lensAt(scene, frame), lensAt(scene, frame - 1)];
    if (now.cut === before.cut) assert(far(now.eye, before.eye) < 0.35, `카메라 ${frame}`);
  }
});

test("처음부터 들어 있던 물건은 지울 때까지 담긴 곳에 보인다", () => {
  const cleared = { ...plan, start: [0, 0.3], props: [box("a", 1), { id: "file", kind: "file", label: "파일", at: null, from: null, in: "a" }], cues: [{ at: ["step", 1, 0], do: "vanish", prop: "file" }] };
  const scene = resolve(sceneOf(200), cleared);
  const file = cleared.props[1];
  const { start } = scene.acts.find((act) => act.do === "vanish");
  const before = propAt(scene, file, start - 1);
  assert.deepEqual([before.on, before.drop, before.size > 0.9], ["a", 1, true]);
  assert.equal(propAt(scene, file, start + 20).size, 0);
});

test("첫 컷이 볼 물건이 나중에 나오면 그때까지 화자를 비춘다", () => {
  const late = {
    ...plan, start: [-4, 0.9], cues: [],
    props: [{ ...box("a", 1), from: ["step", 1, 0.5] }],
    shots: [{ at: ["step", 1, 0.5], size: "detail", on: "a", move: "still", high: 0 }, { at: ["step", 1, 0.85], size: "wide", on: "all", move: "pull", high: 0.5 }],
  };
  const { cuts } = resolve(sceneOf(200), late);
  assert.deepEqual(cuts.map(({ on, from, to }) => [on, from, to]), [["actor", 0, 150], ["a", 150, 200]]); // 끝에 남은 15프레임은 컷이 되지 않는다
});

test("물건과 화자를 함께 비추는 컷은 건너가는 화자를 화면 안에 두고 카메라가 튀지 않는다", () => {
  const moved = {
    ...plan, start: [-1.5, 0.2], props: [box("a", -1.5)],
    cues: [{ at: ["step", 0, 0.5], do: "walk", to: [2.5, 0.2] }],
    shots: [{ at: ["step", 0, 0], size: "medium", on: "a", with: "actor", move: "still", high: 0 }],
  };
  const scene = resolve({ ...sceneOf(150), direction: moved }, moved);
  let before;
  for (let frame = 0; frame < 150; frame++) {
    const { look, eye, cut } = lensAt(scene, frame);
    const [x] = actorAt(scene, frame).at;
    assert(Math.abs(x - look[0]) < Math.abs(eye[2] - look[2]) * TAN, `잘림 ${frame}`);
    if (before?.cut === cut) assert(Math.abs(look[0] - before.x) < 0.15, `튐 ${frame}`);
    before = { cut, x: look[0] };
  }
});

test("아직 없거나 사라진 소품의 빈자리는 비추지 않는다", () => {
  const shot = (step, on) => ({ at: ["step", step, 0], size: "close", on, move: "still", high: 0 });
  const made = {
    ...plan, props: [box("a", -1), { ...box("b", 1), from: ["step", 1, 0] }],
    cues: [{ at: ["step", 0, 0.5], do: "vanish", prop: "a" }],
    shots: [shot(0, "b"), shot(1, "a")],
  };
  const scene = resolve({ ...sceneOf(300), direction: made }, made);
  assert.deepEqual(scene.cuts.map(({ on }) => on), ["actor", "actor"]);

  const stays = { ...made, shots: [shot(0, "a")] };
  const after = resolve({ ...sceneOf(300), direction: stays }, stays);
  assert.deepEqual(after.cuts.map(({ on }) => on), ["a", "actor"]);
  assert.equal(propAt(after, stays.props[0], after.cuts[1].from).size, 0);
});

test("비추는 소품이 도중에 사라져도 짧은 컷을 만들지 않는다", () => {
  for (const [on, other] of [["a", "actor"], ["b", "a"]]) {
    const made = {
      ...plan, props: [box("a", -1), box("b", 1)],
      cues: [{ at: ["step", 0, 0], do: "vanish", prop: "a" }],
      shots: [{ at: ["step", 0, 0], size: "close", on, with: other, move: "still", high: 0 }],
    };
    const { cuts } = resolve({ ...sceneOf(300), direction: made }, made);
    assert(cuts.every(({ from, to }) => to - from >= 36));
    assert.deepEqual([cuts.at(-1).on, cuts.at(-1).with], on === "a" ? ["actor", undefined] : ["b", undefined]);
  }
});

test("함께 비추는 두 소품이 차례로 사라지면 그때마다 나눈다", () => {
  for (const [first, second] of [["b", "a"], ["a", "b"]]) {
    const made = {
      ...plan, props: [box("a", -1), box("b", 1)],
      cues: [{ at: ["step", 0, 0.2], do: "vanish", prop: first }, { at: ["step", 1, 0], do: "vanish", prop: second }],
      shots: [{ at: ["step", 0, 0], size: "close", on: "a", with: "b", move: "still", high: 0 }],
    };
    const { cuts } = resolve({ ...sceneOf(300), direction: made }, made);
    assert(cuts.every(({ from, to }) => to - from >= 36));
    assert.deepEqual([cuts.at(-1).on, cuts.at(-1).with], ["actor", undefined]);
    assert.equal(cuts.length, first === "b" ? 3 : 2); // on이 먼저 사라지면 곧바로 화자만 비춘다
  }
});
