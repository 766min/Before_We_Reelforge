// 예약 목록과 팀장의 시각 변경·취소가 서버로 가는지 확인한다
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { Bookings } from "../app/bookings";
import type { Run } from "../app/api";
import type { Work } from "../app/progress";

afterEach(cleanup);

const work = (category: string, more = {}) =>
  ({
    ...{ run_id: category, category, status: "SCHEDULED", working: false },
    ...{ speaker: "ieum", video_version: 1, caption: null, publish_at: "2099-12-25T09:30:00Z", cancelled: false },
    ...more,
  }) as Work;
const runs = [
  work("예약"),
  work("지남", { publish_at: "2020-01-01T00:00:00Z" }),
  work("취소됨", { status: "MANUAL_REQUIRED", cancelled: true }),
  work("승인 전", { status: "PENDING_APPROVAL", publish_at: null }),
];

function open(
  role: "USER" | "ADMIN",
  answer = () => new Response(null, { status: 204 }),
  shown = runs,
) {
  const calls: string[] = [];
  vi.stubGlobal("fetch", async (path: string, init: RequestInit) => {
    calls.push(`${init.method} ${decodeURIComponent(path)} ${init.body ?? ""}`.trim());
    return answer();
  });
  const reload = vi.fn(async () => {});
  const overview = { runs: shown, queued: [], next_run_at: null };
  const said: string[] = [];
  const run: Run = (go) =>
    void go().then(
      (notice) => said.push(`됨 ${notice?.text}`),
      (error) => said.push(error.message),
    );
  render(<Bookings overview={overview} role={role} run={run} reload={reload} />);
  return { calls, reload, said };
}

test("팀장은 한국 시각으로 옮기고, 한 번 더 물은 뒤 취소한다", async () => {
  const { calls, reload } = open("ADMIN");
  screen.getByText(/오후 6:30에 올라가요/);
  fireEvent.click(screen.getByRole("button", { name: /^예약 \(.*시각 바꾸기$/ }));
  const at = screen.getByLabelText<HTMLInputElement>(/새 게시 시각/);
  expect(at.value).toBe("2099-12-25T18:30");
  fireEvent.change(at, { target: { value: "2099-12-26T08:00" } });
  fireEvent.click(screen.getByRole("button", { name: "이 시각으로 바꾸기" }));
  await waitFor(() => expect(reload).toHaveBeenCalledTimes(1));
  fireEvent.click(await screen.findByRole("button", { name: /^예약 \(.*예약 취소$/ }));
  expect(calls).toEqual([
    'POST /admin/bookings/예약/time {"publish_at":"2099-12-26T08:00:00+09:00"}',
  ]);
  fireEvent.click(screen.getByRole("button", { name: "예약 취소하기" }));
  await waitFor(() => expect(calls[1]).toBe("POST /admin/bookings/예약/cancel"));
  // 시각이 지났거나 취소한 예약은 바꿀 수 없다
  expect(screen.queryByRole("button", { name: /지남|취소됨/ })).toBeNull();
});

test("노션에 적지 못했으면 됐다고 하지 않고 다시 누를 수 있게 둔다", async () => {
  const { reload, said } = open("ADMIN", () =>
    Response.json({ detail: "노션 카드에는 적지 못했어요." }, { status: 502 }),
  );
  fireEvent.click(screen.getByRole("button", { name: /^예약 \(.*시각 바꾸기$/ }));
  fireEvent.click(screen.getByRole("button", { name: "이 시각으로 바꾸기" }));
  await waitFor(() => expect(said).toEqual(["노션 카드에는 적지 못했어요."]));
  expect(reload).toHaveBeenCalledTimes(1);
  screen.getByRole("button", { name: "이 시각으로 바꾸기" });
});

test("대주제, 화자, 시각이 모두 같아도 고른 실행만 취소한다", async () => {
  const same = (run_id: string, video_version: number, caption: string) =>
    work("docker", { run_id, video_version, caption });
  const { calls, said } = open("ADMIN", undefined, [
    same("aaaaaaaa1111", 1, "볼륨을 지우면"),
    same("bbbbbbbb2222", 2, "이미지를 줄이면"),
  ]);
  screen.getByText("볼륨을 지우면");
  fireEvent.click(
    screen.getByRole("button", { name: "docker (영상 2판 · 실행 bbbbbbbb) 예약 취소" }),
  );
  // 되돌릴 수 없으므로 확인하는 곳에도 무엇을 취소하는지 적는다
  const asked = screen.getByText("이 릴스를 올리지 않을까요?").parentElement!;
  expect(asked.textContent).toMatch(/영상 2판 · 실행 bbbbbbbb.*이미지를 줄이면/);
  fireEvent.click(screen.getByRole("button", { name: "예약 취소하기" }));
  await waitFor(() => expect(said).toHaveLength(1));
  expect(calls).toEqual(["POST /admin/bookings/bbbbbbbb2222/cancel"]);
  expect(said[0]).toContain("실행 bbbbbbbb");
});

test("팀원은 보기만 한다", () => {
  open("USER");
  screen.getByText("예약");
  expect(screen.queryByText("승인 전")).toBeNull();
  expect(screen.queryAllByRole("button")).toEqual([]);
});

test("바로 올리기는 요청한 시각을 확인 중으로 보이고 바꾸는 버튼이 없다", () => {
  const asked = work("즉시", { publish_at: null, requested_at: "2099-12-25T09:30:00Z" });
  open("ADMIN", undefined, [asked]);
  screen.getByText(/바로 게시를 요청해 확인 중이에요/);
  expect(screen.queryByText(/에 올라가요/)).toBeNull();
  expect(screen.queryByRole("button", { name: /시각 바꾸기|예약 취소/ })).toBeNull();
});
