import type { Binding, FreeStatus } from "@/schemas/model-access";

export interface ModelProviderOption {
  binding: Binding;
  provider: string;
  freeStatus: FreeStatus;
}

export interface ModelBindingGroup {
  key: string;
  label: string;
  hasConfirmedFree: boolean;
  providers: ModelProviderOption[];
}

const FREE_STATUS_RANK: Record<FreeStatus, number> = {
  free: 0,
  unconfirmed_free: 1,
  unknown: 2,
  paid: 3,
};

const FREE_STATUS_LABEL: Record<FreeStatus, string> = {
  free: "免费",
  unconfirmed_free: "待确认免费",
  paid: "付费",
  unknown: "未知",
};

export function freeStatusLabel(status?: FreeStatus): string {
  return FREE_STATUS_LABEL[status ?? "unknown"];
}

export function splitModelAndProvider(binding: Binding): {
  baseModel: string;
  provider: string;
} {
  const modelId = (binding.modelId ?? "").trim() || binding.name?.trim() || binding.bindingId;
  const connectionId = (binding.connectionId ?? "").trim() || "default";

  if (modelId.startsWith("litellm-proxy/")) {
    const rest = modelId.slice("litellm-proxy/".length);
    const segments = rest.split("/").filter(Boolean);
    return {
      baseModel: segments[segments.length - 1] || rest,
      provider: connectionId,
    };
  }

  const slashIndex = modelId.indexOf("/");
  if (slashIndex > 0) {
    const prefix = modelId.slice(0, slashIndex).trim();
    const rest = modelId.slice(slashIndex + 1).trim();
    const restSegments = rest.split("/").filter(Boolean);
    const baseModel =
      prefix === "group" || prefix === "auto"
        ? rest
        : restSegments[restSegments.length - 1] || rest;
    return {
      baseModel: baseModel || modelId,
      provider: prefix || connectionId,
    };
  }

  return {
    baseModel: modelId,
    provider: connectionId,
  };
}

export function groupBindingsByModel(bindings: Binding[]): ModelBindingGroup[] {
  const grouped = new Map<string, ModelBindingGroup>();

  for (const binding of bindings) {
    const { baseModel, provider } = splitModelAndProvider(binding);
    const key = baseModel.toLowerCase();
    const freeStatus: FreeStatus = binding.freeStatus ?? "unknown";
    let group = grouped.get(key);
    if (!group) {
      group = {
        key,
        label: baseModel,
        hasConfirmedFree: false,
        providers: [],
      };
      grouped.set(key, group);
    }
    if (freeStatus === "free") {
      group.hasConfirmedFree = true;
    }
    group.providers.push({ binding, provider, freeStatus });
  }

  const groups = Array.from(grouped.values());
  for (const group of groups) {
    group.providers.sort((a, b) => {
      const rankDiff = FREE_STATUS_RANK[a.freeStatus] - FREE_STATUS_RANK[b.freeStatus];
      if (rankDiff !== 0) return rankDiff;
      return a.provider.localeCompare(b.provider);
    });
  }

  groups.sort((a, b) => {
    if (a.hasConfirmedFree !== b.hasConfirmedFree) {
      return a.hasConfirmedFree ? -1 : 1;
    }
    return a.label.localeCompare(b.label);
  });

  return groups;
}

export function formatProviderOptionLabel(option: ModelProviderOption): string {
  return `${option.provider} · ${freeStatusLabel(option.freeStatus)}`;
}

export function formatModelGroupLabel(group: ModelBindingGroup): string {
  return group.hasConfirmedFree ? `${group.label} · 免费` : group.label;
}
