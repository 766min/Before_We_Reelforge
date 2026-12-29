import * as THREE from "three";

export type Spot = [number, number, number];

/** 씨앗이 같으면 늘 같은 0~1 난수. */
export const random = (seed: string) => {
  let h = 2166136261;
  for (const letter of seed) h = Math.imul(h ^ letter.charCodeAt(0), 16777619);
  h = Math.imul(h ^ (h >>> 15), 2246822507);
  h = Math.imul(h ^ (h >>> 13), 3266489909);
  return ((h ^ (h >>> 16)) >>> 0) / 4294967296;
};

/** 양모 천. 바탕을 칠한 뒤 짧은 섬유를 사방으로 긋는다. */
export const wool = (
  width: number,
  height: number,
  base: (pen: CanvasRenderingContext2D) => void,
  long = 20,
  strength = 0.1,
) =>
  paint(width, height, (pen) => {
    base(pen);
    pen.lineWidth = 1.6;
    for (let n = 0; n < (width * height) / 70; n++) {
      const [x, y, a, size] = ["x", "y", "a", "s"].map((name) => random(`wool${name}${n}`));
      pen.strokeStyle =
        n % 2 ? `rgba(255,255,255,${strength})` : `rgba(60,40,20,${strength * 0.55})`;
      pen.beginPath();
      const [dx, dy] = [
        Math.cos(a * 6.3) * long * (0.4 + size),
        Math.sin(a * 6.3) * long * (0.4 + size),
      ];
      pen.moveTo(x * width, y * height);
      pen.quadraticCurveTo(
        x * width + dx * 0.5 + dy * 0.25,
        y * height + dy * 0.5 - dx * 0.25,
        x * width + dx,
        y * height + dy,
      );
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
    wool(
      1024,
      1024,
      (pen) => {
        pen.fillStyle = color;
        pen.fillRect(0, 0, 1024, 1024);
      },
      16,
      strength,
    ),
    {
      wrapS: THREE.RepeatWrapping,
      wrapT: THREE.RepeatWrapping,
      repeat: new THREE.Vector2(across, down),
      anisotropy: 2,
    },
  );
