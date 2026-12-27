import type { VideoProps } from "./props";

type Theme = {
  ink: string; // 글자
  soft: string; // 덜 중요한 글자
  accent: string; // 콘티가 강조한 글자
  shade: string; // 글자 뒤에 까는 은은한 색
  panel: string; // 코드 창
};

const night = { ink: "#ffffff", soft: "rgba(255,255,255,0.72)" };

/** 배경마다 어울리는 글자색. */
export const THEMES: Record<VideoProps["background"], Theme> = {
  room: { ink: "#26304f", soft: "rgba(38,48,79,0.74)", accent: "#b23a2a", shade: "236,240,250", panel: "rgba(34,43,72,0.93)" },
  warehouse: { ink: "#20343a", soft: "rgba(32,52,58,0.74)", accent: "#b8401c", shade: "238,243,238", panel: "rgba(28,46,52,0.93)" },
  cafe: { ink: "#3a261a", soft: "rgba(58,38,26,0.72)", accent: "#a8401c", shade: "250,240,222", panel: "rgba(48,32,23,0.93)" },
  office: { ...night, accent: "#ffc27d", shade: "14,9,18", panel: "rgba(43,31,48,0.88)" },
};
