import { useMemo } from "react";
import { AbsoluteFill, Sequence, useCurrentFrame, useVideoConfig } from "remotion";
import { shotsOf, titleEnd } from "./beats";
import { Board } from "./Board";
import { Caption } from "./Caption";
import { Directed } from "./Directed";
import { lensAt, resolve } from "./direction";
import { Fit, keepOptions } from "./Fit";
import type { Scene, VideoProps } from "./props";
import { Stage } from "./Stage";
import { THEMES } from "./theme";

const captionAt = (scene: Scene, frame: number) =>
  scene.captions.find(({ from, to }) => from <= frame && frame < to);

const Words = ({ scene, first, background }: { scene: Scene; first: boolean; background: string }) => {
  const frame = useCurrentFrame();
  const theme = THEMES[background];
  const caption = captionAt(scene, frame);
  const empty = Object.keys(scene.visual).length === 0;
  // 첫 화면은 멈춰 있어도 무슨 영상인지 보이게 처음부터 다 나와 있다
  // 뒤에 같은 색 물건이 와도 읽히게 글자 둘레를 배경색으로 두른다
  const edge = scene.direction && ({ WebkitTextStroke: `14px rgba(${theme.shade},0.92)`, paintOrder: "stroke fill" } as const);
  const title = empty || (first && frame < titleEnd(scene));
  return (
    <AbsoluteFill style={{ color: theme.ink, textShadow: `0 0 26px rgba(${theme.shade},0.75), 0 2px 8px rgba(${theme.shade},0.6)` }}>
      <div style={{ position: "absolute", left: 70, top: 230, width: 940 }}>
        {title ? (
          <Fit width={940} height={420}>
            <div style={{ fontSize: 132, lineHeight: 1.18, textAlign: "center", ...edge }}>{keepOptions(scene.subtitle)}</div>
          </Fit>
        ) : (
          <>
            {scene.direction && !("code" in scene.visual) ? <div style={edge}><Caption scene={scene} theme={theme} how={scene.direction.words} /></div> : <Board scene={scene} theme={theme} />}
          </>
        )}
      </div>
      {/* 아래 320은 인스타그램 버튼과 글에 가려진다 */}
      <div style={{ position: "absolute", left: 70, bottom: 370 }}>
        {caption && (
          <Fit key={caption.from} width={940} height={200}>
            <div style={{ fontSize: 74, lineHeight: 1.32, textAlign: "center", textWrap: "balance", ...edge }}>{keepOptions(caption.text)}</div>
          </Fit>
        )}
      </div>
    </AbsoluteFill>
  );
};

/** 장소가 바뀌는 순간을 가린다. 장면의 길이는 늘리지 않고 쉬는 틈에 넣는다. */
const Change = ({ how, frame, left }: { how?: string; frame: number; left: number }) => {
  if (how !== "iris" && how !== "wipe") return null;
  const closing = left <= 8; // 앞 장면의 끝
  const t = closing ? 1 - left / 9 : 1 - Math.min(1, frame / 11);
  if (t <= 0) return null;
  const cloth = "#2b2a45";
  if (how === "wipe") return <AbsoluteFill style={{ background: cloth, borderRight: "26px dashed #f3d9a8", transform: `translateX(${(closing ? t - 1 : 1 - t) * 104}%)` }} />;
  return <AbsoluteFill style={{ background: `radial-gradient(circle at 50% 48%, transparent ${(1 - t) * 72}%, ${cloth} ${(1 - t) * 72 + 0.5}%)` }} />;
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
  const resolved = useMemo(() => scenes.flatMap((scene) => (scene.direction ? [resolve(scene, scene.direction)] : [])), [scenes]);
  const directed = resolved.length === scenes.length;
  const place = (n: number) => scenes[n].direction?.place ?? background;
  const { shade, ink } = THEMES[place(now)];
  // 가까이 보면 글자 뒤가 복잡해진다
  const close = directed ? lensAt(resolved[now], inside).cut.size !== "wide" : shots[now][cut].kind !== "wide";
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
      {directed ? (
        <Directed scenes={scenes} resolved={resolved} now={now} frame={inside} time={frame / fps} speaker={speaker} talking={caption !== undefined} asking={caption?.text.endsWith("?") ?? false} />
      ) : (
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
      )}
      {/* 글자가 있는 위아래만 은은하게 눌러 준다 */}
      <AbsoluteFill
        style={{
          background: `linear-gradient(rgba(${shade},${top}), rgba(${shade},0) 36%, rgba(${shade},0) 60%, rgba(${shade},${directed ? 0.42 : 0.6}) 78%, rgba(${shade},${directed ? 0.5 : 0.7}))`,
        }}
      />
      {scenes.map((scene, n) => (
        <Sequence key={n} from={starts[n]} durationInFrames={scene.frames}>
          <Words scene={scene} first={n === 0} background={place(n)} />
        </Sequence>
      ))}
      <Change how={scenes[now].direction?.transition} frame={inside} left={99} />
      <Change how={scenes[now + 1]?.direction?.transition} frame={99} left={scenes[now].frames - 1 - inside} />
    </AbsoluteFill>
  );
};
