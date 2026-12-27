import { type FormEvent, useState } from "react";
import { api, ApiError, type Run } from "./api";

type Props = { run: Run; enter: () => Promise<unknown> };

export function Login({ run, enter }: Props) {
  const [joining, setJoining] = useState(false);

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const { name, ...account } = Object.fromEntries(new FormData(event.currentTarget));
    run(async () => {
      try {
        if (joining) await api("POST", "/auth/signup", { ...account, name });
        await api("POST", "/auth/login", account);
      } catch (error) {
        if (error instanceof ApiError && error.status === 422) {
          throw new ApiError(422, "입력한 내용의 형식을 확인해 주세요.");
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
        {joining && <NameField />}
        <div className="field">
          <label htmlFor="email">이메일</label>
          <input
            id="email"
            name="email"
            type="email"
            required
            maxLength={254}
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
        <button className="primary">{joining ? "가입하고 시작하기" : "로그인"}</button>
      </form>
      {/* next/link를 쓰면 누르기 전에 미리 불러 로그인용 쿠키가 바뀔 수 있다 */}
      <a className="button" href="/auth/google">
        구글 계정으로 계속하기
      </a>
      <p className="center">
        {joining ? "이미 가입했나요?" : "처음인가요?"}{" "}
        <button type="button" className="link" onClick={() => run(async () => setJoining(!joining))}>
          {joining ? "로그인" : "가입하기"}
        </button>
      </p>
    </section>
  );
}

/** 구글로 처음 로그인했거나 전에 가입해 이름이 없는 사람에게 한 번 묻는다. */
export function AskName({ run, enter }: Props) {
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const body = Object.fromEntries(new FormData(event.currentTarget));
    run(async () => {
      try {
        await api("PUT", "/auth/me/name", body);
      } catch (error) {
        if (error instanceof ApiError && error.status === 422) {
          throw new ApiError(422, "쓸 수 없는 이름이에요. 다른 이름을 적어 주세요.");
        }
        throw error;
      }
      await enter();
    });
  }

  return (
    <section className="panel narrow stack">
      <h1 className="center">이름을 알려 주세요</h1>
      <form className="stack" onSubmit={submit}>
        <NameField />
        <button className="primary">저장하고 계속하기</button>
      </form>
    </section>
  );
}

function NameField() {
  return (
    <div className="field">
      <label htmlFor="name">이름(별명)</label>
      <input
        id="name"
        name="name"
        required
        maxLength={20}
        pattern=".*\S.*\S.*"
        title="빈칸을 빼고 2자 이상 적어 주세요."
        autoComplete="nickname"
        aria-describedby="name-rule"
      />
      <small id="name-rule">2~20자. TIL 정리 문서에 작성자로 들어가요. 별명도 괜찮아요.</small>
    </div>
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
