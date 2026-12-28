import type { Metadata } from "next";
import type { ReactNode } from "react";
import "./globals.css";

export const metadata: Metadata = {
  title: "Reelforge · 영상 작업실",
  icons: "data:,",
};

export default function Layout({ children }: { children: ReactNode }) {
  return (
    <html lang="ko">
      <body>
        <Waves />
        {children}
      </body>
    </html>
  );
}

/** 배경 물결. 여기서 정한 색(glass, reel)은 로고와 로그인 그림에서도 쓴다. */
function Waves() {
  return (
    <svg className="waves" aria-hidden="true" viewBox="0 0 1440 620" fill="none">
      <defs>
        <linearGradient id="tide" x1="0" y1="0" x2=".3" y2="1">
          <stop stopColor="#abd6ff" stopOpacity=".6" />
          <stop offset=".55" stopColor="#c9dfff" stopOpacity=".22" />
          <stop offset="1" stopColor="#fff" stopOpacity=".6" />
        </linearGradient>
        <linearGradient id="glass" x2=".8" y2="1">
          <stop stopColor="#fff" stopOpacity=".95" />
          <stop offset=".6" stopColor="#d7f5ff" stopOpacity=".38" />
          <stop offset="1" stopColor="#fff" stopOpacity=".8" />
        </linearGradient>
        <linearGradient id="reel" x1=".1" y1="0" x2=".8" y2="1">
          <stop stopColor="#81dbff" />
          <stop offset=".5" stopColor="#3182ff" />
          <stop offset="1" stopColor="#1345db" />
        </linearGradient>
      </defs>
      <path
        d="M-10 50C315 120 315 670 850 430S1300 85 1460 94V640H-10Z"
        fill="url(#tide)"
        stroke="white"
        strokeOpacity=".8"
      />
      <path
        d="M-10 390C390 80 530 980 1460 200V640H-10Z"
        fill="url(#tide)"
        stroke="white"
        strokeOpacity=".65"
      />
      <path d="M-10 245C420 830 940 180 1460 460V640H-10Z" fill="url(#glass)" opacity=".42" />
    </svg>
  );
}
