// 사용법: node render.mjs <값이 든 JSON> <나올 MP4> <제한 시간(초)>
// 소리는 넣지 않는다. 콘티 글이 로그에 남지 않게 오류 내용도 출력하지 않는다
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { renderMedia, selectComposition } from "@remotion/renderer";

const [props, output, seconds] = process.argv.slice(2);
const DOES_NOT_FIT = 2;
const TIMEOUT = 3;

// 끝낼 때 리모션이 띄운 브라우저도 함께 닫힌다
setTimeout(() => process.exit(TIMEOUT), Number(seconds) * 1000).unref();

try {
  const inputProps = JSON.parse(await readFile(props, "utf8"));
  const options = {
    serveUrl: fileURLToPath(new URL("build", import.meta.url)),
    inputProps,
    logLevel: "error",
    chromiumOptions: {
      gl: "swangle", // 그래픽 카드 없이 3D를 그린다
      // 작은 창에서 상단이 반복 캡처되지 않게 테두리와 도구 영역까지 확보한다.
      flags: { "window-size": `${inputProps.width + 64},${inputProps.height + 256}` },
    },
    onBrowserLog: () => {},
    timeoutInMilliseconds: 120_000, // 털을 심는 첫 화면은 느린 CPU에서 기본값 30초를 넘긴다
  };
  const composition = await selectComposition({ ...options, id: "Video" });
  await renderMedia({
    ...options,
    composition,
    codec: "h264",
    // 지정하지 않으면 Windows에서 yuvj420p(전체 색 범위)가 나와 영상 규격 검사에 걸린다
    colorSpace: "bt709",
    pixelFormat: "yuv420p",
    crf: 22, // 기본값 18은 털 때문에 파일이 두 배로 커져, 1분이 조금 넘으면 Buffer의 100MB를 넘긴다
    muted: true,
    outputLocation: output,
  });
} catch (error) {
  if (process.env.DEBUG_RENDER) console.error(error);
  process.exit(String(error).includes("DOES_NOT_FIT") ? DOES_NOT_FIT : 1);
}
