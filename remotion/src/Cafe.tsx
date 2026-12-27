import { useMemo } from "react";
import { random } from "remotion";
import { Box, codeScreen, Many, Mat, nightCity, paint, type Spot } from "./parts";

const sign = () =>
  paint(512, 160, (pen) => {
    pen.font = "bold 96px sans-serif";
    pen.textAlign = "center";
    pen.fillStyle = "#ffd9ea";
    pen.shadowColor = "#ff5fa8";
    pen.shadowBlur = 36;
    for (let n = 0; n < 3; n++) pen.fillText("OPEN", 256, 112);
  });

const rain = (time: number) =>
  Array.from({ length: 130 }, (_, n): Spot => {
    const speed = 5 + random(`rs${n}`) * 4;
    const fallen = (random(`ry${n}`) * 9 + time * speed) % 9;
    return [(random(`rx${n}`) - 0.5) * 12, 6 - fallen, -4 - random(`rz${n}`) * 2];
  });

/** 비 오는 밤의 카페. */
export const Cafe = ({ time }: { time: number }) => {
  const [city, open, code] = useMemo(() => [nightCity(), sign(), codeScreen("cafe")], []);
  return (
    <>
      <ambientLight color="#5b6bb0" intensity={0.8} />
      <pointLight position={[-2.6, 1.8, -1.8]} intensity={16} color="#6f93ff" />
      <pointLight position={[2.6, 2.4, -2.2]} intensity={12} color="#ff7fb5" />
      <mesh position={[0, 2.4, -9]}>
        <planeGeometry args={[20, 15]} />
        <meshBasicMaterial map={city} />
      </mesh>
      <mesh position={[1.5, 3.1, -6]}>
        <planeGeometry args={[2.6, 0.81]} />
        <meshBasicMaterial map={open} transparent depthWrite={false} />
      </mesh>
      <Many spots={rain(time)}>
        <planeGeometry args={[0.012, 0.32]} />
        <meshBasicMaterial color="#c8d8ff" transparent opacity={0.4} depthWrite={false} />
      </Many>
      {[-3.2, 0.6, 4.2].map((x) => (
        <Box key={x} at={[x, 2, -3]} size={[0.13, 9, 0.13]} color="#1a1413" />
      ))}
      <Box at={[0, -0.15, -3]} size={[14, 0.3, 0.5]} color="#2a1c17" />
      <Box at={[0, -2.6, -2.9]} size={[14, 4.7, 0.2]} color="#1d1412" />
      <Box at={[0, -2.55, 0]} size={[30, 0.1, 30]} color="#2b1b16" />
      <mesh position={[0, -0.06, 0]} receiveShadow castShadow>
        <cylinderGeometry args={[1.95, 1.9, 0.12, 40]} />
        <Mat color="#c99a72" rough={0.55} />
      </mesh>
      <mesh position={[0, -1.3, 0]}>
        <cylinderGeometry args={[0.13, 0.2, 2.4, 10]} />
        <Mat color="#1c1614" />
      </mesh>
      {/* 노트북 */}
      <group position={[0.62, 0, -0.12]} rotation={[0, -0.62, 0]}>
        <Box at={[0, 0.025, 0.25]} size={[0.95, 0.04, 0.62]} color="#8a93a6" />
        <group position={[0, 0.045, -0.06]} rotation={[-0.28, 0, 0]}>
          <Box at={[0, 0.31, 0]} size={[0.95, 0.62, 0.03]} color="#6f788b" />
          <mesh position={[0, 0.31, 0.017]}>
            <planeGeometry args={[0.88, 0.55]} />
            <meshBasicMaterial map={code} />
          </mesh>
        </group>
      </group>
      {/* 커피 */}
      <group position={[0.1, 0, 0.95]}>
        <mesh position={[0, 0.2, 0]} castShadow>
          <cylinderGeometry args={[0.17, 0.13, 0.4, 9]} />
          <Mat color="#5a3a2c" rough={0.3} />
        </mesh>
        <mesh position={[0, 0.41, 0]}>
          <cylinderGeometry args={[0.185, 0.185, 0.035, 9]} />
          <Mat color="#f3ece2" />
        </mesh>
        <mesh position={[0.04, 0.56, 0]} rotation={[0, 0, -0.16]}>
          <cylinderGeometry args={[0.017, 0.017, 0.34, 6]} />
          <Mat color="#2f8f6b" />
        </mesh>
      </group>
      <Box at={[-0.95, 0.018, 0.85]} size={[0.27, 0.03, 0.5]} color="#1b1f2b" turn={0.5} />
    </>
  );
};
