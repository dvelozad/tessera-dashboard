"""Attach files that were produced after a run was filed.

``push`` creates a run and needs the engine files. A derived result made later —
an analysis JSON, a processed table, a figure's data — has nothing to push: the
run already exists and only needs more files. ``attach`` uploads those bytes to
the cold tier from the machine that holds them and emits a small record the
server imports, exactly as ``push`` does for a whole run.

    # on pckr258, in the run directory
    tessera attach --project AOT_IGEPAL_SPHERES --run d2_x050_s1 \\
        --record d2_x050_s1.attach.json dynamics.json

    # bigmsi imports the record (the sync timer does it automatically)
    tessera import d2_x050_s1.attach.json
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import typer
from rich.console import Console

console = Console()

# What a file is, from its suffix, when the caller does not say.
TYPE_BY_SUFFIX = {
    ".json": "other",
    ".txt": "other",
    ".dat": "other",
    ".csv": "other",
    ".xvg": "other",
    ".pdb": "topology",
    ".gro": "topology",
    ".top": "topology",
    ".tpr": "input",
    ".mdp": "input",
    ".xtc": "trajectory",
    ".trr": "trajectory",
    ".edr": "energy",
    ".log": "log",
}


def classify(name: str, override: str | None) -> str:
    if override:
        return override
    return TYPE_BY_SUFFIX.get(Path(name).suffix.lower(), "other")


async def attach_command(
    project_name: str,
    run_name: str,
    files: list[Path],
    record_path: Path | None = None,
    artifact_type: str | None = None,
    source_label: str | None = None,
) -> Path:
    """Upload files to the cold tier and emit a record that adds them to a run."""
    from mddatalake.core.config import settings
    from mddatalake.storage.keys import cas_key
    from mddatalake.storage.rclone import RcloneBackend
    from mddatalake.utils.checksum import compute_checksum
    from mddatalake.utils.files import resolve_for_read

    storage = RcloneBackend(
        remote=settings.gdrive_remote,
        root=settings.gdrive_root,
        config_path=settings.rclone_config_path,
        bandwidth_limit=settings.rclone_bwlimit,
        retries=getattr(settings, "rclone_retries", 3),
        timeout=float(settings.rclone_timeout_seconds),
    )

    artifacts: list[dict[str, Any]] = []
    for path in files:
        path = Path(path)
        if not path.is_file():
            raise typer.BadParameter(f"not a file: {path}")

        readable = resolve_for_read(path)
        if readable is None:
            console.print(f"  [yellow]skipping unreadable {path.name}[/yellow]")
            continue

        size = readable.stat().st_size
        console.print(f"  hashing {path.name} ({size / 1e6:.2f} MB)")
        checksum = compute_checksum(readable)
        key = cas_key(checksum, path.name)

        # Content-addressed, so attaching the same bytes twice costs one copy
        # and a re-attach is harmless.
        console.print(f"  uploading {path.name} -> {key}")
        await storage.upload(readable, key, checksum)

        # The verification upload() performs is a checksum comparison; state it
        # rather than implying it, because a silent mismatch would be invisible.
        console.print("  [green]verified[/green]")

        artifacts.append(
            {
                "file_name": path.name,
                "file_path": f"{source_label.rstrip('/')}/{path.name}" if source_label else str(path),
                "artifact_type": classify(path.name, artifact_type),
                "storage_key": key,
                "checksum_sha256": checksum,
                "file_size_bytes": size,
                "compression": None,
            }
        )

    if not artifacts:
        raise typer.BadParameter("no readable files to attach")

    payload = {
        "record_version": 1,
        "record_kind": "attach",
        "project": project_name,
        "run": run_name,
        "source": source_label,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "artifacts": artifacts,
    }

    record_path = record_path or Path(f"{run_name}.attach.json")
    record_path.write_text(json.dumps(payload, indent=2))
    console.print(
        f"[green]Attached {len(artifacts)} file(s) to {project_name}/{run_name}; "
        f"record written to {record_path}[/green]"
    )
    return record_path
