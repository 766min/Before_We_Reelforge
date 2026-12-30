import type { Direction } from "./direction";

// src/adapters/video.py가 넘기는 값. 화면 칸은 src/storyboard/pilot.py와 같다
export type Visual =
  | { kind: "flow"; steps: string[]; highlight_steps: number[] }
  | {
      kind: "comparison";
      left: string;
      right: string;
      difference: string;
      highlight: "left" | "right" | "both";
    }
  | { language: string; code: string; highlight_lines: number[] }
  | Record<string, never>;

export type Caption = {
  text: string;
  from: number;
  to: number;
};

export type Scene = {
  subtitle: string;
  visual: Visual;
  frames: number;
  direction?: Direction; // 이 값이 없는 예전 시간표는 background 한 곳에서 말한다
  captions: Caption[];
};

export type VideoProps = {
  speaker: string;
  title?: string; // 첫 화면에 주제를 알려 준다. 예전 시간표에는 없다
  background: "room" | "office" | "warehouse" | "cafe";
  width: number;
  height: number;
  fps: number;
  scenes: Scene[];
};
