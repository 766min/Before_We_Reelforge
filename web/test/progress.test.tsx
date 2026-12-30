// 지금 단계와 할 일이 역할에 맞게 보이는지 확인한다
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { ProgressBoard, type Work } from "../app/progress";

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

const work = (category: string, status: string, node: string, more = {}): Work => ({
  run_id: category,
  category,
  status,
  working: false,
  node,
  node_status: "WAITING",
  since: "2026-12-30T00:00:00Z",
  error: null,
  speaker: null, video_version: null, caption: null,
  publish_at: null,
  cancelled: false,
  published_at: null,
  permalink: null,
  updated_at: "2026-12-30T00:00:00Z",
  ...more,
});
const runs = [
  work("정제 중", "DRAFT", "P01", { working: true, node_status: "STARTED" }),
  work("콘티 대기", "PENDING_SELECT", "H01"),
  work("영상 대기", "PENDING_APPROVAL", "H02"),
  work("서버가 꺼짐", "RENDERING", "M03", { node_status: "STARTED" }),
  work("평가 탈락", "HELD", "P02", { node_status: "SUCCEEDED" }),
  work("예약됨", "SCHEDULED", "V01", { publish_at: "2026-12-31T09:00:00Z" }),
  work("즉시", "SCHEDULED", "V01", { requested_at: "2026-12-30T09:00:00Z" }),
];
const open = (role: "USER" | "ADMIN") => {
  const go = vi.fn();
  render(<ProgressBoard overview={{ runs, queued: [], next_run_at: null }} role={role} go={go} />);
  return go;
};
const row = (category: string) => within(screen.getByText(category).closest<HTMLElement>("li")!);

test("팀장은 멈춘 단계와 할 일을 보고 그 화면으로 간다", () => {
  const go = open("ADMIN");
  row("정제 중").getByText(/노트 정제 중/);
  // 시작만 기록되고 돌리는 서버가 없으면 진행 중이 아니라 멈춘 것이다
  row("서버가 꺼짐").getByText(/영상 만들기에서 멈췄어요/);
  row("예약됨").getByText(/12월 31일 18:00에 올라가요/);
  expect(row("영상 대기").getByText("영상").getAttribute("aria-current")).toBe("step");
  fireEvent.click(screen.getByRole("button", { name: "서버가 꺼짐 멈춘 이유 보기" }));
  expect(go).toHaveBeenCalledWith("recovery", "서버가 꺼짐");
  screen.getByText(/바로 게시를 요청했어요 · 게시 확인 중/);
});

test("팀원에게는 영상 확인만 할 일로 보인다", () => {
  open("USER");
  expect(screen.getAllByRole("button").map((button) => button.textContent)).toEqual([
    "영상 확인하기",
  ]);
  const group = (title: string) => within(screen.getByText(title).closest<HTMLElement>("div")!);
  group("만들고 있어요").getByText("콘티 대기");
  group("멈췄어요").getByText("서버가 꺼짐");
  group("멈췄어요").getByText(/정제본이 평가를 통과하지 못했어요/);
});

test("지나온 단계를 열면 단계마다 결과를 보여 준다", async () => {
  vi.stubGlobal("fetch", async (path: string) => {
    // 진단을 못 읽어도 지나온 단계는 그대로 보인다
    if (path.endsWith("/diagnosis")) return Response.json({ detail: "" }, { status: 500 });
    expect(decodeURIComponent(path)).toBe("/progress/정제 중");
    return Response.json([
      { node: "A01", status: "STARTED", created_at: "2026-12-30T00:00:00Z", findings: [] },
      { node: "A01", status: "SUCCEEDED", created_at: "2026-12-30T00:00:00Z", findings: [] },
      {
        node: "P02",
        status: "SUCCEEDED",
        created_at: "2026-12-30T00:01:00Z",
        findings: ["질문 하나에 맞게 답하지 않음"],
      },
      { node: "P03", status: "STARTED", created_at: "2026-12-30T00:02:00Z", findings: [] },
    ]);
  });
  open("ADMIN");
  const details = row("정제 중").getByText("지나온 단계").closest("details")!;
  details.open = true;
  fireEvent(details, new Event("toggle"));
  await row("정제 중").findByText("원문 확인");
  expect(row("정제 중").getAllByText("끝")).toHaveLength(2);
  expect(row("정제 중").getAllByText("시작")).toHaveLength(1);
  row("정제 중").getByText("걸린 점: 질문 하나에 맞게 답하지 않음");
  row("정제 중").getByText("평가 진단을 불러오지 못했어요.");
});

const evaluation = (version: number, more = {}) => ({
  document_id: "TIL-RAG-001",
  version,
  evaluation_id: `0000000${version}abcdef`,
  decision: "REJECT",
  release: "CLEAR",
  requests_resolved: null,
  facts_and_limits_preserved: null,
  new_errors: null,
  adopted: null,
  created_at: "2026-12-30T00:00:00Z",
  ...more,
});
const diagnosis = (more = {}) => ({
  run_status: "DISCARDED",
  til_status: "REJECT",
  adoption_blocked: false,
  blocked: false,
  record: "OK",
  duplicate: false,
  evaluations: [evaluation(1), evaluation(2, { requests_resolved: false, new_errors: false })],
  rounds: [
    { key: "TIL-RAG-001@1", findings: ["첫 판의 사유"] },
    { key: "TIL-RAG-001@2", findings: ["고친 판의 사유"] },
  ],
  stops: [],
  ...more,
});

async function history(role: "USER" | "ADMIN", category: string, found: object) {
  const paths: string[] = [];
  vi.stubGlobal("fetch", async (path: string) => {
    paths.push(decodeURIComponent(path));
    return Response.json(path.endsWith("/diagnosis") ? found : []);
  });
  open(role);
  const details = row(category).getByText("지나온 단계").closest("details")!;
  details.open = true;
  fireEvent(details, new Event("toggle"));
  await vi.waitFor(() => expect(paths).toContain(`/progress/${category}`));
  return paths;
}

test("팀장은 판마다 걸린 점과 비교, 최종 결과를 차례로 본다", async () => {
  await history("ADMIN", "평가 탈락", diagnosis());
  const found = row("평가 탈락");
  await found.findByText(/1차 평가 · TIL-RAG-001@1 · 탈락/);
  found.getByText("걸린 점: 첫 판의 사유");
  found.getByText(/2차 평가 · TIL-RAG-001@2 · 탈락/);
  found.getByText("걸린 점: 고친 판의 사유");
  found.getByText(/고칠 점 반영 아니오 · 사실과 조건 보존 확인 못 함 · 새 오류 아니오/);
  found.getByText("최종 결과: 평가 탈락");
});

test("숨겨야 하는 실행은 판정만 보이고 이유를 알린다", async () => {
  const hidden = diagnosis({ blocked: true, rounds: [], evaluations: [evaluation(1)] });
  await history("ADMIN", "평가 탈락", hidden);
  await row("평가 탈락").findByText(/공유할 수 있는지 확인되지 않아/);
  expect(row("평가 탈락").queryByText(/걸린 점:/)).toBeNull();
});

test("멈춘 시간은 같은 실행 안에서 다시 시작할 때까지다", async () => {
  const stops = [
    {
      node: "P01",
      kind: "TEMPORARY",
      failed_at: "2026-12-30T08:04:40Z",
      resumed_at: "2026-12-30T08:08:36Z",
    },
    { node: "M03", kind: "UNKNOWN", failed_at: "2026-12-30T09:00:00Z", resumed_at: null },
  ];
  const running = diagnosis({ run_status: "RENDERING", stops, evaluations: [], record: "NONE" });
  await history("ADMIN", "서버가 꺼짐", running);
  const found = row("서버가 꺼짐");
  await found.findByText(/노트 정제 · 일시 오류 .*3분 56초 멈춘 뒤 다시 시작/);
  found.getByText(/영상 만들기 · 분류하지 못한 오류 .*지금까지/);
  found.getByText(/‘멈춘 이유 보기’에서 확인/);
});

test("팀원은 진단을 요청하지 않는다", async () => {
  const paths = await history("USER", "평가 탈락", diagnosis());
  expect(paths).toEqual(["/progress/평가 탈락"]);
});

test.each(["DISCARDED", "COMPENSATED", "PUBLISHED"])(
  "끝난 실행(%s)은 다시 시작한 기록이 없는 멈춤의 기간을 세지 않는다",
  async (run_status) => {
    const failed_at = "2026-12-30T09:00:00Z";
    const stops = [{ node: "M03", kind: "PERMANENT", failed_at, resumed_at: null }];
    await history("ADMIN", "서버가 꺼짐", diagnosis({ run_status, stops }));
    await row("서버가 꺼짐").findByText(/에 멈춤 · 재시작 기록 없음/);
    expect(row("서버가 꺼짐").queryByText(/지금까지|‘멈춘 이유 보기’에서/)).toBeNull();
  },
);

// 진단 응답을 원하는 때에 보내는 가짜 서버
function held() {
  const answers: ((found: object) => void)[] = [];
  vi.stubGlobal("fetch", (path: string) =>
    path.endsWith("/diagnosis")
      ? new Promise<Response>((done) => answers.push((found) => done(Response.json(found))))
      : Promise.resolve(Response.json([])),
  );
  return answers;
}
const pass = (ms = 0) => act(async () => void (await vi.advanceTimersByTimeAsync(ms)));
const toggle = async (opened: boolean) => {
  const details = row("평가 탈락").getByText("지나온 단계").closest("details")!;
  details.open = opened;
  fireEvent(details, new Event("toggle"));
  await pass();
};
const answer = async (send: (found: object) => void, found = diagnosis()) => {
  send(found);
  await pass();
};
const shown = () => screen.queryByText("걸린 점: 첫 판의 사유") !== null;
const blocked = () => diagnosis({ blocked: true, rounds: [] });

test("다시 열면 새 답이 올 때까지 앞서 받은 상세를 보이지 않는다", async () => {
  vi.useFakeTimers();
  const answers = held();
  open("ADMIN");
  await toggle(true);
  await answer(answers[0]);
  expect(shown()).toBe(true);
  await toggle(false);
  await toggle(true);
  expect(shown()).toBe(false);
  row("평가 탈락").getByText("평가 진단을 불러오고 있어요.");
  await answer(answers[1], blocked());
  row("평가 탈락").getByText(/공유할 수 있는지 확인되지 않아/);
  expect(shown()).toBe(false);
});

test("열어 둔 진단은 10초마다 다시 읽고 닫으면 멈춘다", async () => {
  vi.useFakeTimers();
  const answers = held();
  open("ADMIN");
  await toggle(true);
  await answer(answers[0]);
  await pass(10_000);
  expect([answers.length, shown()]).toEqual([2, false]);
  await pass(30_000); // 답이 늦으면 겹쳐 요청하지 않는다
  expect(answers).toHaveLength(2);
  await answer(answers[1], blocked());
  row("평가 탈락").getByText(/공유할 수 있는지 확인되지 않아/);
  await pass(10_000);
  await toggle(false);
  await answer(answers[2]);
  await pass(30_000);
  expect([answers.length, shown()]).toEqual([3, false]);
});

test("화면이 숨으면 상세를 버리고 다시 보일 때 새로 읽는다", async () => {
  vi.useFakeTimers();
  const hidden = vi.spyOn(document, "hidden", "get").mockReturnValue(false);
  const answers = held();
  open("ADMIN");
  await toggle(true);
  await answer(answers[0]);
  await pass(10_000);
  hidden.mockReturnValue(true);
  fireEvent(document, new Event("visibilitychange"));
  await answer(answers[1]); // 숨기 전에 보낸 요청의 늦은 답은 버린다
  await pass(30_000);
  expect([answers.length, shown()]).toEqual([2, false]);
  hidden.mockReturnValue(false);
  fireEvent(document, new Event("visibilitychange"));
  await pass();
  await answer(answers[2], blocked());
  row("평가 탈락").getByText(/공유할 수 있는지 확인되지 않아/);
});

test("팀장 권한이 바뀌는 동안 늦게 온 답과 앞서 받은 상세는 보이지 않는다", async () => {
  vi.useFakeTimers();
  const answers = held();
  const overview = { runs, queued: [], next_run_at: null };
  const board = (role: "USER" | "ADMIN") => (
    <ProgressBoard overview={overview} role={role} go={vi.fn()} />
  );
  const { rerender } = render(board("ADMIN"));
  await toggle(true);
  rerender(board("USER"));
  await answer(answers[0]);
  expect(shown()).toBe(false);
  rerender(board("ADMIN"));
  await toggle(true);
  expect(shown()).toBe(false);
  await answer(answers.at(-1)!);
  expect(shown()).toBe(true);
  rerender(board("USER"));
  expect(shown()).toBe(false);
});
