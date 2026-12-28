import type { NextConfig } from "next";

// 화면을 파일로 뽑아 파이썬 서버(server.py)가 보여 준다. Node 서버는 켜지 않는다
const config: NextConfig = { output: "export" };

export default config;
