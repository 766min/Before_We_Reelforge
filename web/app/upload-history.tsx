import { useEffect, useState } from "react";
import type { Role, Run } from "./api";
import type { Result } from "./uploads";

/** 한 번에 올린 파일 묶음. 서버의 조회 API는 아직 없어 모양은 제안이다. */
export type Upload = {
  upload_id: string;
  uploader: string;
  uploaded_at: string;
  files: Result[];
};

type Props = { role: Role | null; busy: boolean; run: Run; load: () => Promise<Upload[]> };

/** 팀장만 보는 지난 업로드 결과. 감추는 것은 안내일 뿐이고 권한은 서버가 확인해야 한다. */
export function UploadHistory({ role, busy, run, load }: Props) {
  // undefined는 아직 불러오지 못한 상태
  const [uploads, setUploads] = useState<Upload[]>();
  const admin = role === "ADMIN";

  function refresh() {
    run(async () => {
      setUploads(undefined); // 실패하면 옛 목록을 지금 결과처럼 남기지 않는다
      setUploads(await load());
    });
  }

  useEffect(() => {
    if (admin) refresh();
  }, [admin]);

  if (!admin) return null;
  return (
    <section className="panel stack">
      <div className="field">
        <h1>지난 업로드 결과</h1>
        <p>팀원이 올린 파일이 저장됐는지와 저장하지 못한 이유를 볼 수 있어요.</p>
      </div>
      {uploads === undefined && (
        <p>{busy ? "업로드 결과를 불러오고 있어요." : "업로드 결과를 불러오지 못했어요."}</p>
      )}
      {uploads?.length === 0 && <p>보여 줄 업로드 결과가 없어요.</p>}
      {uploads?.map((one) => (
        <section key={one.upload_id} className="field">
          <h2>
            {one.uploader} ·{" "}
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
      <button disabled={busy} onClick={refresh}>
        다시 불러오기
      </button>
    </section>
  );
}
