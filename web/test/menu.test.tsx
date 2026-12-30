// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { useState } from "react";
import { Menu } from "../app/menu";

const go = vi.fn();
const closeWork = vi.fn();
const button = () => screen.getByRole("button", { name: /^(메뉴|닫기)$/ });
const shown = () => button().getAttribute("aria-expanded") === "true";

function Shell() {
  const [open, setOpen] = useState(false);
  return (
    <Menu
      groups={[{ tabs: ["one" as const] }, { label: "묶음", tabs: ["two" as const] }]}
      names={{ one: "하나", two: "둘" }}
      hints={{ one: "", two: "" }}
      counts={{}}
      active="one"
      busy={false}
      open={open}
      setOpen={setOpen}
      go={go}
    />
  );
}

beforeEach(() => {
  addEventListener("keydown", closeWork);
  render(<Shell />);
  fireEvent.click(button());
});
afterEach(() => {
  removeEventListener("keydown", closeWork);
  vi.clearAllMocks();
  cleanup();
});

test("나온 메뉴에서 Esc를 누르면 메뉴만 숨기고 업무 화면은 닫지 않는다", () => {
  expect(shown()).toBe(true);
  fireEvent.keyDown(screen.getByText("둘"), { key: "Escape" });
  expect(shown()).toBe(false);
  expect(closeWork).not.toHaveBeenCalled();
  fireEvent.keyDown(button(), { key: "Escape" });
  expect(closeWork).toHaveBeenCalledOnce();
});

test("화면을 고르면 그 화면으로 가고 메뉴를 숨긴다", () => {
  fireEvent.click(screen.getByText("둘"));
  expect(go).toHaveBeenCalledWith("two");
  expect(shown()).toBe(false);
});
