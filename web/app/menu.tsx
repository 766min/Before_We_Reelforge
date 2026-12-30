import { useRef, useState } from "react";
import { IconButton } from "./icon-button";

/** 업무 메뉴. 평소에는 숨기고 버튼을 누르면 왼쪽에서 나온다. */
export function Menu<Tab extends string>({
  groups,
  names,
  active,
  busy,
  go,
}: {
  groups: { label?: string; tabs: Tab[] }[];
  names: Record<Tab, string>;
  active: Tab;
  busy: boolean;
  go: (tab: Tab) => void;
}) {
  const [open, setOpen] = useState(false);
  const button = useRef<HTMLButtonElement>(null);

  /** 숨기고 초점을 메뉴 버튼으로 돌려준다. */
  function close() {
    setOpen(false);
    button.current!.focus();
  }

  return (
    <div
      className="menu"
      inert={busy}
      // 메뉴가 나와 있으면 Esc는 메뉴만 닫고 업무 화면은 닫지 않는다
      onKeyDown={(event) => {
        if (!open || event.key !== "Escape") return;
        event.stopPropagation();
        close();
      }}
      // 탭 키로 메뉴를 벗어나면 숨긴다
      onBlur={({ currentTarget, relatedTarget }) => {
        if (relatedTarget && !currentTarget.contains(relatedTarget)) setOpen(false);
      }}
    >
      <IconButton
        ref={button}
        label="메뉴"
        icon="M4 7h16M4 12h16M4 17h16"
        aria-expanded={open}
        onClick={() => setOpen(!open)}
      />
      <div className="scrim" data-open={open} onClick={close} />
      <nav data-open={open} aria-label="업무">
        {groups.map(({ label, tabs }) => (
          <div key={tabs[0]}>
            {label && <strong>{label}</strong>}
            {tabs.map((tab) => (
              <button
                key={tab}
                aria-pressed={active === tab}
                onClick={() => {
                  close();
                  go(tab);
                }}
              >
                {names[tab]}
              </button>
            ))}
          </div>
        ))}
      </nav>
    </div>
  );
}
