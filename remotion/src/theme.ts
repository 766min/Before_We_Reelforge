// 서비스 화면과 같은 글꼴. public/font에 들어 있어 어디서 그려도 같다. 없는 글자만 뒤의 글꼴로 그린다.
// Windows의 맑은 고딕은 \를 ₩로 그려서 Segoe UI를 그 앞에 둔다
export const FONT = "Pretendard, 'Noto Sans CJK KR', 'Segoe UI', 'Malgun Gothic', sans-serif";

export type Theme = {
  ink: string; // 글자
  soft: string; // 덜 중요한 글자
  accent: string; // 콘티가 강조한 글자
  shade: string; // 글자 뒤에 까는 은은한 색
};

const night = { ink: "#ffffff", soft: "rgba(255,255,255,0.72)" };

/** 배경마다 어울리는 글자색. */
export const THEMES: Record<string, Theme> = {
  room: { ink: "#26304f", soft: "rgba(38,48,79,0.74)", accent: "#b23a2a", shade: "236,240,250" },
  warehouse: { ink: "#20343a", soft: "rgba(32,52,58,0.74)", accent: "#b8401c", shade: "238,243,238" },
  cafe: { ink: "#3a261a", soft: "rgba(58,38,26,0.72)", accent: "#a8401c", shade: "250,240,222" },
  harbor: { ink: "#1f3345", soft: "rgba(31,51,69,0.76)", accent: "#b23a1c", shade: "238,244,248" },
  town: { ink: "#22364a", soft: "rgba(34,54,74,0.76)", accent: "#b23a1c", shade: "240,246,250" },
  orchard: { ink: "#2c3a22", soft: "rgba(44,58,34,0.76)", accent: "#b0341f", shade: "246,246,232" },
  workshop: { ink: "#22302f", soft: "rgba(34,48,47,0.76)", accent: "#b23a1c", shade: "236,242,241" },
  library: { ink: "#ffffff", soft: "rgba(255,255,255,0.78)", accent: "#ffce7a", shade: "34,18,12" },
  office: { ...night, accent: "#ffc27d", shade: "14,9,18" },
};
