import { useEffect, useRef, useState } from "react";
import { api, ApiError, type Role } from "./api";

// 서버가 주는 값 (progress_api.py)
export type Work = {
  run_id: string;
  category: string;
  status: string;
  working: boolean;
  node: string | null;
  node_status: string | null;
  since: string;
  error: string | null;
  speaker: string | null;
  video_version: number | null;
  caption: string | null; // 승인한 게시 문구의 첫 줄
  publish_at: string | null;
  requested_at?: string | null; // 바로 올리기를 요청한 시각
  cancelled: boolean;
  published_at: string | null;
  permalink: string | null;
  updated_at: string;
};
type Queued = {
  topic_id: string;
  category: string;
  changed_at: string;
  state: "READY" | "UNKNOWN" | "FORBIDDEN" | "UNSAVED";
};
export type Overview = { runs: Work[]; queued: Queued[]; next_run_at: string | null };
type Step = { node: string; status: string; created_at: string; findings?: string[] };
// progress_api.py의 GET /progress/{run_id}/diagnosis. 팀장에게만 온다
type Evaluation = {
  document_id: string;
  version: number;
  evaluation_id: string;
  decision: "READY" | "REJECT" | "HOLD";
  release: "CLEAR" | "BLOCK";
  requests_resolved: boolean | null;
  facts_and_limits_preserved: boolean | null;
  new_errors: boolean | null;
  adopted: boolean | null;
  created_at: string;
};
type Diagnosis = {
  run_status: string;
  til_status: string | null;
  adoption_blocked: boolean;
  blocked: boolean;
  record: "OK" | "NONE" | "PARTIAL" | "MISMATCH";
  duplicate: boolean;
  evaluations: Evaluation[];
  rounds: { key: string; findings: string[] }[];
  stops: { node: string; kind: string; failed_at: string; resumed_at: string | null }[];
};
export type Place = "adoptions" | "selections" | "reviews" | "confirmations" | "recovery";

const STAGES = ["정제", "콘티", "영상", "예약", "게시"];
// 이름은 graph.py의 노드. 숫자는 STAGES의 순서다
const NODES: Record<string, [stage: number, doing: string]> = {
  A01: [0, "원문 확인"],
  P01: [0, "노트 정제"],
  P02: [0, "정제본 평가"],
  ADOPT: [0, "원문과 정제본 비교"],
  H00: [0, "TIL 확인"],
  P04: [1, "콘티 쓰기"],
  P05: [1, "마스터 콘티 쓰기"],
  E01: [1, "콘티 평가"],
  E02: [1, "점수 모으기"],
  H01: [1, "콘티 고르기"],
  CHECK: [1, "제작 전 확인"],
  M01: [2, "음성 만들기"],
  M02: [2, "화면과 자막 만들기"],
  M03: [2, "영상 만들기"],
  SHORTEN: [2, "콘티 줄이기"],
  H02: [2, "영상 확인"],
  S01: [3, "Drive에 영상 저장"],
  S02: [3, "노션 발행 카드 만들기"],
  CONFIRM: [3, "저장 결과 확인"],
  B01: [3, "Buffer에 예약"],
  LATER: [4, "게시 시각 기다리기"],
  V01: [4, "게시 확인"],
  F01: [4, "게시 결과 기록"],
  X01: [4, "게시되지 않은 이유 확인"],
  C01: [4, "만든 파일 정리"],
};
const STEP_STATUS: Record<string, string> = {
  STARTED: "시작",
  SUCCEEDED: "끝",
  FAILED: "실패",
  UNKNOWN: "결과 모름",
  WAITING: "답 기다림",
};
const DECISION = { READY: "통과", REJECT: "탈락", HOLD: "보류" };
const RESULT: Record<string, string> = { READY: "평가 통과", REJECT: "평가 탈락", HOLD: "평가 보류" };
const KIND: Record<string, string> = {
  TEMPORARY: "일시 오류",
  PERMANENT: "영구 실패",
  MANUAL: "사람 확인 필요",
  UNKNOWN: "분류하지 못한 오류",
};
const RECORD: Record<Diagnosis["record"], string> = {
  OK: "",
  NONE: "평가 기록이 없어요.",
  PARTIAL: "평가 기록은 있는데 걸린 점 기록이 일부 없어요.",
  MISMATCH: "판본이 맞지 않아 걸린 점을 붙이지 않았어요.",
};
const QUEUED: Record<Queued["state"], string> = {
  READY: "다음 자동 실행 때 정제를 시작해요",
  UNKNOWN: "비밀이나 개인정보를 확인하지 않아 시작하지 않아요",
  FORBIDDEN: "외부 AI에 보내지 않기로 해서 시작하지 않아요",
  UNSAVED: "파일이 아직 저장되지 않아 시작하지 않아요",
};
/** 더 할 일이 없는 노트인지. 취소한 예약은 서버에 확인 필요(MANUAL_REQUIRED)로 남는다. */
export const finished = (work: Work) =>
  work.cancelled || ["PUBLISHED", "DISCARDED", "COMPENSATED"].includes(work.status);

const at = (time: string) =>
  new Date(time).toLocaleString("ko-KR", {
    timeZone: "Asia/Seoul",
    month: "long",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  });

/** 사람이 할 일이 있는 화면. 없으면 undefined. */
export function place(work: Work): Place | undefined {
  if (work.working) return;
  if (work.status === "PENDING_APPROVAL") return "reviews";
  if (work.status === "PENDING_SELECT") return "selections";
  if (work.status === "HELD" && work.node === "H00") return "adoptions";
  if (work.status === "MANUAL_REQUIRED" && work.node === "CONFIRM") return "confirmations";
  if (!finished(work) && work.status !== "SCHEDULED") return "recovery";
}
const DO: Record<Place, string> = {
  adoptions: "TIL 확인하기",
  selections: "콘티 고르기",
  reviews: "영상 확인하기",
  confirmations: "저장 결과 확인하기",
  recovery: "멈춘 이유 보기",
};

function describe(work: Work) {
  const doing = NODES[work.node ?? ""]?.[1];
  if (work.status === "PUBLISHED")
    return `${at(work.published_at ?? work.updated_at)}에 올라갔어요`;
  if (work.cancelled) return "예약을 취소해서 올라가지 않아요";
  if (work.node === "P02" && !work.working && ["DISCARDED", "HELD"].includes(work.status))
    return "정제본이 평가를 통과하지 못했어요. 지나온 단계에서 이유를 보고, 고친 노트를 새 원문으로 올려 주세요";
  if (work.status === "DISCARDED") return "폐기했어요";
  if (work.error === "ScheduleExpired")
    return "게시 시각이 지나 예약하지 않았어요. 새 시각으로 다시 예약해야 해요";
  if (work.status === "COMPENSATED") return "예약을 취소하고 정리했어요";
  if (work.working) return `${doing ?? "시작"} 중 · ${at(work.since)}부터`;
  if (work.status === "SCHEDULED" && work.requested_at)
    return `${at(work.requested_at)}에 바로 게시를 요청했어요 · 게시 확인 중이에요`;
  if (work.status === "SCHEDULED" && work.publish_at) return `${at(work.publish_at)}에 올라가요`;
  if (work.status === "SCHEDULED") return "게시를 예약했어요";
  const todo = place(work);
  if (todo && todo !== "recovery") return `${doing ?? "확인"} 기다리는 중 · ${at(work.since)}부터`;
  if (work.status === "HELD")
    return "자료가 부족하거나 조건을 통과하지 못해 멈췄어요. 지나온 단계에서 이유를 볼 수 있어요";
  return `${doing ? `${doing}에서 ` : ""}멈췄어요 · ${at(work.since)}`;
}

/** 화면을 보는 동안 10초마다 다시 읽는다. 버튼을 누르는 일과 겹쳐도 되게 run을 쓰지 않는다. */
export function useOverview(on: boolean, denied: () => void) {
  // undefined는 아직 불러오지 못한 상태, null은 불러오지 못한 상태
  const [overview, setOverview] = useState<Overview | null>();
  const again = useRef(async () => {});
  useEffect(() => {
    if (!on) return;
    let live = true;
    async function read() {
      if (document.hidden) return;
      try {
        const found = await api<Overview>("GET", "/progress");
        if (live) setOverview(found);
      } catch (error) {
        if (!live) return;
        setOverview(null); // 옛 상태를 지금 상태처럼 남기지 않는다
        if (error instanceof ApiError && [401, 403].includes(error.status)) denied();
      }
    }
    again.current = read;
    read();
    const timer = setInterval(read, 10_000);
    document.addEventListener("visibilitychange", read);
    return () => {
      live = false;
      clearInterval(timer);
      document.removeEventListener("visibilitychange", read);
      setOverview(undefined);
    };
  }, [on]);
  return [overview, () => again.current()] as const;
}

export function ProgressBoard({
  overview,
  role,
  go,
}: {
  overview: Overview | null | undefined;
  role: Role;
  go: (to: Place, runId: string) => void;
}) {
  const runs = overview?.runs ?? [];
  // 팀원이 할 수 있는 일은 영상 확인뿐이다
  const mine = (work: Work) => place(work) === "reviews" || (role === "ADMIN" && !!place(work));
  const stopped = (work: Work) => place(work) === "recovery";
  const booked = (work: Work) => work.status === "SCHEDULED";
  const groups: [title: string, runs: Work[]][] = [
    ["지금 할 일", runs.filter(mine)],
    [
      "만들고 있어요",
      runs.filter((work) => !mine(work) && !stopped(work) && !finished(work) && !booked(work)),
    ],
    ["멈췄어요", runs.filter((work) => stopped(work) && !mine(work))],
    ["올라갈 릴스", runs.filter((work) => booked(work) && !finished(work))],
    ["끝난 노트", runs.filter(finished)],
  ];
  return (
    <section className="panel stack">
      <div className="field">
        <h1>진행 상황</h1>
        <p>
          {role === "ADMIN" ? "모든 노트가" : "내가 올린 노트가"} 지금 어느 단계인지 보여 줘요.
          {overview &&
            (overview.next_run_at
              ? ` 다음 자동 실행은 ${at(overview.next_run_at)}이에요.`
              : " 자동 실행은 꺼져 있어요.")}
        </p>
      </div>
      {overview === undefined && <p>진행 상황을 불러오고 있어요.</p>}
      {overview === null && <p>진행 상황을 불러오지 못했어요. 잠시 뒤 저절로 다시 불러와요.</p>}
      {overview && !runs.length && !overview.queued.length && (
        <p>아직 올린 노트가 없어요. TIL을 올리면 여기에 나와요.</p>
      )}
      {!!overview?.queued.length && (
        <div className="field">
          <h2>시작을 기다려요</h2>
          <ul>
            {overview.queued.map((one) => (
              <li key={one.topic_id} className="row">
                <span className="email">{one.category}</span>
                <small>{QUEUED[one.state]}</small>
              </li>
            ))}
          </ul>
        </div>
      )}
      {groups.map(
        ([title, found]) =>
          found.length > 0 && (
            <div key={title} className="field">
              <h2>{title}</h2>
              <ul>
                {found.map((work) => (
                  <Row
                    key={work.run_id}
                    work={work}
                    todo={mine(work) ? place(work) : undefined}
                    admin={role === "ADMIN"}
                    go={go}
                  />
                ))}
              </ul>
            </div>
          ),
      )}
    </section>
  );
}

function Row({
  work,
  todo,
  admin,
  go,
}: {
  work: Work;
  todo?: Place;
  admin: boolean;
  go: (to: Place, runId: string) => void;
}) {
  const stage = work.status === "PUBLISHED" ? STAGES.length : (NODES[work.node ?? ""]?.[0] ?? 0);
  const stopped = !work.working && place(work) === "recovery";
  return (
    <li className="field">
      <div className="row">
        <span className="email">{work.category}</span>
        {work.permalink && (
          <a href={work.permalink} target="_blank" rel="noreferrer">
            릴스 보기
          </a>
        )}
        {todo && (
          <button aria-label={`${work.category} ${DO[todo]}`} onClick={() => go(todo, work.run_id)}>
            {DO[todo]}
          </button>
        )}
      </div>
      <ol className="steps">
        {STAGES.map((name, index) => (
          <li
            key={name}
            className={index < stage ? "done" : index === stage ? (stopped ? "stop" : "now") : ""}
            aria-current={index === stage ? "step" : undefined}
          >
            {name}
          </li>
        ))}
      </ol>
      <small>{describe(work)}</small>
      <History work={work} admin={admin} />
    </li>
  );
}

function lasted(from: string, to: string | null) {
  const seconds = Math.max(0, Math.round(((to ? Date.parse(to) : Date.now()) - Date.parse(from)) / 1000));
  const minutes = Math.floor(seconds / 60);
  return `${minutes ? `${minutes}분 ` : ""}${seconds % 60}초`;
}

const said = (value: boolean | null) => (value === null ? "확인 못 함" : value ? "예" : "아니오");

function Why({ work, found }: { work: Work; found: Diagnosis }) {
  const note = found.blocked
    ? "원문을 지금 공유할 수 있는지 확인되지 않아 판본별 평가 사유와 비교 결과는 보여 주지 않아요."
    : found.evaluations.length || found.til_status
      ? RECORD[found.record]
      : "";
  // 끝난 실행은 언제까지 멈췄는지 알 근거가 없어 기간을 세지 않는다
  const over = finished({ ...work, status: found.run_status });
  return (
    <div className="diagnosis">
      {note && <p>{note}</p>}
      {found.duplicate && <p>같은 판의 평가가 두 번 이상 남아 있어요.</p>}
      <ul>
        {found.evaluations.map((one, index) => {
          const key = `${one.document_id}@${one.version}`;
          const lines = found.rounds.find((round) => round.key === key)?.findings;
          const compared = [
            one.requests_resolved,
            one.facts_and_limits_preserved,
            one.new_errors,
          ].some((value) => value !== null);
          return (
            <li key={one.evaluation_id}>
              <strong>
                {index + 1}차 평가 · {key} · {DECISION[one.decision]}
                {one.release === "BLOCK" && " · 공유 차단"}
              </strong>
              <small title={one.evaluation_id}>평가 {one.evaluation_id.slice(0, 8)}</small>
              {!!lines?.length && <small>걸린 점: {lines.join(" / ")}</small>}
              {compared && (
                <small>
                  앞 판과 비교 · 고칠 점 반영 {said(one.requests_resolved)} · 사실과 조건 보존{" "}
                  {said(one.facts_and_limits_preserved)} · 새 오류 {said(one.new_errors)}
                </small>
              )}
            </li>
          );
        })}
      </ul>
      {found.til_status && <p>최종 결과: {RESULT[found.til_status] ?? found.til_status}</p>}
      {found.adoption_blocked && <p>채택이 차단됐어요. 채택 단계의 걸린 점을 확인해 주세요.</p>}
      {found.stops.map((stop) => (
        <p key={`${stop.node} ${stop.failed_at}`}>
          {NODES[stop.node]?.[1] ?? stop.node} · {KIND[stop.kind]} · {at(stop.failed_at)}
          {stop.resumed_at
            ? `부터 ${lasted(stop.failed_at, stop.resumed_at)} 멈춘 뒤 다시 시작`
            : over
              ? "에 멈춤 · 재시작 기록 없음"
              : `부터 지금까지 ${lasted(stop.failed_at, null)}`}
        </p>
      ))}
      {!over && found.stops.some((stop) => !stop.resumed_at) && place(work) === "recovery" && (
        <p>이어 갈 수 있는지는 ‘멈춘 이유 보기’에서 확인해 주세요.</p>
      )}
    </div>
  );
}

function History({ work, admin }: { work: Work; admin: boolean }) {
  // undefined는 아직 열지 않은 상태, null은 불러오지 못한 상태
  const [steps, setSteps] = useState<Step[] | null>();
  const [open, setOpen] = useState(false);
  const [found, setFound] = useState<Diagnosis | null>();
  useEffect(() => {
    if (!open || !admin) return;
    let live = true;
    let latest = 0;
    let busy = false;
    // 실행 상태가 그대로여도 공유가 철회될 수 있어 10초마다 다시 읽고, 읽는 동안에는 앞 상세를 숨긴다
    function read() {
      const mine = ++latest;
      setFound(undefined);
      busy = !document.hidden;
      if (!busy) return;
      api<Diagnosis>("GET", `/progress/${encodeURIComponent(work.run_id)}/diagnosis`)
        .catch(() => null)
        .then((diagnosis) => {
          if (!live || mine !== latest) return;
          busy = false;
          setFound(diagnosis);
        });
    }
    read();
    const timer = setInterval(() => busy || read(), 10_000);
    document.addEventListener("visibilitychange", read);
    return () => {
      live = false;
      clearInterval(timer);
      document.removeEventListener("visibilitychange", read);
      setFound(undefined);
    };
  }, [open, admin, work.node, work.node_status, work.since]);
  useEffect(() => {
    if (!open) return;
    let live = true;
    api<Step[]>("GET", `/progress/${encodeURIComponent(work.run_id)}`).then(
      // 결과가 나온 단계의 시작 줄은 빼서 단계마다 한 줄만 남긴다
      (found) =>
        live &&
        setSteps(
          found.filter((one, n) => one.status !== "STARTED" || found[n + 1]?.node !== one.node),
        ),
      () => live && setSteps(null),
    );
    return () => {
      live = false;
    };
  }, [open, work.node, work.node_status, work.since]);
  return (
    <details onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary>지나온 단계</summary>
      {steps === undefined && <p>불러오고 있어요.</p>}
      {steps === null && <p>불러오지 못했어요. 닫았다가 다시 열어 주세요.</p>}
      {admin && found === undefined && <p>평가 진단을 불러오고 있어요.</p>}
      {admin && found && <Why work={work} found={found} />}
      {admin && found === null && <p>평가 진단을 불러오지 못했어요.</p>}
      <ol className="history">
        {steps?.map((step, index) => (
          <li key={index}>
            <span>{NODES[step.node]?.[1] ?? step.node}</span>
            <span>{STEP_STATUS[step.status] ?? step.status}</span>
            <time dateTime={step.created_at}>{at(step.created_at)}</time>
            {!!step.findings?.length && <small>걸린 점: {step.findings.join(" / ")}</small>}
          </li>
        ))}
      </ol>
      {work.error && <small>오류 종류: {work.error}</small>}
    </details>
  );
}
