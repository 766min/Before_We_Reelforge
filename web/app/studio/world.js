import * as THREE from "three";
import { mergeGeometries } from "three/examples/jsm/utils/BufferGeometryUtils.js";
import { ACTORS } from "./cast";
import { dye, fuzz, make, plank, puff } from "./craft";
import { board, books, lampPole, lampShade, plant, rack, windowFrame } from "./furniture";
import { hairPaint } from "./hair";
import { cloth } from "./cloth";

const skin = [1, 0.28].map(
  (roughness) => new THREE.MeshStandardMaterial({ vertexColors: true, roughness }),
);
const inner = new THREE.MeshStandardMaterial({
  vertexColors: true,
  roughness: 0.28,
  side: THREE.DoubleSide,
});

const made = {}; // 휴대폰 속에 한 번 더 나올 때 털을 다시 심지 않는다
/** 영상에 나오는 캐릭터를 관절째 세운다. move(acting)로 움직인다. */
export const puppet = (name) => {
  const { calm, joints, pose } = ACTORS[name];
  const pieces = (made[name] ??= make(calm));
  const hinges = {};
  const draw = (part) => {
    const at = joints[part]?.at ?? [0, 0, 0];
    const outer = new THREE.Group(),
      shift = new THREE.Group();
    outer.position.set(...at);
    shift.position.set(-at[0], -at[1], -at[2]);
    outer.add(shift);
    for (const piece of pieces.filter((one) => one.part === part)) {
      for (const { shape, furry, half } of piece.body) {
        const mesh = new THREE.Mesh(shape, half ? inner : skin[furry ? 0 : 1]);
        mesh.castShadow = mesh.receiveShadow = true;
        shift.add(mesh);
      }
      if (piece.hair.attributes.position.count) shift.add(new THREE.Mesh(piece.hair, hairPaint));
    }
    for (const child of Object.keys(joints)) if (joints[child].on === part) shift.add(draw(child));
    if (part) hinges[part] = { outer, at, shift };
    return outer;
  };
  const group = new THREE.Group();
  group.add(draw());
  const [S, G, U, Q] = [
    new THREE.Vector3(),
    new THREE.Vector3(),
    new THREE.Vector3(),
    new THREE.Quaternion(),
  ];
  return {
    group,
    /** 팔을 돌리고 조금 늘여 손(hand)이 goal에 닿게 한다. */
    reach(part, hand, goal, much, most) {
      const { outer } = hinges[part];
      outer.getWorldPosition(S);
      hand.getWorldPosition(U).sub(S);
      G.copy(goal).sub(S);
      const long = Math.min(most, Math.max(0.7, G.length() / U.length()));
      Q.setFromUnitVectors(U.normalize(), G.normalize());
      const base = outer.parent.getWorldQuaternion(new THREE.Quaternion());
      outer.quaternion.slerp(
        base.clone().invert().multiply(Q).multiply(base).multiply(outer.quaternion),
        much,
      );
      outer.scale.multiplyScalar(1 + (long - 1) * much);
      outer.updateMatrixWorld(true);
    },
    /** 부위에 점을 하나 붙인다. 손에 쥔 연필의 자리를 알려고 쓴다. */
    pin(part, at) {
      const o = new THREE.Object3D();
      o.position.set(...at);
      hinges[part].shift.add(o);
      return o;
    },
    move(acting, look = [0, 0], arms) {
      const now = { ...pose(acting) };
      for (const part in arms)
        now[part] = {
          ...now[part],
          turn: (now[part]?.turn ?? [0, 0, 0]).map((v, k) => v + arms[part][k]),
        };
      for (const part in hinges) {
        const { outer, at } = hinges[part];
        const { turn = [0, 0, 0], move = [0, 0, 0], size = [1, 1, 1] } = now[part] ?? {};
        outer.position.set(at[0] + move[0], at[1] + move[1], at[2] + move[2]);
        outer.rotation.set(...turn);
        if (part === "head") {
          outer.rotation.x += look[1];
          outer.rotation.y += look[0];
        }
        outer.scale.set(...size);
      }
      const { wow, time } = acting;
      group.children[0].position.y = 0.12 * wow;
      group.children[0].scale.set(1 - 0.04 * wow, 1 + 0.05 * wow + 0.008 * Math.sin(time * 3), 1);
    },
  };
};

const lambert = new THREE.MeshLambertMaterial({ vertexColors: true, side: THREE.DoubleSide });
/** 털이 난 소품. */
export const woolly = (shape, at, { fur = 0.022, dense = 1500, wide = 0.011, size = 1 } = {}) => {
  const group = new THREE.Group();
  const body = new THREE.Mesh(shape, lambert);
  body.castShadow = body.receiveShadow = true;
  group.add(body, new THREE.Mesh(fuzz(shape, fur, dense, wide), hairPaint));
  group.position.set(...at);
  group.scale.setScalar(size);
  return group;
};

const WOOD = "#c79a72";
const LEVELS = [0.1, 0.56, 1.02, 1.48, 1.94];
export const room = () => {
  const all = new THREE.Group();
  const plane = (w, h, map) => {
    const m = new THREE.Mesh(new THREE.PlaneGeometry(w, h), new THREE.MeshLambertMaterial({ map }));
    m.receiveShadow = true;
    return m;
  };
  const wall = plane(44, 18, cloth("#bccde6", 19, 8, 0.16));
  wall.position.set(0, 6, -2.6);
  const floor = plane(44, 16, cloth("#d9b48c", 22, 8));
  floor.rotation.x = -Math.PI / 2;
  floor.position.z = 5;
  const glass = mergeGeometries([
    plank([0, 0, 0], [1.24, 0.96, 0.04], "#cfe8fb"),
    puff([
      { at: [-0.3, 0.16, 0.03], r: [0.18, 0.07, 0.03], color: "#fff" },
      { at: [-0.18, 0.21, 0.03], r: [0.12, 0.08, 0.03], color: "#fff" },
      { at: [0.33, -0.2, 0.03], r: [0.16, 0.06, 0.03], color: "#fff" },
    ]),
  ]);
  const shelf = mergeGeometries([
    rack(1.5, LEVELS, 0.36, WOOD),
    ...LEVELS.slice(0, 4).map((y, n) =>
      books(`shelf${n}`, 1.5, y, ["#d98873", "#8fb0a4", "#e8c37f", "#6f8fd0", "#f0e2cd"]),
    ),
  ]);
  all.add(
    wall,
    floor,
    woolly(glass, [-1.95, 1.72, -2.55], { size: 1.35 }),
    woolly(windowFrame("#fbf3e6", ["#e4ecf7", "#cfdcf0"]), [-1.95, 1.72, -2.5], { size: 1.35 }),
    woolly(
      board("#d8b48c", ["#fff3b8", "#ffd2c2", "#cfe6d4", "#cfdcf4", "#fff3b8", "#ffd2c2"]),
      [0.62, 1.72, -2.5],
      { size: 1.25 },
    ),
    woolly(shelf, [2.95, 0, -2.2]),
    woolly(plant("#f3e3cf"), [-2.75, 0, -1.9], { size: 1.2 }),
    woolly(lampPole(1.25, "#8d7a72"), [4.35, 0, -1.9]),
    woolly(lampShade("#ffe2ae"), [4.35, 1.22, -1.9]),
  );
  return all;
};
export const table = () =>
  woolly(
    mergeGeometries([
      plank([0, 0.4, 0], [3.9, 0.1, 1.2], WOOD),
      ...[-1.75, 1.75].map((x) => plank([x, 0.18, 0], [0.13, 0.36, 0.6], "#b5865f")),
    ]),
    [0, 0, 0.92],
    { fur: 0.012, dense: 5000, wide: 0.004 },
  );

/** 연필. 끝이 원점이고 위로 선다. */
export const pencil = (color) =>
  woolly(
    mergeGeometries([
      dye(new THREE.ConeGeometry(0.045, 0.12, 14), "#f3d6ae")
        .rotateX(Math.PI)
        .translate(0, 0.06, 0),
      dye(new THREE.ConeGeometry(0.018, 0.045, 10), "#1c2540")
        .rotateX(Math.PI)
        .translate(0, 0.021, 0),
      dye(new THREE.CylinderGeometry(0.045, 0.045, 0.5, 14), color).translate(0, 0.37, 0),
      dye(new THREE.CylinderGeometry(0.047, 0.047, 0.07, 14), "#f28fa4").translate(0, 0.65, 0),
    ]),
    [0, 0, 0],
    { fur: 0.006, dense: 6000, wide: 0.003 },
  );
const slab = (w, h, r) => {
  const [x, y] = [w / 2, h / 2];
  return new THREE.Shape()
    .moveTo(-x + r, -y)
    .lineTo(x - r, -y)
    .quadraticCurveTo(x, -y, x, -y + r)
    .lineTo(x, y - r)
    .quadraticCurveTo(x, y, x - r, y)
    .lineTo(-x + r, y)
    .quadraticCurveTo(-x, y, -x, y - r)
    .lineTo(-x, -y + r)
    .quadraticCurveTo(-x, -y, -x + r, -y);
};
/** 스프링 공책의 표지. 종이에 가려지는 가운데는 비우고 앞뒤 테두리에만 털을 심는다. */
export const binder = (w, h, color) => {
  const all = new THREE.Group(),
    rim = slab(w + 0.1, h + 0.1, 0.09);
  rim.holes.push(slab(w - 0.12, h - 0.12, 0.05));
  const shape = dye(
    new THREE.ExtrudeGeometry(rim, {
      depth: 0.008,
      bevelSize: 0.012,
      bevelThickness: 0.01,
      bevelSegments: 2,
      curveSegments: 6,
    }),
    color,
  );
  for (const turn of [0, Math.PI]) {
    const half = woolly(shape, [0, 0, 0], { fur: 0.018, dense: 9000, wide: 0.0042 });
    half.rotation.y = turn;
    all.add(half);
  }
  const rings = new THREE.Mesh(
    mergeGeometries(
      Array.from({ length: 8 }, (_, n) =>
        new THREE.TorusGeometry(0.042, 0.009, 7, 16)
          .rotateY(Math.PI / 2)
          .translate((n / 7 - 0.5) * (w - 0.14), h / 2 + 0.012, 0),
      ),
    ),
    new THREE.MeshStandardMaterial({ color: "#fff4df", roughness: 0.35 }),
  );
  rings.castShadow = true;
  all.add(rings);
  return all;
};
const LINT = { fur: 0.007, dense: 9000, wide: 0.003 };
/** 펠트 휴대폰. 화면 둘레는 도톰한 테두리, 뒤에는 카메라와 하트를 꿰맸다. */
export const handset = (w, h, color, trim) => {
  const all = new THREE.Group(),
    felt = (shape, depth) =>
      new THREE.ExtrudeGeometry(shape, {
        depth,
        bevelSize: 0.012,
        bevelThickness: 0.014,
        bevelSegments: 3,
        curveSegments: 8,
      });
  const rim = slab(w + 0.03, h + 0.03, 0.1);
  rim.holes.push(slab(w - 0.004, h - 0.004, 0.09));
  const front = woolly(dye(felt(rim, 0.03), color), [0, 0, -0.02], LINT);
  const lens = (x, y) => [
    puff([{ at: [x, y, 0.09], r: [0.085, 0.085, 0.035], color: trim }]),
    puff([{ at: [x, y, 0.125], r: [0.045, 0.045, 0.02], color: "#1c2540" }]),
  ];
  const back = woolly(
    mergeGeometries([
      dye(felt(slab(w + 0.03, h + 0.03, 0.1), 0.02), color),
      ...lens(-0.24, 0.55),
      ...lens(-0.24, 0.32),
      puff([
        { at: [-0.05, -0.05, 0.05], r: [0.1, 0.13, 0.03], turn: 0.6, color: "#ff8fb0" },
        { at: [0.05, -0.05, 0.05], r: [0.1, 0.13, 0.03], turn: -0.6, color: "#ff8fb0" },
      ]),
    ]),
    [0, 0, -0.03],
    LINT,
  );
  back.rotation.y = Math.PI;
  all.add(front, back);
  return all;
};
/** 모서리가 둥근 화면. */
export const glass = (w, h, r) => {
  const shape = new THREE.ShapeGeometry(slab(w, h, r), 8),
    at = shape.attributes.position,
    uv = shape.attributes.uv;
  for (let n = 0; n < at.count; n++) uv.setXY(n, at.getX(n) / w + 0.5, at.getY(n) / h + 0.5);
  return shape;
};
/** 펠트 필름 한 칸. 위아래에 크림색 구멍 조각을 붙였다. */
export const filmCell = () =>
  woolly(
    mergeGeometries([
      plank([0, 0, 0], [0.68, 0.52, 0.05], "#4a4f86", 0.4),
      ...[-0.21, 0.21].flatMap((y) =>
        [-0.24, -0.08, 0.08, 0.24].map((x) =>
          plank([x, y, 0.022], [0.085, 0.055, 0.03], "#fff3d6"),
        ),
      ),
    ]),
    [0, 0, 0],
    { fur: 0.016, dense: 5200, wide: 0.0042 },
  );
/** 이음이 쓰는 까만 선글라스. */
export const shades = () =>
  woolly(
    mergeGeometries([
      plank([-0.15, 0, 0], [0.25, 0.15, 0.05], "#20243c", 0.9),
      plank([0.15, 0, 0], [0.25, 0.15, 0.05], "#20243c", 0.9),
      plank([0, 0.05, 0], [0.56, 0.04, 0.045], "#20243c"),
      ...[-0.2, 0.1].map((x) =>
        plank([x, 0.025, 0.028], [0.06, 0.03, 0.012], "#ffffff").rotateZ(0),
      ),
    ]),
    [0, 0, 0],
    { fur: 0.007, dense: 9000, wide: 0.003 },
  );
/** 살짝 말린 종이 한 장. */
export const leafShape = (w, h) => {
  const shape = new THREE.PlaneGeometry(w, h, 14, 18),
    at = shape.attributes.position;
  for (let n = 0; n < at.count; n++) {
    const [x, y] = [at.getX(n) / w, at.getY(n) / h];
    at.setZ(n, 0.45 * Math.max(0, x - y - 0.62) ** 2 + 0.16 * Math.max(0, -x - y - 0.7) ** 2);
  }
  shape.computeVertexNormals();
  return shape;
};
/** 콘티 사진에 나오는 펠트 소품. */
const PROP = { fur: 0.016, dense: 7000, wide: 0.0045 };
export const crate = (at) =>
  woolly(
    mergeGeometries([
      plank([0, 0, 0], [0.62, 0.5, 0.4], "#e08a4c", 0.18),
      ...[-0.18, 0, 0.18].map((x) => plank([x, 0, 0.2], [0.07, 0.36, 0.06], "#b55f2c")),
    ]),
    at,
    PROP,
  );
export const barrel = (at) =>
  woolly(
    mergeGeometries(
      [-0.2, 0, 0.2].map((y, n) =>
        dye(
          new THREE.CylinderGeometry(0.27, 0.27, 0.17, 26),
          ["#3c63c4", "#5b83e0", "#88a8f2"][n],
        ).translate(0, y, 0),
      ),
    ),
    at,
    PROP,
  );
const sign =
  (color, ...bars) =>
  (at) => {
    const one = woolly(
      mergeGeometries(
        bars.map(([x, y, long, turn]) =>
          plank([0, 0, 0], [long, 0.12, 0.1], color).rotateZ(turn).translate(x, y, 0),
        ),
      ),
      at,
      PROP,
    );
    return one;
  };
export const cross = sign("#dc4030", [0, 0, 0.8, 0.75], [0, 0, 0.8, -0.75]);
export const check = sign("#2fa36b", [-0.16, -0.06, 0.32, -0.8], [0.1, 0.03, 0.56, 0.95]);
/** 뽑힌 콘티에 붙는 펠트 도장. */
export const seal = () =>
  woolly(
    mergeGeometries([
      puff([{ at: [0, 0, 0], r: [0.19, 0.19, 0.045], color: "#2f6fe4" }], 28),
      plank([0, 0, 0], [0.12, 0.05, 0.04], "#fff6e0")
        .rotateZ(-0.8)
        .translate(-0.062, -0.022, 0.045),
      plank([0, 0, 0], [0.22, 0.05, 0.04], "#fff6e0").rotateZ(0.9).translate(0.036, 0.018, 0.045),
    ]),
    [0, 0, 0],
    { fur: 0.012, dense: 12000, wide: 0.0036 },
  );
export const arrow = sign(
  "#ffb52e",
  [0, 0, 0.5, 0],
  [0.18, 0.09, 0.3, -0.8],
  [0.18, -0.09, 0.3, 0.8],
);
export const lights = () => {
  const ambient = new THREE.AmbientLight("#eef2ff", 1.75),
    key = new THREE.SpotLight("#ffe6c8", 190, 0, 0.75, 0.9);
  key.position.set(-2.6, 5.6, 5.4);
  key.target.position.set(0.3, 0.6, 0);
  key.castShadow = true;
  key.shadow.mapSize.set(1024, 1024);
  key.shadow.bias = -0.002;
  return { all: [ambient, key, key.target], ambient, key };
};
