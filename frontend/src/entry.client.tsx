import "./index.css";
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { BrowserRouter, Routes, Route } from "react-router";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { AppShell } from "@/components/app-shell";
import { HomePage } from "@/routes/home";
import { TasksPage } from "@/routes/tasks";
import { TaskDetailPage } from "@/routes/task-detail";
import { ApprovalsPage } from "@/routes/approvals";
import { SettingsPage } from "@/routes/settings";
import { SettingsHubPage, SettingsUsagePage, SettingsAgentsPage, SettingsAppearancePage } from "@/routes/settings-sections";
import { InboxPage } from "@/routes/inbox";
import { RoadmapPage } from "@/routes/roadmap";
import { RunsPage } from "@/routes/runs";
import { GoalsPage } from "@/routes/goals";
import { AccountsPage } from "@/routes/accounts";
import { NotFoundPage } from "@/routes/not-found";
import { RootErrorBoundary } from "@/components/root-error-boundary";
import { RouteDocumentTitle } from "@/lib/route-title";
import { initializeAppearance } from "@/lib/theme";

initializeAppearance();

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      retry: false,
      refetchOnWindowFocus: false,
      staleTime: Infinity,
    },
  },
});

const rootEl = document.getElementById("root");
if (!rootEl) {
  throw new Error("Root element #root not found");
}

createRoot(rootEl).render(
  <StrictMode>
    <RootErrorBoundary>
      <QueryClientProvider client={queryClient}>
        <BrowserRouter>
          <RouteDocumentTitle />
          <AppShell>
            <Routes>
              <Route path="/" element={<HomePage />} />
              <Route path="/tasks" element={<TasksPage />} />
              <Route path="/tasks/:taskId" element={<TaskDetailPage />} />
              <Route path="/approvals" element={<ApprovalsPage />} />
              <Route path="/settings" element={<SettingsHubPage />} />
              <Route path="/settings/resources" element={<SettingsPage key="resources" section="resources" />} />
              <Route path="/settings/models" element={<SettingsPage key="models" section="models" />} />
              <Route path="/settings/usage" element={<SettingsUsagePage />} />
              <Route path="/settings/agents" element={<SettingsAgentsPage />} />
              <Route path="/settings/appearance" element={<SettingsAppearancePage />} />
              <Route path="/settings/advanced" element={<SettingsPage key="advanced" section="advanced" />} />
              <Route path="/inbox" element={<InboxPage />} />
              <Route path="/roadmap" element={<RoadmapPage />} />
              <Route path="/runs" element={<RunsPage />} />
              <Route path="/goals" element={<GoalsPage />} />
              <Route path="/accounts" element={<AccountsPage />} />
              <Route path="*" element={<NotFoundPage />} />
            </Routes>
          </AppShell>
        </BrowserRouter>
      </QueryClientProvider>
    </RootErrorBoundary>
  </StrictMode>,
);
