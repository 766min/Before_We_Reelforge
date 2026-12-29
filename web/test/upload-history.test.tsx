// 역할에 맞는 지난 업로드 결과만 보여 주고, 못 불러온 것을 빈 목록이나 옛 목록으로 보이지 않는지 확인한다
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useState } from "react";
import { afterEach, expect, test, vi } from "vitest";
import { ApiError, type Notice, type Role } from "../app/api";
import Page from "../app/page";
import { UploadHistory } from "../app/upload-history";

afterEach(cleanup);

const NEW = {
  upload_id: "a",
  uploader: "팀원 가",
  uploaded_at: "2026-12-28T15:05:00Z",
  files: [
    { file_number: 1, file_name: "docker.md", status: "SAVED", failure_reason: null },
    { file_number: 2, file_name: "사진.png", status: "FAILED", failure_reason: ".md만 돼요" },
    { file_number: 3, file_name: "rag.md", status: "PENDING", failure_reason: null },
  ],
};
const OLD = {
  upload_id: "b",
  uploader: null,
  uploaded_at: "2026-12-27T03:00:00Z",
  files: [{ file_number: 1, file_name: "옛글.md", status: "SAVED", failure_reason: null }],
};
const LAST = { uploads: [NEW], next: null, all_available: false };
const EMPTY = { uploads: [], next: null, all_available: true };

/** page.tsx의 run처럼 처리하는 동안 busy를 켜고 오류를 알린다. */
function Host({ role }: { role: Role | null }) {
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
      <p role="alert">{notice?.text}</p>
      <UploadHistory role={role} busy={busy} run={run} />
    </>
  );
}

/** 요청마다 차례로 답한다. 보낸 주소를 돌려준다. */
function open(role: Role | null, ...answers: [status: number, body: object][]) {
  const sent: string[] = [];
  vi.stubGlobal("fetch", async (path: string, init: RequestInit) => {
    sent.push(`${init.method} ${path}`);
    const [status, body] = answers.shift()!;
    return Response.json(body, { status });
  });
  render(<Host role={role} />);
  return sent;
}

const press = (name: string) => fireEvent.click(screen.getByRole("button", { name }));

test("관리자는 본인 기록으로 열고, 모든 사람 기록 보기를 눌러야 전체 목록을 부른다", async () => {
  const sent = open(
    "ADMIN",
    [200, EMPTY],
    [200, { uploads: [NEW], next: "a", all_available: true }],
    [503, { detail: "잠시 뒤 다시 시도해 주세요." }],
    [200, { uploads: [OLD], next: null, all_available: true }],
  );
  await screen.findByText("보여 줄 업로드 결과가 없어요.");
  press("모든 사람 기록 보기");
  await screen.findByRole("heading", { name: "팀원 가 · 2026년 12월 29일 00:05" });
  expect(screen.getByText("3개 중 1개 저장")).toBeTruthy();
  press("더 보기");
  await screen.findByText("잠시 뒤 다시 시도해 주세요.");
  expect(screen.getByText("rag.md")).toBeTruthy(); // 이미 본 결과는 그대로 맞다
  press("더 보기");
  await screen.findByRole("heading", { name: /^이름 없음/ });
  expect(screen.getAllByRole("listitem").map((one) => one.textContent)).toEqual([
    "docker.md저장했어요",
    "사진.png.md만 돼요",
    "rag.md저장됐는지 확인하지 못했어요",
    "옛글.md저장했어요",
  ]);
  expect(screen.queryByRole("button", { name: "더 보기" })).toBeNull();
  expect(sent).toEqual([
    "GET /uploads/history",
    "GET /admin/uploads",
    "GET /admin/uploads?before=a",
    "GET /admin/uploads?before=a",
  ]);
});

test("승인 전이면 불러오지도 보여 주지도 않는다", () => {
  expect(open(null)).toEqual([]);
  expect(screen.queryByRole("heading")).toBeNull();
});

test("서버가 전체 보기를 허용하지 않으면 관리자도 전환 버튼이 없다", async () => {
  const sent = open("ADMIN", [200, LAST]);
  await screen.findByText("rag.md");
  expect(screen.getByText(/^내가 최근 1년/)).toBeTruthy();
  expect(screen.queryByRole("button", { name: "모든 사람 기록 보기" })).toBeNull();
  expect(sent).toEqual(["GET /uploads/history"]);
});

test("전환하면 전체 목록을 부르고, 다시 내 기록 보기로 돌아온다", async () => {
  const sent = open(
    "ADMIN",
    [200, { uploads: [OLD], next: null, all_available: true }],
    [200, { uploads: [NEW], next: "a", all_available: true }],
    [200, { uploads: [OLD], next: null, all_available: true }],
    [200, { uploads: [OLD], next: null, all_available: true }],
  );
  await screen.findByText("옛글.md");
  press("모든 사람 기록 보기");
  await screen.findByText("rag.md");
  expect(screen.getByText(/^모든 사람이 최근 1년/)).toBeTruthy();
  expect(screen.queryByText("옛글.md")).toBeNull();
  press("더 보기");
  await screen.findByText("옛글.md");
  press("내 기록 보기");
  await screen.findByText("옛글.md");
  expect(screen.queryByText("rag.md")).toBeNull();
  expect(screen.getByText(/^내가 최근 1년/)).toBeTruthy();
  expect(sent).toEqual([
    "GET /uploads/history",
    "GET /admin/uploads",
    "GET /admin/uploads?before=a",
    "GET /uploads/history",
  ]);
});

test("팀원은 처음에도 더 보기에서도 본인 기록만 부르고 전환 버튼이 없다", async () => {
  const sent = open(
    "USER",
    [200, { uploads: [NEW], next: "a", all_available: false }],
    [200, { uploads: [OLD], next: null, all_available: false }],
  );
  await screen.findByText("rag.md");
  expect(screen.queryByRole("button", { name: "모든 사람 기록 보기" })).toBeNull();
  press("더 보기");
  await screen.findByText("옛글.md");
  expect(sent).toEqual(["GET /uploads/history", "GET /uploads/history?before=a"]);
});

/** 로그인한 사람의 전체 화면을 연다. roles는 역할을 물을 때마다 차례로 줄 답이다. */
function openPage(history: Record<string, [status: number, body: object]>, ...roles: Role[]) {
  vi.stubGlobal("fetch", async (path: string) => {
    if (path === "/auth/me") {
      const role = roles.shift();
      return Response.json({ user_id: "u", email: "me@b.test", role, verify_code: null, name: "나" });
    }
    const [status, body] = history[path] ?? [200, []];
    return Response.json(body, { status });
  });
  render(<Page />);
}

test("팀원은 메뉴에서 본인 기록을 열고, 팀원 관리는 보이지 않는다", async () => {
  openPage({ "/uploads/history": [200, LAST] }, "USER");
  await screen.findByRole("heading", { name: "TIL 올리기" });
  expect(screen.queryByRole("button", { name: "팀원 관리" })).toBeNull();
  press("업로드 기록");
  await screen.findByText("rag.md");
});

test("팀장이 팀원으로 바뀌면 모든 사람의 기록을 지운다", async () => {
  const history: Record<string, [number, object]> = {
    "/uploads/history": [200, { ...LAST, all_available: true }],
    "/admin/uploads": [200, LAST],
  };
  openPage(history, "ADMIN", "USER");
  await screen.findByRole("heading", { name: "팀원 관리" });
  press("업로드 기록");
  await screen.findByText("rag.md");
  press("모든 사람 기록 보기");
  await screen.findByText("rag.md");
  history["/admin/uploads"] = [403, { detail: "관리자만 사용할 수 있습니다." }];
  history["/uploads/history"] = [200, { uploads: [OLD], next: null, all_available: false }];
  press("다시 불러오기");
  await screen.findByText("옛글.md");
  expect(screen.queryByText("rag.md")).toBeNull();
});

test("불러오는 중과 빈 목록을 구분한다", async () => {
  open("ADMIN", [200, EMPTY]);
  expect(screen.getByText("업로드 결과를 불러오고 있어요.")).toBeTruthy();
  expect(screen.queryByText("보여 줄 업로드 결과가 없어요.")).toBeNull();
  await screen.findByText("보여 줄 업로드 결과가 없어요.");
});

test("다시 불러오지 못하면 옛 목록을 지우고, 다시 누르면 불러온다", async () => {
  open("ADMIN", [200, LAST], [503, { detail: "잠시 뒤 다시 시도해 주세요." }], [200, LAST]);
  await screen.findByText("rag.md");
  press("다시 불러오기");
  await screen.findByText("업로드 결과를 불러오지 못했어요.");
  expect(screen.getByRole("alert").textContent).toBe("잠시 뒤 다시 시도해 주세요.");
  expect(screen.queryByText("rag.md")).toBeNull();
  expect(screen.queryByText("보여 줄 업로드 결과가 없어요.")).toBeNull();
  press("다시 불러오기");
  await screen.findByText("rag.md");
});

// role이 ADMIN으로 남는 것은 page.tsx의 enter()가 실패한 경우다
test.each([401, 403])("전체 보기 더 보기가 %i이면 목록을 지우고 다음은 본인 기록을 부른다", async (status) => {
  const sent = open(
    "ADMIN",
    [200, EMPTY],
    [200, { uploads: [NEW], next: "a", all_available: true }],
    [status, { detail: "볼 수 없어요." }],
    [200, LAST],
  );
  await screen.findByText("보여 줄 업로드 결과가 없어요.");
  press("모든 사람 기록 보기");
  await screen.findByText("rag.md");
  press("더 보기");
  await screen.findByText("볼 수 없어요.");
  expect(screen.queryByText("rag.md")).toBeNull();
  expect(screen.queryByRole("button", { name: "더 보기" })).toBeNull();
  press("다시 불러오기");
  await screen.findByText("rag.md");
  expect(sent).toEqual([
    "GET /uploads/history",
    "GET /admin/uploads",
    "GET /admin/uploads?before=a",
    "GET /uploads/history",
  ]);
});

test("업로드 기록을 보던 팀장이 다시 로그인해도 목록을 불러온다", async () => {
  openPage({ "/uploads/history": [200, LAST] }, "ADMIN", "ADMIN");
  const answer = fetch;
  vi.stubGlobal("fetch", async (path: string) => {
    // 로그인한 뒤 팀원 목록을 받는 동안에는 다른 요청을 시작하지 못한다
    if (path === "/admin/users") await new Promise((done) => setTimeout(done, 30));
    return answer(path);
  });
  await screen.findByRole("heading", { name: "팀원 관리" });
  await waitFor(() => expect(screen.getByRole("main").inert).toBeFalsy());
  press("업로드 기록");
  await screen.findByText("rag.md");
  press("로그아웃");
  fireEvent.change(await screen.findByLabelText("이메일"), { target: { value: "me@b.test" } });
  fireEvent.change(screen.getByLabelText("비밀번호"), { target: { value: "password-1" } });
  fireEvent.submit(screen.getByLabelText("비밀번호").closest("form")!);
  await screen.findByText("rag.md");
});
