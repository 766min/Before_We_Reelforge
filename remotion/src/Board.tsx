import type { ReactNode } from "react";
import { interpolate, useCurrentFrame } from "remotion";
import { beatsOf, resultOf } from "./beats";
import { Fit, keepOptions } from "./Fit";
import type { Scene, VideoProps } from "./props";
import { THEMES } from "./theme";

type Theme = (typeof THEMES)[VideoProps["background"]];

/** "컨테이너 삭제: 없어짐"처럼 뒤에 결과가 붙은 글을 나눈다. */
const split = (text: string) => {
  const at = text.lastIndexOf(": ");
  return at < 0 ? { name: text, result: "" } : { name: text.slice(0, at), result: text.slice(at + 2) };
};

/** 튀지 않고 조용히 떠오른다. */
const Rise = ({ from, children }: { from: number; children: ReactNode }) => {
  const frame = useCurrentFrame();
  const shown = interpolate(frame, [from, from + 8], [0, 1], { extrapolateLeft: "clamp", extrapolateRight: "clamp" });
  return <div style={{ opacity: shown, transform: `translateY(${(1 - shown) * 18}px)` }}>{children}</div>;
};

const Line = ({ size, color, width = 940, height = 240, children }: { size: number; color: string; width?: number; height?: number; children: string }) => (
  <Fit width={width} height={height}>
    <div style={{ fontSize: size, lineHeight: 1.22, textAlign: "center", textWrap: "balance", color }}>{keepOptions(children)}</div>
  </Fit>
);

/** 지금 단계 하나만 보여 준다. 결과가 있으면 결과를 더 크게 쓴다. */
const Flow = ({ steps, on, beats, results, theme }: { steps: string[]; on: number[]; beats: number[]; results: number[]; theme: Theme }) => {
  const frame = useCurrentFrame();
  const now = Math.max(0, beats.findLastIndex((beat) => beat <= frame));
  const { name, result } = split(steps[now]);
  const strong = on.includes(now + 1) ? theme.accent : theme.ink;
  return (
    <Rise key={now} from={now ? beats[now] : -8}>
      <Line size={result ? 62 : 96} color={result ? theme.ink : strong}>
        {name}
      </Line>
      {result && (
        <Rise from={results[now]}>
          <Line size={136} color={strong}>
            {result}
          </Line>
        </Rise>
      )}
    </Rise>
  );
};

const Pair = ({ sides, on, title, beats, theme }: { sides: string[]; on: boolean[]; title: string; beats: number[]; theme: Theme }) => (
  <div>
    <Line size={62} color={theme.ink}>
      {title}
    </Line>
    <div style={{ display: "flex", gap: 60, marginTop: 12 }}>
      {sides.map((side, n) => {
        const { name, result } = split(side);
        return (
          <div key={n} style={{ width: 440 }}>
            <div style={{ height: 112, display: "flex", alignItems: "end" }}>
              <Line size={44} color={theme.soft} width={440} height={120}>
                {name}
              </Line>
            </div>
            {result && (
              <Rise from={beats[n]}>
                <Line size={104} color={on[n] ? theme.accent : theme.ink} width={440}>
                  {result}
                </Line>
              </Rise>
            )}
          </div>
        );
      })}
    </div>
  </div>
);

const Code = ({ code, on, from, theme }: { code: string; on: number[]; from: number; theme: Theme }) => {
  const lit = useCurrentFrame() >= from;
  return (
    <div style={{ borderRadius: 28, background: theme.panel, padding: "34px 0", textShadow: "none" }}>
      {/* 긴 코드는 화자를 가리더라도 다 보여 준다 */}
      <Fit width={940} height={760}>
        {code.split(/\r\n|\r|\n/).map((line, n) => (
          <div
            key={n}
            style={{
              minHeight: 66,
              padding: "7px 44px",
              fontSize: 52,
              fontWeight: 700,
              letterSpacing: 0,
              lineHeight: 1.3,
              whiteSpace: "pre-wrap",
              fontFamily: "'Noto Sans Mono CJK KR', monospace",
              color: "white",
              opacity: lit && !on.includes(n + 1) ? 0.42 : 1,
            }}
          >
            {keepOptions(line)}
          </div>
        ))}
      </Fit>
    </div>
  );
};

/** 콘티의 단계, 비교, 코드. */
export const Board = ({ scene, theme }: { scene: Scene; theme: Theme }) => {
  const beats = beatsOf(scene);
  const { visual } = scene;
  if ("steps" in visual) {
    const results = visual.steps.map((_, n) => resultOf(scene, n));
    return <Flow steps={visual.steps} on={visual.highlight_steps} beats={beats} results={results} theme={theme} />;
  }
  if ("left" in visual) {
    const on = [visual.highlight !== "right", visual.highlight !== "left"];
    return <Pair sides={[visual.left, visual.right]} on={on} title={visual.difference} beats={beats} theme={theme} />;
  }
  if ("code" in visual) return <Code code={visual.code} on={visual.highlight_lines} from={beats[1]} theme={theme} />;
  return null;
};
