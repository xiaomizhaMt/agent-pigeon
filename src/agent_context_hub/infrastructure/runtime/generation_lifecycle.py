"""Manual review and legacy migration use the same immutable publication format."""

from pathlib import Path
from typing import Any

from .auto_native import NativeInspector, process_context, rules_from_binaries
from .b_state import code_location
from .generation_integrity import verify_code, verify_config
from .generation_projection import project_generation, stable
from .native_versions import code_files, file_digest, file_identity, running_native_processes
from .paths import StoreLayout
from .qualification_generations import FORMAT, GenerationStore, document, legacy_generation
from .route_profiles import load_profiles


def inspect_generation(layout: StoreLayout) -> dict[str, Any]:
    store = GenerationStore(layout)
    generation = store.current()
    root, prefix = code_location()
    if generation:
        base = generation.value()
    else:
        old = document(layout.child("messaging-compatibility.json"))
        base = legacy_generation(
            old,
            load_profiles(layout.child("messaging-profile.json")),
            rules_from_binaries(old["binaries"]),
            code_root=root,
            config_hash=None,
        )
    inspector = NativeInspector(base["rules"])
    contexts = []
    for endpoint in ("codex", "claude"):
        for pid, _ in running_native_processes().get(endpoint + "_cli", ()):
            try:
                contexts.append(process_context(endpoint, pid))
            except Exception:
                continue  # Not positive identity evidence.
    snapshot = inspector.collect(tuple(contexts))
    base.update(code_root=str(root), code_files=code_files(root), enabled=True)
    base.pop("origin", None)
    base["code_identities"] = {name: file_identity(Path(name)) for name in base["code_files"]}
    config = layout.child("config.json")
    base["config_sha256"] = file_digest(config) if config.exists() else None
    result = project_generation(base, snapshot)
    # Stable fields only. Public signatures are rechecked at apply, not trusted from a report.
    return {
        "format": FORMAT,
        "generation": result,
        "prefix": prefix,
        "native_evidence": stable(snapshot["endpoints"]),
        "code_files": result["code_files"],
        "binaries": result["binaries"],
        "profile": result["profile"],
        "resources": result["resources"],
        "installed_desktops": result["installed_desktops"],
        "code_root": str(root),
    }


def publish_reviewed(layout: StoreLayout, facts: dict[str, Any], *, lock_held: bool) -> str:
    value = facts["generation"]
    verify_code(value, full=True)
    verify_config(value, layout.child("config.json"))
    store = GenerationStore(layout)
    result = store.publish(value, store.token(), lock_held=lock_held)
    return result.identifier


def disable_generation(layout: StoreLayout) -> bool:
    store = GenerationStore(layout)
    current = store.current()
    if current:
        value = current.value()
        value["enabled"] = False
        store.publish(value, store.token(), lock_held=True)
        return True
    return False
