import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { RootErrorBoundary } from "@/components/root-error-boundary";

function Boom(): never {
  throw new Error("boom from child");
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

  it("shows a readable fallback with reload button when a child throws", () => {
    const spy = vi.spyOn(console, "error").mockImplementation(() => {});
    try {
      render(
        <RootErrorBoundary>
          <Boom />
        </RootErrorBoundary>,
      );
      expect(screen.getByTestId("root-error-fallback")).toBeInTheDocument();
      expect(screen.getByText("页面加载遇到问题")).toBeInTheDocument();
      expect(screen.getByText("boom from child")).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "刷新页面" })).toBeInTheDocument();
    } finally {
      spy.mockRestore();
    }
  });
});
