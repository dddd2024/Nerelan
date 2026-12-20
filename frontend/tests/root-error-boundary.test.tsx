import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { RootErrorBoundary } from "@/components/root-error-boundary";

function Boom(): never {
  throw new Error("boom from child");
}

function ThrowEmpty(): never {
  throw "";
}

describe("RootErrorBoundary", () => {
  it("renders children when no error occurs", () => {
    render(
      <RootErrorBoundary>
        <div>normal content</div>
      </RootErrorBoundary>,
    );
    expect(screen.getByText("normal content")).toBeInTheDocument();
  });

  it("shows a readable fallback with theme-aware button contrast when a child throws", () => {
    const spy = vi.spyOn(console, "error").mockImplementation(() => {});
    try {
      render(
        <RootErrorBoundary>
          <Boom />
        </RootErrorBoundary>,
      );
      const fallback = screen.getByTestId("root-error-fallback");
      expect(fallback).toHaveAttribute("role", "alert");
      expect(screen.getByText("页面加载遇到问题")).toBeInTheDocument();
      expect(screen.getByText("boom from child")).toBeInTheDocument();
      const button = screen.getByRole("button", { name: "刷新页面" });
      expect(button).toHaveStyle({
        background: "var(--ra-accent, #b45309)",
        color: "var(--ra-base, #ffffff)",
      });
    } finally {
      spy.mockRestore();
    }
  });

  it("shows the fallback even for a falsy non-Error throw and omits empty message block", () => {
    const spy = vi.spyOn(console, "error").mockImplementation(() => {});
    try {
      render(
        <RootErrorBoundary>
          <ThrowEmpty />
        </RootErrorBoundary>,
      );
      const fallback = screen.getByTestId("root-error-fallback");
      expect(fallback).toBeInTheDocument();
      expect(fallback.querySelector("pre")).toBeNull();
    } finally {
      spy.mockRestore();
    }
  });
});
