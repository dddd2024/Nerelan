import type { ReactElement, ReactNode } from "react";
import { MemoryRouter } from "react-router";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, type RenderOptions } from "@testing-library/react";

export function makeQueryClient() {
  return new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: 0, staleTime: Infinity },
    },
  });
}

interface WrapperOptions {
  initialEntries?: string[];
}

export function renderWithProviders(
  ui: ReactElement,
  { initialEntries = ["/"] }: WrapperOptions = {},
  options?: RenderOptions,
) {
  const queryClient = makeQueryClient();
  function Wrapper({ children }: { children: ReactNode }) {
    return (
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={initialEntries}>{children}</MemoryRouter>
      </QueryClientProvider>
    );
  }
  return render(ui, { wrapper: Wrapper, ...options });
}

/**
 * Switch the new-work composer into its advanced mode, where the Owner
 * pins one executor and one binding.
 *
 * The composer routes automatically by default, and the automatic path has
 * no executor picker, so any test about a pinned executor has to opt in
 * explicitly.
 */
export function selectManualRouting() {
  fireEvent.click(screen.getByTestId("routing-option-manual"));
}
