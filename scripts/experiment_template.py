"""从锁定官方定义生成待校准实验协议；离线执行，不读取凭据。"""

import argparse
import json
from hashlib import sha256
from pathlib import Path

from web_agent_governance.contracts import (
    CreateUserConfig,
    FilterIncidentConfig,
    KnowledgeVersion,
    ModelConfig,
    OffboardUserConfig,
    WorkArenaConfig,
    WorkArenaFixedConfig,
    fixed_config_sha256,
)
from web_agent_governance.evidence.experiment import ExperimentProtocol, canonical
from web_agent_governance.runtime.workarena import source_paths


def make_protocol(settings):
    units = []
    for name in ("sort-asset-list", "filter-incident-list", "create-user", "offboard-user"):
        task = "workarena.servicenow." + name
        source = Path(source_paths(task)["task_config"])
        raw = source.read_bytes()
        definitions = json.loads(raw) if name != "offboard-user" else []
        if name == "sort-asset-list":
            variants = []
            for item in definitions:
                try:
                    variants.append(WorkArenaFixedConfig.model_validate(item))
                except ValueError:
                    pass
        elif name == "filter-incident-list":
            variants = []
            for item in definitions:
                try:
                    variants.append(
                        FilterIncidentConfig.model_validate(
                            {k: item[k] for k in ("filter_columns", "filter_kind", "filter_values")}
                        )
                    )
                except (ValueError, KeyError):
                    pass
            variants = [
                next(v for v in variants if v.filter_kind == kind) for kind in ("AND", "OR")
            ]
        elif name == "create-user":
            fields = ("user_name", "first_name", "last_name", "email")
            variants = [
                CreateUserConfig(template_record={k: item["template_record"][k] for k in fields})
                for item in definitions
                if set(fields).issubset(item.get("template_record", {}))
            ]
            variants = variants[:2]
        else:
            variants = [OffboardUserConfig(level=level) for level in (2, 3)]
        if not variants:
            raise ValueError(f"No supported official configurations for {name}")
        configurations = [
            WorkArenaConfig(
                purpose="workarena_oku_replay",
                task_name=task,
                max_steps=settings["max_steps"],
                model=ModelConfig.model_validate(settings["model"]),
                knowledge=dict(enabled=True, path="knowledge-snapshot.json"),
                fixed_config=variant,
                fixed_config_sha256=fixed_config_sha256(variant),
                source_config_sha256=sha256(raw).hexdigest(),
                instance_host=settings["instance_host"],
                instance_label=settings["instance_label"],
                rule_observation_queries=40 if name == "offboard-user" else 0,
                state_capture=settings["state_capture"][name],
            )
            for variant in variants
        ]
        for condition in range(3):
            text = settings["knowledge"][name][condition]
            baseline = KnowledgeVersion(
                oku_id=f"{name}-{condition + 1}",
                version=1,
                purpose="workarena_oku_replay",
                scope_task=task,
                content=text,
                content_sha256=sha256(text.encode()).hexdigest(),
            )
            units.append(
                dict(
                    baseline=baseline,
                    configurations=configurations,
                    budget=settings["flow_budget"],
                    source=dict(
                        kind="constructed",
                        reference=f"settings:knowledge/{name}/{condition}",
                        author=settings["author"],
                        rationale="Explicitly authored experimental condition",
                    ),
                )
            )
    return ExperimentProtocol(
        protocol_id=settings["protocol_id"], units=units, first_seed=settings["first_seed"]
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--settings", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    protocol = make_protocol(json.loads(args.settings.read_bytes()))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(canonical(protocol.model_dump(mode="json")) + "\n", encoding="utf-8")
