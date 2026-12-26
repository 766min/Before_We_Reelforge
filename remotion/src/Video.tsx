import { AbsoluteFill, Series, useCurrentFrame } from "remotion";
import { Doldori } from "./Doldori";
import { Fit } from "./Fit";
import type { Scene, VideoProps } from "./props";
import { box, INK, PAPER } from "./style";
import { VisualView } from "./Visual";

const SceneView = ({ scene, speaker }: { scene: Scene; speaker: string }) => {
  const frame = useCurrentFrame();
  const caption = scene.captions.find(({ from, to }) => from <= frame && frame < to);
  const drawn = speaker === "doldori"; // 다른 화자는 아직 그림이 없다
  const titleOnly = Object.keys(scene.visual).length === 0;
  return (
    <AbsoluteFill>
      {!titleOnly && (
        <div style={{ position: "absolute", left: 80, top: 190, fontSize: 84, lineHeight: 1.25 }}>
          <Fit width={920} height={230}>
            {scene.subtitle}
          </Fit>
        </div>
      )}
      <div style={{ position: "absolute", left: 80, top: titleOnly ? 260 : 430 }}>
        <Fit width={920} height={titleOnly ? 850 : 730}>
          <VisualView scene={scene} />
        </Fit>
      </div>
      <svg width="1080" height="20" style={{ position: "absolute", top: 1476 }}>
        <path d="M0 10 Q180 5 360 10 T720 9 T1080 11" fill="none" stroke={INK} strokeWidth="6" />
      </svg>
      {drawn && (
        <div style={{ position: "absolute", left: 60, top: 1217 }}>
          <Doldori talking={caption !== undefined} />
        </div>
      )}
      {caption && (
        <div
          style={{
            ...box(false),
            position: "absolute",
            left: drawn ? 330 : 80,
            width: drawn ? 670 : 920,
            top: 1190,
            height: 240,
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
          }}
        >
          <div style={{ padding: "0 30px", fontSize: 46, lineHeight: 1.4, textAlign: "center" }}>
            {caption.text}
          </div>
        </div>
      )}
    </AbsoluteFill>
  );
};

export const Video = ({ scenes, speaker }: VideoProps) => (
  <AbsoluteFill
    style={{
      background: PAPER,
      color: INK,
      fontFamily: "'Noto Sans CJK KR', 'Malgun Gothic', sans-serif",
      fontWeight: 700,
      wordBreak: "keep-all",
      overflowWrap: "anywhere",
    }}
  >
    <Series>
      {scenes.map((scene, index) => (
        <Series.Sequence key={index} durationInFrames={scene.frames}>
          <SceneView scene={scene} speaker={speaker} />
        </Series.Sequence>
      ))}
    </Series>
  </AbsoluteFill>
);
