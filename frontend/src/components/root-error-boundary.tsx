import { Component, type ErrorInfo, type ReactNode } from "react";

interface RootErrorBoundaryProps {
  children: ReactNode;
}

interface RootErrorBoundaryState {
  hasError: boolean;
  error: unknown;
}

/**
 * Minimal top-level error boundary so an unexpected render error shows a
 * readable recovery screen instead of a blank white page.
 */
export class RootErrorBoundary extends Component<RootErrorBoundaryProps, RootErrorBoundaryState> {
  state: RootErrorBoundaryState = { hasError: false, error: null };

  static getDerivedStateFromError(error: unknown): RootErrorBoundaryState {
    return { hasError: true, error };
  }

  componentDidCatch(error: unknown, info: ErrorInfo): void {
    console.error("Nerelan root render error:", error, info.componentStack);
  }

  render(): ReactNode {
    if (!this.state.hasError) return this.props.children;
    const message = this.state.error instanceof Error
      ? this.state.error.message
      : typeof this.state.error === "string"
        ? this.state.error
        : "";

    return (
      <div
        role="alert"
        data-testid="root-error-fallback"
        className="flex min-h-screen items-center justify-center bg-ra-workspace p-6 text-ra-text"
      >
        <div className="w-full max-w-[480px] rounded-xl border border-ra-border bg-ra-base p-5">
          <h1 className="mb-2 text-lg font-semibold text-ra-text">
            页面加载遇到问题
          </h1>
          <p className="mb-3 text-sm text-ra-text-secondary">
            控制台渲染时发生未预期的错误，已阻止整页白屏。请刷新重试；如果持续出现，请检查控制台日志或通过 Nerelan 启动器重新打开。
          </p>
          {message ? (
            <pre className="mb-4 whitespace-pre-wrap break-words rounded-lg bg-ra-tertiary p-2.5 text-xs text-ra-text">
              {message}
            </pre>
          ) : null}
          <button
            type="button"
            onClick={() => window.location.reload()}
            className="cursor-pointer rounded-lg border border-ra-border bg-ra-accent px-3.5 py-2 text-sm text-ra-base hover:bg-ra-accent-hover focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent"
          >
            刷新页面
          </button>
        </div>
      </div>
    );
  }
}
