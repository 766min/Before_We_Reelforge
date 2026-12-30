"use client";

import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { Adoptions } from "./adoptions";
import { type Account, api, ApiError, type Me, type Notice, ROLES } from "./api";
import { Bookings } from "./bookings";
import { Confirmations } from "./confirmations";
import { Home, type Studio } from "./home";
import { IconButton } from "./icon-button";
import { Login } from "./login";
import { Members } from "./members";
import { Menu } from "./menu";
import { AskName } from "./name";
import { place, ProgressBoard, useOverview } from "./progress";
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
  bookings: "게시 예약",
  schedule: "자동 실행",
  history: "업로드 기록",
  confirmations: "저장 확인",
  publications: "게시 확인",
  recovery: "실행 복구",
};
const HINTS: Record<keyof typeof TABS, string> = {
  progress: "노트가 어디까지 왔는지 보기",
  uploads: "배운 걸 새로 올리기",
  adoptions: "자동으로 못 정한 정제본 쓸지 정하기",
  history: "올린 파일이 저장됐는지 보기",
  selections: "영상으로 만들 콘티 정하기",
  reviews: "완성된 영상 보고 승인하기",
  bookings: "릴스가 언제 올라가는지 보기",
  members: "가입 승인하고 역할 바꾸기",
  schedule: "정제를 시작할 시각 정하기",
  confirmations: "저장됐는지 모르는 작업에 답하기",
  publications: "게시 확인이 멈춘 릴스 보기",
  recovery: "멈춘 작업 살펴보고 다시 시작하기",
};
const MENUS: { label?: string; tabs: (keyof typeof TABS)[] }[] = [
  { tabs: ["progress"] },
  { label: "TIL", tabs: ["uploads", "adoptions", "history"] },
  { label: "릴스", tabs: ["selections", "reviews", "bookings"] },
  { label: "관리", tabs: ["members", "schedule", "confirmations", "publications", "recovery"] },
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

type Tab = keyof typeof TABS;

/** 새로고침하거나 뒤로 갔을 때 열려 있던 업무 화면. 없으면 메인이다. */
function opened(): Tab | undefined {
  const tab = history.state?.work;
  return Object.hasOwn(TABS, tab ?? "") ? tab : undefined;
}

export default function Page() {
  // undefined는 아직 확인 중, null은 로그인하지 않은 상태
  const [me, setMe] = useState<Me | null>();
  // undefined는 목록을 아직 불러오지 못한 상태
  const [accounts, setAccounts] = useState<Account[]>();
  const [notice, setNotice] = useState<Notice>();
  const [busy, setBusy] = useState(false);
  const [tab, setTab] = useState<Tab>("progress"); // 선택한 화면
  const [working, setWorking] = useState(false); // 메인 위에 업무 화면을 열었는지
  const [menu, setMenu] = useState(false); // 업무 메뉴가 나와 있는지
  const studio = useRef<Studio>(null);
  const layer = useRef<HTMLDivElement>(null);
  const from = useRef<Element>(null); // 업무 화면을 닫으면 초점을 돌려줄 곳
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
      setWorking(true); // 알림은 업무 화면에 나온다
    } finally {
      setBusy(false);
    }
  }

  useEffect(() => {
    const reason = new URLSearchParams(location.search).get("error") ?? "";
    history.replaceState(reason ? { work: "progress" } : history.state, "", "/");
    const sync = () => {
      const tab = opened();
      if (tab) setTab(tab);
      setWorking(!!tab);
    };
    sync();
    addEventListener("popstate", sync);
    run(async () => {
      await enter();
      if (Object.hasOwn(GOOGLE_ERRORS, reason)) return { text: GOOGLE_ERRORS[reason], error: true };
    });
    return () => removeEventListener("popstate", sync);
    // 처음 열 때 한 번만 한다
  }, []);

  /** 업무 화면을 연다. 이미 열려 있으면 화면만 바꾼다. */
  function open(to: Tab, id = "") {
    setRunId(id);
    setTab(to);
    if (working) return history.replaceState({ work: to }, "");
    from.current = document.activeElement;
    history.pushState({ work: to }, "");
    setWorking(true);
  }

  /** 메인으로 돌아간다. */
  function close() {
    if (opened()) history.back();
    else setWorking(false);
  }

  // 아직 업무를 볼 수 없는 사람에게는 먼저 할 일을 보여 준다
  const ready = !!(me?.name && me.role);
  const stuck = (!!me && !ready) || (me === undefined && !!notice?.error);
  const shown = working || stuck;

  // 닫으면 영상과 목록을 내린다. 적던 노트(TIL 올리기)만 남긴다
  const live = ready && shown;

  // 종이나 휴대폰이 커지며 업무 화면이 되고, 닫으면 다시 작아진다
  const [closing, setClosing] = useState(false);
  const before = useRef(shown);
  useLayoutEffect(() => {
    if (before.current === shown) return;
    before.current = shown;
    studio.current?.dive(shown);
    const calm = !layer.current?.animate || matchMedia("(prefers-reduced-motion: reduce)").matches;
    const box = calm ? null : studio.current?.rect();
    const small =
      box &&
      `inset(${box.top}px ${innerWidth - box.right}px ${innerHeight - box.bottom}px ${box.left}px round 14px)`;
    const grow = calm
      ? undefined
      : layer.current!.animate(
          small
            ? [
                { clipPath: small, opacity: 0 },
                { clipPath: small, opacity: 1, offset: 0.12 },
                { clipPath: "inset(0 round 0)", opacity: 1 },
              ]
            : [{ opacity: 0 }, { opacity: 1 }],
          {
            duration: small ? 720 : 160,
            easing: "cubic-bezier(.7,0,.2,1)",
            direction: shown ? "normal" : "reverse",
          },
        );
    if (shown) {
      layer.current!.scrollTop = 0;
      layer.current!.focus({ preventScroll: true });
      return () => grow?.cancel();
    }
    let live = true;
    const done = () => {
      if (!live) return;
      setClosing(false);
      if (from.current instanceof HTMLElement) from.current.focus({ preventScroll: true });
    };
    if (grow) {
      setClosing(true);
      grow.finished.then(done, () => {});
    } else done();
    return () => {
      live = false;
      setClosing(false);
      grow?.cancel();
    };
  }, [shown]);

  useEffect(() => {
    if (!working || busy) return;
    const leave = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !event.isComposing) close();
    };
    addEventListener("keydown", leave);
    return () => removeEventListener("keydown", leave);
  }, [working, busy]);

  const [overview, reload] = useOverview(
    ready && (!working || menu || tab === "progress" || tab === "bookings"),
    () => run(async () => void (await enter())),
  );
  const logout = () =>
    run(async () => {
      await api("POST", "/auth/logout");
      leave();
    });
  // 메뉴에 붙이는 할 일의 수. 진행 상황의 버튼과 같은 기준이다
  const counts: Partial<Record<Tab, number>> = {
    members: accounts?.filter(({ role }) => !role).length,
  };
  for (const work of overview?.runs ?? []) {
    const to = place(work);
    if (to) counts[to] = (counts[to] ?? 0) + 1;
  }
  const activeTab = me?.role === "USER" && ADMIN_ONLY.includes(tab) ? "uploads" : tab;
  return (
    <>
      <Home
        ref={studio}
        role={(ready && me?.role) || null}
        overview={overview}
        hidden={shown}
        go={open}
      />
      <header className="home-bar" inert={shown} aria-hidden={shown}>
        <Brand />
        {me && (
          <>
            <Who me={me} />
            {ready && (
              <IconButton
                label="업무 화면"
                icon="M8 4H5v17h14V4h-3M8 2.5h8V6H8zM8.5 11.5h7M8.5 16h5"
                onClick={() => open(tab)} // 마지막에 보던 화면. 적던 노트가 남는다
              />
            )}
            <SignButton out disabled={busy} onClick={logout} />
          </>
        )}
        {me === null && <SignButton onClick={() => open("progress")} />}
      </header>
      <div className="work" ref={layer} tabIndex={-1} hidden={!shown && !closing}>
        <header>
          {ready && (
            <Menu
              groups={MENUS.map(({ label, tabs }) => ({
                label,
                tabs: tabs.filter((name) => me.role === "ADMIN" || !ADMIN_ONLY.includes(name)),
              })).filter(({ tabs }) => tabs.length)}
              names={TABS}
              hints={HINTS}
              counts={counts}
              note={overview === null ? "할 일 수를 불러오지 못했어요" : undefined}
              open={menu}
              setOpen={setMenu}
              active={activeTab}
              busy={busy}
              go={open}
            />
          )}
          <Brand />
          {me && <Who me={me} />}
          {!stuck && (
            <IconButton
              label="작업실로 돌아가기"
              icon="M3.5 11.5 12 4l8.5 7.5M6 9.5V20h12V9.5M10 20v-6h4v6"
              disabled={busy}
              onClick={close}
            />
          )}
          {me && <SignButton out disabled={busy} onClick={logout} />}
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
          {me === null && (
            <Login
              run={run}
              enter={async () => {
                const found = await enter();
                if (found?.name && found.role) close(); // 로그인하면 메인에서 시작한다
              }}
            />
          )}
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
          {live && me.role && activeTab === "progress" && (
            <ProgressBoard overview={overview} role={me.role} go={open} />
          )}
          {live && me.role && activeTab === "bookings" && (
            <Bookings overview={overview} role={me.role} run={run} reload={reload} />
          )}
          {live && me.role === "ADMIN" && tab === "members" && (
            <Members me={me} accounts={accounts} busy={busy} run={run} refresh={refresh} />
          )}
          {live && me.role === "ADMIN" && tab === "adoptions" && (
            <Adoptions busy={busy} run={run} />
          )}
          {live && me.role === "ADMIN" && tab === "selections" && (
            <Selections busy={busy} run={run} />
          )}
          {live && me.role === "ADMIN" && tab === "schedule" && <Schedule busy={busy} run={run} />}
          {live && me.role === "ADMIN" && tab === "confirmations" && (
            <Confirmations busy={busy} run={run} />
          )}
          {live && me.role === "ADMIN" && tab === "publications" && (
            <Publications busy={busy} run={run} diagnose={(id) => open("recovery", id)} />
          )}
          {live && me.role === "ADMIN" && tab === "recovery" && (
            <Recovery initial={runId} busy={busy} run={run} />
          )}
          {live && tab === "reviews" && (me.role === "USER" || me.role === "ADMIN") && (
            <Reviews role={me.role} busy={busy} run={run} />
          )}
          {ready && activeTab === "uploads" && <Uploads busy={busy} run={run} />}
          {/* 역할이 바뀌면 새로 열어 다른 사람의 기록을 남기지 않는다 */}
          {live && activeTab === "history" && (
            <UploadHistory key={me.role} role={me.role} busy={busy} run={run} />
          )}
        </main>
      </div>
    </>
  );
}

function Brand() {
  return (
    <div className="brand">
      <img src="/logo.svg" alt="" />
      Reelforge
    </div>
  );
}

/** 이름 뱃지. 아직 이름을 정하지 않은 사람은 이메일로 보여 준다. */
function Who({ me }: { me: Me }) {
  return (
    <span className="who">
      <b>{me.name ?? me.email}</b> {me.role ? ROLES[me.role] : "승인 대기"}
    </span>
  );
}

function SignButton({ out, ...rest }: { out?: boolean; disabled?: boolean; onClick: () => void }) {
  return (
    <IconButton
      {...rest}
      label={out ? "로그아웃" : "로그인"}
      icon={out ? "M10 4H5v16h5M10 12h10m-4-4 4 4-4 4" : "M14 4h5v16h-5M4 12h10m-4-4 4 4-4 4"}
    />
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
