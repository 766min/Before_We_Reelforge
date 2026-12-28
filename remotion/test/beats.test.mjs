import assert from "node:assert/strict";
import { test } from "node:test";
import { beatsOf, resultOf, STEP } from "../src/beats.ts";

// 자막이 짧게 몰려 있거나 단계보다 적은 장면까지 넣는다
const captionsAt = (starts) => starts.map((from, n) => ({ from, to: 0, text: n % 2 ? "말." : "말," }));

test("video.py가 받는 장면에서는 모든 단계와 결과가 화면에 나온다", () => {
  for (const frames of [15, 30, 45, 61, 90, 200, 400]) {
    for (const starts of [[0], [0, 3, 6, 9], [0, 14], [0, frames - 13], [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11].map((n) => Math.floor((n * frames) / 12))]) {
      for (let count = 1; count * STEP <= frames; count++) {
        const scene = { frames, captions: captionsAt([...new Set(starts)]), visual: { kind: "flow", steps: Array(count).fill("가: 나"), highlight_steps: [1] } };
        const beats = beatsOf(scene);
        assert.equal(beats.length, count);
        assert.equal(beats[0], 0);
        beats.forEach((at, n) => {
          const end = beats[n + 1] ?? frames;
          assert(end - at >= STEP, JSON.stringify({ frames, starts, beats }));
          assert(at <= resultOf(scene, n) && resultOf(scene, n) < end);
        });
      }
    }
  }
});

test("시간이 넉넉하면 말이 끊긴 곳에서 단계가 바뀐다", () => {
  const captions = [["하나", 0], ["둘,", 40], ["셋", 70], ["넷.", 100], ["다섯", 130]].map(([text, from]) => ({ text, from, to: 0 }));
  const scene = { frames: 180, captions, visual: { kind: "flow", steps: ["가", "나", "다"], highlight_steps: [1] } };
  assert.deepEqual(beatsOf(scene), [0, 70, 130]);
});
