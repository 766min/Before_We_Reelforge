import { registerRoot, staticFile } from "remotion";
import { Root } from "./Root";

// 이름표는 글을 그림으로 한 번만 그려 둔다. 글꼴을 다 받은 뒤에 시작해야 다른 글꼴로 굳지 않는다
const font = new FontFace("Pretendard", `url(${staticFile("font/PretendardVariable.woff2")})`, { weight: "45 920" });
void font.load().then(() => {
  document.fonts.add(font);
  registerRoot(Root);
});
