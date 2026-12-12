"""Merge only verified endpoint facts; no volatile times in generation content."""

import copy
from typing import Any


def stable(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            k: stable(v)
            for k, v in value.items()
            if k not in ("at", "checked_at", "observed_at", "pid", "started_at")
        }
    if isinstance(value, (tuple, list)):
        return [stable(v) for v in value]
    return value


def project_generation(old: dict[str, Any], snapshot: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(old)
    states = result.setdefault("endpoint_states", {})
    evidence = result.setdefault("evidence", {})
    for endpoint in ("codex", "claude"):
        state = snapshot["endpoints"][endpoint]
        states[endpoint] = {k: state.get(k) for k in ("identity", "receive", "wake", "reason")}
        # Failed capability never overwrites the previous approved native configuration.
        if state["identity"] != "ready" or state["receive"] != "ready":
            continue
        desktop = stable(state["desktop"])
        result["binaries"][endpoint + "_desktop"] = desktop
        previous_cli = evidence.get(endpoint, {}).get("cli_files", [])
        evidence[endpoint] = {"desktop": desktop, "package": stable(state["package"])}
        if endpoint == "codex":
            observed = stable(state.get("cli_files") or [])
            changed = [fact for fact in observed if fact not in previous_cli]
            files = observed if changed else previous_cli
            if files:
                evidence[endpoint]["cli_files"] = files
            if changed:
                result["binaries"]["codex_cli"] = changed[0]
        package_name = "OpenAI.Codex" if endpoint == "codex" else "Claude"
        result["installed_desktops"][package_name] = {
            k: state["package"][k] for k in ("path", "version")
        }
        profile = result["profile"]
        profile[endpoint + "_desktop_path"] = desktop["path"]
        profile[endpoint + "_qualified"] = True
        if endpoint == "codex":
            profile["codex_desktop_version"] = desktop["version"]
            if state.get("relay_binding"):
                profile["codex_qualified"] = False  # Never authorize the legacy writer.
                evidence[endpoint]["relay_binding"] = state["relay_binding"]
            else:
                profile["codex_module_hashes"] = stable(state["module_hashes"])
                evidence[endpoint]["methods"] = stable(state["methods"])
        else:
            profile["claude_versions"] = [
                [v[0], v[1], desktop["version"]] for v in profile["claude_versions"]
            ]
        if state.get("resource_path"):
            # Remove only the previous resource for this endpoint.
            previous = old["binaries"][endpoint + "_desktop"]["path"]
            from pathlib import Path

            result["resources"].pop(str(Path(previous).parent / "resources/app.asar"), None)
            result["resources"][state["resource_path"]] = state["resource_sha256"]
    return result
