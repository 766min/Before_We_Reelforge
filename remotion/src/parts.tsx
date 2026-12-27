import { useMemo } from "react";
import { random } from "remotion";
import * as THREE from "three";

export type Spot = [number, number, number];

/** 그림자를 만드는 가장 큰 빛. 배경마다 색과 세기가 다르다. */
export const KeyLight = ({ color, intensity, at = [1.4, 4.8, 3.6] }: { color: string; intensity: number; at?: Spot }) => (
  <spotLight
    position={at}
    angle={0.75}
    penumbra={0.9}
    intensity={intensity}
    color={color}
    castShadow
    shadow-mapSize={[1024, 1024]}
    shadow-bias={-0.002}
  />
);

/** 불빛 둘레에 번지는 빛. */
export const Glow = ({ at, size, color, strength = 0.8 }: { at: Spot; size: number; color: string; strength?: number }) => {
  const map = useMemo(
    () =>
      paint(128, 128, (pen) => {
        const fill = pen.createRadialGradient(64, 64, 0, 64, 64, 64);
        fill.addColorStop(0, "rgba(255,255,255,1)");
        fill.addColorStop(0.25, "rgba(255,255,255,0.42)");
        fill.addColorStop(0.6, "rgba(255,255,255,0.1)");
        fill.addColorStop(1, "rgba(255,255,255,0)");
        pen.fillStyle = fill;
        pen.fillRect(0, 0, 128, 128);
      }),
    [],
  );
  return (
    <sprite position={at} scale={[size, size, 1]}>
      <spriteMaterial map={map} color={color} opacity={strength} blending={THREE.AdditiveBlending} depthWrite={false} fog={false} />
    </sprite>
  );
};

/** 양모 천. 바탕을 칠한 뒤 짧은 섬유를 사방으로 긋는다. */
export const wool = (width: number, height: number, base: (pen: CanvasRenderingContext2D) => void, long = 20, strength = 0.1) =>
  paint(width, height, (pen) => {
    base(pen);
    pen.lineWidth = 1.6;
    for (let n = 0; n < (width * height) / 70; n++) {
      const [x, y, a, size] = ["x", "y", "a", "s"].map((name) => random(`wool${name}${n}`));
      pen.strokeStyle = n % 2 ? `rgba(255,255,255,${strength})` : `rgba(60,40,20,${strength * 0.55})`;
      pen.beginPath();
      const [dx, dy] = [Math.cos(a * 6.3) * long * (0.4 + size), Math.sin(a * 6.3) * long * (0.4 + size)];
      pen.moveTo(x * width, y * height);
      pen.quadraticCurveTo(x * width + dx * 0.5 + dy * 0.25, y * height + dy * 0.5 - dx * 0.25, x * width + dx, y * height + dy);
      pen.stroke();
    }
  });

export const paint = (
  width: number,
  height: number,
  draw: (pen: CanvasRenderingContext2D) => void,
) => {
  const canvas = document.createElement("canvas");
  canvas.width = width;
  canvas.height = height;
  const pen = canvas.getContext("2d");
  if (!pen) throw new Error("2D 캔버스를 쓸 수 없습니다.");
  draw(pen);
  const texture = new THREE.CanvasTexture(canvas);
  texture.colorSpace = THREE.SRGBColorSpace;
  return texture;
};

/** 바닥과 벽에 까는 한 가지 색 천. */
export const cloth = (color: string, across: number, down: number, strength = 0.3) =>
  Object.assign(
    wool(1024, 1024, (pen) => {
      pen.fillStyle = color;
      pen.fillRect(0, 0, 1024, 1024);
    }, 16, strength),
    { wrapS: THREE.RepeatWrapping, wrapT: THREE.RepeatWrapping, repeat: new THREE.Vector2(across, down), anisotropy: 2 },
  );

/** 털실을 붙인 것 같은 코드 화면. 글자 없이 색 막대로만 그린다. 콘티의 코드는 아래 창에 따로 보여 준다. */
export const codeScreen = (seed: string) =>
  wool(1024, 640, (pen) => {
    pen.fillStyle = "#1b2236";
    pen.fillRect(0, 0, 1024, 640);
    pen.lineCap = "round";
    pen.lineWidth = 27;
    for (let row = 0; row < 10; row++) {
      let x = 60 + 56 * Math.floor(random(`${seed}in${row}`) * 3);
      for (let n = 0; n < 3; n++) {
        const width = 64 + random(`${seed}w${row}-${n}`) * 184;
        pen.strokeStyle = ["#7fd1ff", "#ffb86b", "#c792ea", "#a5e075"][Math.floor(random(`${seed}c${row}-${n}`) * 4)];
        pen.beginPath();
        pen.moveTo(x, 52 + row * 59);
        pen.lineTo(x + width, 52 + row * 59);
        pen.stroke();
        x += width + 56;
      }
    }
  }, 9, 0.2);
