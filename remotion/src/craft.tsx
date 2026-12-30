import { type ReactNode, useMemo } from "react";
import * as THREE from "three";
import { RoundedBoxGeometry } from "three/examples/jsm/geometries/RoundedBoxGeometry.js";
import { mergeGeometries } from "three/examples/jsm/utils/BufferGeometryUtils.js";
import { hairPaint } from "./hair";
import type { Joints, Lump, Part, Pose } from "./cast";
import type { Spot } from "./parts";

/** 늘 같은 순서로 나오는 0~1 난수. */
const dice = (seed: number) => () => {
  seed = (seed + 0x6d2b79f5) | 0;
  let t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
  t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
  return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
};

const WIDE = 0.0031; // 털 한 가닥 굵기의 절반

const spin = ({ turn = 0, yaw = 0 }: Lump) => new THREE.Quaternion().setFromEuler(new THREE.Euler(0, yaw, turn, "YXZ"));

/** 무늬까지 칠한 색. 가장자리로 갈수록 바탕색에 섞인다. */
const shade = (lump: Lump, p: THREE.Vector3, tint: THREE.Color) => {
  tint.set(lump.color);
  if (p.z > 0)
    for (const { at, r, color } of lump.paint ?? [])
      tint.lerp(new THREE.Color(color), 1 - THREE.MathUtils.smoothstep(Math.hypot((p.x - at[0]) / r[0], (p.y - at[1]) / r[1]), 0.6, 1.35));
  return tint;
};

/** 무늬가 있거나 일부만 남긴 덩어리. 남기지 않는 곳은 안으로 접어 넣는다. */
const special = (lump: Lump) => {
  const shape = new THREE.SphereGeometry(1, 80, 60);
  const spots = shape.getAttribute("position");
  const colors = new Float32Array(spots.count * 3);
  const [p, tint, face] = [new THREE.Vector3(), new THREE.Color(), spin(lump)];
  for (let n = 0; n < spots.count; n++) {
    p.fromBufferAttribute(spots, n).multiply(new THREE.Vector3(...lump.r)).applyQuaternion(face).add(new THREE.Vector3(...lump.at));
    shade(lump, p, tint).toArray(colors, n * 3);
    const fold = 1 - 0.25 * Math.min(1, Math.max(0, -(lump.keep?.(p.x, p.y, p.z) ?? 0) / 0.06));
    spots.setXYZ(n, spots.getX(n) * fold, spots.getY(n) * fold, spots.getZ(n) * fold);
  }
  shape.computeVertexNormals();
  shape.setAttribute("color", new THREE.BufferAttribute(colors, 3));
  return shape;
};

/** 점이 덩어리의 어디쯤인지. 1보다 작으면 안쪽이다. */
const depth = (lump: Lump, back: THREE.Quaternion, p: THREE.Vector3) => {
  const q = p.clone().sub(new THREE.Vector3(...lump.at)).applyQuaternion(back);
  if ((lump.half && q.y > 0) || (lump.keep?.(p.x, p.y, p.z) ?? 1) < 0) return Infinity;
  return Math.hypot(q.x / lump.r[0], q.y / lump.r[1], q.z / lump.r[2]);
};

/** 털을 모으는 곳. 한 가닥이 세모 하나이고, 한 번에 그리도록 모두 한 덩어리로 묶는다. */
const fleece = (wide: number) => {
  const roll = dice(7);
  const [spots, normals, colors]: number[][] = [[], [], []];
  const [side, front] = [new THREE.Vector3(), new THREE.Vector3(0, 0, 1)];
  const add = (p: THREE.Vector3, normal: THREE.Vector3, tint: THREE.Color, fur: number) => {
    const lean = new THREE.Vector3(roll() - 0.5, roll() - 0.5, roll() - 0.5).multiplyScalar(3);
    const way = normal.clone().add(lean).normalize();
    const long = fur * (0.55 + 0.9 * roll());
    tint.offsetHSL((roll() - 0.5) * 0.012, 0, (roll() - 0.45) * 0.07);
    p.addScaledVector(normal, -0.004);
    side.crossVectors(way, front).normalize().multiplyScalar(wide); // 넓은 면이 앞을 본다
    spots.push(p.x - side.x, p.y - side.y, p.z - side.z, p.x + side.x, p.y + side.y, p.z + side.z, p.x + way.x * long, p.y + way.y * long, p.z + way.z * long);
    // 섬유 하나하나가 아니라 덩어리 전체의 빛을 받아야 포근해 보인다
    for (let corner = 0; corner < 3; corner++) {
      normals.push(way.x, way.y, way.z);
      colors.push(tint.r, tint.g, tint.b);
    }
  };
  const done = () => {
    const shape = new THREE.BufferGeometry();
    shape.setAttribute("position", new THREE.Float32BufferAttribute(spots, 3));
    shape.setAttribute("normal", new THREE.Float32BufferAttribute(normals, 3));
    shape.setAttribute("color", new THREE.Float32BufferAttribute(colors, 3));
    return shape;
  };
  return { roll, add, done };
};

/** 캐릭터의 털. */
const fibers = (lumps: Lump[], part?: Part) => {
  const { roll, add, done } = fleece(WIDE);
  const backs = lumps.map((lump) => spin(lump).invert());
  const tint = new THREE.Color();
  lumps.forEach((lump, k) => {
    if (!lump.fur || lump.part !== part) return;
    const [a, b, c] = lump.r;
    // 닿을 수 없는 덩어리는 미리 뺀다. 팔은 움직여서 가려진 곳이 드러나므로 서로 빼지 않는다
    const limb = (one: Lump) => (/arm|hand|leg/.test(one.part ?? "") ? one.part : "");
    const near = lumps.flatMap((other, o) => (o !== k && limb(other) === limb(lump) && Math.hypot(...lump.at.map((v, i) => v - other.at[i])) < Math.max(...lump.r) + Math.max(...other.r) ? [o] : []));
    const face = spin(lump);
    const area = 4.2 * Math.PI * ((a * b) ** 1.6 / 3 + (a * c) ** 1.6 / 3 + (b * c) ** 1.6 / 3) ** (1 / 1.6);
    const count = Math.round(area * Math.min(45000, 1100 / lump.fur));
    for (let n = 0; n < count; n++) {
      const [h, t] = [2 * roll() - 1, 2 * Math.PI * roll()];
      if (lump.half && h > 0) continue;
      const w = Math.sqrt(1 - h * h);
      const u = new THREE.Vector3(w * Math.cos(t), h, w * Math.sin(t));
      const normal = new THREE.Vector3(u.x / a, u.y / b, u.z / c).normalize().applyQuaternion(face);
      if (normal.z < -0.4) continue; // 등 쪽은 화면에 나오지 않는다
      const p = new THREE.Vector3(u.x * a, u.y * b, u.z * c).applyQuaternion(face).add(new THREE.Vector3(...lump.at));
      if ((lump.keep?.(p.x, p.y, p.z) ?? 1) < 0) continue;
      if (near.some((o) => depth(lumps[o], backs[o], p) < 0.985)) continue;
      add(p, normal, shade(lump, p, tint), lump.fur);
    }
  });
  return done();
};

/** 털 아래의 몸. 재질이 같은 덩어리끼리 묶는다. */
const bodies = (lumps: Lump[]) =>
  [true, false].flatMap((furry) =>
    [true, false].flatMap((half) => {
      const parts = lumps
        .filter((lump) => !!lump.fur === furry && !!lump.half === half)
        .map((lump) => {
          const [wide, high] = Math.max(...lump.r) < (furry ? 0.09 : 0.03) ? [14, 10] : furry ? [26, 18] : [40, 28];
          const shape = lump.paint || lump.keep ? special(lump) : half ? new THREE.SphereGeometry(1, 40, 20, 0, Math.PI * 2, Math.PI / 2, Math.PI / 2) : new THREE.SphereGeometry(1, wide, high);
          if (!shape.hasAttribute("color")) {
            const tint = new THREE.Color(lump.color);
            shape.setAttribute("color", new THREE.Float32BufferAttribute(Array.from({ length: shape.getAttribute("position").count }, () => tint.toArray()).flat(), 3));
          }
          return shape.applyMatrix4(new THREE.Matrix4().compose(new THREE.Vector3(...lump.at), spin(lump), new THREE.Vector3(...lump.r)));
        });
      return parts.length ? [{ shape: mergeGeometries(parts), furry, half }] : [];
    }),
  );

/** 부위마다 따로 묶는다. 이름이 없는 부위는 몸통이다. */
const make = (lumps: Lump[]) =>
  [...new Set(lumps.map(({ part }) => part))].map((part) => ({ part, body: bodies(lumps.filter((lump) => lump.part === part)), hair: fibers(lumps, part) }));
const made = new WeakMap<Lump[], ReturnType<typeof make>>(); // 표정이 바뀔 때마다 털을 다시 심지 않는다

/** 양모 펠트. 덩어리마다 짧은 섬유를 촘촘히 심고, 관절을 중심으로 부위를 움직인다. */
export const Felt = ({ lumps, joints, pose }: { lumps: Lump[]; joints: Joints; pose: Pose }) => {
  const pieces = useMemo(() => {
    const done = made.get(lumps) ?? make(lumps);
    made.set(lumps, done);
    return done;
  }, [lumps]);
  const draw = (part?: Part): ReactNode => {
    const { turn, move = [0, 0, 0], size } = (part && pose[part]) ?? {};
    const [x, y, z] = (part && joints[part]?.at) ?? [0, 0, 0];
    return (
      <group key={part ?? "body"} position={[x + move[0], y + move[1], z + move[2]]} rotation={turn} scale={size}>
        <group position={[-x, -y, -z]}>
          {pieces
            .filter((piece) => piece.part === part)
            .map(({ body, hair }) => (
              <group key="skin">
                {body.map(({ shape, furry, half }) => (
                  <mesh key={`${furry}${half}`} geometry={shape} castShadow receiveShadow>
                    <meshStandardMaterial vertexColors roughness={furry ? 1 : 0.28} side={half ? THREE.DoubleSide : THREE.FrontSide} />
                  </mesh>
                ))}
                <mesh geometry={hair} material={hairPaint} receiveShadow />
              </group>
            ))}
          {(Object.keys(joints) as Part[]).filter((child) => joints[child]?.on === part).map(draw)}
        </group>
      </group>
    );
  };
  return draw();
};

/** 모양 전체를 한 가지 색으로 칠한다. */
export const dye = (shape: THREE.BufferGeometry, color: string) => {
  const flat = shape.index ? shape.toNonIndexed() : shape;
  const tint = new THREE.Color(color).toArray();
  flat.setAttribute("color", new THREE.Float32BufferAttribute(Array.from({ length: flat.getAttribute("position").count }, () => tint).flat(), 3));
  return flat;
};

/** 둥근 덩어리 여러 개를 한 모양으로 묶는다. */
export const puff = (lumps: Lump[], fine = 20) =>
  mergeGeometries(
    lumps.map((lump) => dye(new THREE.SphereGeometry(1, fine, Math.round(fine * 0.7)), lump.color).applyMatrix4(new THREE.Matrix4().compose(new THREE.Vector3(...lump.at), spin(lump), new THREE.Vector3(...lump.r)))),
  );

/** 모서리가 둥근 도톰한 판. */
export const plank = ([x, y, z]: Spot, [w, h, d]: Spot, color: string, round = 0.45) => dye(new RoundedBoxGeometry(w, h, d, 3, Math.min(w, h, d) * round), color).translate(x, y, z);

/** 옆모습을 한 바퀴 돌려 만든 모양. 점은 [가운데에서 떨어진 거리, 높이]이다. */
export const spun = (points: [number, number][], color: string) => dye(new THREE.LatheGeometry(new THREE.SplineCurve(points.map(([x, y]) => new THREE.Vector2(Math.max(x, 0.001), y))).getPoints(24), 28), color);

/** 펠트 천을 오려 낸 모양. */
export const cutout = (points: [number, number][], depth: number, color: string) =>
  dye(new THREE.ExtrudeGeometry(new THREE.Shape(points.map(([x, y]) => new THREE.Vector2(x, y))), { depth, bevelSize: 0.03, bevelThickness: 0.03, bevelSegments: 3 }), color);

/** 색칠한 모양의 겉에 고르게 털을 심는다. dense는 넓이 1에 심는 가닥 수다. */
const fuzz = (shape: THREE.BufferGeometry, fur: number, dense: number, wide: number) => {
  const { roll, add, done } = fleece(wide);
  const [spots, normals, colors] = ["position", "normal", "color"].map((name) => shape.getAttribute(name));
  const [a, b, c, p, normal, tint] = [...Array.from({ length: 5 }, () => new THREE.Vector3()), new THREE.Color()] as [THREE.Vector3, THREE.Vector3, THREE.Vector3, THREE.Vector3, THREE.Vector3, THREE.Color];
  const mix = (from: THREE.BufferAttribute | THREE.InterleavedBufferAttribute, n: number, u: number, v: number, into: THREE.Vector3) => {
    into.set(0, 0, 0);
    [1 - u - v, u, v].forEach((much, corner) => into.addScaledVector(a.fromBufferAttribute(from, n + corner), much));
    return into;
  };
  for (let n = 0; n < spots.count; n += 3) {
    a.fromBufferAttribute(spots, n);
    const size = b.fromBufferAttribute(spots, n + 1).sub(a).cross(c.fromBufferAttribute(spots, n + 2).sub(a)).length() / 2;
    for (let left = Math.floor(size * dense + roll()); left > 0; left--) {
      let [u, v] = [roll(), roll()];
      if (u + v > 1) [u, v] = [1 - u, 1 - v];
      if (mix(normals, n, u, v, normal).normalize().z < -0.4) continue;
      add(mix(spots, n, u, v, p).clone(), normal, tint.fromBufferAttribute(colors as THREE.BufferAttribute, n), fur);
    }
  }
  return done();
};

/** 펠트로 만든 소품. 멀리 있어 빛이 닿지 않는 것은 far로 두면 위쪽이 밝게 칠해진다. */
export const Woolly = ({ shape, fur = 0.02, dense = 11000, wide = 0.0055, far = false }: { shape: THREE.BufferGeometry; fur?: number; dense?: number; wide?: number; far?: boolean }) => {
  const [body, hair] = useMemo(() => {
    const hairs = fuzz(shape, fur, dense, wide);
    if (far)
      for (const one of [shape, hairs]) {
        const [normals, colors] = [one.getAttribute("normal"), one.getAttribute("color")];
        for (let n = 0; n < colors.count; n++) {
          const light = 0.86 + 0.14 * normals.getY(n);
          colors.setXYZ(n, colors.getX(n) * light, colors.getY(n) * light, colors.getZ(n) * light);
        }
      }
    return [shape, hairs];
  }, [shape, fur, dense, wide, far]);
  const skin = far ? <meshBasicMaterial vertexColors toneMapped={false} side={THREE.DoubleSide} /> : <meshLambertMaterial vertexColors side={THREE.DoubleSide} />;
  return (
    <>
      <mesh geometry={body} castShadow={!far} receiveShadow={!far}>
        {skin}
      </mesh>
      {far ? (
        <mesh geometry={hair}>
          <meshBasicMaterial vertexColors toneMapped={false} />
        </mesh>
      ) : (
        <mesh geometry={hair} material={hairPaint} receiveShadow />
      )}
    </>
  );
};
