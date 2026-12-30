// 확인·복구·게시 화면이 서버 계약대로 보내는지, 모르는 결과를 성공으로 알리거나 다시 보내지 않는지 본다
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { ApiError, type Notice, type Run } from "../app/api";
import { Confirmations } from "../app/confirmations";
import Page from "../app/page";
import { Publications } from "../app/publications";
import { Recovery } from "../app/recovery";

afterEach(cleanup);

type Reply = [status: number, body?: unknown];

/** 요청마다 차례로 줄 답. status 0은 답이 끊긴 것이다. */
function server(answers: Record<string, Reply[]>) {
  const sent: [string, unknown][] = [];
  vi.stubGlobal("fetch", async (path: string, init: RequestInit) => {
    const call = `${init.method} ${path}`;
    if (init.method === "POST") sent.push([call, JSON.parse(String(init.body))]);
    const next = answers[call]?.shift();
    if (!next) throw new Error(`정하지 않은 요청: ${call}`);
    const [status, body] = next;
    if (!status) throw new TypeError("끊김");
    return Response.json(body ?? {}, { status });
  });
  const notices: Notice[] = [];
  const run: Run = (work) =>
    void work()
      .then((notice) => notice && notices.push(notice))
      .catch((error) => {
        expect(error).toBeInstanceOf(ApiError);
        notices.push({ text: error.message, error: true });
      });
  return { sent, notices, run };
}

const button = (name: string | RegExp) => screen.getByRole<HTMLButtonElement>("button", { name });
const check = (label: string | RegExp) => fireEvent.click(screen.getByLabelText(label));
const type = (label: string | RegExp, value: string) =>
  fireEvent.change(screen.getByLabelText(label), { target: { value } });

const request = (needs: string) => ({
  request_id: "run-1:S01:0",
  node: "S01",
  reason: "결과를 알 수 없습니다.",
  needs,
  error: "",
});
const listed = (needs: string): Reply => [
  200,
  [{ run_id: "run-1", working: false, status: "MANUAL_REQUIRED", request: request(needs) }],
];
const LIST = "GET /admin/confirmations";
const ONE = "GET /admin/confirmations/run-1";
const SEND = "POST /admin/confirmations/run-1";

async function confirm(posted: Reply, extra: Record<string, Reply[]> = {}) {
  const made = server({ [LIST]: [listed("drive_file_id")], [SEND]: [posted], ...extra });
  render(<Confirmations busy={false} run={made.run} />);
  await screen.findByText("결과를 알 수 없습니다.");
  check("완료된 것을 확인했어요");
  type(/Drive 파일 ID/, "file_1");
  type("무엇을 보고 확인했나요?", "Drive에서 봤어요");
  expect(button("확인 결과 보내기").disabled).toBe(true);
  check("외부 서비스에서 직접 확인했어요");
  fireEvent.click(button("확인 결과 보내기"));
  await vi.waitFor(() => expect(made.notices).toHaveLength(1));
  return made;
}

test("확인한 외부 ID를 보내고 run_status만 온 답을 처리 완료로 알린다", async () => {
  const { sent, notices } = await confirm([
    200,
    { run_id: "run-1", run_status: "SCHEDULED", request: null },
  ]);
  expect(sent).toEqual([
    [
      SEND,
      {
        request_id: "run-1:S01:0",
        decision: "done",
        feedback: "Drive에서 봤어요",
        drive_file_id: "file_1",
      },
    ],
  ]);
  expect(notices[0]).toEqual({ text: "확인 내용을 저장했고 게시가 예약돼 있어요.", error: false });
});

test("처리되지 않았다는 답에는 외부 ID를 보내지 않는다", async () => {
  const made = server({
    [LIST]: [listed("notion_id")],
    [SEND]: [[200, { run_status: "MANUAL_REQUIRED", request: request("notion_id") }]],
  });
  render(<Confirmations busy={false} run={made.run} />);
  await screen.findByText("결과를 알 수 없습니다.");
  check(/처리되지 않았어요/);
  expect(screen.queryByLabelText("노션 문서 ID")).toBeNull();
  type("무엇을 보고 확인했나요?", "없었어요");
  check("외부 서비스에서 직접 확인했어요");
  fireEvent.click(button("확인 결과 보내기"));
  // 같은 request_id가 다시 오면 받아들이지 않은 것이다
  await vi.waitFor(() => expect(made.notices[0]?.error).toBe(true));
  expect(made.sent[0][1]).toEqual({
    request_id: "run-1:S01:0",
    decision: "not_done",
    feedback: "없었어요",
  });
});

const still: Reply = [
  200,
  { run_id: "run-1", working: false, status: "MANUAL_REQUIRED", request: request("drive_file_id") },
];

test.each<[string, Reply, RegExp]>([
  ["이미 처리된 요청(409)", [409, { detail: "지금 기다리는 요청이 아닙니다." }], /요청이 아닙니다/],
  ["확인할 수 없는 서버(503)", [503, { detail: "해시를 확인할 수 없습니다." }], /해시를 확인/],
  ["끊긴 답", [0], /저장됐는지 확인할 수 없어요/],
])("%s 뒤에는 다시 읽기만 하고 다시 보내지 않는다", async (_, posted, text) => {
  const { sent, notices } = await confirm(posted, { [ONE]: [still] });
  expect(notices[0]).toMatchObject({ error: true, text: expect.stringMatching(text) });
  expect(sent).toHaveLength(1);
});

test("결정이나 외부 ID가 바뀌면 직접 확인 체크를 풀어 다시 체크해야 보낼 수 있다", async () => {
  const { run } = server({ [LIST]: [listed("drive_file_id")] });
  render(<Confirmations busy={false} run={run} />);
  await screen.findByText("결과를 알 수 없습니다.");
  const box = () => screen.getByLabelText<HTMLInputElement>("외부 서비스에서 직접 확인했어요");
  check("완료된 것을 확인했어요");
  type(/Drive 파일 ID/, "file_1");
  type("무엇을 보고 확인했나요?", "Drive에서 봤어요");
  check("외부 서비스에서 직접 확인했어요");
  expect(button("확인 결과 보내기").disabled).toBe(false);

  // 결정을 바꾸면 체크가 풀리고 보낼 수 없다
  check(/처리되지 않았어요/);
  expect(box().checked).toBe(false);
  expect(button("확인 결과 보내기").disabled).toBe(true);
  check("외부 서비스에서 직접 확인했어요");
  expect(button("확인 결과 보내기").disabled).toBe(false);

  // 외부 ID를 바꿔도 같은 일이 일어난다
  check(/완료된 것을 확인했어요/);
  expect(box().checked).toBe(false);
  check("외부 서비스에서 직접 확인했어요");
  type(/Drive 파일 ID/, "file_2");
  expect(box().checked).toBe(false);
  expect(button("확인 결과 보내기").disabled).toBe(true);
  check("외부 서비스에서 직접 확인했어요");
  expect(button("확인 결과 보내기").disabled).toBe(false);
});

const PLAN = {
  run_id: "run-1",
  action: "MANUAL",
  stage: null,
  reason: "BOOKING_OR_PUBLICATION_UNCERTAIN",
  last_event: null,
  retention_event: null,
  post: null,
};
const DIAGNOSE = "GET /admin/recovery/run-1";
const VERIFY = "POST /admin/recovery/run-1/verify-publication";

const CONFIRM_NOTICE =
  "‘저장 확인’ 메뉴에서 정리 결과를 확인해 주세요. 목록에 이 실행이 없으면 화면에서 이어 갈 수 없고 백엔드 작업이 먼저 필요해요.";
const UNSUPPORTED_NOTICE = "이 상태를 화면에서 다시 실행하는 기능은 아직 없어요. 백엔드 작업이 먼저 필요해요.";

test.each<[string, string, string]>([
  ["저장 확인 메뉴", "CONFIRM", CONFIRM_NOTICE],
  ["같은 이유의 C01 단계", "C01", UNSUPPORTED_NOTICE],
])("정리 재확인 %s 안내", async (_, stage, text) => {
  const { run } = server({
    [DIAGNOSE]: [
      [200, { ...PLAN, action: "MANUAL", stage, reason: "REVALIDATE_CLEANUP_BEFORE_RESUMING" }],
    ],
  });
  render(<Recovery initial="run-1" busy={false} run={run} />);
  await screen.findByText(/실행 ID: run-1/);
  screen.getByText(text);
  expect(screen.queryByText(text === CONFIRM_NOTICE ? UNSUPPORTED_NOTICE : CONFIRM_NOTICE)).toBeNull();
});

test.each<[string, object]>([
  ["정상 게시 대기", { action: "VERIFY_POST", stage: "V01" }],
  ["이미 반영한 취소", { reason: "POST_CANCELLED" }],
  ["파일 정리 확인", { reason: "REVALIDATE_CLEANUP_BEFORE_RESUMING" }],
  ["저장된 단계 재개", { action: "RESUME", stage: "M01", reason: "CONTINUE_SAVED_STEP" }],
])("%s 상태에는 재개 버튼이 없다", async (_, change) => {
  const { run } = server({ [DIAGNOSE]: [[200, { ...PLAN, ...change }]] });
  render(<Recovery initial="run-1" busy={false} run={run} />);
  await screen.findByText(/실행 ID: run-1/);
  expect(screen.queryByRole("button", { name: "게시 확인 요청하기" })).toBeNull();
});

test.each<[Reply, RegExp]>([
  [[200, { run_status: "PUBLISHED" }], /이어 갔어요/],
  [[409, { detail: "예약 작업 근거를 확인할 수 없습니다." }], /근거를 확인/],
  [[0], /처리됐는지 확인할 수 없어요/],
  [[200, { run_status: "MANUAL_REQUIRED" }], /아직 확인이 필요해요/],
])("게시 확인은 직접 확인한 뒤 한 번만 보내고 다시 진단한다 %#", async (posted, text) => {
  const { run, sent, notices } = server({
    [DIAGNOSE]: [
      [200, PLAN],
      [200, PLAN],
    ],
    [VERIFY]: [posted],
  });
  render(<Recovery initial="run-1" busy={false} run={run} />);
  await screen.findByText("게시 확인 이어 가기");
  type("Buffer에서 무엇을 확인했나요?", "예약 목록에 있어요");
  expect(button("게시 확인 요청하기").disabled).toBe(true);
  check("Buffer에서 직접 확인했어요");
  fireEvent.click(button("게시 확인 요청하기"));
  await vi.waitFor(() => expect(notices[0]?.text).toMatch(text));
  expect(sent).toEqual([[VERIFY, { feedback: "예약 목록에 있어요" }]]);
  // 다시 보내려면 다시 확인해야 한다
  await screen.findByText("게시 확인 이어 가기");
  expect(button("게시 확인 요청하기").disabled).toBe(true);
});

test.each<[string, object, string | null]>([
  [
    "취소 저장 뒤 실제 게시",
    { reason: "BOOKING_CANCELLED_REQUIRES_REVIEW", post: { status: "PUBLISHED" } },
    "게시 확인 요청하기",
  ],
  ["노션 취소 미반영", { reason: "POST_CANCELLED_NOTION_UNSYNCED" }, "취소 반영 요청하기"],
  ["여러 저장 단계", { reason: "MULTIPLE_SAVED_STEPS" }, null],
])("%s: 서버가 받을 수 있는 요청만 연다", async (_, change, name) => {
  const { run } = server({ [DIAGNOSE]: [[200, { ...PLAN, ...change }]] });
  render(<Recovery initial="run-1" busy={false} run={run} />);
  await screen.findByText(/실행 ID: run-1/);
  expect(screen.queryByRole("button", { name: /요청하기$/ })?.textContent ?? null).toBe(name);
});

const row = (run_id: string, action: string, publication: string) => ({
  run_id,
  action,
  stage: "V01",
  publication,
  buffer_post_id: "p",
  recorded_post_id: "p",
});

test("재확인 대기·실패·수동 확인을 나누고 진단으로 넘긴다", async () => {
  const { run } = server({
    "GET /admin/publications/schedule": [[503]],
    "GET /admin/publications/unresolved": [
      [
        200,
        [
          row("a", "RETRY", "PENDING"),
          row("b", "MANUAL", "FAILED"),
          row("c", "MANUAL", "UNKNOWN"),
        ],
      ],
    ],
  });
  const diagnose = vi.fn();
  render(<Publications busy={false} run={run} diagnose={diagnose} />);
  await screen.findByText("자동 재확인 대기 1건");
  screen.getByText("게시 실패 1건");
  screen.getByText("수동 확인 1건");
  fireEvent.click(button("c 진단"));
  expect(diagnose).toHaveBeenCalledWith("c");
});

test("자동 확인이 꺼져 있으면 재확인 대기 안내가 다시 조회를 약속하지 않는다", async () => {
  const { run } = server({
    "GET /admin/publications/schedule": [
      [200, { running: false, interval_seconds: 60, next_run_at: null }],
    ],
    "GET /admin/publications/unresolved": [[200, [row("a", "RETRY", "PENDING")]]],
  });
  render(<Publications busy={false} run={run} diagnose={vi.fn()} />);
  await screen.findByText("자동 재확인 대기 1건");
  screen.getByText(
    "조회에 실패했거나 확인 중에 멈췄어요. 자동 확인이 꺼져 있어 다시 조회되지 않아요.",
  );
  expect(screen.queryByText(/다음 회차에 서버가/)).toBeNull();
});

test.each([[404], [503]])(
  "자동 확인 상태를 못 읽으면(%i) 재확인 대기 안내가 다시 조회를 약속하지 않는다",
  async (status) => {
    const { run } = server({
      "GET /admin/publications/schedule": [[status]],
      "GET /admin/publications/unresolved": [[200, [row("a", "RETRY", "PENDING")]]],
    });
    render(<Publications busy={false} run={run} diagnose={vi.fn()} />);
    await screen.findByText("자동 재확인 대기 1건");
    screen.getByText(
      "조회에 실패했거나 확인 중에 멈췄어요. 자동 재확인이 도는지 확인되지 않아요.",
    );
    expect(screen.queryByText(/다음 회차에 서버가/)).toBeNull();
  },
);

test.each(["USER", "ADMIN"])("새 메뉴는 팀장에게만 보인다: %s", async (role) => {
  server({
    "GET /auth/me": [
      [200, { user_id: "a", email: "a@b.test", role, verify_code: null, name: "이름" }],
    ],
    "GET /admin/users": [[200, []]],
  });
  render(<Page />);
  await screen.findByRole("button", { name: "업로드 기록" });
  for (const name of ["저장 확인", "게시 확인", "실행 복구"]) {
    expect(!!screen.queryByRole("button", { name })).toBe(role === "ADMIN");
  }
});

const base = "/admin/recovery/run-1";
async function diagnose(stage: string, reply: Reply, changes = {}) {
  const short = stage === "SHORTEN";
  const made = server({
    [DIAGNOSE]: [[200, {
      ...PLAN, stage, action: short ? "ANSWER" : "MANUAL",
      reason: short ? "SAVED_HUMAN_REQUEST" : "FAILED_STEP_REQUIRES_INVESTIGATION",
    }]],
    [`GET ${base}/resume`]: [[200, {
      run_id: "run-1", stage, target: "a@2", shorten: null, ...changes,
    }]],
    [`POST ${base}/${short ? "shorten" : "resume"}`]: [reply],
  });
  render(<Recovery initial="run-1" busy={false} run={made.run} />);
  await screen.findByText(/실행 ID: run-1/);
  return made;
}

test("P04 재개 후 H01에 도착하면 콘티 고르기를 안내한다", async () => {
  const { notices } = await diagnose("P04", [200, { run_id: "run-1", run_status: "PENDING_SELECT" }]);
  type(/확인 내용/, "확인");
  check(/대상과 처리/);
  fireEvent.click(button("단계 재개하기"));
  await vi.waitFor(() => expect(notices).toHaveLength(1));
  expect(notices[0].text).toMatch(/H01.*콘티 고르기/);
  expect(notices[0].error).toBeFalsy();
});

test.each(["P04", "P05", "M03"])("%s 재개 대상 고정과 중복 방지", async (stage) => {
  const { sent, notices } = await diagnose(stage, [200, { run_id: "run-1", run_status: "PENDING_APPROVAL" }]);
  check(/대상과 처리/);
  type(/확인 내용/, "확인");
  expect(button("단계 재개하기").disabled).toBe(true);
  check(/대상과 처리/);
  const submit = button("단계 재개하기");
  fireEvent.click(submit);
  fireEvent.click(submit);
  await vi.waitFor(() => expect(notices).toHaveLength(1));
  expect(sent).toEqual([[`POST ${base}/resume`, { stage, target: "a@2", feedback: "확인" }]]);
  expect(notices[0].text).toMatch(/H02/);
});

test.each([{ stage: "S06" }, { stage: "P04" }, { target: " " }, { run_id: "other" }])(
  "진단과 다른 대상 또는 단계 차단 %j", async (changes) => {
    await diagnose("M03", [500], changes);
    expect(screen.queryByText("단계 재개하기")).toBeNull();
  },
);

test.each(["edit_conti", "discard"])("SHORTEN %s 선택과 충돌", async (decision) => {
  const { sent, notices } = await diagnose("SHORTEN", [409, { detail: "지난 요청" }], {
    stage: null, target: null,
    shorten: { stage: "SHORTEN", selected_id: "a", request_id: "req", can_retry: decision === "edit_conti" },
  });
  if (decision === "discard") expect(screen.queryByText(/콘티 수정 후/)).toBeNull();
  check(/대상과 처리/);
  fireEvent.change(screen.getByRole("combobox"), { target: { value: decision } });
  expect(screen.getByRole<HTMLInputElement>("checkbox").checked).toBe(false);
  type(/줄일까요|확인 내용/, "도입부");
  check(/대상과 처리/);
  fireEvent.click(button(/요청하기|폐기하기/));
  await vi.waitFor(() => expect(notices).toHaveLength(1));
  expect(sent).toEqual([[`POST ${base}/shorten`, { request_id: "req", decision, feedback: "도입부" }]]);
  expect(notices[0]).toMatchObject({ error: true, text: expect.stringContaining("지난 요청") });
});

const REBOOK = "/admin/bookings/run-1/rebook";

async function diagnoseFailed(rebook: Reply, posted?: Reply) {
  const plan = {
    run_id: "run-1", action: "MANUAL", stage: null, reason: "BOOKING_EVIDENCE_INCOMPLETE",
    last_event: null, retention_event: null, post: null,
  };
  const made = server({
    "GET /admin/recovery/run-1": [[200, plan], [200, plan]],
    [`GET ${REBOOK}`]: [rebook, rebook],
    [`POST ${REBOOK}`]: posted ? [posted] : [],
  });
  render(<Recovery initial="run-1" busy={false} run={made.run} />);
  await screen.findByText("예약 기록이 서로 맞지 않거나 부족해요.");
  return made;
}

test("거절된 예약은 확인한 새 시각과 지금 승인 번호로 한 번만 다시 예약한다", async () => {
  const { sent, notices } = await diagnoseFailed(
    [200, { request_id: "digest", publish_at: "2099-01-01T00:00:00+00:00", blocked: "" }],
    [200, { run_status: "SCHEDULED" }],
  );
  type("새 게시 시각 (한국 시각)", "2099-12-27T18:30");
  expect(button("이 시각으로 다시 예약하기").disabled).toBe(true);
  check("영상과 새 게시 시각을 확인했어요");
  fireEvent.click(button("이 시각으로 다시 예약하기"));
  await vi.waitFor(() => expect(notices).toHaveLength(1));
  expect(sent).toEqual([[`POST ${REBOOK}`, { request_id: "digest", publish_at: "2099-12-27T18:30:00+09:00" }]]);
  expect(notices[0].text).toBe("다시 예약했어요.");
});

test("예약됐는지 모르면 이유만 보여 주고 다시 예약하는 단추를 주지 않는다", async () => {
  await diagnoseFailed([200, { request_id: "", publish_at: "", blocked: "확인할 수 없어요.", reason: "결과를 모릅니다." }]);
  screen.getByText("확인할 수 없어요.");
  screen.getByText("결과를 모릅니다.");
  expect(screen.queryByRole("button", { name: "이 시각으로 다시 예약하기" })).toBeNull();
});
