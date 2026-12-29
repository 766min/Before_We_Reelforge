import type { ReactNode } from "react";
import { interpolate, useCurrentFrame } from "remotion";
import { beatsOf, resultOf, RISE, STEP } from "./beats";
import { Fit, keepOptions } from "./Fit";
import type { Scene } from "./props";
import type { Theme } from "./theme";

/** 글이 나타나는 모양을 뜻에 맞춘다: 남는 것은 도장처럼, 사라지는 것은 떨어지듯, 오가는 것은 옆에서. */
const MOVES: Record<string, (t: number, n: number) => string> = {
  rise: (t) => `translateY(${(1 - t) * 18}px)`,
  stamp: (t) => `scale(${1 + 0.45 * (1 - t)})`,
  drop: (t, n) => `translateY(${(1 - t) * -70}px) rotate(${(1 - t) * (n % 2 ? 9 : -9)}deg)`,
  slide: (t) => `translateX(${(1 - t) * 90}px)`,
};

/** 낱말이 차례로 나온다. 모두 RISE 안에 자리를 잡아 읽을 시간은 줄지 않는다. */
const Kinetic = ({ text, from, how }: { text: string; from: number; how: string }) => {
  const frame = useCurrentFrame();
  const words = keepOptions(text).split(" ");
  return words.map((word, n) => {
    const start = from + (RISE / 2) * (n / words.length);
    const t = interpolate(frame, [start, start + RISE / 2], [0, 1], { extrapolateLeft: "clamp", extrapolateRight: "clamp" });
    return (
      <span key={n}>
        <span style={{ display: "inline-block", opacity: t, transform: (MOVES[how] ?? MOVES.rise)(t, n) }}>{word}</span>{" "}
      </span>
    );
  });
};

const Line = ({ size, color, height, children }: { size: number; color: string; height: number; children: ReactNode }) => (
  <Fit width={940} height={height}>
    <div style={{ fontSize: size, lineHeight: 1.22, textAlign: "center", textWrap: "balance", color }}>{children}</div>
  </Fit>
);

/** 콘티의 단계나 비교. 공간에서 벌어지는 일을 가리지 않게 지금 말하는 것 하나만 쓴다. */
export const Caption = ({ scene, theme, how }: { scene: Scene; theme: Theme; how: string }) => {
  const frame = useCurrentFrame();
  const { visual } = scene;
  const beats = beatsOf(scene);
  const now = Math.max(0, beats.findLastIndex((beat) => beat <= frame));
  const pair = "left" in visual;
  if (!pair && !("steps" in visual)) return null;
  const text = pair ? [visual.left, visual.right][now] : visual.steps[now];
  const strong = pair ? visual.highlight === "both" || visual.highlight === ["left", "right"][now] : visual.highlight_steps.includes(now + 1);
  // "파일 저장 → 컨테이너 삭제"는 한 토막씩 보여 준다. 읽을 시간이 모자라거나 낱말만 이은 글이면 나누지 않는다
  const room = (beats[now + 1] ?? scene.frames) - beats[now];
  const arrows = text.split(" → ");
  const fits = (starts: number[]) => starts.every((start, n) => ((starts[n + 1] ?? 1) - start) * room >= 1.4 * STEP);
  const even = arrows.map((_, n) => n / arrows.length);
  const said = scene.direction?.parts?.[now] ?? even; // 말에 맞춘 때
  const starts = fits(said) ? said : even;
  const parts = fits(starts) && arrows.every((one) => one.length >= 8) ? arrows : [text];
  const k = parts.length > 1 ? Math.max(0, starts.findLastIndex((start) => Math.round(beats[now] + start * room) <= frame)) : 0;
  const part = parts[k];
  const cut = part.lastIndexOf(": ");
  // 결과가 짧을 때만 따로 크게 쓴다
  const [name, result] = cut < 0 || part.length - cut > 16 ? [part, ""] : [part.slice(0, cut), part.slice(cut + 2)];
  const from = now + k ? Math.round(beats[now] + starts[k] * room) : -RISE;
  const color = strong ? theme.accent : theme.ink;
  const long = part.length > 34;
  return (
    <>
      {pair && (
        <Line size={46} color={theme.soft} height={120}>
          {keepOptions(visual.difference)}
        </Line>
      )}
      <Line key={`${now}-${k}`} size={result ? 58 : long ? 58 : 84} color={result ? theme.ink : color} height={long ? 300 : 240}>
        <Kinetic text={name} from={from} how={result ? "rise" : how} />
      </Line>
      {result && (
        <Line key={`r${now}-${k}`} size={result.length > 12 ? 76 : 120} color={color} height={240}>
          <Kinetic text={result} from={pair || parts.length > 1 ? from : resultOf(scene, now)} how={how} />
        </Line>
      )}
    </>
  );
};
