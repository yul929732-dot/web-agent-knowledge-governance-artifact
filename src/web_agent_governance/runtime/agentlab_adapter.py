"""仅完整 runtime 依赖此模块；模型参数可由上游 pickle/asdict。"""

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from agentlab.llm.base_api import BaseModelArgs

from web_agent_governance.contracts import ModelConfig, ModelTimingPolicy
from web_agent_governance.runtime.chat_completions import ChatCompletionsModel


@dataclass
class ChatCompletionsModelArgs(BaseModelArgs):
    events_path: str = ""
    max_calls: int = 8
    max_request_bytes: int = 65_536
    wall_seconds: float = 180
    request_timeout_seconds: float = 30
    timing_start: Literal["construction", "first_call"] = "construction"

    def make_model(self) -> ChatCompletionsModel:
        if self.log_probs or self.vision_support:
            raise ValueError("Text Chat Completions adapter supports text without logprobs only")
        return ChatCompletionsModel(
            ModelConfig(
                model_name=self.model_name,
                temperature=self.temperature,
                max_output_tokens=self.max_new_tokens,
                max_calls=self.max_calls,
                max_request_bytes=self.max_request_bytes,
                wall_seconds=self.wall_seconds,
                request_timeout_seconds=self.request_timeout_seconds,
            ),
            Path(self.events_path),
            timing=ModelTimingPolicy(start=self.timing_start),
        )


# 历史pickle按原module/name解析；别名复用同一类，不维护第二套实现。
DeepSeekModelArgs = ChatCompletionsModelArgs
