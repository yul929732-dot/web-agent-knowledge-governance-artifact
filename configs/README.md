# Configs

`workarena-sort.json` is the historical connectivity config used for the included
Asset sort pair. It still points at the shared `public25` instance from the run.
To reproduce with your own instance, copy it to `workarena-sort.local.json`,
replace `instance_host`, and expect a different `fixed_config_sha256` / config
hash. Do not edit the historical file in place: the pair provenance depends on
its hash.

`experiments/settings.example.json` uses a placeholder instance host. Fill in
your own approved WorkArena instance and credentials via `.env`; do not commit
them.
