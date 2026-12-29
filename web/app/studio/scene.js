import * as THREE from "three";
import { conti, doodle, frame, making, paper, posted } from "./art";
import {
  arrow,
  barrel,
  binder,
  check,
  crate,
  cross,
  filmCell,
  glass,
  handset,
  leafShape,
  lights,
  pencil,
  puppet,
  room,
  seal,
  shades,
  table,
} from "./world";

const { clamp, lerp } = THREE.MathUtils;
const ramp = (x, a, b) => {
  const t = clamp((x - a) / (b - a), 0, 1);
  return t * t * (3 - 2 * t);
};

const CAST = [
  {
    id: "doldori",
    name: "돌돌이",
    color: "#d9603b",
    soft: "#fdebe2",
    says: ["이거 없으면 어떻게 되는데?", "그니깐, 이 말이제?", "", "오, 진짜 올라갔네!"],
  },
  {
    id: "ieum",
    name: "이음",
    color: "#1f8a78",
    soft: "#e2f5f0",
    says: ["저도 이거 헷갈렸어요", "제가 이해한 대로 말해 볼게요", "", ""],
  },
  {
    id: "suseong",
    name: "수성",
    color: "#2f55b8",
    soft: "#e6ecfd",
    says: ["저라면 안 지워요", "조건 하나만 바꿔 보죠", "", "승인됐으니까요"],
  },
];
const X = 1.3,
  LONG = 1.3; // 캐릭터 사이 거리, 장면 하나의 스크롤 길이(화면 높이의 배수)

/**
 * 메인 화면의 3D를 켠다. 글과 버튼은 home.tsx가 그리고 여기서는 자리만 옮긴다.
 * 3D를 쓸 수 없으면 null을 돌려준다.
 * @param {HTMLElement} host
 * @param {{ signal: AbortSignal, onOpen: (tab: "uploads" | "selections" | "progress" | "reviews") => void }} options
 * @returns {Promise<{ dive: (on: boolean) => void, rect: () => ({ left: number, right: number, top: number, bottom: number } | null) } | null>}
 */
export const start = async (host, { signal, onOpen }) => {
  const $ = (q) => host.querySelector(q),
    $$ = (q) => [...host.querySelectorAll(q)];
  const calm = matchMedia("(prefers-reduced-motion: reduce)").matches;
  const role = () => host.dataset.role; // 로그인하지 않았으면 없다
  let focusRect = () => null,
    wake = () => {},
    dive = 0;
  const canvas = $("canvas");
  let gl;
  try {
    gl = new THREE.WebGLRenderer({ canvas, antialias: true, powerPreference: "high-performance" });
  } catch {
    host.dataset.view = "flat";
    return null;
  }
  signal.addEventListener("abort", () => gl.dispose());
  const rest = () => new Promise((done) => setTimeout(done)); // 무거운 준비 사이에 화면이 멈추지 않게 쉰다
  await Promise.all(
    [300, 500, 600, 700].map((w) => document.fonts.load(`${w} 40px Pretendard`, "가A1")),
  );
  if (signal.aborted) return null;
  gl.toneMapping = THREE.ACESFilmicToneMapping;
  gl.shadowMap.enabled = true;
  gl.shadowMap.type = THREE.PCFShadowMap;
  gl.shadowMap.autoUpdate = false;
  const scene = new THREE.Scene(),
    camera = new THREE.PerspectiveCamera(32, 1, 0.1, 60);
  const sky = lights();
  scene.add(...sky.all);
  scene.background = new THREE.Color("#a9bcd9");

  // 손과, 글씨를 쓸 때 앞으로 뻗는 팔의 각도
  const HAND = {
    doldori: ["hand1", [0.56, 0.65, 0.19], { arm1: [0.5, -0.5, -0.25], hand1: [0.9, -0.5, -0.9] }],
    ieum: ["arm1", [0.46, 0.27, 0.12], { arm1: [-0.9, -0.5, 0.1] }],
    suseong: ["hand1", [0.4, 0.34, 0.17], { arm1: [-0.35, -0.35, 0.1], hand1: [-0.75, 0, 0.5] }],
  };
  const cast = [];
  for (const [n, one] of CAST.entries()) {
    const actor = puppet(one.id),
      [part, at, arms] = HAND[one.id];
    scene.add(actor.group);
    const tool = pencil(one.color);
    scene.add(tool);
    cast.push({ ...one, ...actor, look: [0, 0.3], jump: 0, hand: actor.pin(part, at), arms, tool });
    await rest();
    if (signal.aborted) return null;
  }
  scene.add(table(), room());
  await rest();

  const flat = (map, w, h, extra) =>
    new THREE.Mesh(
      new THREE.PlaneGeometry(w, h),
      new THREE.MeshBasicMaterial({ map, toneMapped: false, ...extra }),
    );
  const [PW, PH] = [0.72, 0.956]; // 종이와 콘티의 크기
  /* 콘티 사진: 같은 캐릭터와 펠트 소품을 세워 놓고 찍는다 */
  const stage = new THREE.Scene(),
    film0 = new THREE.PerspectiveCamera(30, 1, 0.1, 20);
  const lamp = new THREE.DirectionalLight("#ffe6c8", 2.6);
  lamp.position.set(-2, 4, 5);
  stage.add(new THREE.AmbientLight("#eef2ff", 2), lamp);
  const shoot = (w, h, color, [x, y, far], who, wow, ...props) => {
    gl.setPixelRatio(1);
    gl.setSize(w, h, false);
    film0.aspect = w / h;
    film0.position.set(x, y, far);
    film0.updateProjectionMatrix();
    stage.background = new THREE.Color(color);
    if (who) {
      who.group.position.set(0, 0, 0);
      who.move({ time: 1, talking: true, speech: 1, wow });
      props.push(who.group);
    }
    stage.add(...props);
    gl.render(stage, film0);
    const shot = Object.assign(document.createElement("canvas"), { width: w, height: h });
    shot.getContext("2d").drawImage(canvas, 0, 0);
    stage.remove(...props);
    if (who) scene.add(who.group);
    return shot;
  };
  const [dol, ium, sus] = cast,
    big = [720, 520],
    tall = [600, 440]; // 비교 화면은 넓게, 종이 콘티는 가운데만 쓴다
  const shots = [
    [
      shoot(...big, "#ff9f7d", [-0.22, 1.0, 2.75], dol, 1),
      shoot(...tall, "#ffe1a8", [0, 0, 2.3], null, 0, crate([0, 0, 0]), cross([0, 0, 0.35])),
      shoot(...tall, "#ffb59a", [0, 0.72, 3.9], dol, 0.4, barrel([0, 0.3, 0.75])),
    ],
    [
      shoot(...big, "#6fcdb9", [-0.22, 0.98, 2.45], ium, 0),
      shoot(...tall, "#ffe9b0", [0, 0, 3], null, 0, crate([0, 0.42, 0]), arrow([0, -0.32, 0])),
      shoot(...tall, "#8fd6c6", [0, 0.72, 3.9], ium, 0.9, barrel([0, 0.3, 0.75])),
    ],
    [
      shoot(...big, "#8fabf5", [-0.22, 1.02, 2.45], sus, 0),
      shoot(...tall, "#ffd0c8", [0, 0, 2.9], null, 0, crate([0, -0.2, 0]), cross([0, 0.42, 0])),
      shoot(...tall, "#c6ecd2", [0, 0, 2.9], null, 0, barrel([0, -0.24, 0]), check([0, 0.42, 0])),
    ],
  ];
  const slim = (shot) => {
    const one = Object.assign(document.createElement("canvas"), { width: 348, height: 440 });
    one.getContext("2d").drawImage(shot, -126, 0);
    return one;
  };
  const reelMaps = [
    shots[1][0],
    ...shots[1].slice(1).map(slim),
    shoot(480, 270, "#ffe1a8", [0, 0.95, 2.6], ium, 1),
  ].map(frame);
  await rest();
  const leafForm = leafShape(PW, PH),
    blank = paper();
  const matte = (map) => new THREE.MeshLambertMaterial({ map, alphaTest: 0.5 });
  const cards = cast.map((one, n) => {
    const group = new THREE.Group();
    const front = new THREE.Mesh(leafForm, matte(blank)),
      under = new THREE.Mesh(leafForm, front.material.clone()),
      rear = new THREE.Mesh(
        leafForm,
        new THREE.MeshBasicMaterial({
          map: conti(one, shots[n]),
          alphaTest: 0.5,
          toneMapped: false,
        }),
      );
    // 그은 데까지만 낙서를 보여 준다
    const pen = { value: 0 },
      trail = doodle(one.id);
    front.material.onBeforeCompile = (shader) => {
      Object.assign(shader.uniforms, {
        pen,
        trail: { value: trail.map },
        lead: { value: new THREE.Color(one.color).multiplyScalar(0.8) },
      });
      shader.fragmentShader =
        "uniform float pen; uniform sampler2D trail; uniform vec3 lead;\n" +
        shader.fragmentShader.replace(
          "#include <map_fragment>",
          `#include <map_fragment>
        vec2 ink = texture2D(trail, vMapUv).rg;
        diffuseColor.rgb = mix(diffuseColor.rgb, lead, ink.g * step(ink.r, pen) * 0.92);`,
        );
    };
    front.receiveShadow = under.receiveShadow = true;
    front.position.z = 0.034;
    under.position.z = 0.027;
    under.rotation.z = -0.022;
    under.material.color.set("#e9dcc4");
    rear.position.z = -0.03;
    rear.rotation.y = Math.PI;
    group.add(front, under, rear, binder(PW, PH, one.color));
    scene.add(group);
    return { group, pen, trail };
  });
  const chosen = seal();
  scene.add(chosen);

  // 휴대폰. 화면 안에서 이음이 말한다
  const phone = new THREE.Group();
  const [SW, SH] = [0.86, (0.86 * 16) / 9];
  const shellMesh = handset(SW, SH, "#20232f", "#fff3d6");
  const film = new THREE.WebGLRenderTarget(720, 1280, { samples: 4, type: THREE.HalfFloatType });
  const set = new THREE.Scene();
  set.background = new THREE.Color("#a9c6ea");
  const star = puppet("ieum");
  const sun = new THREE.DirectionalLight("#ffe6c8", 2.4);
  sun.position.set(-2, 4, 5);
  set.add(star.group, new THREE.AmbientLight("#fff6e6", 2.9), sun);
  const lens = new THREE.PerspectiveCamera(30, 9 / 16, 0.1, 20);
  const pane = glass(SW, SH, 0.085);
  const screen = flat(film.texture, SW, SH);
  screen.material.toneMapped = true;
  const wait = flat(making(), SW, SH, { transparent: true }),
    post = flat(posted(), SW, SH, { transparent: true });
  const bar = new THREE.Mesh(
    new THREE.PlaneGeometry(1, 0.031).translate(0.5, 0, 0),
    new THREE.MeshBasicMaterial({ color: "#5bb4ff", toneMapped: false }),
  );
  bar.position.set(-SW / 2 + (SW * 100) / 720, SH / 2 - (SH * 1083) / 1280, 0.008);
  wait.position.z = post.position.z = 0.005;
  for (const one of [screen, wait, post]) one.geometry = pane;
  phone.add(shellMesh, screen, wait, post, bar);
  const cool = shades(),
    nose = star.pin("head", [0, 1.0, 0.52]);
  nose.add(cool);
  const POP = ["#ffd23f", "#ff9ec4", "#7fd4f5", "#a8e27a"].map((c) => new THREE.Color(c)),
    day = new THREE.Color("#a9d4f5");
  scene.add(phone);

  // 휴대폰으로 빨려 드는 필름
  const cell0 = filmCell();
  const strip = Array.from({ length: 16 }, (_, n) => {
    const one = cell0.clone(),
      shot = flat(reelMaps[n % 4], 0.54, 0.3375, { alphaTest: 0.5 });
    shot.position.z = 0.034;
    one.add(shot);
    scene.add(one);
    return one;
  });
  // 종이가 뒤집힐 때 터지는 색종이와, 올라간 뒤 떠오르는 하트
  const bits = new THREE.InstancedMesh(
    new THREE.BoxGeometry(0.07, 0.045, 0.012),
    new THREE.MeshLambertMaterial(),
    150,
  );
  const heart = new THREE.Shape();
  heart
    .moveTo(0, -0.1)
    .bezierCurveTo(-0.18, 0.02, -0.09, 0.14, 0, 0.04)
    .bezierCurveTo(0.09, 0.14, 0.18, 0.02, 0, -0.1);
  const hearts = new THREE.InstancedMesh(
    new THREE.ExtrudeGeometry(heart, { depth: 0.03, bevelSize: 0.012, bevelThickness: 0.012 }),
    new THREE.MeshStandardMaterial({ color: "#f0365a", roughness: 0.5 }),
    34,
  );
  bits.frustumCulled = hearts.frustumCulled = false;
  const luck = Array.from({ length: 150 }, (_, n) =>
    [1, 2, 3, 4, 5].map((k) => {
      const v = Math.sin(n * 127.1 + k * 311.7) * 43758.5453;
      return v - Math.floor(v);
    }),
  );
  luck.forEach((r, n) =>
    bits.setColorAt(
      n,
      new THREE.Color(["#ff7a50", "#ffd23f", "#2ebfa5", "#4d7cf0", "#ff8fb0"][n % 5]),
    ),
  );
  scene.add(bits, hearts);

  /* 크기: 어떤 창이든 화면 전체가 장면이다 */
  let ratio = Math.min(1.5, Math.max(1, devicePixelRatio)),
    fit = 0.29,
    under = 0.25,
    sink = 0.07;
  const size = () => {
    const [w, h] = [innerWidth, innerHeight];
    gl.setPixelRatio(ratio);
    gl.setSize(w, h, false);
    // 제목이 끝나는 높이. 장면은 그만큼 아래로 내려간다
    under = $(".pages").getBoundingClientRect().bottom / h + 0.012;
    sink = 0.07 + Math.max(0, under - 0.25);
    $("#round feGaussianBlur").setAttribute(
      "stdDeviation",
      parseFloat(getComputedStyle($("h1")).fontSize) * 0.0225,
    ); // 글자 크기에 맞춰 깎는다
    camera.aspect = w / h;
    fit = Math.max(0.355, (0.287 * 0.76) / (0.96 - under), 0.41 / camera.aspect);
  };
  size();
  addEventListener(
    "resize",
    () => {
      size();
      wake();
    },
    { signal },
  );

  /* 보는 사람 */
  const mouse = new THREE.Vector2(),
    ease = new THREE.Vector2(),
    ray = new THREE.Raycaster();
  let hover = -1,
    free = false,
    held = null,
    grab = 1; // free: 마우스가 버튼이 아닌 장면 위에 있다. held: 가리킨 물건. grab: 눌러서 화면이 된 종이
  const alarmOf = (c) => $(`.alarm.${c.id}`); // 알림은 할 일이 있을 때만 있다
  const spot = new THREE.Ray(),
    flip = new THREE.Matrix4();
  /** 납작한 물건을 가리키는지 본다. 털까지 재면 느려서 네모로 잰다. */
  const over = (thing, w, h) => {
    thing.updateWorldMatrix(true, false);
    spot.copy(ray.ray).applyMatrix4(flip.copy(thing.matrixWorld).invert());
    const t = -spot.origin.z / spot.direction.z;
    return (
      t > 0 &&
      Math.abs(spot.origin.x + t * spot.direction.x) < w / 2 + 0.05 &&
      Math.abs(spot.origin.y + t * spot.direction.y) < h / 2 + 0.05
    );
  };
  /** 로그인한 뒤에만 물건을 누를 수 있다. 장면마다 앞에 놓인 물건이 다르다. */
  const reach = () => {
    if (!role() || !free || dive || arrive < 1 || host.dataset.view !== "3d") return null;
    ray.setFromCamera(mouse, camera);
    if (s > 1.95)
      return phone.visible && over(phone, SW, SH)
        ? { tab: "reviews", says: "영상 확인", thing: phone, n: 1 }
        : null;
    const paper =
      s < 0.12
        ? ["uploads", "TIL 올리기"]
        : s > 0.9 && s < 1.32
          ? role() === "ADMIN"
            ? ["selections", "콘티 비교"]
            : ["progress", "진행 상황"]
          : null;
    const n = paper ? cards.findIndex(({ group }) => over(group, PW, PH)) : -1;
    return n < 0 ? null : { tab: paper[0], says: paper[1], thing: cards[n].group, n };
  };
  const head = (c) => new THREE.Vector3(0, 1.0, 0).applyMatrix4(c.group.matrixWorld);
  const aim = (e) => {
    free = !e.target.closest?.("button,a,.status");
    mouse.set((e.clientX / innerWidth) * 2 - 1, 1 - (e.clientY / innerHeight) * 2);
    ray.setFromCamera(mouse, camera);
    hover = free
      ? cast.findIndex((c) => c.group.visible && ray.ray.distanceToPoint(head(c)) < 0.5)
      : -1;
  };
  addEventListener("pointermove", aim, { signal });
  addEventListener(
    "click",
    (e) => {
      if (dive) return;
      aim(e);
      held = reach();
      grab = held?.n ?? 1;
      if (held) onOpen(held.tab);
    },
    { capture: true, signal },
  );
  const hoverTop = (n) => (n ? 0.62 : 0.86); // 돌돌이는 머리에 바나나가 있다
  const bubble = $(".bubble"),
    pages = $$(".page");
  const glyphs = pages.map((page) => [...page.querySelectorAll("i")]); // 제목은 글자마다 따로 튀어 오른다

  /* 스크롤 */
  const goal = () => clamp(scrollY / (innerHeight * LONG), 0, 3);
  let s = goal(),
    time = 0,
    zoom = 0,
    rush = 0,
    arrive = calm || s > 0.05 ? 1 : 0;
  // 장면마다 카메라: 도는 각도, 높이, 거리, 볼 높이, 기울기
  const EYE = [
    [0, 0, 2.45, 6.3, 1.08, 0],
    [0.5, 0.6, 0.8, 5.6, 1.5, -0.1],
    [1, -0.08, 1.4, 6.3, 1.35, 0],
    [1.45, -0.55, 1.05, 5.4, 1.3, 0.1],
    [2, 0.12, 1.75, 7.0, 1.5, 0],
    [2.5, 0.55, 2.2, 7.2, 1.4, -0.09],
    [3, 0, 1.6, 6.9, 1.55, 0],
  ];
  const v = new THREE.Vector3(),
    w = new THREE.Vector3(),
    m = new THREE.Matrix4(),
    q = new THREE.Quaternion(),
    e = new THREE.Euler(),
    one = new THREE.Vector3();
  const eye = (k) => {
    const n = Math.min(
      EYE.length - 2,
      EYE.findIndex((x, i) => s <= (EYE[i + 1]?.[0] ?? 9)),
    );
    return lerp(EYE[n][k], EYE[n + 1][k], ramp(s, EYE[n][0], EYE[n + 1][0]));
  };
  const back = (x) => 1 + 2.7 * (x - 1) ** 3 + 1.7 * (x - 1) ** 2; // 살짝 지나쳤다 돌아온다
  const pop = (a, b) => {
    const t = clamp((s - a) / (b - a), 0, 1);
    return t && back(t);
  };
  const plain = new THREE.Color("#a9bcd9"),
    night = new THREE.Color("#8f9fc4");

  const pose = (dt) => {
    const slow = innerWidth / innerHeight < 1 ? 1 : 0; // 세로로 긴 창
    /* 카메라. 처음에는 돌돌이의 연필 끝에서 시작해 셋을 훑고 물러난다 */
    const come = ramp(arrive, 0.55, 1),
      sweep = ramp(arrive, 0, 0.72);
    const turn = eye(1) + 0.07 * ease.x + clamp(rush, -1, 1) * 0.12,
      far = eye(3) - 1.2 * zoom;
    camera.fov =
      2 * THREE.MathUtils.radToDeg(Math.atan(fit * (1 + 0.16 * Math.min(1, Math.abs(rush)))));
    v.set(far * Math.sin(turn), eye(2) - 0.18 * ease.y, far * Math.cos(turn));
    w.set(0, eye(4), 2 * ramp(s, 1.25, 1.55) * (1 - ramp(s, 2.6, 2.95))); // 뽑힌 콘티를 따라간다
    if (come < 1) {
      const x = lerp(-X - 0.1, X, sweep);
      v.lerp(one.set(x + 0.55, 1.75 + 0.25 * Math.sin(Math.PI * sweep), 2.65), 1 - come);
      w.lerp(one.set(x, 0.62, 0.7), 1 - come);
    }
    camera.position.copy(v);
    camera.up.set(Math.sin(eye(5) + 0.25 * (1 - come)), Math.cos(eye(5)), 0);
    camera.lookAt(w);
    // 제목 자리만큼 장면을 아래로 민다
    camera.setViewOffset(
      innerWidth,
      innerHeight,
      0,
      -innerHeight * sink * come,
      innerWidth,
      innerHeight,
    );
    camera.updateMatrixWorld();

    /* 빛: 하나를 고르는 동안 방이 살짝 가라앉는다 */
    const dark = ramp(s, 1.3, 1.7) * (1 - ramp(s, 2.35, 2.75));
    sky.ambient.intensity = lerp(1.75, 1.6, dark);
    sky.key.intensity = lerp(190, 150, dark);
    scene.background.copy(plain).lerp(night, dark);

    /* 종이 → 콘티 */
    const pick = pop(1.32, 1.62),
      swap = ramp(s, 1.68, 1.92),
      kick = ramp(s, 1.36, 1.72);
    const pen = [0, 1, 2].map((n) =>
      Math.max((time * (0.125 + 0.012 * n) + n * 0.16) % 1.3, ramp(s, 0, 0.2) * 1.01),
    );
    cards.forEach(({ group, pen: ink }, n) => {
      const win = n === 1,
        side = n - 1,
        late = n * 0.05;
      const up = ramp(s, 0.16 + late, 0.55 + late),
        land = pop(0.5 + late, 0.92 + late),
        arc = Math.sin(Math.PI * ramp(s, 0.16 + late, 0.92 + late));
      ink.value = pen[n];
      group.scale.setScalar(lerp(0.84, 1.08, land) * (win ? 1 + 0.12 * pick : 1));
      group.position.set(
        side * lerp(X, X * 1.02, up) + 0.3 * arc * Math.sin(n * 2.1 + s * 5),
        lerp(0.66, 0.89, land) + 0.85 * arc,
        lerp(1.0, 1.55, land) + 0.6 * arc,
      );
      group.rotation.set(
        lerp(-1.12, -0.05, up) + 0.5 * arc,
        Math.PI * 5 * ramp(s, 0.18 + late, 0.9 + late),
        0.35 * arc * (n - 0.8) + 0.02 * Math.sin(time * 1.6 + n) * land,
      );
      if (win) {
        group.position.y += 0.42 * pick;
        group.position.z += 0.85 * pick;
        group.rotation.y += 2 * Math.PI * ramp(s, 1.32, 1.62) + Math.PI * swap;
      } else {
        group.position.x += side * 4.6 * kick;
        group.position.y += 1.5 * Math.sin(Math.PI * kick);
        group.rotation.z -= side * 5 * kick;
        group.rotation.x += 2 * kick;
      }
      group.visible = win ? swap < 0.5 : kick < 0.99;
    });
    // 가리킨 물건은 살짝 떠오른다
    held = reach();
    host.style.cursor = held ? "pointer" : "";
    cards.forEach((one, n) => {
      one.lift = lerp(
        one.lift ?? 0,
        held?.thing === one.group ? 1 : 0,
        dt ? 1 - Math.exp(-dt * 12) : 1,
      );
      one.group.position.y += 0.07 * one.lift;
      one.group.scale.multiplyScalar(1 + 0.06 * one.lift);
    });
    if (held) hover = -1;
    const badge = pop(1.5, 1.6) * (1 - ramp(s, 1.68, 1.74));
    chosen.visible = badge > 0.01;
    chosen.position.copy(cards[1].group.position).add(one.set(0.36, 0.5, 0.16));
    chosen.quaternion.copy(camera.quaternion);
    chosen.rotateZ(-0.15 + 2.5 * (1 - badge));
    chosen.scale.setScalar(Math.max(0.01, badge * 1.15));

    /* 휴대폰: 돌며 나타나 영상을 만들고, 두 바퀴 돌아 눈앞까지 온다 */
    const fly = ramp(s, 2.38, 2.88),
      t = Math.tan(THREE.MathUtils.degToRad(camera.fov / 2));
    phone.visible = swap >= 0.5;
    if (phone.visible) {
      phone.position.copy(cards[1].group.position);
      phone.position.y += 0.06 + 0.03 * Math.sin(time * 1.8);
      e.set(-0.03, Math.PI * (swap - 1) + 0.16 * Math.sin(time * 0.9) * (1 - fly), 0);
      q.setFromEuler(e);
      const tall = Math.min(0.76, 0.96 - under),
        d = Math.max(1.66 / (2 * tall * t), 1.0 / (2 * 0.82 * t * camera.aspect));
      // 제목을 뺀 아래쪽 가운데. 화면을 민 만큼 되돌린다
      const drop = (under + 0.96) / 2 - 0.5 - sink;
      one
        .set(0, -2 * d * t * drop, -d)
        .applyQuaternion(camera.quaternion)
        .add(camera.position);
      phone.position.lerp(one, fly);
      phone.position.y += 0.5 * Math.sin(Math.PI * fly);
      phone.quaternion
        .copy(q)
        .slerp(camera.quaternion, fly)
        .multiply(q.setFromAxisAngle(one.set(0, 1, 0), 4 * Math.PI * fly + 0.1 * ease.x * fly));
      phone.scale.setScalar(1.04 + 0.03 * Math.sin(Math.PI * clamp((s - 2.84) / 0.1, 0, 1)));
    }
    const cooked = ramp(s, 1.92, 2.32),
      live = ramp(s, 2.34, 2.5);
    wait.material.opacity = 1 - live;
    bar.visible = live < 0.5;
    bar.scale.x = Math.max(0.001, ((SW * 520) / 720) * cooked);
    post.material.opacity = live;

    /* 필름: 휴대폰을 감고 돌다가 안으로 빨려 든다 */
    const reel = ramp(s, 1.7, 1.95),
      suck = ramp(s, 2.12, 2.42);
    strip.forEach((cell, n) => {
      const a = (n / 16) * Math.PI * 2 + time * 0.9 + s * 5,
        gone = clamp(suck * 1.8 - (n / 16) * 0.8, 0, 1),
        r = lerp(4.5, 1.75, reel) * (1 - gone);
      cell.visible = reel > 0.01 && gone < 0.98;
      cell.position.set(
        phone.position.x + r * Math.sin(a),
        phone.position.y + (0.62 * Math.cos(a) + 0.12) * (gone - 1),
        phone.position.z - 0.1 + r * 0.8 * Math.cos(a),
      );
      cell.rotation.set(
        0,
        Math.cos(a) < 0 ? a + Math.PI : a,
        0.3 * Math.sin(a) * Math.sign(Math.cos(a)),
      );
      cell.scale.setScalar((1 - 0.8 * gone) * reel);
    });

    /* 색종이와 하트 */
    const burst = clamp((s - 0.3) / 0.85, 0, 1),
      cheer = clamp((s - 2.8) / 0.2, 0, 1);
    bits.visible = burst > 0 && burst < 1;
    if (bits.visible) {
      luck.forEach((r, n) => {
        const a = r[0] * 6.28,
          p = burst,
          out = (0.5 + 2.6 * r[1]) * (1 - (1 - p) ** 2);
        v.set(
          ((n % 3) - 1) * X + Math.cos(a) * out,
          0.7 + (1.6 + 3.4 * r[2]) * p * 1.6 - 5.2 * p * p,
          1 + Math.sin(a) * out * 0.9,
        );
        m.compose(
          v,
          q.setFromEuler(e.set(r[3] * 6 + p * 14, r[4] * 6 + p * 11, p * 9)),
          one.setScalar(1.5 * Math.sin(Math.PI * Math.min(1, p * 1.05))),
        );
        bits.setMatrixAt(n, m);
      });
      bits.instanceMatrix.needsUpdate = true;
    }
    hearts.visible = cheer > 0;
    if (cheer) {
      for (let n = 0; n < 34; n++) {
        const r = luck[n],
          p = (r[0] + time * (0.16 + 0.12 * r[1])) % 1,
          a = r[2] * 2 - 1,
          d = 4.4;
        one
          .set(
            (a + Math.sign(a) * 0.35) * d * t * camera.aspect * 0.8,
            (p * 2.3 - 1.25) * d * t,
            -d - r[3],
          )
          .applyQuaternion(camera.quaternion)
          .add(camera.position);
        m.compose(
          v.copy(one),
          q
            .copy(camera.quaternion)
            .multiply(
              new THREE.Quaternion().setFromEuler(
                e.set(0, Math.sin(time * 2 + n) * 0.7, Math.sin(time * 3 + n) * 0.3),
              ),
            ),
          one.setScalar(cheer * (0.55 + 0.6 * r[4]) * Math.sin(Math.PI * p)),
        );
        hearts.setMatrixAt(n, m);
      }
      hearts.instanceMatrix.needsUpdate = true;
    }

    /* 캐릭터 */
    const writing = 1 - ramp(s, 0.12, 0.3),
      near = Math.round(s);
    cast.forEach((c, n) => {
      const win = n === 1,
        side = n - 1,
        g = c.group;
      const out = win ? 0 : kick * (1 - ramp(s, 2.45, 2.8)),
        hop = Math.sin(Math.PI * ramp(s, 0.24 + n * 0.05, 0.75 + n * 0.05)),
        again = Math.sin(Math.PI * ramp(s, 2.45, 2.85));
      const dive_ = win ? ramp(s, 1.56, 1.86) : 0,
        party = ramp(s, 2.75, 2.9);
      g.position.set(
        side * (X + 0.25 * party * (1 - slow)) + side * 4.4 * out,
        lerp(0.26, 0.84, ramp(s, 0.3, 0.8)) +
          0.95 * hop +
          (win ? 0 : 1.3 * Math.sin(Math.PI * out) + 0.5 * again),
        0,
      );
      if (win) {
        g.position.y += 1.5 * Math.sin(Math.PI * dive_) + 0.5 * dive_;
        g.position.z = 2.0 * dive_;
      }
      g.scale.setScalar(1 - 0.9 * dive_);
      g.visible = dive_ < 0.97 && out < 0.98;
      const beat = Math.abs(Math.sin(time * 5.2 + n * 1.1));
      g.position.y += party * 0.22 * beat;
      g.rotation.set(
        0.1 * writing,
        0,
        side * -0.9 * Math.sin(Math.PI * out) -
          0.13 * clamp(rush, -1.2, 1.2) * (n % 2 ? -1 : 1) +
          0.05 * party * Math.sin(time * 5.2 + n),
      );
      c.jump = lerp(c.jump, hover === n ? 1 : 0, 1 - Math.exp(-dt * 8));
      const tip = cards[n].trail.at(pen[n]),
        x = tip.x;
      const calls = !!alarmOf(c);
      const peek = Math.max(0, Math.sin(time * 0.7 + n * 2.1) - (calls ? 0 : 0.86)) * 7 * writing; // 가끔 고개를 들어 본다. 할 일이 있으면 더 자주 본다
      const want =
        hover === n
          ? [0.4 * mouse.x - side * 0.25, -0.15 * mouse.y]
          : [
              writing * (0.16 * (x - 0.5)) + (1 - writing) * (0.22 * ease.x - side * 0.2),
              lerp(0.02 - 0.1 * ease.y, 0.2, writing) - 0.3 * Math.min(1, peek),
            ];
      c.look = c.look.map((a, k) =>
        lerp(a, clamp(want[k], -0.42, 0.42), dt ? 1 - Math.exp(-dt * 8) : 1),
      );
      const wow = Math.min(
        1,
        Math.max(
          hop,
          again,
          party * (0.45 + 0.55 * beat),
          0.6 * Math.sin(Math.PI * c.jump),
          win ? Math.sin(Math.PI * ramp(s, 1.4, 1.7)) : 0,
        ),
      );
      const scribble = 0.07 * Math.sin(time * 19 + n) * writing,
        arms = {};
      for (const part in c.arms)
        arms[part] = c.arms[part].map(
          (a, k) => (a + (k === 2 ? scribble + 0.14 * (x - 0.5) : 0)) * writing,
        );
      c.move(
        {
          time: time + n * 1.7,
          talking: hover === n || party > 0.5,
          speech: hover === n ? 1 : 0.7 * (1 - writing) * (1 - out),
          wow,
        },
        c.look,
        arms,
      );
      g.updateMatrixWorld();
      // 연필 끝은 지금 쓰는 자리, 몸통은 손을 지난다
      c.tool.visible = writing > 0.02;
      if (c.tool.visible) {
        const busy = pen[n] < 1;
        v.set((tip.x - 0.5) * PW, (0.5 - tip.y) * PH, 0.04 + (busy ? 0.05 * tip.up : 0.1));
        cards[n].group.updateMatrixWorld();
        v.applyMatrix4(cards[n].group.matrixWorld);
        // 손이 연필 가운데를 쥐게 팔을 뻗고, 연필은 그 손을 지나게 눕힌다
        w.copy(v).add(n === 1 ? one.set(0.17, 0.27, 0.02) : one.set(0.12, 0.2, -0.06));
        c.reach("arm1", c.hand, w, writing, [1.6, 2.1, 1.3][n]);
        c.hand.getWorldPosition(w);
        one.copy(w).sub(v);
        one.y = Math.max(one.y, 0.12);
        one.normalize();
        c.tool.position.copy(v).addScaledVector(one, 0.3 * (1 - writing));
        c.tool.quaternion.setFromUnitVectors(w.set(0, 1, 0), one);
        c.tool.scale.setScalar(0.8 * writing);
      }
    });
    zoom = lerp(zoom, dive, dt ? 1 - Math.exp(-dt * 6) : 1);

    /* 글: 한 줄. 글자가 차례로 튀어 오르고 위로 흩어진다 */
    pages.forEach((page, k) => {
      const away = s - k,
        seen = Math.abs(away) < 0.5 && come > 0.2;
      page.style.visibility = seen ? "" : "hidden";
      if (!seen) return;
      const all = glyphs[k];
      all.forEach((g, n) => {
        const lag = (n / all.length) * 0.12,
          inn = k
            ? clamp((away + 0.38 - lag) / 0.2, 0, 1)
            : clamp((arrive - 0.62 - lag * 1.6) / 0.16, 0, 1),
          out = k < 3 ? clamp((away - 0.12 - lag) / 0.16, 0, 1) : 0;
        g.style.opacity = Math.min(1, inn * 1.6) * (1 - out);
        g.style.transform = `translateY(${(1 - (inn && back(inn))) * 1.1 - out * 0.9}em) rotate(${(1 - inn) * 14 - out * 12}deg)`;
      });
    });
    $$(".dots a").forEach((dot, n) =>
      dot.setAttribute("aria-current", n === near ? "step" : "false"),
    );
    // 알림은 노트 장면에서만 머리 위에 띄운다
    const perch = (el, top) => {
      const half = el.offsetWidth / 2 + 16;
      el.style.left = `${clamp(((v.x + 1) / 2) * innerWidth, half, innerWidth - half)}px`;
      el.style.top = `${Math.max(top + el.offsetHeight + 4, ((1 - v.y) / 2) * innerHeight)}px`;
    };
    cast.forEach((c, n) => {
      const el = alarmOf(c);
      if (!el) return;
      const on = !dive && s < 0.12 && come > 0.98;
      el.toggleAttribute("data-on", on);
      if (on) {
        v.copy(head(cast[n]))
          .add(one.set(0, hoverTop(n), 0))
          .project(camera);
        perch(el, under * innerHeight);
      }
    });
    const called = hover >= 0 && alarmOf(cast[hover])?.offsetWidth;
    const says = held
      ? held.says
      : hover >= 0 && !called && !dive && Math.abs(s - near) < 0.25 && cast[hover].group.visible
        ? cast[hover].says[near]
        : "";
    bubble.classList.toggle("on", !!says);
    if (says) {
      bubble.textContent = says;
      bubble.classList.toggle("tag", !!held);
      if (held)
        v.set(0, held.thing === phone ? -0.28 : 0, 0)
          .applyMatrix4(held.thing.matrixWorld)
          .project(camera);
      else
        v.copy(head(cast[hover]))
          .add(one.set(0, hoverTop(hover), 0))
          .project(camera);
      perch(bubble, held ? 0 : under * innerHeight);
    }
  };
  focusRect = () => {
    const box = new THREE.Box3().setFromObject(phone.visible ? shellMesh : cards[grab].group),
      r = new THREE.Box2();
    for (const x of [box.min.x, box.max.x])
      for (const y of [box.min.y, box.max.y])
        for (const z of [box.min.z, box.max.z]) {
          v.set(x, y, z).project(camera);
          r.expandByPoint(
            new THREE.Vector2(((v.x + 1) / 2) * innerWidth, ((1 - v.y) / 2) * innerHeight),
          );
        }
    return {
      left: Math.max(0, r.min.x),
      right: Math.min(innerWidth, r.max.x),
      top: Math.max(0, r.min.y),
      bottom: Math.min(innerHeight, r.max.y),
    };
  };
  let count = 0;
  const draw = (dt) => {
    pose(dt);
    if (phone.visible) {
      const live = s > 2.36,
        cut = Math.floor(time / 1.7) % 3;
      if (live) {
        // 영상도 가만있지 않는다. 얼굴 가까이와 전체를 번갈아 본다
        lens.position.set([0, -0.5, 0.6][cut], 1.05, [4.5, 3.7, 3.9][cut]);
        lens.lookAt(0, 1.12, 0);
        star.group.position.set(0, 0, 0);
        star.group.rotation.set(0, 0, 0);
        star.group.scale.set(1, 1, 1);
        star.move({ time, talking: true, speech: 1, wow: Math.max(0, Math.sin(time * 1.85)) ** 6 });
        set.background.copy(day);
      } else {
        // 만드는 중에는 배경이 박자마다 바뀌고, 이음은 진지한 얼굴로 막춤을 추다 카메라에 얼굴을 들이민다
        const beat = time / 0.42,
          step = Math.floor(beat),
          hit = Math.abs(Math.sin(Math.PI * beat)),
          stare = step % 8 > 5,
          side = step % 2 ? 1 : -1;
        set.background.copy(POP[(step >> 1) % 4]);
        lens.position.set(0, 0.9, stare ? 2.9 : 6.2);
        lens.lookAt(0, 0.72, 0);
        star.group.position.set(stare ? 0 : 0.12 * side * hit, stare ? 0 : 0.24 * hit, 0);
        star.group.rotation.set(
          0,
          stare ? 0 : 0.35 * side * hit,
          stare ? 0.12 * side : 0.3 * side * hit,
        );
        star.group.scale.set(1.12 - 0.18 * hit, 0.84 + 0.26 * hit, 1);
        star.move({
          time: time * 1.6,
          talking: !stare,
          speech: stare ? 0 : 1,
          wow: stare ? 0 : hit,
        });
      }
      const wear = ramp(s, 1.9, 2.02); // 선글라스가 위에서 내려와 척 얹힌다
      cool.visible = !live && wear > 0.01;
      cool.position.y = 0.9 * (1 - wear);
      gl.setRenderTarget(film);
      gl.render(set, lens);
      gl.setRenderTarget(null);
    }
    gl.shadowMap.needsUpdate = !dt || ++count % 2 === 0; // 그림자는 두 장에 한 번
    gl.render(scene, camera);
  };

  /* 속도에 맞춰 선명도를 고른다 */
  const px = new Uint8Array(4),
    raw = gl.getContext();
  const measure = (much) => {
    const all = [];
    for (let n = 0; n < much; n++) {
      const a = performance.now();
      draw(0.016);
      raw.readPixels(0, 0, 1, 1, raw.RGBA, raw.UNSIGNED_BYTE, px);
      all.push(performance.now() - a);
    }
    return all.sort((a, b) => a - b)[much >> 1];
  };
  const at = arrive;
  arrive = 1;
  draw(0);
  measure(1);
  for (const r of [1.5, 1.25, 1, 0.8]) {
    if (r > ratio) continue;
    ratio = r;
    size();
    if ((measure(6) + measure(6)) / 2 < 9) break;
  }
  arrive = at;

  let last = 0,
    busy = 0,
    lost = false,
    pace = [];
  const tick = (now) => {
    const dt = Math.min(0.05, Math.max(0, now - last) / 1000);
    // 쓰는 도중 느려지면 선명도를 한 단계씩 낮춘다. 창이 가려져 멈췄던 때는 세지 않는다
    if (now - last < 200) pace.push(now - last);
    else pace = [];
    if (pace.length === 45) {
      if (pace.sort((a, b) => a - b)[22] > 19 && ratio > 0.8) {
        ratio = Math.max(0.8, ratio - 0.2);
        size();
      }
      pace = [];
    }
    last = now;
    time += calm ? 0 : dt;
    arrive = scrollY > 40 ? Math.min(1, arrive + dt * 1.6) : Math.min(1, arrive + dt / 4.2);
    const to = goal();
    rush = lerp(rush, clamp((to - s) * 2.4, -1.4, 1.4), 1 - Math.exp(-dt * 10)) * (calm ? 0 : 1);
    s = calm ? Math.round(to) : lerp(s, to, 1 - Math.exp(-dt * 6.5));
    ease.lerp(mouse, 1 - Math.exp(-dt * 5));
    draw(dt);
    if (dive && zoom > 0.985) return void (busy = 0); // 업무 화면이 다 덮으면 그리지 않는다
    busy = requestAnimationFrame(tick);
  };
  wake = () => {
    if (!busy && !lost) {
      last = performance.now();
      busy = requestAnimationFrame(tick);
    }
  };
  signal.addEventListener("abort", () => {
    lost = true;
    cancelAnimationFrame(busy);
  });
  canvas.addEventListener("webglcontextlost", (ev) => {
    ev.preventDefault();
    lost = true;
    cancelAnimationFrame(busy);
    focusRect = () => null;
    host.dataset.view = "flat";
    host.style.cursor = "";
    $$(".alarm").forEach((el) => el.removeAttribute("style"));
    pages.forEach((p) => p.removeAttribute("style"));
    glyphs.flat().forEach((g) => g.removeAttribute("style"));
    bubble.classList.remove("on");
  });
  if (signal.aborted) return null;
  host.dataset.view = "3d";
  wake();
  return {
    dive: (on) => {
      dive = on ? 1 : 0;
      wake();
    },
    rect: () => focusRect(),
  };
};
