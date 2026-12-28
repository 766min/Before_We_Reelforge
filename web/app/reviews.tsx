import { type FormEvent, useEffect, useRef, useState } from "react";
import { api, ApiError, type Notice, type Role, type Run } from "./api";

type Decision = "approve" | "redo_video" | "edit_conti" | "discard";
type Request = {
  request_id: string;
  qc: boolean;
  score_change: { before: number | null; after: number | null } | null;
  caption: string;
  channel_id: string;
  publish_at: string;
  publish_at_passed: boolean;
  can_retry: boolean;
  error: string;
};
// request가 없으면 사람이 볼 영상이 없는 상태다
type Review = { run_id: string; working: boolean; status: string; request: Request | null };

const DECISIONS: Record<Decision, string> = {
  approve: "승인하기",
  redo_video: "영상만 다시 만들기",
  edit_conti: "콘티를 고쳐 다시 만들기",
  discard: "폐기하기",
};
const WORKING = "답을 받아 처리하고 있어요. 영상을 다시 만들면 10분 넘게 걸려요.";
// 상태 이름은 graph.py의 run_status를 따른다
const STATUS: Record<string, string> = {
  SCHEDULED: "승인했고, 게시를 예약했어요.",
  PUBLISHED: "게시까지 끝났어요.",
  DISCARDED: "영상을 폐기했어요.",
  PENDING_SELECT: "팀장이 콘티를 다시 골라야 해요.",
};
const DONE = ["SCHEDULED", "PUBLISHED", "DISCARDED"];
const state = (found: Review) =>
  found.working ? WORKING : (STATUS[found.status] ?? "처리하다 멈췄어요. 팀장이 확인해야 해요.");

/** 화면의 시각 칸은 시간대를 모른다. 보여 줄 때도 보낼 때도 한국 시각으로 맞춘다. */
const toKorean = (at: string) =>
  new Date(at).toLocaleString("sv-SE", { timeZone: "Asia/Seoul" }).slice(0, 16).replace(" ", "T");

export function Reviews({ role, busy, run }: { role: Role; busy: boolean; run: Run }) {
  // undefined는 아직 불러오지 못한 상태, null은 서버에 붙이지 않은 상태
  const [reviews, setReviews] = useState<Review[] | null>();

  const load = () =>
    run(async () => {
      try {
        setReviews(await api<Review[]>("GET", "/reviews"));
      } catch (error) {
        setReviews(error instanceof ApiError && error.status === 404 ? null : undefined);
        if (!(error instanceof ApiError && error.status === 404)) throw error;
      }
    });
  const opened = useRef(false);
  useEffect(() => {
    // 로그인을 확인하는 동안에는 run이 새 일을 받지 않아, 끝난 뒤에 처음 한 번만 불러온다
    if (busy || opened.current) return;
    opened.current = true;
    load();
  }, [busy]);

  const replace = (found: Review) =>
    setReviews((rows) => rows?.map((row) => (row.run_id === found.run_id ? found : row)));

  async function reload(runId: string): Promise<Review> {
    try {
      const found = await api<Review>("GET", `/reviews/${encodeURIComponent(runId)}`);
      replace(found);
      return found;
    } catch (error) {
      // 다시 불러오기 전에는 같은 답을 또 보낼 수 없게 목록을 지운다
      setReviews(undefined);
      throw error;
    }
  }

  async function send(runId: string, body: { request_id: string }): Promise<Notice> {
    let found: Review;
    try {
      found = await api<Review>("POST", `/reviews/${encodeURIComponent(runId)}`, body);
      replace(found);
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
      if (error.status === 409) await reload(runId);
      // 답을 못 받았거나 서버 오류면 저장됐을 수도 있어 지금 상태를 보고 알린다
      if (error.status > 0 && error.status < 500) throw error;
      found = await reload(runId);
    }
    if (!found.working && found.request?.request_id === body.request_id) {
      const why = found.request.error || "답이 저장되지 않았어요. 다시 보내 주세요.";
      return { text: why, error: true };
    }
    if (!found.working && found.request) return { text: "처리했어요. 새 영상을 확인해 주세요." };
    return { text: state(found), error: !found.working && !DONE.includes(found.status) };
  }

  return (
    <section className="panel stack">
      <div className="field">
        <h1>영상 확인</h1>
        <p>완성된 영상을 보고 게시할지 정해요.</p>
      </div>
      {reviews === null && <p>아직 서버에 연결되지 않아 쓸 수 없어요.</p>}
      {reviews === undefined && (
        <p>{busy ? "영상을 불러오고 있어요." : "영상 목록을 불러오지 못했어요."}</p>
      )}
      {reviews?.length === 0 && <p>확인할 영상이 없어요.</p>}
      {!!reviews?.length && (
        <ul>
          {reviews.map((found) =>
            found.request && !found.working ? (
              // 영상이 바뀌면 새로 그려 앞 영상에 쓴 답이 남지 않게 한다
              <Card
                key={found.request.request_id}
                runId={found.run_id}
                asked={found.request}
                role={role}
                send={(body) => run(() => send(found.run_id, body))}
              />
            ) : (
              <li key={found.run_id} className="row">
                <span className="email">{state(found)}</span>
                {found.working && (
                  <button onClick={() => run(async () => void (await reload(found.run_id)))}>
                    지금 상태 보기
                  </button>
                )}
              </li>
            ),
          )}
        </ul>
      )}
      {reviews !== null && <button onClick={load}>목록 다시 불러오기</button>}
    </section>
  );
}

function Card({
  runId,
  asked,
  role,
  send,
}: {
  runId: string;
  asked: Request;
  role: Role;
  send: (body: { request_id: string; decision: Decision }) => void;
}) {
  const [decision, setDecision] = useState<Decision>("approve");
  const [broken, setBroken] = useState(false);
  const approves = decision === "approve";
  const choices: Decision[] =
    role === "ADMIN"
      ? ["approve", ...(asked.can_retry ? (["redo_video", "edit_conti"] as const) : []), "discard"]
      : ["approve"];

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    send({
      request_id: asked.request_id,
      decision,
      ...(approves
        ? { publish_at: `${form.get("publish_at")}:00+09:00` }
        : { feedback: String(form.get("feedback")) }),
    });
  }

  const video = `/reviews/${encodeURIComponent(runId)}/video?request_id=${encodeURIComponent(asked.request_id)}`;
  return (
    <li>
      <form className="review" onSubmit={submit}>
        <video
          controls
          preload="metadata"
          aria-label="완성된 영상"
          src={video}
          onError={() => setBroken(true)}
        />
        <div className="stack">
          <div className="field">
            <h2>게시할 글</h2>
            <p className="caption">{asked.caption}</p>
            <small>게시할 채널: {asked.channel_id}</small>
            {asked.score_change && (
              <small>
                고친 콘티의 점수: {asked.score_change.before ?? "없음"} →{" "}
                {asked.score_change.after ?? "없음"}
              </small>
            )}
          </div>
          {broken && <p>영상을 불러오지 못해 승인할 수 없어요. 목록을 다시 불러와 주세요.</p>}
          {!asked.qc && <p>품질 검사를 통과하지 못해 승인할 수 없어요.</p>}
          {choices.length > 1 && (
            <label className="field">
              어떻게 할까요?
              <select
                value={decision}
                onChange={(event) => setDecision(event.target.value as Decision)}
              >
                {choices.map((name) => (
                  <option key={name} value={name}>
                    {DECISIONS[name]}
                  </option>
                ))}
              </select>
            </label>
          )}
          {approves ? (
            <label className="field">
              게시 시각 (한국 시각)
              <input
                key="publish_at"
                type="datetime-local"
                name="publish_at"
                required
                defaultValue={asked.publish_at_passed ? "" : toKorean(asked.publish_at)}
              />
            </label>
          ) : (
            <label className="field">
              이유
              <textarea key="feedback" name="feedback" required maxLength={2000} rows={3} />
            </label>
          )}
          <button className="primary" disabled={approves && (broken || !asked.qc)}>
            {DECISIONS[decision]}
          </button>
        </div>
      </form>
    </li>
  );
}
