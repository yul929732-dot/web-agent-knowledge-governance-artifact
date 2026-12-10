"""只包装上下文；提示、裁剪、解析、历史均由锁定GenericAgent执行。"""

from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from agentlab.agents.dynamic_prompting import GoalInstructions
from agentlab.agents.generic_agent.generic_agent import GenericAgent, GenericAgentArgs

from web_agent_governance.contracts import KnowledgeSelection, KnowledgeVersion
from web_agent_governance.knowledge import render_knowledge


class TraceGenericAgent(GenericAgent):
    def __init__(
        self,
        *,
        snapshot: dict[str, Any] | None,
        selected: bool,
        injected: bool | None = None,
        **kwargs: Any,
    ) -> None:
        self.trace_step = 0
        super().__init__(**kwargs)
        self.chat_llm.knowledge = KnowledgeVersion.model_validate(snapshot) if snapshot else None
        actual_injection = selected if injected is None else injected
        self.chat_llm.selection = KnowledgeSelection(
            available=snapshot is not None, selected=selected, injected=actual_injection
        )

    def reset(self, seed: int | None = None) -> None:
        self.trace_step = 0
        if hasattr(self, "chat_llm"):
            self.chat_llm.set_context(None)
        super().reset(seed=seed)

    def get_action(self, obs: dict[str, Any]) -> Any:
        step = self.trace_step
        self.trace_step += 1
        source = None
        goals = obs.get("goal_object")
        if (
            not self.flags.enable_chat
            and isinstance(goals, (list, tuple))
            and all(isinstance(p, dict) and p.get("type") == "text" for p in goals)
        ):
            prefix = GoalInstructions([]).prompt[0]
            source = dict(
                message_index=1,
                text_part_index=1 + len(goals),
                prefix=prefix,
                goal_parts=deepcopy(list(goals)),
            )
        self.chat_llm.set_context(dict(step_id=step, source=source))
        try:
            return super().get_action(obs)
        finally:
            self.chat_llm.set_context(None)


@dataclass
class TraceGenericAgentArgs(GenericAgentArgs):
    snapshot: dict[str, Any] | None = None
    selected: bool = False
    injected: bool | None = None

    def make_agent(self) -> TraceGenericAgent:
        snapshot = KnowledgeVersion.model_validate(self.snapshot) if self.snapshot else None
        flags = deepcopy(self.flags)
        injected = self.selected if self.injected is None else self.injected
        if flags.extra_instructions is not None or flags.enable_chat:
            raise ValueError(
                "Knowledge tracing requires goal mode without existing extra instructions"
            )
        if injected:
            if not self.selected:
                raise ValueError("Injected knowledge must be selected")
            if snapshot is None:
                raise ValueError("Injected knowledge requires snapshot")
            flags.extra_instructions = render_knowledge(snapshot)
        return TraceGenericAgent(
            chat_model_args=self.chat_model_args,
            flags=flags,
            max_retry=self.max_retry,
            snapshot=snapshot.model_dump() if snapshot else None,
            selected=self.selected,
            injected=injected,
        )
