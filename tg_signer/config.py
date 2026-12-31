import json
import re
from datetime import time
from enum import Enum
from pathlib import Path
from typing import (
    Annotated,
    Any,
    ClassVar,
    Dict,
    List,
    Literal,
    Optional,
    Self,
    Tuple,
    Type,
    TypeAlias,
    Union,
)

from croniter import CroniterError, croniter
from pydantic import (
    AnyHttpUrl,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

ChatId: TypeAlias = Union[int, str]


def parse_chat_id_or_username(value: Union[int, str]) -> ChatId:
    if isinstance(value, int):
        return value
    value = str(value).strip()
    if not value:
        raise ValueError("chat_id cannot be empty")
    if value.startswith("@"):
        if len(value) == 1:
            raise ValueError("username cannot be empty")
        return value
    return int(value)


def normalize_chat_ref(value: Union[int, str, None]) -> Union[int, str, None]:
    """把数字字符串形式的 chat/user 引用转成 int，其余原样返回。

    automation 的 ``_match_chat`` 只对 int 做数字比较，字符串 ``"-100123"`` 会落进
    ``@username`` 分支导致规则永不命中且不报错。这里做一次宽松归一化：
    纯数字（含负号）转 int，``@username`` 保持字符串。
    """
    if value is None or isinstance(value, int):
        return value
    text = str(value).strip()
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    return value


def normalize_sign_at(value: str) -> str:
    """校验签到时间，返回等价的 crontab 表达式。

    支持 ``HH:MM[:SS]`` 时间格式与 cron 表达式（全角冒号会先归一化）。
    非法输入抛 ``ValueError``，供配置校验层拦截。
    """
    text = str(value).replace("：", ":").strip()
    if not text:
        raise ValueError("sign_at 不能为空")
    try:
        parsed = time.fromisoformat(text)
    except ValueError:
        pass
    else:
        if parsed.tzinfo is not None:
            raise ValueError(
                f"sign_at 不支持时区偏移: {text!r}。"
                "签到时刻统一按 TZ 环境变量（缺省为系统本地时区）解释，"
                "请去掉偏移量，或用 TZ 环境变量指定时区。"
            )
        if parsed.second:
            return f"{parsed.minute} {parsed.hour} * * * {parsed.second}"
        return f"{parsed.minute} {parsed.hour} * * *"
    try:
        croniter(text).next()
    except CroniterError as exc:
        raise ValueError(f"不是合法的时间或 cron 表达式: {text}") from exc
    return text


def format_validation_error(exc: Exception) -> str:
    """把校验异常压成 ``字段: 原因`` 列表，便于直接展示给用户。"""
    if not isinstance(exc, ValidationError):
        return str(exc)
    errors = exc.errors()
    parts = [
        f"{'.'.join(str(loc) for loc in err['loc']) or '<root>'}: {err['msg']}"
        for err in errors[:8]
    ]
    if len(errors) > 8:
        parts.append(f"等 {len(errors)} 项")
    return "; ".join(parts)


class BaseJSONConfig(BaseModel):
    version: ClassVar[Union[str, int]] = 0
    olds: ClassVar[Optional[List[Type["BaseJSONConfig"]]]] = None

    @classmethod
    def _validate(cls, d):
        try:
            instance = cls.model_validate(d)
        except (ValidationError, TypeError) as exc:
            return None, format_validation_error(exc)
        return instance, None

    def to_jsonable(self):
        return {"version": self.version, **self.model_dump(mode="json")}

    @classmethod
    def to_current(cls, obj: Self):
        return obj

    @classmethod
    def _known_versions(cls) -> Dict[Union[str, int], Type["BaseJSONConfig"]]:
        """`cls` 及其所有祖先的 `{version: 类}` 映射。"""
        found: Dict[Union[str, int], Type["BaseJSONConfig"]] = {}
        stack: List[Type["BaseJSONConfig"]] = [cls]
        seen: set[Type["BaseJSONConfig"]] = set()
        while stack:
            current = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            found.setdefault(current.version, current)
            stack.extend(current.olds or [])
        return found

    @classmethod
    def _declared_version_error(cls, d: dict, declared) -> Optional[str]:
        """优先报「配置自己声明的那个版本」的字段错误。"""
        target = cls._known_versions().get(declared)
        if target is None or target is cls:
            return None
        _instance, target_err = target._validate(d)
        return target_err

    @classmethod
    def load_checked(cls, d: dict) -> Tuple[Optional[Self], bool, Optional[str]]:
        """与 load() 相同，但额外返回校验失败原因，供界面展示字段明细。

        配置若声明了 `version`，就以它为分发依据；未声明时维持原来的「先试当前
        版本，再沿 olds 链回溯」。
        """
        declared = d.get("version") if isinstance(d, dict) else None
        try_self_first = declared is None or declared == cls.version

        if try_self_first:
            instance, err = cls._validate(d)
            if instance is not None:
                return instance, False, None
        else:
            err = None

        for old in cls.olds or []:
            old_inst, _migrated, _old_err = old.load_checked(d)
            if old_inst is None:
                continue
            try:
                return old.to_current(old_inst), True, None
            except (ValidationError, TypeError) as exc:
                return None, False, format_validation_error(exc)

        if not try_self_first:
            instance, err = cls._validate(d)
            if instance is not None:
                return instance, False, None
            err = cls._declared_version_error(d, declared) or err

        return None, False, err

    @classmethod
    def load(cls, d: dict) -> Optional[Tuple[Self, bool]]:
        instance, migrated, _err = cls.load_checked(d)
        if instance is None:
            return None
        return instance, migrated


class SignConfigV1(BaseJSONConfig):
    version = 1

    chat_id: int
    sign_text: str
    sign_at: time
    random_seconds: int

    @classmethod
    def to_current(cls, obj: "SignConfigV1"):
        return SignConfigV2(
            chats=[
                SignChatV2(
                    chat_id=obj.chat_id,
                    sign_text=obj.sign_text,
                    delete_after=None,
                )
            ],
            sign_at=str(obj.sign_at),
            random_seconds=obj.random_seconds,
        )


class SignChatV2(BaseJSONConfig):
    chat_id: int
    delete_after: Optional[int] = None
    sign_text: str
    as_dice: bool = False
    text_of_btn_to_click: Optional[str] = None
    choose_option_by_image: bool = False
    has_calculation_problem: bool = False


class SignConfigV2(BaseJSONConfig):
    version: ClassVar = 2
    olds: ClassVar = [SignConfigV1]

    chats: List[SignChatV2]
    sign_at: str
    random_seconds: int = 0
    sign_interval: int = 1

    @classmethod
    def to_current(cls, obj: Union["SignConfigV2", "SignConfigV1"]):
        if isinstance(obj, SignConfigV1):
            obj = SignConfigV1.to_current(obj)
        v3_chats = []
        for chat in obj.chats:
            actions = []
            if chat.sign_text:
                if chat.as_dice:
                    actions.append(SendDiceAction(dice=chat.sign_text))
                else:
                    actions.append(SendTextAction(text=chat.sign_text))
            if chat.text_of_btn_to_click:
                actions.append(
                    ClickKeyboardByTextAction(text=chat.text_of_btn_to_click)
                )
            if chat.choose_option_by_image:
                actions.append(ChooseOptionByImageAction())
            if chat.has_calculation_problem:
                actions.append(ReplyByCalculationProblemAction())
            v3_chats.append(
                SignChatV3(
                    chat_id=chat.chat_id,
                    delete_after=chat.delete_after,
                    actions=actions,
                )
            )
        return SignConfigV3(
            sign_at=obj.sign_at,
            random_seconds=obj.random_seconds,
            sign_interval=obj.sign_interval,
            chats=v3_chats,
        )


class SupportAction(int, Enum):
    SEND_TEXT = 1
    SEND_DICE = 2
    CLICK_KEYBOARD_BY_TEXT = 3
    CHOOSE_OPTION_BY_IMAGE = 4
    REPLY_BY_CALCULATION_PROBLEM = 5

    @property
    def desc(self):
        return {
            SupportAction.SEND_TEXT: "发送普通文本",
            SupportAction.SEND_DICE: "发送Dice类型的emoji",
            SupportAction.CLICK_KEYBOARD_BY_TEXT: "根据文本点击键盘",
            SupportAction.CHOOSE_OPTION_BY_IMAGE: "根据图片选择选项",
            SupportAction.REPLY_BY_CALCULATION_PROBLEM: "回复计算题",
        }[self]


class SendTextAction(BaseModel):
    action: Literal[SupportAction.SEND_TEXT] = SupportAction.SEND_TEXT
    text: str


class SendDiceAction(BaseModel):
    action: Literal[SupportAction.SEND_DICE] = SupportAction.SEND_DICE
    dice: str


class ClickKeyboardByTextAction(BaseModel):
    action: Literal[SupportAction.CLICK_KEYBOARD_BY_TEXT] = (
        SupportAction.CLICK_KEYBOARD_BY_TEXT
    )
    text: str


class ChooseOptionByImageAction(BaseModel):
    action: Literal[SupportAction.CHOOSE_OPTION_BY_IMAGE] = (
        SupportAction.CHOOSE_OPTION_BY_IMAGE
    )


class ReplyByCalculationProblemAction(BaseModel):
    action: Literal[SupportAction.REPLY_BY_CALCULATION_PROBLEM] = (
        SupportAction.REPLY_BY_CALCULATION_PROBLEM
    )


ActionT: TypeAlias = Union[
    SendTextAction,
    SendDiceAction,
    ClickKeyboardByTextAction,
    ChooseOptionByImageAction,
    ReplyByCalculationProblemAction,
]


class SignChatV3(BaseJSONConfig):
    chat_id: ChatId
    message_thread_id: Optional[int] = None
    name: Optional[str] = None
    delete_after: Optional[int] = None
    actions: List[ActionT]
    action_interval: float = 1

    @field_validator("chat_id", mode="before")
    @classmethod
    def _parse_chat_id(cls, value):
        return parse_chat_id_or_username(value)

    @property
    def requires_ai(self) -> bool:
        ai_actions = {
            SupportAction.CHOOSE_OPTION_BY_IMAGE,
            SupportAction.REPLY_BY_CALCULATION_PROBLEM,
        }
        return any(action.action in ai_actions for action in self.actions)


class SignConfigV3(BaseJSONConfig):
    version: ClassVar = 3
    olds: ClassVar = [SignConfigV2]

    chats: List[SignChatV3]
    sign_at: str
    random_seconds: int = Field(default=0, ge=0)
    sign_interval: int = 1

    @field_validator("sign_at")
    @classmethod
    def _check_sign_at(cls, value: str) -> str:
        normalize_sign_at(value)
        return value

    @model_validator(mode="after")
    def _check_has_chats(self) -> Self:
        """``chats`` 不能为空。

        一个没有配置任何 chat 的签到任务不会发出任何签到消息，但
        ``sign_once`` 里的 ``succeeded or not config.chats`` 仍会走
        「写入今日签到记录并返回成功」这一支 —— 于是记录页显示今日已签到、
        ``run-once`` 退出 0、当天不再重试，而实际上什么都没发生。
        这属于「配置合法、行为静默错乱」，与 ``AutomationConfig`` 拒绝重复
        rule/trigger id 是同一类问题，所以在校验层直接拦住并说明原因。
        """
        if not self.chats:
            raise ValueError(
                "chats 不能为空：一个没有配置任何 chat 的签到任务不会发送任何"
                "签到消息，但会被记成「今日已签到」且当天不再重试。"
                "请至少配置一个要签到的群/频道"
            )
        return self

    @property
    def requires_ai(self) -> bool:
        return any(chat.requires_ai for chat in self.chats)


TextRuleT: TypeAlias = Literal["exact", "contains", "regex", "all"]


class UDPForward(BaseModel):
    type: Literal["udp"] = "udp"
    host: str
    port: int


class HttpCallback(BaseModel):
    type: Literal["http"] = "http"
    url: AnyHttpUrl
    headers: Optional[Dict[str, str]] = None
    method: Literal["post"] = "post"


class ChatRefsMixin(BaseModel):
    """把数字字符串形式的 chat/user 引用归一化成 int，@username 保持字符串。"""

    @field_validator(
        "chat_id", "chat_ids", "from_user_ids", mode="before", check_fields=False
    )
    @classmethod
    def _normalize_chat_refs(cls, value):
        if isinstance(value, list):
            return [normalize_chat_ref(item) for item in value]
        return normalize_chat_ref(value)


class MessageTriggerParams(ChatRefsMixin):
    model_config = ConfigDict(extra="forbid")

    chat_id: Optional[Union[int, str]] = None
    chat_ids: Optional[List[Union[int, str]]] = None
    from_user_ids: Optional[List[Union[int, str]]] = None
    reply_to_me: bool = False
    reply_to_message_id: Optional[int] = None
    ignore_case: bool = True


class TimerTriggerParams(ChatRefsMixin):
    model_config = ConfigDict(extra="forbid")

    chat_id: Optional[Union[int, str]] = None
    cron: Optional[str] = None
    interval_seconds: Optional[int] = Field(default=None, gt=0)
    random_seconds: int = Field(default=0, ge=0)


class StartupTriggerParams(ChatRefsMixin):
    model_config = ConfigDict(extra="forbid")

    chat_id: Optional[Union[int, str]] = None


class BaseTriggerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: Optional[str] = None


class MessageTriggerConfig(BaseTriggerConfig):
    type: Literal["message"]
    params: MessageTriggerParams = Field(default_factory=MessageTriggerParams)


class TimerTriggerConfig(BaseTriggerConfig):
    type: Literal["timer"]
    params: TimerTriggerParams = Field(default_factory=TimerTriggerParams)


class StartupTriggerConfig(BaseTriggerConfig):
    type: Literal["startup"]
    params: StartupTriggerParams = Field(default_factory=StartupTriggerParams)


TriggerConfig: TypeAlias = Annotated[
    Union[MessageTriggerConfig, TimerTriggerConfig, StartupTriggerConfig],
    Field(discriminator="type"),
]


class FilterConfig(ChatRefsMixin):
    chat_id: Optional[Union[int, str]] = None
    chat_ids: Optional[List[Union[int, str]]] = None
    from_user_ids: Optional[List[Union[int, str]]] = None
    text_rule: TextRuleT = "all"
    text_value: Optional[str] = None
    ignore_case: bool = True


class HandlerConfig(BaseModel):
    handler: str
    params: Dict[str, Any] = Field(default_factory=dict)


class RuleConfig(BaseModel):
    id: str
    enabled: bool = True
    triggers: List[TriggerConfig]
    filters: Optional[FilterConfig] = None
    handlers: List[HandlerConfig]
    vars: Dict[str, Any] = Field(default_factory=dict)


AUTOMATION_CONFIG_FILE_NAMES = ("config.json", "config.yaml", "config.yml")
YAML_CONFIG_SUFFIXES = frozenset({".yml", ".yaml"})


def find_automation_config_file(
    directory: "Path", *, require_file: bool = False
) -> Optional["Path"]:
    """按统一顺序返回目录下第一个自动化配置文件。"""
    check = Path.is_file if require_file else Path.exists
    for name in AUTOMATION_CONFIG_FILE_NAMES:
        candidate = directory / name
        if check(candidate):
            return candidate
    return None


def read_automation_config_payload(path: "Path") -> Dict[str, Any]:
    """按后缀读取自动化配置为 dict（JSON 或 YAML）。

    CLI 引擎与 WebUI 都需要这一步，此前两边各写一份，WebUI 那份把
    ``yaml.YAMLError`` 包成了 ``ValueError``、CLI 那份没包 —— 同一份手改坏的
    YAML 在 WebUI 里得到 400，在 CLI 里却漏出裸异常。共用这一份即可。
    """
    if path.suffix in YAML_CONFIG_SUFFIXES:
        try:
            import yaml  # type: ignore
        except ModuleNotFoundError as exc:
            raise ValueError("未安装pyyaml，无法读取YAML配置") from exc
        try:
            with open(path, "r", encoding="utf-8") as fp:
                payload = yaml.safe_load(fp) or {}
        except yaml.YAMLError as exc:
            raise ValueError(f"YAML 解析失败: {exc}") from exc
        if not isinstance(payload, dict):
            raise ValueError("YAML配置必须是字典结构")
        return payload
    with open(path, "r", encoding="utf-8") as fp:
        return json.load(fp)


class AutomationConfig(BaseJSONConfig):
    version: ClassVar = 1

    rules: List[RuleConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_unique_ids(self) -> Self:
        """rule id 与 trigger id 必须唯一。

        重复的 rule id 会让两条规则共用同一个 state 桶(rules.<id>.vars 互相
        覆盖),重复的 trigger id 会让 timer 的下次执行时间互相覆盖 —— 都是
        「配置合法、行为静默错乱」,所以在校验层直接拦住。
        """
        seen_rule_ids: set[str] = set()
        for rule in self.rules:
            if rule.id in seen_rule_ids:
                raise ValueError(f"重复的 rule id: {rule.id!r}；每条规则的 id 必须唯一")
            seen_rule_ids.add(rule.id)
            seen_trigger_ids: set[str] = set()
            for index, trigger in enumerate(rule.triggers):
                trigger_id = trigger.id or f"{rule.id}:{index}"
                if trigger_id in seen_trigger_ids:
                    raise ValueError(
                        f"rule {rule.id!r} 内重复的 trigger id: {trigger_id!r}"
                    )
                seen_trigger_ids.add(trigger_id)
        return self

    @property
    def requires_ai(self) -> bool:
        return any(
            handler.handler == "ai_reply"
            for rule in self.rules
            for handler in rule.handlers
        )
