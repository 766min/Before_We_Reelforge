import assert from "node:assert/strict";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { registerHooks } from "node:module";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";

test("Chrome 창의 테두리를 제외해도 세로 영상 전체가 들어간다", async (t) => {
  const dir = await mkdtemp(join(tmpdir(), "render-"));
  const args = process.argv;
  const calls = [];
  const stub = `
    export const selectComposition = async (options) => {
      globalThis.renderCalls.push(options);
      return options.inputProps;
    };
    export const renderMedia = async (options) => globalThis.renderCalls.push(options);
  `;
  const hooks = registerHooks({
    resolve(name, context, next) {
      if (name !== "@remotion/renderer") return next(name, context);
      return { shortCircuit: true, url: "data:text/javascript," + encodeURIComponent(stub) };
    },
  });
  t.after(async () => {
    hooks.deregister();
    delete globalThis.renderCalls;
    process.argv = args;
    await rm(dir, { recursive: true });
  });
  globalThis.renderCalls = calls;
  const props = join(dir, "props.json");
  await writeFile(props, JSON.stringify({ width: 1080, height: 1920 }));
  process.argv = ["node", "render.mjs", props, join(dir, "out.mp4"), "180"];
  await import("../render.mjs");
  assert.equal(calls.length, 2);
  for (const { chromiumOptions } of calls) {
    const [w, h] = (chromiumOptions.flags?.["window-size"] ?? "0,0").split(",").map(Number);
    // 기본 창 800×600에서 반복된 영역은 756×413이었다.
    assert.ok(w - 44 >= 1080 && h - 187 >= 1920);
    assert.equal(chromiumOptions.gl, "swangle");
  }
  assert.equal(calls[1].colorSpace, "bt709");
  assert.equal(calls[1].pixelFormat, "yuv420p");
});
