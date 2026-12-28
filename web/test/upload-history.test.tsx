// 팀장에게만 지난 업로드 결과를 보여 주고, 못 불러온 것을 빈 목록이나 옛 목록으로 보이지 않는지 확인한다
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { afterEach, expect, test, vi } from "vitest";
import { ApiError, type Notice, type Role } from "../app/api";
import { type Upload, UploadHistory } from "../app/upload-history";

afterEach(cleanup);

const UPLOADS: Upload[] = [
  {
    upload_id: "a",
    uploader: "팀원 가",
    uploaded_at: "2026-12-28T15:05:00Z",
    files: [
      { file_number: 1, file_name: "docker.md", status: "SAVED", failure_reason: null },
      { file_number: 2, file_name: "사진.png", status: "FAILED", failure_reason: ".md만 돼요" },
      { file_number: 3, file_name: "rag.md", status: "PENDING", failure_reason: null },
    ],
  },
  {
    upload_id: "b",
    uploader: "팀원 나",
    uploaded_at: "2026-12-27T03:00:00Z",
    files: [{ file_number: 1, file_name: "docker.md", status: "SAVED", failure_reason: null }],
  },
];

/** page.tsx의 run처럼 처리하는 동안 busy를 켜고 오류를 알린다. */
function Host({ role, load }: { role: Role | null; load: () => Promise<Upload[]> }) {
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
      <UploadHistory role={role} busy={busy} run={run} load={load} />
    </>
  );
}

test("팀장은 업로드마다 파일 수와 저장 결과, 실패 이유를 본다", async () => {
  render(<Host role="ADMIN" load={async () => UPLOADS} />);
  await screen.findByRole("heading", { name: "팀원 가 · 2026년 12월 29일 00:05" });
  expect(screen.getByRole("heading", { name: /^팀원 나/ })).toBeTruthy();
  expect(screen.getByText("3개 중 1개 저장")).toBeTruthy();
  expect(screen.getAllByRole("listitem").map((one) => one.textContent)).toEqual([
    "docker.md저장했어요",
    "사진.png.md만 돼요",
    "rag.md저장됐는지 확인하지 못했어요",
    "docker.md저장했어요",
  ]);
});

test.each(["USER", null] as const)("팀장이 아니면(%s) 불러오지도 보여 주지도 않는다", (role) => {
  const load = vi.fn(async () => UPLOADS);
  render(<Host role={role} load={load} />);
  expect(load).not.toHaveBeenCalled();
  expect(screen.queryByRole("heading")).toBeNull();
});

test("불러오는 중과 빈 목록을 구분한다", async () => {
  let answer!: (uploads: Upload[]) => void;
  render(<Host role="ADMIN" load={() => new Promise((resolve) => (answer = resolve))} />);
  await screen.findByText("업로드 결과를 불러오고 있어요.");
  expect(screen.queryByText("보여 줄 업로드 결과가 없어요.")).toBeNull();
  answer([]);
  await screen.findByText("보여 줄 업로드 결과가 없어요.");
});

test("다시 불러오지 못하면 옛 목록을 지우고, 다시 누르면 불러온다", async () => {
  const load = vi
    .fn<() => Promise<Upload[]>>()
    .mockResolvedValueOnce(UPLOADS)
    .mockRejectedValueOnce(new ApiError(503, "잠시 뒤 다시 시도해 주세요."))
    .mockResolvedValueOnce(UPLOADS);
  render(<Host role="ADMIN" load={load} />);
  await screen.findByText("rag.md");
  fireEvent.click(screen.getByRole("button", { name: "다시 불러오기" }));
  await screen.findByText("업로드 결과를 불러오지 못했어요.");
  expect(screen.getByRole("alert").textContent).toBe("잠시 뒤 다시 시도해 주세요.");
  expect(screen.queryByText("rag.md")).toBeNull();
  expect(screen.queryByText("보여 줄 업로드 결과가 없어요.")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "다시 불러오기" }));
  await screen.findByText("rag.md");
});
