"""Structured task catalog and config.yaml read/write bridge for March7thAssistant.

Reuses upstream utils/tasks.py, module/task_catalog.py, module/settings_registry.py,
and module/search/setting_text.py without modifying any upstream files.
"""

from __future__ import annotations

import copy
import importlib.util
import json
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

# Extra task descriptions for actions outside (or mismatched with) module/task_catalog.TASKS
EXTRA_TASK_DESCRIPTIONS: dict[str, tuple[str, str]] = {
    "main": ("日常总览", "按完整运行顺序执行所有已开启的日常/周常任务"),
    "routine": ("日常总览", "执行日常准备、领奖、清体力与每日实训流程"),
    "daily": ("日常任务", "完成当天的每日实训与日常领奖"),
    "power": ("日常任务", "按体力计划、培养目标或默认副本消耗开拓力"),
    "currencywars": ("周常 / 专项", "参加货币战争并获取每周积分"),
    "currencywarsloop": ("周常 / 专项", "循环运行货币战争"),
    "currencywarstemp": ("周常 / 专项", "中途接管当前货币战争对局"),
    "divergent": ("周常 / 专项", "运行差分宇宙并获取每周积分"),
    "divergentloop": ("周常 / 专项", "循环运行差分宇宙"),
    "divergenttemp": ("周常 / 专项", "中途接管当前差分宇宙对局"),
    "unknowable": ("周常 / 专项", "运行模拟宇宙·不可知域"),
    "unknowabletemp": ("周常 / 专项", "中途接管当前不可知域对局"),
    "forgottenhall": ("周常 / 专项", "挑战混沌回忆"),
    "purefiction": ("周常 / 专项", "挑战虚构叙事"),
    "apocalyptic": ("周常 / 专项", "挑战末日幻影"),
    "fight": ("日常任务", "按地图路线大世界锄大地"),
    "universe": ("周常 / 专项", "按配置运行模拟宇宙/差分宇宙固定次数"),
    "redemption": ("工具任务", "使用兑换码领取奖励"),
    "kitchen": ("活动任务", "欢闹厨房活动自动化"),
    "character_export": ("工具任务", "导出角色面板数据"),
    "game": ("云游戏", "仅启动并进入云·星穹铁道"),
    "notify": ("工具任务", "发送测试消息推送"),
    "screen_test": ("工具任务", "界面可切换性自检"),
}

# Tasks where EXTRA_TASK_DESCRIPTIONS should take precedence over combined upstream page descriptions
TASK_DESC_OVERRIDE_IDS: frozenset[str] = frozenset(
    {
        "main",
        "routine",
        "divergent",
        "universe",
        "forgottenhall",
        "purefiction",
        "apocalyptic",
    }
)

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
    "unknowable": "unknowable",
    "unknowabletemp": "unknowable",
    "universe": "universe",
    "forgottenhall": "challenge",
    "purefiction": "challenge",
    "apocalyptic": "challenge",
    "fight": "fight",
    "redemption": "reward",
    "notify": "notify",
    "game": "run_mode",
}

# Curated, cloud-safe per-task config keys (strictly excluding Scope.STATE timestamps/counters,
# desktop-only scheduler/power actions, and cross-task pollution).
_MAIN_KEYS: tuple[str, ...] = (
    "daily_enable",
    "power_enable",
    "echo_of_war_enable",
    "echo_of_war_start_day_of_week",
    "activity_enable",
    "activity_dailycheckin_enable",
    "activity_gardenofplenty_enable",
    "activity_gardenofplenty_instance_type",
    "activity_realmofthestrange_enable",
    "activity_planarfissure_enable",
    "activity_journey_highlights_notification_enable",
    "reward_enable",
    "reward_dispatch_enable",
    "reward_mail_enable",
    "reward_assist_enable",
    "reward_quest_enable",
    "reward_srpass_enable",
    "reward_redemption_code_enable",
    "reward_achievement_enable",
    "reward_message_enable",
    "currencywars_enable",
    "weekly_divergent_enable",
    "forgottenhall_enable",
    "purefiction_enable",
    "apocalyptic_enable",
    "asset_manager_enable",
    "break_down_level_four_relicset",
    "weekly_relic_cleanup_day_of_week",
    "weekly_relic_smart_discard_enable",
    "relic_bag_cleanup_enable",
    "asset_self_molding_resin_enable",
    "asset_ember_special_pass_enable",
    "asset_ember_regular_pass_enable",
    "asset_ember_tracks_of_destiny_enable",
)

_ROUTINE_KEYS: tuple[str, ...] = (
    "daily_enable",
    "daily_material_enable",
    "daily_memory_one_enable",
    "daily_memory_one_team",
    "power_enable",
    "echo_of_war_enable",
    "echo_of_war_start_day_of_week",
    "activity_enable",
    "activity_dailycheckin_enable",
    "activity_gardenofplenty_enable",
    "activity_gardenofplenty_instance_type",
    "activity_realmofthestrange_enable",
    "activity_planarfissure_enable",
    "reward_enable",
)

_DAILY_KEYS: tuple[str, ...] = (
    "daily_enable",
    "daily_material_enable",
    "daily_memory_one_enable",
    "daily_memory_one_team",
)

_POWER_KEYS: tuple[str, ...] = (
    "power_enable",
    "instance_type",
    "instance_names",
    "power_plan",
    "power_plan_keep",
    "power_plan_continue",
    "build_target_enable",
    "build_target_scheme",
    "build_target_ornament_weekly_count",
    "build_target_use_user_instance_when_only_erosion_and_ornament",
    "use_reserved_trailblaze_power",
    "use_fuel",
    "prefer_fuel_tickets",
    "tp_before_instance",
    "instance_team_enable",
    "instance_team_number",
    "instance_teams",
    "instance_names_challenge_count",
    "borrow_enable",
    "borrow_character_enable",
    "borrow_friends",
    "borrow_scroll_times",
)

_DIVERGENT_KEYS: tuple[str, ...] = (
    "weekly_divergent_enable",
    "weekly_divergent_type",
    "weekly_divergent_level",
    "weekly_divergent_bonus_enable",
    "divergent_station_priority_enable",
    "divergent_station_priority",
    "divergent_station_disabled",
    "weekly_divergent_stable_mode",
    "divergent_auto_save_enable",
)

_UNIVERSE_KEYS: tuple[str, ...] = (
    "universe_enable",
    "universe_category",
    "divergent_type",
    "universe_bonus_enable",
    "universe_frequency",
    "universe_count",
    "universe_fate",
    "universe_difficulty",
    "universe_operation_mode",
    "universe_enable_gpu",
    "universe_timeout",
)

_CURRENCYWARS_KEYS: tuple[str, ...] = (
    "currencywars_enable",
    "currencywars_type",
    "currencywars_bonus_enable",
    "currencywars_rank_difficulty",
    "currencywars_strategy",
    "currencywars_inmatch_guide",
    "currencywars_investment_priority",
    "currencywars_unfinished_match",
    "currencywars_fast_mode",
    "currencywars_time_limit",
)

_UNKNOWABLE_KEYS: tuple[str, ...] = (
    "unknowable_mode",
    "unknowable_tendency",
    "unknowable_team_number",
    "unknowable_workbench",
    "unknowable_rewrite_limit",
    "unknowable_difficulty",
    "unknowable_count",
    "unknowable_fourth_plane",
    "unknowable_retry_defeat",
    "unknowable_time_limit",
    "unknowable_max_restarts",
)

_FORGOTTENHALL_KEYS: tuple[str, ...] = (
    "forgottenhall_enable",
    "forgottenhall_level",
    "forgottenhall_stellar_enable",
    "forgottenhall_team1",
    "forgottenhall_team2",
    "forgottenhall_team3",
)

_PUREFICTION_KEYS: tuple[str, ...] = (
    "purefiction_enable",
    "purefiction_level",
    "purefiction_stellar_enable",
    "purefiction_team1",
    "purefiction_team2",
    "purefiction_team3",
)

_APOCALYPTIC_KEYS: tuple[str, ...] = (
    "apocalyptic_enable",
    "apocalyptic_level",
    "apocalyptic_stellar_enable",
    "apocalyptic_team1",
    "apocalyptic_team2",
    "apocalyptic_team3",
)

_CLOUD_GAME_KEYS: tuple[str, ...] = (
    "cloud_game_fullscreen_enable",
    "cloud_game_use_paid_time",
    "cloud_game_max_queue_time",
    "cloud_game_login_timeout",
    "browser_scale_factor",
)

TASK_CUSTOM_KEYS: dict[str, tuple[str, ...]] = {
    "main": _MAIN_KEYS,
    "routine": _ROUTINE_KEYS,
    "daily": _DAILY_KEYS,
    "power": _POWER_KEYS,
    "divergent": _DIVERGENT_KEYS,
    "divergentloop": _DIVERGENT_KEYS,
    "divergenttemp": _DIVERGENT_KEYS,
    "universe": _UNIVERSE_KEYS,
    "currencywars": _CURRENCYWARS_KEYS,
    "currencywarsloop": _CURRENCYWARS_KEYS,
    "currencywarstemp": _CURRENCYWARS_KEYS,
    "unknowable": _UNKNOWABLE_KEYS,
    "unknowabletemp": _UNKNOWABLE_KEYS,
    "forgottenhall": _FORGOTTENHALL_KEYS,
    "purefiction": _PUREFICTION_KEYS,
    "apocalyptic": _APOCALYPTIC_KEYS,
    "game": _CLOUD_GAME_KEYS,
}

# Keys that must never be exposed in task config forms (desktop scheduler, disabled legacy options)
EXCLUDED_CONFIG_KEYS: frozenset[str] = frozenset(
    {
        "scheduled_tasks",
        "asset_lc3_star_superimpose_enable",
    }
)

# Explicit unique Chinese labels for every multi-key setting or ambiguous upstream title
FIELD_LABEL_OVERRIDES: dict[str, str] = {
    # daily
    "daily_material_enable": "通过「合成材料」完成每日实训",
    "daily_memory_one_enable": "通过「回忆一」完成每日实训",
    "daily_memory_one_team": "回忆一队伍配置",
    # power
    "power_plan": "体力计划列表",
    "power_plan_keep": "执行后保留体力计划",
    "power_plan_continue": "体力计划完成后继续刷默认副本",
    "instance_type": "默认副本类型",
    "instance_names": "各类型副本名称",
    "instance_team_enable": "副本自动切换队伍",
    "instance_team_number": "默认切换队伍编号",
    "instance_teams": "特定副本指定队伍规则",
    "instance_names_challenge_count": "各类型副本最大连续挑战次数",
    "borrow_enable": "启用支援角色",
    "borrow_character_enable": "强制使用支援角色",
    "borrow_friends": "支援角色列表",
    "borrow_scroll_times": "支援列表滚动查找次数",
    "build_target_scheme": "培养目标识别方案",
    "build_target_ornament_weekly_count": "培养目标每周饰品提取次数",
    # activity / reward / assets / echo (used in main / routine)
    "activity_gardenofplenty_enable": "花藏繁生双倍优先",
    "activity_gardenofplenty_instance_type": "花藏繁生副本类型",
    "activity_realmofthestrange_enable": "异器盈界双倍优先",
    "activity_planarfissure_enable": "位面分裂双倍优先",
    "reward_dispatch_enable": "领取委托奖励",
    "reward_mail_enable": "领取邮件奖励",
    "reward_assist_enable": "领取支援奖励",
    "reward_quest_enable": "领取每日实训奖励",
    "reward_srpass_enable": "领取无名勋礼奖励",
    "reward_redemption_code_enable": "领取兑换码奖励",
    "reward_achievement_enable": "领取成就奖励",
    "reward_message_enable": "领取短信奖励",
    "break_down_level_four_relicset": "每周清理四星及以下遗器",
    "weekly_relic_cleanup_day_of_week": "每周清理遗器日期",
    "weekly_relic_smart_discard_enable": "每周清理时启用智能弃置五星遗器",
    "asset_self_molding_resin_enable": "每月自动合成自塑尘脂",
    "asset_ember_special_pass_enable": "每月自动购买星轨专票",
    "asset_ember_regular_pass_enable": "每月自动购买星轨通票",
    "asset_ember_tracks_of_destiny_enable": "每月自动购买命运的足迹",
    # divergent / universe
    "weekly_divergent_type": "差分宇宙演算模式",
    "weekly_divergent_level": "差分宇宙难度等级",
    "divergent_station_priority_enable": "启用自定义站点优先级",
    "divergent_station_priority": "站点优先级权重",
    "divergent_station_disabled": "禁用站点列表",
    "universe_enable": "启用模拟宇宙/差分宇宙固定次数",
    "universe_category": "模拟宇宙类别",
    "divergent_type": "选择差分宇宙时的演算模式",
    "universe_frequency": "运行频率",
    "universe_count": "目标运行次数",
    "universe_fate": "命途（仅模拟宇宙生效）",
    "universe_difficulty": "难度（0为不配置，仅模拟宇宙生效）",
    "universe_operation_mode": "运行模式",
    "universe_timeout": "模拟宇宙超时时间（小时）",
    # currencywars
    "currencywars_type": "货币战争模式",
    "currencywars_unfinished_match": "未完成对局处理方式",
    "currencywars_time_limit": "总时限（分钟）",
    # unknowable
    "unknowable_team_number": "预设队伍编号",
    "unknowable_rewrite_limit": "最多覆写组件次数",
    "unknowable_time_limit": "单局时限（分钟）",
    # challenge (forgottenhall / purefiction / apocalyptic)
    "forgottenhall_level": "混沌回忆关卡范围",
    "forgottenhall_stellar_enable": "启用混沌回忆星启模式",
    "forgottenhall_team1": "混沌回忆队伍一配置",
    "forgottenhall_team2": "混沌回忆队伍二配置",
    "forgottenhall_team3": "混沌回忆队伍三配置（星启模式）",
    "purefiction_level": "虚构叙事关卡范围",
    "purefiction_stellar_enable": "启用虚构叙事星启模式",
    "purefiction_team1": "虚构叙事队伍一配置",
    "purefiction_team2": "虚构叙事队伍二配置",
    "purefiction_team3": "虚构叙事队伍三配置（星启模式）",
    "apocalyptic_level": "末日幻影关卡范围",
    "apocalyptic_stellar_enable": "启用末日幻影星启模式",
    "apocalyptic_team1": "末日幻影队伍一配置",
    "apocalyptic_team2": "末日幻影队伍二配置",
    "apocalyptic_team3": "末日幻影队伍三配置（星启模式）",
    # fight
    "fight_team_enable": "锄大地自动切换队伍",
    "fight_team_number": "锄大地队伍编号",
}

# Crisp Chinese descriptions (overriding missing, misleading, or English-token upstream descriptions)
FIELD_DESCRIPTION_OVERRIDES: dict[str, str] = {
    "daily_memory_one_team": '用于「回忆一」的队伍配置（JSON），格式：[["角色英文名", 秘技次数], ...]，-1 为秘技/开怪，0 为无操作',
    "power_plan": '按列表顺序刷取副本（JSON），格式：[["副本类型", "副本名称", 剩余次数], ...]，例如 [["拟造花萼（金）", "回忆之蕾", 10]]',
    "power_plan_keep": "开启后执行完成仍保留整份体力计划；关闭则按剩余次数递减并删除已完成项",
    "power_plan_continue": "完成整份体力计划后，使用剩余开拓力继续刷默认副本",
    "instance_type": "清体力默认刷取的副本类型",
    "instance_names": "各副本类型对应的目标副本名称映射（JSON，包含历战余响）；设为「无」表示跳过",
    "instance_team_number": "未匹配特定副本规则时默认切换的队伍编号（1-12）",
    "instance_teams": '为特定副本单独指定队伍（JSON），格式：[{"instance_name": "副本名称", "team_number": 6}]',
    "instance_names_challenge_count": "各副本类型单次最大连续挑战轮数（JSON），通常保持默认即可",
    "borrow_friends": '按优先级查找支援角色（JSON），格式：[["角色英文名", "好友昵称"], ...]，好友昵称留空表示不限好友',
    "activity_gardenofplenty_instance_type": "花藏繁生双倍活动优先刷取的拟造花萼类型",
    "weekly_relic_cleanup_day_of_week": "每周从所选星期起执行四星及以下遗器清理",
    "weekly_divergent_type": "获取每周积分奖励时执行的差分宇宙演算模式",
    "weekly_divergent_level": "差分宇宙挑战难度等级，难度 Ⅹ 对应常规演算星阶模式",
    "divergent_station_priority": "各站点类型的优先级数值（JSON），数值越小优先级越高",
    "divergent_station_disabled": "勾选不想进入的站点类型，在有重抽次数时会尝试重抽避开",
    "universe_category": "固定次数任务执行的宇宙类型",
    "divergent_type": "类别选择「差分宇宙」时使用的演算模式",
    "universe_frequency": "固定次数任务的统计与执行周期",
    "universe_operation_mode": "外部模拟宇宙脚本的运行方式",
    "currencywars_type": "货币战争运行模式",
    "currencywars_rank_difficulty": "货币战争选择的职级难度档位",
    "currencywars_strategy": "货币战争自动选人与站位策略",
    "currencywars_unfinished_match": "遇到未完成对局时的处理方式：结算后重新开局，或按配置策略继续进度",
    "forgottenhall_enable": "完整运行时是否自动挑战混沌回忆",
    "forgottenhall_level": "允许尝试的关卡范围 [起始层, 结束层]（1-12），例如 [10, 12]",
    "forgottenhall_stellar_enable": "开启后使用混沌回忆星启模式；关闭则使用常规模式",
    "forgottenhall_team1": '队伍一配置（JSON），格式：[["角色英文名", 秘技次数], ...]，-1 为秘技/开怪，0 为无操作',
    "forgottenhall_team2": '队伍二配置（JSON），格式：[["角色英文名", 秘技次数], ...]，-1 为秘技/开怪，0 为无操作',
    "forgottenhall_team3": '星启模式队伍三配置（JSON），可配置 1 至 4 名角色，格式：[["角色英文名", 秘技次数], ...]',
    "purefiction_enable": "完整运行时是否自动挑战虚构叙事",
    "purefiction_level": "允许尝试的关卡范围 [起始层, 结束层]（1-4），例如 [3, 4]",
    "purefiction_stellar_enable": "开启后使用虚构叙事星启模式；关闭则使用常规模式",
    "purefiction_team1": '队伍一配置（JSON），格式：[["角色英文名", 秘技次数], ...]，-1 为秘技/开怪，0 为无操作',
    "purefiction_team2": '队伍二配置（JSON），格式：[["角色英文名", 秘技次数], ...]，-1 为秘技/开怪，0 为无操作',
    "purefiction_team3": '星启模式队伍三配置（JSON），可配置 1 至 4 名角色，格式：[["角色英文名", 秘技次数], ...]',
    "apocalyptic_enable": "完整运行时是否自动挑战末日幻影",
    "apocalyptic_level": "允许尝试的关卡范围 [起始层, 结束层]（1-4），例如 [3, 4]",
    "apocalyptic_stellar_enable": "开启后使用末日幻影星启模式；关闭则使用常规模式",
    "apocalyptic_team1": '队伍一配置（JSON），格式：[["角色英文名", 秘技次数], ...]，-1 为秘技/开怪，0 为无操作',
    "apocalyptic_team2": '队伍二配置（JSON），格式：[["角色英文名", 秘技次数], ...]，-1 为秘技/开怪，0 为无操作',
    "apocalyptic_team3": '星启模式队伍三配置（JSON），可配置 1 至 4 名角色，格式：[["角色英文名", 秘技次数], ...]',
    "fight_operation_mode": "外部锄大地脚本的运行方式",
    "fight_team_number": "锄大地时自动切换的队伍编号（1-12）",
}

# Additional/normalized option choice maps (value -> Chinese display label)
EXTRA_FIELD_CHOICES: dict[str, dict[Any, str]] = {
    "activity_gardenofplenty_instance_type": {
        "拟造花萼（金）": "拟造花萼（金）",
        "拟造花萼（赤）": "拟造花萼（赤）",
    },
    "instance_team_number": {str(i): f"{i} 号队" for i in range(1, 13)},
    "fight_team_number": {str(i): f"{i} 号队" for i in range(1, 13)},
    "weekly_divergent_level": {
        1: "难度 Ⅰ",
        2: "难度 Ⅱ",
        3: "难度 Ⅲ",
        4: "难度 Ⅳ",
        5: "难度 Ⅴ",
        6: "难度 Ⅹ（星阶模式）",
    },
    "divergent_station_disabled": {
        "战斗": "战斗",
        "精英": "精英",
        "事件": "事件",
        "奖励": "奖励",
        "异常": "异常",
        "铸造": "铸造",
        "空白": "空白",
        "商店": "商店",
        "财富": "财富",
    },
    "universe_fate": {
        name: name
        for name in ("不配置", "存护", "记忆", "虚无", "丰饶", "巡猎", "毁灭", "欢愉", "繁育", "智识")
    },
    "fight_main_map": {
        "0": "不配置",
        "1": "空间站",
        "2": "雅利洛",
        "3": "仙舟",
        "4": "匹诺康尼",
        "5": "翁法罗斯",
        "6": "二相乐园",
    },
    "after_finish": {
        "None": "无操作",
        "Exit": "退出程序",
        "Loop": "循环执行",
        "Shutdown": "关机",
        "Sleep": "睡眠",
        "Hibernate": "休眠",
        "Restart": "重启",
        "Logoff": "注销",
        "TurnOffDisplay": "关闭显示器",
        "RunScript": "运行脚本",
    },
}

# Fallback Chinese labels for any raw English option value encountered at runtime
FALLBACK_OPTION_LABELS_ZH: dict[str, str] = {
    "None": "无操作",
    "Exit": "退出程序",
    "Loop": "循环执行",
    "Shutdown": "关机",
    "Sleep": "睡眠",
    "Hibernate": "休眠",
    "Restart": "重启",
    "Logoff": "注销",
    "TurnOffDisplay": "关闭显示器",
    "RunScript": "运行脚本",
    "true": "启用",
    "false": "停用",
    "True": "启用",
    "False": "停用",
    "auto": "自动",
    "default": "默认",
    "normal": "常规",
    "cycle": "周期演算",
    "overclock": "超频博弈",
    "weekly": "每周",
    "daily": "每天",
    "exe": "集成",
    "source": "源码",
    "instance": "副本名称识别",
    "drop": "掉落物识别",
    "restart": "结算后重新开局",
    "resume": "继续进度",
    "strategy": "策略优先",
    "catalog": "图鉴优先",
    "highest": "最高职级",
    "current": "当前职级",
    "lowest": "最低职级",
    "promotion_cap": "晋升点封顶档",
    "all": "全部",
    "error": "仅错误",
}

MULTI_SELECT_KEYS: frozenset[str] = frozenset({"divergent_station_disabled"})

# Structured dicts / nested lists / integer-lists that must always render as JSON editor
JSON_KIND_KEYS: frozenset[str] = frozenset(
    {
        "power_plan",
        "instance_teams",
        "instance_names",
        "instance_names_challenge_count",
        "borrow_friends",
        "daily_memory_one_team",
        "divergent_station_priority",
        "forgottenhall_level",
        "forgottenhall_team1",
        "forgottenhall_team2",
        "forgottenhall_team3",
        "purefiction_level",
        "purefiction_team1",
        "purefiction_team2",
        "purefiction_team3",
        "apocalyptic_level",
        "apocalyptic_team1",
        "apocalyptic_team2",
        "apocalyptic_team3",
        "notify_template",
    }
)

# List keys whose YAML elements must remain integers (protects against comma-separated string payloads)
INT_LIST_KEYS: frozenset[str] = frozenset(
    {
        "forgottenhall_level",
        "purefiction_level",
        "apocalyptic_level",
    }
)

# Keys whose YAML value must stay a string even when numeric
STR_SCALAR_KEYS: frozenset[str] = frozenset(
    {
        "instance_team_number",
        "fight_team_number",
        "fight_main_map",
    }
)

# Numeric bounds matching upstream GUI SpinBox / RangeSettingCard widgets
FIELD_NUMERIC_BOUNDS: dict[str, tuple[int | float | None, int | float | None]] = {
    "borrow_scroll_times": (1, 10),
    "build_target_ornament_weekly_count": (0, 7),
    "currencywars_time_limit": (0, 1440),
    "unknowable_team_number": (1, 19),
    "unknowable_difficulty": (0, 6),
    "unknowable_count": (1, 99),
    "unknowable_rewrite_limit": (0, 99),
    "unknowable_time_limit": (0, 1440),
    "unknowable_max_restarts": (0, 99),
    "universe_count": (0, 34),
    "universe_difficulty": (0, 5),
    "universe_timeout": (1, 24),
    "fight_timeout": (1, 24),
    "cloud_game_max_queue_time": (1, 240),
    "cloud_game_login_timeout": (1, 120),
    "browser_scale_factor": (0.5, 2.0),
}

SECRET_KEY_SUBSTRINGS = ("token", "secret", "password", "api_key", "apikey", "webhook", "cookie", "key", "auth")


def _to_plain(value: Any) -> Any:
    """Convert ruamel.yaml CommentedMap / CommentedSeq / scalar subclasses to plain JSON-serializable Python types."""
    if isinstance(value, dict):
        return {str(k): _to_plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_plain(v) for v in value]
    if isinstance(value, bool):
        return bool(value)
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        return float(value)
    if isinstance(value, str):
        return str(value)
    return value


def _contains_nested_structure(value: Any) -> bool:
    if isinstance(value, dict):
        return True
    if isinstance(value, list):
        return any(isinstance(item, (dict, list)) for item in value)
    return False


def _option_label_key(val: Any) -> str:
    """Serialize option key matching JS String(val) semantics (bool -> 'true'/'false')."""
    if isinstance(val, bool):
        return "true" if val else "false"
    return str(val)


def _load_upstream_setting_text(repo_root: Path) -> tuple[dict[str, dict[Any, str]], dict[str, str]]:
    """Load CHOICES and DESCRIPTIONS directly from module/search/setting_text.py without extra deps."""
    path = Path(repo_root) / "module" / "search" / "setting_text.py"
    if not path.is_file():
        return {}, {}
    try:
        spec = importlib.util.spec_from_file_location("_m7a_upstream_setting_text", path)
        if spec is None or spec.loader is None:
            return {}, {}
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        raw_choices = getattr(mod, "CHOICES", {})
        raw_descs = getattr(mod, "DESCRIPTIONS", {})
        choices = {
            str(k): dict(v)
            for k, v in raw_choices.items()
            if isinstance(v, dict)
        }
        descs = {str(k): str(v) for k, v in raw_descs.items() if isinstance(v, str)}
        return choices, descs
    except Exception:
        return {}, {}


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
        self._state_keys: set[str] = set()
        self._settings_by_page: dict[str, list[dict[str, Any]]] = {}
        self._meta_by_key: dict[str, dict[str, Any]] = {}
        self._upstream_choices: dict[str, dict[Any, str]] = {}
        self._upstream_descriptions: dict[str, str] = {}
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
        self._upstream_choices, self._upstream_descriptions = _load_upstream_setting_text(self.repo_root)
        try:
            from module.settings_registry import SETTINGS, Scope

            for item in SETTINGS:
                page = item.page
                keys = list(item.keys)
                non_state_keys: list[str] = []
                for k in keys:
                    kscope = item.key_scope(k)
                    if kscope == Scope.SECRET:
                        self._secret_keys.add(k)
                    if kscope == Scope.STATE:
                        self._state_keys.add(k)
                        continue
                    non_state_keys.append(k)
                    if not item.subkey and k not in self._meta_by_key:
                        self._meta_by_key[k] = {
                            "id": item.id,
                            "title": item.title,
                            "page": page,
                            "section": item.section,
                            "scope": str(kscope),
                        }
                if non_state_keys:
                    self._settings_by_page.setdefault(page, []).append(
                        {
                            "id": item.id,
                            "title": item.title,
                            "section": item.section,
                            "keys": non_state_keys,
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

    def _is_state_key(self, key: str) -> bool:
        return key in self._state_keys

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

    def _coerce_config_value(self, key: str, value: Any, default_val: Any) -> Any:
        """Preserve valid YAML types on round-trip updates."""
        if key in JSON_KIND_KEYS and isinstance(value, str):
            stripped = value.strip()
            if stripped:
                try:
                    parsed = json.loads(stripped)
                    if isinstance(default_val, dict) and isinstance(parsed, dict):
                        value = parsed
                    elif isinstance(default_val, list) and isinstance(parsed, list):
                        value = parsed
                except (TypeError, ValueError):
                    pass

        if key in INT_LIST_KEYS and isinstance(value, list):
            coerced_ints: list[int] = []
            for item in value:
                if isinstance(item, bool):
                    continue
                if isinstance(item, int):
                    coerced_ints.append(item)
                elif isinstance(item, str) and item.strip().lstrip("-").isdigit():
                    coerced_ints.append(int(item.strip()))
            if coerced_ints:
                return coerced_ints

        if key in STR_SCALAR_KEYS and value is not None and not isinstance(value, (dict, list)):
            return str(value)

        if isinstance(default_val, bool):
            if isinstance(value, str):
                low = value.strip().lower()
                if low in ("true", "1", "yes"):
                    return True
                if low in ("false", "0", "no"):
                    return False
        elif isinstance(default_val, int) and not isinstance(default_val, bool):
            if isinstance(value, str) and value.strip().lstrip("-").isdigit():
                return int(value.strip())
        elif isinstance(default_val, float):
            if isinstance(value, str):
                try:
                    return float(value.strip())
                except ValueError:
                    pass

        return value

    def update_config(self, updates: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(updates, dict):
            raise ValueError("config updates must be an object")
        with self._lock:
            self.ensure_config_exists()
            defaults = self._load_default_yaml()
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

            for k, raw_v in updates.items():
                if self._is_secret_key(k) and raw_v == "***":
                    continue
                v = self._coerce_config_value(k, raw_v, defaults.get(k))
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

    def _resolve_task_keys(self, tid: str) -> list[tuple[str, str, str]]:
        """Return ordered list of (key, fallback_title, section) for a task."""
        if tid in TASK_CUSTOM_KEYS:
            resolved: list[tuple[str, str, str]] = []
            for k in TASK_CUSTOM_KEYS[tid]:
                if k in EXCLUDED_CONFIG_KEYS or self._is_state_key(k):
                    continue
                meta = self._meta_by_key.get(k, {})
                resolved.append((k, str(meta.get("title") or k), str(meta.get("section") or "general")))
            return resolved

        page_id = TASK_TO_SETTINGS_PAGE.get(tid, tid)
        meta_items = self._settings_by_page.get(page_id, [])
        resolved = []
        seen: set[str] = set()
        for item in meta_items:
            for k in item["keys"]:
                if k in seen or k in EXCLUDED_CONFIG_KEYS or self._is_state_key(k):
                    continue
                seen.add(k)
                resolved.append((k, str(item["title"]), str(item["section"])))
        return resolved

    def _field_choices_for(self, key: str) -> dict[Any, str] | None:
        if key in EXTRA_FIELD_CHOICES:
            return dict(EXTRA_FIELD_CHOICES[key])
        if key in self._upstream_choices:
            return dict(self._upstream_choices[key])
        return None

    def _build_field_schema(
        self,
        key: str,
        fallback_title: str,
        section: str,
        val: Any,
        default_val: Any,
    ) -> dict[str, Any]:
        is_secret = self._is_secret_key(key)
        sample = default_val if default_val is not None else val
        legacy_type = _infer_field_type(sample)

        label = FIELD_LABEL_OVERRIDES.get(key) or fallback_title or key
        description = (
            FIELD_DESCRIPTION_OVERRIDES.get(key)
            or self._upstream_descriptions.get(key)
            or ""
        )

        choices_map = self._field_choices_for(key)
        options: list[Any] | None = None
        option_labels: dict[str, str] | None = None

        if choices_map:
            options = []
            option_labels = {}
            for opt_val, opt_label in choices_map.items():
                if isinstance(opt_val, (dict, list)):
                    continue
                options.append(opt_val)
                label_key = _option_label_key(opt_val)
                clean_lbl = str(opt_label).strip() if opt_label is not None else ""
                option_labels[label_key] = clean_lbl or FALLBACK_OPTION_LABELS_ZH.get(label_key, label_key)

            # Preserve any existing non-empty primitive value even if it's a legacy/experimental value
            if (
                key not in MULTI_SELECT_KEYS
                and val is not None
                and val != ""
                and isinstance(val, (bool, int, float, str))
                and not any(isinstance(o, bool) == isinstance(val, bool) and o == val for o in options)
            ):
                options.append(val)
                vkey = _option_label_key(val)
                option_labels.setdefault(vkey, FALLBACK_OPTION_LABELS_ZH.get(vkey, f"当前值 ({vkey})"))

        if key in MULTI_SELECT_KEYS and options:
            kind = "multi_selection"
        elif options and key not in JSON_KIND_KEYS:
            kind = "select"
        elif key in JSON_KIND_KEYS or _contains_nested_structure(val) or _contains_nested_structure(default_val):
            kind = "json"
        elif legacy_type == "boolean":
            kind = "boolean"
        elif legacy_type == "integer":
            kind = "integer"
        elif legacy_type == "number":
            kind = "number"
        elif legacy_type == "array":
            kind = "list"
        elif legacy_type == "object":
            kind = "json"
        else:
            kind = "text"

        field: dict[str, Any] = {
            "key": key,
            "label": label,
            "title": label,
            "description": description,
            "section": section,
            "kind": kind,
            "type": legacy_type,
            "value": val,
            "default": default_val if not is_secret else "",
            "secret": is_secret,
        }
        if options is not None:
            field["options"] = options
            field["option_labels"] = option_labels or {}

        if kind in ("integer", "number") and key in FIELD_NUMERIC_BOUNDS:
            lo, hi = FIELD_NUMERIC_BOUNDS[key]
            if lo is not None:
                field["minimum"] = lo
            if hi is not None:
                field["maximum"] = hi

        return field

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
            desc = fallback_desc if (tid in TASK_DESC_OVERRIDE_IDS or not cat) else cat.description
            switches = list(cat.switches) if cat else []
            enabled = all(bool(cfg.get(sw, True)) for sw in switches) if switches else True
            field_keys = self._resolve_task_keys(tid)
            result.append(
                {
                    "id": tid,
                    "name": avail[tid],
                    "group": group,
                    "description": desc,
                    "pausable": tid in pausable,
                    "switches": switches,
                    "enabled": enabled,
                    "config_count": len(field_keys),
                }
            )
        return result

    def get_task_config(self, task_id_or_name: str) -> dict[str, Any]:
        tid = self.resolve_task_id(task_id_or_name)
        avail = self._available_tasks_map()
        cfg = self.read_config(mask_secrets=True)
        defaults = self._load_default_yaml()
        page_id = TASK_TO_SETTINGS_PAGE.get(tid, tid)
        task_keys = self._resolve_task_keys(tid)

        fields: list[dict[str, Any]] = []
        current_values: dict[str, Any] = {}
        for k, fallback_title, section in task_keys:
            val = cfg.get(k, defaults.get(k))
            default_val = defaults.get(k)
            current_values[k] = copy.deepcopy(val)
            fields.append(self._build_field_schema(k, fallback_title, section, val, default_val))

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
