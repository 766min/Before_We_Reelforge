import { useEffect, useRef, useState } from "react";
import { api, ApiError, type Role, type Run } from "./api";
import type { Result } from "./uploads";

// 서버가 주는 값 (upload_history.py)
type Upload = {
  upload_id: string;
  uploader: string | null;
  uploaded_at: string;
  files: Result[];
};
type History = { uploads: Upload[]; next: string | null };

/** 지난 업로드 결과. 팀장은 모든 사람의 것을, 팀원은 본인 것만 본다. 권한은 서버가 확인한다. */
export function UploadHistory({ role, busy, run }: { role: Role | null; busy: boolean; run: Run }) {
  // undefined는 아직 불러오지 못한 상태
  const [found, setFound] = useState<History>();
  const asked = useRef(false); // 처음 한 번만 저절로 불러온다. 실패해도 되풀이하지 않는다
  const path = role === "ADMIN" ? "/admin/uploads" : "/uploads/history";

  function refresh() {
    run(async () => {
      setFound(undefined); // 실패하면 옛 목록을 지금 결과처럼 남기지 않는다
      setFound(await api<History>("GET", path));
    });
  }

  function more({ uploads, next }: History) {
    run(async () => {
      try {
        const older = await api<History>("GET", `${path}?before=${next}`);
        setFound({ uploads: [...uploads, ...older.uploads], next: older.next });
      } catch (error) {
        // 로그아웃했거나 권한을 잃었으면 이미 받은 목록도 지운다. 역할 재확인은 실패할 수 있다
        if (error instanceof ApiError && [401, 403].includes(error.status)) setFound(undefined);
        throw error;
      }
    });
  }

  useEffect(() => {
    // 다른 일을 처리하는 동안 부른 run은 무시되므로 끝난 뒤에 부른다
    if (!role || busy || asked.current) return;
    asked.current = true;
    refresh();
  }, [role, busy]);

  if (!role) return null;
  return (
    <section className="panel stack">
      <div className="field">
        <h1>지난 업로드 결과</h1>
        <p>
          {role === "ADMIN" ? "모든 사람이" : "내가"} 최근 1년 동안 올린 파일이 저장됐는지와 저장하지
          못한 이유를 볼 수 있어요.
        </p>
      </div>
      {found === undefined && (
        <p>{busy ? "업로드 결과를 불러오고 있어요." : "업로드 결과를 불러오지 못했어요."}</p>
      )}
      {found?.uploads.length === 0 && <p>보여 줄 업로드 결과가 없어요.</p>}
      {found?.uploads.map((one) => (
        <section key={one.upload_id} className="field">
          <h2>
            {one.uploader ?? "이름 없음"} ·{" "}
            {new Date(one.uploaded_at).toLocaleString("ko-KR", {
              timeZone: "Asia/Seoul",
              dateStyle: "long",
              timeStyle: "short",
              hourCycle: "h23",
            })}
          </h2>
          <p>
            {one.files.length}개 중 {one.files.filter((file) => file.status === "SAVED").length}개
            저장
          </p>
          <ul>
            {one.files.map((file) => (
              <li key={file.file_number} className="row">
                <span className="email">{file.file_name}</span>
                <span>
                  {file.status === "SAVED"
                    ? "저장했어요"
                    : (file.failure_reason ?? "저장됐는지 확인하지 못했어요")}
                </span>
              </li>
            ))}
          </ul>
        </section>
      ))}
      {found?.next && (
        <button disabled={busy} onClick={() => more(found)}>
          더 보기
        </button>
      )}
      <button disabled={busy} onClick={refresh}>
        다시 불러오기
      </button>
    </section>
  );
}
