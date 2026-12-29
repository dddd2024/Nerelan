"""Opt in to an installed assistant from the authenticated desktop, without logging in for the user."""
from __future__ import annotations

from collections.abc import Callable
from threading import Lock

from ..model_access import pricing
from ..model_access.codex_catalog import list_chatgpt_models
from ..model_access.contracts import Connection, NATIVE_CLI_PROVIDER_FOR_EXECUTOR
from ..model_access.store import ModelProfileStore
from .run_store import TaskStoreError


class DesktopAssistants:
    def __init__(self, store: ModelProfileStore, *, codex: Callable | None, claude: Callable | None,
                 alias_estimable: Callable[[Connection, str], bool]):
        self.store = store
        self.alias_estimable = alias_estimable
        self.probes = {key: probe for key, probe in (("codex", codex), ("claude_code", claude)) if probe}
        self._busy = Lock()

    def status(self) -> dict[str, str]:
        # The home page polls this. Only read the trusted host's existing observations.
        return {key: self.store.get_executor_public(key)["readiness_status"] for key in self.probes}

    def _require_login(self, executor: str) -> None:
        status = self.status()[executor]
        if status != "managed_login_ready":
            raise TaskStoreError("assistant_" + status)

    def use(self, executor: str) -> dict[str, str]:
        if executor not in self.probes:
            raise TaskStoreError("assistant_unavailable")
        if not self._busy.acquire(blocking=False):
            raise TaskStoreError("assistant_busy")
        try:
            store = self.store
            store.set_native_readiness(executor, self.probes[executor]())
            self._require_login(executor)

            if executor == "claude_code":
                return self._use_claude()

            with store._lock:
                connection = self._account(executor)
                authority = store.native_codex_catalog_authority(connection)
                if not authority:
                    raise TaskStoreError("assistant_account_conflict")

            # Only the built-in CLI inventory, never a configurable provider URL or inference.
            # The single deadline covers startup, account/read and model/list.
            # A cold Windows CLI can take 17 s for the full sequence.
            models = list_chatgpt_models(timeout=30, prefer_default=True)
            if not models:
                raise TaskStoreError("assistant_catalog_unavailable")
            with store._lock:
                self._require_login(executor)
                if store.native_codex_catalog_authority(connection) != authority:
                    raise TaskStoreError("assistant_account_conflict")
                store.record_model_catalog(connection.connection_id, models, {}, native_codex_authority=authority)
                return self._select_codex(connection.connection_id, executor, models)
        finally:
            self._busy.release()

    def _use_claude(self) -> dict[str, str]:
        store, executor = self.store, "claude_code"
        # Refusing an alias must not add a model to an existing continuous run.
        with store._lock:
            connection = self._account(executor, save=False)
            saved = self._saved_choice(connection.connection_id, executor, [])
        model = saved["model_id"] if saved else "sonnet"
        estimable = pricing.lookup_price(model)[1] is not None or self.alias_estimable(connection, model)
        # Quota reads run outside the model store lock. Respect concurrent edits and logout.
        with store._lock:
            self._require_login(executor)
            if (self._account(executor, save=False) != connection
                    or self._saved_choice(connection.connection_id, executor, []) != saved):
                raise TaskStoreError("assistant_account_conflict")
            if not estimable:
                raise TaskStoreError("assistant_estimate_unknown")
            if saved:
                return saved
            self._account(executor)
            return self._bind(connection.connection_id, executor, [model])

    def _account(self, executor: str, *, save: bool = True) -> Connection:
        provider = NATIVE_CLI_PROVIDER_FOR_EXECUTOR[executor]
        connections = self.store.list_connections_public()
        matches = [c for c in connections if c["executor_provider_id"] == provider
                   and c["auth_method"] == "external_cli_session"]
        if len(matches) > 1:
            raise TaskStoreError("assistant_account_conflict")
        if matches:
            if not matches[0]["enabled"]:
                raise TaskStoreError("assistant_disabled")
            return Connection.from_mapping(matches[0])
        key = "desktop-" + provider
        if any(c["connection_id"] == key for c in connections):
            raise TaskStoreError("assistant_account_conflict")
        codex = executor == "codex"
        payload = {
            "connection_id": key, "name": "Codex" if codex else "Claude Code", "provider": provider,
            "auth_method": "external_cli_session", "enabled": True,
            "base_url": "https://chatgpt.com" if codex else "https://claude.ai",
        }
        if save:
            payload = self.store.upsert_connection(payload, create_only=True)
        return Connection.from_mapping(payload)

    def _select_codex(self, connection_id: str, executor: str, models: list[str]) -> dict[str, str]:
        # Only offered Codex models whose usage can be estimated. Keep the CLI order.
        models = [model for model in models if pricing.lookup_price(model)[1] is not None]
        if not models:
            raise TaskStoreError("assistant_estimate_unknown")
        return self._saved_choice(connection_id, executor, models) or self._bind(connection_id, executor, models)

    def _bind(self, connection_id: str, executor: str, models: list[str]) -> dict[str, str]:
        self.store.bind_connection_models(connection_id, [models[0]], executor,
                                          _native_codex_catalog_binding=executor == "codex")
        choice = self._saved_choice(connection_id, executor, models)
        if not choice:
            raise TaskStoreError("assistant_binding_unavailable")
        return choice

    def _saved_choice(self, connection_id: str, executor: str, models: list[str]) -> dict[str, str] | None:
        saved = [b for b in self.store.list_bindings_public()
                 if b["connection_id"] == connection_id and b["executor_id"] == executor]
        # Never re-enable an excluded choice or silently replace an explicit setup.
        if not saved:
            return None
        if executor == "codex":
            order = {model: index for index, model in enumerate(models)}
            saved.sort(key=lambda b: order.get(b["model_id"], len(order)))
        else:
            saved.sort(key=lambda b: pricing.lookup_price(b["model_id"])[1] is None)
        for binding in saved:
            if binding["enabled"] and not binding.get("dispatch_block") and (
                    executor == "claude_code" or binding["model_id"] in models):
                return {"executor_kind": executor, "binding_ref": binding["binding_id"],
                        "model_id": binding["model_id"]}
        raise TaskStoreError("assistant_binding_unavailable")
