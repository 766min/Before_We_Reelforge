import type { ComponentProps } from "react";

/** 아이콘 버튼. 이름은 마우스를 올리거나 화면 낭독기로 알 수 있고, children은 옆에 보이는 글자다. */
export function IconButton({
  label,
  icon,
  children,
  ...rest
}: { label: string; icon: string } & ComponentProps<"button">) {
  return (
    <button {...rest} className="icon" aria-label={label} title={label}>
      <svg viewBox="0 0 24 24" aria-hidden="true">
        <path d={icon} />
      </svg>
      {children}
    </button>
  );
}
