import type { ReactNode } from "react";
import { interpolate, useCurrentFrame } from "remotion";
import { type Amount, amountsOf, beatsOf, isStrong, resultOf, RISE, STEP } from "./beats";
import { Fit, keepOptions } from "./Fit";
import type { Scene } from "./props";

/** 이름표가 나타나는 모양을 뜻에 맞춘다: 남는 것은 도장처럼, 사라지는 것은 떨어지듯, 오가는 것은 옆에서. */
const MOVES: Record<string, (t: number) => string> = {
  rise: (t) => `translateY(${(1 - t) * 18}px)`,
  stamp: (t) => `scale(${1 + 0.3 * (1 - t)})`,
  drop: (t) => `translateY(${(1 - t) * -50}px)`,
  slide: (t) => `translateX(${(1 - t) * 60}px)`,
};

const shown = (frame: number, from: number) => interpolate(frame, [from, from + RISE], [0, 1], { extrapolateLeft: "clamp", extrapolateRight: "clamp" });

const ACCENT = "#b23a2a"; // 콘티가 강조한 글자와 바느질. 천 색 위에서 읽힌다

/** 작은 천 이름표. 소품의 이름표와 같은 모양이라 아래의 큰 자막과 헷갈리지 않는다. */
export const Label = ({ from = -RISE, how = "rise", strong = false, children }: { from?: number; how?: string; strong?: boolean; children: ReactNode }) => {
  const t = shown(useCurrentFrame(), from);
  return (
    <Fit width={940} height={440}>
      <div style={{ textAlign: "center" }}>
        <div
          style={{
            display: "inline-block",
            maxWidth: 800,
            padding: "30px 60px 32px",
            borderRadius: 22,
            background: "#fff6e2",
            outline: strong ? `4px dashed ${ACCENT}` : "2px dashed #dcc49c",
            outlineOffset: -12,
            boxShadow: "0 4px 14px rgba(30,18,10,0.18)",
            color: "#3a2a20",
            textShadow: "none",
            fontSize: 46,
            lineHeight: 1.35,
            textWrap: "balance",
            opacity: t,
            transform: (MOVES[how] ?? MOVES.rise)(t),
          }}
        >
          {children}
        </div>
      </div>
    </Fit>
  );
};

/** 전후 수치를 길이가 다른 막대로 견준다. 뒤의 것은 그 말을 할 때 나온다. */
const Bars = ({ sides, pair, from, frame }: { sides: string[]; pair: [Amount, Amount]; from: number; frame: number }) => {
  const most = Math.max(pair[0].value, pair[1].value);
  return (
    <div style={{ width: 660 }}>
      {pair.map((amount, n) => {
        const t = n ? shown(frame, from) : 1;
        const name = sides[n].includes(": ") ? sides[n].slice(0, sides[n].indexOf(": ")) : "";
        return (
          <div key={n} style={{ marginTop: 14, textAlign: "left", opacity: t }}>
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "baseline" }}>
              <span style={{ fontSize: 40 }}>{name.length <= 10 ? keepOptions(name) : ""}</span>
              <span style={{ fontSize: 78, color: n ? ACCENT : undefined }}>{amount.text}</span>
            </div>
            <div style={{ height: 30, borderRadius: 15, width: `${Math.max(4, (100 * amount.value) / most) * t}%`, background: n ? ACCENT : "#a58a6b" }} />
          </div>
        );
      })}
    </div>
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
  const measured = pair ? amountsOf(visual.left, visual.right) : null;
  if (measured && "left" in visual) {
    return (
      <Label strong>
        <div style={{ fontSize: 38, opacity: 0.75 }}>{keepOptions(visual.difference)}</div>
        {measured[0].context && <div style={{ fontSize: 40 }}>{keepOptions(measured[0].context)}</div>}
        <Bars sides={[visual.left, visual.right]} pair={measured} from={beats[1]} frame={frame} />
      </Label>
    );
  }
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
  const strong = isStrong(visual, now);
  const accent = strong ? { color: ACCENT } : {}; // 결과가 있으면 결과만 강조한다
  const from = now + k ? Math.round(beats[now] + starts[k] * room) : -RISE;
  const resultAt = pair || parts.length > 1 ? from : resultOf(scene, now);
  return (
    <Label key={`${now}-${k}`} from={from} how={how} strong={strong}>
      {pair && <div style={{ fontSize: 38, opacity: 0.7 }}>{keepOptions(visual.difference)}</div>}
      <span style={result ? {} : accent}>{keepOptions(name)}</span>
      {/* 결과는 다음 줄에 크게 써서 앞말과 구분한다 */}
      {result && frame >= resultAt && <div style={{ ...accent, fontSize: 68, opacity: shown(frame, resultAt) }}>{keepOptions(result)}</div>}
    </Label>
  );
};
