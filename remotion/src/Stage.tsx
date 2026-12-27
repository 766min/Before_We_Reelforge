import { useThree } from "@react-three/fiber";
import { ThreeCanvas } from "@remotion/three";
import { useLayoutEffect } from "react";
import { useVideoConfig } from "remotion";
import * as THREE from "three";
import { Cafe } from "./Cafe";
import { Doldori, STANDS_AT } from "./Doldori";
import { Office } from "./Office";
import type { Spot } from "./parts";
import type { VideoProps } from "./props";

// 배경을 더할 때는 여기와 src/adapters/video.py의 BACKGROUNDS에 함께 적는다.
// 화자는 늘 같은 자리(책상 높이 0)에 서므로 카메라는 배경마다 고치지 않는다
const BACKGROUNDS = { cafe: Cafe, office: Office };

type Shot = { from: Spot; to: Spot; look: Spot };

// 장면을 넓게 보여 주며 시작하고, 말이 이어지면 가까이 간다
const WIDE: Shot[] = [
  { from: [2.1, 1.9, 7.0], to: [1.75, 1.75, 6.4], look: [-0.15, 0.62, 0] },
  { from: [-1.7, 2.0, 6.8], to: [-1.9, 1.85, 6.2], look: [-0.2, 0.62, 0] },
];
const CLOSE: Shot[] = [
  { from: [0.1, 0.98, 4.6], to: [0.03, 0.95, 4.2], look: [-0.66, 0.82, -0.2] },
  { from: [2.9, 1.5, 4.6], to: [2.7, 1.45, 4.3], look: [-0.45, 0.68, -0.1] },
  { from: [-2.7, 1.2, 4.4], to: [-2.5, 1.15, 4.0], look: [-0.62, 0.8, -0.2] },
];

const pickShot = (scene: number, cut: number) =>
  cut === 0 ? WIDE[scene % WIDE.length] : CLOSE[(scene + cut - 1) % CLOSE.length];

const Camera = ({ at, look, lift }: { at: Spot; look: Spot; lift: number }) => {
  const camera = useThree((state) => state.camera) as THREE.PerspectiveCamera;
  const { width, height } = useVideoConfig();
  useLayoutEffect(() => {
    camera.position.set(...at);
    camera.fov = 42;
    camera.lookAt(...look);
    camera.setViewOffset(width, height, 0, lift, width, height); // 글을 놓을 만큼 화자를 위로 올린다
  });
  return null;
};

export const Stage = ({
  background,
  speaker,
  time,
  scene,
  cut,
  progress,
  lift,
  talking,
  asking,
}: Pick<VideoProps, "background" | "speaker"> & {
  time: number;
  scene: number;
  cut: number; // 장면 안에서 몇 번째 카메라인지
  progress: number;
  lift: number;
  talking: boolean;
  asking: boolean;
}) => {
  const { width, height } = useVideoConfig();
  const Background = BACKGROUNDS[background];
  const { from, to, look } = pickShot(scene, cut);
  const at = from.map((start, n) => start + (to[n] - start) * progress) as Spot;
  const turn = 0.8 * Math.atan2(at[0] - STANDS_AT[0], at[2] - STANDS_AT[2]); // 보는 사람 쪽으로 몸을 돌린다
  return (
    <ThreeCanvas width={width} height={height} shadows style={{ background: "#0b1020" }}>
      <Camera at={at} look={look} lift={lift} />
      <spotLight
        position={[1.2, 4.6, 3.2]}
        angle={0.62}
        penumbra={0.9}
        intensity={75}
        color="#ffc48a"
        castShadow
        shadow-mapSize={[1024, 1024]}
        shadow-bias={-0.002}
      />
      <Background time={time} />
      {/* 다른 화자는 아직 모습이 없어 배경만 보인다 */}
      {speaker === "doldori" && (
        <Doldori time={time} talking={talking} asking={asking} turn={turn} />
      )}
    </ThreeCanvas>
  );
};
