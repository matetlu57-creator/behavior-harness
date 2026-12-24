import type { Behavior } from "./types";

export function newCustomBehavior(): Behavior {
  return {
    schema_version: "2.0",
    behavior_id: "",
    display_name: "",
    definition: "",
    scope: "all_relevant_participants",
    definition_status: "user_custom_unvalidated",
    required_evidence: [],
    exclusions: [],
    onset_rule: "",
    offset_rule: "",
    roles: [{ role_key: "participant", role_name: "参与者" }],
    participant_rule: "",
    participant_count: { min: null, max: null },
    clip_duration_s: null,
    min_duration_s: null,
    merge_gap_s: null,
    context_before_s: null,
    context_after_s: null,
    uncertain_policy: "request_evidence_or_unresolved",
    notes: "用户自定义草案；发布与数量校验不代表行为或生物学身份已验证。",
  };
}

export function participantCountLabel(behavior: Behavior): string {
  const rule = behavior.participant_count;
  if (rule?.min == null) return "数量未设定";
  if (rule.max == null) return `至少 ${rule.min} 只`;
  return rule.min === rule.max
    ? `固定 ${rule.min} 只`
    : `${rule.min}–${rule.max} 只`;
}

export function formatSeconds(value: number): string {
  return value.toFixed(6).replace(/\.?0+$/, "") || "0";
}
