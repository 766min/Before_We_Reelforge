import { type FormEvent, useState } from "react";
import { type Account, api, ApiError, type Me, type Role, ROLES, type Run } from "./api";

type Actions = { me: Me; run: Run; refresh: () => Promise<void> };

export function Members({
  accounts,
  busy,
  ...actions
}: Actions & { accounts?: Account[]; busy: boolean }) {
  if (!accounts) {
    return (
      <section className="panel narrow field center">
        <h1>팀원 관리</h1>
        <p>{busy ? "목록을 불러오고 있어요." : "팀원 목록을 불러오지 못했어요."}</p>
        {!busy && (
          <button className="primary" onClick={() => actions.run(actions.refresh)}>
            목록 다시 불러오기
          </button>
        )}
      </section>
    );
  }
  const rows = (found: Account[]) =>
    // 역할이 바뀌면 새로 그려 고르던 값이 남지 않게 한다
    found.map((user) => <Row key={user.user_id + user.role} user={user} {...actions} />);
  const pending = accounts.filter((user) => !user.role);
  return (
    <section className="panel stack">
      <div className="field">
        <h1>팀원 관리</h1>
        <p>가입한 사람을 승인하고 역할을 바꿔요.</p>
      </div>
      <div className="field">
        <h2>승인 기다리는 사람</h2>
        <small>
          확인 코드는 원래 알던 연락처로 직접 물어보세요. 모르는 사람이 먼저 보낸 코드는 쓰지
          마세요.
        </small>
        {pending.length ? <ul>{rows(pending)}</ul> : <p>기다리는 사람이 없어요.</p>}
      </div>
      <div className="field">
        <h2>승인한 사람</h2>
        <ul>{rows(accounts.filter((user) => user.role))}</ul>
      </div>
    </section>
  );
}

function Row({ user, me, run, refresh }: Actions & { user: Account }) {
  // 빈 값은 승인 취소
  const [role, setRole] = useState<Role | "">(user.role ?? "USER");

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const code = new FormData(event.currentTarget).get("code")?.toString().trim() ?? null;
    run(async () => {
      let unclear = false;
      try {
        await api("PUT", `/admin/users/${user.user_id}`, { role: role || null, code });
      } catch (error) {
        // 답을 못 받았거나 서버 오류면 저장됐을 수도 있다. 4xx는 저장하지 않고 거절한 것이다
        if (!(error instanceof ApiError) || (error.status > 0 && error.status < 500)) throw error;
        unclear = true;
      }
      const result = unclear
        ? `${user.email} 님의 변경이 저장됐는지 알 수 없어요.`
        : role
          ? `${user.email} 님을 ${ROLES[role]}으로 정했어요.`
          : `${user.email} 님의 승인을 취소했어요.`;
      try {
        // 실패하면 목록이 지워져, 다시 불러오기 전에는 같은 변경을 또 보낼 수 없다
        await refresh();
      } catch (error) {
        if (!(error instanceof ApiError) || [401, 403].includes(error.status)) throw error;
        // 저장이 끝났으면 실패로 알리지 않는다
        return { text: `${result} 최신 목록은 아직 불러오지 못했어요.`, error: unclear };
      }
      if (unclear) return { text: `${result} 목록에서 지금 역할을 확인해 주세요.`, error: true };
      return { text: result };
    });
  }

  if (user.role && user.user_id === me.user_id) {
    return (
      <li className="row">
        <span className="email">{user.email}</span>나 · {ROLES[user.role]}
      </li>
    );
  }
  return (
    <li>
      <form className="row" onSubmit={submit}>
        <span className="email">{user.email}</span>
        {!user.verified && (
          <input
            name="code"
            required
            maxLength={20}
            placeholder="확인 코드"
            aria-label="확인 코드"
            autoComplete="off"
          />
        )}
        <select
          aria-label="역할"
          value={role}
          onChange={(event) => setRole(event.target.value as Role | "")}
        >
          <option value="USER">팀원</option>
          <option value="ADMIN">팀장</option>
          {user.role && <option value="">승인 취소</option>}
        </select>
        <button disabled={role === user.role}>{user.role ? "바꾸기" : "승인하기"}</button>
      </form>
    </li>
  );
}
