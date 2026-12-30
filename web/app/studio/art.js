import * as THREE from "three";
const INK = "#1c2540",
  FONT = "Pretendard, sans-serif";
const sheet = (w, h, draw) => {
  const canvas = Object.assign(document.createElement("canvas"), { width: w, height: h });
  const pen = canvas.getContext("2d");
  const text = (words, x, y, size, weight, color, align = "left", gap = "-0.03em") => {
    pen.font = `${size > 60 ? weight - 180 : weight} ${size}px ${FONT}`;
    pen.letterSpacing = gap;
    pen.fillStyle = color;
    pen.textAlign = align;
    // 모서리를 둥글게 한 번 더 두른다
    pen.strokeStyle = color;
    pen.lineWidth = size > 60 ? size * 0.045 : 0.5;
    pen.lineJoin = "round";
    words.split("\n").forEach((line, n) => {
      pen.fillText(line, x, y + n * size * 1.24);
      pen.strokeText(line, x, y + n * size * 1.24);
    });
  };
  const box = (x, y, w, h, r, color) => {
    pen.fillStyle = color;
    pen.beginPath();
    pen.roundRect(x, y, w, h, r);
    pen.fill();
  };
  draw(pen, text, box);
  const map = new THREE.CanvasTexture(canvas);
  map.colorSpace = THREE.SRGBColorSpace;
  map.anisotropy = 8;
  return map;
};

/* 공책: 글 대신 꼬불꼬불한 줄과 그림 하나. 연필이 지나는 길을 그대로 그린다 */
const [W, H] = [768, 1020];
const words = (y, ...spans) =>
  spans.map(([from, to]) => {
    const line = [];
    for (let x = from, k = 0; x <= to; x += 2.6, k++)
      line.push([
        x + 13 * Math.cos(k * 0.42),
        y - (17 + 9 * Math.sin(x * 0.031 + y)) * Math.sin(k * 0.42),
      ]);
    return line;
  });
const path = (...p) =>
  p.slice(1).flatMap(([x, y], n) => {
    // 손으로 그은 듯 살짝 흔들리는 선
    const [a, b] = p[n],
      long = Math.hypot(x - a, y - b),
      steps = Math.ceil(long / 9);
    return Array.from({ length: steps }, (_, k) => {
      const t = k / steps,
        sway = 5 * Math.sin(t * Math.PI * 2 + n * 2 + a);
      return [a + (x - a) * t + (sway * (y - b)) / long, b + (y - b) * t - (sway * (x - a)) / long];
    });
  });
const oval = (x, y, a, b, from = 0, to = 6.5) =>
  Array.from({ length: 44 }, (_, k) => {
    const t = from + ((to - from) * k) / 43;
    return [x + a * Math.cos(t), y + b * Math.sin(t)];
  });
const box = (x, y, s) => [
  path(
    [x - s, y - s],
    [x + s, y - s * 0.96],
    [x + s * 0.97, y + s],
    [x - s, y + s * 0.98],
    [x - s, y - s],
  ),
  path([x - s * 0.34, y - s * 0.6], [x - s * 0.32, y + s * 0.6]),
  path([x + s * 0.34, y - s * 0.6], [x + s * 0.33, y + s * 0.6]),
];
const drum = (x, y, s) => [
  oval(x, y - s * 0.75, s, s * 0.34),
  path([x - s, y - s * 0.7], [x - s, y + s * 0.7]),
  oval(x, y + s * 0.7, s, s * 0.34, Math.PI, 0),
  path([x + s, y + s * 0.7], [x + s, y - s * 0.7]),
];
const cross = (x, y, s) => [
  path([x - s, y - s], [x + s, y + s]),
  path([x + s, y - s], [x - s, y + s]),
];
const DOODLE = {
  doldori: [
    ...words(170, [90, 330], [400, 640]),
    ...words(290, [90, 470]),
    ...box(384, 690, 170),
    ...cross(384, 690, 235),
  ],
  ieum: [
    ...words(170, [90, 420], [490, 670]),
    ...words(290, [90, 300], [370, 600]),
    ...box(190, 680, 112),
    path([335, 680], [455, 676]),
    path([412, 630], [460, 677], [410, 724]),
    ...drum(588, 680, 104),
  ],
  suseong: [
    ...words(170, [90, 560]),
    ...words(290, [90, 280], [350, 660]),
    path([84, 420], [684, 420], [684, 940], [84, 940], [84, 420]),
    path([384, 420], [384, 940]),
    ...cross(234, 680, 82),
    path([462, 690], [520, 760], [622, 596]),
  ],
};
/** 연필이 가는 길. at(0~1)은 그때의 자리와, 종이에서 떨어졌는지를 알려 준다. */
export const doodle = (id) => {
  const spots = [];
  let far = 0;
  for (const line of DOODLE[id])
    line.forEach(([x, y], n) => {
      const last = spots.at(-1);
      if (last) far += Math.hypot(x - last.x, y - last.y) * (n ? 1 : 0.5);
      spots.push({ x, y, far, up: !n });
    });
  // 빨강은 언제 그려지는지, 초록은 얼마나 진한지
  const canvas = Object.assign(document.createElement("canvas"), { width: W, height: H }),
    pen = canvas.getContext("2d");
  pen.fillStyle = "#f00";
  pen.fillRect(0, 0, W, H);
  pen.lineWidth = 20;
  pen.lineCap = "round";
  spots.forEach(({ x, y, far: f, up }, n) => {
    if (up) return;
    pen.strokeStyle = `rgb(${Math.floor((f / far) * 250)},255,0)`;
    pen.beginPath();
    pen.moveTo(spots[n - 1].x, spots[n - 1].y);
    pen.lineTo(x, y);
    pen.stroke();
  });
  const map = new THREE.CanvasTexture(canvas);
  map.anisotropy = 8;
  return {
    map,
    at(p) {
      const want = clamp01(p) * far,
        n = Math.max(
          1,
          spots.findIndex((one) => one.far >= want),
        ),
        [a, b] = [spots[n - 1], spots[n]],
        t = (want - a.far) / (b.far - a.far || 1);
      return {
        x: (a.x + (b.x - a.x) * t) / W,
        y: (a.y + (b.y - a.y) * t) / H,
        up: b.up ? Math.sin(Math.PI * t) : 0,
      };
    },
  };
};
const clamp01 = (x) => Math.min(1, Math.max(0, x));
/** 결이 보이는 크림색 종이. 모서리가 둥글다. */
const leaf = (pen, w, h) => {
  pen.beginPath();
  pen.roundRect(2, 2, w - 4, h - 4, 58);
  pen.clip();
  pen.fillStyle = "#f7ecd6";
  pen.fillRect(0, 0, w, h);
  for (let n = 0; n < 2600; n++) {
    const r = (k) => {
      const v = Math.sin(n * 12.9898 + k * 78.233) * 43758.5453;
      return v - Math.floor(v);
    };
    pen.strokeStyle = r(1) > 0.5 ? "#ffffff70" : "#c9a87838";
    pen.lineWidth = 2;
    const [x, y, a] = [r(2) * w, r(3) * h, r(4) * 6.3];
    pen.beginPath();
    pen.moveTo(x, y);
    pen.lineTo(x + 16 * Math.cos(a), y + 16 * Math.sin(a));
    pen.stroke();
  }
};
export const paper = () => sheet(W, H, (pen) => leaf(pen, W, H));
const cover = (pen, shot, x, y, w, h, r) => {
  const k = Math.max(w / shot.width, h / shot.height),
    [a, b] = [w / k, h / k];
  pen.save();
  pen.beginPath();
  pen.roundRect(x, y, w, h, r);
  pen.clip();
  pen.drawImage(shot, (shot.width - a) / 2, (shot.height - b) / 2, a, b, x, y, w, h);
  pen.restore();
};
/** 콘티: 펠트 장면을 찍은 사진 세 칸과 이름. */
export const conti = ({ name, color }, [top, left, right]) =>
  sheet(816, 1080, (pen, text, box) => {
    pen.save();
    leaf(pen, 816, 1080);
    pen.restore();
    cover(pen, top, 48, 48, 720, 520, 40);
    cover(pen, left, 48, 592, 348, 440, 40);
    cover(pen, right, 420, 592, 348, 440, 40);
    box(76, 76, 190, 84, 42, color);
    text(name, 171, 136, 50, 700, "#fff", "center");
  });
/** 필름 한 칸에 붙는 사진. */
export const frame = (shot) => sheet(480, 300, (pen) => cover(pen, shot, 2, 2, 476, 296, 44));
export const making = () =>
  sheet(720, 1280, (pen, text, box) => {
    box(50, 930, 620, 210, 80, "#fff8e8");
    text("영상 만드는 중", 360, 1030, 72, 700, INK, "center");
    box(100, 1070, 520, 26, 13, "#ecdfc6");
  });
export const posted = () =>
  sheet(720, 1280, (pen, text, box) => {
    text("컨테이너를 지우면\n데이터도 사라질까?", 360, 150, 80, 600, INK, "center");
    // 기본 프로필
    pen.save();
    pen.beginPath();
    pen.arc(82, 1134, 38, 0, 7);
    pen.clip();
    box(44, 1096, 76, 76, 0, "#c3c9d2");
    pen.fillStyle = "#fff";
    pen.beginPath();
    pen.arc(82, 1124, 14, 0, 7);
    pen.ellipse(82, 1168, 28, 25, 0, 0, 7);
    pen.fill();
    pen.restore();
    text("reelforge", 138, 1149, 44, 600, INK);
    text("데이터는 볼륨으로 이사 가요", 46, 1222, 42, 500, INK);
    const heart = (x, y, s) => {
      pen.beginPath();
      pen.moveTo(x, y + s);
      pen.bezierCurveTo(x - s * 1.8, y - s * 0.2, x - s * 0.9, y - s * 1.4, x, y - s * 0.4);
      pen.bezierCurveTo(x + s * 0.9, y - s * 1.4, x + s * 1.8, y - s * 0.2, x, y + s);
      pen.fill();
    };
    pen.fillStyle = "#f0365a";
    heart(652, 830, 36);
    pen.strokeStyle = INK;
    pen.lineWidth = 8;
    pen.lineJoin = "round";
    pen.beginPath();
    pen.arc(652, 944, 30, 0.9, 6.7);
    pen.lineTo(682, 976);
    pen.closePath();
    pen.stroke();
    pen.beginPath();
    pen.moveTo(618, 1040);
    pen.lineTo(688, 1026);
    pen.lineTo(654, 1088);
    pen.lineTo(646, 1054);
    pen.closePath();
    pen.stroke();
  });
