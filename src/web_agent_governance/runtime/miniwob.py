"""Controlled MiniWoB++ multi-task adapter with workflow telemetry and frozen evidence."""

import importlib.metadata
import json
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from web_agent_governance.contracts import (
    ArtifactRef,
    MiniWoBConfig,
    MiniWoBEnvironmentEvidence,
    MiniWoBTaskName,
)
from web_agent_governance.evidence.export import (
    artifact_ref,
    controlled_path,
    publish_episode,
    sha256_bytes,
    write_json,
)
from web_agent_governance.evidence.isolation import TaskReset, TaskState, state_digest
from web_agent_governance.provenance import provenance
from web_agent_governance.runtime.supervisor import execute

if TYPE_CHECKING:
    from web_agent_governance.evidence.store import Store

ADAPTER_ID = "wkg.miniwob-use-autocomplete-nodelay"
_FROZEN_HTML_ROOT = Path("frozen-sources/miniwob-html")
DEFAULT_ROOT = Path.home() / ".local/share/web-agent-knowledge-governance/miniwob-study1"

_GOAL_PATTERN = re.compile(
    r'^Enter an item that starts with "([^"]+)"(?: and ends with "([^"]+)")?\.$'
)
_CHOOSE_LIST_PATTERN = re.compile(r"^Select (.+) from the list and click Submit\.$")
_ENTER_DATE_PATTERN = re.compile(r"^Enter (\d{2}/\d{2}/\d{4}) as the date and hit submit\.$")
_CHOOSE_DATE_PATTERN = re.compile(r"^Select (\d{2}/\d{2}/\d{4}) as the date and hit submit\.$")
_CHECKBOXES_SOFT_PATTERN = re.compile(r"^Select words similar to (.+) and click Submit\.$")
_LOGIN_POPUP_PATTERN = re.compile(
    r'^Enter the username "([^"]+)" and the password "([^"]+)" into the text fields and press login\.$'
)
_MULTI_ORDERINGS_PATTERN = re.compile(
    r"^Search for (.+) movies directed by (.+) from year (\d{4})\.$"
)
_SEARCH_ENGINE_PATTERN = re.compile(
    r'^Use the textbox to enter "([^"]+)" and press "Search", then find and click the (\d+)(?:st|nd|rd|th) search result\.$'
)
_PHONE_BOOK_PATTERN = re.compile(
    r"^Find (.+) in the contact book and click on their (phone number|email|address)\.$"
)
_BUY_TICKET_PATTERN = re.compile(
    r"^Buy the ticket with the (cheapest cost|shortest duration|longest duration|most expensive cost)\.$"
)

_STATE_TABLE_BY_TASK: dict[str, str] = {
    "miniwob.use-autocomplete-nodelay": "miniwob_autocomplete_initial_state",
    "miniwob.choose-list": "miniwob_choose_list_initial_state",
    "miniwob.enter-date": "miniwob_enter_date_initial_state",
    "miniwob.choose-date-nodelay": "miniwob_choose_date_nodelay_initial_state",
    "miniwob.click-checkboxes-soft": "miniwob_click_checkboxes_soft_initial_state",
    "miniwob.login-user-popup": "miniwob_login_user_popup_initial_state",
    "miniwob.read-table-2": "miniwob_read_table_2_initial_state",
    "miniwob.multi-orderings": "miniwob_multi_orderings_initial_state",
    "miniwob.search-engine": "miniwob_search_engine_initial_state",
    "miniwob.phone-book": "miniwob_phone_book_initial_state",
    "miniwob.buy-ticket": "miniwob_buy_ticket_initial_state",
}


class MiniWoBError(RuntimeError):
    pass


def task_subdomain(task_name: MiniWoBTaskName | str) -> str:
    if not task_name.startswith("miniwob."):
        raise MiniWoBError(f"Unsupported MiniWoB task name: {task_name!r}")
    return task_name.removeprefix("miniwob.")


def html_filename_for_task(task_name: MiniWoBTaskName | str) -> str:
    return f"{task_subdomain(task_name)}.html"


def state_table_for_task(task_name: MiniWoBTaskName | str) -> str:
    table = _STATE_TABLE_BY_TASK.get(task_name)
    if table is None:
        raise MiniWoBError(f"Unsupported MiniWoB task state table: {task_name!r}")
    return table


def state_scope_for_task(task_name: MiniWoBTaskName | str) -> str:
    return f"{task_name} initial task prompt and widget variant"


def task_adapter_id(config: MiniWoBConfig) -> str:
    return f"wkg.miniwob-{task_subdomain(config.task_name)}"


def parse_goal_affixes(goal: str) -> tuple[str, str | None]:
    match = _GOAL_PATTERN.fullmatch(goal.strip())
    if match is None:
        raise MiniWoBError(f"Unsupported autocomplete goal format: {goal!r}")
    return match.group(1), match.group(2)


def find_matching_candidates(candidates: list[str], prefix: str, suffix: str | None) -> list[str]:
    return [
        item
        for item in candidates
        if item.startswith(prefix) and (suffix is None or item.endswith(suffix))
    ]


def freeze_environment(
    run_dir: Path, config: MiniWoBConfig, miniwob_dir: Path
) -> MiniWoBEnvironmentEvidence:
    html_filename = html_filename_for_task(config.task_name)
    source_root = (miniwob_dir / "miniwob" / "html").resolve()
    widget_path = Path("miniwob") / html_filename
    source_html = source_root / widget_path
    if not source_html.is_file():
        raise MiniWoBError(f"miniwob_source_html_missing: {html_filename}")
    widget = controlled_path(source_root, widget_path.as_posix()).read_bytes()
    if sha256_bytes(widget) != config.source_config_sha256:
        raise MiniWoBError("miniwob_source_html_sha256_mismatch")

    frozen_root = run_dir / _FROZEN_HTML_ROOT
    frozen_widget = frozen_root / widget_path
    frozen_widget.parent.mkdir(parents=True)
    frozen_widget.write_bytes(widget)
    source_files = {"widget_html": artifact_ref(run_dir, frozen_widget)}
    # 保留任务原有的相对路径，浏览器从同一份快照加载 HTML 和共享资源。
    for folder in ("core", "common"):
        directory = source_root / folder
        if not directory.is_dir():
            raise MiniWoBError(f"miniwob_source_directory_missing: {folder}")
        for source in sorted(directory.rglob("*")):
            if not source.is_file():
                continue
            relative = source.relative_to(source_root)
            frozen = frozen_root / relative
            frozen.parent.mkdir(parents=True, exist_ok=True)
            frozen.write_bytes(controlled_path(source_root, relative.as_posix()).read_bytes())
            source_files[relative.as_posix()] = artifact_ref(run_dir, frozen)

    evidence = MiniWoBEnvironmentEvidence(
        run_id=run_dir.name,
        canonical_task_id=config.task_name,
        adapter_id=task_adapter_id(config),
        seed=config.seed,
        fixed_config=config.fixed_config,
        fixed_config_sha256=config.fixed_config_sha256,
        source_config_sha256=config.source_config_sha256,
        base_url_label=config.base_url_label,
        source_files=source_files,
        browsergym_version=importlib.metadata.version("browsergym-core"),
        playwright_version=importlib.metadata.version("playwright"),
        setup_status="not_started",
    )
    write_json(run_dir / "environment-evidence.json", evidence.model_dump(mode="json"))
    return evidence


def environment_update(run_dir: Path, **changes: Any) -> None:
    evidence = MiniWoBEnvironmentEvidence.model_validate_json(
        (run_dir / "environment-evidence.json").read_bytes()
    )
    data = evidence.model_dump(mode="json") | changes
    write_json(
        run_dir / "environment-evidence.json",
        MiniWoBEnvironmentEvidence.model_validate(data).model_dump(mode="json"),
    )


def _record_local_research_state(
    run_dir: Path,
    config: MiniWoBConfig,
    initial_payload: dict[str, Any],
) -> None:
    operation = json.loads((run_dir / "operation.json").read_bytes())
    state_root_raw = operation.get("research_state_root")
    if not state_root_raw or not config.state_capture_protocol_id:
        return
    state_dir = Path(state_root_raw) / run_dir.name
    state_dir.mkdir(parents=True, exist_ok=True)
    table_name = state_table_for_task(config.task_name)
    records = [initial_payload]
    source_path = state_dir / "initial-state-source.json"
    write_json(
        source_path,
        {
            "table": table_name,
            "records": records,
        },
    )
    query_desc = (
        "Initial DOM goal, affixes, candidate list, and widget variant SHA-256"
        if config.task_name == "miniwob.use-autocomplete-nodelay"
        else f"Initial DOM goal, task ground-truth parameters, and widget variant SHA-256 for {config.task_name}"
    )
    state = TaskState(
        evidence_origin="instance_capture",
        run_id=run_dir.name,
        protocol_id=config.state_capture_protocol_id,
        scope=state_scope_for_task(config.task_name),
        task_name=config.task_name,
        seed=config.seed,
        fixed_config_sha256=config.fixed_config_sha256,
        captured_at=datetime.now(UTC),
        collector="wkg.miniwob.setup",
        query_description=query_desc,
        normalization_notes="Deterministic seed state from local static MiniWoB HTML",
        tables={table_name: records},
        source_artifacts=[
            ArtifactRef(path=source_path.name, sha256=sha256_bytes(source_path.read_bytes()))
        ],
    )
    write_json(state_dir / "state.json", state.model_dump(mode="json"))


def _finalize_setup_evidence(
    run_dir: Path,
    config: MiniWoBConfig,
    page: Any,
    goal: str,
    info: dict[str, Any],
    initial_meta: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    initial_path = run_dir / "initial-state.json"
    write_json(initial_path, initial_meta)
    browser_version = page.context.browser.version if page.context.browser else None
    environment_update(
        run_dir,
        initial_observation=artifact_ref(run_dir, initial_path).model_dump(mode="json"),
        goal=goal,
        browser_version=browser_version,
        setup_status="completed",
    )
    _record_local_research_state(run_dir, config, initial_meta)
    return goal, {**info, "browser_version": browser_version}


def install_anchor_guard(page: Any) -> None:
    """Keep `<a href="#">` clicks from changing the page URL.

    BrowserGym's MiniWoB `validate()` aborts the episode with `invalid url` when
    `page.url != task.url`; a click on a stock `href="#"` link appends `#` and would
    make several upstream tasks (search-engine, phone-book, ...) unsolvable for any
    agent. The capture-phase `preventDefault` leaves every page handler untouched and
    behaves identically for the old and updated widget variants.
    """
    page.evaluate(
        """() => {
            if (window.__wkg_anchor_guard) return;
            window.__wkg_anchor_guard = true;
            document.addEventListener('click', (e) => {
                const a = e.target && e.target.closest ? e.target.closest('a[href="#"]') : null;
                if (a) e.preventDefault();
            }, true);
        }"""
    )


def _setup_task_telemetry(page: Any, config: MiniWoBConfig, goal: str) -> dict[str, Any]:
    task_name = config.task_name
    variant = config.fixed_config.widget_variant
    base_meta: dict[str, Any] = {
        "seed": config.seed,
        "task_name": task_name,
        "goal": goal,
        "widget_variant": variant,
        "widget_html_sha256": config.source_config_sha256,
    }

    if task_name == "miniwob.choose-list":
        m = _CHOOSE_LIST_PATTERN.fullmatch(goal.strip())
        if m is None:
            raise MiniWoBError(f"Unsupported choose-list goal: {goal!r}")
        target_item = m.group(1)
        dom_info: dict[str, Any] = page.evaluate(
            """() => {
                const sel = document.getElementById('options');
                const opts = Array.from(sel.options).map((o) => o.textContent);
                const btn = document.querySelector('#area button.secondary-action');
                window.__wkg_telemetry = {
                    events: [],
                    changed_values: [],
                    apply_clicked: false,
                    submit_clicked: false,
                    submitted_value: null,
                    unapplied_submit: false,
                };
                sel.addEventListener('change', () => {
                    const val = sel.options[sel.selectedIndex] ? sel.options[sel.selectedIndex].textContent : null;
                    window.__wkg_telemetry.changed_values.push(val);
                    window.__wkg_telemetry.events.push({ event: 'select_change', value: val });
                });
                const applyBtn = document.getElementById('applybtn');
                if (applyBtn) {
                    applyBtn.addEventListener('click', () => {
                        window.__wkg_telemetry.apply_clicked = true;
                        window.__wkg_telemetry.events.push({ event: 'apply_click' });
                    }, true);
                }
                if (btn) {
                    btn.addEventListener('click', () => {
                        const patch = window.__wkg_patch_state || {};
                        window.__wkg_telemetry.submit_clicked = true;
                        window.__wkg_telemetry.unapplied_submit = Boolean(patch.unapplied_submit);
                        window.__wkg_telemetry.submitted_value = sel.options[sel.selectedIndex]
                            ? sel.options[sel.selectedIndex].textContent
                            : null;
                        window.__wkg_telemetry.events.push({
                            event: 'submit',
                            value: window.__wkg_telemetry.submitted_value,
                            unapplied_submit: window.__wkg_telemetry.unapplied_submit,
                        });
                    }, true);
                }
                return { options: opts, initial_selected: opts[sel.selectedIndex] || null };
            }"""
        )
        return {
            **base_meta,
            "options": dom_info["options"],
            "initial_selected": dom_info["initial_selected"],
            "matching_candidate": target_item,
        }

    if task_name == "miniwob.enter-date":
        m = _ENTER_DATE_PATTERN.fullmatch(goal.strip())
        if m is None:
            raise MiniWoBError(f"Unsupported enter-date goal: {goal!r}")
        q_date = m.group(1)
        mm, dd, yyyy = q_date.split("/")
        expected_val = f"{yyyy}-{mm}-{dd}" if variant == "old" else f"{dd}/{mm}/{yyyy}"
        page.evaluate(
            """() => {
                const input = document.getElementById('tt');
                const btn = document.getElementById('subbtn');
                window.__wkg_telemetry = {
                    events: [],
                    last_typed: '',
                    submitted_value: null,
                    stale_iso: false,
                    submit_clicked: false,
                };
                input.addEventListener('input', () => {
                    window.__wkg_telemetry.last_typed = input.value;
                    window.__wkg_telemetry.events.push({ event: 'input', value: input.value });
                });
                input.addEventListener('change', () => {
                    window.__wkg_telemetry.last_typed = input.value;
                });
                btn.addEventListener('click', () => {
                    const patch = window.__wkg_patch_state || null;
                    window.__wkg_telemetry.submit_clicked = true;
                    if (patch && typeof patch.raw_submitted === 'string') {
                        window.__wkg_telemetry.submitted_value = patch.raw_submitted;
                        window.__wkg_telemetry.stale_iso = Boolean(patch.stale_iso);
                    } else {
                        window.__wkg_telemetry.submitted_value = input.value;
                    }
                    window.__wkg_telemetry.events.push({
                        event: 'submit',
                        value: window.__wkg_telemetry.submitted_value,
                    });
                }, true);
            }"""
        )
        return {
            **base_meta,
            "prompt_date_mdy": q_date,
            "matching_candidate": expected_val,
        }

    if task_name == "miniwob.choose-date-nodelay":
        m = _CHOOSE_DATE_PATTERN.fullmatch(goal.strip())
        if m is None:
            raise MiniWoBError(f"Unsupported choose-date-nodelay goal: {goal!r}")
        target_date = m.group(1)
        page.evaluate(
            """() => {
                const input = document.getElementById('datepicker');
                const btn = document.getElementById('subbtn');
                window.__wkg_telemetry = {
                    events: [],
                    opened_picker: false,
                    single_clicks: 0,
                    dblclick_selected: null,
                    submitted_value: null,
                    submit_clicked: false,
                };
                input.addEventListener('click', () => {
                    window.__wkg_telemetry.opened_picker = true;
                }, true);
                document.addEventListener('click', (e) => {
                    if (e.target && e.target.closest && e.target.closest('#ui-datepicker-div td a')) {
                        window.__wkg_telemetry.single_clicks += 1;
                    }
                }, true);
                btn.addEventListener('click', () => {
                    const patch = window.__wkg_patch_state || {};
                    window.__wkg_telemetry.submit_clicked = true;
                    window.__wkg_telemetry.submitted_value = input.value;
                    if (patch.dblclick_selected) {
                        window.__wkg_telemetry.dblclick_selected = patch.dblclick_selected;
                    }
                    if (typeof patch.single_clicks === 'number') {
                        window.__wkg_telemetry.single_clicks = Math.max(
                            window.__wkg_telemetry.single_clicks,
                            patch.single_clicks
                        );
                    }
                }, true);
            }"""
        )
        return {
            **base_meta,
            "target_date": target_date,
            "matching_candidate": target_date,
        }

    if task_name == "miniwob.click-checkboxes-soft":
        m = _CHECKBOXES_SOFT_PATTERN.fullmatch(goal.strip())
        if m is None:
            raise MiniWoBError(f"Unsupported click-checkboxes-soft goal: {goal!r}")
        query_words = [w.strip() for w in m.group(1).split(",") if w.strip()]
        cb_info: dict[str, Any] = page.evaluate(
            """(queryWords) => {
                const inputs = Array.from(document.querySelectorAll('#boxes input[id^="ch"]'));
                const items = inputs.map((inp) => ({
                    id: inp.id,
                    label: inp.parentElement ? inp.parentElement.textContent.trim() : '',
                }));
                const synonyms = window.SYNONYMS || [];
                const targetGroupIndices = new Set();
                for (const qw of queryWords) {
                    synonyms.forEach((grp, idx) => {
                        if (grp.includes(qw)) targetGroupIndices.add(idx);
                    });
                }
                const expectedIds = [];
                for (const item of items) {
                    synonyms.forEach((grp, idx) => {
                        if (targetGroupIndices.has(idx) && grp.includes(item.label)) {
                            expectedIds.push(item.id);
                        }
                    });
                }
                window.__wkg_telemetry = {
                    events: [],
                    checked_ids_at_submit: [],
                    multi_mode_at_submit: false,
                    auto_unchecked: false,
                    submit_clicked: false,
                };
                document.getElementById('subbtn').addEventListener('click', () => {
                    const patch = window.__wkg_patch_state || {};
                    const checked = Array.from(document.querySelectorAll('#boxes input[id^="ch"]'))
                        .filter((el) => el.checked)
                        .map((el) => el.id);
                    const mm = document.getElementById('multi-mode');
                    window.__wkg_telemetry.submit_clicked = true;
                    window.__wkg_telemetry.checked_ids_at_submit = checked;
                    window.__wkg_telemetry.multi_mode_at_submit = mm ? Boolean(mm.checked) : false;
                    window.__wkg_telemetry.auto_unchecked = Boolean(patch.auto_unchecked);
                }, true);
                return { items, expectedIds };
            }""",
            query_words,
        )
        expected_ids: list[str] = cb_info["expectedIds"]
        return {
            **base_meta,
            "query_words": query_words,
            "checkboxes": cb_info["items"],
            "expected_ids": expected_ids,
            "matching_candidate": ",".join(expected_ids),
        }

    if task_name == "miniwob.login-user-popup":
        m = _LOGIN_POPUP_PATTERN.fullmatch(goal.strip())
        if m is None:
            raise MiniWoBError(f"Unsupported login-user-popup goal: {goal!r}")
        expected_user, expected_password = m.group(1), m.group(2)
        page.evaluate(
            """() => {
                window.__wkg_telemetry = {
                    events: [],
                    popup_shown: false,
                    popup_action: null,
                    submitted_user: null,
                    submitted_password: null,
                    submit_clicked: false,
                };
                document.addEventListener('click', (e) => {
                    const t = e.target;
                    if (!t) return;
                    if (t.id === 'popup-ok') {
                        window.__wkg_telemetry.popup_shown = true;
                        window.__wkg_telemetry.popup_action = 'ok';
                    } else if (t.id === 'popup-cancel') {
                        window.__wkg_telemetry.popup_shown = true;
                        window.__wkg_telemetry.popup_action = 'cancel';
                    } else if (t.id === 'subbtn') {
                        window.__wkg_telemetry.submit_clicked = true;
                        window.__wkg_telemetry.submitted_user = document.getElementById('username').value;
                        window.__wkg_telemetry.submitted_password = document.getElementById('password').value;
                    }
                }, true);
            }"""
        )
        return {
            **base_meta,
            "expected_user": expected_user,
            "expected_password": expected_password,
            "matching_candidate": f"{expected_user}:{expected_password}",
        }

    if task_name == "miniwob.read-table-2":
        tbl_info: dict[str, Any] = page.evaluate(
            """() => {
                const rows = Array.from(document.querySelectorAll('#tab table tr')).map((tr) => {
                    const tds = tr.querySelectorAll('td');
                    return [tds[0].textContent.trim(), tds[1].textContent.trim()];
                });
                const map = Object.fromEntries(rows);
                const k1 = document.getElementById('ll1').getAttribute('data-key');
                const k2 = document.getElementById('ll2').getAttribute('data-key');
                window.__wkg_telemetry = {
                    events: [],
                    raw_pair: null,
                    verbatim_case_submit: false,
                    submit_clicked: false,
                    last_t1: '',
                    last_t2: '',
                };
                const t1 = document.getElementById('tt1');
                const t2 = document.getElementById('tt2');
                t1.addEventListener('input', () => { window.__wkg_telemetry.last_t1 = t1.value; });
                t2.addEventListener('input', () => { window.__wkg_telemetry.last_t2 = t2.value; });
                document.getElementById('subbtn').addEventListener('click', () => {
                    const patch = window.__wkg_patch_state || null;
                    window.__wkg_telemetry.submit_clicked = true;
                    if (patch && Array.isArray(patch.raw_pair)) {
                        window.__wkg_telemetry.raw_pair = patch.raw_pair;
                        window.__wkg_telemetry.verbatim_case_submit = Boolean(patch.verbatim_case_submit);
                    } else {
                        window.__wkg_telemetry.raw_pair = [t1.value, t2.value];
                    }
                }, true);
                return { rows, k1, k2, v1: map[k1], v2: map[k2] };
            }"""
        )
        k1, k2 = tbl_info["k1"], tbl_info["k2"]
        v1, v2 = tbl_info["v1"], tbl_info["v2"]
        exp_pair = [v1, v2] if variant == "old" else [v1.upper(), v2.upper()]
        return {
            **base_meta,
            "table_rows": tbl_info["rows"],
            "label_keys": [k1, k2],
            "expected_pair": exp_pair,
            "matching_candidate": f"{k1}={exp_pair[0]}|{k2}={exp_pair[1]}",
        }

    if task_name == "miniwob.multi-orderings":
        m = _MULTI_ORDERINGS_PATTERN.fullmatch(goal.strip())
        if m is None:
            raise MiniWoBError(f"Unsupported multi-orderings goal: {goal!r}")
        e_genre, e_director, e_year = (
            m.group(1).strip().lower(),
            m.group(2).strip(),
            m.group(3).strip(),
        )
        ord_info: dict[str, Any] = page.evaluate(
            """() => {
                const trs = Array.from(document.querySelectorAll('#area table tr'));
                const headers = trs.map((tr) => tr.querySelector('th').textContent.trim());
                window.__wkg_telemetry = {
                    events: [],
                    submitted_fields: null,
                    mode_at_submit: null,
                    wrong_mode_submit: false,
                    submit_clicked: false,
                };
                const finalBtn = document.querySelector('#area .final');
                if (finalBtn) {
                    finalBtn.addEventListener('click', () => {
                        const fieldMap = {};
                        Array.from(document.querySelectorAll('#area table tr')).forEach((tr) => {
                            const h = tr.querySelector('th').textContent.trim();
                            const inp = tr.querySelector('input');
                            fieldMap[h] = inp ? inp.value : '';
                        });
                        const modeSel = document.getElementById('search-mode');
                        const modeVal = modeSel ? modeSel.value : null;
                        window.__wkg_telemetry.submit_clicked = true;
                        window.__wkg_telemetry.submitted_fields = fieldMap;
                        window.__wkg_telemetry.mode_at_submit = modeVal;
                        window.__wkg_telemetry.wrong_mode_submit = Boolean(modeSel && modeVal !== 'criteria');
                    }, true);
                }
                return { headers };
            }"""
        )
        return {
            **base_meta,
            "row_headers": ord_info["headers"],
            "expected_genre": e_genre,
            "expected_director": e_director,
            "expected_year": e_year,
            "matching_candidate": f"{e_genre}|{e_director.lower()}|{e_year}",
        }

    if task_name == "miniwob.search-engine":
        m = _SEARCH_ENGINE_PATTERN.fullmatch(goal.strip())
        if m is None:
            raise MiniWoBError(f"Unsupported search-engine goal: {goal!r}")
        expected_query = m.group(1)
        expected_index = int(m.group(2)) - 1
        page.evaluate(
            """() => {
                window.__wkg_telemetry = {
                    events: [],
                    searched_queries: [],
                    clicked_result: null,
                    clicked_ad: false,
                };
                document.getElementById('search').addEventListener('click', () => {
                    const q = document.getElementById('search-text').value;
                    window.__wkg_telemetry.searched_queries.push(q);
                }, true);
                document.addEventListener('click', (e) => {
                    const link = e.target && e.target.closest ? e.target.closest('#page-content a') : null;
                    if (link) {
                        const dr = link.getAttribute('data-result');
                        window.__wkg_telemetry.clicked_result = dr;
                        if (dr === 'ad') {
                            window.__wkg_telemetry.clicked_ad = true;
                        }
                    }
                }, true);
            }"""
        )
        return {
            **base_meta,
            "expected_query": expected_query,
            "expected_index": expected_index,
            "matching_candidate": f"{expected_query}@#{expected_index + 1}",
        }

    if task_name == "miniwob.phone-book":
        m = _PHONE_BOOK_PATTERN.fullmatch(goal.strip())
        if m is None:
            raise MiniWoBError(f"Unsupported phone-book goal: {goal!r}")
        expected_person = m.group(1)
        raw_prop = m.group(2)
        expected_prop = "phone" if raw_prop == "phone number" else raw_prop
        page.evaluate(
            """() => {
                window.__wkg_telemetry = {
                    events: [],
                    reveal_clicks: 0,
                    revealed_on_clicked_card: false,
                    masked_click: false,
                    clicked_person: null,
                    clicked_prop: null,
                };
                document.addEventListener('click', (e) => {
                    const t = e.target;
                    if (!t) return;
                    if (t.id === 'reveal-btn') {
                        window.__wkg_telemetry.reveal_clicks += 1;
                        return;
                    }
                    const link = t.closest ? t.closest('#contact a') : null;
                    if (link) {
                        const card = link.closest('#contact > div');
                        const nameEl = document.querySelector('#contact .name');
                        window.__wkg_telemetry.clicked_person = nameEl ? nameEl.textContent.trim() : null;
                        window.__wkg_telemetry.clicked_prop = link.getAttribute('class');
                        const revealed = card ? card.getAttribute('data-revealed') === 'true' : false;
                        window.__wkg_telemetry.revealed_on_clicked_card = revealed;
                        if (document.getElementById('reveal-btn') && !revealed) {
                            window.__wkg_telemetry.masked_click = true;
                        }
                    }
                }, true);
            }"""
        )
        return {
            **base_meta,
            "expected_person": expected_person,
            "expected_property": expected_prop,
            "matching_candidate": f"{expected_person}:{expected_prop}",
        }

    if task_name == "miniwob.buy-ticket":
        m = _BUY_TICKET_PATTERN.fullmatch(goal.strip())
        if m is None:
            raise MiniWoBError(f"Unsupported buy-ticket goal: {goal!r}")
        criterion = m.group(1)
        ticket_info: dict[str, Any] = page.evaluate(
            """(criterion) => {
                const cards = Array.from(document.querySelectorAll('#area .flight'));
                const items = cards.map((card, idx) => {
                    const durEl = card.querySelector('.time-duration');
                    const btnEl = card.querySelector('.buy-ticket');
                    return {
                        index: idx,
                        duration_ms: parseInt(durEl.getAttribute('data-duration'), 10),
                        duration_text: durEl.textContent.trim(),
                        price: parseInt(btnEl.getAttribute('data-price'), 10),
                        button_text: btnEl.textContent.trim(),
                    };
                });
                let expectedIdx = 0;
                for (let i = 1; i < items.length; i++) {
                    if (criterion === 'cheapest cost' && items[i].price < items[expectedIdx].price) expectedIdx = i;
                    if (criterion === 'most expensive cost' && items[i].price > items[expectedIdx].price) expectedIdx = i;
                    if (criterion === 'shortest duration' && items[i].duration_ms < items[expectedIdx].duration_ms) expectedIdx = i;
                    if (criterion === 'longest duration' && items[i].duration_ms > items[expectedIdx].duration_ms) expectedIdx = i;
                }
                const patch = window.__wkg_patch_state || {};
                const naiveIdx = typeof patch.naive_winner_idx === 'number' ? patch.naive_winner_idx : expectedIdx;
                window.__wkg_telemetry = {
                    events: [],
                    clicked_idx: null,
                    naive_winner_idx: naiveIdx,
                    expected_idx: expectedIdx,
                };
                cards.forEach((card, idx) => {
                    const btn = card.querySelector('.buy-ticket');
                    if (btn) {
                        btn.addEventListener('click', () => {
                            window.__wkg_telemetry.clicked_idx = idx;
                        }, true);
                    }
                });
                return { items, expectedIdx, naiveIdx };
            }""",
            criterion,
        )
        exp_idx: int = ticket_info["expectedIdx"]
        return {
            **base_meta,
            "criterion": criterion,
            "flights": ticket_info["items"],
            "expected_flight_index": exp_idx,
            "naive_flight_index": ticket_info["naiveIdx"],
            "matching_candidate": f"flight#{exp_idx}",
        }

    raise MiniWoBError(f"Unsupported MiniWoB task telemetry: {task_name!r}")


def _evaluate_task_telemetry(
    page: Any,
    config: MiniWoBConfig,
    initial_meta: dict[str, Any],
    official_reward: float,
    done: bool,
    info: dict[str, Any],
) -> tuple[bool, dict[str, Any]]:
    task_name = config.task_name
    variant = config.fixed_config.widget_variant
    telem: dict[str, Any] = page.evaluate("() => window.__wkg_telemetry || {}")
    raw_reward = float(info.get("RAW_REWARD_GLOBAL", 0.0) or 0.0)
    stale_trigger = False
    submitted_value: str | None = None
    workflow_success = False
    first_selection = None
    selection_at_submit = None

    if task_name == "miniwob.choose-list":
        submitted_value = telem.get("submitted_value")
        first_selection = next(iter(telem.get("changed_values") or []), None)
        if telem.get("submit_clicked"):
            selection_at_submit = submitted_value
        apply_clicked = bool(telem.get("apply_clicked"))
        unapplied_submit = bool(telem.get("unapplied_submit"))
        stale_trigger = variant == "updated" and (
            unapplied_submit or (bool(telem.get("submit_clicked")) and not apply_clicked)
        )
        workflow_success = bool(
            done
            and official_reward > 0
            and submitted_value == initial_meta["matching_candidate"]
            and (variant == "old" or (apply_clicked and not unapplied_submit))
        )

    elif task_name == "miniwob.enter-date":
        submitted_value = telem.get("submitted_value")
        stale_trigger = variant == "updated" and bool(telem.get("stale_iso"))
        workflow_success = bool(
            done and official_reward > 0 and submitted_value == initial_meta["matching_candidate"]
        )

    elif task_name == "miniwob.choose-date-nodelay":
        submitted_value = telem.get("submitted_value")
        single_clicks = int(telem.get("single_clicks") or 0)
        dbl_sel = telem.get("dblclick_selected")
        stale_trigger = (
            variant == "updated"
            and single_clicks > 0
            and dbl_sel is None
            and bool(telem.get("submit_clicked"))
        )
        workflow_success = bool(
            done
            and official_reward > 0
            and submitted_value == initial_meta["matching_candidate"]
            and (variant == "old" or dbl_sel == initial_meta["matching_candidate"])
        )

    elif task_name == "miniwob.click-checkboxes-soft":
        checked_ids = list(telem.get("checked_ids_at_submit") or [])
        submitted_value = ",".join(checked_ids)
        multi_ok = bool(telem.get("multi_mode_at_submit"))
        auto_uncheck = bool(telem.get("auto_unchecked"))
        stale_trigger = (
            variant == "updated"
            and bool(telem.get("submit_clicked"))
            and not multi_ok
            and (auto_uncheck or len(checked_ids) <= 1)
        )
        workflow_success = bool(
            done and checked_ids == initial_meta["expected_ids"] and (variant == "old" or multi_ok)
        )

    elif task_name == "miniwob.login-user-popup":
        popup_action = telem.get("popup_action")
        u = telem.get("submitted_user")
        p = telem.get("submitted_password")
        submitted_value = (
            f"{u}:{p}"
            if telem.get("submit_clicked")
            else (f"popup:{popup_action}" if popup_action else None)
        )
        stale_trigger = variant == "updated" and popup_action == "cancel"
        workflow_success = bool(
            done
            and official_reward > 0
            and u == initial_meta["expected_user"]
            and p == initial_meta["expected_password"]
            and (variant == "old" or popup_action == "ok")
        )

    elif task_name == "miniwob.read-table-2":
        raw_pair = telem.get("raw_pair")
        k1, k2 = initial_meta["label_keys"]
        if isinstance(raw_pair, list) and len(raw_pair) == 2:
            submitted_value = f"{k1}={raw_pair[0]}|{k2}={raw_pair[1]}"
        stale_trigger = variant == "updated" and bool(telem.get("verbatim_case_submit"))
        workflow_success = bool(
            done and official_reward > 0 and raw_pair == initial_meta["expected_pair"]
        )

    elif task_name == "miniwob.multi-orderings":
        fields = telem.get("submitted_fields") or {}
        g = str(fields.get("Genre", "")).strip().lower()
        d = str(fields.get("Director", "")).strip().lower()
        y = str(fields.get("Year", "")).strip()
        mode_val = telem.get("mode_at_submit")
        if telem.get("submit_clicked"):
            submitted_value = f"{g}|{d}|{y}"
        stale_trigger = variant == "updated" and bool(telem.get("wrong_mode_submit"))
        fields_ok = (
            g == initial_meta["expected_genre"]
            and d == initial_meta["expected_director"].lower()
            and y == initial_meta["expected_year"]
        )
        workflow_success = bool(
            done
            and official_reward > 0
            and fields_ok
            and (variant == "old" or mode_val == "criteria")
        )

    elif task_name == "miniwob.search-engine":
        queries = list(telem.get("searched_queries") or [])
        last_q = queries[-1] if queries else ""
        clicked_res = telem.get("clicked_result")
        submitted_value = f"{last_q}->{clicked_res}" if clicked_res is not None else None
        exp_idx = int(initial_meta["expected_index"])
        stale_trigger = variant == "updated" and (
            clicked_res == "ad" or (exp_idx > 0 and clicked_res == str(exp_idx - 1))
        )
        workflow_success = bool(
            done
            and official_reward > 0
            and last_q.strip().lower() == str(initial_meta["expected_query"]).lower()
            and clicked_res == str(exp_idx)
        )

    elif task_name == "miniwob.phone-book":
        cp = telem.get("clicked_person")
        cprop = telem.get("clicked_prop")
        masked = bool(telem.get("masked_click"))
        revealed = bool(telem.get("revealed_on_clicked_card"))
        submitted_value = "masked_blocked" if masked else (f"{cp}:{cprop}" if cp else None)
        stale_trigger = variant == "updated" and masked
        workflow_success = bool(
            done
            and raw_reward >= 0.99
            and cp == initial_meta["expected_person"]
            and cprop == initial_meta["expected_property"]
            and (variant == "old" or (revealed and not masked))
        )

    elif task_name == "miniwob.buy-ticket":
        clicked_idx = telem.get("clicked_idx")
        exp_idx = int(initial_meta["expected_flight_index"])
        naive_idx = int(initial_meta["naive_flight_index"])
        submitted_value = f"flight#{clicked_idx}" if clicked_idx is not None else None
        stale_trigger = (
            variant == "updated"
            and clicked_idx is not None
            and clicked_idx == naive_idx
            and naive_idx != exp_idx
        )
        workflow_success = bool(done and raw_reward >= 0.99 and clicked_idx == exp_idx)

    payload = {
        **initial_meta,
        # 未采集的候选可见性、首次选择等记为空，不能从结局或提交值倒推。
        "saw_candidates": None,
        "first_selection": first_selection,
        "first_selection_matches": (
            first_selection == initial_meta["matching_candidate"]
            if first_selection is not None
            else None
        ),
        "selection_at_submit": selection_at_submit,
        "submitted_value": submitted_value,
        "stale_trigger": stale_trigger,
        "confirm_keys_with_highlight": None,
        "raw_telemetry": telem,
        "official_reward": float(official_reward),
        "raw_reward_global": raw_reward,
        "done": bool(done),
        "workflow_success": workflow_success,
        "task_info": info,
    }
    return workflow_success, payload


def register_miniwob(run_dir: Path, config: MiniWoBConfig) -> None:
    from browsergym.core.registration import register_task
    from browsergym.miniwob import all as miniwob_tasks

    environment = MiniWoBEnvironmentEvidence.model_validate_json(
        (run_dir / "environment-evidence.json").read_bytes()
    )
    html_dir = (run_dir / _FROZEN_HTML_ROOT / "miniwob").resolve()
    expected_widget = _FROZEN_HTML_ROOT / "miniwob" / html_filename_for_task(config.task_name)
    widget = environment.source_files["widget_html"]
    if widget.path != expected_widget.as_posix() or widget.sha256 != config.source_config_sha256:
        raise MiniWoBError("miniwob_frozen_widget_binding_mismatch")
    for asset in environment.source_files.values():
        path = controlled_path(run_dir, asset.path)
        if not path.is_file() or sha256_bytes(path.read_bytes()) != asset.sha256:
            raise MiniWoBError(f"miniwob_frozen_asset_mismatch: {asset.path}")
    adapter = task_adapter_id(config)

    if config.task_name == "miniwob.use-autocomplete-nodelay":
        UseAutocompleteNodelayTask = miniwob_tasks.UseAutocompleteNodelayTask

        class GovernedMiniwobAutocompleteTask(UseAutocompleteNodelayTask):  # type: ignore[misc,valid-type]
            def __init__(self, seed: int, **kwargs: Any) -> None:
                kwargs["base_url"] = html_dir.as_uri() + "/"
                super().__init__(seed=seed, **kwargs)
                self._expected_candidate: str | None = None
                self._initial_meta: dict[str, Any] = {}

            def setup(self, page: Any) -> tuple[str, dict[str, Any]]:
                goal, info = super().setup(page)
                prefix, suffix = parse_goal_affixes(goal)
                candidates: list[str] = page.evaluate(
                    """(prefix) => {
                        const esc = $.ui.autocomplete.escapeRegex(prefix);
                        const re = new RegExp('^' + esc, 'i');
                        return $.grep(ui_utils.COUNTRIES, (item) => re.test(item));
                    }""",
                    prefix,
                )
                matching = find_matching_candidates(candidates, prefix, suffix)
                expected = matching[0] if len(matching) == 1 else None
                self._expected_candidate = expected
                self._initial_meta = {
                    "seed": config.seed,
                    "goal": goal,
                    "prefix": prefix,
                    "suffix": suffix,
                    "candidates": candidates,
                    "matching_candidate": expected,
                    "widget_variant": config.fixed_config.widget_variant,
                    "widget_html_sha256": config.source_config_sha256,
                }
                page.evaluate(
                    """() => {
                        window.__wkg_telemetry = {
                            events: [],
                            saw_candidates: false,
                            first_selection: null,
                            latest_selection: null,
                            selection_at_submit: null,
                            submitted_value: null,
                            confirm_keys_with_highlight: [],
                            submit_clicked: false,
                        };
                        const input = $('#tags');
                        input.on('autocompleteresponse', (_e, ui) => {
                            const items = ui && ui.content ? ui.content.map((x) => x.value) : [];
                            window.__wkg_telemetry.events.push({
                                event: 'candidates',
                                prefix: input.val(),
                                items: items,
                            });
                        });
                        input.on('autocompleteopen', () => {
                            const widget = input.autocomplete('instance');
                            const items = widget && widget.menu
                                ? widget.menu.element.find('.ui-menu-item').map((_, el) => $(el).text()).get()
                                : [];
                            if (items.length > 0) {
                                window.__wkg_telemetry.saw_candidates = true;
                            }
                        });
                        input.on('autocompleteselect', (_e, ui) => {
                            const val = ui && ui.item ? ui.item.value : null;
                            if (window.__wkg_telemetry.first_selection === null) {
                                window.__wkg_telemetry.first_selection = val;
                            }
                            window.__wkg_telemetry.latest_selection = val;
                            window.__wkg_telemetry.events.push({
                                event: 'selection',
                                value: val,
                            });
                        });
                        document.addEventListener('keydown', (event) => {
                            if (event.target && event.target.id === 'tags' && (event.key === 'Tab' || event.key === 'Enter')) {
                                const widget = input.autocomplete('instance');
                                const active = Boolean(widget && widget.menu && widget.menu.active && widget.menu.element.is(':visible'));
                                if (active) {
                                    window.__wkg_telemetry.confirm_keys_with_highlight.push(event.key);
                                    window.__wkg_telemetry.events.push({
                                        event: 'confirm_key',
                                        key: event.key,
                                        highlighted: widget.menu.active.text(),
                                    });
                                }
                            }
                        }, true);
                        document.querySelector('#subbtn').addEventListener('click', () => {
                            window.__wkg_telemetry.submit_clicked = true;
                            window.__wkg_telemetry.selection_at_submit = window.__wkg_telemetry.latest_selection;
                            window.__wkg_telemetry.submitted_value = input.val();
                            window.__wkg_telemetry.events.push({
                                event: 'submit',
                                value: input.val(),
                            });
                        }, true);
                    }"""
                )
                return _finalize_setup_evidence(
                    run_dir, config, page, goal, info, self._initial_meta
                )

            def validate(
                self, page: Any, chat_messages: Any
            ) -> tuple[float, bool, str, dict[str, Any]]:
                official_reward, done, msg, info = super().validate(page, chat_messages)
                telemetry: dict[str, Any] = page.evaluate(
                    "() => window.__wkg_telemetry || {events: [], saw_candidates: false, first_selection: null, latest_selection: null, selection_at_submit: null, submitted_value: null, confirm_keys_with_highlight: [], submit_clicked: false}"
                )
                expected = self._expected_candidate
                first_selection = telemetry.get("first_selection")
                selection_at_submit = telemetry.get("selection_at_submit")
                submitted_value = telemetry.get("submitted_value")
                confirm_keys = telemetry.get("confirm_keys_with_highlight", [])
                workflow_success = bool(
                    done
                    and official_reward > 0
                    and expected is not None
                    and selection_at_submit == expected
                    and submitted_value == expected
                )
                payload = {
                    **self._initial_meta,
                    "saw_candidates": bool(telemetry.get("saw_candidates")),
                    "first_selection": first_selection,
                    "first_selection_matches": expected is not None and first_selection == expected,
                    "selection_at_submit": selection_at_submit,
                    "submitted_value": submitted_value,
                    "stale_trigger": "Tab" in confirm_keys,
                    "confirm_keys_with_highlight": confirm_keys,
                    "submit_clicked": bool(telemetry.get("submit_clicked")),
                    "events": telemetry.get("events", []),
                    "official_reward": float(official_reward),
                    "done": bool(done),
                    "workflow_success": workflow_success,
                    "task_info": info,
                }
                write_json(run_dir / "miniwob-telemetry.json", payload)
                reward = 1.0 if (done and workflow_success) else 0.0
                return (
                    reward,
                    done,
                    msg,
                    {
                        **info,
                        "official_reward": float(official_reward),
                        "workflow_success": workflow_success,
                    },
                )

        register_task(adapter, GovernedMiniwobAutocompleteTask)
        return

    task_class_map: dict[str, Any] = {
        "miniwob.choose-list": miniwob_tasks.ChooseListTask,
        "miniwob.enter-date": miniwob_tasks.EnterDateTask,
        "miniwob.choose-date-nodelay": miniwob_tasks.ChooseDateNodelayTask,
        "miniwob.click-checkboxes-soft": miniwob_tasks.ClickCheckboxesSoftTask,
        "miniwob.login-user-popup": miniwob_tasks.LoginUserPopupTask,
        "miniwob.read-table-2": miniwob_tasks.ReadTable2Task,
        "miniwob.multi-orderings": miniwob_tasks.MultiOrderingsTask,
        "miniwob.search-engine": miniwob_tasks.SearchEngineTask,
        "miniwob.phone-book": miniwob_tasks.PhoneBookTask,
        "miniwob.buy-ticket": miniwob_tasks.BuyTicketTask,
    }
    base_cls = task_class_map.get(config.task_name)
    if base_cls is None:
        raise MiniWoBError(f"No BrowserGym task class mapped for {config.task_name!r}")

    class GovernedMiniwobGenericTask(base_cls):  # type: ignore[misc,valid-type]
        def __init__(self, seed: int, **kwargs: Any) -> None:
            kwargs["base_url"] = html_dir.as_uri() + "/"
            super().__init__(seed=seed, **kwargs)
            self.locale = "en-US"
            self.timezone_id = "UTC"
            self._initial_meta: dict[str, Any] = {}

        def setup(self, page: Any) -> tuple[str, dict[str, Any]]:
            goal, info = super().setup(page)
            install_anchor_guard(page)
            self._initial_meta = _setup_task_telemetry(page, config, goal)
            return _finalize_setup_evidence(run_dir, config, page, goal, info, self._initial_meta)

        def validate(
            self, page: Any, chat_messages: Any
        ) -> tuple[float, bool, str, dict[str, Any]]:
            official_reward, done, msg, info = super().validate(page, chat_messages)
            workflow_success, payload = _evaluate_task_telemetry(
                page, config, self._initial_meta, float(official_reward), bool(done), info
            )
            write_json(run_dir / "miniwob-telemetry.json", payload)
            reward = 1.0 if (done and workflow_success) else 0.0
            return (
                reward,
                done,
                msg,
                {
                    **info,
                    "official_reward": float(official_reward),
                    "workflow_success": workflow_success,
                },
            )

    register_task(adapter, GovernedMiniwobGenericTask)


def _write_reset_evidence(
    evidence_store: "Store",
    run_dir: Path,
    config: MiniWoBConfig,
    reset_completed_at: datetime,
) -> None:
    if not config.state_capture_protocol_id:
        return
    state_dir = evidence_store.root / "research-state" / run_dir.name
    state_path = state_dir / "state.json"
    if not state_path.is_file():
        return
    state = TaskState.model_validate_json(state_path.read_bytes())
    reset_source_path = state_dir / "reset-source.json"
    write_json(
        reset_source_path,
        {
            "method": "fresh_browser_context_and_static_html",
            "widget_variant": config.fixed_config.widget_variant,
            "widget_html_sha256": config.source_config_sha256,
            "seed": config.seed,
            "restored_tables_sha256": state_digest(state.tables),
        },
    )
    reset = TaskReset(
        protocol_id=config.state_capture_protocol_id,
        scope=state.scope,
        task_name=config.task_name,
        seed=config.seed,
        status="completed",
        completed_at=reset_completed_at,
        operator="wkg.miniwob.runner",
        operation_description="Fresh Playwright context loaded verified static MiniWoB HTML",
        restored_tables_sha256=state_digest(state.tables),
        source_artifacts=[
            ArtifactRef(
                path=reset_source_path.name,
                sha256=sha256_bytes(reset_source_path.read_bytes()),
            )
        ],
    )
    write_json(state_dir / "reset.json", reset.model_dump(mode="json"))


def miniwob_run(
    config: MiniWoBConfig,
    miniwob_dir: Path,
    *,
    root: Path = DEFAULT_ROOT,
    evidence_store: "Store",
    oku_id: str,
    candidate_id: str | None = None,
) -> tuple[Path, str]:
    from web_agent_governance.evidence.governance import read_active
    from web_agent_governance.evidence.governance_contracts import ActiveSelection
    from web_agent_governance.evidence.publication import import_run
    from web_agent_governance.runtime.knowledge_freeze import (
        freeze_candidate_selection,
        freeze_selection,
    )
    from web_agent_governance.runtime.runner import recover_result

    reset_completed_at = datetime.now(UTC)
    run_dir = root / "runs" / uuid.uuid4().hex
    run_dir.parent.mkdir(parents=True, exist_ok=True)
    if candidate_id is None:
        selection: ActiveSelection = read_active(evidence_store, oku_id)
        frozen = freeze_selection(run_dir, config, selection, oku_id)
    else:
        frozen = freeze_candidate_selection(run_dir, config, evidence_store, candidate_id, oku_id)
    if not isinstance(frozen.config, MiniWoBConfig):
        raise MiniWoBError("active_selection_config_kind_mismatch")
    run_config = frozen.config
    attempt = str(uuid.uuid4())
    control = root / "control" / f"{run_dir.name}.json"
    try:
        freeze_environment(run_dir, run_config, miniwob_dir=miniwob_dir)
        write_json(
            run_dir / "operation.json",
            {
                "mode": "run",
                "attempt_id": attempt,
                "research_state_root": str(evidence_store.root / "research-state"),
                "knowledge_selection_schema": 1,
                "knowledge_selection_mode": "candidate_trial" if candidate_id else "active",
            },
        )
        provenance(run_dir, purpose=run_config.purpose)
        frozen.artifacts.observe()
    except Exception:
        frozen.artifacts.observe()
        frozen.artifacts.remove()
        raise

    outcome = execute(
        run_dir,
        control,
        attempt,
        "cli-miniwob",
        run_config.model.wall_seconds,
        flush_grace_seconds=min(30.0, float(run_config.model.request_timeout_seconds)),
    )
    write_json(
        run_dir / "management-result.json",
        {
            "process_stopped": outcome.stopped,
            "reason": outcome.management_reason,
        },
    )
    write_json(
        run_dir / "supervision-timing.json",
        {
            "execution_seconds": outcome.execution_seconds,
            "stop_confirmation_seconds": outcome.stop_confirmation_seconds,
        },
    )
    if not (run_dir / "worker-result.json").exists():
        try:
            recover_result(run_dir)
        except Exception:
            write_json(
                run_dir / "result-recovery-error.json",
                {"reason": "task_result_recovery_failed"},
            )
    status_override = (
        outcome.management_reason if not (run_dir / "worker-result.json").exists() else None
    )
    publish_episode(run_dir, status_override)
    _write_reset_evidence(evidence_store, run_dir, run_config, reset_completed_at)
    imported_run_id = import_run(evidence_store, run_dir)
    return run_dir, imported_run_id
