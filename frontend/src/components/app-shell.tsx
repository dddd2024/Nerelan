import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { matchPath, NavLink, useLocation, useNavigate, useNavigationType } from "react-router";
import { Menu, Plus, X } from "lucide-react";
import { Sidebar } from "@/components/sidebar";
import { ConversationPanel } from "@/components/conversation-panel";
import { cn } from "@/lib/cn";
import { isPrimaryShortcut } from "@/lib/shortcuts";

const DRAWER_ID = "mobile-nav-drawer";
const DRAWER_LABEL = "导航";
const TASK_LIST_HISTORY_LIMIT = 40;
const TASK_LIST_RESTORE_WAIT_MS = 4_000;

type TaskListFocus = { kind: "task-card" | "saved-version"; key: string };
type TaskListView = { scrollTop: number; historyOpen: boolean; queueOpen: boolean; focusedLink?: TaskListFocus };

const SIDEBAR_ITEMS: { to: string; label: string }[] = [
  { to: "/", label: "首页" },
  { to: "/goals", label: "目标" },
  { to: "/approvals", label: "审批" },
  { to: "/runs", label: "运行记录" },
  { to: "/tasks", label: "任务" },
  { to: "/accounts", label: "账户" },
  { to: "/settings", label: "设置" },
];

function getNavLabel(to: string): string {
  const item = SIDEBAR_ITEMS.find((candidate) => candidate.to === to);
  return item?.label ?? to;
}

/**
 * OpenHands 1.8.0 root-layout adaptation with an accessible mobile drawer.
 *
 * The desktop surface is a flat two-part frame, as in common agent workbenches:
 * a sidebar and an edge-to-edge workspace separated by one hairline. It does
 * not introduce a third application rail or a second navigation state source.
 */
export function AppShell({ children }: { children: ReactNode }) {
  const location = useLocation();
  const navigate = useNavigate();
  const previousPathnameRef = useRef(location.pathname);
  const navigationType = useNavigationType();
  const taskListActive = matchPath("/tasks", location.pathname) !== null;
  const workspaceOutletRef = useRef<HTMLDivElement>(null);
  const taskListViews = useRef(new Map<string, TaskListView>());

  const [conversationPanelOpen, setConversationPanelOpen] = useState(false);
  const [mobileNavOpen, setMobileNavOpen] = useState(false);

  const triggerRef = useRef<HTMLButtonElement>(null);
  const closeButtonRef = useRef<HTMLButtonElement>(null);
  const drawerRef = useRef<HTMLDivElement>(null);
  const scrollRef = useRef<string | null>(null);

  useLayoutEffect(() => {
    const outlet = workspaceOutletRef.current;
    if (!taskListActive || !outlet) return;

    // The workspace, not the window, scrolls. A location key belongs to one
    // history entry; opening the same filter again must not inherit its offset.
    const entry = location.key;
    const views = taskListViews.current;
    const saved = navigationType === "POP" ? views.get(entry) : undefined;
    const history = () => outlet.querySelector<HTMLDetailsElement>('details[data-testid="project-task-history"]');
    const queue = () => outlet.querySelector<HTMLDetailsElement>('details[data-testid="section-queued"]');
    let cancelWait: (() => void) | undefined;
    const stopWaiting = () => {
      const cancel = cancelWait;
      cancelWait = undefined;
      cancel?.();
    };
    const cardSelector = 'a[href][data-testid^="task-card-"]';
    const versionSelector = '[data-testid="project-versions"] a[href][data-task-list-saved-version-focus]';
    const focusedLink = (): TaskListFocus | undefined => {
      const card = outlet.querySelector<HTMLAnchorElement>(`${cardSelector}:focus`);
      if (card?.dataset.testid) return { kind: "task-card", key: card.dataset.testid };
      const version = outlet.querySelector<HTMLAnchorElement>(`${versionSelector}:focus`);
      const key = version?.dataset.taskListSavedVersionFocus;
      return key ? { kind: "saved-version", key } : undefined;
    };
    const remember = () => {
      if (cancelWait) return; // Do not replace the snapshot with a transient clamp.
      views.set(entry, {
        focusedLink: focusedLink(),
        scrollTop: outlet.scrollTop,
        historyOpen: history()?.open ?? false,
        queueOpen: queue()?.open ?? false,
      });
    };
    const restoreDisclosures = (view?: TaskListView) => {
      const historyDisclosure = history();
      const queueDisclosure = queue();
      const historyOpen = view?.historyOpen ?? false;
      const queueOpen = view?.queueOpen ?? false;
      if (historyDisclosure && historyDisclosure.open !== historyOpen) historyDisclosure.open = historyOpen;
      if (queueDisclosure && queueDisclosure.open !== queueOpen) queueDisclosure.open = queueOpen;
    };
    let tabIntentPending = false;
    const restore = (view: TaskListView) => {
      if (tabIntentPending) return false;
      restoreDisclosures(view);
      // A hidden task inbox does not determine the saved-versions layout.
      const incomplete = Array.from(outlet.querySelectorAll("[data-task-list-layout-incomplete]"))
        .some((node) => !node.closest("details:not([open])"));
      if (incomplete) return false;
      // A completed list can be shorter or no longer have a saved disclosure.
      // Settle at the nearest usable offset instead of waiting for lost rows.
      stopWaiting();
      const maxScrollTop = Math.max(0, outlet.scrollHeight - outlet.clientHeight);
      outlet.scrollTop = Math.min(view.scrollTop, maxScrollTop);
      const focused = view.focusedLink;
      if (focused) {
        // Match one exact semantic link, never a same-href fallback or a
        // substitute version. Ambiguous or removed targets remain unfocused.
        const isCard = focused.kind === "task-card";
        const matches = Array.from(outlet.querySelectorAll<HTMLAnchorElement>(isCard ? cardSelector : versionSelector))
          .filter((link) => (isCard ? link.dataset.testid : link.dataset.taskListSavedVersionFocus) === focused.key);
        const link = matches.length === 1 ? matches[0] : undefined;
        if (link && link.tabIndex >= 0 && !link.closest('details:not([open]), [hidden], [inert], [aria-hidden="true"], [aria-disabled="true"]')
            && link.getClientRects().length > 0 && getComputedStyle(link).visibility === "visible") {
          link.focus({ preventScroll: true });
        }
      }
      remember();
      return true;
    };
    const readRetry = () => {
      const retry = outlet.querySelector<HTMLButtonElement>(
        '[data-testid="task-inbox"][data-task-list-layout-incomplete] [data-testid="error-state"] button',
      );
      return retry && !retry.disabled && !retry.closest("details:not([open]), [hidden]") ? retry : null;
    };
    const onIntent = (event?: Event) => {
      // Retrying the missing list completes the pending layout. Wheel input
      // still cancels restoration even when the pointer is over Retry.
      if (cancelWait && event && event.type !== "wheel" && event.target instanceof Node
          && readRetry()?.contains(event.target)) return;
      stopWaiting();
      remember();
    };
    const onScrollKey = (event: KeyboardEvent) => {
      if (!cancelWait) return;
      const target = event.target;
      const inWorkspace = target === document.body || (target instanceof Node && outlet.contains(target));
      const retry = readRetry();
      if (event.key === "Tab") {
        // Let keyboard users reach Retry without saving a clamped offset, but
        // never restore over a Tab that moves elsewhere (including the sidebar).
        if (inWorkspace && retry && target !== retry) {
          tabIntentPending = true;
          return;
        }
        onIntent();
      } else if (inWorkspace) {
        if (retry && event.key === " " && target === retry) return;
        if (["ArrowUp", "ArrowDown", "PageUp", "PageDown", "Home", "End", " "].includes(event.key)) onIntent();
      }
    };
    const onPendingFocus = (event: FocusEvent) => {
      if (!cancelWait) return;
      const target = event.target;
      // A sibling surface (for example, the command palette) may focus
      // itself without a pointer or Tab. Do not steal that focus on completion.
      // BODY is the normal neutral focus after navigation, not a new target.
      if (target instanceof Node && target !== document.body && !outlet.contains(target)) {
        onIntent();
        return;
      }
      if (!tabIntentPending) return;
      tabIntentPending = false;
      if (target !== readRetry()) onIntent();
    };
    const rememberDisclosure = (event: Event) => {
      if (event.target === history() || event.target === queue()) remember();
    };

    views.delete(entry);
    if (!saved) {
      restoreDisclosures();
      outlet.scrollTop = 0;
      remember();
    } else {
      views.set(entry, saved);
      if (!restore(saved)) {
        const observer = new MutationObserver(() => { if (cancelWait) restore(saved); });
        observer.observe(outlet, { childList: true, subtree: true });
        const timeout = window.setTimeout(onIntent, TASK_LIST_RESTORE_WAIT_MS);
        cancelWait = () => {
          observer.disconnect();
          window.clearTimeout(timeout);
          outlet.removeEventListener("wheel", onIntent, true);
          document.removeEventListener("pointerdown", onIntent, true);
          document.removeEventListener("touchstart", onIntent, true);
          window.removeEventListener("keydown", onScrollKey, true);
          document.removeEventListener("focusin", onPendingFocus, true);
        };
        // Scroll events alone can be generated by layout or by this effect.
        outlet.addEventListener("wheel", onIntent, { capture: true, passive: true });
        document.addEventListener("pointerdown", onIntent, true);
        document.addEventListener("touchstart", onIntent, { capture: true, passive: true });
        window.addEventListener("keydown", onScrollKey, true);
        document.addEventListener("focusin", onPendingFocus, true);
      }
    }
    if (views.size > TASK_LIST_HISTORY_LIMIT) {
      const oldest = views.keys().next().value;
      if (oldest !== undefined) views.delete(oldest);
    }
    // Remember while the list is visible, before a shorter detail view can
    // clamp the shared outlet's scrollTop during route teardown. Native
    // disclosure toggles do not bubble, so listen in the capture phase.
    document.addEventListener("focusin", remember);
    outlet.addEventListener("scroll", remember, { passive: true });
    outlet.addEventListener("toggle", rememberDisclosure, true);
    outlet.addEventListener("click", onIntent, true);
    return () => {
      stopWaiting();
      document.removeEventListener("focusin", remember);
      outlet.removeEventListener("scroll", remember);
      outlet.removeEventListener("toggle", rememberDisclosure, true);
      outlet.removeEventListener("click", onIntent, true);
    };
  }, [location.key, navigationType, taskListActive]);

  // Every piece of work starts as a goal: "新建" opens the home composer, focused.
  const startNewGoal = useCallback(() => {
    navigate("/", { state: { newGoal: Date.now() } });
  }, [navigate]);

  const handleConversationPanelOpen = useCallback(() => {
    setConversationPanelOpen(true);
  }, []);

  const handleConversationPanelClose = useCallback(() => {
    setConversationPanelOpen(false);
  }, []);

  const restoreScroll = useCallback(() => {
    if (scrollRef.current !== null) {
      document.body.style.overflow = scrollRef.current;
      scrollRef.current = null;
    }
  }, []);

  const closeDrawer = useCallback(
    (restoreFocus = true) => {
      setMobileNavOpen(false);
      restoreScroll();
      if (restoreFocus) {
        queueMicrotask(() => triggerRef.current?.focus());
      }
    },
    [restoreScroll],
  );

  const openDrawer = useCallback(() => {
    setConversationPanelOpen(false);
    setMobileNavOpen(true);
  }, []);

  useEffect(() => {
    const togglePalette = (event: KeyboardEvent) => {
      if (isPrimaryShortcut(event, "k")) {
        event.preventDefault();
        setConversationPanelOpen((open) => !open);
      }
    };
    window.addEventListener("keydown", togglePalette);
    return () => window.removeEventListener("keydown", togglePalette);
  }, []);

  useEffect(() => {
    if (!mobileNavOpen) return;

    const handleEscape = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        closeDrawer();
      }
    };

    window.addEventListener("keydown", handleEscape);
    return () => window.removeEventListener("keydown", handleEscape);
  }, [closeDrawer, mobileNavOpen]);

  useEffect(() => {
    const pathnameChanged = previousPathnameRef.current !== location.pathname;
    previousPathnameRef.current = location.pathname;

    if (pathnameChanged && mobileNavOpen) {
      closeDrawer();
    }
  }, [closeDrawer, location.pathname, mobileNavOpen]);

  useEffect(() => {
    if (!mobileNavOpen) return;

    if (scrollRef.current === null) {
      scrollRef.current = document.body.style.overflow;
    }
    document.body.style.overflow = "hidden";

    const drawer = drawerRef.current;
    if (!drawer) {
      return () => restoreScroll();
    }

    const getFocusableElements = () =>
      Array.from(
        drawer.querySelectorAll<HTMLElement>(
          'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
        ),
      );

    const focusable = getFocusableElements();
    (closeButtonRef.current ?? focusable[0])?.focus();

    const trapFocus = (event: KeyboardEvent) => {
      if (event.key !== "Tab") return;

      const currentFocusable = getFocusableElements();
      if (currentFocusable.length === 0) {
        event.preventDefault();
        drawer.focus();
        return;
      }

      const first = currentFocusable[0];
      const last = currentFocusable[currentFocusable.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    };

    drawer.addEventListener("keydown", trapFocus);
    return () => {
      drawer.removeEventListener("keydown", trapFocus);
      restoreScroll();
    };
  }, [mobileNavOpen, restoreScroll]);

  return (
    <div
      data-testid="app-shell"
      className={cn(
        "h-screen flex flex-col md:flex-row bg-ra-base text-ra-text overflow-hidden",
      )}
    >
      <Sidebar
        onNewTask={startNewGoal}
        onOpenConversationPanel={handleConversationPanelOpen}
        onConversationPanelClose={handleConversationPanelClose}
        conversationPanelOpen={conversationPanelOpen}
      />

      <div
        data-testid="mobile-menu-bar"
        data-agent-canvas-source="v1.6.1"
        className="md:hidden flex flex-row items-center gap-2 px-4 h-[54px] shrink-0 bg-ra-base border-b border-ra-border/70"
        inert={mobileNavOpen ? true : undefined}
        aria-hidden={mobileNavOpen ? "true" : undefined}
      >
        <button
          type="button"
          aria-label="打开菜单"
          aria-expanded={mobileNavOpen}
          aria-controls={DRAWER_ID}
          data-testid="mobile-menu-button"
          onClick={openDrawer}
          ref={triggerRef}
          className="flex items-center gap-2 text-ra-text-secondary hover:text-ra-text focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent"
        >
          <Menu className="h-5 w-5" aria-hidden="true" />
          <span className="font-semibold tracking-[-0.015em] text-ra-text">Nerelan</span>
        </button>
      </div>

      <div
        className="fixed inset-0 z-40 md:hidden bg-black/50"
        aria-hidden="true"
        data-testid="mobile-drawer-backdrop"
        onClick={() => closeDrawer()}
        style={{ display: mobileNavOpen ? "" : "none" }}
      />

      <div
        ref={drawerRef}
        role="dialog"
        id={DRAWER_ID}
        aria-label={DRAWER_LABEL}
        aria-modal="true"
        aria-hidden={!mobileNavOpen}
        tabIndex={-1}
        data-testid="mobile-drawer"
        className="fixed top-0 bottom-0 left-0 z-50 w-[min(300px,85vw)] md:hidden bg-ra-base flex flex-col border-r border-ra-border shadow-[var(--ra-shadow-3)]"
        style={{ display: mobileNavOpen ? "" : "none" }}
      >
        <div className="flex items-center justify-between p-4 border-b border-ra-border/70">
          <span className="text-sm font-semibold tracking-[-0.015em] text-ra-text">Nerelan</span>
          <button
            type="button"
            aria-label="关闭菜单"
            data-testid="mobile-drawer-close"
            onClick={() => closeDrawer()}
            ref={closeButtonRef}
            className="text-ra-text-tertiary hover:text-ra-text focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent"
          >
            <X className="h-5 w-5" aria-hidden="true" />
          </button>
        </div>

        <nav aria-label="主导航" className="flex flex-col gap-1 p-2">
          {SIDEBAR_ITEMS.map((item) => (
            <NavLink
              key={item.to}
              to={item.to}
              data-testid={`mobile-nav-${getNavLabel(item.to)}`}
              onClick={() => closeDrawer()}
              className={({ isActive }) =>
                cn(
                  "flex items-center gap-3 px-3 py-2 rounded-md text-sm",
                  "focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent",
                  isActive
                    ? "bg-ra-tertiary text-ra-text"
                    : "text-ra-text-secondary hover:text-ra-text hover:bg-ra-tertiary",
                )
              }
            >
              {item.label}
            </NavLink>
          ))}
        </nav>

        <div className="mt-auto flex flex-col gap-2 p-4 border-t border-ra-border/70">
          <button
            type="button"
            data-testid="mobile-new-goal-button"
            onClick={() => {
              closeDrawer();
              startNewGoal();
            }}
            className="flex items-center justify-center gap-2 px-3 py-2 rounded-md bg-ra-accent text-ra-base text-sm focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent focus-visible:ring-offset-2 focus-visible:ring-offset-ra-base"
          >
            <Plus className="h-4 w-4" aria-hidden="true" />
            新建目标
          </button>
          <button
            type="button"
            data-testid="mobile-task-list-toggle"
            onClick={() => {
              closeDrawer();
              setConversationPanelOpen(true);
            }}
            className="flex items-center justify-center gap-2 px-3 py-2 rounded-md text-ra-text-secondary hover:text-ra-text hover:bg-ra-tertiary text-sm focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent"
          >
            搜索
          </button>
        </div>
      </div>

      <div
        data-testid="app-shell-workspace"
        data-agent-canvas-source="v1.6.1"
        className={cn(
          "flex flex-col w-full min-w-0 min-h-0 flex-1 h-full bg-ra-workspace",
          "md:overflow-hidden",
        )}
        inert={mobileNavOpen ? true : undefined}
        aria-hidden={mobileNavOpen ? "true" : undefined}
      >
        <div
          ref={workspaceOutletRef}
          data-testid="workspace-outlet"
          className="flex-1 relative overflow-auto custom-scrollbar"
        >
          {children}
        </div>
      </div>

      <ConversationPanel
        open={conversationPanelOpen}
        onClose={handleConversationPanelClose}
        onNewTask={startNewGoal}
      />
    </div>
  );
}
