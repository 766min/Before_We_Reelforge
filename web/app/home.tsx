import { type Ref, useEffect, useImperativeHandle, useRef, useState } from "react";
import type { Role } from "./api";
import "./home.css";
import { type Overview, type Place, place, type Work } from "./progress";

const TITLES = [
  "배운 걸 적으면 릴스가 됩니다",
  "셋이 저마다의 콘티로",
  "하나를 골라 영상으로",
  "승인하면 자동 업로드",
];
const SCENES = ["노트", "콘티 세 장", "고르기", "승인"];
const CALLS: Record<string, string> = {
  doldori: "제 영상 함 봐 주이소",
  ieum: "제 영상 봐 주세요",
  suseong: "제 영상, 보고 정하시죠",
};
const NAMES: Record<string, string> = { doldori: "돌돌이", ieum: "이음", suseong: "수성" };
const FINISHED = ["PUBLISHED", "DISCARDED", "COMPENSATED"];

/** 그날이 든 한 주의 월요일. */
function monday(day: Date) {
  return new Date(day.getFullYear(), day.getMonth(), day.getDate() - ((day.getDay() + 6) % 7));
}

/** 그날이 든 한 주(월~일). 앞 날짜와 같은 연도·월은 되풀이하지 않는다. */
export function week(day: Date) {
  const start = monday(day);
  const end = new Date(start.getFullYear(), start.getMonth(), start.getDate() + 6);
  const parts = (date: Date) => [date.getFullYear() % 100, date.getMonth() + 1, date.getDate()];
  const [from, to] = [parts(start), parts(end)];
  const same = from[0] !== to[0] ? 0 : from[1] !== to[1] ? 1 : 2;
  return `${from.join(".")}~${to.slice(same).join(".")}`;
}

export type Goto = Place | "progress" | "uploads";

/** 위쪽 줄에 보여 줄 숫자. 끝난 노트는 세지 않는다. */
export function tally(overview: Overview, role: Role, now: Date) {
  const left = overview.runs.filter((work) => !FINISHED.includes(work.status));
  const stopped = left.filter((work) => place(work) === "recovery");
  const going = left.filter((work) => !stopped.includes(work));
  const at = (...statuses: string[]) => going.filter((work) => statuses.includes(work.status));
  // 팀장은 할 일이 있으면 그 화면으로, 없으면 진행 상황으로 간다
  const to = (works: Work[], want: Place): Goto =>
    role === "ADMIN" && works.some((work) => place(work) === want) ? want : "progress";
  const til = [...at("DRAFT", "HELD")];
  const boards = til.filter((work) => /^(P04|P05|E0\d|CHECK)$/.test(work.node ?? ""));
  const select = [...at("PENDING_SELECT"), ...boards];
  const notes = til.filter((work) => !boards.includes(work));
  const watch = at("PENDING_APPROVAL");
  return [
    { name: "TIL 확인", count: notes.length + overview.queued.length, to: to(notes, "adoptions") },
    { name: "콘티 비교", count: select.length, to: to(select, "selections") },
    { name: "영상 제작", count: at("RENDERING").length, to: "progress" as Goto },
    {
      name: "확인할 영상",
      count: watch.length,
      to: (watch.length ? "reviews" : "progress") as Goto,
      now: watch.length > 0,
    },
    {
      name: "게시 예약",
      count: at("SCHEDULED", "PUBLISHING", "MANUAL_REQUIRED").length,
      to: "progress" as Goto,
    },
    {
      name: "지난주에 남은 노트",
      count: going.filter(
        (work) => work.status !== "SCHEDULED" && new Date(work.since) < monday(now),
      ).length,
      to: "progress" as Goto,
    },
    { name: "멈춘 노트", count: stopped.length, to: "progress" as Goto, now: true },
  ].filter(({ name, count }) => count > 0 || !["지난주에 남은 노트", "멈춘 노트"].includes(name));
}

export type Studio = {
  /** 업무 화면이 열렸는지 알린다. 열려 있으면 3D를 그리지 않는다. */
  dive: (on: boolean) => void;
  /** 지금 앞에 놓인 종이나 휴대폰의 자리. 3D가 없으면 null. */
  rect: () => { left: number; right: number; top: number; bottom: number } | null;
};

export function Home({
  ref,
  role,
  overview,
  hidden,
  go,
}: {
  ref: Ref<Studio>;
  role: Role | null; // 업무 화면을 쓸 수 있는 사람의 역할
  overview: Overview | null | undefined;
  hidden: boolean;
  go: (to: Goto) => void;
}) {
  const host = useRef<HTMLDivElement>(null);
  const studio = useRef<Studio>(null);
  const open = useRef(go);
  open.current = go;
  const covered = useRef(hidden);
  covered.current = hidden;
  useImperativeHandle(ref, () => ({
    dive: (on) => studio.current?.dive(on),
    rect: () => studio.current?.rect() ?? null,
  }));

  useEffect(() => {
    const leaving = new AbortController();
    const { signal } = leaving;
    // 3D는 무거워서 화면이 먼저 뜬 뒤에 불러온다. 불러오지 못해도 버튼과 글은 그대로 쓴다
    import("./studio/scene")
      .then(({ start }) => start(host.current!, { signal, onOpen: (tab) => open.current(tab) }))
      .then((found) => {
        studio.current = found;
        if (covered.current) found?.dive(true);
      })
      .catch(() => {
        if (!signal.aborted && host.current) host.current.dataset.view = "flat";
      });
    return () => leaving.abort();
  }, []);

  // 켜 둔 채 월요일이 되어도 날짜가 넘어간다
  const [now, setNow] = useState<Date>();
  useEffect(() => {
    setNow(new Date());
    const timer = setInterval(() => setNow(new Date()), 60_000);
    return () => clearInterval(timer);
  }, []);

  const videos = (overview?.runs ?? []).filter((work) => place(work) === "reviews");
  return (
    <div
      className="home"
      ref={host}
      data-role={role ?? undefined}
      inert={hidden}
      aria-hidden={hidden}
    >
      <img className="still" src="/studio.webp" alt="" />
      <canvas
        role="img"
        aria-label="돌돌이, 이음, 수성이 각자 TIL을 쓰고, 종이가 콘티로 바뀌고, 하나가 영상이 되어 올라가는 3D 장면"
      />
      {role && (
        <section className="status" aria-label="이번 주 진행 상황">
          <span className="week">{now && week(now)}</span>
          {overview === undefined && <span>불러오고 있어요</span>}
          {overview === null && <span>진행 상황을 불러오지 못했어요</span>}
          {overview &&
            now &&
            tally(overview, role, now).map(({ name, count, to, now: urgent }) => (
              <button key={name} className={urgent ? "now" : undefined} onClick={() => go(to)}>
                {name} <b>{count}</b>
              </button>
            ))}
        </section>
      )}
      <div className="pages">
        {TITLES.map((title, index) => {
          const Title = index ? "h2" : "h1";
          return (
            <div key={title} className="page">
              <Title aria-label={title}>
                {title.split(" ").map((word, at) => (
                  <span key={at} aria-hidden="true">
                    {at > 0 && " "}
                    <span className="word">
                      {[...word].map((letter, n) => (
                        <i key={n}>{letter}</i>
                      ))}
                    </span>
                  </span>
                ))}
              </Title>
            </div>
          );
        })}
      </div>
      <nav className="dots" aria-label="장면">
        {SCENES.map((name, index) => (
          <a key={name} href={`#scene${index}`} aria-label={`${index + 1}. ${name}`} />
        ))}
      </nav>
      {role &&
        Object.keys(CALLS).map((speaker) => {
          const count = videos.filter((work) => work.speaker === speaker).length;
          return (
            count > 0 && (
              <button
                key={speaker}
                className={`alarm ${speaker}`}
                aria-label={`${NAMES[speaker]}: ${CALLS[speaker]}. 확인할 영상 ${count}개`}
                onClick={() => go("reviews")}
              >
                {CALLS[speaker]}
                <b>{count}</b>
              </button>
            )
          );
        })}
      <div className="bubble" aria-hidden="true" />
      <div className="track">
        {SCENES.map((name, index) => (
          <div key={name} id={`scene${index}`} />
        ))}
      </div>
      {/* 글자 모서리를 둥글게 깎는다 */}
      <svg width="0" height="0" aria-hidden="true">
        <filter
          id="round"
          x="-3%"
          y="-60%"
          width="106%"
          height="220%"
          colorInterpolationFilters="sRGB"
        >
          <feGaussianBlur stdDeviation="2" />
          <feColorMatrix values="1 0 0 0 0 0 1 0 0 0 0 0 1 0 0 0 0 0 12 -5.2" />
        </filter>
      </svg>
    </div>
  );
}
