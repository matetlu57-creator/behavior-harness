export type Version<T> = {
  kind: string;
  entity_id: string;
  version: number;
  content: T;
  created_at: string;
};
export type BehaviorPromptText = { detect: string; refine: string };
export type Behavior = {
  behavior_id: string;
  display_name: string;
  definition: string;
  scope: string;
  definition_status: string;
  required_evidence: string[];
  exclusions: string[];
  onset_rule: string;
  offset_rule: string;
  roles?: { role_key: string; role_name: string }[];
  participant_count?: { min: number | null; max: number | null } | null;
  clip_duration_s?: number | null;
  min_duration_s?: number | null;
  min_duration_operator?: "gt" | "gte";
  behavior_prompts?: BehaviorPromptText | null;
  [key: string]: unknown;
};
export type Workflow = {
  nodes: {
    id: string;
    type: string;
    position: { x: number; y: number };
    settings: Record<string, unknown>;
  }[];
  edges: { source: string; outcome: string; target: string }[];
  limits: Record<string, number>;
  [key: string]: unknown;
};
export type BehaviorPreset = {
  id: string;
  category: string;
  summary: string;
  distinction: string;
  participant_rule: string;
  content: Behavior;
};
export type Registry = {
  type: string;
  kind: string;
  label: string;
  outcomes: string[];
  system_required: boolean;
};
export type Bootstrap = {
  prompts: Version<string>[];
  workflow: Version<Workflow>;
  behavior: Version<Behavior>;
  behavior_presets: BehaviorPreset[];
  saved_behaviors: Version<Behavior>[];
  behavior_prompt_defaults: Record<string, BehaviorPromptText>;
  registry: Registry[];
  variables: Record<string, string>;
};
export type Project = {
  id: string;
  name: string;
  mode: "mock" | "offline";
  created_at: string;
};
export type InputReport = {
  id: string;
  files: { name: string; bytes: number; sha256: string; path: string }[];
  valid: boolean;
  warnings: string[];
  video_available: boolean;
  media_verified: boolean;
  frame_count: number | null;
  observations: number;
  coordinate_system: string;
  is_reference_sample: boolean;
  input_complete?: boolean;
  missing_required_files?: string[];
  video_binding_verified?: boolean;
  track_format?: "legacy" | "yolo_pose" | "mixed" | null;
  declared_clip?: Record<string, string | number | null>;
  identity_semantics?: string;
  visual_track_ids?: number[];
};
export type Job = {
  id: string;
  project_id: string;
  state: string;
  step: number;
  simulated_usd: number;
  actual_usd: number;
  coverage_seconds: number;
  created_at: string;
  updated_at: string;
  snapshot: {
    budget_usd: number;
    target_behavior_id: string;
    workflow: Version<Workflow>;
    behavior: Version<Behavior>;
    prompts: Version<string>[];
    prompt_composition?: {
      behavior_id: string;
      behavior_version: number;
      stages: { stage_id: string; template_version: number; sha256: string }[];
      provider_called: false;
    };
  };
};
export type JobLog = {
  seq: number;
  node: string;
  message: string;
  created_at: string;
};
export type Health = {
  status: string;
  version: string;
  database: string;
  worker_alive: boolean;
  ffmpeg: boolean;
  ffprobe: boolean;
  live_enabled: boolean;
};
export type ClipBundle = {
  id: string;
  input_id: string;
  behavior_id: string;
  status: string;
  frame_count: number;
  fps: number;
  start_frame: number;
  end_frame: number;
  created_at: string;
  files: { name: string; bytes: number; sha256: string }[];
  notes: string[];
  participant_count?: {
    selected_count: number;
    rule: { min: number | null; max: number | null };
    rule_checked: boolean;
    count_basis: string;
  };
  behavior_snapshot?: Version<Behavior> | null;
  selection?: {
    mode: "seconds" | "frames";
    requested: { start: number; end: number };
    actual: {
      start_frame: number;
      end_frame: number;
      start_seconds: number;
      end_seconds: number;
      duration_seconds: number;
      fps: number;
    };
  };
  download_url: string;
  recovery_url?: string;
};
export type FileTransport = {
  configured: boolean;
  state: string;
  project_id?: string;
  model?: string;
  bucket_name?: string;
  route?: string;
  lifecycle_delete_days?: number;
  private_bucket_verified?: boolean;
  cloud_access_verified?: boolean;
  application_live_enabled: boolean;
};
export const states: Record<string, string> = {
  queued: "排队中",
  running: "演练运行中",
  paused: "已暂停",
  budget_paused: "模拟上限暂停",
  cancelled: "已取消",
  completed_mock: "演练完成 · 真实分析未决",
};
