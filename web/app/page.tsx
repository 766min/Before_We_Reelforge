"use client";

import { useEffect, useState } from "react";
import { Adoptions } from "./adoptions";
import { type Account, api, ApiError, type Me, type Notice, ROLES } from "./api";
import { Confirmations } from "./confirmations";
import { Login } from "./login";
import { Members } from "./members";
import { AskName } from "./name";
import { ProgressBoard, useOverview } from "./progress";
import { Publications } from "./publications";
import { Recovery } from "./recovery";
import { Reviews } from "./reviews";
import { Schedule } from "./schedule";
import { Selections } from "./selections";
import { UploadHistory } from "./upload-history";
import { Uploads } from "./uploads";

// 구글 로그인에 실패하면 서버가 /?error=이름 으로 돌려보낸다 (auth.py)
const GOOGLE_ERRORS: Record<string, string> = {
  retry: "로그인을 처음부터 다시 해 주세요.",
  google: "구글 로그인을 하지 못했어요. 다시 시도해 주세요.",
  unavailable: "지금은 구글 로그인을 쓸 수 없어요. 잠시 뒤 다시 시도해 주세요.",
  password: "비밀번호로 가입한 이메일이에요. 비밀번호로 로그인해 주세요.",
};

const TABS = {
  progress: "진행 상황",
  uploads: "TIL 올리기",
  members: "팀원 관리",
  adoptions: "TIL 확인",
  selections: "콘티 고르기",
  reviews: "영상 확인",
  schedule: "자동 실행",
  history: "업로드 기록",
  confirmations: "저장 확인",
  publications: "게시 확인",
  recovery: "실행 복구",
};
const MENUS: { label: string; minor: boolean; tabs: (keyof typeof TABS)[] }[] = [
  {
    label: "업무",
    minor: false,
    tabs: ["progress", "uploads", "adoptions", "selections", "reviews"],
  },
  {
    label: "관리",
    minor: true,
    tabs: ["history", "members", "schedule", "confirmations", "publications", "recovery"],
  },
];
// 권한은 서버가 확인한다
const ADMIN_ONLY = [
  "members",
  "adoptions",
  "selections",
  "schedule",
  "confirmations",
  "publications",
  "recovery",
];

export default function Page() {
  // undefined는 아직 확인 중, null은 로그인하지 않은 상태
  const [me, setMe] = useState<Me | null>();
  // undefined는 목록을 아직 불러오지 못한 상태
  const [accounts, setAccounts] = useState<Account[]>();
  const [notice, setNotice] = useState<Notice>();
  const [busy, setBusy] = useState(false);
  const [tab, setTab] = useState<keyof typeof TABS>("members"); // 선택한 화면
  const [runId, setRunId] = useState(""); // 게시 확인에서 진단으로 넘긴 실행

  /** 로그인한 사람에게 맞는 화면을 연다. */
  async function enter(): Promise<Me | null> {
    let found: Me;
    try {
      found = await api<Me>("GET", "/auth/me");
    } catch (error) {
      if (!(error instanceof ApiError && error.status === 401)) throw error;
      leave();
      return null;
    }
    setMe(found);
    if (found.role === "ADMIN") await refresh();
    else setAccounts(undefined);
    return found;
  }

  /** 저장한 뒤 다시 읽는다. 실패하면 저장하기 전 화면 대신 다시 확인하게 한다. */
  function reopen() {
    setMe(undefined);
    return enter();
  }

  function leave() {
    setMe(null);
    setAccounts(undefined);
  }

  /** 팀원 목록을 불러온다. 실패하면 바뀌기 전 목록을 남기지 않는다. */
  async function refresh() {
    try {
      setAccounts(await api<Account[]>("GET", "/admin/users"));
    } catch (error) {
      setAccounts(undefined);
      throw error;
    }
  }

  async function run(work: () => Promise<Notice | void>) {
    if (busy) return;
    setBusy(true);
    setNotice(undefined);
    try {
      setNotice((await work()) ?? undefined);
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
      // 로그인이 끝났거나 그사이 역할이 바뀌었으면 맞는 화면으로 옮긴다
      if (error.status === 401) leave();
      if (error.status === 403) {
        setAccounts(undefined);
        await enter().catch(() => {});
      }
      setNotice({ text: error.message, error: true });
    } finally {
      setBusy(false);
    }
  }

  useEffect(() => {
    const reason = new URLSearchParams(location.search).get("error") ?? "";
    history.replaceState(null, "", "/");
    run(async () => {
      await enter();
      if (Object.hasOwn(GOOGLE_ERRORS, reason)) return { text: GOOGLE_ERRORS[reason], error: true };
    });
    // 처음 열 때 한 번만 한다
  }, []);

  const overview = useOverview(!!(me?.name && me.role) && tab === "progress", () =>
    run(async () => void (await enter())),
  );
  const activeTab = me?.role === "USER" && ADMIN_ONLY.includes(tab) ? "uploads" : tab;
  return (
    <>
      <header>
        <div className="brand">
          <img src="/logo.svg" alt="" />
          Reelforge
        </div>
        {me && (
          <div className="row">
            <small>
              {me.email} · {me.role ? ROLES[me.role] : "승인 대기"}
            </small>
            <button
              className="quiet"
              disabled={busy}
              onClick={() =>
                run(async () => {
                  await api("POST", "/auth/logout");
                  leave();
                })
              }
            >
              로그아웃
            </button>
          </div>
        )}
      </header>
      <main inert={busy}>
        <p className="notice" role="status">
          {!notice?.error && notice?.text}
        </p>
        <p className="notice error" role="alert">
          {notice?.error && notice.text}
        </p>
        {me === undefined && !busy && (
          <section className="panel narrow field center">
            <h1>로그인 상태를 확인하지 못했어요</h1>
            <button className="primary" onClick={() => run(async () => void (await enter()))}>
              다시 확인하기
            </button>
          </section>
        )}
        {me === null && <Login run={run} enter={enter} />}
        {me?.role === null && (
          <Waiting
            code={me.verify_code}
            check={() =>
              run(async () => {
                if ((await enter())?.role === null) return { text: "아직 승인되지 않았어요." };
              })
            }
          />
        )}
        {me?.role && !me.name && <AskName run={run} reopen={reopen} />}
        {me?.name && me.role && (
          <>
            {MENUS.map(({ label, minor, tabs }) => (
              <nav key={label} className={minor ? "row minor" : "row"} aria-label={label}>
                {tabs
                  .filter((name) => me.role === "ADMIN" || !ADMIN_ONLY.includes(name))
                  .map((name) => (
                    <button
                      key={name}
                      aria-pressed={activeTab === name}
                      onClick={() => {
                        setRunId("");
                        setTab(name);
                      }}
                    >
                      {TABS[name]}
                    </button>
                  ))}
              </nav>
            ))}
          </>
        )}
        {me?.name && me.role && activeTab === "progress" && (
          <ProgressBoard
            overview={overview}
            role={me.role}
            go={(to, id) => {
              setRunId(id);
              setTab(to);
            }}
          />
        )}
        {me?.name && me.role === "ADMIN" && tab === "members" && (
          <Members me={me} accounts={accounts} busy={busy} run={run} refresh={refresh} />
        )}
        {me?.name && me.role === "ADMIN" && tab === "adoptions" && (
          <Adoptions busy={busy} run={run} />
        )}
        {me?.name && me.role === "ADMIN" && tab === "selections" && (
          <Selections busy={busy} run={run} />
        )}
        {me?.name && me.role === "ADMIN" && tab === "schedule" && (
          <Schedule busy={busy} run={run} />
        )}
        {me?.name && me.role === "ADMIN" && tab === "confirmations" && (
          <Confirmations busy={busy} run={run} />
        )}
        {me?.name && me.role === "ADMIN" && tab === "publications" && (
          <Publications
            busy={busy}
            run={run}
            diagnose={(id) => {
              setRunId(id);
              setTab("recovery");
            }}
          />
        )}
        {me?.name && me.role === "ADMIN" && tab === "recovery" && (
          <Recovery initial={runId} busy={busy} run={run} />
        )}
        {me?.name && tab === "reviews" && (me.role === "USER" || me.role === "ADMIN") && (
          <Reviews role={me.role} busy={busy} run={run} />
        )}
        {me?.name && me.role && activeTab === "uploads" && <Uploads busy={busy} run={run} />}
        {/* 역할이 바뀌면 새로 열어 다른 사람의 기록을 남기지 않는다 */}
        {me?.name && me.role && activeTab === "history" && (
          <UploadHistory key={me.role} role={me.role} busy={busy} run={run} />
        )}
      </main>
    </>
  );
}

function Waiting({ code, check }: { code: string | null; check: () => void }) {
  return (
    <section className="panel narrow stack center">
      <div className="field">
        <h1>승인을 기다리고 있어요</h1>
        <p>팀장이 승인하면 작업실을 쓸 수 있어요.</p>
      </div>
      {/* 구글로 가입한 사람은 확인 코드가 없다 */}
      {code && (
        <div className="field">
          <strong>내 확인 코드</strong>
          <output className="code">{code}</output>
          <small>팀장이 물어보면 이 코드를 알려 주세요.</small>
        </div>
      )}
      <button className="primary" onClick={check}>
        승인됐는지 확인하기
      </button>
    </section>
  );
}
