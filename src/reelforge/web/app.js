"use strict";

const $ = (id) => document.getElementById(id);
const ROLES = { USER: "팀원", ADMIN: "팀장" };
const SCREENS = ["login", "waiting", "ready", "members"];
// 구글 로그인에 실패하면 서버가 /?error=이름 으로 돌려보낸다 (auth.py)
const GOOGLE_ERRORS = {
  retry: "로그인을 처음부터 다시 해 주세요.",
  google: "구글 로그인을 하지 못했어요. 다시 시도해 주세요.",
  password: "비밀번호로 가입한 이메일이에요. 비밀번호로 로그인해 주세요.",
};
let joining = false;

class ApiError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

async function api(method, path, body) {
  let response;
  try {
    response = await fetch(path, {
      method,
      headers: body && { "Content-Type": "application/json" },
      body: body && JSON.stringify(body),
      cache: "no-store",
    });
  } catch {
    throw new ApiError(0, "서버에 연결하지 못했어요. 잠시 뒤 다시 시도해 주세요.");
  }
  if (response.ok) return response.status === 204 ? null : response.json();
  const answer = await response.json().catch(() => ({}));
  throw new ApiError(
    response.status,
    answer.detail || answer.message || "처리하지 못했어요. 잠시 뒤 다시 시도해 주세요.",
  );
}

function show(screen) {
  for (const id of SCREENS) $(id).hidden = id !== screen;
  $("account").hidden = screen === "login";
}

function setMode(join) {
  joining = join;
  $("login-title").textContent = join ? "가입하기" : "영상 작업실 열기";
  $("login-submit").textContent = join ? "가입하고 시작하기" : "로그인";
  $("switch-text").textContent = join ? "이미 가입했나요?" : "처음인가요?";
  $("switch").textContent = join ? "로그인" : "가입하기";
  $("password-rule").hidden = !join;
  $("password").autocomplete = join ? "new-password" : "current-password";
  // 로그인할 때는 길이를 알려 주지 않고 서버가 맞는지만 확인한다
  $("password").minLength = join ? 10 : 0;
  $("password").maxLength = 128;
}

/** 버튼을 누른 일 하나를 처리한다. 끝날 때까지 다시 누르지 못하게 한다. */
async function run(work) {
  if ($("error").dataset.busy) return;
  $("error").dataset.busy = "1";
  $("error").textContent = $("done").textContent = "";
  document.querySelector("main").inert = true;
  try {
    await work();
  } catch (error) {
    if (!(error instanceof ApiError)) throw error;
    $("error").textContent = error.message;
    // 로그인이 끝났거나 그사이 역할이 바뀌었으면 맞는 화면으로 옮긴다
    if ([401, 403].includes(error.status)) await enter().catch(() => show("login"));
  } finally {
    document.querySelector("main").inert = false;
    delete $("error").dataset.busy;
  }
}

/** 로그인한 사람에게 맞는 화면을 연다. */
async function enter() {
  let me;
  try {
    me = await api("GET", "/auth/me");
  } catch (error) {
    show("login");
    if (error.status === 401) return;
    throw error;
  }
  $("who").textContent = `${me.email} · ${ROLES[me.role] ?? "승인 대기"}`;
  if (me.role === "ADMIN") {
    await listMembers(me);
    show("members");
  } else if (me.role) {
    show("ready");
  } else {
    // 구글로 가입한 사람은 확인 코드가 없다
    $("code-box").hidden = !me.verify_code;
    $("code").textContent = me.verify_code ?? "";
    show("waiting");
  }
}

async function listMembers(me) {
  const users = await api("GET", "/admin/users");
  const rows = (found) => found.map((user) => row(user, me));
  $("pending").replaceChildren(...rows(users.filter((user) => !user.role)));
  $("approved").replaceChildren(...rows(users.filter((user) => user.role)));
}

function row(user, me) {
  const item = $("person").content.cloneNode(true);
  const form = item.querySelector("form");
  const { code, role } = form.elements;
  const button = form.querySelector("button");
  form.querySelector(".email").textContent = user.email;
  if (user.verified) code.remove();
  if (user.user_id === me.user_id) {
    role.remove();
    button.replaceWith(`나 · ${ROLES[user.role]}`);
    return item;
  }
  if (user.role) {
    role.value = user.role;
    button.textContent = "바꾸기";
    button.disabled = true;
    role.onchange = () => (button.disabled = role.value === user.role);
  } else {
    role.querySelector("[value='']").remove();
    button.textContent = "승인하기";
  }
  form.onsubmit = (event) => {
    event.preventDefault();
    run(async () => {
      const body = { role: role.value || null, code: user.verified ? null : code.value.trim() };
      await api("PUT", `/admin/users/${user.user_id}`, body);
      await enter();
      $("done").textContent = body.role
        ? `${user.email} 님을 ${ROLES[body.role]}으로 정했어요.`
        : `${user.email} 님의 승인을 취소했어요.`;
    });
  };
  return item;
}

$("login-form").onsubmit = (event) => {
  event.preventDefault();
  run(async () => {
    const body = { email: $("email").value, password: $("password").value };
    try {
      if (joining) await api("POST", "/auth/signup", body);
      await api("POST", "/auth/login", body);
    } catch (error) {
      if (error.status === 422) error.message = "이메일과 비밀번호 형식을 확인해 주세요.";
      throw error;
    }
    $("login-form").reset();
    setMode(false);
    await enter();
  });
};
$("switch").onclick = () => {
  $("error").textContent = "";
  setMode(!joining);
};
$("check").onclick = () =>
  run(async () => {
    await enter();
    if (!$("waiting").hidden) $("done").textContent = "아직 승인되지 않았어요.";
  });
$("logout").onclick = () =>
  run(async () => {
    await api("POST", "/auth/logout");
    await enter();
  });

setMode(false);
run(async () => {
  const reason = new URLSearchParams(location.search).get("error");
  history.replaceState(null, "", "/");
  await enter();
  $("error").textContent = GOOGLE_ERRORS[reason] ?? "";
});
