"""显式离线MockTransport，经真实entry/supervisor/BrowserGym执行。"""

import os
from pathlib import Path

import httpx
import tiktoken
from agentlab.llm import llm_utils

from web_agent_governance.contracts import ModelConfig
from web_agent_governance.runtime.agentlab_adapter import DeepSeekModelArgs
from web_agent_governance.runtime.deepseek import DeepSeekChatModel
from web_agent_governance.runtime.entry import main

os.environ["DEEPSEEK_API_KEY"] = "offline-placeholder"
tiktoken.encoding_for_model("gpt-4")
llm_utils.get_tokenizer = lambda name="gpt-4": tiktoken.encoding_for_model("gpt-4")


def respond(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        json=dict(
            id="offline-fixed",
            object="chat.completion",
            created=1,
            model="offline-fixed",
            usage=None,
            choices=[
                dict(
                    index=0,
                    finish_reason="stop",
                    message=dict(role="assistant", content="<action>click('5')</action>"),
                )
            ],
        ),
    )


def make_model(args: DeepSeekModelArgs) -> DeepSeekChatModel:
    return DeepSeekChatModel(ModelConfig(), Path(args.events_path), httpx.MockTransport(respond))


DeepSeekModelArgs.make_model = make_model
raise SystemExit(main())
