import { type FormEvent, useState } from "react";
import { api, type Role, type Run } from "./api";
import { week } from "./home";
import type { Overview, Work } from "./progress";
import { toKorean } from "./reviews";

type Booked = Work & { publish_at: string };
const NAMES: Record<string, string> = { doldori: "돌돌이", ieum: "이음", suseong: "수성" };

const part = (at: string, options: Intl.DateTimeFormatOptions) =>
  new Date(at).toLocaleString("ko-KR", { timeZone: "Asia/Seoul", ...options });
const spoken = (at: string) =>
  part(at, { month: "long", day: "numeric", weekday: "short", hour: "numeric", minute: "2-digit" });
/** 대주제가 같은 예약을 구분한다. 실행 번호는 앞 8자만 보여 준다. */
const label = (work: Work) =>
  `${work.video_version ? `영상 ${work.video_version}판 · ` : ""}실행 ${work.run_id.slice(0, 8)}`;
/** 한국 날짜로 그 주를 적는다. */
const weekOf = (at: string | Date) => {
  const [year, month, day] = toKorean(new Date(at).toISOString()).slice(0, 10).split("-");
  return week(new Date(+year, +month - 1, +day));
};

/** 예약한 릴스를 올라갈 순서로 본다. 바꾸는 것은 팀장만 하고, 서버도 확인한다. */
export function Bookings({
  overview,
  role,
  run,
  reload,
}: {
  overview: Overview | null | undefined;
  role: Role;
  run: Run;
  reload: () => Promise<void>;
}) {
  const [open, setOpen] = useState(""); // 고치고 있는 예약과 하는 일
  const booked = (overview?.runs ?? [])
    // 바로 올리기는 예약 시각이 없어 요청한 시각의 자리에 둔다
    .map((work) => ({ ...work, publish_at: work.publish_at ?? work.requested_at }))
    .filter((work): work is Booked => !!work.publish_at)
    .sort((a, b) => a.publish_at.localeCompare(b.publish_at));
  const waiting = booked.filter((work) => work.status === "SCHEDULED" && !work.cancelled);
  const cancelled = booked.filter((work) => work.cancelled);
  const [now, next] = [weekOf(new Date()), weekOf(new Date(Date.now() + 7 * 864e5))];
  const groups: [title: string, about: string, works: Booked[]][] = [
    ...new Set(waiting.map((work) => weekOf(work.publish_at))),
  ].map((one) => [
    one === now ? "이번 주" : one === next ? "다음 주" : "그 밖의 주",
    one,
    waiting.filter((work) => weekOf(work.publish_at) === one),
  ]);
  if (cancelled.length) groups.push(["취소한 예약", "", cancelled]);

  const send = (work: Booked, what: "cancel" | "time", done: string, body?: object) =>
    run(async () => {
      try {
        await api("POST", `/admin/bookings/${encodeURIComponent(work.run_id)}/${what}`, body);
      } finally {
        await reload(); // 실패해도 지금 상태를 다시 보여 준다
      }
      setOpen("");
      return { text: done };
    });

  return (
    <section className="panel stack">
      <div className="field">
        <h1>게시 예약</h1>
        <p>승인한 릴스가 언제 올라가는지 보여 줘요.</p>
        {role === "ADMIN" && <small>시각을 바꾸면 Buffer 예약과 노션 카드를 함께 고쳐요.</small>}
      </div>
      {overview === undefined && <p>예약을 불러오고 있어요.</p>}
      {overview === null && <p>예약을 불러오지 못했어요. 잠시 뒤 저절로 다시 불러와요.</p>}
      {overview && !waiting.length && <p>예약된 릴스가 없어요.</p>}
      {groups.map(([title, about, works]) => (
        <div key={title + about} className="field">
          <h2>
            {title} <small>{about}</small>
          </h2>
          {works === cancelled && (
            <p>
              취소한 영상은 여기서 다시 예약할 수 없어요. 다시 올리는 방법은 팀에서 아직 정하지
              않았어요.
            </p>
          )}
          <ul className="bookings">
            {works.map((work) => (
              <Row
                key={work.run_id}
                work={work}
                admin={role === "ADMIN"}
                mode={
                  !work.cancelled && open.startsWith(`${work.run_id} `) ? open.split(" ")[1] : ""
                }
                setMode={(mode) => setOpen(mode && `${work.run_id} ${mode}`)}
                send={(...rest) => send(work, ...rest)}
              />
            ))}
          </ul>
        </div>
      ))}
    </section>
  );
}

function Row({
  work,
  admin,
  mode,
  setMode,
  send,
}: {
  work: Booked;
  admin: boolean;
  mode: string;
  setMode: (mode: string) => void;
  send: (what: "cancel" | "time", done: string, body?: object) => void;
}) {
  const { category, caption, publish_at: at, cancelled } = work;
  const name = `${category} (${label(work)})`;
  const late = new Date(at).getTime() <= Date.now();
  const state = cancelled
    ? "예약을 취소했어요"
    : work.requested_at
      ? "바로 게시를 요청해 확인 중이에요. 시각은 바꿀 수 없어요"
      : late
      ? "게시됐는지 확인하고 있어요"
      : `${part(at, { hour: "numeric", minute: "2-digit" })}에 올라가요`;

  function move(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const publish_at = `${new FormData(event.currentTarget).get("at")}:00+09:00`;
    send("time", `“${name}” 릴스를 ${spoken(publish_at)}에 올려요.`, { publish_at });
  }

  const target = (
    <p>
      <b>{name}</b> · {spoken(at)}
      {caption && ` · ${caption}`}
    </p>
  );
  const keep = (
    <button type="button" onClick={() => setMode("")}>
      그대로 두기
    </button>
  );
  return (
    <li className={`${work.speaker ?? ""} ${cancelled ? "off" : ""}`}>
      <div className="leaf">
        <small>{part(at, { month: "long" })}</small>
        <b>{part(at, { day: "numeric" }).replace("일", "")}</b>
        <small>{part(at, { weekday: "long" })}</small>
      </div>
      <div>
        <h3>{category}</h3>
        <p>
          {work.speaker && `${NAMES[work.speaker] ?? "마스터"} · `}
          {state}
        </p>
        <div className="which">
          {caption && <p>{caption}</p>}
          <small>{label(work)}</small>
        </div>
      </div>
      {admin && !cancelled && !late && !work.requested_at && !mode && (
        <div className="row">
          <button aria-label={`${name} 시각 바꾸기`} onClick={() => setMode("time")}>
            시각 바꾸기
          </button>
          <button aria-label={`${name} 예약 취소`} onClick={() => setMode("cancel")}>
            예약 취소
          </button>
        </div>
      )}
      {mode === "time" && (
        <form className="edit field" onSubmit={move}>
          {target}
          <label className="field">
            새 게시 시각 (한국 시각)
            <input
              type="datetime-local"
              name="at"
              required
              autoFocus
              defaultValue={toKorean(at)}
              min={toKorean(new Date(Date.now() + 3 * 60_000).toISOString())}
            />
          </label>
          <div className="row">
            {keep}
            <button className="primary">이 시각으로 바꾸기</button>
          </div>
        </form>
      )}
      {mode === "cancel" && (
        <div className="edit field">
          <h3>이 릴스를 올리지 않을까요?</h3>
          {target}
          <p>
            Buffer에서 예약을 지워요. 되돌릴 수 없고, 이 영상을 다시 예약하는 방법은 아직 없어요.
            시각만 바꾸려면 “시각 바꾸기”를 써 주세요. 만든 영상은 Drive에 남아요.
          </p>
          <div className="row">
            {keep}
            <button
              className="primary"
              onClick={() => send("cancel", `“${name}” 예약을 취소했어요.`)}
            >
              예약 취소하기
            </button>
          </div>
        </div>
      )}
    </li>
  );
}
