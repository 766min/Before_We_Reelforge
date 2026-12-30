import type { ReactNode } from "react";

/** 서비스 메인 화면의 제목과 같은 글씨. 획의 모서리를 글자 크기에 맞춰 둥글게 깎는다. halo는 글자 둘레의 얇은 바탕색이다. */
export const Round = ({ size, halo, children }: { size: number; halo?: string; children: ReactNode }) => (
  <>
    <svg width={0} height={0} style={{ position: "absolute" }}>
      <filter id={`round-${size}`} x="-3%" y="-20%" width="106%" height="140%" colorInterpolationFilters="sRGB">
        <feGaussianBlur stdDeviation={size * 0.0225} />
        <feColorMatrix values="1 0 0 0 0 0 1 0 0 0 0 0 1 0 0 0 0 0 12 -5.2" />
      </filter>
    </svg>
    <div style={{ fontSize: size, fontWeight: 680, letterSpacing: "-0.02em", textShadow: "none", filter: `url(#round-${size})${halo ? ` drop-shadow(0 0 3px ${halo})` : ""}` }}>{children}</div>
  </>
);
