import type { Scene } from "./props";

export const RISE = 8; // 글이 떠오르는 시간
const READ = 15; // 다 떠오른 글을 보여 주는 가장 짧은 시간
export const STEP = RISE + READ; // 한 단계의 가장 짧은 시간. 이만큼도 안 되는 장면은 video.py가 먼저 막는다

/** 장면의 내용을 몇 단계로 나눠 언제 보여 줄지. 말이 바뀌는 때에 맞춘다. */
export const beatsOf = (scene: Scene): number[] => {
  const beats = beatsInSpeech(scene);
  const missed = beats.length > scene.captions.length || beats.some((at, n) => (beats[n + 1] ?? scene.frames) - at < STEP);
  // 말에 맞추면 못 보고 지나가는 단계가 생길 때는 시간을 똑같이 나눈다
  return missed ? beats.map((_, n) => Math.floor((n * scene.frames) / beats.length)) : beats;
};

const beatsInSpeech = ({ visual, captions, direction }: Scene): number[] => {
  if (direction?.beats.length) return direction.beats.map((n) => captions[n].from); // 말의 내용에 맞춰 둔 때
  const count = "steps" in visual ? visual.steps.length : "left" in visual ? 2 : "code" in visual ? 2 : 1;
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

/** 단계의 결과("없어짐")를 보여 주는 때. 그 단계의 마지막 말과 함께 나오되, 읽을 시간은 남긴다. */
export const resultOf = (scene: Scene, step: number): number => {
  const beats = beatsOf(scene);
  const end = beats[step + 1] ?? scene.frames;
  const last = scene.captions.findLast(({ from }) => from < end)?.from ?? 0;
  return Math.min(Math.max(last, beats[step] + 12), end - STEP);
};

const UNIT = "(시간|분|초|ms|%|배|GB|MB|KB|개|번|회|건|곳|줄|원|명)";
const NUMBER = String.raw`(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?`;
const ONE = new RegExp(`${NUMBER}\\s*${UNIT}`, "g");
const SECONDS: Record<string, number> = { 시간: 3600, 분: 60, 초: 1 };
export type Amount = { value: number; text: string; context: string };
const TAIL = new RegExp(`(?:${NUMBER}\\s*${UNIT}\\s*)+$`);

/** "이름: 값"의 끝에 있는 수치 하나("13분 40초" 같은 시간 포함)와 그 앞의 글. 부호, 범위, 뒤에 붙은 말이 있으면 null이다. */
const amount = (side: string): (Amount & { unit: string }) | null => {
  const colon = side.indexOf(": ");
  const said = side.slice(colon < 0 ? 0 : colon + 2).trim();
  const tail = TAIL.exec(said);
  const context = said.slice(0, tail?.index);
  // 앞글은 없거나 숫자 없는 낱말과 띄어쓰기로 끝나야 한다. "3만 5,000원", "1/3초", "10~20%", "±5%"는 여기서 걸린다.
  // 막대 옆의 이름은 10자까지만 보인다. 그보다 길면 글로 보여 준다
  if (!tail || colon > 10 || (context && !/(^|\s)[^\d\s]*\p{L}\s+$/u.test(context))) return null;
  const found = [...tail[0].matchAll(ONE)];
  const times = found.map((one) => SECONDS[one[3]]);
  if (found.length > 1 && !times.every((time, n) => time && (!n || time < times[n - 1]))) return null;
  const value = found.reduce((sum, [, whole, part = "", unit]) => sum + Number(whole.replaceAll(",", "") + part) * (SECONDS[unit] ?? 1), 0);
  return { value, text: tail[0], context: context.trim(), unit: times[0] ? "초" : found[0][3] };
};

/** 비교의 양쪽이 끝의 수치만 다르고 단위가 같을 때만. 아니면 막대를 그리지 않는다. */
export const amountsOf = (left: string, right: string): [Amount, Amount] | null => {
  const [one, two] = [amount(left), amount(right)];
  return one && two && one.unit === two.unit && one.context === two.context && one.value !== two.value ? [one, two] : null;
};

/** 콘티가 강조하라고 한 단계나 비교의 한쪽인가. */
export const isStrong = (visual: Scene["visual"], n: number): boolean =>
  "steps" in visual ? visual.highlight_steps.includes(n + 1) : "left" in visual && visual.highlight !== (n ? "left" : "right");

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

/** 첫 장면의 제목이 사라지는 때. 첫 단계와 그 결과를 읽을 시간은 남긴다. */
export const titleEnd = (scene: Scene): number => {
  const next = beatsOf(scene)[1] ?? scene.frames;
  return Math.min(TITLE, shotsOf(scene)[0].to, next - READ);
};
