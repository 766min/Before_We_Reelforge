import { type FormEvent, useState } from "react";
import type { Role, Run } from "./api";
import { type Answer, Waiting } from "./waiting";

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
const DECISIONS: Record<Decision, string> = {
  approve: "승인하기",
  redo_video: "영상만 다시 만들기",
  edit_conti: "콘티를 고쳐 다시 만들기",
  discard: "폐기하기",
};
const SOON = [
  ["", "직접 정하기"],
  ["asap", "바로 올리기 (승인하면 바로 게시)"],
  ["5", "5분 뒤"],
  ["10", "10분 뒤"],
];
const STATUS = {
  SCHEDULED: "승인했고 Buffer에 넘겼어요. 게시 상황은 진행 상황에서 볼 수 있어요.",
  PUBLISHED: "게시까지 끝났어요.",
  DISCARDED: "영상을 폐기했어요.",
  PENDING_SELECT: "팀장이 콘티를 다시 골라야 해요.",
};

/** 화면의 시각 칸은 시간대를 모른다. 보여 줄 때도 보낼 때도 한국 시각으로 맞춘다. */
export const toKorean = (at: string) =>
  new Date(at).toLocaleString("sv-SE", { timeZone: "Asia/Seoul" }).slice(0, 16).replace(" ", "T");

export function Reviews({ role, busy, run }: { role: Role; busy: boolean; run: Run }) {
  return (
    <Waiting<Request>
      path="/reviews"
      title="영상 확인"
      about="완성된 영상을 보고 게시할지 정해요."
      empty="확인할 영상이 없어요."
      status={STATUS}
      busy={busy}
      run={run}
      card={(runId, asked, send) => <Card runId={runId} asked={asked} role={role} send={send} />}
    />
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
  send: (body: Answer) => void;
}) {
  const [decision, setDecision] = useState<Decision>("approve");
  const [minutes, setMinutes] = useState(""); // 빈 값이면 시각을 직접 정한다
  // 빠른 선택을 골랐다가 돌아와도 직접 정한 시각이 남게 한다
  const [publishAt, setPublishAt] = useState(
    asked.publish_at_passed ? "" : toKorean(asked.publish_at),
  );
  const [load, setLoad] = useState<"loading" | "ready" | "error">("loading");
  const approves = decision === "approve";
  const choices: Decision[] =
    role === "ADMIN"
      ? ["approve", ...(asked.can_retry ? (["redo_video", "edit_conti"] as const) : []), "discard"]
      : ["approve"];

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (approves && (load !== "ready" || !asked.qc)) return;
    const form = new FormData(event.currentTarget);
    send({
      request_id: asked.request_id,
      decision,
      ...(approves
        ? {
            publish_at: minutes === "asap" ? "asap" : minutes
              ? new Date(Date.now() + Number(minutes) * 60_000).toISOString()
              : `${publishAt}:00+09:00`,
          }
        : { feedback: String(form.get("feedback")) }),
    });
  }

  const video = `/reviews/${encodeURIComponent(runId)}/video?request_id=${encodeURIComponent(asked.request_id)}`;
  return (
    <form className="review" onSubmit={submit}>
      <video
        controls
        preload="auto"
        aria-label="완성된 영상"
        src={video}
        onLoadedData={() => setLoad("ready")}
        onEmptied={() => setLoad("loading")}
        onError={() => setLoad("error")}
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
        {load === "error" && (
          <p>영상을 불러오지 못해 승인할 수 없어요. 목록을 다시 불러와 주세요.</p>
        )}
        {!asked.qc && <p>품질 검사를 통과하지 못해 승인할 수 없어요.</p>}
        {choices.length > 1 && (
          <fieldset>
            <legend>어떻게 할까요?</legend>
            <div className="pills">
              {choices.map((name) => (
                <label key={name}>
                  <input
                    type="radio"
                    name="decision"
                    checked={decision === name}
                    onChange={() => setDecision(name)}
                  />
                  {DECISIONS[name]}
                </label>
              ))}
            </div>
          </fieldset>
        )}
        {approves && (
          <fieldset>
            <legend>언제 올릴까요?</legend>
            <div className="pills">
              {SOON.map(([value, name]) => (
                <label key={name}>
                  <input
                    type="radio"
                    name="minutes"
                    checked={minutes === value}
                    onChange={() => setMinutes(value)}
                  />
                  {name}
                </label>
              ))}
            </div>
          </fieldset>
        )}
        {approves && !minutes && (
          <label className="field">
            게시 시각 (한국 시각)
            <input
              type="datetime-local"
              required
              value={publishAt}
              onChange={(event) => setPublishAt(event.target.value)}
            />
          </label>
        )}
        {decision === "redo_video" && (
          <p>
            콘티와 음성 설정이 같으면 음성은 그대로 쓰고 영상만 새로 만들어요. 바뀌었거나 음성
            파일을 확인할 수 없으면 해당 음성은 다시 합성해요.
          </p>
        )}
        {!approves && (
          <label className="field">
            이유
            <textarea key="feedback" name="feedback" required maxLength={2000} rows={3} />
          </label>
        )}
        <button className="primary" disabled={approves && (load !== "ready" || !asked.qc)}>
          {DECISIONS[decision]}
        </button>
      </div>
    </form>
  );
}
