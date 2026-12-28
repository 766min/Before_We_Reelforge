import type { FormEvent } from "react";
import { api, ApiError, type Me, type Run } from "./api";

/** 승인된 사람에게 TIL 문서에 쓸 이름을 한 번 묻는다. */
export function AskName({ run, reopen }: { run: Run; reopen: () => Promise<Me | null> }) {
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const body = Object.fromEntries(new FormData(event.currentTarget));
    run(async () => {
      let unclear: ApiError | undefined;
      try {
        await api("PUT", "/auth/me/name", body);
      } catch (error) {
        if (!(error instanceof ApiError)) throw error;
        if (error.status === 422) {
          throw new ApiError(422, "쓸 수 없는 이름이에요. 다른 이름을 적어 주세요.");
        }
        // 답을 못 받았거나 서버 오류면 저장됐을 수도 있다. 4xx는 저장하지 않고 거절한 것이다
        if (error.status > 0 && error.status < 500) throw error;
        unclear = error;
      }
      const me = await reopen();
      if (unclear && me && !me.name) throw unclear;
    });
  }

  return (
    <section className="panel narrow stack">
      <h1 className="center">이름을 알려 주세요</h1>
      <form className="stack" onSubmit={submit}>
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
          <small id="name-rule">
            2~20자. TIL 정리 문서에 작성자로 들어가요. 별명도 괜찮아요. 저장하면 바꿀 수 없어요.
          </small>
        </div>
        <button className="primary">저장하고 계속하기</button>
      </form>
    </section>
  );
}
