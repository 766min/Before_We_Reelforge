// 답을 받지 못했거나 일부만 저장됐을 때 같은 업로드로 이어서 보내는지 확인한다
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import Page from "../app/page";

afterEach(cleanup);

const row = (file_number: number, file_name: string, status: string, reason: string | null = null) => ({
  file_number,
  file_name,
  status,
  failure_reason: reason,
});

/** 로그인한 사람의 화면을 열고, 올리기 요청마다 차례로 답한다. 보낸 내용을 돌려준다. */
function open(role: string, ...answers: [status: number, body?: unknown][]) {
  const sent: FormData[] = [];
  vi.stubGlobal("fetch", async (path: string, init: RequestInit) => {
    if (path === "/auth/me") {
      return Response.json({ user_id: "u", email: "me@b.test", role, verify_code: null });
    }
    if (path === "/admin/users") return Response.json([]);
    expect(`${init.method} ${path}`).toBe("POST /uploads");
    expect(init.headers).toBeUndefined(); // 직접 적으면 서버가 파일을 나누지 못한다
    sent.push(init.body as FormData);
    const [status, body] = answers.shift()!;
    if (status === 0) throw new TypeError("답을 받지 못함");
    return Response.json(body ?? {}, { status });
  });
  render(<Page />);
  return sent;
}

const press = async (name: string) => fireEvent.click(await screen.findByRole("button", { name }));
async function pick(...names: string[]) {
  const files = names.map((name) => new File(["글"], name));
  fireEvent.change(await screen.findByLabelText("TIL 파일"), { target: { files } });
}
// jsdom은 시험에서 넣은 파일을 필수 칸 검사에서 보지 못해 버튼 대신 폼을 바로 보낸다
const upload = async () => fireEvent.submit((await screen.findByRole("button", { name: "올리기" })).closest("form")!);
const confirm = () => fireEvent.click(screen.getByRole("checkbox"));

test("파일마다 결과와 이유를 보여 준다", async () => {
  const sent = open("USER", [
    200,
    [row(1, "a.md", "SAVED"), row(2, "b.png", "FAILED", ".md 파일만 올릴 수 있습니다.")],
  ]);
  await pick("a.md", "b.png");
  confirm();
  await upload();
  await screen.findByText("2개 중 1개를 저장했어요");
  screen.getByText(".md 파일만 올릴 수 있습니다.");
  // .md가 아닌 파일은 다시 보내도 소용없다
  expect(screen.queryByRole("button", { name: "다시 보내기" })).toBeNull();
  expect(sent[0].getAll("file").map((file) => (file as File).name)).toEqual(["a.md", "b.png"]);
  expect(sent[0].get("sharing")).toBe("ALLOWED");
});

test("직접 확인하지 않으면 공유 여부를 모르는 것으로 보낸다", async () => {
  const sent = open("USER", [400], [400], [400]);
  await pick("a.md");
  await upload();
  await screen.findByRole("alert");
  confirm();
  // 고른 것을 바꾸면 다시 확인해야 한다
  fireEvent.click(screen.getByLabelText("보내면 안 돼요"));
  await upload();
  await vi.waitFor(() => expect(sent).toHaveLength(2));
  await vi.waitFor(() => expect(screen.getByRole("main").inert).toBeFalsy());
  confirm();
  await upload();
  await vi.waitFor(() => expect(sent).toHaveLength(3));
  expect(sent.map((form) => form.get("sharing"))).toEqual(["UNKNOWN", "UNKNOWN", "FORBIDDEN"]);
});

test("답을 못 받으면 같은 업로드로 다시 보내고, 파일을 바꾸면 새 업로드가 된다", async () => {
  const sent = open("USER", [0], [500], [200, [row(1, "a.md", "SAVED")]], [
    200,
    [row(1, "b.md", "SAVED")],
  ]);
  await pick("a.md");
  for (let n = 1; n <= 2; n++) {
    await upload();
    await screen.findByText(/두 번 저장되지 않아요/);
    await vi.waitFor(() => expect(sent).toHaveLength(n));
    await vi.waitFor(() => expect(screen.getByRole("main").inert).toBeFalsy());
  }
  await upload();
  await press("다른 파일 올리기");
  await pick("b.md");
  await upload();
  await screen.findByText("1개 중 1개를 저장했어요");
  const ids = sent.map((form) => form.get("upload_id"));
  expect(new Set(ids.slice(0, 3)).size).toBe(1);
  expect(ids[3]).not.toBe(ids[0]);
});

test("저장하지 못한 파일은 같은 업로드로 다시 보낸다", async () => {
  const sent = open("USER", [200, [row(1, "a.md", "PENDING")]], [200, [row(1, "a.md", "SAVED")]]);
  await pick("a.md");
  await upload();
  await screen.findByText(/10분쯤 뒤에 다시/);
  await press("다시 보내기");
  await screen.findByText("1개 중 1개를 저장했어요");
  expect(sent[1].get("upload_id")).toBe(sent[0].get("upload_id"));
});

test("팀장도 TIL을 올릴 수 있다", async () => {
  open("ADMIN");
  await press("TIL 올리기");
  await screen.findByLabelText("TIL 파일");
});
