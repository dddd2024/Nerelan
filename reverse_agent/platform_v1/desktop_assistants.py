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
                 alias_estimable: Callable[[dict], bool]):
        self.store = store
        self.alias_estimable = alias_estimable
        self.probes = {key: probe for key, probe in (("codex", codex), ("claude_code", claude)) if probe}
        self._busy = Lock()

    def status(self) -> dict[str, str]:
        # The home page polls this. Only read the trusted host's existing observations.
        return {key: self.store.get_executor_public(key)["readiness_status"] for key in self.probes}

    def use(self, executor: str) -> dict[str, str]:
        if executor not in self.probes:
            raise TaskStoreError("assistant_unavailable")
        if not self._busy.acquire(blocking=False):
            raise TaskStoreError("assistant_busy")
        try:
            store = self.store
            store.set_native_readiness(executor, self.probes[executor]())
            status = self.status()[executor]
            if status != "managed_login_ready":
                raise TaskStoreError("assistant_" + status)

            with store._lock:
                connection = self._account(executor)
                if executor == "claude_code":
                    choice = self._select(connection.connection_id, executor, ["sonnet"])
                    binding = store.get_binding_public(choice["binding_ref"])
                else:
                    authority = store.native_codex_catalog_authority(connection)
                    if not authority:
                        raise TaskStoreError("assistant_account_conflict")

            if executor == "claude_code":
                # A floating alias can use the existing cold-start prior only on
                # windows where it remains estimable. Never price it as a guessed model.
                if pricing.lookup_price(choice["model_id"])[1] is None and not self.alias_estimable(binding):
                    raise TaskStoreError("assistant_estimate_unknown")
                with store._lock:
                    if (self._account(executor, create=False) != connection
                            or store.get_binding_public(choice["binding_ref"]) != binding):
                        raise TaskStoreError("assistant_account_conflict")
                return choice

            # Only the built-in CLI inventory, never a configurable provider URL or inference.
            models = list_chatgpt_models(timeout=8, prefer_default=True)
            if not models:
                raise TaskStoreError("assistant_catalog_unavailable")
            with store._lock:
                if (store.native_codex_catalog_authority(connection) != authority
                        or self.status()[executor] != "managed_login_ready"):
                    raise TaskStoreError("assistant_account_conflict")
                store.record_model_catalog(connection.connection_id, models, {}, native_codex_authority=authority)
                return self._select(connection.connection_id, executor, models)
        finally:
            self._busy.release()

    def _account(self, executor: str, *, create: bool = True) -> Connection:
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
        if not create or any(c["connection_id"] == key for c in connections):
            raise TaskStoreError("assistant_account_conflict")
        codex = executor == "codex"
        created = self.store.upsert_connection({
            "connection_id": key, "name": "Codex" if codex else "Claude Code", "provider": provider,
            "auth_method": "external_cli_session", "enabled": True,
            "base_url": "https://chatgpt.com" if codex else "https://claude.ai",
        }, create_only=True)
        return Connection.from_mapping(created)

    def _select(self, connection_id: str, executor: str, models: list[str]) -> dict[str, str]:
        store = self.store
        saved = [b for b in store.list_bindings_public()
                 if b["connection_id"] == connection_id and b["executor_id"] == executor]
        # Cold Codex tasks with a calibrated window cannot reserve unknown units.
        # Keep the CLI order among estimable choices. Actual quota admission still
        # runs at dispatch, and no catalog entry or account setting is rewritten.
        if executor == "codex":
            models = [model for model in models if pricing.lookup_price(model)[1] is not None]
            if not models:
                raise TaskStoreError("assistant_estimate_unknown")
        # Never enable an excluded choice or silently replace a user's explicit setup.
        if not saved:
            store.bind_connection_models(connection_id, [models[0]], executor,
                                         _native_codex_catalog_binding=executor == "codex")
            saved = [b for b in store.list_bindings_public()
                     if b["connection_id"] == connection_id and b["executor_id"] == executor]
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
