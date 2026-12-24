# Formal Grounded Participant Workflow Gate

## Overview
The `grounded_participants_v1` policy enforces an executable verification gate across all analysis and export stages:

1. **Visual Association & Tool Query Verification**: Model outputs are verified against raw video tracks and querying receipts (`read_tracks`, `read_tracks_at_times`). No fabricated track IDs or numeric-classifier behavior substitutions are permitted.
2. **Scoped Completion at Refinement**: Discovery candidates with unresolved participants may be grounded during `event_refine` upon track verification. Genuinely fixed prior IDs cannot be silently rewritten.
3. **Pending Persistence**: Unresolved candidates persist as pending with clear notes and are excluded from qualified sample folders, qualified clip counts, and the target 50 count.
4. **Partial Archive Status**: Output packages with pending items are explicitly marked `partial`, preventing tasks with pending items from claiming full success.
