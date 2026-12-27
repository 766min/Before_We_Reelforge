import type { ReactNode } from "react";

export type Acting = {
  time: number;
  talking: boolean;
  speech: number; // 0~1. 말하는 동안 1이고, 장면의 처음과 끝에서 천천히 바뀐다
  wow: number; // 0~1. 중요한 일이 벌어지면 놀라 뛰어오른다
};

/** 숨쉬기와 놀라서 뛰기는 모든 캐릭터가 같다. */
export const Body = ({ turn, time, wow, children }: { turn: number; time: number; wow: number; children: ReactNode }) => (
  <group
    position={[0, 0.12 * wow, 0]}
    rotation={[0, turn, 0]}
    scale={[1 - 0.04 * wow, 1 + 0.05 * wow + 0.008 * Math.sin(time * 5), 1]}
  >
    {children}
  </group>
);

/** 입을 벌린 정도. 0이면 다물고 1이면 활짝 벌린다. 박자가 일정하면 기계처럼 보여서 크기를 바꾼다. */
export const mouthAt = ({ time, talking, wow }: Acting) =>
  Math.max(talking ? Math.abs(Math.sin(time * 9.5)) * (0.75 + 0.25 * Math.sin(time * 3.7)) : 0, wow);
