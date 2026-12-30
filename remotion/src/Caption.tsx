import type { ReactNode } from "react";
import { interpolate, useCurrentFrame } from "remotion";
import { beatsOf, resultOf, RISE, STEP } from "./beats";
import { Fit, keepOptions } from "./Fit";
import type { Scene } from "./props";
import { Round } from "./Round";

/** 이름표가 나타나는 모양을 뜻에 맞춘다: 남는 것은 도장처럼, 사라지는 것은 떨어지듯, 오가는 것은 옆에서. */
const MOVES: Record<string, (t: number) => string> = {
  rise: (t) => `translateY(${(1 - t) * 18}px)`,
  stamp: (t) => `scale(${1 + 0.3 * (1 - t)})`,
  drop: (t) => `translateY(${(1 - t) * -50}px)`,
  slide: (t) => `translateX(${(1 - t) * 60}px)`,
};

const shown = (frame: number, from: number) => interpolate(frame, [from, from + RISE], [0, 1], { extrapolateLeft: "clamp", extrapolateRight: "clamp" });

/** 작은 천 이름표. 소품의 이름표와 같은 모양이라 아래의 큰 자막과 헷갈리지 않는다. */
export const Label = ({ from = -RISE, how = "rise", note, children }: { from?: number; how?: string; note?: string; children: ReactNode }) => {
  const t = shown(useCurrentFrame(), from);
  return (
    <Fit width={940} height={260}>
      <div style={{ textAlign: "center" }}>
        <div
          style={{
            display: "inline-block",
            maxWidth: 800,
            padding: "30px 60px 32px",
            borderRadius: 44,
            background: "#fff6e2",
            outline: "2px dashed #dcc49c",
            outlineOffset: -12,
            boxShadow: "0 4px 14px rgba(30,18,10,0.18)",
            color: "#3a2a20",
            lineHeight: 1.35,
            textWrap: "balance",
            opacity: t,
            transform: (MOVES[how] ?? MOVES.rise)(t),
          }}
        >
          {note && <div style={{ fontSize: 32, color: "#74665b" }}>{note}</div>}
          <Round size={46}>{children}</Round>
        </div>
      </div>
    </Fit>
  );
};

/** 콘티의 단계나 비교. 공간에서 벌어지는 일을 가리지 않게 지금 말하는 것 하나만 쓴다. */
export const Caption = ({ scene, how }: { scene: Scene; how: string }) => {
  const frame = useCurrentFrame();
  const { visual } = scene;
  const beats = beatsOf(scene);
  const now = Math.max(0, beats.findLastIndex((beat) => beat <= frame));
  const pair = "left" in visual;
  if (!pair && !("steps" in visual)) return null;
  const text = pair ? [visual.left, visual.right][now] : visual.steps[now];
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
  // 짧은 결과는 그 말을 할 때 나온다
  const [name, result] = cut < 0 || part.length - cut > 16 ? [part, ""] : [part.slice(0, cut), part.slice(cut + 2)];
  const from = now + k ? Math.round(beats[now] + starts[k] * room) : -RISE;
  return (
    <Label key={`${now}-${k}`} from={from} how={how} note={pair ? keepOptions(visual.difference) : undefined}>
      {keepOptions(name)}
      {result && <span style={{ opacity: shown(frame, pair || parts.length > 1 ? from : resultOf(scene, now)) }}>: {keepOptions(result)}</span>}
    </Label>
  );
};
