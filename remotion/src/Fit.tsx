import { type ReactNode, useLayoutEffect, useRef, useState } from "react";
import { cancelRender } from "remotion";

// 이보다 줄이면 휴대폰에서 읽기 어렵다. 넘치면 잘린 영상을 만들지 않고 멈춘다
const MIN_SCALE = 0.65;

/** "-v" 같은 옵션이 "-" 뒤에서 두 줄로 갈라지지 않게 한다. */
export const keepOptions = (text: string) => text.replaceAll("-", "-\u2060");

/** 정해진 칸보다 내용이 크면 글자를 줄인다. 내용이 작으면 자리도 그만큼만 차지한다. */
export const Fit = ({
  width,
  height,
  children,
}: {
  width: number;
  height: number;
  children: ReactNode;
}) => {
  const ref = useRef<HTMLDivElement>(null);
  const [scale, setScale] = useState(1);
  const [used, setUsed] = useState(height);

  useLayoutEffect(() => {
    const box = ref.current;
    if (!box) return;
    // 줄이면 한 줄에 더 많이 들어가 높이가 달라져서, 맞을 때까지 조금씩 줄인다
    if (box.scrollHeight * scale <= height + 1 && box.scrollWidth * scale <= width + 1) {
      setUsed(box.scrollHeight * scale);
      return;
    }
    const next = Number((scale - 0.05).toFixed(2));
    if (next < MIN_SCALE) cancelRender(new Error("DOES_NOT_FIT"));
    setScale(next);
  }, [scale, width, height]);

  return (
    <div style={{ width, height: used, display: "flex", alignItems: "center" }}>
      <div
        ref={ref}
        style={{
          width: width / scale,
          flexShrink: 0,
          transform: `scale(${scale})`,
          transformOrigin: "left center",
        }}
      >
        {children}
      </div>
    </div>
  );
};
