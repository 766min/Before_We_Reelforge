import { type FormEvent, useState } from "react";
import { api, ApiError, type Notice, type Run } from "./api";

type Decision = "approve" | "reject";
/** 답을 기다리는 TIL 확인 요청(H00). 이름과 뜻은 graph.py의 check_til을 따른다. */
export type Asked = { request_id: string; reason: string; normalized_ref: string };

const DECISIONS: Record<Decision, string> = { approve: "승인하기", reject: "반려하기" };
// 답한 뒤의 실행 상태(graph.py의 run_status)마다 보여 줄 말. 없는 상태는 멈춘 것으로 알린다
const DONE: Record<Decision, Record<string, string>> = {
  approve: {
    PENDING_SELECT: "승인했어요. 이제 콘티를 골라 주세요.",
    PENDING_APPROVAL: "승인했고 영상도 만들었어요. 영상 확인에서 봐 주세요.",
  },
  reject: { DISCARDED: "반려했어요. 이 작업은 끝났어요." },
};

/** 정제한 TIL 하나를 써도 되는지 답한다. 요청이 바뀌면 request_id를 key로 줘서 새로 그린다. */
export function Adoption({ runId, asked, run }: { runId: string; asked: Asked; run: Run }) {
  const [decision, setDecision] = useState<Decision>();
  const [feedback, setFeedback] = useState("");
  const [closed, setClosed] = useState(""); // 같은 요청에 다시 답할 수 없게 된 이유

  async function send(decision: Decision): Promise<Notice> {
    const end = (text: string, error = false) => {
      setClosed(text);
      return { text, error };
    };
    const body = { request_id: asked.request_id, decision, feedback };
    const path = `/admin/til-adoptions/${encodeURIComponent(runId)}`;
    try {
      const { run_status } = await api<{ run_status: string }>("POST", path, body);
      const text = DONE[decision][run_status];
      return text
        ? end(text)
        : end("답은 저장했지만 다음 단계로 가지 못하고 멈췄어요. 작업 상태를 확인해 주세요.", true);
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
      if (error.status === 409) {
        return end("이미 답했거나 내용이 바뀐 요청이에요. 최신 요청을 확인해 주세요.", true);
      }
      // 답을 못 받았거나 서버 오류면 저장됐을 수도 있다. 그 밖의 4xx는 저장하지 않고 거절한 것이다
      if (error.status > 0 && error.status < 500) throw error;
      return end("답이 저장됐는지 알 수 없어요. 작업 상태를 먼저 확인해 주세요.", true);
    }
  }

  if (closed) return <p>{closed}</p>;

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (decision) run(() => send(decision));
  }

  return (
    <form className="stack" onSubmit={submit}>
      <div className="field">
        <h2>{asked.normalized_ref}</h2>
        <p>{asked.reason}</p>
      </div>
      <fieldset className="field">
        <legend>이 TIL로 콘티를 만들까요?</legend>
        {(["approve", "reject"] as const).map((name) => (
          <label key={name} className="choice">
            <input
              type="radio"
              name="decision"
              checked={decision === name}
              onChange={() => setDecision(name)}
            />
            {name === "approve" ? "네, 이 TIL을 써요" : "아니요, 여기서 끝내요"}
          </label>
        ))}
      </fieldset>
      <label className="field">
        {decision === "reject" ? "반려 이유" : "의견 (안 적어도 돼요)"}
        <textarea
          value={feedback}
          maxLength={2000}
          rows={3}
          onChange={(event) => setFeedback(event.target.value)}
        />
      </label>
      <button
        className="primary"
        disabled={!decision || (decision === "reject" && !feedback.trim())}
      >
        {decision ? DECISIONS[decision] : "답을 골라 주세요"}
      </button>
    </form>
  );
}
