import { Fragment } from "react";
import { interpolate, spring, useCurrentFrame, useVideoConfig } from "remotion";
import type { Scene } from "./props";
import { box, INK, RED } from "./style";

/** 장면의 앞 60% 동안 차례로 나타난다. 나타나기 전에도 자리는 차지해서 화면이 밀리지 않는다. */
const useAppear = (count: number, frames: number) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  return (index: number) => {
    const start = Math.round((index * frames * 0.6) / count);
    const shown = spring({ frame: frame - start, fps, config: { damping: 14 } });
    return {
      opacity: interpolate(shown, [0, 0.5], [0, 1], { extrapolateRight: "clamp" }),
      transform: `translateY(${(1 - shown) * 40}px)`,
    };
  };
};

const Flow = ({ steps, on, frames }: { steps: string[]; on: number[]; frames: number }) => {
  const appear = useAppear(steps.length, frames);
  return (
    <div style={{ display: "flex", flexDirection: "column", alignItems: "center" }}>
      {steps.map((step, index) => (
        <Fragment key={index}>
          {index > 0 && (
            <svg width="40" height="46" style={appear(index)}>
              <path
                d="M20 4 L21 38 M7 25 L21 40 L34 24"
                fill="none"
                stroke={INK}
                strokeWidth="6"
                strokeLinecap="round"
              />
            </svg>
          )}
          <div
            style={{
              ...box(on.includes(index + 1)),
              ...appear(index),
              minWidth: 560,
              padding: "20px 44px",
              fontSize: 52,
              textAlign: "center",
            }}
          >
            {step}
          </div>
        </Fragment>
      ))}
    </div>
  );
};

const Side = ({ text, on }: { text: string; on: boolean }) => {
  // "볼륨에 쓴 파일: 남음"처럼 결과가 뒤에 있으면 결과를 크게 보여 준다
  const cut = text.lastIndexOf(": ");
  return (
    <div style={{ ...box(on), height: "100%", padding: "44px 28px", textAlign: "center" }}>
      <div style={{ fontSize: 44, color: INK }}>{cut < 0 ? text : text.slice(0, cut)}</div>
      {cut >= 0 && <div style={{ fontSize: 72, marginTop: 36 }}>{text.slice(cut + 2)}</div>}
    </div>
  );
};

const Code = ({ code, on, language }: { code: string; on: number[]; language: string }) => (
  <div style={{ background: INK, borderRadius: 28, padding: "28px 0 40px", color: "#f3f3f3" }}>
    <div style={{ fontSize: 30, color: "#9a9a9a", padding: "0 40px 20px" }}>{language}</div>
    {code.split(/\r\n|\r|\n/).map((line, index) => (
      <div
        key={index}
        style={{
          fontFamily: "'Noto Sans Mono CJK KR', monospace",
          fontSize: 44,
          lineHeight: 1.5,
          minHeight: 66,
          padding: "4px 40px 4px 28px",
          whiteSpace: "pre-wrap",
          overflowWrap: "anywhere",
          borderLeft: `12px solid ${on.includes(index + 1) ? RED : "transparent"}`,
          background: on.includes(index + 1) ? "#5a2a2a" : "transparent",
        }}
      >
        {line}
      </div>
    ))}
  </div>
);

export const VisualView = ({ scene }: { scene: Scene }) => {
  const { visual, frames } = scene;
  const appear = useAppear(2, frames);
  if ("steps" in visual) {
    return <Flow steps={visual.steps} on={visual.highlight_steps} frames={frames} />;
  }
  if ("code" in visual) {
    return (
      <Code code={visual.code} on={visual.highlight_lines} language={visual.language} />
    );
  }
  if ("left" in visual) {
    return (
      <div>
        <div style={{ fontSize: 48, textAlign: "center", marginBottom: 44 }}>
          {visual.difference}
        </div>
        <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 36 }}>
          <div style={appear(0)}>
            <Side text={visual.left} on={visual.highlight !== "right"} />
          </div>
          <div style={appear(1)}>
            <Side text={visual.right} on={visual.highlight !== "left"} />
          </div>
        </div>
      </div>
    );
  }
  return <div style={{ fontSize: 124, lineHeight: 1.3 }}>{scene.subtitle}</div>;
};
