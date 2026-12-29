import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { test } from "node:test";
import { FONT } from "../src/theme.ts";

test("한글 글꼴보다 역슬래시를 제대로 그리는 글꼴이 앞에 있다", () => {
  assert.ok(FONT.includes("'Segoe UI'") && FONT.indexOf("'Segoe UI'") < FONT.indexOf("'Malgun Gothic'"));
  const src = new URL("../src/", import.meta.url);
  const own = readdirSync(src).filter((file) => /\.tsx?$/.test(file) && readFileSync(new URL(file, src), "utf8").includes("Malgun"));
  assert.deepEqual(own, ["theme.ts"]); // 다른 파일이 글꼴을 따로 적으면 ₩가 다시 나온다
});
