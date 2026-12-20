import { Component, type ErrorInfo, type ReactNode } from "react";

interface RootErrorBoundaryProps {
  children: ReactNode;
}

interface RootErrorBoundaryState {
  error: Error | null;
}

/**
 * Minimal top-level error boundary so an unexpected render error shows a
 * readable recovery screen instead of a blank white page.
 */
export class RootErrorBoundary extends Component<RootErrorBoundaryProps, RootErrorBoundaryState> {
  state: RootErrorBoundaryState = { error: null };

  static getDerivedStateFromError(error: Error): RootErrorBoundaryState {
    return { error };
  }

  componentDidCatch(error: Error, info: ErrorInfo): void {
    console.error("Nerelan root render error:", error, info.componentStack);
  }

  render(): ReactNode {
    const { error } = this.state;
    if (!error) return this.props.children;

    return (
      <div
        role="alert"
        data-testid="root-error-fallback"
        style={{
          minHeight: "100vh",
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          padding: "24px",
          fontFamily: "system-ui, -apple-system, sans-serif",
          background: "var(--ra-workspace, #f7f6f2)",
          color: "var(--ra-text, #1f1e1a)",
        }}
      >
        <div
          style={{
            maxWidth: "480px",
            width: "100%",
            border: "1px solid var(--ra-border, #d8d5cc)",
            borderRadius: "12px",
            padding: "20px",
            background: "var(--ra-base, #ffffff)",
          }}
        >
          <h1 style={{ margin: "0 0 8px", fontSize: "18px", fontWeight: 600 }}>
            页面加载遇到问题
          </h1>
          <p style={{ margin: "0 0 12px", fontSize: "14px", color: "var(--ra-text-secondary, #5a574f)" }}>
            控制台渲染时发生未预期的错误，已阻止整页白屏。请刷新重试；如果持续出现，请检查控制台日志或通过 Nerelan 启动器重新打开。
          </p>
          {error.message ? (
            <pre
              style={{
                margin: "0 0 16px",
                padding: "10px",
                borderRadius: "8px",
                fontSize: "12px",
                whiteSpace: "pre-wrap",
                wordBreak: "break-word",
                background: "var(--ra-tertiary, #f0eee7)",
              }}
            >
              {error.message}
            </pre>
          ) : null}
          <button
            type="button"
            onClick={() => window.location.reload()}
            style={{
              padding: "8px 14px",
              borderRadius: "8px",
              border: "1px solid var(--ra-border, #d8d5cc)",
              background: "var(--ra-accent, #b45309)",
              color: "#ffffff",
              fontSize: "14px",
              cursor: "pointer",
            }}
          >
            刷新页面
          </button>
        </div>
      </div>
    );
  }
}
