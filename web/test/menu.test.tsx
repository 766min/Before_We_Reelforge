// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { Menu } from "../app/menu";

afterEach(cleanup);

const names = { one: "하나", two: "둘", three: "셋" };

function show() {
  const open = vi.fn();
  const groups = [
    { label: "하나", tabs: ["one" as const] },
    { label: "묶음", tabs: ["two" as const, "three" as const] },
  ];
  render(<Menu groups={groups} names={names} active="one" open={open} />);
  const group = screen.getByText("묶음").closest("details")!;
  group.open = true;
  return { open, group };
}

test("펼친 메뉴에서 Esc를 누르면 메뉴만 접고 업무 화면을 닫는 곳까지 알리지 않는다", () => {
  const { group } = show();
  const closeWork = vi.fn();
  addEventListener("keydown", closeWork);
  fireEvent.keyDown(screen.getByText("둘"), { key: "Escape" });
  expect(group.open).toBe(false);
  expect(closeWork).not.toHaveBeenCalled();
  fireEvent.keyDown(screen.getByText("묶음"), { key: "Escape" });
  expect(closeWork).toHaveBeenCalledOnce();
  removeEventListener("keydown", closeWork);
});

test("화면을 고르거나 메뉴 밖을 누르면 접는다", () => {
  const { open, group } = show();
  fireEvent.click(screen.getByText("셋"));
  expect(open).toHaveBeenCalledWith("three");
  expect(group.open).toBe(false);
  group.open = true;
  fireEvent.pointerDown(document.body);
  expect(group.open).toBe(false);
});
