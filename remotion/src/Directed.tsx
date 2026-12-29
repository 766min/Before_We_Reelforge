import { useThree } from "@react-three/fiber";
import { ThreeCanvas } from "@remotion/three";
import { useLayoutEffect } from "react";
import { random, useVideoConfig } from "remotion";
import * as THREE from "three";
import { perform } from "./actions";
import { ACTORS } from "./cast";
import { type Acting, Body as Breath } from "./character";
import { Felt } from "./craft";
import { type ActorState, actorAt, crashAt, ease, type Lens, lensAt, type Line, linesAt, mix, type PropPlan, propAt, type Resolved } from "./direction";
import { Eye } from "./Painted";
import type { Spot } from "./parts";
import { Place } from "./places";
import type { Scene } from "./props";
import { Body, dot, Tag, THINGS } from "./things";

const Camera = ({ eye, look }: Lens) => {
  const camera = useThree((state) => state.camera) as THREE.PerspectiveCamera;
  const { width, height } = useVideoConfig();
  useLayoutEffect(() => {
    camera.position.set(...eye);
    camera.fov = 42;
    camera.lookAt(...look);
    camera.setViewOffset(width, height, 0, -40, width, height); // 자막보다 위에 오게 조금 올린다
  });
  return null;
};

/** 화자가 두 손으로 든 물건이 있는 곳. */
const handOf = ({ at, yaw }: ActorState): Spot => [at[0] + 0.62 * Math.sin(yaw), 0.36, at[1] + 0.62 * Math.cos(yaw)];

const Thing = ({ scene, prop, actor, frame }: { scene: Resolved; prop: PropPlan; actor: ActorState; frame: number }) => {
  const now = propAt(scene, prop, frame);
  const { tag, make: _ } = THINGS[prop.kind] ?? THINGS.block;
  let [x, y, z]: Spot = [prop.at?.[0] ?? 0, 0, prop.at?.[1] ?? 0];
  let [size, tilt] = [now.size, now.tilt];
  if (!prop.at) {
    if (!now.on && actor.holding !== prop.id) return null; // 아직 아무도 꺼내지 않았다
    const hand = handOf(actor);
    [x, y, z] = hand;
    const holder = scene.plan.props.find(({ id }) => id === now.on);
    if (holder?.at && now.drop > 0) {
      const base = propAt(scene, holder, frame);
      const slot = [...scene.plan.props].filter((one) => !one.at && propAt(scene, one, frame).on === holder.id).indexOf(prop);
      const { top, out = 0 } = THINGS[holder.kind] ?? THINGS.block;
      const t = ease(now.drop);
      // 여럿이면 화자의 반대쪽으로 늘어놓아 가리키는 팔에 가리지 않는다
      const laid = scene.acts.find((act) => act.do === "put" && act.prop === prop.id);
      const side = laid && actorAt(scene, laid.end).at[0] > holder.at[0] ? -1 : 1;
      [x, y, z] = [mix(x, holder.at[0] + 0.26 * slot * side, t), mix(y, top, t) + 0.35 * Math.sin(Math.PI * t), mix(z, holder.at[1] + out, t)];
      size *= base.size; // 담긴 곳이 없어지면 함께 없어진다
      tilt = base.tilt;
      if (tilt) [x, y] = [x + top * Math.sin(tilt), top * Math.cos(tilt)];
    } else if (!holder && actor.holding !== prop.id) return null;
  }
  if (size < 0.01) return null;
  const away = actor.at[0] <= x ? -1 : 1; // 미는 쪽의 반대로 넘어진다
  return (
    <group position={[x + 0.05 * now.shake, y, z]} rotation={[0, 0, away * tilt + 0.05 * now.shake]} scale={[size, size * (1 - 0.12 * now.dim), size]}>
      <group visible={now.fade > 0.35}>
        <Body kind={prop.kind} />
        {prop.at && (
          <group position={[0, tag[0], tag[1]]}>
            <Tag text={prop.label} />
          </group>
        )}
      </group>
      {now.glow > 0 && <pointLight position={[0, 1.1, 0.9]} color="#ffd27a" intensity={3.2 * now.glow * (1 + 0.2 * Math.sin(frame / 5))} distance={3} />}
      {now.glow > 0 &&
        [0, 1, 2, 3, 4, 5].map((n) => {
          const a = n * 1.05 + frame / 26;
          return (
            <sprite key={n} position={[0.75 * Math.cos(a), 0.55 + 0.5 * Math.sin(a * 1.7 + n), 0.55 * Math.sin(a) + 0.2]} scale={0.1 * now.glow * (1 + 0.5 * Math.sin(frame / 4 + n))}>
              <spriteMaterial map={dot()} color="#ffe39a" depthWrite={false} toneMapped={false} />
            </sprite>
          );
        })}
      {now.dim > 0.2 &&
        [0, 1, 2].map((n) => (
          <group key={n} position={[0.35 + 0.16 * n, 1 + 0.22 * n + 0.04 * Math.sin(frame / 9 + n), 0.3]} scale={now.dim * (0.6 + 0.25 * n)}>
            <Tag text="z" />
          </group>
        ))}
    </group>
  );
};

/** 두 곳 사이의 줄, 편지, 돌아오는 화살표. */
const Thread = ({ scene, line, actor }: { scene: Resolved; line: Line; actor: ActorState }) => {
  const find = (id: string): Spot => {
    const prop = scene.plan.props.find((one) => one.id === id);
    return prop?.at ? [prop.at[0], 0.62, prop.at[1] + 0.45] : handOf(actor);
  };
  const [from, to] = [find(line.from), find(line.to)];
  if (line.kind === "send") {
    const t = ease(line.grown);
    if (line.done) return null;
    return (
      <group position={[mix(from[0], to[0], t), mix(from[1], to[1], t) + 1.1 * Math.sin(Math.PI * t), mix(from[2], to[2], t)]} rotation={[0, 0, 0.3 * Math.sin(t * 12)]}>
        <Body kind="letter" />
      </group>
    );
  }
  const loop = line.kind === "loop";
  const end = line.done ? to : handOf(actor); // 이을 때는 화자가 줄 끝을 들고 간다
  const [x, y, z] = from;
  const curve = loop
    ? new THREE.CatmullRomCurve3([[x + 0.3, 0.5, z], [x + 1, 0.95, z + 0.15], [x + 0.55, 1.75, z], [x - 0.45, 1.75, z], [x - 0.35, 1.08, z]].map((spot) => new THREE.Vector3(...(spot as Spot))))
    : new THREE.CatmullRomCurve3([from, [mix(x, end[0], 0.5), Math.min(y, end[1]) - 0.32, mix(z, end[2], 0.5)] as Spot, end].map((spot) => new THREE.Vector3(...spot)));
  const beads = Math.max(2, Math.round(curve.getLength() / 0.085));
  const shown = loop ? Math.ceil(beads * ease(line.grown)) : beads;
  return (
    <>
      {Array.from({ length: shown }, (_, n) => (
        <mesh key={n} position={curve.getPoint(n / (beads - 1))} scale={loop && n === shown - 1 ? 2.4 : 1} castShadow>
          <sphereGeometry args={[0.05, 10, 8]} />
          <meshLambertMaterial color={n % 6 < 3 ? "#e4573d" : "#ffe3b0"} />
        </mesh>
      ))}
    </>
  );
};

/** 넘어진 곳에 이는 먼지. */
const Dust = ({ scene, frame }: { scene: Resolved; frame: number }) => {
  const since = crashAt(scene, frame);
  const fallen = scene.acts.findLast(({ do: what, start }) => what === "push" && start <= frame);
  const at = scene.plan.props.find(({ id }) => id === fallen?.prop)?.at;
  if (since > 24 || !at) return null;
  const t = since / 24;
  return (
    <>
      {Array.from({ length: 14 }, (_, n) => {
        const [a, far] = [random(`da${n}`) * 6.3, 0.35 + 0.9 * random(`df${n}`)];
        return (
          <sprite key={n} position={[at[0] + 0.4 + Math.cos(a) * far * (0.5 + ease(t)), 0.12 + 0.55 * t * random(`dy${n}`), at[1] + 0.3 + Math.sin(a) * far * 0.6]} scale={(0.22 + 0.3 * random(`ds${n}`)) * (0.6 + t)}>
            <spriteMaterial map={dot()} color="#efe0c6" opacity={0.75 * (1 - t)} depthWrite={false} />
          </sprite>
        );
      })}
    </>
  );
};

const MARKS: Record<string, string> = { think: "?", shrug: "?", gasp: "!", self: "!" };

type Props = { scenes: Scene[]; resolved: Resolved[]; now: number; frame: number; time: number; speaker: string; talking: boolean; asking: boolean };

/** 연출 계획대로 한 프레임을 그린다. */
export const Directed = ({ scenes, resolved, now, frame, time, speaker, talking, asking }: Props) => {
  const { width, height } = useVideoConfig();
  const scene = resolved[now];
  const { plan } = scene;
  const state = actorAt(scene, frame);
  let lens = lensAt(scene, frame) as Lens & { cut: { size: string } };
  const near = lens.cut.size === "close" || lens.cut.size === "detail";
  const joined = plan.transition === "walk" && now > 0;
  if (joined && frame < 26) {
    // 앞 장면의 카메라에서 끊지 않고 이어서 움직인다
    const last = lensAt(resolved[now - 1], scenes[now - 1].frames - 1);
    const t = ease(frame / 26);
    const blend = (a: Spot, b: Spot) => a.map((one, n) => mix(one, b[n], t)) as Spot;
    lens = { ...lens, eye: blend(last.eye, lens.eye), look: blend(last.look, lens.look) };
  }
  if (plan.transition === "whip" && frame < 9) {
    const off = 5 * (1 - ease(frame / 9));
    lens = { ...lens, look: [lens.look[0] + off, lens.look[1], lens.look[2]] };
  }

  const actor = ACTORS[speaker];
  const { captions } = scenes[now];
  const [first, last] = [captions[0]?.from ?? 0, captions.at(-1)?.to ?? 0];
  const speech = Math.min(1, Math.max(0, Math.min(frame - first, last - frame) / 9));
  const acting: Acting = { time, talking, speech, wow: 0 };
  const target = plan.props.find(({ id }) => id === (state.act?.to ?? state.act?.prop))?.at;
  // 몸이 돌아선 만큼 되돌려, 몸에서 본 대상의 방향을 구한다
  const [dx, dz] = target ? [target[0] - state.at[0], target[1] - state.at[1]] : [0.4, 1];
  const [sin, cos] = [Math.sin(state.yaw), Math.cos(state.yaw)];
  const to: Spot = [dx * cos - dz * sin, -0.05, dx * sin + dz * cos];
  const act = actor && perform(actor, actor.pose(acting), state, to, time, plan.mood);
  const mark = state.act && MARKS[state.act.do];
  const grow = Math.min(1, state.since / 6);

  const previous = joined && frame < 26 ? resolved[now - 1] : undefined;
  return (
    <ThreeCanvas width={width} height={height} shadows="percentage" style={{ background: "#0b1020" }}>
      <Camera eye={lens.eye} look={lens.look} />
      <Eye.Provider value={null}>
        <Place name={plan.place} time={time} x={lens.look[0]} actor={state.at[0]} mood={plan.mood} near={near} />
      </Eye.Provider>
      {previous?.plan.props.map((prop) => <Thing key={`old-${prop.id}`} scene={previous} prop={prop} actor={actorAt(previous, previous.frames - 1)} frame={previous.frames - 1} />)}
      {plan.props.map((prop) => (
        <Thing key={`${now}-${prop.id}`} scene={scene} prop={prop} actor={state} frame={frame} />
      ))}
      {linesAt(scene, frame).map((line, n) => (
        <Thread key={n} scene={scene} line={line} actor={state} />
      ))}
      <Dust scene={scene} frame={frame} />
      {actor && act && (
        <group position={[state.at[0], act.body.up, state.at[1]]} rotation={[0, state.yaw, 0]}>
          <group rotation={[act.body.lean, 0, act.body.roll]} scale={[1 - act.body.squash / 2, 1 + act.body.squash, 1 - act.body.squash / 2]}>
            <Breath time={time} wow={0} turn={0}>
              <Felt lumps={asking ? actor.asking : actor.calm} joints={actor.joints} pose={act.pose} />
            </Breath>
          </group>
          {mark && (
            <group position={[0.62, 1.72 + 0.04 * Math.sin(time * 5), 0.1]} rotation={[0, -state.yaw, -0.15]} scale={grow}>
              <Tag text={mark} tall={0.4} />
            </group>
          )}
        </group>
      )}
    </ThreeCanvas>
  );
};
