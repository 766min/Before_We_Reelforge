import { type FormEvent, useEffect, useRef, useState } from "react";
import { api, ApiError, type Notice, type Run } from "./api";

// 서버가 주는 값 (schedule.py의 status). 시각은 cron 문자열이다
type Found = {
  saved: string;
  applied: string | null;
  next_run_at: string | null;
  timezone: string;
  choices: string[];
};

const PATH = "/admin/schedule";

/** "0 6 * * *"을 "매일 6시"로 바꾼다. 서버 설정(SCAN_CRON)으로 넣은 다른 모양은 그대로 보여 준다. */
function label(cron: string) {
  const hour = /^0 (\d+) \* \* \*$/.exec(cron)?.[1];
  return hour ? `매일 ${hour}시` : cron;
}

export function Schedule({ busy, run }: { busy: boolean; run: Run }) {
  // undefined는 아직 불러오지 못한 상태, null은 서버에 붙이지 않은 상태
  const [found, setFound] = useState<Found | null>();
  const [picked, setPicked] = useState("");
  const [starting, setStarting] = useState(false);

  async function startNow(): Promise<Notice> {
    setStarting(true);
    try {
      const { status } = await api<{ status: string }>("POST", PATH + "/run", {});
      if (status === "busy") return { text: "이미 정제 중이에요." };
      if (status === "skipped") return { text: "기존 실행 상태를 확인해 주세요." };
      if (status === "empty") return { text: "지금 정제할 TIL이 없어요." };
      if (status === "started") return { text: "정제를 시작했어요." };
      return { text: "정제 결과를 확인할 수 없어요.", error: true };
    } finally {
      setStarting(false);
    }
  }

  function show(next: Found) {
    setFound(next);
    setPicked(next.saved);
  }

  const load = () =>
    run(async () => {
      setFound(undefined);
      try {
        show(await api<Found>("GET", PATH));
      } catch (error) {
        if (!(error instanceof ApiError && error.status === 404)) throw error;
        setFound(null);
      }
    });
  const opened = useRef(false);
  useEffect(() => {
    // 로그인을 확인하는 동안에는 run이 새 일을 받지 않아, 끝난 뒤에 처음 한 번만 불러온다
    if (busy || opened.current) return;
    opened.current = true;
    load();
  }, [busy]);

  async function save(cron: string): Promise<Notice> {
    let now: Found;
    try {
      now = await api<Found>("PUT", PATH, { scan_cron: cron });
    } catch (error) {
      // 답을 못 받았거나 서버 오류면 저장됐을 수도 있어 지금 설정을 보고 알린다
      if (!(error instanceof ApiError) || (error.status > 0 && error.status < 500)) throw error;
      setFound(undefined);
      try {
        now = await api<Found>("GET", PATH);
      } catch (again) {
        if (!(again instanceof ApiError) || [401, 403].includes(again.status)) throw again;
        return { text: "저장됐는지 알 수 없어요. 다시 불러와 확인해 주세요.", error: true };
      }
    }
    show(now);
    if (now.saved !== cron) {
      return { text: "바꾸지 못했어요. 지금 설정을 확인해 주세요.", error: true };
    }
    if (now.applied !== cron) return { text: "저장했지만 아직 적용되지 않았어요.", error: true };
    return { text: `자동 실행 시각을 ${label(cron)}로 바꿨어요.` };
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    run(() => save(picked));
  }

  return (
    <section className="panel stack">
      <div className="field">
        <h1>자동 실행 시각</h1>
        <p>정한 시각에 올려 둔 TIL의 정제를 시작해요. 영상 게시 시각과는 다른 설정이에요.</p>
      </div>
      {found === null && <p>아직 서버에 연결되지 않아 쓸 수 없어요.</p>}
      {found === undefined && (
        <p>{busy ? "설정을 불러오고 있어요." : "설정을 불러오지 못했어요."}</p>
      )}
      {found && (
        <>
          <div className="field">
            <p>지금 설정: {label(found.saved)} (한국 시간)</p>
            {found.applied !== found.saved ? (
              // 이때 next_run_at은 옛 시각이고, 그 시각에는 실행하지 않는다
              <p>아직 적용되지 않았어요. 서버가 1분마다 다시 적용해요.</p>
            ) : (
              found.next_run_at && (
                <p>
                  다음 실행:{" "}
                  {new Date(found.next_run_at).toLocaleString("ko-KR", {
                    timeZone: found.timezone,
                    dateStyle: "long",
                    timeStyle: "short",
                    hourCycle: "h23", // 0시가 "오전 12:00"으로 나오면 낮 12시로 읽힌다
                  })}
                </p>
              )
            )}
          </div>
          <button disabled={busy} onClick={() => run(startNow)}>
            {starting ? "정제 중…" : "지금 정제 시작"}
          </button>
          <form className="row" onSubmit={submit}>
            <select
              aria-label="실행 시각"
              value={picked}
              onChange={(event) => setPicked(event.target.value)}
            >
              {!found.choices.includes(found.saved) && (
                <option value={found.saved} disabled>
                  {label(found.saved)}
                </option>
              )}
              {found.choices.map((cron) => (
                <option key={cron} value={cron}>
                  {label(cron)}
                </option>
              ))}
            </select>
            <button disabled={busy || picked === found.saved}>바꾸기</button>
          </form>
        </>
      )}
      {found !== null && (
        <button disabled={busy} onClick={load}>
          설정 다시 불러오기
        </button>
      )}
    </section>
  );
}
