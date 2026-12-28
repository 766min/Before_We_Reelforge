import { type FormEvent, useState } from "react";
import { api, ApiError, type Run } from "./api";

type Result = {
  file_number: number;
  file_name: string;
  status: "PENDING" | "SAVED" | "FAILED";
  failure_reason: string | null;
};
type Picked = { id: string; files: File[] };

export function Uploads({ run }: { run: Run }) {
  // 같은 파일을 다시 보낼 때는 같은 id를 쓴다. 서버가 두 번 저장하지 않는다
  const [picked, setPicked] = useState<Picked>();
  const [allowed, setAllowed] = useState(true);
  const [confirmed, setConfirmed] = useState(false);
  const [results, setResults] = useState<Result[]>();

  function send(event: FormEvent) {
    event.preventDefault();
    if (!picked) return;
    const body = new FormData();
    body.set("upload_id", picked.id);
    // 미리 골라 둔 값은 확인한 것이 아니다
    body.set("sharing", !confirmed ? "UNKNOWN" : allowed ? "ALLOWED" : "FORBIDDEN");
    for (const file of picked.files) body.append("file", file);
    run(async () => {
      // 서버도 거절하지만, 너무 크면 다 받기 전에 끊어서 이유가 화면에 오지 못할 수 있다
      if (picked.files.length > 20 || picked.files.some((file) => file.size > 1_000_000)) {
        throw new ApiError(413, "한 번에 20개, 파일마다 1MB까지 올릴 수 있어요.");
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
            }}
          >
            다른 파일 올리기
          </button>
        </div>
      </section>
    );
  }
  return (
    <form className="panel stack" onSubmit={send}>
      <div className="field">
        <h1>TIL 올리기</h1>
        <p>배운 내용을 적은 .md 파일을 올려 주세요. 한 번에 20개, 파일마다 1MB까지 올릴 수 있어요.</p>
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
            setPicked({ id: crypto.randomUUID(), files: [...(event.target.files ?? [])] });
            setConfirmed(false); // 앞에 고른 파일을 확인한 것이다
          }}
        />
      </div>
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
          확인하지 않아도 올릴 수 있지만, 확인하기 전에는 영상을 만드는 데 쓰지 않아요. 한 번 “보내면
          안 돼요”로 올린 글은 같은 파일을 다시 올려도 바뀌지 않아요.
        </small>
      </fieldset>
      <button className="primary">올리기</button>
    </form>
  );
}
