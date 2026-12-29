// 저장은 됐는데 그다음 요청이 실패했을 때, 같은 일을 다시 보내지 않고 이어서 할 수 있는지 확인한다
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import Page from "../app/page";

afterEach(cleanup);

const ADMIN = { user_id: "a", email: "admin@b.test", role: "ADMIN", verify_code: null, name: "팀장" };
const WAITING = { user_id: "w", email: "new@b.test", role: null, verify_code: "CODE", name: null };
const UNNAMED = { ...WAITING, role: "USER", verify_code: null };
const MEMBERS = [
  { user_id: "a", email: "admin@b.test", role: "ADMIN", verified: true },
  { user_id: "w", email: "new@b.test", role: null, verified: true },
];

/** 주소마다 차례로 줄 답. 정하지 않은 요청이 오면 실패한다. */
function server(answers: Record<string, [status: number, body?: unknown][]>) {
  const calls: string[] = [];
  vi.stubGlobal("fetch", async (path: string, init: RequestInit) => {
    const call = `${init.method} ${path}`;
    calls.push(call);
    const next = answers[call]?.shift();
    if (!next) throw new Error(`정하지 않은 요청: ${call}`);
    const [status, body] = next;
    if (status === 0) throw new TypeError("답을 받지 못함");
    return new Response(status === 204 ? null : JSON.stringify(body ?? {}), { status });
  });
  return (call: string) => calls.filter((made) => made === call).length;
}

const press = async (name: string) => fireEvent.click(await screen.findByRole("button", { name }));

function fillIn() {
  fireEvent.change(screen.getByLabelText("이메일"), { target: { value: "new@b.test" } });
  fireEvent.change(screen.getByLabelText("비밀번호"), { target: { value: "long-password" } });
}

test("목록을 못 불러온 팀장은 다시 불러올 수 있다", async () => {
  server({
    "GET /auth/me": [[200, ADMIN]],
    "GET /admin/users": [[503], [200, MEMBERS]],
  });
  render(<Page />);
  await press("목록 다시 불러오기");
  await screen.findByText("new@b.test");
});

test("로그인 상태를 확인하지 못하면 로그인 화면 대신 다시 확인하게 한다", async () => {
  server({ "GET /auth/me": [[503], [200, WAITING]] });
  render(<Page />);
  await screen.findByText("로그인 상태를 확인하지 못했어요");
  expect(screen.queryByLabelText("비밀번호")).toBeNull();
  await press("다시 확인하기");
  await screen.findByText("승인을 기다리고 있어요");
});

test("가입한 뒤 로그인만 실패하면 다시 가입하지 않는다", async () => {
  const count = server({
    "GET /auth/me": [[401], [200, WAITING]],
    "POST /auth/signup": [[204]],
    "POST /auth/login": [[503], [204]],
  });
  render(<Page />);
  await press("가입하기");
  await screen.findByRole("button", { name: "가입하고 시작하기" });
  fillIn();
  fireEvent.change(screen.getByLabelText("이메일 인증 코드"), { target: { value: "a".repeat(32) } });
  await press("가입하고 시작하기");
  await screen.findByText(/가입은 됐지만/);
  await press("로그인");
  await screen.findByText("승인을 기다리고 있어요");
  expect(count("POST /auth/signup")).toBe(1);
});

test("가입됐는지 모르면 먼저 로그인해 보게 한다", async () => {
  server({ "GET /auth/me": [[401]], "POST /auth/signup": [[503]] });
  render(<Page />);
  await press("가입하기");
  await screen.findByRole("button", { name: "가입하고 시작하기" });
  fillIn();
  fireEvent.change(screen.getByLabelText("이메일 인증 코드"), { target: { value: "a".repeat(32) } });
  await press("가입하고 시작하기");
  await screen.findByText(/가입됐는지 확인하지 못했어요/);
  screen.getByRole("button", { name: "로그인" });
});

test("역할을 저장한 뒤 목록만 못 불러오면 목록만 다시 불러온다", async () => {
  const count = server({
    "GET /auth/me": [[200, ADMIN]],
    "GET /admin/users": [[200, MEMBERS], [503], [200, MEMBERS]],
    "PUT /admin/users/w": [[204]],
  });
  render(<Page />);
  await press("승인하기");
  await screen.findByText(/팀원으로 정했어요\. 최신 목록은/);
  expect(screen.queryByRole("button", { name: "승인하기" })).toBeNull();
  await press("목록 다시 불러오기");
  await screen.findByText("new@b.test");
  expect(count("PUT /admin/users/w")).toBe(1);
});

const APPROVED = [MEMBERS[0], { ...MEMBERS[1], role: "USER" }];

test.each([
  ["답을 받지 못하면", [0]],
  ["MANUAL_REQUIRED를 받으면", [500, { code: "MANUAL_REQUIRED" }]],
] as [string, [number, unknown?]][])(
  "역할 저장의 %s 다시 보내지 않고 지금 목록을 보여 준다",
  async (_, lost) => {
    const count = server({
      "GET /auth/me": [[200, ADMIN]],
      "GET /admin/users": [
        [200, MEMBERS],
        [200, APPROVED],
      ],
      "PUT /admin/users/w": [lost],
    });
    render(<Page />);
    await press("승인하기");
    await screen.findByText(/저장됐는지 알 수 없어요\. 목록에서/);
    screen.getByRole("button", { name: "바꾸기" });
    expect(screen.queryByRole("button", { name: "승인하기" })).toBeNull();
    expect(count("PUT /admin/users/w")).toBe(1);
  },
);

test("저장됐는지 모르는데 목록도 못 불러오면 목록을 불러올 때까지 바꾸지 못한다", async () => {
  const count = server({
    "GET /auth/me": [[200, ADMIN]],
    "GET /admin/users": [[200, MEMBERS], [503], [200, APPROVED]],
    "PUT /admin/users/w": [[0]],
  });
  render(<Page />);
  await press("승인하기");
  await screen.findByText(/저장됐는지 알 수 없어요\. 최신 목록은/);
  expect(screen.queryByRole("button", { name: "승인하기" })).toBeNull();
  await press("목록 다시 불러오기");
  await screen.findByRole("button", { name: "바꾸기" });
  expect(count("PUT /admin/users/w")).toBe(1);
});

async function saveName() {
  const name = await screen.findByLabelText(/이름/);
  expect(screen.queryByLabelText("TIL 파일")).toBeNull(); // 이름을 정해야 다음 화면이 열린다
  fireEvent.change(name, { target: { value: "새 사람" } });
  await press("저장하고 계속하기");
}

test.each([
  ["저장되면", [204]],
  ["답을 못 받았지만 저장됐으면", [0]],
] as [string, [number]][])("이름이 %s 다시 묻지 않는다", async (_, answer) => {
  const count = server({
    "GET /auth/me": [
      [200, UNNAMED],
      [200, { ...UNNAMED, name: "새 사람" }],
    ],
    "PUT /auth/me/name": [answer],
    "GET /reviews": [[200, []]],
    "GET /uploads/topics": [[200, []]],
    "GET /uploads/originals": [[200, []]],
  });
  render(<Page />);
  await saveName();
  await screen.findByLabelText("TIL 파일");
  await press("영상 확인");
  await screen.findByText("확인할 영상이 없어요.");
  expect(screen.getByRole("alert").textContent).toBe("");
  expect(count("PUT /auth/me/name")).toBe(1);
});

test("이름을 저장한 뒤 확인만 실패하면 다시 저장하지 않는다", async () => {
  const count = server({
    "GET /auth/me": [[200, UNNAMED], [503], [200, { ...UNNAMED, name: "새 사람" }]],
    "PUT /auth/me/name": [[204]],
    "GET /reviews": [[200, []]],
    "GET /uploads/topics": [[200, []]],
    "GET /uploads/originals": [[200, []]],
  });
  render(<Page />);
  await saveName();
  await press("다시 확인하기");
  await screen.findByLabelText("TIL 파일");
  await press("영상 확인");
  await screen.findByText("확인할 영상이 없어요.");
  expect(count("PUT /auth/me/name")).toBe(1);
});

test("이름이 저장되지 않았으면 이유를 알리고 다시 묻는다", async () => {
  const count = server({
    "GET /auth/me": [
      [200, UNNAMED],
      [200, UNNAMED],
    ],
    "PUT /auth/me/name": [[409, { detail: "다른 사람이 쓰는 이름입니다." }], [503]],
  });
  render(<Page />);
  await saveName();
  await screen.findByText("다른 사람이 쓰는 이름입니다.");
  expect(count("GET /auth/me")).toBe(1);
  await saveName();
  await screen.findByText(/처리하지 못했어요/);
  screen.getByLabelText(/이름/);
});

test("주소에 모르는 오류 이름이 있어도 로그인 화면을 연다", async () => {
  history.replaceState(null, "", "/?error=__proto__");
  server({ "GET /auth/me": [[401]] });
  render(<Page />);
  await screen.findByLabelText("비밀번호");
});


test("기존 계정은 메일 인증을 마친 뒤 로그인한다", async () => {
  const count = server({
    "GET /auth/me": [[401], [200, WAITING]],
    "POST /auth/login": [[403, { detail: "인증 필요" }], [204]],
    "POST /auth/email-code": [[200, { mail_number: "AB12" }]],
  });
  render(<Page />);
  await screen.findByLabelText("이메일");
  fillIn();
  await press("로그인");
  await press("이메일 인증 코드 받기");
  await screen.findByText(/메일 번호가 AB12인 메일/);
  fireEvent.change(screen.getByLabelText("이메일 인증 코드"), { target: { value: "a".repeat(32) } });
  await press("로그인");
  await screen.findByText("승인을 기다리고 있어요");
  expect(count("POST /auth/email-code")).toBe(1);
});

test("코드를 틀려도 메일 번호가 남고, 다시 요청하거나 주소를 바꾸면 이전 번호를 지운다", async () => {
  server({
    "GET /auth/me": [[401]],
    "POST /auth/login": [[403, { detail: "인증 필요" }], [403, { detail: "코드가 달라요" }]],
    "POST /auth/email-code": [
      [200, { mail_number: "AB12" }],
      [409, { detail: "번호를 모르면 코드를 다시 받아 주세요" }], // 다른 화면의 요청이 먼저 끝났다
      [200, { mail_number: "CD34" }],
    ],
  });
  render(<Page />);
  await screen.findByLabelText("이메일");
  fillIn();
  await press("로그인");
  await press("이메일 인증 코드 받기");
  await screen.findByText(/메일 번호가 AB12인 메일/);
  fireEvent.change(screen.getByLabelText("이메일 인증 코드"), { target: { value: "b".repeat(32) } });
  await press("로그인");
  await screen.findByText("코드가 달라요");
  screen.getByText(/메일 번호가 AB12인 메일/);
  await press("이메일 인증 코드 받기");
  await screen.findByText(/코드를 다시 받아 주세요/);
  expect(screen.queryByText(/AB12/)).toBeNull();
  await press("이메일 인증 코드 받기");
  await screen.findByText(/메일 번호가 CD34인 메일/);
  fireEvent.change(screen.getByLabelText("이메일"), { target: { value: "other@b.test" } });
  expect(screen.queryByText(/CD34/)).toBeNull();
});
