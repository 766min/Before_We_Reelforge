import { type FormEvent, useEffect, useState } from "react";
import { api, ApiError, type Run } from "./api";

export type Result = {
  file_number: number;
  file_name: string;
  status: "PENDING" | "SAVED" | "FAILED";
  failure_reason: string | null;
};
type Picked = { id: string; files: File[] };
type Topic = { topic_id: string; question: string; category: string };
type Original = {
  source_id: string;
  file_name: string;
  revision: string;
  topic_id: string | null;
};
type Choice = { topic_id?: string; question?: string; category?: string };
const categories = [
  "docker",
  "agent-design",
  "langgraph",
  "rag",
  "testing",
  "n8n",
  "cicd",
  "streamlit",
];

export function Uploads({ run }: { run: Run }) {
  // 같은 파일을 다시 보낼 때는 같은 id를 쓴다. 서버가 두 번 저장하지 않는다
  const [picked, setPicked] = useState<Picked>();
  const [allowed, setAllowed] = useState(true);
  const [confirmed, setConfirmed] = useState(false);
  const [results, setResults] = useState<Result[]>();
  const [topics, setTopics] = useState<Topic[]>();
  const [originals, setOriginals] = useState<Original[]>();
  const [choices, setChoices] = useState<Choice[]>([]);
  const [revises, setRevises] = useState("");

  function refresh() {
    run(async () => {
      const [known, mine] = await Promise.all([
        api<Topic[]>("GET", "/uploads/topics"),
        api<Original[]>("GET", "/uploads/originals"),
      ]);
      setTopics(known);
      setOriginals(mine);
    });
  }

  useEffect(refresh, []);

  function choose(index: number, choice: Choice) {
    setChoices((before) => before.map((one, n) => (n === index ? choice : one)));
  }

  function assign(sourceId: string, topicId: string) {
    const body = new FormData();
    body.set("topic_id", topicId);
    run(async () => {
      await api("POST", `/uploads/originals/${encodeURIComponent(sourceId)}/topic`, body);
      setOriginals((before) =>
        before?.map((one) => (one.source_id === sourceId ? { ...one, topic_id: topicId } : one)),
      );
      return { text: "원문에 질문을 연결했어요." };
    });
  }

  function send(event: FormEvent) {
    event.preventDefault();
    if (!picked) return;
    const body = new FormData();
    body.set("upload_id", picked.id);
    // 미리 골라 둔 값은 확인한 것이 아니다
    body.set("sharing", !confirmed ? "UNKNOWN" : allowed ? "ALLOWED" : "FORBIDDEN");
    for (const file of picked.files) body.append("file", file);
    if (revises) body.set("revises", revises);
    else {
      const payload = choices.map((choice) =>
        choice.topic_id
          ? { topic_id: choice.topic_id }
          : { question: choice.question?.trim() ?? "", category: choice.category ?? "" },
      );
      body.set("topics", JSON.stringify(payload));
    }
    run(async () => {
      // 서버도 거절하지만, 너무 크면 다 받기 전에 끊어서 이유가 화면에 오지 못할 수 있다
      if (picked.files.length > 20 || picked.files.some((file) => file.size > 1_000_000)) {
        throw new ApiError(413, "한 번에 20개, 파일마다 1MB까지 올릴 수 있어요.");
      }
      if (
        !revises &&
        choices.some((choice) => !choice.topic_id && (!choice.question?.trim() || !choice.category))
      ) {
        throw new ApiError(422, "파일마다 기존 질문을 고르거나 새 질문과 대주제를 입력해 주세요.");
      }
      try {
        setResults(await api<Result[]>("POST", "/uploads", body));
      } catch (error) {
        if (error instanceof ApiError && (error.status === 0 || error.status >= 500)) {
          // 코드가 없으면 서버의 답을 받지 못한 것이다. 다른 코드는 다시 보내도 풀리지 않는다
          const again = !error.code || error.code === "RETRYABLE";
          throw new ApiError(
            error.status,
            again
              ? "올라갔는지 확인하지 못했어요. 그대로 다시 보내도 두 번 저장되지 않아요."
              : "올라갔는지 확인하지 못했어요. 다시 보내지 말고 팀장에게 알려 주세요.",
          );
        }
        throw error;
      }
    });
  }

  if (results) {
    const saved = results.filter((one) => one.status === "SAVED").length;
    // .md가 아닌 파일은 다시 보내도 받지 않는다
    const again = results.some(
      (one) => one.status !== "SAVED" && one.file_name.toLowerCase().endsWith(".md"),
    );
    return (
      <section className="panel stack">
        <div className="field">
          <h1>
            {results.length}개 중 {saved}개를 저장했어요
          </h1>
          {again && <p>저장하지 못한 파일은 다시 보낼 수 있어요. 저장한 파일은 그대로 있어요.</p>}
          {results.some((one) => one.status === "PENDING") && (
            <p>
              확인하지 못한 파일은 10분쯤 뒤에 다시 보내 주세요. 계속 이러면 팀장에게 알려 주세요.
            </p>
          )}
        </div>
        <ul>
          {results.map((one) => (
            <li key={one.file_number} className="row">
              <span className="email">{one.file_name}</span>
              <span>
                {one.status === "SAVED"
                  ? "저장했어요"
                  : (one.failure_reason ?? "저장됐는지 확인하지 못했어요")}
              </span>
            </li>
          ))}
        </ul>
        <div className="row">
          {again && (
            <button className="primary" onClick={send}>
              다시 보내기
            </button>
          )}
          <button
            onClick={() => {
              setPicked(undefined);
              setConfirmed(false);
              setResults(undefined);
              setChoices([]);
              setRevises("");
              refresh();
            }}
          >
            다른 파일 올리기
          </button>
        </div>
      </section>
    );
  }
  const unlinked = originals?.filter((one) => !one.topic_id) ?? [];
  return (
    <div className="stack">
      <form className="panel stack" onSubmit={send}>
        <div className="field">
          <h1>TIL 올리기</h1>
          <p>
            배운 내용을 적은 .md 파일을 올려 주세요. 한 번에 20개, 파일마다 1MB까지 올릴 수 있어요.
          </p>
        </div>
        <div className="field">
          <label htmlFor="files">TIL 파일</label>
          <input
            id="files"
            type="file"
            accept=".md"
            multiple
            required
            onChange={(event) => {
              const files = [...(event.target.files ?? [])];
              setPicked({ id: crypto.randomUUID(), files });
              setChoices(files.map(() => ({})));
              setRevises("");
              setConfirmed(false); // 앞에 고른 파일을 확인한 것이다
            }}
          />
        </div>
        <div className="field">
          <label htmlFor="revises">수정판으로 올리기</label>
          <select
            id="revises"
            value={revises}
            disabled={!!picked && picked.files.length !== 1}
            onChange={(event) => setRevises(event.target.value)}
          >
            <option value="">새 원문</option>
            {originals?.map((one) => (
              <option key={one.source_id} value={one.source_id}>
                {one.source_id} · {one.file_name} ({one.revision})
              </option>
            ))}
          </select>
          <small>수정판은 원문의 질문과 공유 제한을 이어받아요. 파일 하나씩 올려 주세요.</small>
        </div>
        {!revises &&
          picked?.files.map((file, index) => (
            <fieldset className="field" key={`${picked.id}-${index}`}>
              <legend>
                {index + 1}. {file.name}의 학습 질문
              </legend>
              <label htmlFor={`topic-${index}`}>기존 질문</label>
              <select
                id={`topic-${index}`}
                value={choices[index]?.topic_id ?? ""}
                onChange={(event) =>
                  choose(index, event.target.value ? { topic_id: event.target.value } : {})
                }
              >
                <option value="">새 질문 입력</option>
                {topics?.map((one) => (
                  <option key={one.topic_id} value={one.topic_id}>
                    {one.question} ({one.category})
                  </option>
                ))}
              </select>
              {!choices[index]?.topic_id && (
                <>
                  <label htmlFor={`question-${index}`}>새 질문</label>
                  <input
                    id={`question-${index}`}
                    maxLength={500}
                    value={choices[index]?.question ?? ""}
                    onChange={(event) =>
                      choose(index, { ...choices[index], question: event.target.value })
                    }
                  />
                  <label htmlFor={`category-${index}`}>등록 대주제</label>
                  <select
                    id={`category-${index}`}
                    value={choices[index]?.category ?? ""}
                    onChange={(event) =>
                      choose(index, { ...choices[index], category: event.target.value })
                    }
                  >
                    <option value="">대주제 선택</option>
                    {categories.map((category) => (
                      <option key={category} value={category}>
                        {category}
                      </option>
                    ))}
                  </select>
                </>
              )}
            </fieldset>
          ))}
        <fieldset className="field">
          <legend>외부 AI에 보내도 되나요?</legend>
          <label className="choice">
            <input
              type="radio"
              name="sharing"
              checked={allowed}
              onChange={() => {
                setAllowed(true);
                setConfirmed(false);
              }}
            />
            보내도 돼요
          </label>
          <label className="choice">
            <input
              type="radio"
              name="sharing"
              checked={!allowed}
              onChange={() => {
                setAllowed(false);
                setConfirmed(false);
              }}
            />
            보내면 안 돼요
          </label>
          <label className="choice">
            <input
              type="checkbox"
              checked={confirmed}
              onChange={(event) => setConfirmed(event.target.checked)}
            />
            회사 비밀이나 개인정보가 있는지 직접 확인했고, 위에 고른 것이 맞아요
          </label>
          <small>
            확인하지 않아도 올릴 수 있지만, 확인하기 전에는 영상을 만드는 데 쓰지 않아요. 한 번
            “보내면 안 돼요”로 올린 글은 같은 파일을 다시 올려도 바뀌지 않아요.
          </small>
        </fieldset>
        <button className="primary">올리기</button>
      </form>
      <section className="panel stack">
        <div className="field">
          <h2>질문이 없는 기존 원문</h2>
          <p>파일을 다시 올리지 않고 본인 원문에 기존 질문을 연결할 수 있어요.</p>
        </div>
        {originals === undefined || topics === undefined ? (
          <button type="button" onClick={refresh}>
            목록 다시 불러오기
          </button>
        ) : unlinked.length === 0 ? (
          <p>연결할 원문이 없어요.</p>
        ) : (
          <ul>
            {unlinked.map((one) => (
              <li className="field" key={one.source_id}>
                <label htmlFor={`assign-${one.source_id}`}>
                  {one.source_id} · {one.file_name}
                </label>
                <select
                  id={`assign-${one.source_id}`}
                  value=""
                  onChange={(event) => event.target.value && assign(one.source_id, event.target.value)}
                >
                  <option value="">질문 선택</option>
                  {topics.map((topic) => (
                    <option key={topic.topic_id} value={topic.topic_id}>
                      {topic.question} ({topic.category})
                    </option>
                  ))}
                </select>
              </li>
            ))}
          </ul>
        )}
      </section>
    </div>
  );
}
