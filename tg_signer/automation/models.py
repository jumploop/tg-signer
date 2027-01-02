import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Iterable, Optional

from pyrogram.types import Message

from tg_signer.config import (
    ChatId,
    HolidayTriggerParams,
    TimerTriggerParams,
    normalize_chat_username,
)
from tg_signer.utils import write_json_atomic

if TYPE_CHECKING:
    from tg_signer.core import Client

    from .engine import UserAutomation

_STATE_READ_RETRIES = 3
_STATE_READ_RETRY_SECONDS = 0.2


@dataclass
class Event:
    """一次规则执行的输入事件。"""

    type: str
    chat_id: Optional[int | str]
    message: Optional[Message]
    now: datetime
    trigger_id: str
    rule_id: str
    chat_ids: list[int | str] = field(default_factory=list)
    data: Dict[str, Any] = field(default_factory=dict)


@dataclass
class AutomationContext:
    """handler 链共享的运行上下文。"""

    vars: Dict[str, Any]
    state: "RuleStateStore"
    client: "Client"
    logger: logging.Logger
    worker: "UserAutomation"
    workdir: Path

    def log(self, msg: str, level: str = "INFO") -> None:
        normalized_level = level.upper()
        if normalized_level == "ERROR":
            self.logger.error(msg)
        elif normalized_level == "WARNING":
            self.logger.warning(msg)
        elif normalized_level == "CRITICAL":
            self.logger.critical(msg)
        elif normalized_level == "DEBUG":
            self.logger.debug(msg)
        else:
            self.logger.info(msg)


def _chat_keys(chat_ids: Iterable[ChatId | None]) -> set[ChatId | None]:
    return {
        normalize_chat_username(chat) if isinstance(chat, str) else chat
        for chat in chat_ids
    }


class RuleStateStore:
    """按 rule/trigger 维度持久化自动化运行状态。"""

    def __init__(self, path: Path, logger: logging.Logger) -> None:
        self.path = path
        self.logger = logger
        self._data: Dict[str, Any] = {"rules": {}}
        self._dirty = False
        self.load()

    @property
    def user_id(self) -> int | None:
        return self._data.get("user_id")

    @classmethod
    def for_user(
        cls, directory: Path, user_id: int, logger: logging.Logger
    ) -> "RuleStateStore":
        # 原有单账户沿用 state.json。登录后再读一次，避免并发启动时都认领旧状态。
        own_file = directory / f"state.{user_id}.json"
        store = cls(own_file if own_file.exists() else directory / "state.json", logger)
        if store.user_id not in (None, user_id):
            store = cls(own_file, logger)
        if store.user_id is None:
            store._data["user_id"] = user_id
            store.save(force=True)
        return store

    def load(self) -> None:
        if not self.path.is_file():
            self.logger.debug(f"状态文件不存在，使用空状态: {self.path}")
            return
        try:
            with open(self.path, "r", encoding="utf-8") as fp:
                data = json.load(fp)
            self._validate_shape(data)
        except OSError as exc:
            for _ in range(_STATE_READ_RETRIES):
                time.sleep(_STATE_READ_RETRY_SECONDS)
                try:
                    with open(self.path, "r", encoding="utf-8") as fp:
                        data = json.load(fp)
                    self._validate_shape(data)
                    break
                except (OSError, ValueError, TypeError):
                    continue
            else:
                raise RuntimeError(
                    f"无法读取自动化状态文件（文件被占用或权限不足）: {self.path} ({exc})。"
                    "已保留原文件、未做任何写入；请关闭占用该文件的程序后重试。"
                ) from exc
        except (ValueError, TypeError) as exc:
            self.logger.warning(
                f"状态文件已损坏: {self.path} ({exc}),已备份为 .corrupt-<ts> 并以空状态继续"
            )
            try:
                backup = self.path.with_name(
                    f"{self.path.name}.corrupt-{int(datetime.now().timestamp())}"
                )
                self.path.replace(backup)
            except OSError as backup_exc:  # noqa: BLE001
                self.logger.warning(f"备份损坏状态文件失败: {backup_exc}")
            self._data = {"rules": {}}
            return
        data.setdefault("rules", {})
        self._data = data
        self.logger.debug(
            "状态文件加载完成: %s (rules=%s)", self.path, len(self._data["rules"])
        )

    @staticmethod
    def _validate_shape(data: Any) -> None:
        if not isinstance(data, dict):
            raise ValueError(f"状态文件根节点必须是对象,实际为 {type(data).__name__}")
        rules = data.get("rules", {})
        if not isinstance(rules, dict):
            raise ValueError(
                f"状态文件的 rules 字段必须是对象,实际为 {type(rules).__name__}"
            )
        for rule_id, bucket in rules.items():
            if not isinstance(bucket, dict):
                raise ValueError(f"状态文件 rules.{rule_id} 必须是对象")
            for key in ("vars", "triggers"):
                value = bucket.get(key)
                if value is not None and not isinstance(value, dict):
                    raise ValueError(f"状态文件 rules.{rule_id}.{key} 必须是对象")
            for trigger_id, state in (bucket.get("triggers") or {}).items():
                if not isinstance(state, dict):
                    raise ValueError(
                        f"状态文件 rules.{rule_id}.triggers.{trigger_id} 必须是对象"
                    )

    @staticmethod
    def _json_default(value: Any) -> Any:
        if isinstance(value, datetime):
            return value.isoformat()
        if isinstance(value, (set, frozenset, tuple)):
            return list(value)
        return str(value)

    def save(self, force: bool = False) -> None:
        # 无变更时跳过落盘，减少频繁 IO。
        if not self._dirty and not force:
            self.logger.debug("状态未变化，跳过写入: %s", self.path)
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(
            self.path,
            self._data,
            fsync=True,
            attempts=5,
            delay=0.05,
            default=self._json_default,
        )
        self._dirty = False
        self.logger.debug("状态文件写入完成: %s", self.path)

    def _rule_bucket(self, rule_id: str) -> Dict[str, Any]:
        # 结构：rules.<rule_id>.{vars,triggers}
        rules = self._data.setdefault("rules", {})
        return rules.setdefault(rule_id, {"vars": {}, "triggers": {}})

    def get_rule_vars(self, rule_id: str) -> Dict[str, Any]:
        return dict(self._rule_bucket(rule_id).get("vars") or {})

    def set_rule_vars(self, rule_id: str, vars_value: Dict[str, Any]) -> None:
        bucket = self._rule_bucket(rule_id)
        bucket["vars"] = vars_value
        self._dirty = True

    def get_trigger_state(self, rule_id: str, trigger_id: str) -> Dict[str, Any]:
        bucket = self._rule_bucket(rule_id)
        triggers = bucket.setdefault("triggers", {})
        return triggers.setdefault(trigger_id, {})

    def get_trigger_next_run(self, rule_id: str, trigger_id: str) -> Optional[datetime]:
        state = self.get_trigger_state(rule_id, trigger_id)
        raw = state.get("next_run_at")
        if not raw:
            return None
        try:
            return datetime.fromisoformat(raw)
        except ValueError:
            return None

    def sync_schedule(
        self,
        rule_id: str,
        trigger_id: str,
        params: TimerTriggerParams,
        chat_ids: list[ChatId] | None = None,
    ) -> None:
        """只在定时参数或发送目标变化时清除旧排期。"""
        timing = [params.cron, params.interval_seconds, params.random_seconds]
        targets = _chat_keys(chat_ids or [params.chat_id])
        self._sync_schedule(rule_id, trigger_id, timing, targets)

    def sync_holiday_schedule(
        self,
        rule_id: str,
        trigger_id: str,
        params: HolidayTriggerParams,
        chat_ids: list[ChatId] | None = None,
    ) -> None:
        timing = [params.time, sorted(params.holidays), params.random_seconds]
        targets = _chat_keys(chat_ids or [params.chat_id])
        self._sync_schedule(rule_id, trigger_id, timing, targets)

    def _sync_schedule(
        self,
        rule_id: str,
        trigger_id: str,
        timing: list[Any],
        targets: set[ChatId | None],
    ) -> None:
        state = self.get_trigger_state(rule_id, trigger_id)
        previous = state.get("schedule")
        if previous is not None and previous != timing:
            if (
                previous[: len(timing)] == timing
                and _chat_keys(previous[len(timing) :]) == targets
            ):
                return
            state.pop("next_run_at", None)
        state["schedule"] = [*timing, *sorted(targets, key=str)]
        self._dirty = True

    def set_trigger_next_run(
        self, rule_id: str, trigger_id: str, dt: Optional[datetime]
    ) -> None:
        state = self.get_trigger_state(rule_id, trigger_id)
        state["next_run_at"] = dt.isoformat() if dt else None
        self._dirty = True

    def set_trigger_last_run(
        self, rule_id: str, trigger_id: str, dt: Optional[datetime]
    ) -> None:
        state = self.get_trigger_state(rule_id, trigger_id)
        state["last_run_at"] = dt.isoformat() if dt else None
        self._dirty = True

    def record_run(
        self, rule_id: str, trigger_id: str, now: datetime, outcome: str
    ) -> None:
        self.set_trigger_last_run(rule_id, trigger_id, now)
        state = self.get_trigger_state(rule_id, trigger_id)
        state["outcome"] = outcome
        state["count"] = state.get("count", 0) + 1
