import type { Scene } from "./props";

/** 장면의 내용을 몇 단계로 나눠 언제 보여 줄지. 말이 바뀌는 때에 맞춘다. */
export const beatsOf = (scene: Scene): number[] => {
  const { visual, captions } = scene;
  const count = "steps" in visual ? visual.steps.length : "left" in visual ? 2 : "code" in visual ? 2 : 1;
  // 자막보다 단계가 많으면 시간을 똑같이 나눈다. 그러지 않으면 화면에 나오지 않는 단계가 생긴다
  if (count > captions.length) return Array.from({ length: count }, (_, n) => Math.floor((n * scene.frames) / count));
  const even = Array.from({ length: count }, (_, n) => captions[Math.floor((n * captions.length) / count)].from);
  // 단계는 말이 끊긴 곳에서 바꾼다. 그러지 않으면 앞말이 끝나기 전에 다음 단계가 나온다
  const pauses = captions.filter((_, n) => n > 0 && /[.?!,]$/.test(captions[n - 1].text)).map(({ from }) => from);
  if (!("steps" in visual) || pauses.length < count - 1) return even;
  const beats = [0];
  for (const target of even.slice(1)) {
    const left = pauses.filter((at) => at > beats[beats.length - 1]);
    const free = left.slice(0, left.length - (count - beats.length) + 1); // 남은 단계의 몫은 남겨 둔다
    beats.push(free.reduce((best, at) => (Math.abs(at - target) < Math.abs(best - target) ? at : best)));
  }
  return beats;
};

/** 단계의 결과("없어짐")를 보여 주는 때. 그 단계의 마지막 말과 함께 나온다. */
export const resultOf = (scene: Scene, step: number): number => {
  const beats = beatsOf(scene);
  const end = beats[step + 1] ?? scene.frames;
  const last = scene.captions.findLast(({ from }) => from < end)?.from ?? 0;
  return Math.max(last, beats[step] + Math.min(12, (end - beats[step]) / 2));
};

/** 콘티가 강조하라고 한 일이 벌어지는 때. 카메라와 화자가 여기에 반응한다. */
export const punchOf = (scene: Scene): number => {
  const beats = beatsOf(scene);
  const { visual } = scene;
  if ("steps" in visual) {
    const step = visual.highlight_steps[0] - 1;
    return visual.steps[step].includes(": ") ? resultOf(scene, step) : beats[step];
  }
  if ("left" in visual) return beats[visual.highlight === "right" ? 1 : 0];
  return "code" in visual ? beats[1] : Infinity;
};

export type Shot = { from: number; to: number; kind: "wide" | "side" | "face" };

const SHORT = 39; // 이보다 짧은 컷은 만들지 않는다
const LONG = 50; // 별일이 없어도 이만큼 지나면 다음 자막에서 보는 곳을 바꾼다

/** 한 장면을 여러 컷으로 나눈다. 자막이 바뀌는 때에만 자른다. */
export const shotsOf = (scene: Scene): Shot[] => {
  const { captions, frames } = scene;
  const punch = punchOf(scene);
  const starts: Omit<Shot, "to">[] = [];
  captions.forEach(({ text, from }, n) => {
    const talk = /[?,]$/.test(text) || (from <= punch && punch < (captions[n + 1]?.from ?? frames)); // 묻거나 말을 끌거나 놀랄 때는 얼굴을 본다
    if (n === 0) return void starts.push({ from: 0, kind: talk ? "face" : "wide" });
    const last = starts[starts.length - 1];
    const age = from - last.from;
    if (age < SHORT || frames - from < SHORT) return;
    if (talk && last.kind !== "face") starts.push({ from, kind: "face" });
    else if (age >= LONG) starts.push({ from, kind: last.kind === "wide" ? "side" : "wide" });
  });
  return starts.map((shot, n) => ({ ...shot, to: starts[n + 1]?.from ?? frames }));
};

const TITLE = 51; // 첫 장면에서 제목만 크게 보여 주는 시간

/** 첫 장면의 제목이 사라지는 때. 첫 단계도 0.5초는 보이게 둘째 단계보다 먼저 비켜 준다. */
export const titleEnd = (scene: Scene): number => {
  const next = beatsOf(scene)[1] ?? scene.frames;
  return Math.min(TITLE, shotsOf(scene)[0].to, Math.max(next - 15, next / 2));
};
