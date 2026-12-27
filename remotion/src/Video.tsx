import { useMemo } from "react";
import { AbsoluteFill, Sequence, useCurrentFrame, useVideoConfig } from "remotion";
import { type Shot, shotsOf } from "./beats";
import { Board } from "./Board";
import { Fit, keepOptions } from "./Fit";
import type { Scene, VideoProps } from "./props";
import { Stage } from "./Stage";
import { THEMES } from "./theme";

const TITLE_SECONDS = 1.7; // 첫 장면에서 제목만 크게 보여 주는 시간

const captionAt = (scene: Scene, frame: number) =>
  scene.captions.find(({ from, to }) => from <= frame && frame < to);

const Words = ({ scene, shots, first, background }: { scene: Scene; shots: Shot[]; first: boolean; background: VideoProps["background"] }) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const theme = THEMES[background];
  const caption = captionAt(scene, frame);
  const empty = Object.keys(scene.visual).length === 0;
  const shot = shots.findLast(({ from }) => from <= frame) ?? shots[0];
  // 첫 화면은 멈춰 있어도 무슨 영상인지 보이게 처음부터 다 나와 있다
  const title = empty || (first && frame < Math.min(TITLE_SECONDS * fps, shots[0].to, scene.frames / 2));
  return (
    <AbsoluteFill style={{ color: theme.ink, textShadow: `0 0 26px rgba(${theme.shade},0.75), 0 2px 8px rgba(${theme.shade},0.6)` }}>
      {shot.kind === "word" && "left" in scene.visual && (
        <AbsoluteFill style={{ background: `rgb(${theme.shade})`, color: theme.accent, justifyContent: "center", alignItems: "center", paddingBottom: 260 }}>
          <Fit width={940} height={420}>
            <div style={{ fontSize: 132, lineHeight: 1.18, textAlign: "center", textWrap: "balance" }}>{keepOptions(scene.visual.difference)}</div>
          </Fit>
        </AbsoluteFill>
      )}
      <div style={{ position: "absolute", left: 70, top: 230, width: 940 }}>
        {shot.kind === "word" ? null : title ? (
          <Fit width={940} height={420}>
            <div style={{ fontSize: 132, lineHeight: 1.18, textAlign: "center" }}>{keepOptions(scene.subtitle)}</div>
          </Fit>
        ) : (
          <Board scene={scene} theme={theme} />
        )}
      </div>
      {/* 아래 320은 인스타그램 버튼과 글에 가려진다 */}
      <div style={{ position: "absolute", left: 70, bottom: 370 }}>
        {caption && (
          <Fit key={caption.from} width={940} height={200}>
            <div style={{ fontSize: 74, lineHeight: 1.32, textAlign: "center", textWrap: "balance" }}>{keepOptions(caption.text)}</div>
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
  const inside = frame - starts[now];
  const shots = useMemo(() => scenes.map(shotsOf), [scenes]);
  const cut = shots[now].findLastIndex(({ from }) => from <= inside);
  const caption = captionAt(scenes[now], inside);
  const { shade, ink } = THEMES[background];
  const close = shots[now][cut].kind !== "wide"; // 가까이 보면 글자 뒤가 복잡해진다
  const top = ink === "#ffffff" ? 0.5 : close ? 0.38 : 0.2;
  return (
    <AbsoluteFill
      style={{
        fontFamily: "'Noto Sans CJK KR', 'Malgun Gothic', sans-serif",
        fontWeight: 700,
        letterSpacing: "-0.03em",
        wordBreak: "keep-all",
        overflowWrap: "anywhere",
      }}
    >
      <Stage
        background={background}
        speaker={speaker}
        scene={scenes[now]}
        shot={shots[now][cut]}
        turn={shots.slice(0, now).flat().length + cut}
        frame={inside}
        time={frame / fps}
        talking={caption !== undefined}
        asking={caption?.text.endsWith("?") ?? false}
      />
      {/* 글자가 있는 위아래만 은은하게 눌러 준다 */}
      <AbsoluteFill
        style={{
          background: `linear-gradient(rgba(${shade},${top}), rgba(${shade},0) 36%, rgba(${shade},0) 60%, rgba(${shade},0.6) 78%, rgba(${shade},0.7))`,
        }}
      />
      {scenes.map((scene, n) => (
        <Sequence key={n} from={starts[n]} durationInFrames={scene.frames}>
          <Words scene={scene} shots={shots[n]} first={n === 0} background={background} />
        </Sequence>
      ))}
    </AbsoluteFill>
  );
};
