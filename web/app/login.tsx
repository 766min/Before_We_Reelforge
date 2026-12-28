import { type FormEvent, useState } from "react";
import { api, ApiError, type Run } from "./api";

export function Login({ run, enter }: { run: Run; enter: () => Promise<unknown> }) {
  const [joining, setJoining] = useState(false);

  const [needsCode, setNeedsCode] = useState(false);
  const [mailNumber, setMailNumber] = useState("");

  function requestCode(form: HTMLFormElement) {
    const email = form.elements.namedItem("email") as HTMLInputElement;
    if (!email.reportValidity()) return;
    const address = email.value;
    run(async () => {
      setMailNumber(""); // 다시 요청하면 실패해도 이전 코드는 쓸 수 없다
      const sent = await api<{ mail_number: string }>("POST", "/auth/email-code", { email: address });
      if (email.value === address) setMailNumber(sent.mail_number);
      return { text: "인증 메일을 보냈어요. 10분 안에 코드를 입력해 주세요." };
    });
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const body = Object.fromEntries(new FormData(event.currentTarget));
    run(async () => {
      let joined = false;
      try {
        if (joining) {
          await api("POST", "/auth/signup", body);
          // 이제 계정이 있으니 다시 누르면 가입이 아니라 로그인을 한다
          joined = true;
          setJoining(false);
        }
        await api("POST", "/auth/login", {
          email: body.email, password: body.password, email_code: joined ? undefined : body.email_code,
        });
      } catch (error) {
        if (!(error instanceof ApiError)) throw error;
        if (!joining && error.status === 403) {
          setNeedsCode(true);
          return { text: error.message, error: true };
        }
        if (joined) {
          throw new ApiError(error.status, "가입은 됐지만 로그인하지 못했어요. 다시 로그인해 주세요.");
        }
        if (error.status === 422) {
          throw new ApiError(422, "이메일과 비밀번호 형식을 확인해 주세요.");
        }
        // 답을 받지 못했거나 서버 오류면 계정이 만들어졌는지 알 수 없다
        if (joining && (error.status === 0 || error.status >= 500)) {
          setJoining(false);
          throw new ApiError(
            error.status,
            "가입됐는지 확인하지 못했어요. 먼저 로그인해 보고, 안 되면 다시 가입해 주세요.",
          );
        }
        throw error;
      }
      await enter();
    });
  }

  return (
    <section className="panel narrow stack">
      <div className="field center">
        <Art />
        <h1>{joining ? "가입하기" : "영상 작업실 열기"}</h1>
        <p>오늘 배운 내용을 짧은 영상으로 만들어 보세요.</p>
      </div>
      <form className="stack" onSubmit={submit}>
        <div className="field">
          <label htmlFor="email">이메일</label>
          <input
            id="email"
            name="email"
            type="email"
            required
            maxLength={254}
            onChange={() => setMailNumber("")}
            autoComplete="username"
          />
        </div>
        <div className="field">
          <label htmlFor="password">비밀번호</label>
          {/* 로그인할 때는 길이를 알려 주지 않고 서버가 맞는지만 확인한다 */}
          <input
            id="password"
            name="password"
            type="password"
            required
            minLength={joining ? 10 : undefined}
            maxLength={128}
            autoComplete={joining ? "new-password" : "current-password"}
            aria-describedby={joining ? "password-rule" : undefined}
          />
          {joining && <small id="password-rule">10자 이상으로 정해 주세요.</small>}
        </div>
        {(joining || needsCode) && (
          <div className="field">
            <button type="button" onClick={(event) => requestCode(event.currentTarget.form!)}>
              이메일 인증 코드 받기
            </button>
            <label htmlFor="email_code">이메일 인증 코드</label>
            <input id="email_code" name="email_code" required pattern="[a-f0-9]{32}"
              maxLength={32} autoComplete="one-time-code" spellCheck={false}
              aria-describedby="code-rule" />
            <small id="code-rule">
              {mailNumber
                ? `메일 번호가 ${mailNumber}인 메일의 32자리 코드를 입력해 주세요.`
                : "메일로 받은 32자리 코드를 입력해 주세요."}
            </small>
          </div>
        )}
        <button className="primary">{joining ? "가입하고 시작하기" : "로그인"}</button>
      </form>
      {/* next/link를 쓰면 누르기 전에 미리 불러 로그인용 쿠키가 바뀔 수 있다 */}
      <a className="button" href="/auth/google">
        구글 계정으로 계속하기
      </a>
      <p className="center">
        {joining ? "이미 가입했나요?" : "처음인가요?"}{" "}
        <button type="button" className="link" onClick={() => run(async () => { setNeedsCode(false); setJoining(!joining); })}>
          {joining ? "로그인" : "가입하기"}
        </button>
      </p>
    </section>
  );
}

function Art() {
  return (
    <svg className="art" aria-hidden="true" viewBox="0 0 112 94">
      <rect
        x="27"
        y="13"
        width="72"
        height="57"
        rx="17"
        transform="rotate(13 63 41)"
        fill="url(#reel)"
      />
      <g transform="rotate(-10 51 54)">
        <rect x="13" y="25" width="76" height="57" rx="17" fill="#499bff" fillOpacity=".6" />
        <rect
          x="13"
          y="25"
          width="76"
          height="57"
          rx="17"
          fill="url(#glass)"
          stroke="#fff"
          strokeWidth="1.6"
        />
      </g>
      <path d="M43 44q0-5 5-3l18 10q4 3 0 6L48 67q-5 2-5-3Z" fill="white" />
    </svg>
  );
}
