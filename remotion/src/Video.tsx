import { AbsoluteFill, interpolate, Sequence, useCurrentFrame, useVideoConfig } from "remotion";
import { Card, hasCard } from "./Card";
import { Fit, keepOptions } from "./Fit";
import type { Scene, VideoProps } from "./props";
import { Stage } from "./Stage";

const SHORTEST_SHOT = 2; // 카메라를 이보다 자주(초) 바꾸면 어지럽다

// 밝은 배경 위에서도 읽히게 글자에 두꺼운 테두리를 두른다
const outlined = { WebkitTextStroke: "12px #0b0d14", paintOrder: "stroke fill" } as const;

const captionAt = (scene: Scene, frame: number) =>
  scene.captions.find(({ from, to }) => from <= frame && frame < to);

/** 자막이 바뀔 때 카메라도 바꾼다. 장면의 첫 카메라는 0에서 시작한다. */
const cutsOf = ({ captions, frames }: Scene, shortest: number) => {
  const cuts = [0];
  for (const { from } of captions) {
    if (from - cuts[cuts.length - 1] >= shortest && frames - from >= shortest) cuts.push(from);
  }
  return cuts;
};

const Words = ({ scene }: { scene: Scene }) => {
  const frame = useCurrentFrame();
  const caption = captionAt(scene, frame);
  const card = hasCard(scene);
  const pop = interpolate(frame, [0, 9], [0, 1], { extrapolateRight: "clamp" });
  return (
    <AbsoluteFill>
      <div
        style={{
          ...outlined,
          position: "absolute",
          left: 80,
          top: 190,
          fontSize: card ? 82 : 116,
          lineHeight: 1.25,
          textAlign: "center",
          opacity: pop,
          transform: `scale(${0.94 + 0.06 * pop})`,
        }}
      >
        <Fit width={920} height={card ? 220 : 440}>
          {keepOptions(scene.subtitle)}
        </Fit>
      </div>
      {/* 아래 320은 인스타그램 버튼과 글에 가려진다 */}
      <div
        style={{
          position: "absolute",
          left: 80,
          bottom: card ? 320 : 460,
          display: "flex",
          flexDirection: "column",
          gap: 30,
        }}
      >
        {caption && (
          <div style={{ ...outlined, fontSize: 58, lineHeight: 1.35, textAlign: "center", color: "#ffe3b8" }}>
            <Fit key={caption.from} width={920} height={160}>
              {keepOptions(caption.text)}
            </Fit>
          </div>
        )}
        {card && (
          <Fit width={920} height={640}>
            <Card scene={scene} />
          </Fit>
        )}
      </div>
    </AbsoluteFill>
  );
};

export const Video = ({ scenes, speaker, background }: VideoProps) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const starts = scenes.map((_, n) =>
    scenes.slice(0, n).reduce((sum, scene) => sum + scene.frames, 0),
  );
  const now = starts.findLastIndex((start) => start <= frame);
  const scene = scenes[now];
  const inside = frame - starts[now];
  const cuts = cutsOf(scene, SHORTEST_SHOT * fps);
  const cut = cuts.findLastIndex((start) => start <= inside);
  const end = cuts[cut + 1] ?? scene.frames;
  const caption = captionAt(scene, inside);
  return (
    <AbsoluteFill
      style={{
        color: "white",
        fontFamily: "'Noto Sans CJK KR', 'Malgun Gothic', sans-serif",
        fontWeight: 700,
        wordBreak: "keep-all",
        overflowWrap: "anywhere",
      }}
    >
      <Stage
        background={background}
        speaker={speaker}
        time={frame / fps}
        scene={now}
        cut={cut}
        progress={(inside - cuts[cut]) / (end - cuts[cut])}
        lift={hasCard(scene) ? 290 : -20}
        talking={caption !== undefined}
        asking={caption?.text.endsWith("?") ?? false}
      />
      <AbsoluteFill
        style={{
          background:
            "radial-gradient(ellipse at 50% 42%, transparent 50%, rgba(3,5,14,.6) 100%), linear-gradient(rgba(5,8,20,.4), transparent 24%, transparent 58%, rgba(5,8,20,.5))",
        }}
      />
      {scenes.map((words, n) => (
        <Sequence key={n} from={starts[n]} durationInFrames={words.frames}>
          <Words scene={words} />
        </Sequence>
      ))}
    </AbsoluteFill>
  );
};
