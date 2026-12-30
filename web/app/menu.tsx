import { useRef } from "react";
import { IconButton } from "./icon-button";

/** 업무 메뉴. 평소에는 숨기고 버튼을 누르면 왼쪽에서 나온다. */
export function Menu<Tab extends string>({
  groups,
  names,
  hints,
  counts,
  note,
  active,
  busy,
  open,
  setOpen,
  go,
}: {
  groups: { label?: string; tabs: Tab[] }[];
  names: Record<Tab, string>;
  hints: Record<Tab, string>; // 이름 아래에 적는 짧은 설명
  counts: Partial<Record<Tab, number>>; // 사람이 할 일의 수
  note?: string;
  active: Tab;
  busy: boolean;
  open: boolean;
  setOpen: (open: boolean) => void;
  go: (tab: Tab) => void;
}) {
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
        label={open ? "닫기" : "메뉴"}
        icon={open ? "M6 6l12 12M18 6 6 18" : "M4 7h16M4 12h16M4 17h16"}
        aria-expanded={open}
        onClick={() => setOpen(!open)}
      >
        {open ? "닫기" : "메뉴"}
      </IconButton>
      <div className="scrim" data-open={open} onClick={close} />
      <nav data-open={open} aria-label="업무">
        {note && <p>{note}</p>}
        {groups.map(({ label, tabs }) => (
          <div key={tabs[0]}>
            {label && <strong>{label}</strong>}
            {tabs.map((tab) => (
              <button
                key={tab}
                aria-label={counts[tab] ? `${names[tab]}, 할 일 ${counts[tab]}개` : names[tab]}
                aria-description={hints[tab]}
                aria-pressed={active === tab}
                onClick={() => {
                  close();
                  go(tab);
                }}
              >
                <span>{names[tab]}</span>
                {!!counts[tab] && <b>{counts[tab]}</b>}
                <small>{hints[tab]}</small>
              </button>
            ))}
          </div>
        ))}
      </nav>
    </div>
  );
}
