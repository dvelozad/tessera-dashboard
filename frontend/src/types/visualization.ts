export interface ProjectCollaborator {
  user_id: number;
  email: string;
  full_name: string | null;
  role: string;
}

export interface Project {
  id: number;
  name: string;
  description: string | null;
  pi_name: string | null;
  institution: string | null;
  grant_number: string | null;
  funding_source: string | null;
  keywords: string[];
  is_public: boolean;
  created_by_id: number | null;
  created_by_name: string | null;
  created_at: string;
  updated_at: string | null;
  run_count: number;
  collaborators: ProjectCollaborator[];
}

export interface ProjectCreate {
  name: string;
  description?: string;
  pi_name?: string;
  institution?: string;
  grant_number?: string;
  funding_source?: string;
  keywords?: string[];
  is_public?: boolean;
}

export interface VisualizationSession {
  id: number;
  session_id: string;
  simulation_run_id: number;
  created_at: string;
  expires_at: string;
  last_accessed_at: string;
  mdserv_port: number;
  status: 'initializing' | 'active' | 'expired' | 'error';
  config: Record<string, unknown>;
  access_token?: string;
}

export interface CreateSessionResponse {
  session_id: string;
  mdserv_url: string;
  expires_at: string;
  session: VisualizationSession;
}

export interface DataQualityFlags {
  has_trajectory: boolean;
  has_topology: boolean;
  has_log_file: boolean;
  has_input_script: boolean;
  has_molecule_ids: boolean;
  has_bonds_angles: boolean;
  scenario_type: string;
}

export interface CompletenessInfo {
  run_id: number;
  run_name: string;
  completeness_score: number | null;
  missing_data: string[];
  data_quality_flags: DataQualityFlags;
  warnings: string[];
  recommendations: string[];
}

export interface SimulationRun {
  id: number;
  run_name: string;
  description?: string;
  ensemble: string;
  simulation_method?: string | null;
  particle_insertion?: boolean | null;
  atom_style?: string | null;
  temperature_target?: number;
  pressure_target?: number;
  timestep: number;
  n_steps: number;
  total_time: number;
  engine: {
    name: string;
    version: string;
  };
  system: {
    n_atoms: number;
    composition: string;
  };
  created_at: string;
  // Data completeness fields
  completeness_score?: number | null;
  missing_data?: string[];
  data_quality_flags?: DataQualityFlags;
  // HPC fields
  slurm_job_id?: string | null;
  compute_node?: string | null;
  // Method details (returned by GET /runs/{id})
  integrator?: string | null;
  thermostat?: string | null;
  barostat?: string | null;
  coulomb_method?: string | null;
  cutoff_coulomb?: number | null;
  cutoff_vdw?: number | null;
  // Unit system, and the σ/τ mapping for reduced units.
  units?: string | null;
  lj_length_nm?: number | null;
  lj_time_ps?: number | null;
  time_is_manual?: boolean;
  /** 'simulation' (renderable) or 'inputs' (a bundle to read). */
  entry_kind?: string | null;
  /** How many artifacts of each kind the run holds, keyed by type. */
  artifact_counts?: Record<string, number>;
  // Organisation: the project and campaign a run belongs to, plus its labels.
  project_id?: number | null;
  project_name?: string | null;
  group_id?: number | null;
  group_name?: string | null;
  tags?: string[];
}

/** Fields PATCH /runs/{id} accepts; anything else is rejected with 422. */
export interface RunUpdate {
  run_name?: string;
  description?: string;
  simulation_method?: string;
  ensemble?: string;
  atom_style?: string;
  integrator?: string;
  thermostat?: string;
  barostat?: string;
  coulomb_method?: string;
  temperature_target?: number;
  pressure_target?: number;
  timestep?: number;
  n_steps?: number;
  total_time?: number;
  cutoff_coulomb?: number;
  cutoff_vdw?: number;
  slurm_job_id?: string;
  compute_node?: string;
  units?: string;
  lj_length_nm?: number;
  lj_time_ps?: number;
}

export interface Artifact {
  id: number;
  simulation_run_id: number;
  artifact_type: string;
  file_name: string;
  file_path: string;
  original_path: string;
  checksum_sha256: string;
  file_size_bytes: number;
  frame_count?: number;
  output_frequency?: number;
  trajectory_metadata?: {
    format: string;
    n_atoms: number;
    n_frames: number;
    time_step: number;
  };
}

export interface Observable {
  id: number;
  simulation_run_id: number;
  observable_type: string;
  time_series: number[];
  values: number[];
  units: string;
  metadata?: Record<string, unknown>;
}

export interface RunFilters {
  project_id?: number;
  project_name?: string;
  ensemble?: string;
  min_temperature?: number;
  max_temperature?: number;
  min_pressure?: number;
  max_pressure?: number;
  engine_name?: string;
  composition?: string;
  tags?: string[];
  min_completeness?: number;
  max_completeness?: number;
  has_trajectory?: boolean;
  has_topology?: boolean;
  slurm_job_id?: string;
  search?: string;
  limit?: number;
  offset?: number;
}

export interface RunListResponse {
  runs: SimulationRun[];
  total: number;
  limit: number;
  offset: number;
}

export interface TrajectoryFrame {
  index: number;
  time: number;
  positions: Float32Array;
}

export interface RepresentationType {
  value: string;
  label: string;
  description: string;
}

export const REPRESENTATION_TYPES: RepresentationType[] = [
  { value: 'ball+stick', label: 'Ball & Stick', description: 'Classic ball and stick model' },
  { value: 'cartoon', label: 'Cartoon', description: 'Cartoon representation for proteins' },
  { value: 'surface', label: 'Surface', description: 'Molecular surface' },
  { value: 'spacefill', label: 'Spacefill', description: 'Van der Waals spheres' },
  { value: 'licorice', label: 'Licorice', description: 'Stick model' },
  { value: 'line', label: 'Line', description: 'Simple line representation' },
  { value: 'point', label: 'Point', description: 'Point cloud' },
];

export interface MeasurementTool {
  type: 'distance' | 'angle' | 'dihedral';
  atoms: number[];
  value: number;
  label: string;
}

export interface UploadMetadata {
  projectName: string;
  runName: string;
  description?: string;
  atomStyle?: string;  // LAMMPS atom style (required for LAMMPS trajectories)
  simulationMethod?: string;  // Simulation method (ATOMISTIC, H_ADRESS)
  ensemble?: string;  // Ensemble type (NVE, NVT, NPT, etc.)
  temperatureTarget?: number;  // Target temperature in Kelvin
  pressureTarget?: number;  // Target pressure in atmospheres
  slurmJobId?: string;
  computeNode?: string;
}

export interface ValidationInfo {
  warnings: string[];
  recommendations: string[];
}

export interface UploadResponse {
  run_id: number;
  status: string;
  message: string;
  files_count?: number;
  total_size_mb?: number;
  engine?: string;
  validation?: ValidationInfo;
}

export interface UpdateRunRequest {
  run_name?: string;
  description?: string;
}

export interface UpdateRunResponse {
  id: number;
  run_name: string;
  description: string;
  message: string;
}

export interface DeleteRunResponse {
  id: number;
  status: string;
  message: string;
}

export interface ProjectLink {
  id: number;
  project_id: number;
  link_type: string;
  label: string;
  url: string;
  created_at: string | null;
}
