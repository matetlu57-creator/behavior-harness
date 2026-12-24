export type GraphNodeType =
  | "prepare_evidence"
  | "identity_repair"
  | "identity_review"
  | "commit_identity"
  | "behavior_detect"
  | "event_refine"
  | "export_files"
  | "finish_scope"
  | "local_check"
  | "human_review"
  | "output_audit"
  | "human_event_review"
  | "publish_training_dataset"
  | "video_understand"
  | "deliver_archive";

export type GraphNode = { id: string; type: GraphNodeType; label: string };
export type GraphCondition = "always" | "candidates" | "no_candidates";
export type GraphEdge = {
  source: string;
  target: string;
  condition: GraphCondition;
};
export type GraphLimits = {
  calls_per_chunk: number;
  tool_calls_per_stage: number;
  evidence_rounds: number;
  context_bytes: number;
  model_read_timeout_seconds: number;
};
export type GraphConfig = {
  name: string;
  identity_policy?: "repair" | "preserve_visual_ids";
  nodes: GraphNode[];
  edges: GraphEdge[];
  prompts: GraphPrompts;
  model_prompting?: ModelPrompting;
  export_profile?: "dataset_review_v1" | "dataset_review_v2";
  output_layout?: "behavior_clip_folders_v1";
  evidence_mode?: "whole_video_v1";
  evidence_style?: "original_pixels";
  json_access?: "gemini_tools_v1";
  execution_policy?: "completion_driven_v1";
  video_context_policy?: "shared_video_summary_v1";
  delivery_policy?: "gemini_tools_archive_v1";
  video_context_prompts?: Record<
    "video_understand" | "context_compress" | "deliver_archive",
    string
  >;
  clip_overlap_policy?: "same_behavior_shared_id_v1";
  limits: GraphLimits;
};
export type GraphConfiguration = {
  revision: number;
  sha256: string;
  content: GraphConfig;
  registry: { type: GraphNodeType; label: string; description: string }[];
  offline_only: true;
};
export type GraphValidation = {
  valid: true;
  sha256: string;
  nodes: number;
  edges: number;
  compiled_nodes: string[];
};
export type GraphArtifact = {
  id: string;
  behavior_name: string;
  start_seconds: number;
  end_seconds: number;
  duration_seconds: number;
  status: string;
  summary: string;
};
export type ProviderFailure = {
  origin: "google_interactions" | "gcs_metadata";
  interaction_id: string | null;
  status: string;
  errors: { code: string | number; message: string }[];
  call_id: string;
  request_sha256: string | null;
  response_sha256: string | null;
  billing_state: "known" | "unknown" | "not_dispatched";
};
export type AgentDiagnosis = {
  state: "pending" | "running" | "completed" | "failed" | "preflight_pending";
  model?: string;
  action?: string | null;
  diagnosis?: string | null;
  recovery_status?: string;
  recovery_error?: string;
  source?: {
    call_id?: string;
    interaction_id?: string;
    request_sha256?: string;
    response_sha256?: string;
  };
  requires_user_action?: boolean;
};
export type AgentDiagnosticScope = {
  input:
    "sanitized_failure_text_only" | "sanitized_failure_and_protocol_inspection";
  max_calls_per_fault: number;
  failed_request_resent: false;
  allow_when_original_cost_unknown: boolean;
};
export type OfflineGraphRun = {
  id: string;
  request_id?: string;
  execution_mode: string;
  workflow_version?: string;
  state: string;
  phase_label?: string;
  graph_digest?: string;
  graph_config_revision?: number;
  graph_model_calls?: number;
  provider_calls: number;
  error_message?: string;
  provider_failure?: ProviderFailure;
  agent_diagnosis?: AgentDiagnosis;
  artifacts: GraphArtifact[];
};
export type GraphConversation = {
  id: string;
  input: { id: string } | null;
  runs: OfflineGraphRun[];
};
export type GraphInterrupt = {
  id: string;
  value: {
    kind: string;
    message: string;
    graph_digest: string;
    prompt_sha256: string;
  };
};
export type GraphTrace = {
  provider_failure?: ProviderFailure;
  agent_diagnosis?: AgentDiagnosis;
  native_context_recovery?: {
    recovery_count: number;
    native_state_preserved: false;
  };
  initial_video_context?: { sha256: string };
  context_compressions?: number;
  context_summary?: { summary: string; open_questions: string[] };
  video_understanding?: {
    scene_summary: string;
    visible_subjects_summary: string;
    visibility_limitations: string[];
    temporal_observations: {
      start_seconds: number;
      end_seconds: number;
      description: string;
    }[];
  };
  clip_overlap_audit?: {
    status: "conflict" | "participants_unresolved" | "verified";
    selection_count: number;
    conflicts: unknown[];
    unresolved_participants: string[];
  };
  run_id: string;
  graph_digest: string;
  config_revision: number;
  state: string;
  next: string[];
  node_labels?: Record<string, string>;
  interrupts: GraphInterrupt[];
  nodes: {
    node: string;
    scope: string;
    round: number;
    status: string;
    created_at: string;
  }[];
  model_calls: {
    stage: string;
    state: string;
    request_sha256: string;
    rendered_system_sha256: string;
  }[];
  cloud_calls: number;
  billed_usd: number | null;
  token_usage?: {
    estimated_cost_usd: number | null;
    totals: Record<string, number | null>;
    calls: {
      call_id: string;
      ordinal: number;
      stage: string;
      prompt_tokens: number | null;
      output_tokens: number | null;
      thought_tokens: number | null;
      raw_usage?: {
        thoughtsTokenCount?: number;
        total_thought_tokens?: number;
      };
      tool_prompt_tokens: number | null;
      total_tokens: number | null;
      estimated_cost_usd: number | null;
    }[];
  };
  compiled: {
    nodes: string[];
    edges: { source: string; target: string; condition?: string }[];
  };
};
export type FrozenGraphRequest = {
  text: string;
  expected_config_revision: number;
  request_id: string;
};
import type { Behavior } from "./types";

export type PromptBaseModel = "gemini-3.8-flash" | "gemini-4-argon";
export type GraphPrompts = {
  system: string;
  stages: Record<string, string> & { fault_diagnose?: string };
};
export type ModelPromptProfile = GraphPrompts & {
  behaviors: Record<string, Behavior>;
};
export type ModelPrompting = {
  base_model: PromptBaseModel;
  profiles: Record<PromptBaseModel, ModelPromptProfile>;
};
