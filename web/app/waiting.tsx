import { type ReactNode, useEffect, useRef, useState } from "react";
import { api, ApiError, type Notice, type Run } from "./api";

type Asked = { request_id: string; error: string };
// request가 없으면 사람이 답할 것이 없는 상태다
type Found<T> = { run_id: string; working: boolean; status: string; request: T | null };
export type Answer = {
  request_id: string;
  decision: string;
  feedback?: string;
  selected_id?: string;
  publish_at?: string;
  drive_file_id?: string;
  notion_id?: string;
};

const DONE = ["SCHEDULED", "PUBLISHED", "DISCARDED"];

/** 사람의 답을 기다리는 작업 목록. 답이 받아들여졌는지 확인하고 알린다 (waiting.py). */
export function Waiting<T extends Asked>({
  path,
  title,
  about,
  empty,
  status,
  done = DONE,
  busy,
  run,
  card,
}: {
  path: string;
  title: string;
  about: string;
  empty: string;
  status: Record<string, string>; // 답한 뒤의 상태마다 보여 줄 말. 이름은 graph.py의 run_status를 따른다
  done?: string[]; // 답한 일이 끝난 상태
  busy: boolean;
  run: Run;
  card: (runId: string, asked: T, send: (body: Answer) => void) => ReactNode;
}) {
  // undefined는 아직 불러오지 못한 상태, null은 서버에 붙이지 않은 상태
  const [rows, setRows] = useState<Found<T>[] | null>();

  const state = (found: Found<T>) =>
    found.working
      ? "답을 받아 처리하고 있어요. 영상을 만들면 10분 넘게 걸려요."
      : (status[found.status] ?? "처리하다 멈췄어요. 팀장이 확인해야 해요.");

  const load = () =>
    run(async () => {
      setRows(undefined); // 불러오지 못한 영상이나 콘티도 처음부터 다시 부른다
      try {
        setRows(await api<Found<T>[]>("GET", path));
      } catch (error) {
        const missing = error instanceof ApiError && error.status === 404;
        setRows(missing ? null : undefined);
        if (!missing) throw error;
      }
    });
  const opened = useRef(false);
  useEffect(() => {
    // 로그인을 확인하는 동안에는 run이 새 일을 받지 않아, 끝난 뒤에 처음 한 번만 불러온다
    if (busy || opened.current) return;
    opened.current = true;
    load();
  }, [busy]);

  const replace = (found: Found<T>) =>
    setRows((old) => old?.map((row) => (row.run_id === found.run_id ? found : row)));

  async function reload(runId: string): Promise<Found<T>> {
    try {
      const found = await api<Found<T>>("GET", `${path}/${encodeURIComponent(runId)}`);
      replace(found);
      return found;
    } catch (error) {
      // 다시 불러오기 전에는 같은 답을 또 보낼 수 없게 목록을 지운다
      setRows(undefined);
      throw error;
    }
  }

  async function send(runId: string, body: Answer): Promise<Notice> {
    let found: Found<T>;
    try {
      // 확인 API의 답은 status 대신 run_status를 주고 working이 없다 (confirm_api.py)
      const posted = await api<Found<T> & { run_status?: string }>(
        "POST",
        `${path}/${encodeURIComponent(runId)}`,
        body,
      );
      found = {
        ...posted,
        working: posted.working ?? false,
        status: posted.status ?? posted.run_status,
      };
      replace(found);
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
      if (error.status === 409) await reload(runId);
      // 답을 못 받았거나 서버 오류면 저장됐을 수도 있어 지금 상태를 보고 알린다
      if (error.status > 0 && error.status < 500) throw error;
      found = await reload(runId);
      const current = found.request && !found.working ? "답을 기다리고 있어요." : state(found);
      const why = error.status === 503 ? ` (${error.message})` : "";
      return { text: `내 답이 저장됐는지 확인할 수 없어요. 현재 상태: ${current}${why}`, error: true };
    }
    if (!found.working && found.request?.request_id === body.request_id) {
      const why = found.request.error || "답이 저장되지 않았어요. 다시 보내 주세요.";
      return { text: why, error: true };
    }
    if (!found.working && found.request) return { text: "처리했어요. 새 내용을 확인해 주세요." };
    return { text: state(found), error: !found.working && !done.includes(found.status) };
  }

  return (
    <section className="panel stack">
      <div className="field">
        <h1>{title}</h1>
        <p>{about}</p>
      </div>
      {rows === null && <p>아직 서버에 연결되지 않아 쓸 수 없어요.</p>}
      {rows === undefined && (
        <p>{busy ? "목록을 불러오고 있어요." : "목록을 불러오지 못했어요."}</p>
      )}
      {rows?.length === 0 && <p>{empty}</p>}
      {!!rows?.length && (
        <ul>
          {rows.map((found) =>
            found.request && !found.working ? (
              // 내용이 바뀌면 새로 그려 앞의 것에 쓴 답이 남지 않게 한다
              <li key={found.request.request_id}>
                {card(found.run_id, found.request, (body) => run(() => send(found.run_id, body)))}
              </li>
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
      {rows !== null && <button onClick={load}>목록 다시 불러오기</button>}
    </section>
  );
}
