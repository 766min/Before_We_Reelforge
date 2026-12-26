import { useCurrentFrame, useVideoConfig } from "remotion";
import { INK } from "./style";

/** 돌돌이 임시 그림. 팀에서 정한 그림이 생기면 바꾼다. */
export const Doldori = ({ talking }: { talking: boolean }) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const time = frame / fps;
  const eye = time % 3 > 2.85 ? 1 : 11; // 3초에 한 번 눈을 깜빡인다
  const mouth = talking ? 5 + 9 * Math.abs(Math.sin(time * 11)) : 3;
  const line = { stroke: INK, strokeWidth: 6, strokeLinecap: "round" as const };
  return (
    <svg width="250" height="270" viewBox="0 0 250 270">
      <path d="M95 226 L93 264 M155 226 L158 264" {...line} />
      <g transform={`translate(0 ${3 * Math.sin(time * 5)})`}>
        <path d="M36 150 Q8 168 14 194 M214 150 Q242 166 238 192" fill="none" {...line} />
        <path
          d="M46 208 C22 160 38 88 92 62 C146 38 208 74 218 138 C226 190 200 226 150 230 C104 234 62 236 46 208 Z"
          fill="#cfc8bd"
          {...line}
        />
        <path d="M78 104 Q92 84 114 80" fill="none" stroke="#ffffff" strokeWidth="8" strokeLinecap="round" />
        <path d="M150 196 l14 -4 M170 180 l10 -6 M64 178 l10 6" fill="none" {...line} strokeWidth={4} />
        <ellipse cx="102" cy="140" rx="10" ry={eye} fill={INK} />
        <ellipse cx="160" cy="140" rx="10" ry={eye} fill={INK} />
        <ellipse cx="131" cy="170" rx="13" ry={mouth} fill={INK} />
      </g>
    </svg>
  );
};
