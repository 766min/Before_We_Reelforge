import { type KeyboardEvent, useEffect, useRef } from "react";

export type MenuGroup<Tab extends string> = { label: string; tabs: Tab[] };

/** 업무 메뉴. 화면이 하나뿐인 묶음은 바로 열고, 나머지는 눌러서 펼친다. */
export function Menu<Tab extends string>({
  groups,
  names,
  active,
  open,
}: {
  groups: MenuGroup<Tab>[];
  names: Record<Tab, string>;
  active: Tab;
  open: (tab: Tab) => void;
}) {
  const nav = useRef<HTMLElement>(null);
  const opened = () => nav.current?.querySelector<HTMLDetailsElement>("details[open]");

  // 메뉴 밖을 누르거나 초점이 나가면 접는다
  useEffect(() => {
    const leave = (event: Event) => {
      const group = opened();
      if (group && !group.contains(event.target as Node)) group.open = false;
    };
    document.addEventListener("pointerdown", leave);
    document.addEventListener("focusin", leave);
    return () => {
      document.removeEventListener("pointerdown", leave);
      document.removeEventListener("focusin", leave);
    };
  }, []);

  /** 접고 초점을 펼쳤던 자리로 돌려준다. */
  function fold() {
    const group = opened();
    if (!group) return false;
    group.open = false;
    group.querySelector("summary")!.focus();
    return true;
  }

  // 펼친 메뉴가 있으면 Esc는 메뉴만 접고 업무 화면은 닫지 않는다
  function escape(event: KeyboardEvent) {
    if (event.key === "Escape" && fold()) event.stopPropagation();
  }

  const item = (tab: Tab) => (
    <button
      key={tab}
      aria-pressed={active === tab}
      onClick={() => {
        fold();
        open(tab);
      }}
    >
      {names[tab]}
    </button>
  );
  return (
    <nav className="menu" aria-label="업무" ref={nav} onKeyDown={escape}>
      {groups.map(({ label, tabs }) =>
        tabs.length === 1 ? (
          item(tabs[0])
        ) : (
          <details key={label} name="menu">
            <summary className={tabs.includes(active) ? "now" : undefined}>{label}</summary>
            <div>{tabs.map(item)}</div>
          </details>
        ),
      )}
    </nav>
  );
}
