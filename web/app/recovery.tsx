import { type FormEvent, useEffect, useRef, useState } from "react";
import { api, ApiError, type Notice, type Run } from "./api";
import { toKorean } from "./reviews";

// recovery_api.py의 GET /admin/recovery/{run_id}
type Plan = {
  run_id: string;
  action: string;
  stage: string | null;
  reason: string;
  last_event: string | null;
  retention_event: string | null;
  post: { status: string; published_at: string | null; url: string | null } | null;
};
type Verified = { run_status: string; publication: string | null };
// booking_api.py의 GET /admin/bookings/{run_id}/rebook. blocked가 있으면 다시 예약할 수 없다
type Rebooking = { request_id: string; publish_at: string; blocked: string; reason: string };

// 예약에서 멈췄거나 승인한 영상의 게시가 확인되지 않은 실행만 다시 예약할 수 있는지 묻는다
const askRebook = (plan: Plan) =>
  plan.stage === "B01" ||
  // 서버에 Buffer가 연결돼 있으면 게시물 없는 예약은 BOOKING_EVIDENCE_INCOMPLETE로 온다
  [
    "APPROVED_RUN_WITHOUT_PROVEN_PUBLICATION",
    "BOOKING_OR_PUBLICATION_UNCERTAIN",
    "BOOKING_EVIDENCE_INCOMPLETE",
  ].includes(plan.reason);

type Options = {
  run_id: string;
  stage: string | null;
  target: string | null;
  shorten: {
    stage: string;
    request_id: string;
    selected_id: string;
    reason: string;
    can_retry: boolean;
    error: string;
  } | null;
};

function allowed(plan: Plan, options: Options) {
  if (options.run_id !== plan.run_id) return;
  const { stage, target, shorten } = options;
  if (plan.action === "ANSWER" && plan.stage === "SHORTEN" &&
      stage === null && target === null && shorten?.stage === "SHORTEN" &&
      shorten.request_id?.trim() && shorten.selected_id && typeof shorten.can_retry === "boolean") {
    return shorten;
  }
  if (plan.action === "MANUAL" && plan.reason === "FAILED_STEP_REQUIRES_INVESTIGATION" &&
      stage && stage === plan.stage && ["P04", "P05", "M03"].includes(stage) &&
      target?.trim() && shorten === null) {
    return { stage, target };
  }
}

const ACTIONS: Record<string, string> = {
  ANSWER: "사람의 답을 기다려요",
  RESUME: "저장된 단계부터 이어야 해요",
  VERIFY_POST: "게시 결과를 확인해야 해요",
  MANUAL: "수동 확인이 필요해요",
  COMPLETE: "남은 단계가 없어요",
};
const REASONS: Record<string, string> = {
  SAVED_HUMAN_REQUEST: "답을 기다리는 요청이 저장돼 있어요.",
  REVALIDATE_CLEANUP_BEFORE_RESUMING: "파일 정리를 다시 확인해야 해요.",
  EXTERNAL_WRITE_UNCONFIRMED: "외부에 저장됐는지 확인하지 못했어요.",
  BOOKING_OR_PUBLICATION_UNCERTAIN: "예약이나 게시 결과가 불확실해요.",
  LOOK_UP_POST_BEFORE_RESUMING: "이어 가기 전에 게시물을 조회해야 해요.",
  RETENTION_EFFECT_UNVERIFIED: "파일 정리 결과를 확인하지 못했어요.",
  RUN_HELD_FOR_REVIEW: "검토가 필요해 보류됐어요.",
  APPROVED_RUN_WITHOUT_PROVEN_PUBLICATION: "승인한 영상의 게시가 확인되지 않았어요.",
  NO_SAVED_STEP: "저장된 다음 단계가 없어요.",
  MULTIPLE_SAVED_STEPS: "저장된 단계가 여러 개예요.",
  FAILED_STEP_REQUIRES_INVESTIGATION: "실패한 단계를 조사해야 해요.",
  CONTINUE_SAVED_STEP: "저장된 단계를 이어 갈 수 있는 상태예요.",
  BOOKING_IN_PROGRESS: "예약 작업이 아직 진행 중이에요.",
  BOOKING_EVIDENCE_INCOMPLETE: "예약 기록이 서로 맞지 않거나 부족해요.",
  POST_LOOKUP_FAILED: "게시물을 조회하지 못했어요.",
  POST_STATUS_UNKNOWN: "게시물 상태를 알 수 없어요.",
  POST_CANCELLED: "Buffer에서 예약이 취소된 게시물이에요.",
  POST_CANCELLED_NOTION_UNSYNCED: "예약은 취소됐는데 노션에 아직 반영되지 않았어요.",
  POST_CANCELLED_NOTION_UNKNOWN: "예약 취소가 노션에 반영됐는지 직접 확인해야 해요.",
  POST_CANCELLED_NOTION_UNVERIFIED: "노션의 취소 기록이 지금 카드와 달라요.",
  BOOKING_CANCELLED_REQUIRES_REVIEW: "예약이 취소된 것으로 저장돼 있어요.",
  BOOKING_CANCELLED_NOTION_UNSYNCED: "취소로 저장됐는데 노션에 아직 반영되지 않았어요.",
  BOOKING_CANCELLED_NOTION_UNKNOWN: "취소가 노션에 반영됐는지 직접 확인해야 해요.",
  BOOKING_CANCELLED_NOTION_UNVERIFIED: "노션의 취소 기록이 지금 카드와 달라요.",
};
// 사람의 답은 이 메뉴에서 보낸다
const ANSWER_TABS: Record<string, string> = {
  H00: "TIL 확인",
  H01: "콘티 고르기",
  H02: "영상 확인",
  CONFIRM: "저장 확인",
};
// 게시 확인 재개와 상관없는 이유. 나머지 조건은 서버가 다시 확인한다
const NOT_PUBLICATION = [
  "REVALIDATE_CLEANUP_BEFORE_RESUMING",
  "RETENTION_EFFECT_UNVERIFIED",
  "RUN_HELD_FOR_REVIEW",
  "MULTIPLE_SAVED_STEPS",
];

/** 끝났지만 게시를 확인하지 못한 실행만 게시 확인 재개를 요청할 수 있다. */
const verifiable = (plan: Plan) =>
  plan.stage === null &&
  (plan.action === "VERIFY_POST" || plan.action === "MANUAL") &&
  !NOT_PUBLICATION.includes(plan.reason) &&
  // 취소된 예약은 노션 반영만 남았거나, 취소로 저장됐는데 실제로는 게시됐을 때 이어 갈 수 있다 (recovery_api.py)
  (!plan.reason.includes("CANCELLED") ||
    plan.reason === "POST_CANCELLED_NOTION_UNSYNCED" ||
    (plan.reason === "BOOKING_CANCELLED_REQUIRES_REVIEW" && plan.post?.status === "PUBLISHED")) &&
  !plan.reason.startsWith("VIDEO_REVIEW_");

// 정리 재확인 중 저장 확인 메뉴에 있는 실행은 그 메뉴에서만 이어 갈 수 있다
const CLEANUP_CONFIRM = (plan: Plan) =>
  plan.action === "MANUAL" &&
  plan.stage === "CONFIRM" &&
  plan.reason === "REVALIDATE_CLEANUP_BEFORE_RESUMING";

// 노션에 취소 반영만 남은 상태는 같은 요청이 게시 확인 대신 그 반영을 이어 간다
const CANCEL_SYNC = "POST_CANCELLED_NOTION_UNSYNCED";

export function Recovery({ initial, busy, run }: { initial: string; busy: boolean; run: Run }) {
  const [runId, setRunId] = useState(initial);
  // undefined는 진단 결과가 없는 상태
  const [plan, setPlan] = useState<Plan>();
  const [feedback, setFeedback] = useState("");
  const [checked, setChecked] = useState(false);

  const [option, setOption] = useState<ReturnType<typeof allowed>>();
  const [decision, setDecision] = useState("");
  const [rebooking, setRebooking] = useState<Rebooking>();
  const [at, setAt] = useState("");
  const pending = useRef(false);

  function reset() {
    setOption(undefined);
    setRebooking(undefined);
    setAt("");
    setDecision("");
    setPlan(undefined);
    setFeedback("");
    setChecked(false);
  }

  const read = async (id: string) => {
    try {
      const path = `/admin/recovery/${encodeURIComponent(id)}`;
      const current = await api<Plan>("GET", path);
      if (current.run_id !== id) throw new ApiError(409, "실행 ID가 달라요. 다시 진단해 주세요.");
      if (current.reason === "FAILED_STEP_REQUIRES_INVESTIGATION" || current.stage === "SHORTEN") {
        setOption(allowed(current, await api<Options>("GET", path + "/resume")));
      }
      if (askRebook(current)) {
        try {
          setRebooking(await api<Rebooking>("GET", `/admin/bookings/${encodeURIComponent(id)}/rebook`));
        } catch (error) {
          // 예약 라우터가 없는 서버에서도 진단은 보여 준다
          if (!(error instanceof ApiError) || [401, 403].includes(error.status)) throw error;
        }
      }
      setPlan(current);
    } catch (error) {
      // 라우터를 붙이지 않은 서버는 FastAPI의 기본 404를 준다
      if (error instanceof ApiError && error.status === 404 && error.message === "Not Found") {
        throw new ApiError(404, "아직 서버에 연결되지 않아 쓸 수 없어요.");
      }
      throw error;
    }
  };
  const inspect = (id: string) => {
    reset();
    run(() => read(id));
  };

  const opened = useRef(false);
  useEffect(() => {
    if (busy || opened.current || !initial) return;
    opened.current = true;
    inspect(initial);
  }, [busy]);

  async function verify(id: string, text: string): Promise<Notice> {
    // 다시 읽기에 실패해도 POST의 결과 안내는 남긴다
    const again = () =>
      read(id).catch((error) => {
        if (!(error instanceof ApiError) || [401, 403].includes(error.status)) throw error;
      });
    let after: Verified;
    try {
      after = await api<Verified>(
        "POST",
        `/admin/recovery/${encodeURIComponent(id)}/verify-publication`,
        { feedback: text },
      );
    } catch (error) {
      if (!(error instanceof ApiError) || [401, 403].includes(error.status)) throw error;
      // 처리됐을 수도 있어 다시 보내지 않고 지금 상태를 읽는다. 읽지 못하면 폼도 없어진다
      reset();
      await again();
      const unsure = error.status === 0 || error.status >= 500;
      return {
        text: unsure ? `처리됐는지 확인할 수 없어요. ${error.message}` : error.message,
        error: true,
      };
    }
    reset();
    await again();
    if (after.publication === "CANCELLED") {
      return {
        text: `취소 상태를 이어 갔어요. 노션 반영은 진단 결과를 확인해 주세요. 실행 상태: ${after.run_status}`,
        error: after.run_status !== "COMPENSATED",
      };
    }
    // 200이어도 다시 사람이 확인할 상태로 멈출 수 있다
    if (!["SCHEDULED", "PUBLISHED"].includes(after.run_status)) {
      return { text: `아직 확인이 필요해요. 실행 상태: ${after.run_status}`, error: true };
    }
    return { text: `게시 확인을 이어 갔어요. 실행 상태: ${after.run_status}` };
  }

  function recover(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!plan || !option || busy || pending.current || !checked || !feedback.trim()) return;
    const short = "request_id" in option;
    if (short && decision !== "discard" && !(decision === "edit_conti" && option.can_retry)) return;
    const body = short
      ? { request_id: option.request_id, decision, feedback }
      : { stage: option.stage, target: option.target, feedback };
    const path = `/admin/recovery/${encodeURIComponent(plan.run_id)}/${short ? "shorten" : "resume"}`;
    pending.current = true;
    run(async () => {
      try {
        const result = await api<{ run_status: string; run_id: string }>("POST", path, body);
        const status = result.run_status;
        if (result.run_id !== plan.run_id || !status) throw new ApiError(0, "결과를 읽지 못했어요.");
        if (status === "PENDING_SELECT") return { text: "H01에 도착했어요. 콘티 고르기 메뉴에서 콘티를 선택해 주세요." };
        if (status === "PENDING_APPROVAL") return { text: "H02에 도착했어요. 영상 확인 메뉴에서 검토해 주세요." };
        if (status === "DISCARDED") return { text: "실행을 폐기했어요." };
        return { text: `실행 상태: ${status}. 다시 진단해 다음 단계를 확인해 주세요.`, error: true };
      } catch (error) {
        if (!(error instanceof ApiError) || [401, 403].includes(error.status)) throw error;
        const message = error.status === 409 ? "상태나 대상을 다시 확인해 주세요."
          : "처리 결과를 다시 진단해 주세요.";
        return { text: `${message} ${error.message}`, error: true };
      } finally {
        reset();
        pending.current = false;
      }
    });
  }

  function rebook(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!plan || !rebooking?.request_id || busy || pending.current || !checked || !at) return;
    const body = { request_id: rebooking.request_id, publish_at: `${at}:00+09:00` };
    const path = `/admin/bookings/${encodeURIComponent(plan.run_id)}/rebook`;
    pending.current = true;
    run(async () => {
      try {
        const { run_status } = await api<{ run_status: string }>("POST", path, body);
        return run_status === "SCHEDULED"
          ? { text: "다시 예약했어요." }
          : { text: `예약하지 못했어요. 실행 상태: ${run_status}. 다시 진단해 주세요.`, error: true };
      } catch (error) {
        if (!(error instanceof ApiError) || [401, 403].includes(error.status)) throw error;
        // 처리됐을 수도 있어 다시 보내지 않는다
        const unsure = error.status === 0 || error.status >= 500;
        return {
          text: unsure ? `처리됐는지 확인할 수 없어요. 다시 진단해 주세요. ${error.message}` : error.message,
          error: true,
        };
      } finally {
        reset();
        pending.current = false;
      }
    });
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    inspect(runId);
  }

  return (
    <section className="panel stack">
      <div className="field">
        <h1>실행 복구</h1>
        <p>멈춘 실행을 읽기만 해서 진단해요. 진단은 아무것도 바꾸지 않아요.</p>
      </div>
      <form className="row" onSubmit={submit}>
        <input
          className="email"
          disabled={busy}
          aria-label="실행 ID"
          placeholder="실행 ID"
          required
          pattern="[a-z0-9_\-]+"
          value={runId}
          onChange={(event) => {
            setRunId(event.target.value.trim());
            reset();
          }}
        />
        <button disabled={busy || !runId}>진단하기</button>
      </form>
      {plan && (
        <>
          <div className="field">
            <h2>{ACTIONS[plan.action] ?? plan.action}</h2>
            <p>{REASONS[plan.reason] ?? plan.reason}</p>
            <small>
              실행 ID: {plan.run_id} · 단계: {plan.stage ?? "없음"} · 마지막 기록:{" "}
              {plan.last_event ?? "없음"}
            </small>
            {plan.retention_event && <small>정리 기록: {plan.retention_event}</small>}
            {plan.post && (
              <p>
                Buffer 게시물: {plan.post.status}
                {plan.post.published_at &&
                  ` · ${new Date(plan.post.published_at).toLocaleString("ko-KR")}`}
                {plan.post.url?.startsWith("https://") && (
                  <>
                    {" · "}
                    <a href={plan.post.url} target="_blank" rel="noreferrer">
                      게시물 보기
                    </a>
                  </>
                )}
              </p>
            )}
          </div>
          {plan.action === "ANSWER" && ANSWER_TABS[plan.stage ?? ""] && (
            <p>‘{ANSWER_TABS[plan.stage!]}’ 메뉴에서 답해 주세요.</p>
          )}
          {rebooking?.reason && <p>{rebooking.reason}</p>}
          {rebooking?.blocked && <p>{rebooking.blocked}</p>}
          {rebooking?.request_id ? (
            <form className="field" onSubmit={rebook}>
              <h2>예약 다시 하기</h2>
              <p>
                Buffer에 게시물이 만들어지기 전에 실패했어요. 저장한 영상과 콘티를 그대로 쓰고 새 게시
                시각으로 다시 예약해요. 이 승인은 내 이름으로 남아요.
              </p>
              <label className="field">
                새 게시 시각 (한국 시각)
                <input
                  type="datetime-local"
                  required
                  value={at}
                  min={toKorean(new Date(Date.now() + 3 * 60_000).toISOString())}
                  onChange={(event) => {
                    setAt(event.target.value);
                    setChecked(false);
                  }}
                />
              </label>
              <label className="choice">
                <input type="checkbox" checked={checked}
                  onChange={(event) => setChecked(event.target.checked)} />
                영상과 새 게시 시각을 확인했어요
              </label>
              <button className="primary" disabled={busy || !checked || !at}>
                이 시각으로 다시 예약하기
              </button>
            </form>
          ) : option ? (
            <form className="field" onSubmit={recover}>
              {"request_id" in option ? (
                <>
                  <h2>콘티 줄이기 · {option.selected_id}</h2>
                  <p>{option.reason} {option.error}</p>
                  <small>요청 ID: {option.request_id}</small>
                  <label>
                    처리 방법
                    <select required value={decision} onChange={(event) => {
                      setDecision(event.target.value);
                      setChecked(false);
                      setFeedback("");
                    }}>
                      <option value="">선택해 주세요</option>
                      {option.can_retry && <option value="edit_conti">콘티 수정 후 영상 다시 만들기</option>}
                      <option value="discard">실행 폐기</option>
                    </select>
                  </label>
                  {!option.can_retry && <p>영상 재시도 한도에 도달해 폐기만 가능해요.</p>}
                </>
              ) : (
                <>
                  <h2>{option.stage} 재개 · {option.target}</h2>
                  <p>{option.stage === "M03" ? "같은 영상 판본으로 다시 시도해요. 길이가 넘치면 콘티 수정 요청으로 넘어가요."
                    : "해당 단계의 모든 화자 등록을 확인해 주세요."}</p>
                </>
              )}
              <p>콘티 수정이나 재개 시 생성 비용이 발생할 수 있어요.</p>
              <label className="field">
                {decision === "edit_conti" ? "어떤 내용을 줄일까요?" : "확인 내용 또는 폐기 사유"}
                <textarea required maxLength={2000} value={feedback} onChange={(event) => {
                  setFeedback(event.target.value);
                  setChecked(false);
                }} />
              </label>
              <label className="choice">
                <input type="checkbox" checked={checked}
                  onChange={(event) => setChecked(event.target.checked)} />
                대상과 처리 내용을 확인했어요
              </label>
              <button className="primary" disabled={busy || !checked || !feedback.trim() ||
                ("request_id" in option && !decision)}>
                {busy ? "처리 중…" : decision === "discard" ? "실행 폐기하기" :
                  decision === "edit_conti" ? "콘티 수정 요청하기" : "단계 재개하기"}
              </button>
            </form>
          ) : verifiable(plan) ? (
            <form
              className="field"
              onSubmit={(event) => {
                event.preventDefault();
                if (checked && feedback.trim()) run(() => verify(plan.run_id, feedback));
              }}
            >
              <h2>{plan.reason === CANCEL_SYNC ? "취소 반영 이어 가기" : "게시 확인 이어 가기"}</h2>
              <p>
                Buffer에서 예약, 게시, 취소 상태를 직접 확인한 뒤에만 보내 주세요. 새로 예약하지 않고{" "}
                {plan.reason === CANCEL_SYNC ? "노션에 취소 반영만" : "게시 확인만"} 이어 가요. 조건이
                맞지 않으면 서버가 거절해요.
              </p>
              <label className="field">
                Buffer에서 무엇을 확인했나요?
                <textarea
                  required
                  maxLength={2000}
                  rows={3}
                  value={feedback}
                  onChange={(event) => { setFeedback(event.target.value); setChecked(false); }}
                />
              </label>
              <label className="choice">
                <input
                  type="checkbox"
                  checked={checked}
                  onChange={(event) => setChecked(event.target.checked)}
                />
                Buffer에서 직접 확인했어요
              </label>
              <button className="primary" disabled={busy || !checked || !feedback.trim()}>
                {plan.reason === CANCEL_SYNC ? "취소 반영 요청하기" : "게시 확인 요청하기"}
              </button>
            </form>
          ) : (
            plan.action !== "COMPLETE" &&
            plan.action !== "ANSWER" && (
              <p>
                {CLEANUP_CONFIRM(plan)
                  ? "‘저장 확인’ 메뉴에서 정리 결과를 확인해 주세요. 목록에 이 실행이 없으면 화면에서 이어 갈 수 없고 백엔드 작업이 먼저 필요해요."
                  : "이 상태를 화면에서 다시 실행하는 기능은 아직 없어요. 백엔드 작업이 먼저 필요해요."}
              </p>
            )
          )}
        </>
      )}
      <small>
        Buffer에서 지워 조회되지 않는 예약을 취소로 확인 처리하는 기능은 아직 없어요.
        confirm-cancelled API(#299)가 먼저 필요해요.
      </small>
    </section>
  );
}
