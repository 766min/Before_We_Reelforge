// 메인에서 업무 화면으로 갔다가 돌아오는 길과, 위쪽 줄의 숫자를 확인한다. 3D는 없는 상태다
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { tally, week } from "../app/home";
import Page from "../app/page";
import { place, type Work } from "../app/progress";

beforeEach(() => history.replaceState(null, "", "/"));
afterEach(cleanup);

const work = (status: string, node: string, more = {}): Work => ({
  run_id: `${status}-${node}`,
  question: "Docker 볼륨은 왜 필요할까?",
  category: "docker",
  status,
  working: false,
  node,
  node_status: "WAITING",
  since: "2026-12-30T00:00:00Z",
  error: null,
  speaker: null,
  publish_at: null,
  cancelled: false,
  published_at: null,
  permalink: null,
  updated_at: "2026-12-30T00:00:00Z",
  ...more,
});
const runs = [
  work("HELD", "H00", { since: "2026-12-24T00:00:00Z" }),
  work("DRAFT", "P04", { working: true }),
  work("PENDING_SELECT", "H01"),
  work("RENDERING", "M03"),
  work("PENDING_APPROVAL", "H02", { speaker: "ieum" }),
  work("SCHEDULED", "V01"),
  work("PUBLISHED", "F01"),
  work("MANUAL_REQUIRED", "X01", { cancelled: true }),
];
const overview = { runs, queued: [], next_run_at: null };

function server(role: string) {
  const me = { user_id: "u", email: "u@b.test", role, verify_code: null, name: "사람" };
  let inside = false;
  vi.stubGlobal("fetch", async (path: string, init: RequestInit) => {
    const call = `${init.method} ${path}`;
    if (call === "POST /auth/login") inside = true;
    if (call === "GET /auth/me" && !inside) return new Response("{}", { status: 401 });
    const answers: Record<string, unknown> = { "GET /auth/me": me, "GET /progress": overview };
    return Response.json(answers[call] ?? []);
  });
}

test("노트는 지금 단계에 한 번만 세고 할 일이 있으면 그 화면으로 보낸다", () => {
  const now = new Date(2026, 11, 30);
  const shown = (role: "ADMIN" | "USER") =>
    tally(overview, role, now).map(({ name, count, to }) => `${name} ${count} ${to}`);
  expect(shown("ADMIN")).toEqual([
    "TIL 확인 1 adoptions",
    "콘티 비교 2 selections",
    "영상 제작 0 progress",
    "확인할 영상 1 reviews",
    "게시 예약 1 bookings",
    "지난주에 남은 노트 1 progress",
    "멈춘 노트 1 progress",
  ]);
  expect(shown("USER").slice(0, 2)).toEqual(["TIL 확인 1 progress", "콘티 비교 2 progress"]);
  expect(week(now)).toBe("26.12.28~27.1.3");
  expect(week(new Date(2026, 11, 27))).toBe("26.12.21~27");
});

test("메인에서 로그인하면 메인으로 돌아오고, 숫자를 눌러 업무 화면을 연다", async () => {
  server("USER");
  render(<Page />);
  fireEvent.click(await screen.findByRole("button", { name: "로그인" }));
  fireEvent.change(await screen.findByLabelText("이메일"), { target: { value: "u@b.test" } });
  fireEvent.change(screen.getByLabelText("비밀번호"), { target: { value: "long-password" } });
  fireEvent.click(screen.getByRole("button", { name: "로그인" }));
  fireEvent.click(await screen.findByRole("button", { name: "확인할 영상 1" }));
  await screen.findByText("확인할 영상이 없어요.");
  // 목록이 보인 직후에는 아직 처리 중이라 Esc를 받지 않을 수 있다
  await waitFor(() => {
    fireEvent.keyDown(window, { key: "Escape" });
    screen.getByRole("button", { name: "업무 화면" });
  });
  expect(screen.queryByText("확인할 영상이 없어요.")).toBeNull();
});

test("적던 노트는 메인에 다녀와도 남는다", async () => {
  server("USER");
  await fetch("/auth/login", { method: "POST" });
  render(<Page />);
  fireEvent.click(await screen.findByRole("button", { name: "업무 화면" }));
  fireEvent.click(await screen.findByRole("button", { name: "TIL 올리기" }));
  fireEvent.click(await screen.findByRole("button", { name: "글로 붙여 넣기" }));
  const box = await screen.findByLabelText("노트 내용");
  fireEvent.change(box, { target: { value: "# 적던 노트" } });
  fireEvent.click(screen.getByRole("button", { name: "작업실로 돌아가기" }));
  fireEvent.click(await screen.findByRole("button", { name: "업무 화면" }));
  await waitFor(() =>
    expect((screen.getByLabelText("노트 내용") as HTMLTextAreaElement).value).toBe("# 적던 노트"),
  );
});

test("메뉴에는 진행 상황과 같은 기준으로 할 일의 수를 붙인다", async () => {
  server("ADMIN");
  await fetch("/auth/login", { method: "POST" });
  render(<Page />);
  fireEvent.click(await screen.findByRole("button", { name: "업무 화면" }));
  await screen.findByRole("button", { name: "영상 확인, 할 일 1개" });
  const todo = screen.getAllByRole("button", { name: /할 일/ });
  const counted = todo.reduce((sum, one) => sum + Number(one.querySelector("b")!.textContent), 0);
  expect(counted).toBe(runs.filter((work) => place(work)).length);
  screen.getByRole("button", { name: "게시 예약" }); // 예약은 기다리면 되는 일이라 세지 않는다
});
