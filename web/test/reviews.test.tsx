// 영상 검수의 답이 받아들여지지 않았거나 저장됐는지 모를 때, 됐다고 알리지 않는지 확인한다
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import Page from "../app/page";

afterEach(cleanup);

const MEMBER = { user_id: "u", email: "me@b.test", role: "USER", verify_code: null, name: "유" };
const ADMIN = { ...MEMBER, role: "ADMIN" };
const asked = (id: string, more = {}) => ({
  request_id: id,
  qc: true,
  score_change: null,
  caption: `${id} 글`,
  channel_id: "channel",
  publish_at: "",
  publish_at_passed: true,
  can_retry: true,
  error: "",
  ...more,
});
const review = (request: object | null, more = {}) => ({
  run_id: "r",
  working: false,
  status: "PENDING_APPROVAL",
  request,
  ...more,
});

/** 주소마다 차례로 줄 답. 정하지 않은 요청이 오면 실패한다. */
function server(answers: Record<string, [status: number, body?: unknown][]>) {
  const sent: unknown[] = [];
  vi.stubGlobal("fetch", async (path: string, init: RequestInit) => {
    const next = answers[`${init.method} ${path}`]?.shift();
    if (!next) throw new Error(`정하지 않은 요청: ${init.method} ${path}`);
    if (init.method === "POST") sent.push(JSON.parse(String(init.body)));
    const [status, body] = next;
    if (status === 0) throw new TypeError("답을 받지 못함");
    return new Response(JSON.stringify(body ?? {}), { status });
  });
  return sent;
}

async function approve() {
  fireEvent.loadedData(await screen.findByLabelText("완성된 영상"));
  fireEvent.change(await screen.findByLabelText(/게시 시각/), {
    target: { value: "2099-12-25T09:00" },
  });
  fireEvent.click(screen.getByRole("button", { name: "승인하기" }));
}

test("팀원은 본 영상을 한국 시각으로 승인한다", async () => {
  const sent = server({
    "GET /auth/me": [[200, MEMBER]],
    "GET /reviews": [[200, [review(asked("q:0"))]]],
    "POST /reviews/r": [[200, review(null, { status: "SCHEDULED" })]],
  });
  render(<Page />);
  fireEvent.click(await screen.findByRole("button", { name: "영상 확인" }));
  await approve();
  expect((await screen.findByRole("status")).textContent).toMatch(/예약했어요/);
  expect(sent).toEqual([
    { request_id: "q:0", decision: "approve", publish_at: "2099-12-25T09:00:00+09:00" },
  ]);
  expect(screen.queryByText("어떻게 할까요?")).toBeNull();
});

test.each([
  ["바로 올리기 (약 3분 뒤)", 3],
  ["5분 뒤", 5],
  ["10분 뒤", 10],
])("%s를 고르면 승인을 누른 때부터 센 시각을 보낸다", async (name, minutes) => {
  const sent = server({
    "GET /auth/me": [[200, MEMBER]],
    "GET /reviews": [[200, [review(asked("q:0"))]]],
    "POST /reviews/r": [[200, review(null, { status: "SCHEDULED" })]],
  });
  render(<Page />);
  fireEvent.click(await screen.findByRole("button", { name: "영상 확인" }));
  fireEvent.loadedData(await screen.findByLabelText("완성된 영상"));
  const option = screen.getByRole<HTMLOptionElement>("option", { name });
  fireEvent.change(screen.getByLabelText("게시 시점"), { target: { value: option.value } });
  expect(screen.queryByLabelText(/게시 시각/)).toBeNull();
  const clicked = Date.parse("2099-12-25T00:00:00Z");
  const clock = vi.spyOn(Date, "now").mockReturnValue(clicked);
  fireEvent.click(screen.getByRole("button", { name: "승인하기" }));
  clock.mockRestore();
  await screen.findByRole("status");
  const publish_at = new Date(clicked + minutes * 60_000).toISOString();
  expect(sent).toEqual([{ request_id: "q:0", decision: "approve", publish_at }]);
});

test("빠른 선택을 골랐다가 돌아와도 직접 정한 시각을 보낸다", async () => {
  const first = { publish_at: "2099-01-01T00:00:00+00:00", publish_at_passed: false };
  const sent = server({
    "GET /auth/me": [[200, MEMBER]],
    "GET /reviews": [[200, [review(asked("q:0", first))]]],
    "POST /reviews/r": [[200, review(null, { status: "SCHEDULED" })]],
  });
  render(<Page />);
  fireEvent.click(await screen.findByRole("button", { name: "영상 확인" }));
  fireEvent.loadedData(await screen.findByLabelText("완성된 영상"));
  const at = () => screen.getByLabelText<HTMLInputElement>(/게시 시각/);
  expect(at().value).toBe("2099-01-01T09:00");
  fireEvent.change(at(), { target: { value: "2099-12-25T09:00" } });
  fireEvent.change(screen.getByLabelText("게시 시점"), { target: { value: "5" } });
  fireEvent.change(screen.getByLabelText("게시 시점"), { target: { value: "" } });
  expect(at().value).toBe("2099-12-25T09:00");
  fireEvent.click(screen.getByRole("button", { name: "승인하기" }));
  await screen.findByRole("status");
  expect(sent).toEqual([
    { request_id: "q:0", decision: "approve", publish_at: "2099-12-25T09:00:00+09:00" },
  ]);
});

test("서버가 답을 받지 않으면 이유를 보여 주고 쓰던 값을 남긴다", async () => {
  server({
    "GET /auth/me": [[200, MEMBER]],
    "GET /reviews": [[200, [review(asked("q:0"))]]],
    "POST /reviews/r": [[200, review(asked("q:0", { error: "미래 시각이어야 합니다." }))]],
  });
  render(<Page />);
  fireEvent.click(await screen.findByRole("button", { name: "영상 확인" }));
  await approve();
  await screen.findByText("미래 시각이어야 합니다.");
  expect(screen.getByLabelText<HTMLInputElement>(/게시 시각/).value).toBe("2099-12-25T09:00");
});

test("답을 못 받으면 다시 보내지 않고 지금 상태를 확인한다", async () => {
  const sent = server({
    "GET /auth/me": [[200, MEMBER]],
    "GET /reviews": [[200, [review(asked("q:0"))]]],
    "POST /reviews/r": [[0]],
    "GET /reviews/r": [[200, review(asked("q:0"), { working: true })]],
  });
  render(<Page />);
  fireEvent.click(await screen.findByRole("button", { name: "영상 확인" }));
  await approve();
  await screen.findByRole("button", { name: "지금 상태 보기" });
  expect(screen.queryByRole("button", { name: "승인하기" })).toBeNull();
  expect(sent.length).toBe(1);
});

test.each([0, 503])("승인 응답이 %i이고 다른 탭이 예약해도 내 답은 미확인이다", async (code) => {
  const sent = server({
    "GET /auth/me": [[200, MEMBER]],
    "GET /reviews": [[200, [review(asked("q:0"))]]],
    "POST /reviews/r": [[code]],
    "GET /reviews/r": [[200, review(null, { status: "SCHEDULED" })]],
  });
  render(<Page />);
  fireEvent.click(await screen.findByRole("button", { name: "영상 확인" }));
  await approve();
  expect((await screen.findByRole("alert")).textContent).toMatch(/내 답이 저장됐는지 확인/);
  expect(screen.getByRole("status").textContent).toBe("");
  expect(sent).toHaveLength(1);
});

test("상태도 확인하지 못하면 목록을 다시 불러오기 전에는 보낼 수 없다", async () => {
  server({
    "GET /auth/me": [[200, MEMBER]],
    "GET /reviews": [[200, [review(asked("q:0"))]]],
    "POST /reviews/r": [[503]],
    "GET /reviews/r": [[503]],
  });
  render(<Page />);
  fireEvent.click(await screen.findByRole("button", { name: "영상 확인" }));
  await approve();
  await screen.findByText("목록을 불러오지 못했어요.");
  expect(screen.queryByRole("button", { name: "승인하기" })).toBeNull();
});

test("그사이 영상이 바뀌면 새 영상을 보여 주고 앞에 쓴 답은 지운다", async () => {
  server({
    "GET /auth/me": [[200, MEMBER]],
    "GET /reviews": [[200, [review(asked("q:0"))]]],
    "POST /reviews/r": [[409, { detail: "내용이 바뀐 영상이에요." }]],
    "GET /reviews/r": [[200, review(asked("new:1"))]],
  });
  render(<Page />);
  fireEvent.click(await screen.findByRole("button", { name: "영상 확인" }));
  await approve();
  await screen.findByText("내용이 바뀐 영상이에요.");
  await screen.findByText("new:1 글");
  expect(screen.getByRole<HTMLButtonElement>("button", { name: "승인하기" }).disabled).toBe(true);
  expect(screen.getByLabelText<HTMLInputElement>(/게시 시각/).value).toBe("");
});

test("팀장은 이유를 적어 다시 만들게 한다", async () => {
  const sent = server({
    "GET /auth/me": [[200, ADMIN]],
    "GET /admin/users": [[200, []]],
    "GET /reviews": [[200, [review(asked("q:0"))]]],
    "POST /reviews/r": [[200, review(null, { working: true, status: "RENDERING" })]],
  });
  render(<Page />);
  fireEvent.click(await screen.findByRole("button", { name: "영상 확인" }));
  fireEvent.change(await screen.findByLabelText("어떻게 할까요?"), {
    target: { value: "redo_video" },
  });
  fireEvent.change(screen.getByLabelText("이유"), { target: { value: "자막이 잘려요" } });
  fireEvent.click(screen.getByRole("button", { name: "영상만 다시 만들기" }));
  await screen.findByRole("button", { name: "지금 상태 보기" });
  expect(sent).toEqual([
    { request_id: "q:0", decision: "redo_video", feedback: "자막이 잘려요" },
  ]);
});

test("영상을 볼 수 없거나 품질 검사에 걸리면 승인할 수 없다", async () => {
  const sent = server({
    "GET /auth/me": [[200, MEMBER]],
    "GET /reviews": [
      [200, [review(asked("q:0")), review(asked("bad:0", { qc: false }), { run_id: "s" })]],
    ],
  });
  const { container } = render(<Page />);
  fireEvent.click(await screen.findByRole("button", { name: "영상 확인" }));
  await screen.findByText("q:0 글");
  const buttons = screen.getAllByRole<HTMLButtonElement>("button", { name: "승인하기" });
  expect(buttons.map((button) => button.disabled)).toEqual([true, true]);
  fireEvent.click(buttons[0]);
  expect(sent).toEqual([]);
  container.querySelectorAll("video").forEach((video) => fireEvent.loadedData(video));
  expect(buttons.map((button) => button.disabled)).toEqual([false, true]);
  fireEvent.error(container.querySelector("video")!);
  expect(buttons[0].disabled).toBe(true);
});

test("서버에 붙이지 않은 기능은 그렇다고 알린다", async () => {
  server({ "GET /auth/me": [[200, MEMBER]], "GET /reviews": [[404, { detail: "Not Found" }]] });
  render(<Page />);
  fireEvent.click(await screen.findByRole("button", { name: "영상 확인" }));
  await screen.findByText("아직 서버에 연결되지 않아 쓸 수 없어요.");
});
