"""Main ingestion service - orchestrates 5-stage pipeline."""

import asyncio
import hashlib
import logging
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# Strong references to background preview tasks; without this the event loop
# may garbage-collect a task while it is still running.
_background_tasks: set[asyncio.Task] = set()

from mddatalake.core.config import settings
from mddatalake.core.enums import ArtifactType, EnsembleType
from mddatalake.core.exceptions import IngestionError
from mddatalake.db.models import Artifact, Engine, ForceField, Project, SimulationRun, System
from mddatalake.ingestion.scenario_detector import ScenarioDetector
from mddatalake.parsers import GromacsParser, LammpsParser, detect_engine
from mddatalake.storage import StorageBackend, get_storage_backend
from mddatalake.storage.keys import cas_key
from mddatalake.storage.manifest import write_manifest
from mddatalake.utils.checksum import compute_checksum


class IngestionService:
    """Service for ingesting MD simulations into the database."""

    def __init__(self, db_session: AsyncSession, storage_backend: StorageBackend | None = None):
        """
        Initialize ingestion service.

        Args:
            db_session: Database session
            storage_backend: Storage backend (defaults to configured backend)
        """
        self.db = db_session

        # Initialize storage backend (single factory for every call site)
        self.storage = storage_backend or get_storage_backend()

        # With a deferred cold tier the bytes are on local disk only until the
        # transfer worker pushes them to Drive.
        self.storage_state = (
            "pending" if getattr(self.storage, "defer_upload", False) else "stored"
        )

    async def ingest(
        self,
        directory: Path | str,
        project_name: str,
        run_name: str | None = None,
        description: str | None = None,
        atom_style: str | None = None,  # Optional LAMMPS atom style override
        simulation_method: str | None = None,  # Optional simulation method override
        ensemble: str | None = None,  # Optional ensemble type override
        temperature_target: float | None = None,  # Optional temperature target override
        pressure_target: float | None = None,  # Optional pressure target override
        user_artifact_types: dict[str, str] | None = None,  # User-provided artifact type overrides
        slurm_job_id: str | None = None,
        compute_node: str | None = None,
        source: str | None = None,  # Where the directory really came from
    ) -> int:
        """
        Ingest a simulation directory (5-stage pipeline).

        Args:
            directory: Directory containing simulation files
            project_name: Project name
            run_name: Optional run name (defaults to directory name)
            description: Optional run description
            atom_style: Optional LAMMPS atom style (overrides auto-detection)
            simulation_method: Optional simulation method (overrides auto-detection)
            ensemble: Optional ensemble type (overrides auto-detection)
            temperature_target: Optional temperature target (overrides auto-detection)
            pressure_target: Optional pressure target (overrides auto-detection)

        Returns:
            Simulation run ID

        Raises:
            IngestionError: If ingestion fails
        """
        directory = Path(directory)

        if not directory.exists() or not directory.is_dir():
            raise IngestionError(f"Directory not found: {directory}")

        # Check for ingestion marker
        marker_file = directory / ".mddatalake_ingested"
        if marker_file.exists():
            raise IngestionError(f"Directory already ingested: {directory}")

        # Stage 1: Discovery & Validation
        engine_name = detect_engine(directory)

        # Stage 2: Metadata Extraction
        metadata = self._extract_metadata(directory, engine_name)

        # Override atom_style if provided by user (for LAMMPS)
        if atom_style:
            metadata["atom_style"] = atom_style

        # Override simulation parameters if provided by user
        if simulation_method:
            metadata["simulation_method"] = simulation_method
        if ensemble:
            metadata["ensemble"] = ensemble
        if temperature_target is not None:
            metadata["temperature_target"] = temperature_target
        if pressure_target is not None:
            metadata["pressure_target"] = pressure_target

        # Override artifact types if provided by user
        if user_artifact_types:
            for artifact in metadata.get("artifacts", []):
                file_name = artifact.get("file_name")
                if file_name and file_name in user_artifact_types:
                    artifact["artifact_type"] = user_artifact_types[file_name]
                    logger.info(f"Override artifact type for {file_name}: {user_artifact_types[file_name]}")

        # Check for atom type mapping file (support both naming conventions)
        atom_type_mapping_file = None
        for filename in ["atom_types.json", "atom_dict.json"]:
            candidate = directory / filename
            if candidate.exists():
                atom_type_mapping_file = candidate
                break

        if atom_type_mapping_file:
            try:
                from mddatalake.utils.atom_mapping import parse_atom_type_mapping
                atom_type_mapping = parse_atom_type_mapping(atom_type_mapping_file)
                metadata["atom_type_mapping"] = atom_type_mapping
                logger.info(f"Loaded atom type mapping from {atom_type_mapping_file.name} with {len(atom_type_mapping.get('mappings', {}))} types")

                # Extract top-level metadata from atom mapping file
                if "system" in atom_type_mapping:
                    metadata["system_description"] = atom_type_mapping["system"]
                    logger.info(f"Extracted system description: {atom_type_mapping['system']}")

                if "force_field" in atom_type_mapping:
                    metadata["force_field_name"] = atom_type_mapping["force_field"]
                    logger.info(f"Extracted force field: {atom_type_mapping['force_field']}")

                if "description" in atom_type_mapping and not description:
                    # Use atom mapping description if no run description provided
                    metadata["atom_mapping_description"] = atom_type_mapping["description"]
                    logger.info(f"Extracted description: {atom_type_mapping['description']}")
            except Exception as e:
                logger.warning(f"Failed to parse atom type mapping file: {e}")

        # Use directory name as run name if not provided
        if run_name is None:
            run_name = directory.name

        # Stage 3: Artifact Processing
        # `source` records where the directory really came from (a cluster host,
        # a mounted path). A staged copy is deleted after ingestion, so the
        # staging path would be a useless provenance record.
        artifacts_data = await self._process_artifacts(
            directory, metadata.get("artifacts", []), source=source
        )

        # Stage 4: Database Transaction
        try:
            run_id = await self._create_database_records(
                project_name=project_name,
                run_name=run_name,
                description=description,
                working_directory=source or str(directory),
                metadata=metadata,
                artifacts_data=artifacts_data,
                slurm_job_id=slurm_job_id,
                compute_node=compute_node,
            )

            # Create ingestion marker
            marker_file.write_text(f"run_id={run_id}\n")

            await self.db.commit()

            # Human-readable index next to the blobs on the cold tier. Best
            # effort: a manifest failure must not undo a successful ingest.
            if settings.storage_manifest_enabled:
                try:
                    key = await write_manifest(
                        self.storage,
                        run_id=run_id,
                        project_name=project_name,
                        run_name=run_name,
                        engine=metadata.get("engine"),
                        description=description,
                        artifacts=artifacts_data,
                        extra={"source": source} if source else None,
                    )
                    logger.info(f"Wrote manifest {key} for run {run_id}")
                except Exception as e:
                    logger.warning(f"Could not write manifest for run {run_id}: {e}")

            # Stage 5: Post-Ingestion (Async Preview Extraction)
            if settings.preview_cache_enabled:
                await self._post_ingestion_tasks(run_id)

            return run_id

        except Exception as e:
            await self.db.rollback()
            raise IngestionError(f"Failed to create database records: {e}")

    def _extract_metadata(self, directory: Path, engine_name: str) -> dict[str, Any]:
        """Stage 2: Extract metadata using parsers."""
        try:
            if engine_name == "lammps":
                parser = LammpsParser(directory)
            elif engine_name == "gromacs":
                parser = GromacsParser(directory)
            else:
                raise IngestionError(f"Unsupported engine: {engine_name}")

            metadata = parser.parse()
            # GROMACS always integrates in nm/ps; there is no unit choice to
            # record, but the run still has one.
            if engine_name == "gromacs" and not metadata.get("units"):
                metadata["units"] = "gromacs"
            return metadata

        except Exception as e:
            raise IngestionError(f"Failed to extract metadata: {e}")

    async def import_record(self, record: dict[str, Any]) -> int:
        """Create a run from a record produced by ``tessera push`` elsewhere.

        The blobs already exist on the cold tier, so nothing is uploaded or
        downloaded here: this only writes metadata.
        """
        run_id = await self._create_database_records(
            project_name=record["project"],
            run_name=record["run"],
            description=record.get("description"),
            working_directory=record.get("source") or "",
            metadata=record.get("metadata", {}),
            artifacts_data=record["artifacts"],
            storage_state="stored",
        )
        await self.db.commit()
        return run_id

    async def _process_artifacts(
        self, directory: Path, artifacts_info: list[dict[str, Any]], source: str | None = None
    ) -> list[dict[str, Any]]:
        """Stage 3: Process artifacts (checksum, compress, upload)."""
        processed_artifacts = []

        from mddatalake.utils.files import is_ingestable, resolve_for_read

        for artifact_info in artifacts_info:
            file_path = Path(artifact_info["file_path"])

            if not file_path.exists() or not is_ingestable(file_path.name):
                continue

            # Follow symlinks: ingest the content, not a pointer to it.
            readable = resolve_for_read(file_path)
            if readable is None:
                logger.warning(f"Skipping unreadable artifact {file_path}")
                continue

            # Compute checksum
            checksum = compute_checksum(readable)

            # Get file size
            file_size = readable.stat().st_size

            # Upload to storage under the content-addressed key
            storage_key = await self.storage.upload(
                readable, cas_key(checksum, file_path.name), checksum
            )

            # Prefer the real origin (host:/path) over the staging path.
            original_path = str(file_path)
            if source:
                try:
                    relative = file_path.relative_to(directory)
                    original_path = f"{source.rstrip('/')}/{relative}"
                except ValueError:
                    original_path = str(file_path)

            processed_artifacts.append(
                {
                    "file_name": artifact_info["file_name"],
                    "file_path": original_path,
                    "artifact_type": artifact_info["artifact_type"],
                    "storage_key": storage_key,
                    "checksum_sha256": checksum,
                    "file_size_bytes": file_size,
                    "compression": None,  # TODO: Add compression
                }
            )

        return processed_artifacts

    async def _create_database_records(
        self,
        project_name: str,
        run_name: str,
        working_directory: str,
        metadata: dict[str, Any],
        artifacts_data: list[dict[str, Any]],
        description: str | None = None,
        slurm_job_id: str | None = None,
        compute_node: str | None = None,
        storage_state: str | None = None,
    ) -> int:
        """Stage 4: Create database records in a transaction."""
        state = storage_state or self.storage_state
        # Find or create project
        project = await self._get_or_create_project(project_name)

        # Find or create engine
        engine = await self._get_or_create_engine(
            name=metadata.get("engine", "Unknown"),
            version=metadata.get("engine_version", "unknown"),
            git_commit=metadata.get("git_commit"),
        )

        # Find or create system
        # Use system description from atom mapping if available
        composition_desc = (
            metadata.get("system_description")
            or metadata.get("composition")
            or "Unknown"
        )
        system = await self._get_or_create_system(
            n_atoms=metadata.get("n_atoms", 0), composition_description=composition_desc
        )

        # Find or create forcefield (if specified)
        # Check both metadata and atom mapping force field
        forcefield = None
        forcefield_name = metadata.get("force_field_name") or metadata.get("forcefield_name")
        if forcefield_name:
            forcefield = await self._get_or_create_forcefield(
                name=forcefield_name, version=metadata.get("forcefield_version")
            )

        # Calculate data completeness
        detector = ScenarioDetector()
        completeness_info = detector.detect(metadata, artifacts_data)

        # Create simulation run
        # Parse atom_style if present (LAMMPS specific)
        atom_style_value = None
        if atom_style_str := metadata.get("atom_style"):
            try:
                from mddatalake.core.enums import LammpsAtomStyle
                atom_style_value = LammpsAtomStyle(atom_style_str)
            except (ValueError, AttributeError):
                pass  # Invalid atom style, leave as None

        # Use atom mapping description as fallback if no description provided
        final_description = description or metadata.get("atom_mapping_description")

        # A run's simulated time follows from its unit system, so it is
        # recomputed rather than trusted from a record: records written before
        # the unit system was tracked assumed every timestep was femtoseconds.
        from mddatalake.utils.units import simulated_time_ns

        units = metadata.get("units")
        if units:
            total_time = simulated_time_ns(
                units,
                metadata.get("timestep"),
                metadata.get("n_steps"),
                metadata.get("lj_time_ps"),
            )
        else:
            total_time = metadata.get("total_time")

        # Optional numbers that violate the schema's checks (a negative
        # pressure target from an older record) are dropped rather than
        # allowed to abort the whole import.
        for field, positive in (
            ("temperature_target", True),
            ("pressure_target", False),
            ("timestep", True),
            ("n_steps", True),
            ("total_time", True),
        ):
            value = metadata.get(field)
            if value is None:
                continue
            try:
                number = float(value)
            except (TypeError, ValueError):
                metadata[field] = None
                continue
            if (positive and number <= 0) or (not positive and number < 0):
                logger.warning(f"Dropping out-of-range {field}={value} for {run_name}")
                metadata[field] = None

        # A record may state what it is; otherwise the files decide. A real
        # trajectory or thermodynamic output means a run happened.
        entry_kind = metadata.get("entry_kind")
        if entry_kind not in ("simulation", "inputs"):
            # A single-frame reference dump (``*_frame.trr``) is an input, not
            # a trajectory: it exists so a gate can be checked, not to be
            # played back.
            has_trajectory = any(
                str(item.get("artifact_type", "")).lower() == "trajectory"
                and "_frame." not in str(item.get("file_name", "")).lower()
                for item in artifacts_data
            )
            # Observables mean a run happened, even when its trajectory was not
            # kept: a calibration run filed without coordinates is still a
            # simulation. An input bundle produces neither.
            has_observables = bool(metadata.get("thermodynamic_data"))
            entry_kind = "simulation" if (has_trajectory or has_observables) else "inputs"
        metadata["entry_kind"] = entry_kind

        run = SimulationRun(
            project_id=project.id,
            system_id=system.id,
            forcefield_id=forcefield.id if forcefield else None,
            engine_id=engine.id,
            run_name=run_name,
            description=final_description,
            working_directory=working_directory,
            ensemble=metadata.get("ensemble", EnsembleType.NVE),
            simulation_method=metadata.get("simulation_method"),
            integrator=metadata.get("integrator"),
            thermostat=metadata.get("thermostat"),
            barostat=metadata.get("barostat"),
            coulomb_method=metadata.get("coulomb_method"),
            atom_style=atom_style_value,
            atom_type_mapping=metadata.get("atom_type_mapping"),
            temperature_target=metadata.get("temperature_target"),
            pressure_target=metadata.get("pressure_target"),
            timestep=metadata.get("timestep"),
            n_steps=metadata.get("n_steps"),
            entry_kind=entry_kind,
            units=metadata.get("units"),
            lj_length_nm=metadata.get("lj_length_nm"),
            lj_time_ps=metadata.get("lj_time_ps"),
            total_time=total_time,
            cutoff_coulomb=metadata.get("cutoff_coulomb"),
            cutoff_vdw=metadata.get("cutoff_vdw"),
            exit_code=metadata.get("exit_code"),
            error_message=metadata.get("error_message"),
            slurm_job_id=slurm_job_id,
            compute_node=compute_node,
            # Data completeness fields
            completeness_score=completeness_info.score,
            missing_data=completeness_info.missing_data,
            data_quality_flags=completeness_info.quality_flags,
        )

        self.db.add(run)
        await self.db.flush()  # Get run.id

        # Create artifacts
        for artifact_data in artifacts_data:
            artifact = Artifact(
                simulation_run_id=run.id,
                file_name=artifact_data["file_name"],
                file_path=artifact_data["file_path"],
                artifact_type=artifact_data["artifact_type"],
                storage_key=artifact_data["storage_key"],
                checksum_sha256=artifact_data["checksum_sha256"],
                file_size_bytes=artifact_data["file_size_bytes"],
                compression=artifact_data["compression"],
                storage_state=state,
                remote_path=artifact_data["storage_key"] if state == "stored" else None,
            )
            self.db.add(artifact)

        # Create observables from thermodynamic data
        if "thermodynamic_data" in metadata:
            self._create_observables(run.id, metadata["thermodynamic_data"])

        return run.id

    def _create_observables(self, run_id: int, thermodynamic_data: dict[str, Any]) -> None:
        """
        Create Observable records from thermodynamic data.

        Args:
            run_id: Simulation run ID
            thermodynamic_data: Dictionary with thermodynamic timeseries data
        """
        from mddatalake.db.models import Observable
        import numpy as np

        # Skip if no data
        if not thermodynamic_data:
            return

        # Get timesteps for x-axis (if available)
        timesteps = None
        if 'Step' in thermodynamic_data:
            timesteps = thermodynamic_data['Step']['data']

        # Create observables for each property (except Step which is the time axis)
        for col_name, obs_data in thermodynamic_data.items():
            if col_name == 'Step':
                continue  # Skip the timestep column

            data_array = np.array(obs_data['data'])

            # Skip if no data points
            if len(data_array) == 0:
                continue

            # Prepare timeseries data for storage
            timeseries_json = {
                'timesteps': timesteps if timesteps else list(range(len(data_array))),
                'values': [float(v) for v in data_array],  # Convert to native Python floats
                'n_points': len(data_array),
            }

            # Calculate statistics
            observable = Observable(
                simulation_run_id=run_id,
                observable_name=obs_data['name'],
                observable_type='timeseries',
                value_mean=float(np.mean(data_array)),
                value_std=float(np.std(data_array)),
                value_min=float(np.min(data_array)),
                value_max=float(np.max(data_array)),
                units=obs_data['units'],
                timeseries_data=timeseries_json,
            )

            self.db.add(observable)
            logger.info(f"Created observable: {obs_data['name']} ({len(data_array)} points)")

    async def _get_or_create_project(self, name: str) -> Project:
        """Find or create project by name."""
        from sqlalchemy import select

        result = await self.db.execute(select(Project).where(Project.name == name))
        project = result.scalar_one_or_none()

        if not project:
            project = Project(name=name)
            self.db.add(project)
            await self.db.flush()

        return project

    async def _get_or_create_engine(
        self, name: str, version: str, git_commit: str | None = None
    ) -> Engine:
        """Find or create engine."""
        from sqlalchemy import select

        result = await self.db.execute(
            select(Engine).where(Engine.name == name, Engine.version == version)
        )
        engine = result.scalar_one_or_none()

        if not engine:
            engine = Engine(name=name, version=version, git_commit=git_commit)
            self.db.add(engine)
            await self.db.flush()

        return engine

    async def _get_or_create_system(
        self, n_atoms: int, composition_description: str
    ) -> System:
        """Find or create system."""
        from sqlalchemy import select

        # Create a simple composition hash
        composition_hash = hashlib.sha256(
            f"{n_atoms}:{composition_description}".encode()
        ).hexdigest()

        result = await self.db.execute(
            select(System).where(System.composition_hash == composition_hash)
        )
        system = result.scalar_one_or_none()

        if not system:
            system = System(
                composition_hash=composition_hash,
                composition_description=composition_description,
                n_atoms=n_atoms,
            )
            self.db.add(system)
            await self.db.flush()

        return system

    async def _get_or_create_forcefield(
        self, name: str, version: str | None = None
    ) -> ForceField:
        """Find or create forcefield."""
        from sqlalchemy import select

        result = await self.db.execute(select(ForceField).where(ForceField.name == name))
        forcefield = result.scalar_one_or_none()

        if not forcefield:
            forcefield = ForceField(name=name, version=version)
            self.db.add(forcefield)
            await self.db.flush()

        return forcefield

    async def _post_ingestion_tasks(self, run_id: int) -> None:
        """
        Stage 5: Post-ingestion tasks.

        Extracts preview frames asynchronously after ingestion completes.
        Failures are logged but don't affect ingestion success.

        Args:
            run_id: Simulation run ID
        """
        try:
            from mddatalake.ingestion.preview_service import PreviewExtractionService

            # Get trajectory artifacts for this run
            artifacts = await self._get_trajectory_artifacts(run_id)

            if not artifacts:
                return

            preview_service = PreviewExtractionService(self.db, self.storage)

            # Extract previews (async or inline based on config)
            for artifact in artifacts:
                if settings.preview_async_extraction:
                    # Background extraction must not reuse this session: the
                    # caller closes it as soon as ingest() returns.
                    task = asyncio.create_task(
                        self._extract_preview_with_own_session(artifact.id)
                    )
                    _background_tasks.add(task)
                    task.add_done_callback(_background_tasks.discard)
                else:
                    # Inline extraction (blocks ingestion)
                    await preview_service.extract_preview(artifact)

        except Exception as e:
            # Log but don't fail ingestion
            from mddatalake.core.exceptions import IngestionError
            import logging
            logger = logging.getLogger(__name__)
            logger.error(f"Post-ingestion tasks failed for run {run_id}: {e}")

    async def _extract_preview_with_own_session(self, artifact_id: int) -> None:
        """Extract one preview in a background task with its own DB session."""
        from mddatalake.db.session import AsyncSessionLocal
        from mddatalake.ingestion.preview_service import PreviewExtractionService

        try:
            async with AsyncSessionLocal() as session:
                result = await session.execute(
                    select(Artifact).where(Artifact.id == artifact_id)
                )
                artifact = result.scalar_one_or_none()
                if artifact is None:
                    return
                service = PreviewExtractionService(session, self.storage)
                await service.extract_preview(artifact)
        except Exception as e:  # noqa: BLE001 - never crash the event loop
            logger.error(f"Background preview extraction failed for {artifact_id}: {e}")

    async def _get_trajectory_artifacts(self, run_id: int) -> list[Artifact]:
        """
        Get all trajectory artifacts for a simulation run.

        Args:
            run_id: Simulation run ID

        Returns:
            List of trajectory artifacts
        """
        from mddatalake.core.enums import ArtifactType
        result = await self.db.execute(
            select(Artifact)
            .where(Artifact.simulation_run_id == run_id)
            .where(Artifact.artifact_type == ArtifactType.TRAJECTORY)
        )
        return list(result.scalars().all())
