import { useMemo } from "react";
import { random } from "remotion";
import { Box, codeScreen, Mat, nightCity, type Spot } from "./parts";

const BOOKS = ["#c8553d", "#e0a458", "#4f7c78", "#7d6b91", "#d8c7a3"];

const Monitor = ({ at, turn, seed }: { at: Spot; turn: number; seed: string }) => {
  const code = useMemo(() => codeScreen(seed), [seed]);
  return (
    <group position={at} rotation={[0, turn, 0]}>
      <Box at={[0, 0.03, 0]} size={[0.5, 0.05, 0.32]} color="#20242f" />
      <Box at={[0, 0.25, -0.05]} size={[0.09, 0.45, 0.06]} color="#20242f" />
      <Box at={[0, 0.93, 0]} size={[1.5, 0.95, 0.07]} color="#171a23" />
      <mesh position={[0, 0.93, 0.04]}>
        <planeGeometry args={[1.4, 0.85]} />
        <meshBasicMaterial map={code} />
      </mesh>
    </group>
  );
};

const Shelf = () => (
  <group position={[2.35, 0, -2.0]}>
    {[1.15, 1.95, 2.75].map((y, row) => (
      <group key={y}>
        <Box at={[0, y, 0]} size={[1.7, 0.07, 0.45]} color="#5a3d2e" />
        {Array.from({ length: 8 }, (_, n) => {
          const height = 0.36 + random(`bh${row}-${n}`) * 0.22;
          const color = BOOKS[Math.floor(random(`bc${row}-${n}`) * BOOKS.length)];
          return (
            <Box key={n} at={[-0.7 + n * 0.17, y + 0.035 + height / 2, 0]} size={[0.13, height, 0.3]} color={color} />
          );
        })}
      </group>
    ))}
  </group>
);

/** 늦은 밤의 작업실. */
export const Office = ({ time }: { time: number }) => {
  const city = useMemo(nightCity, []);
  return (
    <>
      <ambientLight color="#8a78b8" intensity={0.85} />
      {/* 모니터 빛은 아주 조금 흔들린다 */}
      <pointLight position={[0.3, 1.0, -0.9]} intensity={5 + 0.4 * Math.sin(time * 7)} color="#7fc4ff" />
      <pointLight position={[-2.1, 1.35, -0.7]} intensity={9} color="#ffb066" />
      <Box at={[0, 1.5, -2.4]} size={[16, 9, 0.2]} color="#584468" />
      <Box at={[0, -2.55, 0]} size={[30, 0.1, 30]} color="#33262f" />
      {/* 창문 */}
      <group position={[-2.1, 2.75, -2.28]}>
        <Box at={[0, 0, 0]} size={[2.1, 1.7, 0.06]} color="#2b2130" />
        <mesh position={[0, 0, 0.04]}>
          <planeGeometry args={[1.9, 1.5]} />
          <meshBasicMaterial map={city} />
        </mesh>
        <Box at={[0, 0, 0.06]} size={[0.06, 1.5, 0.04]} color="#2b2130" />
      </group>
      <Shelf />
      {/* 책상 */}
      <Box at={[0, -0.07, -0.35]} size={[6.4, 0.14, 2.9]} color="#a8693f" />
      <Box at={[0, -0.07, 1.12]} size={[6.4, 0.16, 0.06]} color="#7c4a2b" />
      <Box at={[-2.6, -1.3, -0.4]} size={[0.9, 2.35, 2.4]} color="#2a2233" />
      <Box at={[2.6, -1.3, -0.4]} size={[0.9, 2.35, 2.4]} color="#2a2233" />
      <Monitor at={[-0.35, 0, -1.45]} turn={0.08} seed="left" />
      <Monitor at={[1.22, 0, -1.3]} turn={-0.28} seed="right" />
      <Box at={[0.75, 0.03, 0.2]} size={[0.95, 0.05, 0.34]} color="#d9d3c7" turn={-0.2} />
      <Box at={[1.55, 0.03, 0.35]} size={[0.16, 0.06, 0.24]} color="#d9d3c7" turn={-0.2} />
      {/* 스탠드 */}
      <group position={[-2.1, 0, -0.75]}>
        <mesh position={[0, 0.03, 0]} castShadow>
          <cylinderGeometry args={[0.22, 0.25, 0.06, 10]} />
          <Mat color="#3b3242" />
        </mesh>
        <mesh position={[0, 0.6, 0]}>
          <cylinderGeometry args={[0.03, 0.03, 1.15, 6]} />
          <Mat color="#3b3242" />
        </mesh>
        <mesh position={[0, 1.35, 0]}>
          <cylinderGeometry args={[0.16, 0.42, 0.46, 8]} />
          <meshBasicMaterial color="#ffd9a0" />
        </mesh>
      </group>
      {/* 머그컵 */}
      <mesh position={[0.1, 0.17, 0.85]} castShadow>
        <cylinderGeometry args={[0.16, 0.14, 0.34, 10]} />
        <Mat color="#4f9d8f" />
      </mesh>
      <mesh position={[0.27, 0.18, 0.85]}>
        <torusGeometry args={[0.08, 0.025, 6, 12]} />
        <Mat color="#4f9d8f" />
      </mesh>
      <Box at={[-1.55, 0.05, 0.6]} size={[0.6, 0.1, 0.42]} color="#c8553d" turn={0.35} />
      <Box at={[-1.55, 0.14, 0.6]} size={[0.52, 0.08, 0.38]} color="#e0c27a" turn={0.15} />
    </>
  );
};
