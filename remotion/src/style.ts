import type { CSSProperties } from "react";

export const INK = "#222222";
export const RED = "#e03e3e";
export const PINK = "#ffe9e9";
export const PAPER = "#ffffff";

/** 손으로 그린 것처럼 모서리가 조금씩 다른 상자. */
export const box = (on: boolean): CSSProperties => ({
  border: `6px solid ${on ? RED : INK}`,
  borderRadius: "26px 14px 30px 12px / 14px 28px 12px 26px",
  background: on ? PINK : PAPER,
  color: on ? RED : INK,
});
