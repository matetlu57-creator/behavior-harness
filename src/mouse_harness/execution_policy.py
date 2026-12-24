"""Frozen execution policy; legacy snapshots keep their numeric call limits."""

COMPLETION_DRIVEN = "completion_driven_v1"


def completion_driven(plan):
    return plan.get("execution_policy") == COMPLETION_DRIVEN


def call_limit_reached(plan, total, in_scope):
    return not completion_driven(plan) and (
        total >= plan["max_generation_calls"] or in_scope >= plan["workflow"]["limits"]["calls_per_chunk"]
    )


def invoke_checkpointed(graph, value, config, plan):
    """Continue native LangGraph checkpoint segments without a business call ceiling."""
    from langgraph.errors import GraphRecursionError

    while True:
        try:
            return graph.invoke(value, config)
        except GraphRecursionError:
            if not completion_driven(plan):
                raise
            # The graph keeps its next task, cursor and receipts in SqliteSaver.
            # Transport/unknown errors are deliberately not handled here.
            value = None
            # A historical ID selects only the first segment. Subsequent segments
            # must load the new head, or replay would restart the same checkpoint.
            if "checkpoint_id" in config.get("configurable", {}):
                config = {
                    **config,
                    "configurable": {k: v for k, v in config["configurable"].items() if k != "checkpoint_id"},
                }
