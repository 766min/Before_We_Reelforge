import { interpolate, useCurrentFrame } from "remotion";
import { keepOptions } from "./Fit";
import type { Scene } from "./props";

type Line = { text: string; on: boolean };

const read = ({ visual }: Scene): { name: string; lines: Line[]; code: boolean } => {
  if ("code" in visual) {
    const lines = visual.code
      .split(/\r\n|\r|\n/)
      .map((text, n) => ({ text, on: visual.highlight_lines.includes(n + 1) }));
    return { name: visual.language, lines, code: true };
  }
  if ("steps" in visual) {
    const lines = visual.steps.map((step, n) => ({
      text: `${n + 1}. ${step}`,
      on: visual.highlight_steps.includes(n + 1),
    }));
    return { name: "순서", lines, code: false };
  }
  if ("left" in visual) {
    const lines = [
      { text: visual.left, on: visual.highlight !== "right" },
      { text: visual.right, on: visual.highlight !== "left" },
    ];
    return { name: visual.difference, lines, code: false };
  }
  return { name: "", lines: [], code: false };
};

export const hasCard = ({ visual }: Scene) => Object.keys(visual).length > 0;

/** 콘티의 단계, 비교, 코드를 한 줄씩 보여 주는 검은 창. */
export const Card = ({ scene }: { scene: Scene }) => {
  const frame = useCurrentFrame();
  const { name, lines, code } = read(scene);
  const step = Math.min(28, (scene.frames * 0.55) / lines.length);
  return (
    <div
      style={{
        borderRadius: 22,
        overflow: "hidden",
        background: "rgba(16,19,28,.93)",
        border: "2px solid #3a4256",
      }}
    >
      <div
        style={{
          display: "flex",
          alignItems: "center",
          gap: 12,
          padding: "16px 24px",
          background: "#262c3b",
        }}
      >
        {["#ff5f57", "#febc2e", "#28c840"].map((color) => (
          <div
            key={color}
            style={{ width: 18, height: 18, flexShrink: 0, borderRadius: 9, background: color }}
          />
        ))}
        <div style={{ marginLeft: 12, fontSize: 34, color: "#c3cbdc" }}>{name}</div>
      </div>
      <div style={{ padding: "18px 0" }}>
        {lines.map(({ text, on }, n) => {
          // 나타나기 전에도 자리는 차지해서 화면이 밀리지 않는다
          const shown = interpolate(frame, [8 + n * step, 16 + n * step], [0, 1], {
            extrapolateLeft: "clamp",
            extrapolateRight: "clamp",
          });
          return (
            <div
              key={n}
              style={{
                opacity: shown,
                transform: `translateX(${(1 - shown) * -24}px)`,
                padding: code ? "4px 28px" : "11px 28px",
                minHeight: 57,
                fontSize: 44,
                lineHeight: 1.3,
                whiteSpace: code ? "pre-wrap" : "normal",
                fontFamily: code ? "'Noto Sans Mono CJK KR', monospace" : undefined,
                color: on ? "#ffd479" : "#e8ecf5",
                background: on ? "rgba(255,196,84,.16)" : undefined,
                borderLeft: `8px solid ${on ? "#ffc454" : "transparent"}`,
              }}
            >
              {keepOptions(text)}
            </div>
          );
        })}
      </div>
    </div>
  );
};
