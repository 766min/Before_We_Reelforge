// 저장됐는지 모르거나 적용되지 않은 시각을 바꿨다고 알리지 않는지 확인한다
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { afterEach, expect, test, vi } from "vitest";
import { ApiError, type Notice } from "../app/api";
import Page from "../app/page";
import { Schedule } from "../app/schedule";

afterEach(cleanup);

const MIDNIGHT = {
  saved: "0 0 * * *",
  applied: "0 0 * * *",
  next_run_at: "2026-12-30T00:00:00+09:00",
  timezone: "Asia/Seoul",
  choices: ["0 0 * * *", "0 6 * * *", "0 12 * * *", "0 18 * * *"],
};
const SIX = {
  ...MIDNIGHT,
  saved: "0 6 * * *",
  applied: "0 6 * * *",
  next_run_at: "2026-12-30T06:00:00+09:00",
};

/** page.tsx의 run처럼 한 번에 하나만 처리하고 안내를 보여 준다. */
function Host() {
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<Notice | void>();
  async function run(work: () => Promise<Notice | void>) {
    setBusy(true);
    try {
      setNotice(await work());
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
      setNotice({ text: error.message, error: true });
    } finally {
      setBusy(false);
    }
  }
  return (
    <>
      <div role={notice?.error ? "alert" : "status"}>{notice?.text}</div>
      <Schedule busy={busy} run={run} />
    </>
  );
}

/** 요청마다 차례로 답한다. 보낸 요청을 돌려준다. */
function open(...answers: [status: number, body?: object | string][]) {
  const sent: string[] = [];
  vi.stubGlobal("fetch", async (path: string, init: RequestInit) => {
    sent.push([init.method, path, init.body].filter(Boolean).join(" "));
    const [status, body] = answers.shift()!;
    if (status === 0) throw new TypeError("답을 받지 못함");
    if (typeof body === "string") return new Response(body, { status }); // 잘린 JSON
    return Response.json(body ?? {}, { status });
  });
  render(<Host />);
  return sent;
}

async function change(cron: string) {
  fireEvent.change(await screen.findByLabelText("실행 시각"), { target: { value: cron } });
  fireEvent.click(screen.getByRole("button", { name: "바꾸기" }));
}

test("지금 정제 시작은 예약 시각을 저장하지 않는다", async () => {
  const sent = open([200, MIDNIGHT], [200, { status: "empty" }]);
  fireEvent.click(await screen.findByRole("button", { name: "지금 정제 시작" }));
  await screen.findByText("지금 정제할 TIL이 없어요.");
  expect(sent).toEqual(["GET /admin/schedule", "POST /admin/schedule/run {}"]);
});

test("서버가 준 선택지로 바꾸고 다음 실행을 보여 준다", async () => {
  const sent = open([200, MIDNIGHT], [200, SIX]);
  await screen.findByText(/다음 실행: 2026년 12월 30일.* 00:00$/);
  expect(screen.getAllByRole("option").map((option) => option.textContent)).toEqual([
    "매일 0시",
    "매일 6시",
    "매일 12시",
    "매일 18시",
  ]);
  expect((screen.getByRole("button", { name: "바꾸기" }) as HTMLButtonElement).disabled).toBe(true);
  await change("0 6 * * *");
  await screen.findByText("자동 실행 시각을 매일 6시로 바꿨어요.");
  screen.getByText("지금 설정: 매일 6시 (한국 시간)");
  expect(sent).toEqual([
    "GET /admin/schedule",
    'PUT /admin/schedule {"scan_cron":"0 6 * * *"}',
  ]);
});

test("서버 오류 뒤에는 다시 보내지 않고 지금 설정으로 알린다", async () => {
  const sent = open([200, MIDNIGHT], [503], [200, { ...SIX, applied: "0 0 * * *" }]);
  await change("0 6 * * *");
  await screen.findByText("저장했지만 아직 적용되지 않았어요.");
  screen.getByText(/1분마다 다시 적용해요/);
  expect(screen.queryByText(/다음 실행/)).toBeNull();
  expect(sent.filter((line) => line.startsWith("PUT"))).toHaveLength(1);
});

test("저장하지 못했으면 옛 설정을 보여 준다", async () => {
  open([200, MIDNIGHT], [500], [200, MIDNIGHT]);
  await change("0 6 * * *");
  await screen.findByText("바꾸지 못했어요. 지금 설정을 확인해 주세요.");
  screen.getByText("지금 설정: 매일 0시 (한국 시간)");
});

test("답도 못 받고 다시 읽지도 못하면 확인하기 전에 또 바꿀 수 없다", async () => {
  open([200, MIDNIGHT], [0], [0], [200, SIX]);
  await change("0 6 * * *");
  await screen.findByText("저장됐는지 알 수 없어요. 다시 불러와 확인해 주세요.");
  expect(screen.queryByRole("button", { name: "바꾸기" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "설정 다시 불러오기" }));
  await screen.findByText("지금 설정: 매일 6시 (한국 시간)");
});

test("저장 답을 읽지 못하면 다시 한 번만 보내지 않고 실제 설정을 다시 읽는다", async () => {
  const sent = open([200, MIDNIGHT], [200, "{"], [200, SIX]);
  await change("0 6 * * *");
  await screen.findByText("자동 실행 시각을 매일 6시로 바꿨어요.");
  expect(sent.filter((line) => line.startsWith("PUT"))).toHaveLength(1);
});

test("저장 답도 다시 읽기도 못 읽으면 확인하기 전에 또 바꿀 수 없다", async () => {
  open([200, MIDNIGHT], [200, "{"], [200, "{"]);
  await change("0 6 * * *");
  await screen.findByText("저장됐는지 알 수 없어요. 다시 불러와 확인해 주세요.");
  expect(screen.queryByRole("button", { name: "바꾸기" })).toBeNull();
});

test("서버에 붙이지 않았으면 그렇게 알린다", async () => {
  open([404, { detail: "Not Found" }]);
  await screen.findByText("아직 서버에 연결되지 않아 쓸 수 없어요.");
  expect(screen.queryByRole("button")).toBeNull();
});

test("선택지에 없는 시각이 설정돼 있어도 그대로 보여 준다", async () => {
  open([200, { ...MIDNIGHT, saved: "30 1 * * mon", applied: "30 1 * * mon" }]);
  await screen.findByText("지금 설정: 30 1 * * mon (한국 시간)");
  expect((screen.getByLabelText("실행 시각") as HTMLSelectElement).value).toBe("30 1 * * mon");
});

/** 로그인한 사람의 전체 화면을 연다. roles는 역할을 물을 때마다 차례로 줄 답이다. */
function openPage(answer: [status: number, body?: object], ...roles: (string | null)[]) {
  const sent: string[] = [];
  vi.stubGlobal("fetch", async (path: string, init: RequestInit) => {
    sent.push(`${init.method} ${path}`);
    if (path === "/admin/schedule/run") return Response.json({ status: "started" });
    if (path === "/auth/me") {
      const role = roles.shift();
      return Response.json({ user_id: "u", email: "me@b.test", role, verify_code: "C", name: "나" });
    }
    if (path === "/admin/schedule" || (answer[0] !== 200 && path === "/admin/til-adoptions")) {
      return Response.json(answer[1] ?? {}, { status: answer[0] });
    }
    return Response.json([]);
  });
  render(<Page />);
  return sent;
}
const menu = () => screen.queryByRole("button", { name: "자동 실행" });
const openMenu = async () =>
  fireEvent.click(await screen.findByRole("button", { name: "자동 실행" }));

test("팀장이 자동 실행 메뉴에서 정제를 시작한다", async () => {
  const sent = openPage([200, MIDNIGHT], "ADMIN");
  await openMenu();
  fireEvent.click(await screen.findByRole("button", { name: "지금 정제 시작" }));
  await screen.findByText("정제를 시작했어요.");
  expect(sent).toContain("POST /admin/schedule/run");
});

test("팀장은 메뉴에서 자동 실행 시각을 연다", async () => {
  openPage([200, MIDNIGHT], "ADMIN");
  await openMenu();
  await screen.findByText("지금 설정: 매일 0시 (한국 시간)");
  expect(menu()!.getAttribute("aria-pressed")).toBe("true");
});

test("서버에 붙이지 않았어도 팀장 메뉴는 열리고 이유를 알린다", async () => {
  openPage([404, { detail: "Not Found" }], "ADMIN");
  await openMenu();
  await screen.findByText("아직 서버에 연결되지 않아 쓸 수 없어요.");
  expect(screen.getByRole("alert").textContent).toBe("");
});

test.each([
  ["팀원", "USER", "TIL 올리기"],
  ["승인 전인 사람", null, "승인을 기다리고 있어요"],
])("%s에게는 메뉴를 보여 주지 않고 설정도 부르지 않는다", async (_who, role, heading) => {
  const sent = openPage([200, MIDNIGHT], role);
  await screen.findByRole("heading", { name: heading });
  expect(menu()).toBeNull();
  expect(screen.queryByRole("button", { name: "TIL 확인" })).toBeNull();
  expect(sent).not.toContain("GET /admin/schedule");
});

test("그사이 팀장에서 팀원으로 바뀌었으면 팀원 화면으로 옮긴다", async () => {
  openPage([403, { detail: "권한이 없습니다." }], "ADMIN", "USER");
  await openMenu();
  await screen.findByRole("heading", { name: "TIL 올리기" });
  expect(menu()).toBeNull();
});

test("팀장은 메뉴에서 TIL 확인을 연다", async () => {
  const sent = openPage([200, MIDNIGHT], "ADMIN");
  fireEvent.click(await screen.findByRole("button", { name: "TIL 확인" }));
  await screen.findByText("확인할 TIL이 없어요.");
  expect(sent).toContain("GET /admin/til-adoptions");
});

test.each([
  [404, "아직 서버에 연결되지 않아 쓸 수 없어요."],
  [503, "목록을 불러오지 못했어요."],
])("TIL 확인이 %i이면 빈 목록과 구분해 알린다", async (status, text) => {
  openPage([status], "ADMIN");
  fireEvent.click(await screen.findByRole("button", { name: "TIL 확인" }));
  await screen.findByText(text);
  expect(screen.queryByText("확인할 TIL이 없어요.")).toBeNull();
});

test("TIL 확인에서 권한이 없다고 하면 팀원 화면으로 옮긴다", async () => {
  openPage([403, { detail: "권한이 없습니다." }], "ADMIN", "USER");
  fireEvent.click(await screen.findByRole("button", { name: "TIL 확인" }));
  await screen.findByRole("heading", { name: "TIL 올리기" });
  expect(screen.queryByRole("button", { name: "TIL 확인" })).toBeNull();
});
