import { beforeEach } from "vitest";

// 새로고침하면 보던 업무 화면이 다시 열린다 (page.tsx). 시험은 메인을 거치지 않고 여기서 시작한다
beforeEach(() => history.replaceState({ work: "members" }, "", "/"));
