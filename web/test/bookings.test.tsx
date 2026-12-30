// 예약 목록과 팀장의 시각 변경·취소가 서버로 가는지 확인한다
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { Bookings } from "../app/bookings";
import type { Run } from "../app/api";
import type { Work } from "../app/progress";

afterEach(cleanup);

const work = (question: string, more = {}) =>
  ({
    ...{ run_id: question, question, category: "docker", status: "SCHEDULED", working: false },
    ...{ speaker: "ieum", publish_at: "2099-12-25T09:30:00Z", cancelled: false },
    ...more,
  }) as Work;
const runs = [
  work("예약"),
  work("지남", { publish_at: "2020-01-01T00:00:00Z" }),
  work("취소됨", { status: "MANUAL_REQUIRED", cancelled: true }),
  work("승인 전", { status: "PENDING_APPROVAL", publish_at: null }),
];

function open(role: "USER" | "ADMIN", answer = () => new Response(null, { status: 204 })) {
  const calls: string[] = [];
  vi.stubGlobal("fetch", async (path: string, init: RequestInit) => {
    calls.push(`${init.method} ${decodeURIComponent(path)} ${init.body ?? ""}`.trim());
    return answer();
  });
  const reload = vi.fn(async () => {});
  const overview = { runs, queued: [], next_run_at: null };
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
  fireEvent.click(screen.getByRole("button", { name: "예약 시각 바꾸기" }));
  const at = screen.getByLabelText<HTMLInputElement>(/새 게시 시각/);
  expect(at.value).toBe("2099-12-25T18:30");
  fireEvent.change(at, { target: { value: "2099-12-26T08:00" } });
  fireEvent.click(screen.getByRole("button", { name: "이 시각으로 바꾸기" }));
  await waitFor(() => expect(reload).toHaveBeenCalledTimes(1));
  fireEvent.click(await screen.findByRole("button", { name: "예약 예약 취소" }));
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
  fireEvent.click(screen.getByRole("button", { name: "예약 시각 바꾸기" }));
  fireEvent.click(screen.getByRole("button", { name: "이 시각으로 바꾸기" }));
  await waitFor(() => expect(said).toEqual(["노션 카드에는 적지 못했어요."]));
  expect(reload).toHaveBeenCalledTimes(1);
  screen.getByRole("button", { name: "이 시각으로 바꾸기" });
});

test("팀원은 보기만 한다", () => {
  open("USER");
  screen.getByText("예약");
  expect(screen.queryByText("승인 전")).toBeNull();
  expect(screen.queryAllByRole("button")).toEqual([]);
});
