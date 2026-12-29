import { useEffect, useRef, useState } from "react";
import { api, ApiError, type Run } from "./api";

// publication_schedule.py의 status와 unresolved
type Schedule = { running: boolean; interval_seconds: number; next_run_at: string | null };
type Stopped = {
  run_id: string;
  action: "RETRY" | "MANUAL";
  reason?: string;
  stage: string | null;
  publication: string | null;
  buffer_post_id: string | null;
  recorded_post_id: string | null;
};

const PATH = "/admin/publications";
// 자동 재확인이 도는 때만 다시 조회된다는 말을 한다
const retryAbout = (schedule: Schedule | null | undefined) =>
  schedule?.running
    ? "조회에 실패했거나 확인 중에 멈췄어요. 다음 회차에 서버가 다시 조회해요."
    : schedule
      ? "조회에 실패했거나 확인 중에 멈췄어요. 자동 확인이 꺼져 있어 다시 조회되지 않아요."
      : "조회에 실패했거나 확인 중에 멈췄어요. 자동 재확인이 도는지 확인되지 않아요.";
const GROUPS: [
  title: string,
  about: string | ((schedule: Schedule | null | undefined) => string),
  pick: (row: Stopped) => boolean,
][] = [
  ["자동 재확인 대기", retryAbout, (row) => row.action === "RETRY"],
  [
    "게시 실패",
    "게시 실패로 기록된 실행이에요.",
    (row) => row.action !== "RETRY" && row.publication === "FAILED",
  ],
  [
    "취소한 예약",
    "예약을 취소해서 게시하지 않아요. 따로 할 일은 없어요.",
    (row) => row.action !== "RETRY" && row.publication === "CANCELLED",
  ],
  [
    "수동 확인",
    "Buffer를 직접 확인해야 해요.",
    (row) => row.action !== "RETRY" && !["FAILED", "CANCELLED"].includes(row.publication ?? ""),
  ],
];

export function Publications({
  busy,
  run,
  diagnose,
}: {
  busy: boolean;
  run: Run;
  diagnose: (runId: string) => void;
}) {
  // undefined는 불러오지 못한 상태, null은 서버에 붙이지 않은 상태
  const [schedule, setSchedule] = useState<Schedule | null>();
  const [rows, setRows] = useState<Stopped[] | null>();

  async function read<T>(path: string, set: (value: T | null | undefined) => void) {
    set(undefined);
    try {
      set(await api<T>("GET", path));
    } catch (error) {
      if (!(error instanceof ApiError && error.status === 404)) throw error;
      set(null);
    }
  }
  const load = () =>
    run(async () => {
      // 한쪽이 실패해도 다른 쪽은 보여 준다
      const results = await Promise.allSettled([
        read(`${PATH}/schedule`, setSchedule),
        read(`${PATH}/unresolved`, setRows),
      ]);
      const errors = results.flatMap((r) => (r.status === "rejected" ? [r.reason] : []));
      // 로그인과 권한 오류는 화면을 옮겨야 해서 먼저 던진다
      const denied = errors.find((e) => e instanceof ApiError && [401, 403].includes(e.status));
      if (errors.length) throw denied ?? errors[0];
    });
  const opened = useRef(false);
  useEffect(() => {
    if (busy || opened.current) return;
    opened.current = true;
    load();
  }, [busy]);

  const missing = busy ? "불러오고 있어요." : "불러오지 못했어요.";

  return (
    <section className="panel stack">
      <div className="field">
        <h1>게시 확인</h1>
        <p>예약한 영상의 게시 확인이 멈춘 실행을 봐요.</p>
        <small>정상으로 예약 시각을 기다리는 영상은 이 목록에 나오지 않아요.</small>
      </div>
      <div className="field">
        {schedule === null && <p>아직 서버에 연결되지 않아 쓸 수 없어요.</p>}
        {schedule === undefined && <p>자동 확인 상태를 {missing}</p>}
        {schedule &&
          (schedule.running ? (
            <p>
              {schedule.interval_seconds}초마다 자동으로 확인해요.
              {schedule.next_run_at &&
                ` 다음 확인: ${new Date(schedule.next_run_at).toLocaleString("ko-KR")}`}
            </p>
          ) : (
            <p>자동 확인이 꺼져 있어요. 아래 실행은 다시 조회되지 않아요.</p>
          ))}
      </div>
      {rows === null && <p>아직 서버에 연결되지 않아 목록을 볼 수 없어요.</p>}
      {rows === undefined && <p>목록을 {missing}</p>}
      {rows?.length === 0 && <p>게시 확인이 멈춘 실행이 없어요.</p>}
      {GROUPS.map(([title, about, pick]) => {
        const found = rows?.filter(pick) ?? [];
        return (
          found.length > 0 && (
            <div key={title} className="field">
              <h2>
                {title} {found.length}건
              </h2>
              <p>{typeof about === "string" ? about : about(schedule)}</p>
              <ul>
                {found.map((row) => (
                  <li key={row.run_id} className="row">
                    <div className="email">
                      {row.run_id}
                      <br />
                      <small>
                        단계: {row.stage ?? "없음"} · 게시: {row.publication ?? "기록 없음"}
                      </small>
                      {row.reason === "VERIFICATION_MISMATCH" && (
                        <>
                          <br />
                          <small>확인 요청 기록과 지금 상태가 달라요.</small>
                        </>
                      )}
                      {row.buffer_post_id !== row.recorded_post_id && (
                        <>
                          <br />
                          <small>
                            게시물 ID가 달라요. 실행: {row.buffer_post_id ?? "없음"}, 원장:{" "}
                            {row.recorded_post_id ?? "없음"}
                          </small>
                        </>
                      )}
                    </div>
                    <button aria-label={`${row.run_id} 진단`} onClick={() => diagnose(row.run_id)}>
                      복구 진단
                    </button>
                  </li>
                ))}
              </ul>
            </div>
          )
        );
      })}
      <button disabled={busy} onClick={load}>
        다시 불러오기
      </button>
    </section>
  );
}
