import { type FormEvent, useEffect, useState } from "react";
import { api, ApiError, type Notice, type Run } from "./api";

type Decision = "approve" | "reject";
type AdoptionResult = { run_status: string; adoption_saved?: boolean; working?: boolean };
// 답을 기다리는 TIL 확인 요청(H00). 두 값은 adoption_view.py가 준다
type Asked = { run_id: string; request_id: string; reason: string; normalized_ref: string };
type Texts = { request_id: string; originals: { name: string; text: string }[]; refined: string };

const PATH = "/admin/til-adoptions";

const DECISIONS: Record<Decision, string> = { approve: "승인하기", reject: "반려하기" };
// 답한 뒤의 실행 상태(graph.py의 run_status)마다 보여 줄 말. 없는 상태는 멈춘 것으로 알린다
const DONE: Record<Decision, Record<string, string>> = {
  approve: {
    PENDING_SELECT: "승인했어요. 이제 콘티를 골라 주세요.",
    PENDING_APPROVAL: "승인했고 영상도 만들었어요. 영상 확인에서 봐 주세요.",
  },
  reject: { DISCARDED: "반려했어요. 이 작업은 끝났어요." },
};

export function Adoptions({ busy, run }: { busy: boolean; run: Run }) {
  // undefined는 아직 불러오지 못한 상태, null은 서버에 붙이지 않은 상태
  const [rows, setRows] = useState<Asked[] | null>();

  const load = () =>
    run(async () => {
      setRows(undefined); // 결과를 모르는 답도 최신 목록에서 다시 확인하게 지우고 새로 그린다
      try {
        setRows(await api<Asked[]>("GET", PATH));
      } catch (error) {
        if (!(error instanceof ApiError && error.status === 404)) throw error;
        setRows(null);
      }
    });
  useEffect(() => {
    load();
  }, []);

  return (
    <section className="panel stack">
      <div className="field">
        <h1>TIL 확인</h1>
        <p>자동으로 정하지 못한 정제본을 원문과 비교해서 쓸지 정해요.</p>
      </div>
      {rows === null && <p>아직 서버에 연결되지 않아 쓸 수 없어요.</p>}
      {rows === undefined && (
        <p>{busy ? "목록을 불러오고 있어요." : "목록을 불러오지 못했어요."}</p>
      )}
      {rows?.length === 0 && <p>확인할 TIL이 없어요.</p>}
      {rows?.map((asked) => <Adoption key={asked.request_id} asked={asked} run={run} />)}
      {rows !== null && <button onClick={load}>목록 다시 불러오기</button>}
    </section>
  );
}

function Adoption({ asked, run }: { asked: Asked; run: Run }) {
  const path = `${PATH}/${encodeURIComponent(asked.run_id)}`;
  // undefined는 아직 열지 않은 상태, null은 불러오지 못한 상태
  const [texts, setTexts] = useState<Texts | null>();
  const [decision, setDecision] = useState<Decision>();
  const [feedback, setFeedback] = useState("");
  const [closed, setClosed] = useState(""); // 같은 요청에 다시 답할 수 없게 된 이유

  function end(text: string, error = false): Notice {
    setClosed(text);
    return { text, error };
  }

  const open = () =>
    run(async () => {
      try {
        const found = await api<Texts>("GET", `${path}/texts`);
        if (found.request_id !== asked.request_id) {
          return end("내용이 바뀐 요청이에요. 목록을 다시 불러와 주세요.", true);
        }
        setTexts(found);
      } catch (error) {
        setTexts(null);
        throw error;
      }
    });

  async function send(decision: Decision): Promise<Notice> {
    const recovery = `‘실행 복구’에서 실행 ID ${asked.run_id}로 상태를 확인해 주세요.`;
    const body = { request_id: asked.request_id, decision, feedback };
    try {
      const { run_status, adoption_saved, working } = await api<AdoptionResult>("POST", path, body);
      if (decision === "approve" && adoption_saved === true) {
        if (run_status === "DRAFT" && working === true) {
          return end(`승인을 저장했어요. 제작 중이에요. ${recovery}`);
        }
        if (working === false && (run_status === "FAILED" || run_status === "MANUAL_REQUIRED")) {
          return end(`승인은 저장됐지만 제작이 멈췄어요. ${recovery}`, true);
        }
      }
      if (run_status === "DRAFT") {
        return end(`답이 저장됐는지 알 수 없어요. ${recovery}`, true);
      }
      const text = DONE[decision][run_status];
      return text
        ? end(text)
        : end(`답은 저장했지만 다음 단계로 가지 못하고 멈췄어요. ${recovery}`, true);
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
      if (error.status === 409) {
        return end("이미 답했거나 내용이 바뀐 요청이에요. 최신 요청을 확인해 주세요.", true);
      }
      // 답을 못 받았거나 서버 오류면 저장됐을 수도 있다. 그 밖의 4xx는 저장하지 않고 거절한 것이다
      if (error.status > 0 && error.status < 500) throw error;
      return end(`답이 저장됐는지 알 수 없어요. ${recovery}`, true);
    }
  }

  if (closed) return <p>{closed}</p>;

  // 비교할 글을 보지 못한 채 승인하지 않게 한다. 반려하면 아무것도 만들지 않아 막지 않는다
  const ready =
    decision === "approve" ? !!texts?.originals.length : decision && !!feedback.trim();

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
      {!texts && (
        <div className="row">
          <span className="email">
            {texts === null && "본문을 불러오지 못했어요. "}본문을 봐야 승인할 수 있어요.
          </span>
          <button type="button" onClick={open}>
            원문과 정제본 보기
          </button>
        </div>
      )}
      {texts && (
        <div className="boards">
          <section className="board field" aria-label="원문">
            <h2>원문</h2>
            {texts.originals.map(({ name, text }) => (
              <article key={name} className="field">
                <strong>{name}</strong>
                <p className="caption">{text}</p>
              </article>
            ))}
          </section>
          <section className="board field" aria-label="정제본">
            <h2>정제본</h2>
            <p className="caption">{texts.refined}</p>
          </section>
        </div>
      )}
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
      <button className="primary" disabled={!ready}>
        {decision ? DECISIONS[decision] : "답을 골라 주세요"}
      </button>
    </form>
  );
}
