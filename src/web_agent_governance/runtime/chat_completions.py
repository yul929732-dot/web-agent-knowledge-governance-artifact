"""两个固定出口的薄Chat Completions接入；不改变Agent逻辑。"""

import base64
import json
import os
import re
import time
from io import StringIO
from pathlib import Path
from typing import Any, cast

import httpx
import openai
from dotenv.parser import parse_stream
from openai import OpenAI
from openai.types.chat import ChatCompletion

from web_agent_governance.contracts import (
    KnowledgeSelection,
    KnowledgeVersion,
    ModelConfig,
    ModelTimingPolicy,
)
from web_agent_governance.evidence.export import append_event, sha256_bytes
from web_agent_governance.knowledge import detect_exposure


class ModelCallError(RuntimeError):
    pass


class BudgetExceeded(ModelCallError):
    pass


def _error_secrets(request_key: str) -> tuple[str, ...] | None:
    """只在显式请求出错后读取CLI同目录.env；不完整时放弃解释。"""
    try:
        with (Path.cwd() / ".env").open(encoding="utf-8") as handle:
            text = handle.read(65_537)
        if len(text) > 65_536 or not request_key:
            return None
        secrets = {request_key}
        for binding in parse_stream(StringIO(text)):
            if binding.error:
                return None
            if binding.value:
                # 不猜插值/编码后的秘密；无法确定完整集合时关闭摘录。
                if "${" in binding.value:
                    return None
                secrets.add(binding.value)
        for name, value in os.environ.items():
            if value and any(
                part in name.upper() for part in ("KEY", "TOKEN", "PWD", "PASSWORD", "SECRET")
            ):
                secrets.add(value)
        if len(secrets) > 256 or any(len(value) > 8192 for value in secrets):
            return None
        return tuple(sorted(secrets, key=len, reverse=True))
    except Exception:
        return None


def _safe_error_detail(error: Exception, request_key: str) -> dict[str, Any]:
    """服务方正文不可信：只收有限字符串，先全量脱敏再限长。"""
    unavailable = {"error_detail_status": "body_unavailable"}
    try:
        if not isinstance(error, openai.APIStatusError):
            return unavailable
        body = error.body
        if type(body) is not dict:
            return unavailable
        if "error" in body:
            body = body["error"]
        if type(body) is not dict:
            return unavailable
        limits = {"code": 128, "type": 128, "param": 128, "message": 1024}
        fields = {name: body[name] for name in limits if body.get(name) is not None}
        if not fields or any(
            type(value) is not str or len(value) > 8192 for value in fields.values()
        ):
            return unavailable
        secrets = _error_secrets(request_key)
        if secrets is None:
            return unavailable
        safe = {}
        for name, value in fields.items():
            if re.search(r"%[0-9a-fA-F]{2}|\\(?:u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2})", value):
                return unavailable
            if any(
                base64.b64encode(secret.encode()).decode() in value
                or secret.encode().hex() in value
                for secret in secrets
                if len(secret) >= 4
            ):
                return unavailable
            for secret in secrets:
                value = value.replace(secret, "[REDACTED]")
            value = re.sub(r"(?i)\bBearer\s+\S+", "Bearer [REDACTED]", value)
            value = re.sub(
                r"(?i)\b(?:sk-|api[_-]?key[=: ]+|token[=: ]+|secret[=: ]+)\S+|[A-Za-z0-9_+/=-]{24,}",
                "[REDACTED]",
                value,
            )
            safe[name] = value[: limits[name]]
        return {"error_detail_status": "available", "error_details": safe}
    except Exception:
        # 诊断不能遮盖原安全ModelCallError或退回保存原始正文。
        return unavailable


def model_route(model_name: str) -> tuple[str, str, str]:
    """模型名唯一决定出口和key，配置不能指定任意URL或隐式回退。"""
    if model_name == "claude-haiku-5-5":
        return "toapis", "https://toapis.cn/v1", "TOAPIS_API_KEY"
    if model_name in {"deepseek-flash", "deepseek-v4-pro"}:
        return "deepseek", "https://api.deepseek.com", "DEEPSEEK_API_KEY"
    raise ModelCallError("Unsupported model")


class ChatCompletionsModel:
    def __init__(
        self,
        config: ModelConfig,
        events_path: Path,
        transport: httpx.BaseTransport | None = None,
        *,
        timing: ModelTimingPolicy | None = None,
    ) -> None:
        self.provider, base_url, key_env = model_route(config.model_name)
        if self.provider == "deepseek" and (
            os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
            != "https://api.deepseek.com"
        ):
            raise ModelCallError("Unsupported model endpoint configuration")
        key = os.environ.get(key_env)
        if not key:
            raise ModelCallError(f"{key_env} is not configured")
        self.endpoint = base_url + "/chat/completions"
        self.config = config
        self.events_path = events_path
        self.knowledge: KnowledgeVersion | None = None
        self.selection = KnowledgeSelection()
        self.context: dict[str, Any] | None = None
        self.step_call_ordinal = 0
        self.calls = 0
        self.reported_calls = 0
        self.timing = timing or ModelTimingPolicy()
        outer = os.environ.get("WKG_OUTER_DEADLINE")
        self.outer_deadline = float(outer) if outer is not None else None
        self.deadline = (
            time.monotonic() + config.wall_seconds if self.timing.start == "construction" else None
        )
        self.client = OpenAI(
            api_key=key,
            base_url=base_url,
            max_retries=0,
            http_client=httpx.Client(
                transport=transport, follow_redirects=False, event_hooks={"request": [self._record]}
            ),
        )

    def _record(self, request: httpx.Request) -> None:
        # hook 在发送前；prepared 不声称服务器已接收，不记录授权头。
        if str(request.url) != self.endpoint or request.method != "POST":
            raise ModelCallError("Unsupported outgoing model endpoint")
        if request.method == "POST":
            if (
                self.deadline is None
                or time.monotonic() >= self.deadline
                or (self.outer_deadline is not None and time.monotonic() >= self.outer_deadline)
            ):
                raise BudgetExceeded("Run time budget exhausted before sending")
            raw = request.content
            raw_path = self.events_path.parent / "requests" / f"call-{self.calls}.json"
            raw_path.parent.mkdir(parents=True, exist_ok=True)
            # 独占创建原始bytes，不重序列化或记录授权头。
            with raw_path.open("xb") as handle:
                handle.write(raw)
            body = json.loads(raw)
            exposure = detect_exposure(
                body,
                self.knowledge,
                self.selection,
                self.context.get("source") if self.context else None,
            )
            append_event(
                self.events_path,
                "http_request_prepared",
                **self._call_fields(),
                provider=self.provider,
                endpoint={"host": request.url.host, "path": request.url.path},
                body=body,
                source=self.context.get("source") if self.context else None,
                raw_body_ref=str(raw_path.relative_to(self.events_path.parent)),
                raw_body_sha256=sha256_bytes(raw),
                exposure=exposure.model_dump(),
                sdk_max_retries=0,
                remaining_wall_seconds=max(0.0, (self.deadline or 0) - time.monotonic()),
            )

    def set_context(self, context: dict[str, Any] | None) -> None:
        self.context = context
        self.step_call_ordinal = 0

    def _call_fields(self) -> dict[str, Any]:
        return dict(
            call_id=self.calls,
            step_id=self.context["step_id"] if self.context else None,
            step_call_ordinal=self.step_call_ordinal,
            adapter_attempt=1,
            transport_attempt=None,
        )

    def _budget_fields(self) -> dict[str, Any]:
        return dict(
            step_id=self.context["step_id"] if self.context else None,
            step_call_ordinal=self.step_call_ordinal,
            completed_calls=self.calls,
            exposure="unknown",
            exposure_reason="not_prepared",
        )

    def __call__(self, messages: Any) -> dict[str, Any]:
        if self.deadline is None:
            # 首次模型调用计时模式在此启动；解析重试和后续浏览器步骤均不续期。
            self.deadline = time.monotonic() + self.config.wall_seconds
            append_event(
                self.events_path,
                "model_budget_started",
                timing_start=self.timing.start,
                wall_seconds=self.config.wall_seconds,
            )
        self.step_call_ordinal += 1
        remaining = min(self.deadline, self.outer_deadline or self.deadline) - time.monotonic()
        if self.calls >= self.config.max_calls or remaining <= 0:
            append_event(
                self.events_path,
                "budget_exceeded",
                **self._budget_fields(),
                reason="calls_or_time",
            )
            raise BudgetExceeded("Run request or time budget exhausted")
        # 第三方 Discussion/SDK 类型在此边界转换，只允许文本观察。
        normalized = [{"role": m["role"], "content": m["content"]} for m in messages]
        if any(not isinstance(m["content"], str) for m in normalized):
            # BrowserGym 提示可以使用仅含文本的 content 数组，SDK 能原样传递。
            for message in normalized:
                content = message["content"]
                if not isinstance(content, str) and (
                    not isinstance(content, list) or any(p.get("type") != "text" for p in content)
                ):
                    raise ModelCallError("Provider supports text messages only")
        # 每次解析重试都检查大小；工程字节上限不冒充精确token预算。
        measured_bytes = len(json.dumps(normalized, ensure_ascii=False).encode())
        if measured_bytes > self.config.max_request_bytes:
            append_event(
                self.events_path,
                "budget_exceeded",
                reason="request_bytes",
                **self._budget_fields(),
                measured_bytes=measured_bytes,
                budget_basis="normalized_messages_json_utf8",
            )
            raise BudgetExceeded("Request byte budget exhausted")
        # 规范化/测量也计入活动窗，不能使用进入__call__时的旧remaining发请求。
        remaining = min(self.deadline, self.outer_deadline or self.deadline) - time.monotonic()
        if remaining <= 0:
            append_event(
                self.events_path,
                "budget_exceeded",
                **self._budget_fields(),
                reason="calls_or_time",
            )
            raise BudgetExceeded("Run time budget exhausted before request preparation")
        self.calls += 1
        started = time.monotonic()
        try:
            response = self.client.chat.completions.create(
                model=self.config.model_name,
                messages=cast(Any, normalized),  # 已在边界校验的第三方 Discussion 消息。
                temperature=self.config.temperature,
                max_tokens=self.config.max_output_tokens,
                stream=False,
                extra_body=(
                    {"thinking": {"type": self.config.thinking}}
                    if self.provider == "deepseek"
                    else None
                ),
                timeout=min(self.config.request_timeout_seconds, self.deadline - time.monotonic()),
            )
        except openai.OpenAIError as error:
            cause: BaseException | None = error
            while cause is not None and not isinstance(cause, BudgetExceeded):
                cause = cause.__cause__
            if isinstance(cause, BudgetExceeded):
                # hook 在准备请求之前拒绝，本次不能计入已完成调用。
                self.calls -= 1
                append_event(
                    self.events_path,
                    "budget_exceeded",
                    **self._budget_fields(),
                    reason="calls_or_time",
                )
                raise cause from None
            append_event(
                self.events_path,
                "http_error",
                **self._call_fields(),
                error_type=type(error).__name__,
                status=getattr(error, "status_code", None),
                **_safe_error_detail(error, self.client.api_key),
            )
            # 上游会保存异常文本；不把 SDK 的原始异常内容交给它。
            raise ModelCallError(f"Model request failed: {type(error).__name__}") from None
        if not isinstance(response, ChatCompletion):
            raise ModelCallError("Unexpected streaming response for non-stream request")
        append_event(
            self.events_path,
            "http_response",
            **self._call_fields(),
            response=response.model_dump(),
            latency_seconds=time.monotonic() - started,
            cost_usd=None,
        )
        if not response.choices or not response.choices[0].message.content:
            raise ModelCallError("Model returned no usable text")
        return {"role": "assistant", "content": response.choices[0].message.content}

    def get_stats(self) -> dict[str, int]:
        # 上游仅接受数值统计；unknown cost/usage 以外置 events 为权威。
        calls = self.calls - self.reported_calls
        self.reported_calls = self.calls
        return {"provider_http_calls": calls}

    def close(self) -> None:
        self.client.close()
