import { type FormEvent, useState } from "react";
import type { Run } from "./api";
import { type Answer, Waiting } from "./waiting";

// 서버가 주는 확인 요청 (confirm_api.py의 SHOWN)
type Request = { request_id: string; node: string; reason: string; needs: string; error: string };

// graph.py의 CONFIRM_IDS
const NODES: Record<string, string> = {
  S01: "Drive에 영상 저장",
  S02: "노션 발행 카드 만들기",
  F01: "게시 결과 기록",
  C01: "만든 파일 정리",
};
const IDS: Record<string, { label: string; pattern: string }> = {
  drive_file_id: { label: "Drive 파일 ID (주소가 아닌 ID)", pattern: "[A-Za-z0-9_\\-]+" },
  notion_id: { label: "노션 문서 ID", pattern: "\\S+" },
};
const STATUS = {
  SCHEDULED: "확인 내용을 저장했고 게시가 예약돼 있어요.",
  PUBLISHING: "확인 내용을 저장했고 게시를 확인하고 있어요.",
  PUBLISHED: "확인 내용을 저장했고 게시까지 끝났어요.",
  COMPENSATED: "확인 내용을 저장했고 정리가 끝났어요.",
  PENDING_APPROVAL: "확인 내용을 저장했어요. 영상 확인에서 다시 승인해 주세요.",
  MANUAL_REQUIRED: "아직 사람이 확인해야 해요. 실행 복구에서 진단해 주세요.",
};

export function Confirmations({ busy, run }: { busy: boolean; run: Run }) {
  return (
    <Waiting<Request>
      path="/admin/confirmations"
      title="저장 결과 확인"
      about="외부 서비스의 결과를 알 수 없어 멈춘 작업이에요. 직접 확인한 결과만 보내 주세요."
      empty="확인할 작업이 없어요."
      status={STATUS}
      done={["SCHEDULED", "PUBLISHING", "PUBLISHED", "COMPENSATED", "PENDING_APPROVAL"]}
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
  const [decision, setDecision] = useState<"done" | "not_done">();
  const [feedback, setFeedback] = useState("");
  const [externalId, setExternalId] = useState("");
  const [checked, setChecked] = useState(false);
  const { request_id, needs } = asked;
  const id = IDS[needs];
  const unknown = !!needs && !id; // 화면이 모르는 확인 항목은 완료로 답하지 않는다
  const wantsId = decision === "done" && !!id;
  const ready = !!decision && checked && !!feedback.trim() && (!wantsId || !!externalId);

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!ready) return;
    send({ request_id, decision, feedback, ...(wantsId ? { [needs]: externalId } : {}) });
  }

  return (
    <form className="stack" onSubmit={submit}>
      <div className="field">
        <h2>{NODES[asked.node] ?? asked.node}</h2>
        <small>실행 ID: {runId}</small>
        <p>{asked.reason}</p>
        {asked.error && <p>{asked.error}</p>}
      </div>
      <fieldset className="field">
        <legend>확인한 결과</legend>
        <label className="choice">
          <input
            type="radio"
            name={`decision-${request_id}`}
            disabled={unknown}
            checked={decision === "done"}
            onChange={() => {
              setDecision("done");
              setChecked(false);
            }}
          />
          완료된 것을 확인했어요
        </label>
        <label className="choice">
          <input
            type="radio"
            name={`decision-${request_id}`}
            checked={decision === "not_done"}
            onChange={() => {
              setDecision("not_done");
              setChecked(false);
            }}
          />
          처리되지 않았어요 (이 단계를 다시 실행해요)
        </label>
        <small>확실하지 않으면 보내지 마세요. 잘못 답하면 같은 작업이 두 번 될 수 있어요.</small>
      </fieldset>
      {wantsId && (
        <label className="field">
          {id.label}
          <input
            className="wide"
            required
            maxLength={256}
            pattern={id.pattern}
            value={externalId}
            onChange={(event) => {
              const next = event.target.value.trim();
              if (next === externalId) return;
              setExternalId(next);
              setChecked(false);
            }}
          />
        </label>
      )}
      <label className="field">
        무엇을 보고 확인했나요?
        <textarea
          required
          maxLength={2000}
          rows={3}
          value={feedback}
          onChange={(event) => setFeedback(event.target.value)}
        />
      </label>
      <label className="choice">
        <input
          type="checkbox"
          checked={checked}
          onChange={(event) => setChecked(event.target.checked)}
        />
        외부 서비스에서 직접 확인했어요
      </label>
      <button className="primary" disabled={!ready}>
        확인 결과 보내기
      </button>
    </form>
  );
}
