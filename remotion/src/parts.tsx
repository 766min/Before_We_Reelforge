import { type ReactNode, useLayoutEffect, useRef } from "react";
import { random } from "remotion";
import * as THREE from "three";

export type Spot = [number, number, number];

/** 각진 느낌이 나는 칠. 빛을 받는 물건은 모두 이것을 쓴다. */
export const Mat = ({ color, rough = 0.8 }: { color: string; rough?: number }) => (
  <meshStandardMaterial color={color} roughness={rough} flatShading />
);

export const Box = ({ at, size, color, turn = 0 }: { at: Spot; size: Spot; color: string; turn?: number }) => (
  <mesh position={at} rotation={[0, turn, 0]} castShadow receiveShadow>
    <boxGeometry args={size} />
    <Mat color={color} />
  </mesh>
);

/** 같은 모양을 여러 곳에 한 번에 그린다. 하나씩 그리면 영상 만드는 시간이 크게 는다. */
export const Many = ({ spots, children }: { spots: Spot[]; children: ReactNode }) => {
  const ref = useRef<THREE.InstancedMesh>(null);
  useLayoutEffect(() => {
    const place = new THREE.Matrix4();
    spots.forEach((spot, n) => ref.current?.setMatrixAt(n, place.makeTranslation(...spot)));
    if (ref.current) ref.current.instanceMatrix.needsUpdate = true;
  });
  return (
    <instancedMesh ref={ref} args={[undefined, undefined, spots.length]} frustumCulled={false}>
      {children}
    </instancedMesh>
  );
};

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

/** 글자 없이 색 막대로만 그린 코드 화면. 콘티의 코드는 아래 창에 따로 보여 준다. */
export const codeScreen = (seed: string) =>
  paint(256, 160, (pen) => {
    pen.fillStyle = "#10141f";
    pen.fillRect(0, 0, 256, 160);
    const colors = ["#7fd1ff", "#ffb86b", "#c792ea", "#a5e075"];
    for (let row = 0; row < 11; row++) {
      let x = 12 + 14 * Math.floor(random(`${seed}in${row}`) * 3);
      for (let n = 0; n < 3; n++) {
        const width = 16 + random(`${seed}w${row}-${n}`) * 46;
        pen.fillStyle = colors[Math.floor(random(`${seed}c${row}-${n}`) * 4)];
        pen.fillRect(x, 12 + row * 13, width, 6);
        x += width + 7;
      }
    }
  });

/** 밤의 창밖. 불 켜진 창문과 번진 불빛. */
export const nightCity = () => {
  const sharp = paint(1280, 960, (pen) => {
    pen.fillStyle = "#16234d";
    pen.fillRect(0, 0, 1280, 960);
    for (let n = 0; n < 190; n++) {
      pen.fillStyle = ["#ffc46b", "#ffdf9e", "#7ea6ff", "#a9c4ff"][Math.floor(random(`k${n}`) * 4)];
      pen.globalAlpha = 0.5 + random(`g${n}`) * 0.45;
      const x = Math.floor(random(`x${n}`) * 28) * 46;
      pen.fillRect(x + 6, Math.floor(random(`y${n}`) * 20) * 48 + 5, 29, 32);
    }
    for (let n = 0; n < 26; n++) {
      pen.fillStyle = n % 3 ? "#9db8ff" : "#ffb070";
      pen.globalAlpha = 0.25;
      pen.beginPath();
      pen.arc(random(`ox${n}`) * 1280, random(`oy${n}`) * 960, 16 + random(`os${n}`) * 26, 0, 7);
      pen.fill();
    }
  });
  // 하나씩 흐리게 그리면 첫 화면이 나오는 데 1분이 넘게 걸려서 한 번에 흐리게 한다
  return paint(1280, 960, (pen) => {
    pen.filter = "blur(4px)";
    pen.drawImage(sharp.image, 0, 0);
  });
};
