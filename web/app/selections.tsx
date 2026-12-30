import { type FormEvent, type ReactNode, useEffect, useState } from "react";
import { api, type Run } from "./api";
import { type Answer, Waiting } from "./waiting";

type Decision = "select" | "regenerate" | "reevaluate" | "discard";
type Request = {
  request_id: string;
  reason: string;
  held_id: string;
  choices: string[];
  override: boolean;
  can_regenerate: boolean;
  error: string;
};
const guidance = new Map([
  ["INVALID_RECORD", "콘티 저장 정보가 불완전해요. 저장 상태와 TIL 판본을 확인해 주세요."],
  ["RECORD_MISMATCH", "파일 정보가 저장 기록과 달라요. 콘티 판본과 파일을 대조해 주세요."],
  ["EVALUATION_CHANGED", "최신 평가가 화면의 평가와 달라요. 최신 평가 이력을 확인해 주세요."],
  ["EVALUATION_UNVERIFIED", "평가 확인 조건을 충족하지 못했어요. 평가 기록과 필수 검사를 확인해 주세요."],
]);

type Candidate = {
  key: string;
  score: number | null;
  release_reason?: string | null;
  release: "CLEAR" | "BLOCK" | "UNKNOWN" | null;
  // 저장한 콘티를 읽지 못했으면 null
  board: {
    speaker_id: string;
    title: string;
    caption: string;
    scenes: { scene_id: string; narration: string; subtitle: string }[];
  } | null;
  findings: { scene_id: string | null; description: string; suggestion: string }[];
};

// 이유 이름은 graph.py의 next_action을 따른다
const REASONS: Record<string, string> = {
  HUMAN_SELECT: "최고점이 같거나 고친 콘티가 떨어져서, 자동으로 한 편을 정하지 못했어요.",
  // 미달작으로 영상을 만들어도 되는지 팀이 정하지 않아 graph.py의 CHECK가 막는다
  HUMAN_REVIEW_REQUIRED:
    "마스터 콘티까지 기준을 넘지 못했어요. 현재 평가로는 콘티를 골라도 영상 제작으로 넘어가지 않아요.",
  EDIT_ON_HOLD: "고친 콘티를 평가할 자료가 부족해요.",
  OVER_LIMIT: "평가 횟수를 넘은 재평가가 들어왔어요.",
};
const DECISIONS: Record<Decision, string> = {
  select: "이 콘티로 영상 만들기",
  regenerate: "콘티를 모두 새로 쓰기",
  reevaluate: "자료를 채웠으니 다시 평가하기",
  discard: "폐기하기",
};
const SPEAKERS: Record<string, string> = {
  ieum: "이음",
  suseong: "수성",
  doldori: "돌돌이",
  master: "마스터",
};
const STATUS = {
  PENDING_APPROVAL: "콘티를 골랐고 영상도 만들었어요. 영상 확인에서 봐 주세요.",
  DISCARDED: "콘티를 폐기했어요.",
  HELD: "자료가 부족하거나 제작 전 확인을 통과하지 못해, 영상을 만들지 않고 멈췄어요.",
};

export function Selections({ busy, run }: { busy: boolean; run: Run }) {
  return (
    <Waiting<Request>
      path="/admin/selections"
      title="콘티 고르기"
      about="자동으로 정하지 못한 콘티를 비교해서 골라요."
      empty="고를 콘티가 없어요."
      status={STATUS}
      done={["PENDING_APPROVAL", "DISCARDED"]}
      busy={busy}
      run={run}
      card={(runId, asked, send) => <Card runId={runId} asked={asked} send={send} />}
    />
  );
}

function Card({
  runId,
  asked,
  send,
}: {
  runId: string;
  asked: Request;
  send: (body: Answer) => void;
}) {
  const { request_id, choices, override } = asked;
  const options: Decision[] = [
    ...(choices.length ? (["select"] as const) : []),
    ...(asked.can_regenerate ? (["regenerate"] as const) : []),
    ...(asked.held_id ? (["reevaluate"] as const) : []),
    "discard",
  ];
  // undefined는 불러오는 중, null은 불러오지 못한 상태
  const [boards, setBoards] = useState<Candidate[] | null>();
  const [picked, setPicked] = useState("");
  const [decision, setDecision] = useState(options[0]);

  async function load() {
    setBoards(undefined);
    const path = `/admin/selections/${encodeURIComponent(runId)}/storyboards`;
    try {
      setBoards(await api("GET", `${path}?request_id=${encodeURIComponent(request_id)}`));
    } catch {
      setBoards(null);
    }
  }
  useEffect(() => {
    load(); // 돌려준 값을 React가 정리 함수로 부르므로 감싼다
  }, []);

  // 공유 확인(CLEAR)이 끝나지 않은 콘티도 제작 전 확인에서 막힌다 (docs/schema.md)
  const chosen = boards?.find((found) => found.key === picked);
  const blocked = override || (chosen && chosen.release !== "CLEAR");
  const label = (name: Decision) =>
    blocked && name === "select" ? "이 콘티로 정하기 (현재 제작 불가)" : DECISIONS[name];

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const feedback = String(new FormData(event.currentTarget).get("feedback"));
    const target = decision === "select" ? { selected_id: picked } : {};
    send({ request_id, decision, feedback, ...target });
  }

  return (
    <form className="stack" onSubmit={submit}>
      <p>{REASONS[asked.reason] ?? asked.reason}</p>
      {boards === undefined && <p>콘티를 불러오고 있어요.</p>}
      {boards === null && (
        <div className="row">
          <span className="email">콘티를 불러오지 못했어요.</span>
          <button type="button" onClick={load}>
            콘티 다시 불러오기
          </button>
        </div>
      )}
      {!!boards && (
        <div className="boards">
          {boards.map((found) => (
            <Board
              key={found.key}
              found={found}
              held={found.key === asked.held_id}
              pick={
                choices.includes(found.key) && (
                  <label className="choice">
                    <input
                      type="radio"
                      name="picked"
                      disabled={!found.board}
                      checked={picked === found.key}
                      onChange={() => {
                        setPicked(found.key);
                        setDecision("select");
                      }}
                    />
                    이 콘티 고르기
                  </label>
                )
              }
            />
          ))}
        </div>
      )}
      <fieldset className="field">
        <legend>어떻게 할까요?</legend>
        <span className="pills">
          {options.map((name) => (
            <label key={name}>
              <input
                type="radio"
                name="decision"
                checked={decision === name}
                onChange={() => setDecision(name)}
              />
              {label(name)}
            </label>
          ))}
        </span>
      </fieldset>
      <label className="field">
        {override ? "이유" : "의견 (안 적어도 돼요)"}
        <textarea name="feedback" required={override} maxLength={2000} rows={3} />
      </label>
      <button className="primary" disabled={decision === "select" && !picked}>
        {label(decision)}
      </button>
    </form>
  );
}

function Board({ found, held, pick }: { found: Candidate; held: boolean; pick: ReactNode }) {
  const { board } = found;
  return (
    <article className={`board field ${board?.speaker_id ?? ""}`}>
      <div className="row">
        <strong className="tag">
          {board ? (SPEAKERS[board.speaker_id] ?? board.speaker_id) : "읽지 못한 콘티"}
        </strong>
        <strong className="score">{found.score === null ? "점수 없음" : `${found.score}점`}</strong>
      </div>
      {!pick && <small>{held ? "자료가 부족해 보류됐어요" : "이번에는 고를 수 없어요"}</small>}
      {found.release === "BLOCK" && (
        <small>공유가 금지된 콘티예요. 공유 금지 기록을 확인해 주세요. 이 상태에서는 영상 제작이 차단돼요.</small>
      )}
      {(found.release === "UNKNOWN" || found.release === null) && (
        <small>
          {guidance.get(found.release_reason ?? "") ??
            "공유 가능 여부를 확인할 수 없어요. TIL 공유 설정과 콘티 파일 접근 권한을 확인해 주세요."}{" "}
          이 상태에서는 영상 제작이 차단돼요.
        </small>
      )}
      {board ? (
        <>
          <h2>{board.title}</h2>
          <ol className="scenes">
            {board.scenes.map((scene) => (
              <li key={scene.scene_id}>
                {scene.narration}
                <br />
                <small>
                  자막: {scene.subtitle}
                </small>
              </li>
            ))}
          </ol>
          <details>
            <summary>게시할 글</summary>
            <p className="caption">{board.caption}</p>
          </details>
        </>
      ) : (
        <p>내용을 볼 수 없어 고를 수 없어요. 목록을 다시 불러와 주세요.</p>
      )}
      {!!found.findings.length && (
        <details>
          <summary>평가에서 나온 고칠 점 {found.findings.length}개</summary>
          <ul>
            {found.findings.map((each, index) => (
              <li key={index}>
                {each.scene_id && `${each.scene_id.slice(1)}번째 장면: `}
                {each.description}
                <br />
                <small>고치는 방법: {each.suggestion}</small>
              </li>
            ))}
          </ul>
        </details>
      )}
      {pick}
    </article>
  );
}
