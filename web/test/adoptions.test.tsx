// 본문을 보지 못한 승인이나 이유 없는 반려를 보내지 않고, 저장됐는지 모르는 답을 성공으로 알리지 않는지
// 확인한다. 본문은 가짜 자료다
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { Adoption, type Texts } from "../app/adoptions";
import { ApiError, type Notice, type Run } from "../app/api";

afterEach(cleanup);

const APPROVE = "네, 이 TIL을 써요";
const REJECT = "아니요, 여기서 끝내요";
const TEXTS: Texts = {
  originals: [
    { name: "S01", text: "첫째 원문" },
    { name: "S02", text: "둘째 원문" },
  ],
  refined: "정제한 글",
};

/** 서버의 답을 정해 두고 화면을 연다. status 0은 답이 끊긴 것이다. */
function open(status: number, answer: object = {}, texts: Texts | null = TEXTS) {
  const sent: unknown[] = [];
  const notices: Notice[] = [];
  vi.stubGlobal("fetch", async (path: string, init: RequestInit) => {
    sent.push([init.method, path, JSON.parse(String(init.body))]);
    if (!status) throw new TypeError("끊김");
    return Response.json(answer, { status });
  });
  const run: Run = (work) =>
    void work()
      .then((notice) => notices.push(notice as Notice))
      .catch((error) => {
        expect(error).toBeInstanceOf(ApiError);
        notices.push({ text: error.message, error: true });
      });
  const asked = {
    request_id: "run-1:H00:TIL-DOC-001@1",
    reason: "원문과 비교한 결과가 없습니다.",
    normalized_ref: "TIL-DOC-001@1",
  };
  render(<Adoption runId="run-1" asked={asked} texts={texts} run={run} />);
  return { sent, notices };
}
const button = () => screen.getByRole<HTMLButtonElement>("button");
const write = (value: string) =>
  fireEvent.change(screen.getByRole("textbox"), { target: { value } });
function answer(label: string, feedback = "") {
  fireEvent.click(screen.getByLabelText(label));
  write(feedback);
  fireEvent.click(button());
}

test("무엇을 왜 묻는지 보여 주고, 미리 골라 둔 답이 없다", () => {
  open(200);
  screen.getByText("TIL-DOC-001@1");
  screen.getByText("원문과 비교한 결과가 없습니다.");
  expect(button().disabled).toBe(true);
});

test("원문을 모두 정제본과 나란히 보여 주고, 답이 저장되면 치운다", async () => {
  open(200, { run_status: "DISCARDED" });
  const originals = within(screen.getByRole("region", { name: "원문" }));
  originals.getByText("첫째 원문");
  originals.getByText("둘째 원문");
  within(screen.getByRole("region", { name: "정제본" })).getByText("정제한 글");
  answer(REJECT, "빠진 내용이 있어요");
  await screen.findByText("반려했어요. 이 작업은 끝났어요.");
  expect(screen.queryByText("정제한 글")).toBeNull();
});

test.each([
  ["불러오지 못했으면", null],
  ["원문이 없으면", { originals: [], refined: "정제한 글" }],
])("본문을 %s 승인은 막고 반려는 할 수 있다", (_, texts) => {
  open(200, {}, texts);
  fireEvent.click(screen.getByLabelText(APPROVE));
  expect(button().disabled).toBe(true);
  fireEvent.click(screen.getByLabelText(REJECT));
  write("본문을 볼 수 없어요");
  expect(button().disabled).toBe(false);
});

test("본문을 불러오는 동안에는 승인할 수 없다", () => {
  const asked = { request_id: "q", reason: "이유", normalized_ref: "TIL-DOC-001@1" };
  render(<Adoption runId="run-1" asked={asked} run={() => {}} />);
  screen.getByText("본문을 불러오고 있어요.");
  fireEvent.click(screen.getByLabelText(APPROVE));
  expect(button().disabled).toBe(true);
});

test("승인은 의견 없이 보낼 수 있다", async () => {
  const { sent, notices } = open(200, { run_status: "PENDING_APPROVAL" });
  answer(APPROVE);
  await screen.findByText("승인했고 영상도 만들었어요. 영상 확인에서 봐 주세요.");
  // 서버는 이 세 칸만 받는다. 누가 답했는지는 로그인 정보로 채운다 (adoption_api.py)
  expect(sent).toEqual([
    [
      "POST",
      "/admin/til-adoptions/run-1",
      { request_id: "run-1:H00:TIL-DOC-001@1", decision: "approve", feedback: "" },
    ],
  ]);
  expect(notices[0].error).toBe(false);
});

test("반려는 이유를 적어야 보낸다", async () => {
  const { sent } = open(200, { run_status: "DISCARDED" });
  fireEvent.click(screen.getByLabelText(REJECT));
  expect(button().disabled).toBe(true);
  write(" \n ");
  expect(button().disabled).toBe(true);
  write("원문의 실습 결과가 빠졌어요");
  fireEvent.click(button());
  await screen.findByText("반려했어요. 이 작업은 끝났어요.");
  expect(sent).toHaveLength(1);
  expect(sent[0]).toContainEqual({
    request_id: "run-1:H00:TIL-DOC-001@1",
    decision: "reject",
    feedback: "원문의 실습 결과가 빠졌어요",
  });
});

test.each(["HELD", "FAILED", "MANUAL_REQUIRED"])(
  "승인했어도 %s로 멈췄으면 성공으로 알리지 않는다",
  async (run_status) => {
    const { notices } = open(200, { run_status });
    answer(APPROVE);
    await screen.findByText(/다음 단계로 가지 못하고 멈췄어요/);
    expect(notices[0].error).toBe(true);
  },
);

test.each([
  [0, /저장됐는지 알 수 없어요/],
  [500, /저장됐는지 알 수 없어요/],
  [503, /저장됐는지 알 수 없어요/],
  [409, /이미 답했거나 내용이 바뀐 요청/],
])("%i이면 같은 요청에 다시 답하지 못하게 한다", async (status, text) => {
  const { sent, notices } = open(status);
  answer(APPROVE);
  await screen.findByText(text);
  expect(screen.queryByRole("button")).toBeNull();
  expect(notices[0].error).toBe(true);
  expect(sent.length).toBe(1);
});

test.each([403, 404, 422])("%i로 거절되면 쓴 답을 남긴다", async (status) => {
  const { notices } = open(status, { detail: "거절한 이유" });
  answer(REJECT, "다시 확인해야 해요");
  await vi.waitFor(() => expect(notices).toEqual([{ text: "거절한 이유", error: true }]));
  expect(screen.getByRole<HTMLTextAreaElement>("textbox").value).toBe("다시 확인해야 해요");
  expect(button().disabled).toBe(false);
});
