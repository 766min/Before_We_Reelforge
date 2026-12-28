export type Role = "USER" | "ADMIN";
export type Me = {
  user_id: string;
  email: string;
  role: Role | null;
  verify_code: string | null;
  name: string | null;
};
export type Account = { user_id: string; email: string; role: Role | null; verified: boolean };
export type Notice = { text: string; error?: boolean };
/** 버튼을 누른 일 하나를 처리한다. 끝나면 돌려준 안내를 보여 준다. */
export type Run = (work: () => Promise<Notice | void>) => void;

export const ROLES = { USER: "팀원", ADMIN: "팀장" };

export class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string,
    readonly code?: string, // 서버가 정한 오류 코드 (exception_handlers.py)
  ) {
    super(message);
  }
}

export async function api<T = null>(method: string, path: string, body?: object): Promise<T> {
  const form = body instanceof FormData; // 파일을 보낼 때. 형식은 브라우저가 적는다
  let response: Response;
  try {
    response = await fetch(path, {
      method,
      headers: body && !form ? { "Content-Type": "application/json" } : undefined,
      body: form ? body : body && JSON.stringify(body),
      cache: "no-store",
    });
  } catch {
    throw new ApiError(0, "서버에 연결하지 못했어요. 잠시 뒤 다시 시도해 주세요.");
  }
  if (response.ok) return (response.status === 204 ? null : await response.json()) as T;
  const answer = await response.json().catch(() => ({}));
  throw new ApiError(
    response.status,
    answer.detail || answer.message || "처리하지 못했어요. 잠시 뒤 다시 시도해 주세요.",
    answer.code,
  );
}
