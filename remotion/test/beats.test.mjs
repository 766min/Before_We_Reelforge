import assert from "node:assert/strict";
import { test } from "node:test";
import { amountsOf, beatsOf, isStrong, resultOf, RISE, STEP, titleEnd } from "../src/beats.ts";

// 자막이 짧게 몰려 있거나 단계보다 적은 장면까지 넣는다
const captionsAt = (starts) => starts.map((from, n) => ({ from, to: 0, text: n % 2 ? "말." : "말," }));

const READ = 15; // 0.5초

test("video.py가 받는 장면에서는 모든 단계와 결과를 다 떠오른 채로 0.5초 이상 읽을 수 있다", () => {
  for (const frames of [23, 30, 46, 61, 90, 200, 400]) {
    for (const starts of [[0], [0, 3, 6, 9], [0, 14], [0, frames - 13], [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11].map((n) => Math.floor((n * frames) / 12))]) {
      for (let count = 1; count * STEP <= frames; count++) {
        const scene = { frames, captions: captionsAt([...new Set(starts)]), visual: { kind: "flow", steps: Array(count).fill("가: 나"), highlight_steps: [1] } };
        const beats = beatsOf(scene);
        assert.equal(beats.length, count);
        assert.equal(beats[0], 0);
        beats.forEach((at, n) => {
          const end = beats[n + 1] ?? frames;
          const result = resultOf(scene, n);
          // 첫 장면이면 제목이 비켜야 첫 단계가 보인다. 첫 단계의 이름은 처음부터 떠 있다
          const title = n === 0 ? titleEnd(scene) : 0;
          const why = JSON.stringify({ frames, starts, beats, n, result, title });
          assert(result >= at, why);
          assert(end - Math.max(n ? at + RISE : 0, title) >= READ, why);
          assert(end - Math.max(result + RISE, title) >= READ, why);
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

test("비교에서도 양쪽의 결과를 읽을 수 있다", () => {
  for (const starts of [[0], [0, 45], [0, 3], [0, 20, 40]]) {
    const scene = { frames: 2 * STEP, captions: captionsAt(starts), visual: { kind: "comparison", left: "가: 나", right: "다: 라", difference: "마", highlight: "both" } };
    const [left, right] = beatsOf(scene);
    assert(right - Math.max(left + RISE, titleEnd(scene)) >= READ && scene.frames - (right + RISE) >= READ, JSON.stringify(starts));
  }
});

test("콘티가 강조한 단계와 비교의 한쪽만 강조한다", () => {
  const flow = { kind: "flow", steps: ["가", "나", "다"], highlight_steps: [2] };
  assert.deepEqual([0, 1, 2].map((n) => isStrong(flow, n)), [false, true, false]);
  const pair = (highlight) => [0, 1].map((n) => isStrong({ kind: "comparison", left: "가", right: "나", difference: "차이", highlight }, n));
  assert.deepEqual([pair("left"), pair("right"), pair("both")], [[true, false], [false, true], [true, true]]);
});

test("비교의 양쪽에서 단위가 같고 값이 다른 수치를 찾는다", () => {
  const values = (left, right) => amountsOf(left, right)?.map(({ value }) => value) ?? null;
  assert.deepEqual(values("변경 전: 0.6초", "변경 후: 0.2초"), [0.6, 0.2]);
  assert.deepEqual(values("전: 1,000건", "후: 500건"), [1000, 500]);
  assert.deepEqual(values("전: 장소 7곳, 장면 0.6초", "후: 장소 7곳, 장면 0.2초"), [0.6, 0.2]);
  assert.equal(values("전: 장소 7곳, 장면 0.6초", "후: 장소 3곳, 장면 0.2초"), null);
  for (const [left, right] of [["-5%", "-10%"], ["1,00건", "1,50건"], ["3만 5,000원", "3만 1,000원"], ["1/3초", "1/5초"], ["10–20%", "10–40%"], ["10—20%", "10—30%"], ["10에서 20%", "10에서 40%"], ["±5%", "±10%"], ["- 5%", "- 10%"]])
    assert.equal(values(left, right), null, left);
  assert.deepEqual(values("작업: 13분 40초", "제한: 20분"), [820, 1200]);
  assert.equal(values("200: 성공", "404: 못 찾음"), null);
  assert.equal(values("7곳", "3초"), null);
  // 뜻이 하나로 정해지지 않으면 원문을 글로 보여 준다
  for (const side of ["-5%", "10~20%", "5% 이하", "3초 5초", "1초 200ms", "1,00건", "아주 긴 비교 대상의 이름: 3%"]) assert.equal(values(side, "40%"), null, side);
});
