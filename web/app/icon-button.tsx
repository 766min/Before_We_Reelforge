import type { ComponentProps } from "react";

/** 글자 없이 아이콘만 보이는 버튼. 이름은 마우스를 올리거나 화면 낭독기로 알 수 있다. */
export function IconButton({
  label,
  icon,
  ...rest
}: { label: string; icon: string } & ComponentProps<"button">) {
  return (
    <button {...rest} className="icon" aria-label={label} title={label}>
      <svg viewBox="0 0 24 24" aria-hidden="true">
        <path d={icon} />
      </svg>
    </button>
  );
}
