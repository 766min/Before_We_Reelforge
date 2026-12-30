// 답을 받지 못했거나 일부만 저장됐을 때 같은 업로드로 이어서 보내는지 확인한다
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import Page from "../app/page";

let topicRows = [
  { topic_id: "docker", category: "docker" },
  { topic_id: "testing", category: "testing" },
];
let originalRows: {
  source_id: string;
  file_name: string;
  revision: string;
  topic_id: string | null;
}[] = [];
afterEach(() => {
  cleanup();
  topicRows = [
    { topic_id: "docker", category: "docker" },
    { topic_id: "testing", category: "testing" },
  ];
  originalRows = [];
});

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
      return Response.json({ user_id: "u", email: "me@b.test", role, verify_code: null, name: "나" });
    }
    if (path === "/admin/users") return Response.json([]);
    if (path === "/uploads/topics") return Response.json(topicRows);
    if (path === "/uploads/originals") return Response.json(originalRows);
    if (path === "/uploads/originals/S01/topic") {
      expect(init.method).toBe("POST");
      expect((init.body as FormData).get("topic_id")).toBe("docker");
      return Response.json({ topic_id: "docker" });
    }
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
  await screen.findAllByRole("option", { name: "docker" });
  await vi.waitFor(() => expect(screen.getByRole("main").inert).toBeFalsy());
  for (let index = 0; index < names.length; index++) {
    const select = screen.getAllByLabelText("대주제")[index] as HTMLSelectElement;
    fireEvent.change(select, { target: { value: "docker" } });
    expect(select.value).toBe("docker");
  }
}
// jsdom은 시험에서 넣은 파일을 필수 칸 검사에서 보지 못해 버튼 대신 폼을 바로 보낸다
const upload = async () => fireEvent.submit((await screen.findByRole("button", { name: "올리기" })).closest("form")!);
const confirm = () => fireEvent.click(screen.getByRole("checkbox"));

test.each([
  [false, "UNKNOWN", /동의 미확인.*처음 올린 분이.*같은 파일/],
  [true, "ALLOWED", /동의 완료.*정제 대상이에요/],
  [true, "FORBIDDEN", /공유 금지.*정제 대상이 아니에요/],
  [true, null, /정제 대상 여부를 확인할 수 없어요/],
] as const)("첫 요청 확인 %s, 서버 결정 %s", async (checked, sharing, message) => {
  const sent = open("USER", [200, [{ ...row(1, "a.md", "SAVED"), sharing, uploader_confirmed: true }]]);
  await pick("a.md");
  if (checked) confirm();
  await upload();
  await screen.findByText(message);
  expect(sent).toHaveLength(1);
  expect(sent[0].get("sharing")).toBe(checked ? "ALLOWED" : "UNKNOWN");
});

test("같은 내용은 다른 팀원이 허용한 뒤 최초 업로더가 확인해야 정제 대상이다", async () => {
  const saved = { ...row(1, "a.md", "SAVED"), sharing: "ALLOWED" };
  const sent = open("USER",
    [200, [{ ...saved, uploader_confirmed: false }]],
    [200, [{ ...saved, uploader_confirmed: true }]],
  );
  await pick("a.md");
  confirm();
  await upload();
  await screen.findByText(/최초 업로더의 확인/);
  await press("다른 파일 올리기");
  await pick("a.md");
  confirm();
  await upload();
  await screen.findByText(/동의 완료.*정제 대상이에요/);
  expect(sent.map((form) => form.get("sharing"))).toEqual(["ALLOWED", "ALLOWED"]);
});

test("파일마다 결과와 이유를 보여 준다", async () => {
  const sent = open("USER", [
    200,
    [
      { ...row(1, "a.md", "SAVED"), sharing: "ALLOWED", uploader_confirmed: false },
      row(2, "b.png", "FAILED", ".md 파일만 올릴 수 있습니다."),
    ],
  ]);
  await pick("a.md", "b.png");
  confirm();
  await upload();
  await screen.findByText("2개 중 1개를 저장했어요");
  screen.getByText(/최초 업로더의 확인/);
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

test("다른 파일을 고르면 다시 확인해야 한다", async () => {
  const sent = open("USER", [0], [0], [0]);
  await pick("a.md");
  confirm();
  for (let n = 1; n <= 3; n++) {
    await upload();
    await vi.waitFor(() => expect(sent).toHaveLength(n));
    await vi.waitFor(() => expect(screen.getByRole("main").inert).toBeFalsy());
    if (n === 1) {
      fireEvent.click(screen.getByRole("button", { name: "a.md 빼기" }));
      await pick("b.md");
    }
    if (n === 2) confirm();
  }
  expect(sent.map((form) => form.get("sharing"))).toEqual(["ALLOWED", "UNKNOWN", "ALLOWED"]);
});

test.each([
  ["너무 많은", Array.from({ length: 21 }, (_, n) => new File(["글"], `${n}.md`))],
  ["너무 큰", [new File(["a".repeat(1_000_001)], "큰.md")]],
])("%s 파일은 보내지 않고 알린다", async (_, files) => {
  const sent = open("USER");
  fireEvent.change(await screen.findByLabelText("TIL 파일"), { target: { files } });
  await vi.waitFor(() => expect(screen.getByRole("main").inert).toBeFalsy());
  await upload();
  await screen.findByText("한 번에 20개, 파일마다 1MB까지 올릴 수 있어요.");
  expect(sent).toHaveLength(0);
});

test("답을 못 받으면 같은 업로드로 다시 보내고, 파일을 바꾸면 새 업로드가 된다", async () => {
  const sent = open("USER", [0], [502], [503, { code: "RETRYABLE" }], [200, [row(1, "a.md", "SAVED")]], [
    200,
    [row(1, "b.md", "SAVED")],
  ]);
  await pick("a.md");
  for (let n = 1; n <= 3; n++) {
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
  expect(new Set(ids.slice(0, 4)).size).toBe(1);
  expect(ids[4]).not.toBe(ids[0]);
});

test.each(["FATAL", "MANUAL_REQUIRED", "INTERNAL_ERROR"])(
  "%s이면 다시 보내라고 하지 않고 팀장에게 알리게 한다",
  async (code) => {
    const sent = open("USER", [500, { code, message: "서버의 안내" }]);
    await pick("a.md");
    await upload();
    await screen.findByText(/다시 보내지 말고 팀장에게 알려 주세요/);
    expect(screen.queryByText(/두 번 저장되지 않아요/)).toBeNull();
    expect(sent).toHaveLength(1);
  },
);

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

test("파일마다 서버에서 받은 영어 대주제만 보여 주고 선택 값을 보낸다", async () => {
  const sent = open("USER", [200, [row(1, "a.md", "SAVED"), row(2, "b.md", "SAVED")]]);
  await pick("a.md", "b.md");
  expect(screen.getByLabelText<HTMLSelectElement>("수정판으로 올리기").disabled).toBe(true);
  expect(screen.queryByLabelText("기존 질문")).toBeNull();
  expect(screen.queryByLabelText("새 질문")).toBeNull();
  expect(screen.queryByLabelText("등록 대주제")).toBeNull();
  const selects = screen.getAllByLabelText<HTMLSelectElement>("대주제");
  expect(Array.from(selects[0].options).map((option) => option.textContent)).toEqual([
    "대주제 선택",
    "docker",
    "testing",
  ]);
  fireEvent.change(selects[1], { target: { value: "testing" } });
  await upload();
  await screen.findByText("2개 중 2개를 저장했어요");
  expect(JSON.parse(sent[0].get("topics") as string)).toEqual([
    { topic_id: "docker" },
    { topic_id: "testing" },
  ]);
  expect(sent[0].has("revises")).toBe(false);
});

test("대주제를 고르지 않은 파일은 보내지 않는다", async () => {
  const sent = open("USER");
  await pick("a.md");
  fireEvent.change(screen.getByLabelText("대주제"), { target: { value: "" } });
  await upload();
  await screen.findByText("파일마다 대주제를 선택해 주세요.");
  expect(sent).toHaveLength(0);
});

test("파일 하나를 먼저 고르면 수정할 원문을 선택해 대주제 없이 보낼 수 있다", async () => {
  originalRows = [{ source_id: "S01", file_name: "mine.md", revision: "r1", topic_id: "docker" }];
  const sent = open("USER", [200, [{ ...row(1, "revised.md", "SAVED"), sharing: "FORBIDDEN" }]]);
  await screen.findByRole("option", { name: /S01 · mine\.md/ });
  const original = screen.getByLabelText<HTMLSelectElement>("수정판으로 올리기");
  expect(original.disabled).toBe(true);
  await pick("revised.md");
  expect(original.disabled).toBe(false);
  fireEvent.change(original, { target: { value: "S01" } });
  expect(screen.queryByLabelText("대주제")).toBeNull();
  confirm();
  await upload();
  await screen.findByText("1개 중 1개를 저장했어요");
  await screen.findByText(/공유 금지/);
  expect(sent[0].get("sharing")).toBe("ALLOWED");
  expect(sent[0].get("revises")).toBe("S01");
  expect(sent[0].has("topics")).toBe(false);
});

test("미연결 원문은 다시 올리지 않고 본인 목록에서 대주제만 연결한다", async () => {
  originalRows = [{ source_id: "S01", file_name: "mine.md", revision: "r1", topic_id: null }];
  const sent = open("USER");
  const select = (await screen.findByLabelText("S01 · mine.md")) as HTMLSelectElement;
  await screen.findByRole("option", { name: "docker" });
  await vi.waitFor(() => expect(screen.getByRole("main").inert).toBeFalsy());
  expect(Array.from(select.options).map((option) => option.textContent)).toEqual([
    "대주제 선택",
    "docker",
    "testing",
  ]);
  fireEvent.change(select, { target: { value: "docker" } });
  await screen.findByText("원문에 대주제를 연결했어요.");
  expect(screen.queryByLabelText("S01 · mine.md")).toBeNull();
  expect(sent).toHaveLength(0);
});

test("409 충돌 응답은 서버 안내를 그대로 보여 준다", async () => {
  const detail = "이미 다른 원문으로 등록한 파일이에요.";
  const sent = open("USER", [409, { detail }]);
  await pick("a.md");
  await upload();
  await vi.waitFor(() => expect(sent).toHaveLength(1));
  await screen.findByText(detail);
  expect(screen.queryByText(/두 번 저장되지 않아요/)).toBeNull();
});

test("붙여 넣은 글과 끌어다 놓은 파일도 같은 방법으로 올린다", async () => {
  const sent = open("USER", [200, [row(1, "볼륨은 왜.md", "SAVED"), row(2, "b.md", "SAVED")]]);
  await press("글로 붙여 넣기");
  fireEvent.change(screen.getByLabelText("노트 내용"), { target: { value: "# 볼륨은 왜?\n본문" } });
  await press("공책에 끼우기");
  const topic = await screen.findByLabelText("대주제");
  confirm();
  fireEvent.drop(topic, { dataTransfer: { files: [new File(["# 둘째"], "b.md")] } });
  await screen.findByRole("button", { name: "b.md 빼기" });
  expect(screen.getByRole<HTMLInputElement>("checkbox").checked).toBe(false);
  for (const select of screen.getAllByLabelText("대주제")) {
    fireEvent.change(select, { target: { value: "docker" } });
  }
  await upload();
  await screen.findByText("2개 중 2개를 저장했어요");
  expect(sent[0].getAll("file").map((file) => (file as File).name)).toEqual(["볼륨은 왜.md", "b.md"]);
  expect(JSON.parse(sent[0].get("topics") as string)).toEqual([
    { topic_id: "docker" },
    { topic_id: "docker" },
  ]);
});
