import { useMemo } from "react";
import { AbsoluteFill, Sequence, useCurrentFrame, useVideoConfig } from "remotion";
import { RISE, shotsOf, titleEnd } from "./beats";
import { Board } from "./Board";
import { Caption, Label } from "./Caption";
import { Directed } from "./Directed";
import { lensAt, resolve } from "./direction";
import { Fit, keepOptions } from "./Fit";
import type { Scene, VideoProps } from "./props";
import { Stage } from "./Stage";
import { FONT, THEMES } from "./theme";

const bare = (text: string) => text.replace(/[\s?!.]/g, "");

const captionAt = (scene: Scene, frame: number) =>
  scene.captions.find(({ from, to }) => from <= frame && frame < to);

const Words = ({ scene, first, background, topic }: { scene: Scene; first: boolean; background: string; topic?: string }) => {
  const frame = useCurrentFrame();
  const theme = THEMES[background];
  const caption = captionAt(scene, frame);
  const empty = Object.keys(scene.visual).length === 0;
  // 첫 화면은 멈춰 있어도 무슨 영상인지 보이게 처음부터 다 나와 있다
  const end = titleEnd(scene);
  const title = first && frame < end;
  const plain = !scene.direction && empty; // 연출이 없는 영상은 제목을 계속 보여 준다
  return (
    <AbsoluteFill style={{ color: theme.ink, textShadow: `0 0 5px rgba(${theme.shade},0.8)` }}>
      <div style={{ position: "absolute", left: 70, top: 230, width: 940 }}>
        {title || plain ? (
          <div style={{ opacity: plain ? 1 : Math.min(1, (end - frame) / RISE), textAlign: "center" }}>
            <Fit width={940} height={420}>
              <div style={{ fontSize: 132, lineHeight: 1.18, textAlign: "center" }}>{keepOptions(scene.subtitle)}</div>
            </Fit>
            {/* 긴 제목은 화면이 넘치지 않게 뺀다 */}
            {topic && topic.length <= 24 && !bare(topic).startsWith(bare(scene.subtitle)) && (
              <div style={{ marginTop: 24 }}>
                <Label>{keepOptions(topic)}</Label>
              </div>
            )}
          </div>
        ) : (
          <>
            {scene.direction && empty ? !first && <Label>{keepOptions(scene.subtitle)}</Label> : scene.direction && !("code" in scene.visual) ? <Caption scene={scene} how={scene.direction.words} /> : <Board scene={scene} theme={theme} />}
          </>
        )}
      </div>
      {/* 아래 320은 인스타그램 버튼과 글에 가려진다 */}
      <div style={{ position: "absolute", left: 50, bottom: 370 }}>
        {caption && (
          <Fit key={caption.from} width={980} height={250}>
            <div style={{ fontSize: 86, lineHeight: 1.25, textAlign: "center", textWrap: "balance" }}>{keepOptions(caption.text)}</div>
          </Fit>
        )}
      </div>
    </AbsoluteFill>
  );
};

/** 장소가 바뀌는 순간을 가린다. 장면의 길이는 늘리지 않고 쉬는 틈에 넣는다. */
const Change = ({ how, frame, left }: { how?: string; frame: number; left: number }) => {
  if (how !== "iris") return null;
  const closing = left <= 8; // 앞 장면의 끝
  const t = closing ? 1 - left / 9 : 1 - Math.min(1, frame / 11);
  if (t <= 0) return null;
  const cloth = "#2b2a45";
  return <AbsoluteFill style={{ background: `radial-gradient(circle at 50% 48%, transparent ${(1 - t) * 72}%, ${cloth} ${(1 - t) * 72 + 0.5}%)` }} />;
};

export const Video = ({ scenes, speaker, background, title }: VideoProps) => {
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
        fontFamily: FONT,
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
          background: `linear-gradient(rgba(${shade},${top}), rgba(${shade},0) 36%, rgba(${shade},0) 57%, rgba(${shade},0.7) 73%, rgba(${shade},0.75))`,
        }}
      />
      {scenes.map((scene, n) => (
        <Sequence key={n} from={starts[n]} durationInFrames={scene.frames}>
          <Words scene={scene} first={n === 0} background={place(n)} topic={n === 0 ? title : undefined} />
        </Sequence>
      ))}
      <Change how={scenes[now].direction?.transition} frame={inside} left={99} />
      <Change how={scenes[now + 1]?.direction?.transition} frame={99} left={scenes[now].frames - 1 - inside} />
    </AbsoluteFill>
  );
};
