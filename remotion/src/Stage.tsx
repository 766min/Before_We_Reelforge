import { useThree } from "@react-three/fiber";
import { ThreeCanvas } from "@remotion/three";
import { type ComponentType, useLayoutEffect, useMemo } from "react";
import { useVideoConfig } from "remotion";
import * as THREE from "three";
import { punchOf, type Shot } from "./beats";
import { Cafe } from "./Cafe";
import { ACTORS } from "./cast";
import { type Acting, Body } from "./character";
import { Felt } from "./craft";
import { Office } from "./Office";
import { Eye } from "./Painted";
import type { Spot } from "./parts";
import type { Scene, VideoProps } from "./props";
import { Room } from "./Room";
import { Warehouse } from "./Warehouse";

// 배경을 더할 때는 여기와 src/adapters/video.py의 BACKGROUNDS에 함께 적는다.
// 바닥 높이는 0이고, 화자가 서는 가운데(z가 -1보다 큰 곳)는 비워 둔다
const BACKGROUNDS: Record<VideoProps["background"], ComponentType<{ time: number }>> = {
  room: Room,
  office: Office,
  warehouse: Warehouse,
  cafe: Cafe,
};

const ANGLES = [0.08, -0.12, 0.14, -0.06]; // 컷마다 보는 방향을 바꾼다

/** 컷마다 카메라가 있을 곳과 볼 곳. 화자는 늘 가운데에 선다. */
const frameOf = (scene: Scene, { kind }: Shot, turn: number) => {
  const from = (look: Spot, far: number, angle: number, up: number, sharp: number) => ({
    look,
    body: 0.8 * angle, // 화자도 카메라 쪽으로 돌아선다
    eye: { at: [far * Math.sin(angle), up, far * Math.cos(angle)] as Spot, sharp },
  });
  const angle = ANGLES[turn % ANGLES.length];
  const pair = "left" in scene.visual; // 비교하는 글은 자리를 많이 차지해 물러선다
  if (kind === "face") return from([0, 1.28, 0], 3.4, angle, 1.25, 0.3);
  if (kind === "side") return from([0, pair ? 1.12 : 0.95, 0], pair ? 5.8 : 4.7, turn % 2 ? -0.36 : 0.36, 0.7, 0.8);
  return from([0, 0.92, 0], pair ? 6.3 : 5.6, angle, 1.3, 1);
};

const Camera = ({ at, look, lift }: { at: Spot; look: Spot; lift: number }) => {
  const camera = useThree((state) => state.camera) as THREE.PerspectiveCamera;
  const { width, height } = useVideoConfig();
  useLayoutEffect(() => {
    camera.position.set(...at);
    camera.fov = 42;
    camera.lookAt(...look);
    camera.setViewOffset(width, height, 0, lift, width, height);
  });
  return null;
};

export const Stage = ({
  background,
  speaker,
  scene,
  shot,
  turn,
  frame,
  time,
  talking,
  asking,
}: Pick<VideoProps, "background" | "speaker"> & {
  scene: Scene;
  shot: Shot;
  turn: number; // 영상에서 몇 번째 컷인지
  frame: number; // 장면 안의 프레임
  time: number;
  talking: boolean;
  asking: boolean;
}) => {
  const { width, height, fps } = useVideoConfig();
  const Background = BACKGROUNDS[background];
  const actor = ACTORS[speaker];
  const since = (frame - punchOf(scene)) / fps; // 중요한 일이 벌어진 뒤 지난 시간(초)
  const wow = since < 0 || since > 1.1 ? 0 : Math.sin((Math.PI * since) / 1.1);
  const near = since < 0 ? 0 : 1 - Math.exp(-since * 9); // 확 다가간다
  const jolt = since < 0 ? 0 : 0.07 * Math.exp(-since * 7) * Math.sin(since * 60);

  const [first, last] = [scene.captions[0]?.from ?? 0, scene.captions.at(-1)?.to ?? 0];
  const speech = Math.min(1, Math.max(0, Math.min(frame - first, last - frame) / 9));
  const acting: Acting = { time, talking, speech, wow };

  const { eye, look, body } = useMemo(() => frameOf(scene, shot, turn), [scene, shot, turn]);
  // 컷이 이어지는 동안 천천히 다가간다
  const closer = (0.04 * (frame - shot.from)) / (shot.to - shot.from) + 0.04 * near;
  const [x, y, z] = eye.at.map((from, n) => from + (look[n] - from) * closer);
  return (
    <ThreeCanvas width={width} height={height} shadows="percentage" style={{ background: "#0b1020" }}>
      <Camera at={[x, y + jolt, z]} look={look} lift={25} />
      <Eye.Provider value={eye}>
        <Background time={time} />
      </Eye.Provider>
      {actor && (
        <Body time={time} wow={shot.kind === "face" ? 0.4 * wow : wow} turn={body}>
          <Felt lumps={asking ? actor.asking : actor.calm} joints={actor.joints} pose={actor.pose(acting)} />
        </Body>
      )}
    </ThreeCanvas>
  );
};
