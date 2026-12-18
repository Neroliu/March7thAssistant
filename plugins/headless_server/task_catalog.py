"""Structured task catalog and config.yaml read/write bridge for March7thAssistant.

Reuses upstream utils/tasks.py, module/task_catalog.py, and module/settings_registry.py
without modifying any upstream files.
"""

from __future__ import annotations

import copy
import os
import tempfile
import threading
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML

# Cloud-compatible tasks (ordered for display in Web Console & API)
CLOUD_TASK_ORDER: tuple[str, ...] = (
    "main",
    "routine",
    "daily",
    "power",
    "currencywars",
    "currencywarsloop",
    "currencywarstemp",
    "divergent",
    "divergentloop",
    "divergenttemp",
    "unknowable",
    "unknowabletemp",
    "forgottenhall",
    "purefiction",
    "apocalyptic",
    "fight",
    "universe",
    "redemption",
    "kitchen",
    "character_export",
    "game",
    "notify",
    "screen_test",
)

# Extra task descriptions for actions outside module/task_catalog.TASKS
EXTRA_TASK_DESCRIPTIONS: dict[str, tuple[str, str]] = {
    "main": ("日常总览", "按完整运行顺序执行所有已开启的日常/周常任务"),
    "routine": ("日常总览", "执行日常与清体力流程"),
    "daily": ("日常任务", "完成当天的每日实训"),
    "power": ("日常任务", "按体力计划、培养目标或默认副本消耗开拓力"),
    "currencywars": ("周常 / 专项", "参加货币战争并获取每周积分"),
    "currencywarsloop": ("周常 / 专项", "循环运行货币战争"),
    "currencywarstemp": ("周常 / 专项", "中途接管当前货币战争对局"),
    "divergent": ("周常 / 专项", "运行一次差分宇宙"),
    "divergentloop": ("周常 / 专项", "循环运行差分宇宙"),
    "divergenttemp": ("周常 / 专项", "中途接管当前差分宇宙对局"),
    "unknowable": ("周常 / 专项", "运行模拟宇宙·不可知域"),
    "unknowabletemp": ("周常 / 专项", "中途接管当前不可知域对局"),
    "forgottenhall": ("周常 / 专项", "挑战混沌回忆"),
    "purefiction": ("周常 / 专项", "挑战虚构叙事"),
    "apocalyptic": ("周常 / 专项", "挑战末日幻影"),
    "fight": ("日常任务", "按地图路线大世界锄大地"),
    "universe": ("周常 / 专项", "运行模拟宇宙"),
    "redemption": ("工具任务", "使用兑换码领取奖励"),
    "kitchen": ("活动任务", "欢闹厨房活动自动化"),
    "character_export": ("工具任务", "导出角色面板数据"),
    "game": ("云游戏", "仅启动并进入云·星穹铁道"),
    "notify": ("工具任务", "发送测试消息推送"),
    "screen_test": ("工具任务", "界面可切换性自检"),
}

# Mapping from task action id to module.settings_registry page id
TASK_TO_SETTINGS_PAGE: dict[str, str] = {
    "main": "run",
    "routine": "daily",
    "daily": "daily",
    "power": "power",
    "currencywars": "currencywars",
    "currencywarsloop": "currencywars",
    "currencywarstemp": "currencywars",
    "divergent": "universe",
    "divergentloop": "universe",
    "divergenttemp": "universe",
    "unknowable": "universe",
    "unknowabletemp": "universe",
    "universe": "universe",
    "forgottenhall": "challenge",
    "purefiction": "challenge",
    "apocalyptic": "challenge",
    "fight": "fight",
    "redemption": "reward",
    "notify": "notify",
    "game": "cloud",
}

SECRET_KEY_SUBSTRINGS = ("token", "secret", "password", "api_key", "apikey", "webhook", "cookie", "key", "auth")


def _to_plain(value: Any) -> Any:
    """Convert ruamel.yaml CommentedMap / CommentedSeq to plain JSON-serializable Python types."""
    if isinstance(value, dict):
        return {str(k): _to_plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_plain(v) for v in value]
    return value


class M7aTaskCatalog:
    """Provides structured tasks, workflows, and atomic config.yaml access."""

    def __init__(self, repo_root: Path, data_dir: Path):
        self.repo_root = Path(repo_root).resolve()
        self.data_dir = Path(data_dir).resolve()
        self.example_path = self.repo_root / "assets" / "config" / "config.example.yaml"
        self.config_path = self.data_dir / "config.yaml"
        self.workflows_dir = self.data_dir / "workflows"
        self._lock = threading.RLock()

        self._secret_keys: set[str] = set()
        self._settings_by_page: dict[str, list[dict[str, Any]]] = {}
        self._load_metadata()

    @staticmethod
    def _new_yaml() -> YAML:
        """Return a fresh ruamel YAML instance.

        ruamel's YAML object keeps parser/composer/constructor state on the instance and is NOT
        thread-safe; sharing one across concurrent HTTP handler threads corrupts the scanner buffer
        (``IndexError: string index out of range`` / ``ComposerError: expected a single document``).
        """
        yml = YAML()
        yml.preserve_quotes = True
        return yml

    def _load_metadata(self) -> None:
        try:
            from module.settings_registry import SETTINGS, Scope

            for item in SETTINGS:
                page = item.page
                keys = list(item.keys)
                for k in keys:
                    if item.key_scope(k) == Scope.SECRET:
                        self._secret_keys.add(k)
                if keys:
                    self._settings_by_page.setdefault(page, []).append(
                        {
                            "id": item.id,
                            "title": item.title,
                            "section": item.section,
                            "keys": keys,
                            "subkey": item.subkey,
                            "scope": str(item.scope),
                        }
                    )
        except Exception:
            pass

    def _is_secret_key(self, key: str) -> bool:
        if key in self._secret_keys:
            return True
        low = key.lower()
        return any(part in low for part in SECRET_KEY_SUBSTRINGS) and (
            low.startswith("notify_") or low.endswith("_token") or low.endswith("_secret") or low.endswith("_password")
        )

    def _load_default_yaml(self) -> dict[str, Any]:
        if not self.example_path.is_file():
            return {}
        with self._lock:
            with open(self.example_path, "r", encoding="utf-8") as f:
                loaded = self._new_yaml().load(f)
        return _to_plain(loaded) if isinstance(loaded, dict) else {}

    def ensure_config_exists(self) -> Path:
        with self._lock:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            if not self.config_path.is_file() and self.example_path.is_file():
                defaults = self._new_yaml().load(self.example_path.read_text(encoding="utf-8"))
                if isinstance(defaults, dict):
                    defaults["cloud_game_enable"] = True
                    defaults["browser_headless_enable"] = True
                    defaults["browser_headless_restart_on_not_logged_in"] = False
                    defaults["browser_type"] = "chromium"
                    defaults["after_finish"] = "None"
                self._atomic_write_yaml(defaults)
            return self.config_path

    def _atomic_write_yaml(self, doc: Any) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".config_", suffix=".yaml.tmp", dir=str(self.data_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                self._new_yaml().dump(doc, f)
            os.replace(tmp, self.config_path)
        except Exception:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise

    def read_config(self, *, mask_secrets: bool = True) -> dict[str, Any]:
        with self._lock:
            merged = self._load_default_yaml()
            if self.config_path.is_file():
                try:
                    with open(self.config_path, "r", encoding="utf-8") as f:
                        user_cfg = self._new_yaml().load(f)
                    if isinstance(user_cfg, dict):
                        merged.update(_to_plain(user_cfg))
                except Exception:
                    pass
            if mask_secrets:
                for k in list(merged.keys()):
                    if self._is_secret_key(k) and merged[k]:
                        merged[k] = "***"
            return merged

    def update_config(self, updates: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(updates, dict):
            raise ValueError("config updates must be an object")
        with self._lock:
            self.ensure_config_exists()
            doc: Any = {}
            if self.config_path.is_file():
                with open(self.config_path, "r", encoding="utf-8") as f:
                    loaded = self._new_yaml().load(f)
                if isinstance(loaded, dict):
                    doc = loaded
            elif self.example_path.is_file():
                with open(self.example_path, "r", encoding="utf-8") as f:
                    loaded = self._new_yaml().load(f)
                if isinstance(loaded, dict):
                    doc = loaded

            for k, v in updates.items():
                if self._is_secret_key(k) and v == "***":
                    continue
                if isinstance(doc.get(k), dict) and isinstance(v, dict):
                    for sk, sv in v.items():
                        doc[k][sk] = sv
                else:
                    doc[k] = v

            self._atomic_write_yaml(doc)
            return self.read_config(mask_secrets=True)

    def _available_tasks_map(self) -> dict[str, str]:
        try:
            from utils.tasks import AVAILABLE_TASKS

            return dict(AVAILABLE_TASKS)
        except Exception:
            return {k: k for k in CLOUD_TASK_ORDER}

    def _pausable_set(self) -> frozenset[str]:
        try:
            from utils.tasks import PAUSABLE_TASKS

            return PAUSABLE_TASKS
        except Exception:
            return frozenset({"main", "routine", "daily", "power"})

    def resolve_task_id(self, name_or_id: str) -> str:
        raw = (name_or_id or "").strip()
        if not raw:
            raise ValueError("task name is required")
        avail = self._available_tasks_map()
        if raw in avail:
            return raw
        low = raw.lower()
        for tid, label in avail.items():
            if tid.lower() == low or label == raw:
                return tid
        raise ValueError(f"未知任务: {name_or_id}")

    def list_tasks(self) -> list[dict[str, Any]]:
        avail = self._available_tasks_map()
        pausable = self._pausable_set()
        cfg = self.read_config(mask_secrets=True)

        catalog_by_action: dict[str, Any] = {}
        try:
            from module.task_catalog import TASKS

            for t in TASKS:
                catalog_by_action[t.action] = t
                catalog_by_action[t.id] = t
        except Exception:
            pass

        result: list[dict[str, Any]] = []
        seen: set[str] = set()
        for tid in CLOUD_TASK_ORDER:
            if tid not in avail or tid in seen:
                continue
            seen.add(tid)
            cat = catalog_by_action.get(tid)
            group, fallback_desc = EXTRA_TASK_DESCRIPTIONS.get(tid, ("任务", ""))
            switches = list(cat.switches) if cat else []
            enabled = all(bool(cfg.get(sw, True)) for sw in switches) if switches else True
            page_id = TASK_TO_SETTINGS_PAGE.get(tid, tid)
            fields = self._settings_by_page.get(page_id, [])
            result.append(
                {
                    "id": tid,
                    "name": avail[tid],
                    "group": group,
                    "description": cat.description if cat else fallback_desc,
                    "pausable": tid in pausable,
                    "switches": switches,
                    "enabled": enabled,
                    "config_count": len(fields),
                }
            )
        return result

    def get_task_config(self, task_id_or_name: str) -> dict[str, Any]:
        tid = self.resolve_task_id(task_id_or_name)
        avail = self._available_tasks_map()
        cfg = self.read_config(mask_secrets=True)
        defaults = self._load_default_yaml()
        page_id = TASK_TO_SETTINGS_PAGE.get(tid, tid)
        meta_items = self._settings_by_page.get(page_id, [])

        fields: list[dict[str, Any]] = []
        current_values: dict[str, Any] = {}
        seen_keys: set[str] = set()
        for item in meta_items:
            for k in item["keys"]:
                if k in seen_keys:
                    continue
                seen_keys.add(k)
                val = cfg.get(k, defaults.get(k))
                default_val = defaults.get(k)
                current_values[k] = copy.deepcopy(val)
                fields.append(
                    {
                        "key": k,
                        "title": item["title"],
                        "section": item["section"],
                        "type": _infer_field_type(default_val if default_val is not None else val),
                        "value": val,
                        "default": default_val if not self._is_secret_key(k) else "",
                        "secret": self._is_secret_key(k),
                    }
                )

        return {
            "id": tid,
            "name": avail.get(tid, tid),
            "page": page_id,
            "fields": fields,
            "values": current_values,
        }

    def update_task_config(self, task_id_or_name: str, updates: dict[str, Any]) -> dict[str, Any]:
        tid = self.resolve_task_id(task_id_or_name)
        if not isinstance(updates, dict):
            raise ValueError("task config payload must be a JSON object")
        # Support passing either {"values": {...}} or flat {key: value}
        raw_values = updates.get("values") if isinstance(updates.get("values"), dict) and len(updates) == 1 else updates
        self.update_config(raw_values)
        return self.get_task_config(tid)

    def reset_task_config(self, task_id_or_name: str) -> dict[str, Any]:
        tid = self.resolve_task_id(task_id_or_name)
        info = self.get_task_config(tid)
        defaults = self._load_default_yaml()
        reset_patch = {f["key"]: defaults[f["key"]] for f in info["fields"] if f["key"] in defaults and not f["secret"]}
        if reset_patch:
            self.update_config(reset_patch)
        return self.get_task_config(tid)

    def list_workflows(self) -> list[str]:
        if not self.workflows_dir.is_dir():
            return []
        names: list[str] = []
        for entry in sorted(self.workflows_dir.iterdir()):
            if entry.is_file() and entry.suffix.lower() in (".json", ".yaml", ".yml"):
                names.append(entry.stem)
        return names


def _infer_field_type(val: Any) -> str:
    if isinstance(val, bool):
        return "boolean"
    if isinstance(val, int):
        return "integer"
    if isinstance(val, float):
        return "number"
    if isinstance(val, list):
        return "array"
    if isinstance(val, dict):
        return "object"
    return "string"
