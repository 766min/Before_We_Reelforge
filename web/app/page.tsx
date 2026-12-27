"use client";

import { useEffect, useState } from "react";
import { type Account, api, ApiError, type Me, type Notice, ROLES } from "./api";
import { AskName, Login } from "./login";
import { Members } from "./members";

// 구글 로그인에 실패하면 서버가 /?error=이름 으로 돌려보낸다 (auth.py)
const GOOGLE_ERRORS: Record<string, string> = {
  retry: "로그인을 처음부터 다시 해 주세요.",
  google: "구글 로그인을 하지 못했어요. 다시 시도해 주세요.",
  password: "비밀번호로 가입한 이메일이에요. 비밀번호로 로그인해 주세요.",
};

export default function Page() {
  // undefined는 아직 확인 중, null은 로그인하지 않은 상태
  const [me, setMe] = useState<Me | null>();
  const [accounts, setAccounts] = useState<Account[]>([]);
  const [notice, setNotice] = useState<Notice>();
  const [busy, setBusy] = useState(false);

  /** 로그인한 사람에게 맞는 화면을 연다. */
  async function enter(): Promise<Me | null> {
    let found: Me;
    try {
      found = await api<Me>("GET", "/auth/me");
    } catch (error) {
      setMe(null);
      if (error instanceof ApiError && error.status === 401) return null;
      throw error;
    }
    if (found.role === "ADMIN") setAccounts(await api<Account[]>("GET", "/admin/users"));
    setMe(found);
    return found;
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
      if ([401, 403].includes(error.status)) await enter().catch(() => setMe(null));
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
      if (GOOGLE_ERRORS[reason]) return { text: GOOGLE_ERRORS[reason], error: true };
    });
    // 처음 열 때 한 번만 한다
  }, []);

  return (
    <>
      <header>
        <div className="brand">
          <svg viewBox="0 0 36 36" aria-hidden="true">
            <rect width="36" height="36" rx="11" fill="url(#reel)" />
            <path fill="white" d="M14 10q0-2 2-1l13 8q2 1 0 2l-13 8q-2 1-2-1Z" />
            <path stroke="white" strokeWidth="3" strokeLinecap="round" d="M9 13v10" />
          </svg>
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
                  await enter();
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
        {me === null && <Login run={run} enter={enter} />}
        {me && !me.name && <AskName run={run} enter={enter} />}
        {me?.name && me.role === null && (
          <Waiting
            code={me.verify_code}
            check={() =>
              run(async () => {
                if ((await enter())?.role === null) return { text: "아직 승인되지 않았어요." };
              })
            }
          />
        )}
        {me?.name && me.role === "USER" && (
          <section className="panel narrow field center">
            <h1>로그인했어요</h1>
            <p>TIL 올리기와 영상 확인 화면은 준비하고 있어요.</p>
          </section>
        )}
        {me?.name && me.role === "ADMIN" && (
          <Members me={me} accounts={accounts} run={run} enter={enter} />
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
