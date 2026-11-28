/** Wire types for the Meld Sandbox REST API (`docs/api.md`). */

/** Lifecycle states reported in `observed_state`. */
export type EnvironmentState =
  | "creating"
  | "running"
  | "paused"
  | "stopped"
  | "archived"
  | "deleted"
  | "failed"
  | (string & {});

/** Lifecycle actions accepted by `POST /v1/environments/{id}/actions/{action}`. */
export type EnvironmentAction = "start" | "stop" | "pause" | "resume" | "archive" | "restore-hot";

/** A secret delivered to the guest as a `0400` file on tmpfs. */
export interface SecretMount {
  /** Organization secret name. */
  name: string;
  /** Guest path; defaults to `/run/secrets/<name>`. */
  path?: string;
}

/** A volume mounted into an environment. */
export interface VolumeMount {
  /** Volume name. */
  volume: string;
  /** Guest mount path. */
  path: string;
  /** Read-only attachments see the volume as it was when the VM started. */
  read_only?: boolean;
}

/** Egress policy shared by environments and pools. */
export interface NetworkPolicy {
  /** Create the VM without a network device. */
  network_block_all?: boolean;
  /** Any non-empty list switches the VM to default-deny. */
  network_allow_cidrs?: string[];
  /** Exact names or leading `*.` wildcards; non-empty switches to default-deny. */
  network_allow_domains?: string[];
  /** Restricts TCP and UDP destination ports. */
  network_allow_ports?: number[];
}

/** Body of `POST /v1/environments`. */
export interface CreateEnvironmentSpec extends NetworkPolicy {
  name?: string;
  /** Reserved vCPUs (1–64). */
  cpu?: number;
  /** Memory in GiB. */
  memory?: number;
  /** Disk in GiB. */
  disk?: number;
  /** `name` (latest ready version) or `name:version`. Mutually exclusive with `snapshot` and `fork_from`. */
  image?: string;
  /** Cold snapshot name. */
  snapshot?: string;
  /** Source environment id for a filesystem fork. */
  fork_from?: string;
  env?: Record<string, string>;
  labels?: Record<string, string>;
  secrets?: SecretMount[];
  volumes?: VolumeMount[];
  /** Start the environment after creation (default `true`). */
  start?: boolean;
  /** Seconds of inactivity before the environment is stopped or archived. */
  idle_timeout?: number | null;
  /** Archive instead of stop when `idle_timeout` expires. */
  auto_archive?: boolean;
}

/** Environment capabilities as reported by the control plane. */
export interface EnvironmentCapabilities {
  pause: boolean;
  hot_snapshot: boolean;
  fork_processes: boolean;
  cold_snapshot: boolean;
  archive: boolean;
}

/** Environment object returned by the API. */
export interface EnvironmentData extends NetworkPolicy {
  id: string;
  name: string | null;
  runner_id: string | null;
  desired_state: EnvironmentState;
  observed_state: EnvironmentState;
  cpu: number;
  memory: number;
  disk: number;
  image?: string | null;
  image_id?: string | null;
  layers: string[];
  labels?: Record<string, string>;
  secrets?: string[];
  volumes?: Array<VolumeMount & { volume_id?: string }>;
  idle_timeout: number | null;
  auto_archive: boolean;
  fork_from: string | null;
  pooled?: boolean;
  created_at: number;
  updated_at: number;
  last_activity: number;
  error: string | null;
  capabilities?: EnvironmentCapabilities;
  [key: string]: unknown;
}

/** Filters for `GET /v1/environments`. */
export interface ListEnvironmentsOptions {
  /** Every label must match. */
  labels?: Record<string, string>;
  state?: EnvironmentState;
  limit?: number;
  cursor?: string;
}

/** Body of `PATCH /v1/environments/{id}`. */
export interface UpdateEnvironment {
  /** Replaces the whole label map. */
  labels?: Record<string, string>;
  idle_timeout?: number | null;
  auto_archive?: boolean;
}

/** Result of `process/execute` and `process/code_run`. */
export interface ExecResult {
  exit_code: number;
  result: string;
  stdout: string;
  stderr: string;
  timed_out: boolean;
  duration: number;
  [key: string]: unknown;
}

export interface ExecOptions {
  cwd?: string | null;
  env?: Record<string, string>;
  /** Seconds. */
  timeout?: number | null;
}

export interface RunCodeOptions extends ExecOptions {
  argv?: string[];
}

/** A background command started in the guest. */
export interface CommandInfo {
  id: string;
  command?: string;
  status: "running" | "exited" | (string & {});
  exit_code?: number | null;
  [key: string]: unknown;
}

/** Directory entry or file metadata from the toolbox. */
export interface FileInfo {
  name: string;
  path?: string;
  is_dir?: boolean;
  size?: number;
  mode?: string;
  mod_time?: number;
  [key: string]: unknown;
}

export interface Snapshot {
  id: string;
  name: string;
  environment_id: string;
  size: number | null;
  layers: string[];
  created_at: number;
}

export interface Task {
  id: string;
  environment_id: string;
  kind: string;
  status: "running" | "succeeded" | "failed" | "timed_out" | "error" | (string & {});
  request: Record<string, unknown>;
  result: Record<string, unknown> | null;
  created_at: number;
  started_at: number | null;
  finished_at: number | null;
  [key: string]: unknown;
}

export interface CreatePreviewOptions {
  /** Seconds, at most 7 days (default 3600). */
  expires_in?: number;
  /** A public link needs no token once created. */
  public?: boolean;
}

export interface Preview {
  id: string;
  port: number;
  url?: string;
  /** Present only in the creation response. */
  token?: string;
  expires_at: number;
  public: boolean;
  [key: string]: unknown;
}

/** One declarative image build step. */
export type ImageStep =
  | { run: string }
  | { env: Record<string, string> }
  | { workdir: string };

export interface RegistryAuth {
  username: string;
  password: string;
}

/** Body of `POST /v1/images`; give either `base` (+ `steps`) or `dockerfile`. */
export interface CreateImageSpec {
  name: string;
  base?: string;
  steps?: ImageStep[];
  /** Declarative Dockerfile subset (no `COPY`/`ADD`). */
  dockerfile?: string;
  /** Used for the build only; never stored. */
  registry_auth?: RegistryAuth;
  /** Build disk in GiB. */
  disk?: number;
}

export interface ImageConfig {
  env?: Record<string, string> | string[];
  workdir?: string | null;
  entrypoint?: string[] | null;
  cmd?: string[] | null;
  user?: string | null;
}

export interface ImageVersion {
  id: string;
  name: string;
  version: number;
  state: "building" | "ready" | "failed" | (string & {});
  source?: unknown;
  steps?: ImageStep[];
  size: number | null;
  digest: string | null;
  error: string | null;
  config?: ImageConfig | null;
  runner_id?: string | null;
  created_at: number;
  [key: string]: unknown;
}

export interface Volume {
  id: string;
  name: string;
  size: number;
  runner_id?: string | null;
  created_at: number;
  attachments?: Array<{ environment_id: string; path: string; read_only: boolean }>;
  [key: string]: unknown;
}

export interface SecretInfo {
  name: string;
  created_at: number;
  updated_at: number;
}

/** Body of `PUT /v1/pools/{name}`. */
export interface PoolSpec extends NetworkPolicy {
  count: number;
  cpu: number;
  memory: number;
  disk: number;
  image?: string;
}

export interface Pool {
  name: string;
  count: number;
  spec: Omit<PoolSpec, "count">;
  /** Available members per runner id. */
  available: Record<string, number>;
  [key: string]: unknown;
}

export interface Me {
  org_id: string;
  auth: string;
  scopes: string[];
}
