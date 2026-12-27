import { Composition } from "remotion";
import type { VideoProps } from "./props";
import { Video } from "./Video";

const example: VideoProps = {
  speaker: "doldori",
  background: "cafe",
  width: 1080,
  height: 1920,
  fps: 30,
  scenes: [
    {
      subtitle: "창고는 그대로",
      visual: {
        kind: "comparison",
        left: "컨테이너 안에만 쓴 파일: 없어짐",
        right: "named volume에 쓴 파일: 남음",
        difference: "컨테이너를 지운 뒤",
        highlight: "right",
      },
      frames: 90,
      captions: [
        {
          text: "상자는 바꿔도",
          from: 0,
          to: 90,
        },
      ],
    },
  ],
};

// 크기와 길이는 파이썬이 정해 넘긴다. 아래 숫자는 미리보기에서만 쓴다
export const Root = () => (
  <Composition
    id="Video"
    component={Video}
    defaultProps={example}
    width={1080}
    height={1920}
    fps={30}
    durationInFrames={90}
    calculateMetadata={({ props }) => ({
      width: props.width,
      height: props.height,
      fps: props.fps,
      durationInFrames: props.scenes.reduce((sum, scene) => sum + scene.frames, 0),
    })}
  />
);
