"""List active T3 threads and update thread permission modes, models, and thinking levels."""

import re
import uuid

from .t3 import T3Error
from .usage import _is_subagent, _parse_ts

RUNTIME_MODES = ("approval-required", "auto-accept-edits", "full-access")
THREAD_ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:-]{0,199}\Z")
_ACTIVE_STATUSES = frozenset(("running", "starting", "preparing", "queued", "waiting"))
_REASONING_IDS = ("reasoningEffort", "effort", "thought_level", "thinking")
_MAX_THREADS = 12


class UnknownThread(LookupError):
    """The selected thread is missing or no longer active."""


class InvalidPermissionMode(ValueError):
    """The thread ID or requested permission mode is invalid."""


class InvalidModelSelection(ValueError):
    """The thread ID, provider, model, or thinking option is invalid."""


def _thread_working(thread):
    return bool(
        thread.get("activeRunId") is not None
        or thread.get("pendingRuntimeRequest") is not None
        or thread.get("pendingBackgroundTasks")
        or thread.get("activityRunStatus") is not None
        or thread.get("status") in _ACTIVE_STATUSES
    )


def _thread_timestamp(thread):
    return max(
        _parse_ts(thread.get("activityRunStartedAt")),
        _parse_ts(thread.get("latestRunCompletedAt")),
        _parse_ts(thread.get("latestRunStartedAt")),
        _parse_ts(thread.get("latestRunRequestedAt")),
        _parse_ts(thread.get("latestUserMessageAt")),
        _parse_ts(thread.get("updatedAt")),
        _parse_ts(thread.get("createdAt")),
    )


def _provider_ready(provider):
    return (
        isinstance(provider, dict)
        and provider.get("enabled") is True
        and provider.get("installed") is True
        and provider.get("status") not in {"error", "disabled"}
        and provider.get("availability") != "unavailable"
        and (provider.get("auth") or {}).get("status") == "authenticated"
    )


def _reasoning_descriptor(model_entry):
    descriptors = (model_entry.get("capabilities") or {}).get("optionDescriptors") or []
    match = next((desc for desc in descriptors if isinstance(desc, dict) and desc.get("role") == "reasoning"), None)
    if match is None:
        for opt_id in _REASONING_IDS:
            match = next((desc for desc in descriptors if isinstance(desc, dict) and desc.get("id") == opt_id), None)
            if match is not None:
                break
    if match is None or not isinstance(match.get("id"), str):
        return None
    opt_id = match["id"]
    opt_label = (match.get("label") or "Thinking").strip()[:40] or "Thinking"
    if match.get("type") == "boolean":
        default_val = "true" if match.get("currentValue") is True else "false"
        return {
            "id": opt_id,
            "label": opt_label,
            "type": "boolean",
            "default": default_val,
            "values": [
                {"id": "true", "label": "On", "raw": True},
                {"id": "false", "label": "Off", "raw": False},
            ],
        }
    values = []
    default_val = match.get("currentValue") if isinstance(match.get("currentValue"), str) else ""
    for item in match.get("options") or []:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        item_id = item["id"]
        item_label = (item.get("label") or item_id).strip()[:40] or item_id
        values.append({"id": item_id, "label": item_label, "raw": item_id})
        if item.get("isDefault") and not default_val:
            default_val = item_id
    if not values:
        return None
    if not any(v["id"] == default_val for v in values):
        default_val = values[0]["id"]
    return {
        "id": opt_id,
        "label": opt_label,
        "type": "select",
        "default": default_val,
        "values": values,
    }


def project_catalog(config):
    """Return enabled providers, models, and thinking descriptors for watch selection."""
    catalog = []
    for provider in (config or {}).get("providers", []):
        if not _provider_ready(provider):
            continue
        provider_id = provider.get("instanceId")
        if not isinstance(provider_id, str) or not provider_id:
            continue
        models = []
        for entry in provider.get("models") or []:
            if not isinstance(entry, dict) or not isinstance(entry.get("slug"), str) or not entry["slug"]:
                continue
            model_info = {
                "id": entry["slug"],
                "name": (entry.get("name") or entry["slug"]).strip()[:64] or entry["slug"],
            }
            desc = _reasoning_descriptor(entry)
            if desc is not None:
                model_info["option"] = {
                    "id": desc["id"],
                    "label": desc["label"],
                    "default": desc["default"],
                    "values": [{"id": v["id"], "label": v["label"]} for v in desc["values"]],
                }
            models.append(model_info)
        if models:
            catalog.append({
                "id": provider_id,
                "name": (provider.get("displayName") or provider_id).strip()[:40] or provider_id,
                "models": models,
            })
    return catalog


def _disabled_providers_for_project(config, project_id):
    if not config or not project_id:
        return []
    override = (config.get("settings") or {}).get("projectSettingsOverrides", {}).get(project_id, {})
    instances = override.get("providerInstances") or {}
    return sorted(
        pid for pid, cfg in instances.items()
        if isinstance(pid, str) and isinstance(cfg, dict) and cfg.get("enabled") is False
    )


def _describe_selection(selection, catalog_index):
    provider_id = selection.get("instanceId") if isinstance(selection.get("instanceId"), str) else ""
    model_id = selection.get("model") if isinstance(selection.get("model"), str) else ""
    provider_meta, model_meta = catalog_index.get((provider_id, model_id), (None, None))
    provider_name = provider_meta["name"] if provider_meta else provider_id
    model_name = model_meta["name"] if model_meta else model_id
    opt_id = ""
    opt_val = ""
    opt_label = ""
    options = selection.get("options") if isinstance(selection.get("options"), list) else []
    desc = model_meta.get("option") if model_meta else None
    if desc:
        opt_id = desc["id"]
        raw_val = next(
            (item.get("value") for item in options if isinstance(item, dict) and item.get("id") == opt_id),
            None,
        )
        if isinstance(raw_val, bool):
            opt_val = "true" if raw_val else "false"
        elif isinstance(raw_val, str) and raw_val:
            opt_val = raw_val
        else:
            opt_val = desc["default"]
        opt_label = next((v["label"] for v in desc["values"] if v["id"] == opt_val), opt_val)
    else:
        for item in options:
            if isinstance(item, dict) and item.get("id") in _REASONING_IDS:
                opt_id = item["id"]
                val = item.get("value")
                if isinstance(val, bool):
                    opt_val = "true" if val else "false"
                    opt_label = "On" if val else "Off"
                elif isinstance(val, str):
                    opt_val = val
                    opt_label = val
                break
    return provider_id, provider_name, model_id, model_name, opt_id, opt_val, opt_label


def project_threads(threads, config=None):
    """Return active non-archived threads ordered by live activity."""
    catalog = project_catalog(config) if config else []
    catalog_index = {
        (prov["id"], mod["id"]): (prov, mod)
        for prov in catalog
        for mod in prov["models"]
    }
    live = [
        thread for thread in (threads or ())
        if isinstance(thread, dict)
        and isinstance(thread.get("id"), str)
        and THREAD_ID.fullmatch(thread["id"])
        and ".." not in thread["id"]
        and thread.get("deletedAt") is None
        and thread.get("archivedAt") is None
    ]
    active = [
        thread for thread in live
        if _thread_working(thread)
        or (
            not _is_subagent(thread)
            and thread.get("settledAt") is None
            and thread.get("settledOverride") != "settled"
        )
    ]
    chosen = active or [thread for thread in live if not _is_subagent(thread)]
    chosen.sort(
        key=lambda thread: (
            1 if _thread_working(thread) else 0,
            0 if _is_subagent(thread) else 1,
            _thread_timestamp(thread),
        ),
        reverse=True,
    )
    projected = []
    for thread in chosen[:_MAX_THREADS]:
        selection = thread.get("modelSelection") if isinstance(thread.get("modelSelection"), dict) else {}
        provider_id, provider_name, model_id, model_name, opt_id, opt_val, opt_label = _describe_selection(
            selection, catalog_index,
        )
        title = (thread.get("title") or "Untitled thread").strip()[:120] or "Untitled thread"
        entry = {
            "id": thread["id"],
            "title": title,
            "runtime_mode": thread.get("runtimeMode") or "",
            "working": _thread_working(thread),
        }
        if provider_id:
            entry["provider_id"] = provider_id[:40]
        if provider_name:
            entry["provider_name"] = provider_name[:40]
        if model_id:
            entry["model"] = model_id[:80]
        if model_name:
            entry["model_name"] = model_name[:80]
        if opt_id:
            entry["option_id"] = opt_id
            entry["option_value"] = opt_val
            entry["thinking_label"] = opt_label
        disabled = _disabled_providers_for_project(config, thread.get("projectId"))
        if disabled:
            entry["disabled_providers"] = disabled
        projected.append(entry)
    return projected


class Permissions:
    def __init__(self, client, config_fn=None):
        self._client = client
        self._config_fn = config_fn

    def _config(self):
        if self._config_fn is not None:
            cfg = self._config_fn()
            if cfg is not None:
                return cfg
        return self._client.rpc("server.getConfig", {})

    def list_threads(self, config=None):
        shell = self._client.get("/api/orchestration/shell?omitIdleSubagents=1")
        if config is None and self._config_fn is not None:
            config = self._config_fn()
        return project_threads(shell.get("threads", []), config=config)

    def list_catalog(self, config=None):
        if config is None:
            config = self._config()
        return project_catalog(config)

    def _find_active_thread(self, thread_id):
        shell = self._client.get("/api/orchestration/shell?omitIdleSubagents=1")
        return next(
            (
                thread for thread in shell.get("threads", [])
                if isinstance(thread, dict)
                and thread.get("id") == thread_id
                and thread.get("deletedAt") is None
                and thread.get("archivedAt") is None
            ),
            None,
        )

    def set_mode(self, thread_id, runtime_mode):
        if not isinstance(thread_id, str) or not THREAD_ID.fullmatch(thread_id) or ".." in thread_id:
            raise InvalidPermissionMode("Invalid thread ID.")
        if runtime_mode not in RUNTIME_MODES:
            raise InvalidPermissionMode("Unsupported permission mode.")
        if self._find_active_thread(thread_id) is None:
            raise UnknownThread("This thread is no longer active.")
        try:
            self._client.dispatch({
                "type": "thread.runtime-mode.set",
                "commandId": str(uuid.uuid4()),
                "threadId": thread_id,
                "runtimeMode": runtime_mode,
            })
        except T3Error as error:
            if error.tag == "OrchestrationV2DispatchCommandError":
                raise UnknownThread("This thread could not be updated.") from error
            raise

    def set_model(self, thread_id, provider_id, model_id, option_id="", option_value=""):
        if (not isinstance(thread_id, str) or not THREAD_ID.fullmatch(thread_id) or ".." in thread_id
                or not isinstance(provider_id, str) or not provider_id
                or not isinstance(model_id, str) or not model_id):
            raise InvalidModelSelection("Invalid model selection.")
        thread = self._find_active_thread(thread_id)
        if thread is None:
            raise UnknownThread("This thread is no longer active.")
        config = self._config()
        if provider_id in _disabled_providers_for_project(config, thread.get("projectId")):
            raise InvalidModelSelection("That provider is disabled for this thread's project.")
        provider = next(
            (p for p in (config or {}).get("providers", [])
             if _provider_ready(p) and p.get("instanceId") == provider_id),
            None,
        )
        if provider is None:
            raise InvalidModelSelection("Provider is unavailable.")
        model_entry = next(
            (m for m in provider.get("models") or [] if isinstance(m, dict) and m.get("slug") == model_id),
            None,
        )
        if model_entry is None:
            raise InvalidModelSelection("Model is unavailable.")

        desc = _reasoning_descriptor(model_entry)
        existing_sel = thread.get("modelSelection") if isinstance(thread.get("modelSelection"), dict) else {}
        same_model = existing_sel.get("instanceId") == provider_id and existing_sel.get("model") == model_id
        options = []
        if same_model and isinstance(existing_sel.get("options"), list):
            options = [
                dict(item) for item in existing_sel["options"]
                if isinstance(item, dict) and isinstance(item.get("id"), str)
                and (desc is None or item["id"] != desc["id"])
            ]

        if desc is not None:
            chosen_id = option_id or desc["id"]
            if chosen_id != desc["id"]:
                raise InvalidModelSelection("Unsupported thinking option.")
            chosen_val = option_value or desc["default"]
            matched_opt = next((v for v in desc["values"] if v["id"] == chosen_val), None)
            if matched_opt is None:
                raise InvalidModelSelection("Unsupported thinking level.")
            options.append({"id": desc["id"], "value": matched_opt["raw"]})
        elif option_id or option_value:
            raise InvalidModelSelection("This model does not support thinking options.")

        selection = {"instanceId": provider_id, "model": model_id}
        if options:
            selection["options"] = options

        try:
            self._client.dispatch({
                "type": "provider.switch",
                "commandId": str(uuid.uuid4()),
                "threadId": thread_id,
                "modelSelection": selection,
            })
        except T3Error as error:
            if error.tag == "OrchestrationV2DispatchCommandError":
                raise UnknownThread("This thread could not be updated.") from error
            raise
