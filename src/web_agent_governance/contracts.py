"""首轮模型参数与工程预算；不接受密钥作为可导出配置。"""

from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class ModelConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    model_name: Literal["deepseek-flash", "deepseek-v4-pro", "claude-haiku-5-5"] = "deepseek-flash"
    thinking: Literal["disabled"] = "disabled"
    temperature: float = Field(default=0, ge=0, le=2)
    max_input_tokens: int = Field(
        default=16_384,
        ge=1024,
        le=16_384,
        strict=True,
        exclude_if=lambda value: value == 16_384,
    )
    max_output_tokens: int = Field(default=512, ge=1, le=2048)
    request_timeout_seconds: float = Field(default=30, gt=0, le=30)
    max_calls: int = Field(default=8, ge=1, le=36)
    max_request_bytes: int = Field(default=65_536, ge=1024, le=65_536)
    wall_seconds: float = Field(default=180, gt=0, le=360)


class ModelTimingPolicy(BaseModel):
    """计时策略单列，避免改变历史ModelConfig的序列化和证据摘要。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    start: Literal["construction", "first_call"] = "construction"


class KnowledgeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    enabled: bool = False
    path: str | None = None

    @model_validator(mode="after")
    def require_path(self) -> "KnowledgeConfig":
        if self.enabled and not self.path:
            raise ValueError("Enabled knowledge requires a path")
        return self


class SmokeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    purpose: Literal["engineering_smoke"] = "engineering_smoke"
    task_name: Literal["wkg.click-confirm"] = "wkg.click-confirm"
    seed: int = 0
    max_steps: int = Field(default=4, ge=1, le=4)
    parse_attempts: int = Field(default=2, ge=1, le=2)
    model: ModelConfig = Field(default_factory=ModelConfig)
    knowledge: KnowledgeConfig = Field(default_factory=KnowledgeConfig)

    @model_validator(mode="after")
    def smoke_budget(self) -> "SmokeConfig":
        # 共享传输预算可供WorkArena显式扩大；工程smoke最多8次调用、180秒。
        if self.model.max_calls > 8 or self.model.wall_seconds > 180:
            raise ValueError("Engineering smoke permits at most 8 model calls and 180 seconds")
        return self


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class FilterIncidentConfig(Contract):
    filter_columns: tuple[str, ...] = Field(min_length=2, max_length=5)
    filter_kind: Literal["AND", "OR"]
    filter_values: tuple[str, ...] = Field(min_length=2, max_length=5)
    filter_operators: tuple[Literal["is"], ...] | None = None

    @model_validator(mode="after")
    def bounded_equal_filters(self) -> "FilterIncidentConfig":
        if len(self.filter_columns) != len(self.filter_values):
            raise ValueError("Incident filter columns and values must align")
        if self.filter_operators is not None and len(self.filter_operators) != len(
            self.filter_columns
        ):
            raise ValueError("Only one equality operator per filter column is supported")
        if any(not value or len(value) > 128 for value in self.filter_columns):
            raise ValueError("Incident filter column names must be bounded and nonempty")
        if any(len(value) > 256 for value in self.filter_values):
            raise ValueError("Incident filter values exceed the case budget")
        return self


class CreateUserTemplate(Contract):
    user_name: str = Field(min_length=1, max_length=80)
    first_name: str = Field(min_length=1, max_length=80)
    last_name: str = Field(min_length=1, max_length=80)
    email: str = Field(min_length=3, max_length=160)


class CreateUserConfig(Contract):
    task_fields: tuple[Literal["user_name", "first_name", "last_name", "email"], ...] = (
        "user_name",
        "first_name",
        "last_name",
        "email",
    )
    template_record: CreateUserTemplate

    @model_validator(mode="after")
    def all_required_fields(self) -> "CreateUserConfig":
        if set(self.task_fields) != {"user_name", "first_name", "last_name", "email"}:
            raise ValueError("Create User research case requires the four official task fields")
        return self


class OffboardUserConfig(Contract):
    level: Literal[2, 3] = 2


class WorkArenaFixedConfig(Contract):
    goal: Literal[
        'Sort the "assets" list by the following fields:\n - Asset function (descending)',
        'Sort the "assets" list by the following fields:\n - Asset tag (descending)',
    ] = 'Sort the "assets" list by the following fields:\n - Asset function (descending)'
    sort_fields: tuple[Literal["asset_function", "asset_tag"]] = ("asset_function",)
    sort_dirs: tuple[Literal["desc"]] = ("desc",)

    @model_validator(mode="after")
    def matching_goal(self) -> "WorkArenaFixedConfig":
        label = {"asset_function": "Asset function", "asset_tag": "Asset tag"}[self.sort_fields[0]]
        if self.goal != f'Sort the "assets" list by the following fields:\n - {label} (descending)':
            raise ValueError("Official goal and sorting field must match")
        return self


WorkArenaTaskConfig = (
    WorkArenaFixedConfig | FilterIncidentConfig | CreateUserConfig | OffboardUserConfig
)


def fixed_config_sha256(config: WorkArenaTaskConfig) -> str:
    import hashlib
    import json

    return hashlib.sha256(
        json.dumps(config.model_dump(mode="json"), sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def workarena_config_matches_source(config: "WorkArenaConfig", source_bytes: bytes) -> bool:
    """确认有限配置来自锁定公开任务定义；offboard绑定其官方任务模块hash。"""
    import json

    if config.task_name == "workarena.servicenow.offboard-user":
        return isinstance(config.fixed_config, OffboardUserConfig)
    try:
        source = json.loads(source_bytes)
    except (ValueError, UnicodeDecodeError):
        return False
    if not isinstance(source, list):
        return False
    if isinstance(config.fixed_config, WorkArenaFixedConfig):
        return config.fixed_config.model_dump(mode="json") in source
    if isinstance(config.fixed_config, FilterIncidentConfig):
        selected = config.fixed_config.model_dump(mode="json", exclude_none=True)
        fields = ("filter_columns", "filter_kind", "filter_values")
        return any(
            all(item.get(key) == selected.get(key) for key in fields)
            and (
                "filter_operators" not in selected
                or item.get("filter_operators") == selected["filter_operators"]
            )
            for item in source
            if isinstance(item, dict)
        )
    if isinstance(config.fixed_config, CreateUserConfig):
        required_fields = set(config.fixed_config.task_fields)
        return any(
            isinstance(item, dict)
            and required_fields.issubset(set(item.get("task_fields", [])))
            and required_fields.issubset(set(item.get("template_record", {})))
            for item in source
        )
    return False


class ResearchStateQuery(Contract):
    table: Literal["alm_asset", "incident", "sys_user", "alm_hardware"]
    fields: tuple[str, ...] = Field(min_length=1)
    query: str = Field(min_length=1, max_length=2048)
    max_rows: int = Field(ge=1, le=10000, strict=True)

    @model_validator(mode="after")
    def public_business_fields(self) -> "ResearchStateQuery":
        allowed = {
            "sys_id",
            "name",
            "user_name",
            "first_name",
            "last_name",
            "active",
            "email",
            "assigned_to",
            "asset_tag",
            "asset_function",
            "model",
            "model_category",
            "install_status",
            "cost",
            "purchase_date",
            "warranty_expiration",
            "number",
            "short_description",
            "description",
            "priority",
            "state",
            "category",
            "subcategory",
            "assignment_group",
            "caller_id",
            "urgency",
            "impact",
            "opened_at",
            "sys_created_on",
            "company",
            "department",
            "location",
            "serial_number",
            "support_group",
            "quantity",
        }
        if len(set(self.fields)) != len(self.fields) or not set(self.fields).issubset(allowed):
            raise ValueError("Research state capture uses explicit public business fields only")
        return self


class ResearchStateCapture(Contract):
    protocol_id: str = Field(min_length=1, max_length=256)
    scope: str = Field(min_length=1, max_length=2048)
    collector: str = Field(min_length=1, max_length=256)
    normalization_notes: str = Field(min_length=1, max_length=2048)
    queries: list[ResearchStateQuery] = Field(min_length=1, max_length=4)
    identity_keys: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def one_scope_per_table(self) -> "ResearchStateCapture":
        repeated = {
            q.table for q in self.queries if sum(x.table == q.table for x in self.queries) > 1
        }
        if any(q.table in repeated and "sys_id" not in q.fields for q in self.queries):
            raise ValueError("Repeated table projections require sys_id")
        for table, key in self.identity_keys.items():
            query = next((item for item in self.queries if item.table == table), None)
            if query is None or key == "sys_id" or not {"sys_id", key}.issubset(query.fields):
                raise ValueError(
                    "State identities require sys_id and a declared stable business key"
                )
        return self


def validate_service_now_host(value: str) -> str:
    """Accept an HTTPS ServiceNow host without embedded credentials or query data."""
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise ValueError("Invalid ServiceNow instance host") from None
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme != "https"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.path not in ("", "/")
        or port not in (None, 443)
        or (host != "service-now.com" and not host.endswith(".service-now.com"))
    ):
        raise ValueError("WorkArena requires an HTTPS service-now.com host")
    return value


class WorkArenaConfig(Contract):
    purpose: Literal["workarena_connectivity", "workarena_oku_replay"] = "workarena_connectivity"
    task_name: Literal[
        "workarena.servicenow.sort-asset-list",
        "workarena.servicenow.filter-incident-list",
        "workarena.servicenow.create-user",
        "workarena.servicenow.offboard-user",
    ] = "workarena.servicenow.sort-asset-list"
    seed: int = Field(default=0, ge=0, le=99999, strict=True)
    max_steps: int = Field(default=8, ge=1, le=30)
    # Guard 只读查询额度默认 0：默认配置不授予任何查询能力，2 是显式配置值而非常量。
    # unknown/withhold 与查询成本账本按实际批准值累计，别把「默认 2」误当作设计口径。
    guard_read_queries: int = Field(
        default=0, ge=0, le=8, strict=True, exclude_if=lambda value: value == 0
    )
    rule_observation_queries: int = Field(
        default=0, ge=0, le=40, strict=True, exclude_if=lambda v: v == 0
    )
    state_capture: ResearchStateCapture | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    parse_attempts: int = Field(default=2, ge=1, le=2)
    model: ModelConfig = Field(default_factory=ModelConfig)
    knowledge: KnowledgeConfig = Field(default_factory=KnowledgeConfig)
    fixed_config: WorkArenaTaskConfig = Field(default_factory=WorkArenaFixedConfig)
    source_config_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    fixed_config_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    instance_host: str
    instance_label: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._-]+$")

    @field_validator("seed", mode="before")
    @classmethod
    def integer_seed(cls, value: Any) -> Any:
        if type(value) is not int:
            raise ValueError("Seed must be an integer")
        return value

    @field_validator("guard_read_queries")
    @classmethod
    def bounded_guard_queries(cls, value: int) -> int:
        if value != 0 and (value < 2 or value % 2):
            raise ValueError("Guard query budget must be zero or an even count of 2 to 8")
        return value

    @field_validator("instance_host")
    @classmethod
    def safe_host(cls, value: str) -> str:
        return validate_service_now_host(value)

    @model_validator(mode="after")
    def baseline_only(self) -> "WorkArenaConfig":
        if self.state_capture is not None and self.purpose != "workarena_oku_replay":
            raise ValueError("State capture is restricted to explicit research runs")
        if self.model.temperature != 0:
            raise ValueError("WorkArena connectivity requires temperature zero")
        if self.purpose == "workarena_connectivity":
            if self.knowledge.enabled or self.knowledge.path is not None:
                raise ValueError("WorkArena connectivity does not permit knowledge")
            if self.seed != 0 or self.task_name != "workarena.servicenow.sort-asset-list":
                raise ValueError("Connectivity preserves the seed-zero sorting preflight")
            if not isinstance(self.fixed_config, WorkArenaFixedConfig):
                raise ValueError("Connectivity requires an approved sorting task config")
            if self.guard_read_queries:
                raise ValueError("Connectivity checks do not run Guard business queries")
        elif not self.knowledge.path:
            raise ValueError("Research replay requires an immutable knowledge snapshot")
        if self.rule_observation_queries and (
            self.task_name != "workarena.servicenow.offboard-user"
            or self.purpose != "workarena_oku_replay"
        ):
            raise ValueError("Rule observations require offboard research")
        if self.guard_read_queries and self.task_name != "workarena.servicenow.offboard-user":
            raise ValueError("Guard read queries are restricted to offboard-user research runs")
        task_config_type = {
            "workarena.servicenow.sort-asset-list": WorkArenaFixedConfig,
            "workarena.servicenow.filter-incident-list": FilterIncidentConfig,
            "workarena.servicenow.create-user": CreateUserConfig,
            "workarena.servicenow.offboard-user": OffboardUserConfig,
        }[self.task_name]
        if not isinstance(self.fixed_config, task_config_type):
            raise ValueError("Fixed task config type does not match task_name")
        if self.fixed_config_sha256 != fixed_config_sha256(self.fixed_config):
            raise ValueError("Frozen fixed config hash does not match")
        return self


MiniWoBTaskName = Literal[
    "miniwob.use-autocomplete-nodelay",
    "miniwob.choose-list",
    "miniwob.enter-date",
    "miniwob.choose-date-nodelay",
    "miniwob.click-checkboxes-soft",
    "miniwob.login-user-popup",
    "miniwob.read-table-2",
    "miniwob.multi-orderings",
    "miniwob.search-engine",
    "miniwob.phone-book",
    "miniwob.buy-ticket",
]
MINIWOB_TASK_NAMES: frozenset[str] = frozenset(
    {
        "miniwob.use-autocomplete-nodelay",
        "miniwob.choose-list",
        "miniwob.enter-date",
        "miniwob.choose-date-nodelay",
        "miniwob.click-checkboxes-soft",
        "miniwob.login-user-popup",
        "miniwob.read-table-2",
        "miniwob.multi-orderings",
        "miniwob.search-engine",
        "miniwob.phone-book",
        "miniwob.buy-ticket",
    }
)


class MiniWoBFixedConfig(Contract):
    widget_variant: Literal["old", "updated"]
    widget_html_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    miniwob_commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    evaluation_mode: Literal["workflow_success"] = "workflow_success"


def miniwob_fixed_config_sha256(config: MiniWoBFixedConfig) -> str:
    import hashlib
    import json

    return hashlib.sha256(
        json.dumps(config.model_dump(mode="json"), sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


class MiniWoBConfig(Contract):
    purpose: Literal["miniwob_oku_replay"] = "miniwob_oku_replay"
    task_name: MiniWoBTaskName = "miniwob.use-autocomplete-nodelay"
    seed: int = Field(default=0, ge=0, le=999999, strict=True)
    max_steps: int = Field(default=12, ge=1, le=30)
    parse_attempts: int = Field(default=2, ge=1, le=2)
    model: ModelConfig = Field(default_factory=ModelConfig)
    knowledge: KnowledgeConfig = Field(default_factory=KnowledgeConfig)
    fixed_config: MiniWoBFixedConfig
    source_config_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    fixed_config_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    base_url_label: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._-]+$")
    state_capture_protocol_id: str | None = Field(default=None, min_length=1, max_length=256)

    @field_validator("seed", mode="before")
    @classmethod
    def integer_seed(cls, value: Any) -> Any:
        if type(value) is not int:
            raise ValueError("Seed must be an integer")
        return value

    @model_validator(mode="after")
    def verify_miniwob_config(self) -> "MiniWoBConfig":
        if self.model.temperature != 0:
            raise ValueError("MiniWoB replay requires temperature zero")
        if not self.knowledge.path:
            raise ValueError("Research replay requires an immutable knowledge snapshot")
        if self.fixed_config_sha256 != miniwob_fixed_config_sha256(self.fixed_config):
            raise ValueError("Frozen fixed config hash does not match")
        if self.source_config_sha256 != self.fixed_config.widget_html_sha256:
            raise ValueError("Source config hash must match widget HTML SHA-256")
        return self


RunConfig = SmokeConfig | WorkArenaConfig | MiniWoBConfig


def parse_run_config(data: Any) -> RunConfig:
    import json

    if isinstance(data, (str, bytes, bytearray)):
        data = json.loads(data)
    if not isinstance(data, dict):
        raise ValueError("Run config must be an object")
    purpose = data.get("purpose", "engineering_smoke")
    if purpose == "engineering_smoke":
        return SmokeConfig.model_validate(data)
    if purpose in {"workarena_connectivity", "workarena_oku_replay"}:
        return WorkArenaConfig.model_validate(data)
    if purpose == "miniwob_oku_replay":
        return MiniWoBConfig.model_validate(data)
    raise ValueError("Unsupported run purpose")


class GuardPredicate(Contract):
    """离职任务唯一内置predicate；在线输入只来自当前可见表单/动作。"""

    kind: Literal["offboard_unassign_before_user_delete"]
    unknown_behavior: Literal["withhold"] = "withhold"
    action_name: Literal["delete_user"] = "delete_user"
    visible_field: Literal["assigned_to"] = "assigned_to"


class KnowledgeVersion(Contract):
    schema_version: Literal[1] = 1
    oku_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
    version: int = Field(ge=1)
    purpose: Literal["engineering_smoke", "workarena_oku_replay", "miniwob_oku_replay"] = (
        "engineering_smoke"
    )
    content: str = Field(min_length=1)
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    scope_task: (
        Literal[
            "wkg.click-confirm",
            "workarena.servicenow.sort-asset-list",
            "workarena.servicenow.filter-incident-list",
            "workarena.servicenow.create-user",
            "workarena.servicenow.offboard-user",
        ]
        | MiniWoBTaskName
    ) = "wkg.click-confirm"
    placement: Literal["language", "guard", "unscaffolded"] = "language"
    lifecycle: Literal["active", "retired"] = "active"
    guard_predicate: GuardPredicate | None = None

    @model_validator(mode="after")
    def verify_content(self) -> "KnowledgeVersion":
        from hashlib import sha256

        if (self.purpose == "engineering_smoke") != (self.scope_task == "wkg.click-confirm"):
            raise ValueError("Knowledge purpose and task scope must match")
        if (self.purpose == "miniwob_oku_replay") != (self.scope_task in MINIWOB_TASK_NAMES):
            raise ValueError("Knowledge purpose and task scope must match")
        if (self.placement == "guard") != (self.guard_predicate is not None):
            raise ValueError("Guard placement requires exactly one supported predicate")
        if self.placement == "guard" and self.scope_task != "workarena.servicenow.offboard-user":
            raise ValueError("The supported Guard predicate is scoped to offboard-user")
        if self.purpose == "engineering_smoke" and (
            self.placement != "language" or self.lifecycle != "active"
        ):
            raise ValueError("Engineering smoke knowledge preserves its original governance mode")
        raw = self.content.encode("utf-8")
        if len(raw) > 1024 or sha256(raw).hexdigest() != self.content_sha256:
            raise ValueError("Knowledge content exceeds budget or hash does not match")
        return self


class KnowledgeSelection(Contract):
    available: bool = False
    selected: bool = False
    injected: bool = False

    @model_validator(mode="after")
    def validate_selection(self) -> "KnowledgeSelection":
        if (self.selected and not self.available) or (self.injected and not self.selected):
            raise ValueError("Selection/injection require an available selected snapshot")
        return self


def knowledge_selection_for_run(
    enabled: bool, snapshot: KnowledgeVersion | dict[str, Any] | None
) -> KnowledgeSelection:
    """按冻结版本计算分配和实际注入；Guard/退役/不注入不冒充语言暴露。"""
    version = KnowledgeVersion.model_validate(snapshot) if isinstance(snapshot, dict) else snapshot
    injected = bool(
        enabled
        and version is not None
        and version.lifecycle == "active"
        and version.placement == "language"
    )
    return KnowledgeSelection(available=version is not None, selected=enabled, injected=injected)


class MatchLocation(Contract):
    message_index: int = Field(ge=0)
    text_part_index: int = Field(ge=0)
    byte_offset: int = Field(ge=0)
    byte_length: int = Field(ge=1)


class ExposureRecord(Contract):
    selection: KnowledgeSelection
    prepared_presence: Literal["full", "absent", "partial", "unknown"] = "unknown"
    exposed: bool | None = None
    reason: str
    locations: list[MatchLocation] = Field(default_factory=list)
    content_matches: list[MatchLocation] = Field(default_factory=list)
    content_hash: str | None = None
    block_hash: str | None = None


class ArtifactRef(Contract):
    path: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class EventRef(Contract):
    file: ArtifactRef
    line: int = Field(ge=1)
    event: str
    call_id: int


class RequestEvidence(Contract):
    run_id: str
    step_id: int | None = Field(ge=0)
    step_call_ordinal: int = Field(ge=1)
    call_id: int = Field(ge=1)
    adapter_attempt: Literal[1] = 1
    transport_attempt: None = None
    sdk_max_retries: Literal[0] = 0
    prepared: EventRef
    raw_body: ArtifactRef
    raw_body_sha256: str
    terminal: EventRef | None = None
    exposure: ExposureRecord
    latency_seconds: float | None = None
    usage: dict[str, Any] | None = None
    cost_usd: None = None
    server_received: Literal["unknown"] = "unknown"


class Evaluation(Contract):
    reward: float | None = None
    terminated: bool | None = None
    truncated: bool | None = None
    steps: int | None = None


class CodeVersion(Contract):
    commit: str | None
    dirty: bool | None
    package_version: str | None = None
    observed_package_sha256: str | None = None
    provenance_status: Literal["legacy_unverified", "observed", "unknown"] = "legacy_unverified"


class Integrity(Contract):
    status: Literal["valid", "unverified", "integrity_error"]
    reasons: list[str] = Field(default_factory=list)


class JobIntegrity(Integrity):
    """B-9：专用于 JobView 的展示冻结值，带「冻结值、展示不重验」结构化标注。

    view() 只展示 DB 冻结的 integrity、展示路径不重验（F7 决策保留）。若对象本身
    不带标注，非 UI 消费方读 /api/v1/jobs 看到 status==valid 会误读为「本次实时已
    核验」。source=database_frozen 标明基于已发布 manifest，recomputed=False 标明
    本次未重验。刻意只让 JobView 用这个子类：其它 Integrity（Episode / marker /
    取数路径）仍是两字段的真实核验值，历史冻结产物字节不变；取数路径仍强制
    read_back + verify，真正重算由显式 verify-run CLI 负责，不恢复 view() 里的 verify()。
    """

    source: Literal["database_frozen"] | None = None
    recomputed: bool = False


# B-7/C-12：causal_effect_reason 的有效枚举。 把 causal_effect 放宽为三值后，
# 单值 no_valid_pair 让任何 supported/not_supported 都无法写入 Episode，与 FlowView
# 按已验证 comparison 证据聚合出 supported 不自洽。no_valid_pair / unknown 是历史
# 冻结 v1/v2 Episode 的默认值，必须保持可读回；verified_pair_* 表示结论来自已验证
# 配对证据，只允许配对应的因果结论（AGENTS.md 第 9 条：未验证配对不得报告因果增益）。
CausalEffectReason = Literal[
    "no_valid_pair",
    "unknown",
    "verified_pair_supported",
    "verified_pair_not_supported",
]
_UNKNOWN_REASONS = frozenset({"no_valid_pair", "unknown"})
_VALID_PAIR_REASON = {
    "supported": "verified_pair_supported",
    "not_supported": "verified_pair_not_supported",
}


def _check_causal_effect_reason(effect: str, reason: str) -> None:
    """理由与因果结论必须自洽，且 unknown 单列不放行。

    - causal_effect=unknown 只允许 no_valid_pair / unknown（历史冻结产物可读回），
      绝不允许用「已验证配对」理由把 unknown 伪装成已有因果证据；
    - supported / not_supported 必须配对应的 verified_pair_* 理由，no_valid_pair
      或错配理由一律拒，避免单份 Episode 自称有因果增益却无有效配对依据。
    """
    if effect == "unknown":
        if reason not in _UNKNOWN_REASONS:
            raise ValueError("unknown causal_effect requires a no_valid_pair/unknown reason")
        return
    if _VALID_PAIR_REASON.get(effect) != reason:
        raise ValueError("causal_effect requires a valid-pair reason matching its verdict")


class EpisodeV1(Contract):
    schema_version: Literal[1] = 1
    run_id: str
    purpose: Literal["engineering_smoke"] = "engineering_smoke"
    started_at: str
    finished_at: str
    status: Literal["succeeded", "task_failed", "error", "budget_exceeded", "cancelled"]
    evaluation: Evaluation | None = None
    config: ArtifactRef
    config_sha256: str
    code: CodeVersion
    runtime_versions: dict[str, str | None]
    browser_version: str | None = None
    knowledge_snapshot: ArtifactRef | None = None
    knowledge_selection: KnowledgeSelection
    request_evidence: list[RequestEvidence]
    artifact_manifest: list[ArtifactRef]
    integrity: Integrity
    cost_usd: None = None
    conformance: Literal["unknown"] = "unknown"
    conformance_reason: Literal["not_measured"] = "not_measured"
    # 沿用 research.ComparisonResult 的既有因果效应枚举，不新造概念；
    # 默认值仍为 unknown，历史冻结的 v1/v2 Episode 以默认值兜底可读回。
    # B-7：理由放宽为有效枚举，supported/not_supported 可配已验证配对理由写入。
    causal_effect: Literal["unknown", "supported", "not_supported"] = "unknown"
    causal_effect_reason: CausalEffectReason = "no_valid_pair"
    paired_replay_validity: Literal["not_applicable"] = "not_applicable"
    budget_basis: Literal["normalized_messages_json_utf8"] = "normalized_messages_json_utf8"
    limitations: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def causal_effect_reason_matches(self) -> "EpisodeV1":
        _check_causal_effect_reason(self.causal_effect, self.causal_effect_reason)
        return self


class CleanupEvidence(Contract):
    schema_version: Literal[1] = 1
    run_id: str
    instance_host: str
    status: Literal["not_started", "resource_cleanup_confirmed", "remote_cleanup_unknown"]
    reason: str
    process_stopped: bool
    user_absent: bool | None = None
    roles_empty: bool | None = None
    preferences_empty: bool | None = None
    evidence_refs: list[ArtifactRef] = Field(default_factory=list)

    @model_validator(mode="after")
    def confirmed_resources(self) -> "CleanupEvidence":
        if self.status == "resource_cleanup_confirmed" and not (
            self.process_stopped
            and self.user_absent
            and self.roles_empty
            and self.preferences_empty
        ):
            raise ValueError("Cleanup requires stopped process and all resource checks")
        return self


class RepeatabilityEvidence(Contract):
    schema_version: Literal[1] = 1
    status: Literal["not_checked", "consistent", "drift", "unknown"]
    reason: str
    evidence_refs: list[ArtifactRef] = Field(default_factory=list)


class EnvironmentEvidence(Contract):
    schema_version: Literal[1] = 1
    run_id: str
    canonical_task_id: Literal[
        "workarena.servicenow.sort-asset-list",
        "workarena.servicenow.filter-incident-list",
        "workarena.servicenow.create-user",
        "workarena.servicenow.offboard-user",
    ]
    adapter_id: str = Field(min_length=1)
    seed: int = Field(ge=0, le=99999, strict=True)
    fixed_config: WorkArenaTaskConfig
    fixed_config_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_config_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    instance_host: str
    instance_label: str
    workarena_version: Literal["0.5.3"]
    source_files: dict[str, ArtifactRef]
    browsergym_version: str | None = None
    playwright_version: str | None = None
    browser_version: str | None = None
    release_name: str | None = None
    release_tag: str | None = None
    initial_observation: ArtifactRef | None = None
    goal: str | None = None
    initial_sort: list[str] | None = None
    initially_solved: bool | None = None
    setup_status: Literal["not_started", "completed", "unknown"]
    cleanup_status: Literal["not_started", "resource_cleanup_confirmed", "remote_cleanup_unknown"]
    repeatability_status: Literal["not_checked", "consistent", "drift", "unknown"] = "not_checked"
    evidence_refs: list[ArtifactRef] = Field(default_factory=list)

    @model_validator(mode="after")
    def verify_frozen_case(self) -> "EnvironmentEvidence":
        if self.fixed_config_sha256 != fixed_config_sha256(self.fixed_config):
            raise ValueError("Environment fixed config hash mismatch")
        if (
            set(self.source_files) != {"task_config", "task_evaluator", "task_base", "instance"}
            or self.source_files["task_config"].sha256 != self.source_config_sha256
        ):
            raise ValueError("Environment requires frozen source config")
        WorkArenaConfig.safe_host(self.instance_host)
        return self


class EpisodeV2(Contract):
    schema_version: Literal[2] = 2
    run_id: str
    purpose: Literal["workarena_connectivity", "workarena_oku_replay"] = "workarena_connectivity"
    started_at: str
    finished_at: str
    status: Literal["succeeded", "task_failed", "error", "budget_exceeded", "cancelled"]
    evaluation: Evaluation | None = None
    config: ArtifactRef
    config_sha256: str
    code: CodeVersion
    runtime_versions: dict[str, str | None]
    browser_version: str | None = None
    knowledge_snapshot: ArtifactRef | None = None
    knowledge_selection: KnowledgeSelection
    request_evidence: list[RequestEvidence]
    artifact_manifest: list[ArtifactRef]
    integrity: Integrity
    cost_usd: None = None
    conformance: Literal["unknown"] = "unknown"
    conformance_reason: Literal["not_measured"] = "not_measured"
    # 沿用 research.ComparisonResult 的既有因果效应枚举，不新造概念；
    # 默认值仍为 unknown，历史冻结的 v1/v2 Episode 以默认值兜底可读回。
    # B-7：理由放宽为有效枚举，supported/not_supported 可配已验证配对理由写入。
    causal_effect: Literal["unknown", "supported", "not_supported"] = "unknown"
    causal_effect_reason: CausalEffectReason = "no_valid_pair"
    paired_replay_validity: Literal["not_applicable"] = "not_applicable"
    budget_basis: Literal["normalized_messages_json_utf8"] = "normalized_messages_json_utf8"
    limitations: list[str] = Field(default_factory=list)
    management_reason: str | None = None
    process_stopped: bool | None = None
    environment: EnvironmentEvidence
    environment_ref: ArtifactRef
    cleanup: CleanupEvidence
    cleanup_ref: ArtifactRef
    repeatability: RepeatabilityEvidence | None = None
    repeatability_ref: ArtifactRef | None = None

    @model_validator(mode="after")
    def causal_effect_reason_matches(self) -> "EpisodeV2":
        _check_causal_effect_reason(self.causal_effect, self.causal_effect_reason)
        return self


class MiniWoBEnvironmentEvidence(Contract):
    schema_version: Literal[1] = 1
    run_id: str
    canonical_task_id: MiniWoBTaskName = "miniwob.use-autocomplete-nodelay"
    adapter_id: str = Field(min_length=1)
    seed: int = Field(ge=0, le=999999, strict=True)
    fixed_config: MiniWoBFixedConfig
    fixed_config_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_config_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    base_url_label: str
    source_files: dict[str, ArtifactRef]
    browsergym_version: str | None = None
    playwright_version: str | None = None
    browser_version: str | None = None
    initial_observation: ArtifactRef | None = None
    goal: str | None = None
    setup_status: Literal["not_started", "completed", "unknown"]
    evidence_refs: list[ArtifactRef] = Field(default_factory=list)

    @model_validator(mode="after")
    def verify_frozen_case(self) -> "MiniWoBEnvironmentEvidence":
        if self.fixed_config_sha256 != miniwob_fixed_config_sha256(self.fixed_config):
            raise ValueError("Environment fixed config hash mismatch")
        if (
            "widget_html" not in self.source_files
            or self.source_files["widget_html"].sha256 != self.source_config_sha256
        ):
            raise ValueError("Environment requires frozen widget source")
        return self


class EpisodeV3(Contract):
    schema_version: Literal[3] = 3
    run_id: str
    purpose: Literal["miniwob_oku_replay"] = "miniwob_oku_replay"
    started_at: str
    finished_at: str
    status: Literal["succeeded", "task_failed", "error", "budget_exceeded", "cancelled"]
    evaluation: Evaluation | None = None
    config: ArtifactRef
    config_sha256: str
    code: CodeVersion
    runtime_versions: dict[str, str | None]
    browser_version: str | None = None
    knowledge_snapshot: ArtifactRef | None = None
    knowledge_selection: KnowledgeSelection
    request_evidence: list[RequestEvidence]
    artifact_manifest: list[ArtifactRef]
    integrity: Integrity
    cost_usd: None = None
    conformance: Literal["unknown"] = "unknown"
    conformance_reason: Literal["not_measured"] = "not_measured"
    causal_effect: Literal["unknown", "supported", "not_supported"] = "unknown"
    causal_effect_reason: CausalEffectReason = "no_valid_pair"
    paired_replay_validity: Literal["not_applicable"] = "not_applicable"
    budget_basis: Literal["normalized_messages_json_utf8"] = "normalized_messages_json_utf8"
    limitations: list[str] = Field(default_factory=list)
    management_reason: str | None = None
    process_stopped: bool | None = None
    environment: MiniWoBEnvironmentEvidence
    environment_ref: ArtifactRef
    telemetry_ref: ArtifactRef | None = None

    @model_validator(mode="after")
    def causal_effect_reason_matches(self) -> "EpisodeV3":
        _check_causal_effect_reason(self.causal_effect, self.causal_effect_reason)
        return self


Episode = EpisodeV1 | EpisodeV2 | EpisodeV3


def parse_episode(data: Any) -> Episode:
    import json

    if isinstance(data, (str, bytes, bytearray)):
        data = json.loads(data)
    if not isinstance(data, dict):
        raise ValueError("Episode must be an object")
    version = data.get("schema_version")
    if type(version) is int and version == 1:
        return EpisodeV1.model_validate(data)
    if type(version) is int and version == 2:
        return EpisodeV2.model_validate(data)
    if type(version) is int and version == 3:
        return EpisodeV3.model_validate(data)
    raise ValueError("Unsupported episode schema")


JobStatus = Literal[
    "queued",
    "running",
    "succeeded",
    "task_failed",
    "error",
    "budget_exceeded",
    "cancelled",
    "interrupted",
    "unknown",
]
JobPhase = Literal["queued", "executing", "stopping", "finalizing", "terminal", "recovery_pending"]


class JobCreate(Contract):
    preset_id: Literal["confirm-baseline", "confirm-k-off", "confirm-k-on"]
    idempotency_key: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._-]+$")
    allow_model_calls: Literal[True]


class WorkerHealth(Contract):
    state: Literal["absent", "recovering", "ready", "busy", "needs_recovery", "stopped"]
    allow_api: bool = False
    heartbeat_at: str | None = None
    reason: str | None = None


class JobView(Contract):
    run_id: str
    attempt_id: str | None
    source: Literal["new", "imported"]
    status: JobStatus
    phase: JobPhase
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None
    cancel_requested_at: str | None = None
    result_status: (
        Literal["succeeded", "task_failed", "error", "budget_exceeded", "cancelled"] | None
    ) = None
    result_reason: str | None = None
    # B-9：JobView 展示的是 DB 冻结值，带 source / recomputed 结构化标注。
    integrity: JobIntegrity
    worker: WorkerHealth
    # view() 只展示 DB 冻结的 integrity，不再逐次重验。下列字段随 API 响应一起
    # 带出「冻结值基于哪份已发布 manifest / 从何而来 / 何时冻结」，不依赖 UI 推断；
    # 真正从外置原始产物重算请用显式 verify-run。publication_sha 即该 manifest
    # （发布 marker，含 artifact_manifest 与 episode_sha256）的版本标识。
    # C-11：integrity_frozen_at 是该值随 marker 冻结落盘的时间（finished_at），不是
    # 重新校验的时间；改名以名实相符，展示路径不冒充校验时间戳。
    publication_sha: str | None = None
    integrity_provenance: Literal["database_frozen", "not_published"] = "not_published"
    integrity_frozen_at: str | None = None


class JobPage(Contract):
    items: list[JobView]
    next_cursor: str | None = None


class PresetView(Contract):
    preset_id: Literal["confirm-baseline", "confirm-k-off", "confirm-k-on"]
    config: SmokeConfig
    knowledge: KnowledgeVersion | None = None


class CatalogView(Contract):
    presets: list[PresetView]


class HealthView(Contract):
    status: Literal["alive"] = "alive"
    db_schema: int = 3
    worker: WorkerHealth
    build_commit: str | None = None


class ErrorView(Contract):
    code: str
    message: str
    run_id: str | None = None
    request_id: str | None = None


class EpisodeView(Contract):
    state: Literal["published", "pending", "legacy", "integrity_error", "terminal_without_episode"]
    episode: EpisodeV1 | EpisodeV2 | EpisodeV3 | None = None
    integrity: Integrity
    retry_after: int | None = None
    legacy_status: str | None = None
    terminal_reason: str | None = None


class StepView(Contract):
    step_id: int = Field(ge=0)
    action: str | None = None
    observation: str | None = None
    evaluation: Evaluation | None = None
    screenshot_artifact_id: str | None = None


class StepPage(Contract):
    items: list[StepView]
    next_cursor: str | None = None
    partial: bool = False
    integrity: Integrity


class PublicEvent(Contract):
    # 提供方公开响应保留JSON扩展，自有分页与完整性字段始终明确。
    offset: int = Field(ge=0)
    data: dict[str, Any]


class EventPage(Contract):
    items: list[PublicEvent]
    next_cursor: str | None = None
    partial: bool = False
    integrity: Integrity


class PublicationV1(Contract):
    schema_version: Literal[1] = 1
    kind: Literal["execution", "import"]
    run_id: str
    attempt_id: str | None
    owner: str | None
    config_sha256: str
    episode_sha256: str
    artifact_manifest: list[ArtifactRef]
    job_status: JobStatus
    episode_status: str
    integrity: Integrity
    completed_at: str
    result_reason: str | None = None
