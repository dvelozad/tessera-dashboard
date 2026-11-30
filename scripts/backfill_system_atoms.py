#!/usr/bin/env python3
"""Fill in atom counts and composition for runs whose system is blank.

Runs imported from a pushed record arrived without ``n_atoms``, so 225 of them
share one "0 atoms / Unknown" system. The structures the runs already hold say
what they are: a ``.gro`` starts with its atom count, a LAMMPS data file states
it in the header and carries the masses needed for a formula.

Systems are deduplicated by (n_atoms, composition), so each run is pointed at
the system its own structure describes rather than the blank one.

    python scripts/backfill_system_atoms.py --dry-run --limit 20
    python scripts/backfill_system_atoms.py
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sqlalchemy import select  # noqa: E402

from mddatalake.db.models import Artifact, SimulationRun, System  # noqa: E402
from mddatalake.db.session import AsyncSessionLocal  # noqa: E402
from mddatalake.storage import get_storage_backend  # noqa: E402
from mddatalake.utils.composition import lammps_composition  # noqa: E402

# Structures are ranked like the preview service does: the ones that carry both
# atoms and coordinates first.
SUFFIX_ORDER = (".gro", ".pdb", ".data", ".lmpdata", ".lmp", ".top", ".tpr")


def count_atoms(path: Path) -> tuple[int | None, str | None]:
    """Return (atom count, formula) for the structures we can read cheaply."""
    suffix = path.suffix.lower()

    if suffix == ".gro":
        # Line 2 is the atom count in a fixed-width field.
        try:
            with open(path, "r", errors="replace") as handle:
                handle.readline()
                return int(handle.readline()[0:5]), None
        except (OSError, ValueError):
            return None, None

    if suffix in (".data", ".lmpdata", ".lmp"):
        try:
            with open(path, "r", errors="replace") as handle:
                for _ in range(50):
                    line = handle.readline()
                    if not line:
                        break
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].lower().startswith("atom"):
                        return int(parts[0]), lammps_composition(path)
        except (OSError, ValueError):
            return None, None
        return None, None

    if suffix == ".top":
        # A GROMACS force-field file: the [ atoms ] directive lists every atom,
        # which is the exact count even when no coordinates are stored.
        count = 0
        in_atoms = False
        try:
            with open(path, "r", errors="replace") as handle:
                for line in handle:
                    stripped = line.strip()
                    if stripped.startswith("["):
                        in_atoms = stripped.replace(" ", "") == "[atoms]"
                        continue
                    if in_atoms and stripped and not stripped.startswith((";", "#")):
                        count += 1
        except OSError:
            return None, None
        return (count or None), None

    if suffix == ".pdb":
        count = 0
        try:
            with open(path, "r", errors="replace") as handle:
                for line in handle:
                    if line.startswith(("ATOM", "HETATM")):
                        count += 1
        except OSError:
            return None, None
        return (count or None), None

    return None, None


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()

    storage = get_storage_backend()
    updated = skipped = 0

    async with AsyncSessionLocal() as db:
        runs = (
            await db.execute(
                select(SimulationRun, System)
                .join(System, System.id == SimulationRun.system_id)
                .where((System.n_atoms.is_(None)) | (System.n_atoms == 0))
                .order_by(SimulationRun.id)
            )
        ).all()
        if args.limit:
            runs = runs[: args.limit]
        print(f"{len(runs)} run(s) with a blank system")

        for run, system in runs:
            artifacts = (
                await db.execute(
                    select(Artifact).where(Artifact.simulation_run_id == run.id)
                )
            ).scalars().all()
            candidates = [
                artifact
                for artifact in artifacts
                if Path(artifact.file_name).suffix.lower() in SUFFIX_ORDER
            ]
            candidates.sort(
                key=lambda artifact: SUFFIX_ORDER.index(
                    Path(artifact.file_name).suffix.lower()
                )
            )

            n_atoms = composition = None
            for candidate in candidates:
                try:
                    with tempfile.TemporaryDirectory() as tmp:
                        target = Path(tmp) / candidate.file_name
                        await storage.download(candidate.storage_key, target)
                        n_atoms, composition = count_atoms(target)
                except Exception as error:  # noqa: BLE001
                    print(f"  {run.id:>4} {candidate.file_name}: {error}")
                    continue
                if n_atoms:
                    break

            if not n_atoms:
                skipped += 1
                print(f"  {run.id:>4} {run.run_name:<28} no readable structure")
                continue

            formula = composition or "Unknown"
            print(f"  {run.id:>4} {run.run_name:<28} {n_atoms:>7} atoms  {formula}")

            if args.dry_run:
                continue

            # Systems are deduplicated by the same hash ingestion uses, so a
            # backfilled run lands on the shared row rather than a duplicate.
            composition_hash = hashlib.sha256(
                f"{n_atoms}:{formula}".encode()
            ).hexdigest()
            existing = (
                await db.execute(
                    select(System).where(System.composition_hash == composition_hash)
                )
            ).scalars().first()
            if existing is None:
                existing = System(
                    composition_hash=composition_hash,
                    composition_description=formula,
                    n_atoms=n_atoms,
                )
                db.add(existing)
                await db.flush()
            run.system_id = existing.id
            updated += 1

        if args.dry_run:
            print(f"\nWould update {len(runs) - skipped} run(s). Nothing written.")
        else:
            await db.commit()
            print(f"\nUpdated {updated} run(s); {skipped} left blank")

    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
