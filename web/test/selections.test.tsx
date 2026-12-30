// 콘티를 보지 않고 고르거나, 고를 수 없는 콘티를 고르지 못하는지 확인한다. 답을 보낸 뒤는 reviews.test.tsx가 본다
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { ApiError, type Run } from "../app/api";
import { Selections } from "../app/selections";

afterEach(cleanup);

const run: Run = (work) => void work().catch((error) => expect(error).toBeInstanceOf(ApiError));
const candidate = (key: string, more = {}) => ({
  key,
  score: 80,
  release: "CLEAR",
  board: { speaker_id: "ieum", title: `${key} 제목`, caption: "글", scenes: [] },
  findings: [],
  ...more,
});

function open(request: object, boards: [status: number, body?: unknown][]) {
  const sent: unknown[] = [];
  const asked = {
    request_id: "q",
    reason: "HUMAN_SELECT",
    held_id: "",
    choices: ["a@1", "b@1"],
    override: false,
    can_regenerate: true,
    error: "",
    ...request,
  };
  const found = { run_id: "r", working: false, status: "PENDING_SELECT", request: asked };
  vi.stubGlobal("fetch", async (path: string, init: RequestInit) => {
    if (init.method === "POST") {
      sent.push(JSON.parse(String(init.body)));
      return Response.json({ ...found, working: true });
    }
    if (path === "/admin/selections") return Response.json([found]);
    expect(path).toBe("/admin/selections/r/storyboards?request_id=q");
    const [status, body] = boards.shift()!;
    return Response.json(body ?? {}, { status });
  });
  render(<Selections busy={false} run={run} />);
  return sent;
}
const button = (name: string) => screen.getByRole<HTMLButtonElement>("button", { name });

test("고른 콘티로 영상을 만든다", async () => {
  const boards = [candidate("a@1"), candidate("b@1"), candidate("c@1", { score: 59 })];
  const sent = open({}, [[200, boards]]);
  await screen.findByText("c@1 제목");
  const radios = screen.getAllByLabelText("이 콘티 고르기");
  expect(radios.length).toBe(2);
  expect(button("이 콘티로 영상 만들기").disabled).toBe(true);
  fireEvent.click(radios[1]);
  fireEvent.click(button("이 콘티로 영상 만들기"));
  await screen.findByRole("button", { name: "지금 상태 보기" });
  expect(sent).toEqual([
    { request_id: "q", decision: "select", feedback: "", selected_id: "b@1" },
  ]);
});

test("내용을 읽지 못한 콘티는 고를 수 없고, 모두 못 읽었으면 다시 불러온다", async () => {
  open({}, [[503], [200, [candidate("a@1", { board: null }), candidate("b@1")]]]);
  fireEvent.click(await screen.findByRole("button", { name: "콘티 다시 불러오기" }));
  await screen.findByText("b@1 제목");
  const radios = screen.getAllByLabelText<HTMLInputElement>("이 콘티 고르기");
  expect(radios.map((radio) => radio.disabled)).toEqual([true, false]);
});

test("공유 확인이 안 된 콘티는 골라도 영상을 만들지 않는다고 알린다", async () => {
  open({}, [[200, [
    candidate("a@1", { release: "UNKNOWN" }),
    candidate("b@1"),
    candidate("c@1", { release: "UNKNOWN", release_reason: "EVALUATION_CHANGED" }),
  ]]]);
  await screen.findByText("a@1 제목");
  const [unchecked, checked] = screen.getAllByLabelText("이 콘티 고르기");
  expect(screen.getByText(/최신 평가 이력을 확인/)).toBeTruthy();
  expect(screen.getByText(/공유 가능 여부를 확인할 수 없어요/).textContent).toContain("이 상태에서는 영상 제작이 차단돼요.");
  fireEvent.click(unchecked);
  button("이 콘티로 정하기 (현재 제작 불가)");
  fireEvent.click(checked);
  button("이 콘티로 영상 만들기");
});

test("자료를 채우길 기다릴 때 폐기가 먼저 골라져 있지 않다", async () => {
  open({ reason: "EDIT_ON_HOLD", choices: [], held_id: "a@2", can_regenerate: false }, [
    [200, [candidate("a@2", { score: null })]],
  ]);
  await screen.findByText("a@2 제목");
  button("자료를 채웠으니 다시 평가하기");
});

test("기준 미달은 골라도 영상을 만들지 않는다고 알린다", async () => {
  open({ reason: "HUMAN_REVIEW_REQUIRED", choices: ["m@1"], override: true, can_regenerate: false }, [
    [200, [candidate("m@1", { score: 59 })]],
  ]);
  fireEvent.click(await screen.findByLabelText("이 콘티 고르기"));
  await screen.findByText(/현재 평가로는 콘티를 골라도 영상 제작으로 넘어가지 않아요/);
  expect(button("이 콘티로 정하기 (현재 제작 불가)").disabled).toBe(false);
});

test("기준 미달이면 이유를 꼭 받고, 할 수 없는 일은 보여 주지 않는다", async () => {
  open({ reason: "HUMAN_REVIEW_REQUIRED", choices: [], override: true, can_regenerate: false }, [
    [200, [candidate("m@1", { score: 59 })]],
  ]);
  await screen.findByText("m@1 제목");
  expect(screen.getAllByRole("radio")).toEqual([screen.getByLabelText("폐기하기")]);
  expect(screen.getByLabelText<HTMLTextAreaElement>("이유").required).toBe(true);
});
