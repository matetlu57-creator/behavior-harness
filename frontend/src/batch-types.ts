export type BatchIndex = { id: string; name: string; revision: number };
export type BatchArtifact = {
  id: string;
  behavior_name: string;
  start_seconds: number;
  end_seconds: number;
  preview_url: string;
  download_url: string;
};
export type BatchRun = {
  id: string;
  item_id: string;
  conversation_id: string;
  state: string;
  phase_label: string;
  graph_model_calls: number;
  error_message?: string;
  artifacts: BatchArtifact[];
};
export type BatchRound = {
  id: string;
  phase: "sample" | "scale";
  status: string;
  results_sha256: string;
  runs: BatchRun[];
};
export type Batch = BatchIndex & {
  project_id: string;
  items: {
    id: string;
    input_id: string;
    label: string;
    kind: string;
    warnings: string[];
  }[];
  plan: null | {
    sha256: string;
    text: string;
    mode: "offline_fixture" | "vertex_batch";
    sample_item_ids: string[];
    graph_digest: string;
    graph_revision: number;
    prompt_sha256: string;
    budget_usd: number;
    max_generation_calls: number | null;
    sample_max_generation_calls: number | null;
    behavior_names: string[];
    scope: {
      item_id: string;
      label: string;
      start_seconds: number;
      end_seconds: number;
      chunk_count: number;
      max_generation_calls: number | null;
    }[];
  };
  rounds: BatchRound[];
  acceptances: {
    plan_sha256: string;
    results_sha256: string;
    decision: string;
    execution_mode: string;
    note: string;
  }[];
  jobs: {
    id: string;
    stage: string;
    state: string;
    row_count: number;
    input_sha256: string;
    output_sha256?: string;
  }[];
  capabilities: { cloud_execution_enabled: boolean; blocking_reason: string };
  actual_cloud_calls: number;
  actual_model_usd: number;
  cancel_requested: boolean;
};
