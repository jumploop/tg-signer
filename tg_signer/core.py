import asyncio
import inspect
import json
import logging
import os
import pathlib
import random
import sqlite3
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import (
    Awaitable,
    BinaryIO,
    Callable,
    Dict,
    Generic,
    List,
    Optional,
    Tuple,
    Type,
    TypeVar,
    Union,
)
from urllib import parse

from croniter import CroniterError, croniter
from pydantic import ValidationError
from pyrogram import Client as BaseClient
from pyrogram import errors, filters
from pyrogram.enums import ChatMembersFilter, ChatType
from pyrogram.handlers import EditedMessageHandler, MessageHandler
from pyrogram.session import Session
from pyrogram.storage.sqlite_storage import SQLiteStorage
from pyrogram.types import (
    Chat,
    Folder,
    ForumTopic,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    Object,
    User,
)

from tg_signer.config import (
    ActionT,
    BaseJSONConfig,
    ChatId,
    ChooseOptionByImageAction,
    ClickKeyboardByTextAction,
    ReplyByCalculationProblemAction,
    SendDiceAction,
    SendTextAction,
    SignChatV3,
    SignConfigV3,
    SupportAction,
    normalize_sign_at,
    parse_chat_id_or_username,
)

from ._kurigram import SafeGetForumTopics
from .ai_tools import AITools, OpenAIConfigManager
from .sign_record_store import SignRecordStore
from .utils import (
    UserInput,
    get_now,
    message_text,
    restrict_file_permissions,
    write_json_atomic,
    write_text_atomic,
)

logger = logging.getLogger("tg-signer")

DICE_EMOJIS = ("🎲", "🎯", "🏀", "⚽", "🎳", "🎰")
_PROXY_DEFAULT_PORTS = {"socks4": 1080, "socks5": 1080, "http": 8080}

# Kurigram 2.2.27 移除了 ``Client(loop=...)`` 参数，改由 ``start()`` 记录当前
# 运行中的 loop。这里按实际签名决定是否透传，避免在 2.2.19 ~ 2.2.26 上丢失
# 调用方指定的 loop，也避免在 2.2.27+ 上直接 TypeError。
_CLIENT_ACCEPTS_LOOP = "loop" in inspect.signature(BaseClient.__init__).parameters

Session.START_TIMEOUT = 5  # 原始超时时间为2秒，但一些代理访问会超时，所以这里调大一点

OPENAI_USE_PROMPT = "当前任务需要配置大模型，请确保运行前正确设置`OPENAI_API_KEY`, `OPENAI_BASE_URL`, `OPENAI_MODEL`等环境变量，或通过`tg-signer llm-config`持久化配置。"

CHAT_TYPE_LABELS = {
    ChatType.BOT: "BOT",
    ChatType.GROUP: "群组",
    ChatType.SUPERGROUP: "超级群组",
    ChatType.CHANNEL: "频道",
    ChatType.FORUM: "论坛群组",
    ChatType.DIRECT: "频道私信",
}


class ChatFolderError(RuntimeError):
    """Raised when an explicit Telegram chat folder cannot be used."""


def readable_message(message: Message):
    s = "\nMessage: "
    s += f"\n  text: {message.text or ''}"
    if message.photo:
        s += f"\n  图片: [({message.photo.width}x{message.photo.height}) {message.caption}]"
    if message.reply_markup:
        if isinstance(message.reply_markup, InlineKeyboardMarkup):
            s += "\n  InlineKeyboard: "
            for row in message.reply_markup.inline_keyboard:
                s += "\n   "
                for button in row:
                    s += f"{button.text} | "
    return s


def _message_sender_label(message: Message) -> str:
    """消息发送者标签,用于日志。

    频道原生帖子、匿名管理员发言、服务消息都可能没有 ``from_user``,直接取
    ``message.from_user.username`` 会抛 AttributeError 并把这条消息丢掉。
    """
    sender = getattr(message, "from_user", None)
    if sender is not None:
        return str(sender.username or sender.id)
    chat = getattr(message, "chat", None)
    if chat is None:
        return "未知发送者"
    if getattr(chat, "username", None):
        return f"@{chat.username}"
    return f"chat {getattr(chat, 'id', '?')}"


def _normalize_option_text(text: str) -> str:
    return "".join(text.split())


def _get_inline_keyboard_buttons(message: Message) -> list[InlineKeyboardButton]:
    if not isinstance(getattr(message, "reply_markup", None), InlineKeyboardMarkup):
        return []
    return [
        button
        for row in message.reply_markup.inline_keyboard
        for button in row
        if button.text
    ]


def readable_chat(chat: Chat):
    type_ = CHAT_TYPE_LABELS.get(chat.type, "个人")
    return f"id: {chat.id}, username: {chat.username or '-'}, title: {chat.title or '-'}, type: {type_}, name: {chat.first_name or '-'}"


def chat_to_dict(chat: Chat) -> dict:
    """把 Chat 转成可 JSON 序列化的 dict,供登录缓存/WebUI 复用。"""
    return {
        "id": chat.id,
        "title": chat.title,
        "type": chat.type,
        "username": chat.username,
        "first_name": chat.first_name,
        "last_name": chat.last_name,
    }


def write_latest_chats(path: pathlib.Path, chats: list[dict]) -> None:
    """把 ``chat_to_dict`` 的结果落到 ``latest_chats.json``。

    登录缓存此前在 core（CLI 登录）和 webui.account（WebUI 登录）各写一份，
    两边的 ``json.dump(default=...)`` 还不一样 —— 同一个文件被两条路径写成两种
    字节。``default=Object.default`` 是 pyrogram 自带的枚举序列化，留这一份即可
    （``chat_to_dict`` 的其余字段都已是 JSON 原生类型）。
    """
    write_json_atomic(path, chats, default=Object.default)


def _folder_dynamic_rules(folder: Folder) -> list[str]:
    return [
        label
        for enabled, label in (
            (folder.include_contacts, "联系人"),
            (folder.include_non_contacts, "非联系人"),
            (folder.include_bots, "机器人"),
            (folder.include_groups, "群组"),
            (folder.include_channels, "频道"),
        )
        if enabled
    ]


def _explicit_folder_chats(folder: Folder) -> list[Chat]:
    dynamic_rules = _folder_dynamic_rules(folder)
    if dynamic_rules:
        rules = "、".join(dynamic_rules)
        raise ChatFolderError(
            f"Folder「{folder.name}」包含动态规则（{rules}），当前仅支持手动添加对话的普通 Folder。"
        )

    seen_chat_ids = set()
    chats = []
    for chat in [
        *(folder.pinned_chats or []),
        *(folder.included_chats or []),
    ]:
        if chat is None or chat.id in seen_chat_ids:
            continue
        seen_chat_ids.add(chat.id)
        chats.append(chat)
    return chats


def _select_chat_folder(folders: list[Folder], selector: str) -> Folder:
    selector = selector.strip()
    if selector.isdecimal():
        folder_id = int(selector)
        for folder in folders:
            if folder.id == folder_id:
                return folder

    matches = [folder for folder in folders if folder.name == selector]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        ids = "、".join(str(folder.id) for folder in matches)
        raise ChatFolderError(
            f"存在多个名为「{selector}」的 Folder，请改用 ID（{ids}）。"
        )

    available = "、".join(f"{folder.id}:{folder.name}" for folder in folders)
    if not available:
        available = "无"
    raise ChatFolderError(
        f"未找到 Folder「{selector}」。可用 Folder（ID:名称）：{available}"
    )


def chat_has_forum_topics(chat: Chat) -> bool:
    return chat.type == ChatType.FORUM or (
        chat.type == ChatType.SUPERGROUP and chat.is_forum
    )


def readable_topic(topic: ForumTopic) -> str:
    # Kurigram 2.2.27 起 ForumTopic 使用 ``name``；旧版本/测试替身仍用 ``title``。
    title = getattr(topic, "name", None) or getattr(topic, "title", None) or "-"
    return (
        f"message_thread_id: {topic.id}, title: {title}, "
        f"closed: {bool(getattr(topic, 'is_closed', False))}, "
        f"pinned: {bool(getattr(topic, 'is_pinned', False))}"
    )


_CLIENT_INSTANCES: dict[str, "Client"] = {}

# reference counts and async locks for shared client lifecycle management
# Keyed by account name. Use asyncio locks to serialize start/stop operations
# so multiple coroutines in the same process can safely share one Client.
_CLIENT_REFS: defaultdict[str, int] = defaultdict(int)
_CLIENT_ASYNC_LOCKS: dict[str, asyncio.Lock] = {}

# login bootstrap state keyed by account key. This prevents concurrent tasks
# from repeatedly calling get_me/get_dialogs for the same account.
_LOGIN_ASYNC_LOCKS: dict[str, asyncio.Lock] = {}
_LOGIN_USERS: dict[str, User] = {}

_API_ASYNC_LOCKS: dict[str, asyncio.Lock] = {}
_API_LAST_CALL_AT: dict[str, float] = {}
_API_MIN_INTERVAL_SECONDS = 0.35
_API_FLOODWAIT_PADDING_SECONDS = 0.5
_API_MAX_FLOODWAIT_RETRIES = 2

# 命中 PEER_ID_INVALID 后重建 peer 缓存时最多扫描的最近对话条数。
# GetDialogs 每页 100 条,这个上限等于最多 3 次请求;只是失败兜底,不常触发。
_PEER_REFRESH_DIALOG_LIMIT = 300

# 一轮签到里所有 chat 都失败时的重试间隔(秒)。不能直接等到下一个 sign_at,
# 否则一次网络抖动就等同于当天漏签。
_ALL_FAILED_RETRY_SECONDS = 60
_MAX_ALL_FAILED_RETRIES = 3

# 「部分 chat 失败」时的最大重试轮数。超过就写入今日签到记录并报 ERROR,
# 点名是哪几个 chat 没签上。
# 必须设上限:否则某个 chat 永久失败(机器人已退群 / 账号被移除)会让 run 每
# 60 秒重试一次、直到明天,期间还朝那个群反复重发签到消息。
# 不影响「全部 chat 都失败」——那种情况本来就应该一直重试到签上为止。
_MAX_PARTIAL_RETRIES = 3

RouteKey = tuple[ChatId, Optional[int]]


def forget_client(key: str) -> None:
    """清掉某个 key 的 client 缓存与配套状态。

    这是模块外（如 WebUI 关闭登录会话）回收 client 状态的**唯一入口**：调用方
    不该再去戳 `_CLIENT_INSTANCES` 这类私有容器，否则一旦新增状态就会漏清理。

    只应在一个 client 已停止、且确定不再有人持有时调用。

    刻意**不清理** `_CLIENT_ASYNC_LOCKS` / `_LOGIN_ASYNC_LOCKS` /
    `_API_ASYNC_LOCKS`：这三把锁是该 key 互斥的唯一凭据，一旦清掉，并发的
    `__aenter__` 会各自新建一把锁，双方同时进入临界区，引用计数与 `start()` /
    `stop()` 都会被重复执行。这些锁按 key 数量有界，保留它们才是正确的。

    `_LOGIN_USERS` 同样保留：它是「本会话已初始化」的缓存，清掉会导致重新
    `get_me` / `get_dialogs` 并重写 `latest_chats.json`，代价高于收益。
    """
    _CLIENT_INSTANCES.pop(key, None)
    _CLIENT_REFS.pop(key, None)
    _API_LAST_CALL_AT.pop(key, None)


class Client(SafeGetForumTopics, BaseClient):
    def __init__(self, name: str, *args, **kwargs):
        key = kwargs.pop("key", None)
        loop = kwargs.pop("loop", None)
        if loop is not None and _CLIENT_ACCEPTS_LOOP:
            kwargs["loop"] = loop
        super().__init__(name, *args, **kwargs)
        if loop is None:
            loop = getattr(self, "loop", None)
        if loop is None:
            try:
                loop = asyncio.get_event_loop()
            except RuntimeError:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
        self.loop = loop
        self.key = key or str(pathlib.Path(self.workdir).joinpath(self.name).resolve())
        if self.in_memory and not self.session_string:
            self.load_session_string()
            self.storage = SQLiteStorage(
                name=self.name,
                workdir=self.workdir,
                session_string=self.session_string,
                in_memory=True,
            )

    async def __aenter__(self):
        lock = _CLIENT_ASYNC_LOCKS.get(self.key)
        if lock is None:
            lock = asyncio.Lock()
            _CLIENT_ASYNC_LOCKS[self.key] = lock
        async with lock:
            _CLIENT_REFS[self.key] += 1
            if _CLIENT_REFS[self.key] == 1:
                try:
                    await self.start()
                except ConnectionError:
                    # 无法连接不代表「不可用」:调用方会通过后续 API 调用报错,
                    # 而 OSError/ConnectionError 在 normal_run 里本就是可重试的。
                    pass
                except BaseException:
                    # start() 抛其它异常时必须回滚计数。否则该 key 的引用计数
                    # 永久漂移为 1:后续 __aenter__ 会跳过 start()(误判为已在
                    # 运行),__aexit__ 还会去 stop() 一个从未启动的 client。
                    _CLIENT_REFS[self.key] -= 1
                    raise
            return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        lock = _CLIENT_ASYNC_LOCKS.get(self.key)
        if lock is None:
            return
        async with lock:
            _CLIENT_REFS[self.key] -= 1
            if _CLIENT_REFS[self.key] == 0:
                try:
                    await self.stop()
                except ConnectionError:
                    pass
                except Exception as exc:  # noqa: BLE001
                    # stop() → terminate() → storage.save() → sqlite commit，
                    # 库被占用时抛的是 sqlite3.OperationalError —— 既不是
                    # ConnectionError 也不是 OSError。原来它会直接逃出 __aexit__，
                    # 下面两行 pop 被跳过（client 与限流时间戳永久残留），异常再
                    # 一路冒到 normal_run 的 `except (OSError, errors.Unauthorized)`
                    # 之外，把整个签到守护进程打死。清理必须无条件走完。
                    logger.warning(f"关闭 client 失败(已忽略): {exc}", exc_info=True)
                _CLIENT_INSTANCES.pop(self.key, None)
                # 引用归零即没有任何在途调用，限流时间戳已无意义，顺手回收，
                # 避免 _API_LAST_CALL_AT 随账号数无界增长。
                _API_LAST_CALL_AT.pop(self.key, None)

    @property
    def session_string_file(self):
        return self.workdir / (self.name + ".session_string")

    async def save_session_string(self):
        # session_string 等同于账号登录态:先在临时文件上收紧权限,再原子替换。
        write_text_atomic(
            self.session_string_file,
            await self.export_session_string(),
            before_replace=restrict_file_permissions,
        )

    def load_session_string(self):
        logger.info("Loading session_string from local file.")
        if self.session_string_file.is_file():
            with open(self.session_string_file, "r") as fp:
                self.session_string = fp.read()
                logger.info("The session_string has been loaded.")
        return self.session_string

    async def log_out(self):
        result = await super().log_out()
        if self.session_string_file.is_file():
            os.remove(self.session_string_file)
        return result


DEFAULT_API_ID = 611335
DEFAULT_API_HASH = "d524b414d21f4d37f08684c1df41ac9c"
_api_default_warned = False


def get_api_config():
    """返回 ``(api_id, api_hash)``。

    未设置 ``TG_API_ID`` / ``TG_API_HASH`` 时回退到内置的示例凭据 —— 那是所有
    未配置用户共享的同一个 Telegram 应用(配额共用、风控互相关联)。这里只做
    一次强提示而不 fail-fast,避免打断已经在跑的既有部署。
    """
    global _api_default_warned
    api_id_env = os.environ.get("TG_API_ID")
    api_hash_env = os.environ.get("TG_API_HASH")
    if (not api_id_env or not api_hash_env) and not _api_default_warned:
        _api_default_warned = True
        logger.warning(
            "未设置 TG_API_ID/TG_API_HASH,正在使用内置示例凭据。该凭据为所有"
            "未配置用户共享,存在配额耗尽与风控关联风险,建议改用自建应用凭据"
            "(https://my.telegram.org)。"
        )
    return int(api_id_env or DEFAULT_API_ID), api_hash_env or DEFAULT_API_HASH


def get_proxy(proxy: str = None):
    proxy = proxy or os.environ.get("TG_PROXY")
    if proxy:
        r = parse.urlparse(proxy)
        return {
            "scheme": r.scheme,
            "hostname": r.hostname,
            "port": r.port or _PROXY_DEFAULT_PORTS.get(r.scheme),
            "username": r.username,
            "password": r.password,
        }
    return None


def get_client(
    name: str = "my_account",
    proxy: dict = None,
    workdir: Union[str, pathlib.Path] = ".",
    session_string: str = None,
    in_memory: bool = False,
    **kwargs,
) -> Client:
    proxy = proxy or get_proxy()
    api_id, api_hash = get_api_config()
    key = str(pathlib.Path(workdir).joinpath(name).resolve())
    if key in _CLIENT_INSTANCES:
        return _CLIENT_INSTANCES[key]
    client = Client(
        name,
        api_id=api_id,
        api_hash=api_hash,
        proxy=proxy,
        workdir=workdir,
        session_string=session_string,
        in_memory=in_memory,
        key=key,
        **kwargs,
    )
    _CLIENT_INSTANCES[key] = client
    return client


def make_dirs(path: pathlib.Path, exist_ok=True):
    path = pathlib.Path(path)
    if not path.is_dir():
        os.makedirs(path, exist_ok=exist_ok)
    return path


def get_event_loop() -> asyncio.AbstractEventLoop:
    try:
        loop = asyncio.get_event_loop()
    except RuntimeError:
        loop = None
    if loop is None or loop.is_closed():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    return loop


ConfigT = TypeVar("ConfigT", bound=BaseJSONConfig)
ApiCallResultT = TypeVar("ApiCallResultT")


def _coerce_delete_after(value) -> float | None:
    """把 ``delete_after`` 规整为非负秒数；无法解析时返回 ``None``。

    YAML/JSON 里写成 ``delete_after: "5"`` 是很常见的笔误，而 ``asyncio.sleep``
    收到字符串会抛 ``TypeError`` —— 关键在于**此时消息已经投递出去了**，
    异常冒泡会让一次成功的签到被判为失败。
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        seconds = float(value)
    elif isinstance(value, str):
        try:
            seconds = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    if seconds != seconds or seconds in (float("inf"), float("-inf")):
        # nan / inf：sleep 会立刻返回或永不返回，都不是「等 N 秒后删除」。
        return None
    return max(0.0, seconds)


async def _delete_message_later(worker, message, delete_after, label: str) -> None:
    """按 ``delete_after`` 删除刚发出的消息。

    删除失败**绝不能**影响签到结果：消息已经送达、机器人也已经登记，这一步
    纯粹是本地回收。群里没有删除权限时 Telegram 返回
    ``MESSAGE_DELETE_FORBIDDEN``（非常常见），原来它会一路冒泡出
    ``send_message`` → ``sign_a_chat`` → ``sign_once`` 的 ``except``，把一次
    **成功**的签到判成失败：``run-once`` 退出码 1（cron/监控误报），``run``
    则每 60 秒重发一次签到消息刷屏。
    """
    if delete_after is None:
        return
    seconds = _coerce_delete_after(delete_after)
    if seconds is None:
        worker.log(
            f"delete_after 不是有效的秒数，已忽略自动删除: {delete_after!r}",
            level="WARNING",
        )
        return
    worker.log(f"{label} will be deleted after {seconds} seconds.")
    worker.log("Waiting...")
    await asyncio.sleep(seconds)
    try:
        await worker._call_telegram_api("messages.DeleteMessages", message.delete)
    except Exception as exc:  # noqa: BLE001
        worker.log(
            f"{label} 删除失败（已忽略，不影响签到结果）: {exc}", level="WARNING"
        )
        return
    worker.log(f"{label} deleted!")


def _ask_non_negative_int(prompt: str) -> int:
    """交互式读取非负整数，非法输入重新询问。

    直接把 ``int(float(...))`` 的结果交给 pydantic 时，负数/``inf`` 会在
    ``model_validate`` 里抛出未捕获的异常，整个 ``reconfig`` 以裸 traceback
    退出。这里按 ``sign_at`` 的既有做法就地重问。
    """
    while True:
        raw = input(prompt) or "0"
        try:
            value = int(float(raw))
        except (ValueError, OverflowError):
            print("请输入不小于 0 的数字")
            continue
        if value < 0:
            print("请输入不小于 0 的数字")
            continue
        return value


class BaseUserWorker(Generic[ConfigT]):
    _workdir = "."
    _tasks_dir = "tasks"
    cfg_cls: Type["ConfigT"] = BaseJSONConfig

    def __init__(
        self,
        task_name: str = None,
        session_dir: str = ".",
        account: str = "my_account",
        proxy=None,
        workdir=None,
        session_string: str = None,
        in_memory: bool = False,
        *,
        loop: Optional[asyncio.AbstractEventLoop] = None,
    ):
        self.task_name = task_name or "my_task"
        self._session_dir = pathlib.Path(session_dir)
        self._account = account
        self._proxy = proxy
        if workdir:
            self._workdir = pathlib.Path(workdir)
        if loop is None:
            loop = get_event_loop()
        self.app = get_client(
            account,
            proxy,
            workdir=self._session_dir,
            session_string=session_string,
            in_memory=in_memory,
            loop=loop,
        )
        self.loop = self.app.loop
        self.user: Optional[User] = None
        self._config = None
        self._ai_tools: Optional[AITools] = None
        self.context = self.ensure_ctx()

    def ensure_ctx(self):
        return {}

    def app_run(self, coroutine):
        # 返回协程结果:调用方(如 CLI 的 run_once)要靠它判断本轮签到是否成功,
        # 丢掉返回值就只能一律当成成功。
        return self.loop.run_until_complete(coroutine)

    @staticmethod
    def _ensure_dir(path) -> pathlib.Path:
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def workdir(self) -> pathlib.Path:
        return self._ensure_dir(pathlib.Path(self._workdir))

    @property
    def tasks_dir(self):
        return self._ensure_dir(self.workdir / self._tasks_dir)

    @property
    def task_dir(self):
        return self._ensure_dir(self.tasks_dir / self.task_name)

    def get_user_dir(self, user: User):
        return self._ensure_dir(self.workdir / "users" / str(user.id))

    @property
    def config_file(self):
        return self.task_dir.joinpath("config.json")

    @property
    def config(self) -> ConfigT:
        return self._config or self.load_config()

    @config.setter
    def config(self, value):
        self._config = value

    def log(self, msg, level: str = "INFO", **kwargs):
        msg = f"账户「{self._account}」- 任务「{self.task_name}」: {msg}"
        logger.log(getattr(logging, level.upper(), logging.DEBUG), msg, **kwargs)

    async def _call_telegram_api(
        self,
        operation: str,
        call: Callable[[], Awaitable[ApiCallResultT]],
        *,
        retry_on_floodwait: bool = True,
        peer: Optional[Union[int, str]] = None,
        call_with_peer: Optional[
            Callable[[Union[int, str]], Awaitable[ApiCallResultT]]
        ] = None,
    ) -> ApiCallResultT:
        """统一限流 + FloodWait 重试，并在给定 ``peer`` 时兜底 PEER_ID_INVALID。

        ``peer`` 只在调用方明确知道「这次调用针对哪个会话」时传入（发消息、
        拉成员等）。命中 ``PeerIdInvalid`` 时先重建该会话在 session 里的映射，
        再重试一次；仍然失败才把原始错误抛给调用方，不会无限重试。

        ``call_with_peer`` 让重试可以换一个标识符：数字 id 报错但能解析出
        ``@username`` 时，用 username 重新调用一次 —— ResolveUsername 由服务端
        完成，不依赖本地 session 里是否存了 access_hash。
        """
        key = self.app.key
        lock = _API_ASYNC_LOCKS.get(key)
        if lock is None:
            lock = asyncio.Lock()
            _API_ASYNC_LOCKS[key] = lock

        retries_left = _API_MAX_FLOODWAIT_RETRIES
        # 只在调用方给出会话时允许一次「重新解析 + 重试」；取自身信息、删消息
        # 这类与具体会话无关的调用重试没有意义。
        peer_retries_left = 1 if peer is not None else 0
        peer_error: Optional[BaseException] = None
        while True:
            async with lock:
                loop = asyncio.get_running_loop()
                last_called_at = _API_LAST_CALL_AT.get(key)
                if last_called_at is not None:
                    wait_for = _API_MIN_INTERVAL_SECONDS - (
                        loop.time() - last_called_at
                    )
                    if wait_for > 0:
                        # 限流间隔必须在锁内等待,否则并发调用会挤在一起打出去。
                        await asyncio.sleep(wait_for)
                try:
                    result = await call()
                except errors.FloodWait as e:
                    _API_LAST_CALL_AT[key] = loop.time()
                    if not retry_on_floodwait or retries_left <= 0:
                        raise
                    retries_left -= 1
                    wait_seconds = (
                        max(float(getattr(e, "value", 0) or 0), 0)
                        + _API_FLOODWAIT_PADDING_SECONDS
                    )
                    self.log(
                        f"{operation} 触发 FloodWait，等待 {wait_seconds:.1f}s 后重试（剩余重试 {retries_left} 次）",
                        level="WARNING",
                    )
                except errors.PeerIdInvalid as e:
                    _API_LAST_CALL_AT[key] = loop.time()
                    if peer_retries_left <= 0:
                        raise
                    peer_retries_left -= 1
                    peer_error = e
                    self.log(
                        f"{operation} 报 PEER_ID_INVALID，尝试重新解析会话 {peer!r}",
                        level="WARNING",
                    )
                else:
                    _API_LAST_CALL_AT[key] = loop.time()
                    return result
            if peer_error is not None:
                error, peer_error = peer_error, None
                resolved_peer = await self._refresh_peer(peer)
                if resolved_peer is not None:
                    if resolved_peer != peer:
                        self.log(
                            f"会话 {peer!r} 改用 {resolved_peer!r} 重试 {operation}"
                        )
                        if call_with_peer is not None:

                            async def _retry_with(resolved=resolved_peer):
                                return await call_with_peer(resolved)

                            call = _retry_with
                        peer = resolved_peer
                    else:
                        self.log(f"会话 {peer!r} 已重新登记，重试 {operation}")
                    continue
                self.log(
                    f"{operation} 失败：会话 {peer!r} 不在 session 中（缺少 access_hash）。"
                    "请用该账号在 Telegram 里打开一次该对话，或把 chat_id 改成 @username。",
                    level="ERROR",
                )
                raise error
            # 退避必须在锁外等待:FloodWait 常见数百秒,持锁等待会把同一
            # client 的其它任务(包括其它 chat 的签到)全部串行阻塞。
            await asyncio.sleep(wait_seconds)

    async def _refresh_peer(self, peer: Union[int, str]) -> Optional[Union[int, str]]:
        """重建 ``peer`` 在 session 里的映射，返回重试时应使用的标识符。

        Telegram 的数字 id 只有配上 access_hash 才能定位会话，而 access_hash
        只在真正和该会话产生交互时才会写进 session。重新登录 / 换号后 session
        里没有这个 peer，``send_message`` 就会直接 400 PEER_ID_INVALID —— 哪怕
        配置里的 chat_id 本身是对的。

        两种重建方式：

        - ``@username``：走 contacts.ResolveUsername，服务端会顺带下发 access_hash；
        - 数字 id：翻最近的对话，GetDialogs 会把用户 / 群组 / 频道写回 session，
          已归档的对话再单独扫一遍。

        返回值：

        - ``None``：重建失败，调用方应把原始 ``PeerIdInvalid`` 抛出去；
        - ``@username``：该会话有公开 username，用它重试可以绕开本地
          access_hash（Bot 场景最稳）；
        - 原始数字 id：access_hash 已写回 session，可以原样重试。
        """
        if isinstance(peer, str) and peer.lstrip("@").isdigit():
            # 纯数字字符串在 Kurigram 里会被当成手机号走 ResolvePhone，
            # 这里统一归一化成 int，保证后续比较 / 解析走同一条路径。
            peer = int(peer.lstrip("@"))

        if isinstance(peer, str):
            try:
                await self._call_telegram_api(
                    "contacts.ResolveUsername",
                    lambda: self.app.get_chat(peer, force_full=False),
                )
            except Exception as e:  # noqa: BLE001
                self.log(f"按 username 重新解析会话失败: {e}", level="WARNING")
                return None
            return peer

        username: Optional[str] = None

        async def _scan_dialogs() -> bool:
            nonlocal username
            for from_archive in (False, True):
                async for dialog in self.app.get_dialogs(
                    limit=_PEER_REFRESH_DIALOG_LIMIT,
                    from_archive=from_archive,
                ):
                    chat = getattr(dialog, "chat", None)
                    if chat is not None and chat.id == peer:
                        username = getattr(chat, "username", None)
                        return True
            return False

        try:
            await self._call_telegram_api("messages.GetDialogs", _scan_dialogs)
        except Exception as e:  # noqa: BLE001
            self.log(f"刷新会话列表失败: {e}", level="WARNING")

        # 有公开 username 时优先用它重试：ResolveUsername 不依赖本地
        # access_hash，比「扫到了对话但 hash 仍不可用」更可靠。
        if username:
            alias = f"@{username}"
            try:
                await self._call_telegram_api(
                    "contacts.ResolveUsername",
                    lambda alias=alias: self.app.get_chat(alias, force_full=False),
                )
            except Exception as e:  # noqa: BLE001
                self.log(f"改用 {alias!r} 解析会话失败: {e}", level="WARNING")
            else:
                return alias

        # 没有 username（或解析失败）时，确认数字 id 是否已能解析。
        try:
            await self._call_telegram_api(
                "resolve_peer", lambda: self.app.resolve_peer(peer)
            )
        except Exception as e:  # noqa: BLE001
            self.log(f"会话 {peer!r} 仍未登记到 session: {e}", level="WARNING")
            return None
        return peer

    def ask_for_config(self):
        raise NotImplementedError

    def write_config(self, config: BaseJSONConfig):
        write_json_atomic(self.config_file, config.to_jsonable())

    def reconfig(self):
        config = self.ask_for_config()
        self.write_config(config)
        return config

    def load_config(self, cfg_cls: Type[ConfigT] = None) -> ConfigT:
        cfg_cls = cfg_cls or self.cfg_cls
        if not self.config_file.exists():
            config = self.reconfig()
        else:
            with open(self.config_file, "r", encoding="utf-8") as fp:
                config, from_old, err = cfg_cls.load_checked(json.load(fp))
                if config is None:
                    raise ValueError(
                        f"无法解析配置: {self.config_file}（{err or '未知原因'}）"
                    )
                if from_old:
                    self.write_config(config)
        self.config = config
        return config

    def list_(self):
        for d in os.listdir(self.tasks_dir):
            if self.tasks_dir.joinpath(d).is_dir():
                print(d)

    async def list_folders(self):
        self.log("开始获取对话 Folder...")
        async with self.app:
            folders = await self._call_telegram_api(
                "messages.GetDialogFilters", self.app.get_folders
            )

        if not folders:
            print("未找到普通 Folder。")
            return folders

        for folder in folders:
            dynamic_rules = _folder_dynamic_rules(folder)
            if dynamic_rules:
                support = f"不支持动态规则: {'、'.join(dynamic_rules)}"
                chat_count = "-"
            else:
                support = "支持"
                chat_count = str(len(_explicit_folder_chats(folder)))
            print(
                f"id: {folder.id}, name: {folder.name}, "
                f"chats: {chat_count}, mode: {support}"
            )
        return folders

    def set_me(self, user: User):
        self.user = user
        write_text_atomic(self.get_user_dir(user).joinpath("me.json"), str(user))

    async def _ensure_session_usable(self) -> None:
        """非交互式检查当前账号 session 是否可用。

        session 存在且已授权时直接复用（不会触发登录）；缺失或失效时抛出
        ``errors.Unauthorized``，避免运行/脚本路径落入 pyrogram 的交互式
        登录提示（stdin 非终端时会挂起）。
        """
        app = self.app
        if app.is_connected:
            return
        try:
            authorized = await app.connect()
            if not authorized:
                raise errors.Unauthorized(
                    "账号未登录或 session 文件缺失/失效,请先登录"
                    "(CLI: tg-signer login / WebUI: 账号管理)"
                )
        finally:
            if app.is_connected:
                await app.disconnect()

    async def login(
        self,
        num_of_dialogs: Optional[int] = 50,
        print_chat=True,
        folder: Optional[str] = None,
        *,
        interactive: bool = False,
    ):
        self.log("开始登录...")
        app = self.app
        key = app.key
        lock = _LOGIN_ASYNC_LOCKS.get(key)
        if lock is None:
            lock = asyncio.Lock()
            _LOGIN_ASYNC_LOCKS[key] = lock

        async with lock:
            me = _LOGIN_USERS.get(key)
            if me is None:
                if not interactive:
                    # 运行/其他命令路径先确认 session 有效;缺失或失效直接报错,
                    # 避免触发 pyrogram 交互式登录提示。
                    await self._ensure_session_usable()
                async with app:
                    me = await self._call_telegram_api("users.GetFullUser", app.get_me)

                    async def load_latest_chats():
                        selected_folder = None
                        if folder is None:
                            chats = []
                            async for dialog in app.get_dialogs(limit=num_of_dialogs):
                                chats.append(dialog.chat)
                        else:
                            folders = await app.get_folders()
                            selected_folder = _select_chat_folder(folders, folder)
                            chats = _explicit_folder_chats(selected_folder)
                            # None = 未显式指定上限（加载全部）；0 同样表示不限制。
                            if num_of_dialogs is not None and num_of_dialogs != 0:
                                chats = chats[: max(0, num_of_dialogs)]

                        latest_chats = [chat_to_dict(chat) for chat in chats]
                        return chats, latest_chats, selected_folder

                    (
                        chats,
                        latest_chats,
                        selected_folder,
                    ) = await self._call_telegram_api(
                        "messages.GetDialogFilters"
                        if folder is not None
                        else "messages.GetDialogs",
                        load_latest_chats,
                    )

                    if print_chat:
                        if selected_folder is not None:
                            print(
                                f"Folder: id: {selected_folder.id}, "
                                f"name: {selected_folder.name}"
                            )
                        for chat in chats:
                            print(readable_chat(chat))
                            if chat_has_forum_topics(chat):
                                try:
                                    topics = await asyncio.wait_for(
                                        self.get_forum_topics(chat.id, limit=20),
                                        timeout=5,
                                    )
                                    for topic in topics:
                                        print(f"  {readable_topic(topic)}")
                                except (asyncio.TimeoutError, errors.RPCError):
                                    # Keep login robust: many chats don't support
                                    # forum topics or the current account may not
                                    # have permissions to read them.
                                    pass

                    write_latest_chats(
                        self.get_user_dir(me).joinpath("latest_chats.json"),
                        latest_chats,
                    )
                    await self._call_telegram_api(
                        "auth.ExportAuthorization", self.app.save_session_string
                    )
                _LOGIN_USERS[key] = me
            else:
                self.log("检测到同账号已完成登录初始化，复用已有会话信息")
            self.set_me(me)

    async def logout(self):
        self.log("开始登出...")
        is_authorized = await self.app.connect()
        if not is_authorized:
            await self.app.storage.delete()
            # session_string 是本项目自己的登录态文件，storage.delete() 只删
            # pyrogram 的 SQLite session。不删它的话，WebUI 的
            # _session_file_usable() 仍会认为该账号已登录，而 session 实际已失效
            # —— 清理范围必须和 webui.account.logout_account 一致。
            if self.app.session_string_file.is_file():
                os.remove(self.app.session_string_file)
            _LOGIN_USERS.pop(self.app.key, None)
            self.user = None
            return None
        await self.app.initialize()
        result = await self.app.log_out()
        _LOGIN_USERS.pop(self.app.key, None)
        self.user = None
        return result

    async def send_message(
        self,
        chat_id: Union[int, str],
        text: str,
        delete_after: int = None,
        message_thread_id: Optional[int] = None,
        reply_to_message_id: Optional[int] = None,
    ):
        """
        发送文本消息
        :param chat_id:
        :param text:
        :param delete_after: 秒, 发送消息后进行删除，``None`` 表示不删除, ``0`` 表示立即删除.
        :param message_thread_id: 群组内话题ID
        :return:
        """
        send_kwargs = {}
        if message_thread_id is not None:
            send_kwargs["message_thread_id"] = message_thread_id
        if reply_to_message_id is not None:
            send_kwargs["reply_to_message_id"] = reply_to_message_id
        message = await self._call_telegram_api(
            "messages.SendMessage",
            lambda: self.app.send_message(chat_id, text, **send_kwargs),
            peer=chat_id,
            call_with_peer=lambda target: self.app.send_message(
                target, text, **send_kwargs
            ),
        )
        await _delete_message_later(
            self, message, delete_after, f"Message「{text}」 to {chat_id}"
        )
        return message

    async def send_dice(
        self,
        chat_id: Union[int, str],
        emoji: str = "🎲",
        delete_after: int = None,
        message_thread_id: Optional[int] = None,
    ):
        """
        发送DICE类型消息
        :param chat_id:
        :param emoji: Should be one of "🎲", "🎯", "🏀", "⚽", "🎳", or "🎰".
        :param delete_after:
        :return:
        """
        emoji = emoji.strip()
        if emoji not in DICE_EMOJIS:
            self.log(
                f"Warning, emoji should be one of {', '.join(DICE_EMOJIS)}",
                level="WARNING",
            )
        send_kwargs = {}
        if message_thread_id is not None:
            send_kwargs["message_thread_id"] = message_thread_id
        message = await self._call_telegram_api(
            "messages.SendMedia",
            lambda: self.app.send_dice(chat_id, emoji, **send_kwargs),
            peer=chat_id,
            call_with_peer=lambda target: self.app.send_dice(
                target, emoji, **send_kwargs
            ),
        )
        if message is not None:
            await _delete_message_later(
                self, message, delete_after, f"Dice「{emoji}」 to {chat_id}"
            )
        return message

    async def search_members(
        self, chat_id: Union[int, str], query: str, admin=False, limit=10
    ):
        filter_ = ChatMembersFilter.SEARCH
        if admin:
            filter_ = ChatMembersFilter.ADMINISTRATORS
            query = ""

        async def collect_members(target=chat_id):
            return [
                member
                async for member in self.app.get_chat_members(
                    target, query, limit=limit, filter=filter_
                )
            ]

        members = await self._call_telegram_api(
            "messages.GetChatParticipants",
            collect_members,
            peer=chat_id,
            call_with_peer=collect_members,
        )
        for member in members:
            yield member

    async def list_members(
        self, chat_id: Union[int, str], query: str = "", admin=False, limit=10
    ):
        async with self.app:
            async for member in self.search_members(chat_id, query, admin, limit):
                print(
                    User(
                        id=member.user.id,
                        username=member.user.username,
                        first_name=member.user.first_name,
                        last_name=member.user.last_name,
                        is_bot=member.user.is_bot,
                    )
                )

    async def get_forum_topics(self, chat_id: Union[int, str], limit: int = 20):
        async def _collect_topics(target=chat_id):
            # 列表必须建在闭包**内部**：get_forum_topics 是异步生成器，可能在
            # 迭代到一半时抛 FloodWait，而 _call_telegram_api 会重新调用这个
            # 闭包。若列表建在闭包外，上一次已经 append 进去的 topic 不会被清掉，
            # 重试的结果就是「1,2,3,1,2,3」——list-topics 与登录时的 topic 预览
            # 都会重复打印（每多一次重试就多一份）。
            topics = []
            async for topic in self.app.get_forum_topics(target, limit=limit):
                topics.append(topic)
            return topics

        return await self._call_telegram_api(
            "channels.GetForumTopics",
            _collect_topics,
            peer=chat_id,
            call_with_peer=_collect_topics,
        )

    async def _ensure_logged_in(self) -> None:
        if self.user is None:
            await self.login(print_chat=False)

    async def list_topics(self, chat_id: Union[int, str], limit: int = 20):
        await self._ensure_logged_in()
        async with self.app:
            try:
                topics = await self.get_forum_topics(chat_id, limit=limit)
            except errors.RPCError as e:
                print(f"获取话题失败: {e}")
                return []
            if not topics:
                print("未获取到话题，可能该聊天未开启话题或无权限。")
                return []
            for topic in topics:
                print(readable_topic(topic))
            return topics

    def export(self):
        if not self.config_file.exists():
            raise FileNotFoundError(f"配置不存在: {self.config_file}")
        with open(self.config_file, "r", encoding="utf-8") as fp:
            data = fp.read()
        return data

    def import_(self, config_str: str):
        write_text_atomic(self.config_file, config_str)

    def ensure_ai_cfg(self):
        cfg_manager = OpenAIConfigManager(self.workdir)
        # load_file_config() 对损坏文件直接抛底层错误（截断是 JSONDecodeError，
        # 内容是 {} 是 pydantic ValidationError）。WebUI 的 _safe_llm_config
        # 已经按「损坏即未配置」兜底，CLI 这条路径以前没有，于是一个坏掉的
        # .openai_config.json 会让整个签到/自动化任务崩在裸 traceback 上。
        try:
            cfg = cfg_manager.load_config()
        except (ValueError, OSError) as exc:
            raise ValueError(
                f"大模型配置 {cfg_manager.get_config_file()} 无法读取（{exc}），"
                f"请修复该文件或执行 `tg-signer llm-config` 重新配置"
            ) from exc
        if not cfg:
            cfg = cfg_manager.ask_for_config()
        return cfg

    def get_ai_tools(self):
        """返回本 worker 复用的 :class:`AITools`。

        原先每次调用都新建 AITools(内含一个 httpx 连接池),而
        ``_reply_by_calculation_problem`` / ``_choose_option_by_image`` 是**每条
        消息**调用一次 —— 等于每条消息泄漏一个连接池且从不 ``close()``。
        """
        if self._ai_tools is None:
            self._ai_tools = AITools(self.ensure_ai_cfg())
        return self._ai_tools


@dataclass
class UserSignerWorkerContext:
    sign_chats: defaultdict[RouteKey, list[SignChatV3]] = field(
        default_factory=lambda: defaultdict(list)
    )
    resolved_route_keys: dict[RouteKey, RouteKey] = field(default_factory=dict)
    chat_messages: defaultdict[RouteKey, dict[int, Optional[Message]]] = field(
        default_factory=lambda: defaultdict(dict)
    )
    waiting_message: Optional[Message] = None


class UserSigner(BaseUserWorker[SignConfigV3]):
    _workdir = ".signer"
    _tasks_dir = "signs"
    cfg_cls = SignConfigV3
    context: UserSignerWorkerContext

    def ensure_ctx(self) -> UserSignerWorkerContext:
        return UserSignerWorkerContext()

    @property
    def sign_record_store(self) -> SignRecordStore:
        return SignRecordStore(self.workdir)

    @staticmethod
    def get_route_key(
        chat_id: ChatId, message_thread_id: Optional[int] = None
    ) -> RouteKey:
        return chat_id, message_thread_id

    async def resolve_chat_route_key(self, chat: SignChatV3) -> RouteKey:
        route_key = self.get_route_key(chat.chat_id, chat.message_thread_id)
        resolved_route_key = self.context.resolved_route_keys.get(route_key)
        if resolved_route_key is not None:
            return resolved_route_key
        if isinstance(chat.chat_id, int):
            resolved_route_key = route_key
        else:
            resolved_chat = await self._call_telegram_api(
                "contacts.ResolveUsername",
                lambda: self.app.get_chat(chat.chat_id),
                peer=chat.chat_id,
                call_with_peer=lambda target: self.app.get_chat(target),
            )
            resolved_route_key = self.get_route_key(
                resolved_chat.id, chat.message_thread_id
            )
        self.context.resolved_route_keys[route_key] = resolved_route_key
        return resolved_route_key

    def get_runtime_route_key(self, chat: SignChatV3) -> RouteKey:
        route_key = self.get_route_key(chat.chat_id, chat.message_thread_id)
        return self.context.resolved_route_keys.get(route_key, route_key)

    @property
    def sign_record_file(self):
        return self._ensure_dir(self.task_dir / str(self.user.id)) / "sign_record.json"

    @property
    def legacy_sign_record_file(self):
        return self.task_dir / "sign_record.json"

    def _ask_actions(self, input_: UserInput) -> List[ActionT]:
        print(f"{input_.index_str}开始配置<动作>，请按照实际签到顺序配置。")
        available_actions = list(SupportAction)
        actions = []
        while True:
            try:
                local_input_ = UserInput()
                print(f"第{len(actions) + 1}个动作: ")
                for action in available_actions:
                    print(f"  {action.value}: {action.desc}")
                print()
                action_str = local_input_("输入对应的数字选择动作: ").strip()
                action = SupportAction(int(action_str))
                if len(actions) == 0 and action not in [
                    SupportAction.SEND_TEXT,
                    SupportAction.SEND_DICE,
                ]:
                    raise ValueError(
                        f"第一个动作必须为「{SupportAction.SEND_TEXT.desc}」或「{SupportAction.SEND_DICE.desc}」"
                    )
                if action == SupportAction.SEND_TEXT:
                    text = local_input_("输入要发送的文本: ")
                    actions.append(SendTextAction(text=text))
                elif action == SupportAction.SEND_DICE:
                    dice = local_input_("输入要发送的骰子（如 🎲, 🎯）: ")
                    actions.append(SendDiceAction(dice=dice))
                elif action == SupportAction.CLICK_KEYBOARD_BY_TEXT:
                    text_of_btn_to_click = local_input_("键盘中需要点击的按钮文本: ")
                    actions.append(ClickKeyboardByTextAction(text=text_of_btn_to_click))
                elif action == SupportAction.CHOOSE_OPTION_BY_IMAGE:
                    print("图片识别将使用大模型回答，请确保大模型支持图片识别。")
                    actions.append(ChooseOptionByImageAction())
                elif action == SupportAction.REPLY_BY_CALCULATION_PROBLEM:
                    print("计算题将使用大模型回答。")
                    actions.append(ReplyByCalculationProblemAction())
                else:
                    raise ValueError(f"不支持的动作: {action}")
                if local_input_("是否继续添加动作？(y/N)：").strip().lower() != "y":
                    break
            except (ValueError, ValidationError) as e:
                print("错误: ")
                print(e)
        input_.incr()
        return actions

    def ask_one(self) -> SignChatV3:
        input_ = UserInput(numbering_lang="chinese_simple")
        chat_id = parse_chat_id_or_username(
            input_("Chat ID（登录时最近对话输出中的ID或@username）: ")
        )
        name = input_("Chat名称（可选）: ")
        use_message_thread = (
            input_("是否发送到话题（message_thread_id）？(y/N)：").strip().lower()
            == "y"
        )
        message_thread_id = None
        if use_message_thread:
            message_thread_id = int(input_("message_thread_id: "))
        actions = self._ask_actions(input_)
        delete_after = (
            input_(
                "等待N秒后删除消息（发送消息后等待进行删除, '0'表示立即删除, 不需要删除直接回车）, N: "
            )
            or None
        )
        if delete_after:
            delete_after = int(delete_after)
        cfgs = {
            "chat_id": chat_id,
            "message_thread_id": message_thread_id,
            "name": name,
            "delete_after": delete_after,
            "actions": actions,
        }
        return SignChatV3.model_validate(cfgs)

    def ask_for_config(self) -> "SignConfigV3":
        chats = []
        i = 1
        print(f"开始配置任务<{self.task_name}>\n")
        while True:
            print(f"第{i}个任务: ")
            try:
                chat = self.ask_one()
                print(chat)
                print(f"第{i}个任务配置成功\n")
                chats.append(chat)
            except Exception as e:
                print(e)
                print("配置失败")
                i -= 1
            continue_ = input("继续配置任务？(y/N)：")
            if continue_.strip().lower() != "y":
                break
            i += 1
        sign_at_prompt = "签到时间（time或crontab表达式，如'06:00:00'或'0 6 * * *'）: "
        sign_at_str = input(sign_at_prompt) or "06:00:00"
        while not (sign_at := self._validate_sign_at(sign_at_str)):
            print("请输入正确的时间格式")
            sign_at_str = input(sign_at_prompt) or "06:00:00"

        random_seconds = _ask_non_negative_int("签到时间误差随机秒数（默认为0）: ")
        config = SignConfigV3.model_validate(
            {
                "chats": chats,
                "sign_at": sign_at,
                "random_seconds": random_seconds,
            }
        )
        if config.requires_ai:
            print(OPENAI_USE_PROMPT)
        return config

    def _validate_sign_at(
        self,
        sign_at_str: str,
    ) -> Optional[str]:
        try:
            return normalize_sign_at(sign_at_str)
        except ValueError:
            self.log(f"时间格式错误: {sign_at_str}", level="error")
            return None

    def load_sign_record(self):
        user_id = str(self.user.id)
        store = self.sign_record_store
        if not store.has_records(self.task_name, user_id):
            # Import legacy JSON lazily so existing workdirs keep working
            # without requiring an explicit migration step first.
            imported_paths = []
            if store.import_json_file(
                self.task_name,
                user_id,
                self.sign_record_file,
                account=self._account,
            ):
                imported_paths.append(self.sign_record_file)
            if store.import_json_file(
                self.task_name,
                user_id,
                self.legacy_sign_record_file,
                account=self._account,
            ):
                imported_paths.append(self.legacy_sign_record_file)
            if imported_paths:
                joined_paths = ", ".join(str(path) for path in imported_paths)
                self.log(
                    f"检测到旧版签到记录文件，已自动导入 SQLite: {joined_paths}。建议执行 `tg-signer migrate-sign-records` 统一迁移历史记录。",
                    level="WARNING",
                )
        return store.load_records(self.task_name, user_id)

    def persist_sign_record(
        self, sign_record: dict[str, str], sign_date: str, signed_at: str
    ) -> None:
        sign_record[sign_date] = signed_at
        try:
            self.sign_record_store.upsert_record(
                self.task_name,
                str(self.user.id),
                sign_date,
                signed_at,
                account=self._account,
            )
        except sqlite3.Error as exc:
            # 签到记录只是一份审计留痕,写不进去也不应该让整个签到任务停摆
            # (sqlite3.Error 不是 OSError,原先会一路逃逸出 normal_run)。
            self.log(f"签到记录写入失败(已忽略): {exc}", level="WARNING")
            logger.warning(exc, exc_info=True)

    async def sign_a_chat(
        self,
        chat: SignChatV3,
    ) -> bool:
        """执行该 chat 的动作链，返回它是否真的签到成功。

        任一动作没有真正完成（机器人未回复、按钮点击被拒、超时）就返回
        ``False``：继续执行后面的动作没有意义，而且会把「没签到」记成签到成功。
        """
        self.log(f"开始执行: \n{chat}")
        for action in chat.actions:
            self.log(f"等待处理动作: {action}")
            if not await self.wait_for(chat, action):
                # 超时或点击被拒 = 这一步没有完成。失败原因已由 wait_for
                # 记进日志，这里中止后续动作并让整个 chat 判为失败 ——
                # 动作链是「必须依次完成」的。
                self.log(
                    f"动作未完成，中止该 chat 的后续动作: {action}", level="WARNING"
                )
                self.context.waiting_message = None
                return False
            self.log(f"处理完成: {action}")
            self.context.waiting_message = None
            await asyncio.sleep(chat.action_interval)
        return True

    async def run(
        self,
        num_of_dialogs: Optional[int] = 50,
        only_once: bool = False,
        force_rerun: bool = False,
        folder: Optional[str] = None,
    ):
        async def _run_normal():
            # session_string/in_memory 模式下 client 生命周期由本次运行包住;
            # normal_run 自己那轮 `async with self.app` 只是引用计数 +1/-1。
            return await self.normal_run(
                num_of_dialogs,
                only_once=only_once,
                force_rerun=force_rerun,
                folder=folder,
            )

        if self.app.in_memory or self.app.session_string:
            async with self.app:
                return await _run_normal()
        return await _run_normal()

    def _ensure_message_handlers(self) -> None:
        """确保消息回调已挂在当前 client 上（幂等）。

        pyrogram 的 ``Client.__aexit__`` 在引用计数归零时调用 ``stop()``，而
        ``stop()`` 默认 ``clear_handlers=True`` → ``terminate()`` →
        ``dispatcher.stop()`` → ``dispatcher.groups.clear()``。``normal_run``
        每轮都重新 ``async with self.app``，因此第一轮结束后所有回调都被清空，
        且原来的 ``add_handler`` 写在循环之外、再也不会执行 —— 第二轮起
        ``on_message`` 不再被调用，``context.chat_messages`` 永远是空的，
        点击按钮 / 回复算术题 / 图片选择全部只能等到 ``wait_for`` 超时。

        这里按需补注册：``add_handler`` 是无条件 append，重复调用会产生重复
        回调，所以先检查目标 handler 是否已在 ``dispatcher.groups`` 里。
        """
        handlers = getattr(self, "_message_handlers", None)
        if not handlers:
            return
        dispatcher = getattr(self.app, "dispatcher", None)
        groups = getattr(dispatcher, "groups", None)
        registered = groups.get(0, []) if isinstance(groups, dict) else []
        for handler in handlers:
            if handler not in registered:
                self.app.add_handler(handler)

    async def normal_run(
        self,
        num_of_dialogs: Optional[int] = 50,
        only_once: bool = False,
        force_rerun: bool = False,
        folder: Optional[str] = None,
    ) -> bool:
        if self.user is None:
            await self.login(num_of_dialogs, print_chat=True, folder=folder)

        config = self.load_config(self.cfg_cls)
        if config.requires_ai:
            self.ensure_ai_cfg()

        sign_record = self.load_sign_record()
        chat_ids = [c.chat_id for c in config.chats]
        # sign_at 在 config 层已校验,这里再归一化一次以拿到规范化的表达式。
        # 拿不到(None)时直接退出:否则会把 None 交给 croniter,抛出一个不在
        # 捕获集合内的 TypeError,表现成难懂的崩溃而不是一句配置错误。
        sign_at = self._validate_sign_at(config.sign_at)
        if sign_at is None:
            raise ValueError(
                f"sign_at 配置非法,无法计算下次运行时间: {config.sign_at!r}"
            )

        async def sign_once(now: datetime) -> bool:
            """执行一轮签到,返回本轮是否应视为「今日已完成」。

            now 必须由参数传入而不是闭包捕获:闭包里读到的是外层 while 循环
            每轮重新绑定的同名变量,一旦改成并发调用就会拿到别的时间点。

            部分成功的处理:``signed_route_keys`` 记住本进程内**已经签到成功**的
            chat,重试时跳过它们,只重试失败的;只有全部 chat 都成功了才写入今日
            签到记录。旧实现是 ``if succeeded`` —— 3 个群里成功 1 个就把整天
            标记为已完成,另外 2 个当天再也不会重试。
            """
            sign_date = str(now.date())
            if not config.chats:
                # 配置层已经拒绝空 chats（SignConfigV3._check_has_chats），这里是
                # 兜底：绝不能把「没有 chat 可签」记成「今日已签到」。
                # 原来这一支是 `succeeded or not config.chats`，空列表会让它直接
                # 写记录并返回 True —— 记录页显示今日已签到、run-once 退出 0、
                # 当天不再重试，而实际上一条消息都没发。
                self.log(
                    "配置未包含任何 chat，本轮不签到也不写入今日签到记录",
                    level="ERROR",
                )
                return False

            # 只保留当天的进度,避免长跑进程无限增长（跨天后重新计数）。
            if set(signed_route_keys) != {sign_date}:
                signed_route_keys.clear()
                partial_rounds.clear()
                signed_route_keys[sign_date] = set()
            done: set = signed_route_keys.setdefault(sign_date, set())

            # 必须先把本轮**所有** chat 的路由登记进 sign_chats,再开始逐个处理。
            # 原来边处理边登记时,sign_chats 里只会有「正在处理的那个 chat」:
            # 在 A 群等待键盘的 30s 里,B 群机器人推来的消息会因为 sign_chats
            # 还没有 B 而被 _on_message 判成「意料之外的聊天」直接丢弃(而且
            # on_message 只在 filters.chat(chat_ids) 放行后才会走到这里,不会
            # 有第二次机会)。等真正轮到 B 时那条消息早就没了,B 必然等满
            # timeout 签到失败,而日志里只留一行「忽略意料之外的聊天」。
            resolved: List[Tuple[SignChatV3, RouteKey]] = []
            failed: List[SignChatV3] = []
            for chat in config.chats:
                try:
                    resolved.append((chat, await self.resolve_chat_route_key(chat)))
                except Exception as _e:  # noqa: BLE001
                    # 解析失败按「这个 chat 本轮签到失败」处理,不拖累其余 chat。
                    self.log(
                        f"解析 chat 路由失败: {_e} \nchat: \n{chat}", level="WARNING"
                    )
                    logger.warning(_e, exc_info=True)
                    failed.append(chat)
            for _chat, route_key in resolved:
                self.context.sign_chats[route_key].append(_chat)

            succeeded = 0
            for chat, route_key in resolved:
                if route_key in done:
                    # 本进程内这个 chat 今天已经签到成功了,重试时不再重复签
                    # （部分成功场景下避免每隔 60s 就往已签到的群里再发一次）。
                    self.log(f"该 chat 今日已签到成功，跳过: {chat}", level="DEBUG")
                    succeeded += 1
                    continue
                try:
                    if not await self.sign_a_chat(chat):
                        # 动作链没走完（机器人未回复 / 点击被拒 / 超时）。
                        # 以前这里只要不抛异常就算成功，于是「按钮从没被点到」
                        # 也会写入今日签到记录、run-once 退出 0，当天不再重试。
                        self.log(f"签到未完成: \nchat: \n{chat}", level="WARNING")
                        failed.append(chat)
                        continue
                except Exception as _e:  # noqa: BLE001
                    # 单个 chat 的失败(含大模型返回异常、动作链抛错)只跳过这个
                    # chat;不能让它逃逸出 normal_run 把整个签到任务打死。
                    self.log(f"签到失败: {_e} \nchat: \n{chat}", level="WARNING")
                    logger.warning(_e, exc_info=True)
                    failed.append(chat)
                    continue

                succeeded += 1
                done.add(route_key)
                self.context.chat_messages[route_key].clear()
                await asyncio.sleep(config.sign_interval)

            # 只要还有 chat 没签到成功，就**不**写今日签到记录：记录一落库
            # need_sign 当天就不会再进这里，失败的 chat 也就永远没有第二次机会
            # （旧实现是 `if succeeded`，3 个群成功 1 个就标记整天完成）。
            if not failed:
                self.persist_sign_record(sign_record, sign_date, now.isoformat())
                return True

            rounds = partial_rounds.get(sign_date, 0) + 1
            partial_rounds[sign_date] = rounds
            names = ", ".join(str(getattr(c, "chat_id", c)) for c in failed)
            if not succeeded:
                self.log(
                    f"本轮所有 chat 均签到失败，不写入今日签到记录（{len(failed)} 个）",
                    level="WARNING",
                )
                if rounds > _MAX_ALL_FAILED_RETRIES:
                    self.log(
                        f"所有 chat 连续失败 {rounds} 轮，已重试 "
                        f"{_MAX_ALL_FAILED_RETRIES} 次，停止今天的自动重试；"
                        f"失败 chat: {names}",
                        level="ERROR",
                    )
                return False
            if rounds <= _MAX_PARTIAL_RETRIES:
                self.log(
                    f"部分 chat 未签到成功（第 {rounds}/{_MAX_PARTIAL_RETRIES} 轮重试）: "
                    f"{names}；本轮不写入今日签到记录，稍后只重试这些",
                    level="WARNING",
                )
                return False
            # 重试用尽：仍然写入记录，否则 run 会每 60 秒空转到明天，而每次重试
            # 都会朝这些群重发签到消息。写之前必须把没成功的 chat 明确说出来。
            self.log(
                f"部分 chat 连续 {_MAX_PARTIAL_RETRIES} 轮未签到成功: {names}；"
                "已写入今日签到记录以避免无限重试（这些 chat 需要手工检查）",
                level="ERROR",
            )
            self.persist_sign_record(sign_record, sign_date, now.isoformat())
            return True

        def today_first_scheduled_time() -> Optional[datetime]:
            """今天第一个计划签到时刻;今天没有计划时刻时返回 None。

            锚点取「当天 00:00 的前一秒」:croniter 的 ``next()`` 严格晚于锚点,
            直接锚在 00:00 上会让 ``0 0 * * *`` 这种零点命中被算成明天,于是每天
            都判定「今日无计划时刻」而永不签到。
            """
            day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
            anchor = day_start - timedelta(seconds=1)
            try:
                first_run: datetime = croniter(sign_at, anchor).next(datetime)
            except (CroniterError, ValueError) as exc:  # 配置层已校验,这里只兜底
                self.log(f"无法计算今日计划签到时刻: {exc}", level="WARNING")
                return None
            return first_run if first_run.date() == now.date() else None

        def need_sign(last_date_str):
            if force_rerun:
                return True
            if last_date_str not in sign_record:
                # 今天还没有记录时不能无条件立刻签:进程若在计划时刻之前启动,
                # 立刻签一次、到点又会再签一次(同一天两次)。只有「今天有
                # 计划时刻、且已经到点」才在本次循环执行(当天补签)。
                today_scheduled = today_first_scheduled_time()
                if today_scheduled is None:
                    # 例如 `0 6 * * 1` 这种非每日 cron:今天不是命中日就不签,
                    # 否则会退化成「每天都签一次」。
                    self.log("今日无计划签到时刻，本次循环不签到")
                    return False
                if today_scheduled <= now:
                    return True
                self.log(f"今日计划签到时刻 {today_scheduled} 未到，等到点后再签")
                return False
            raw_last_sign_at = sign_record[last_date_str]
            try:
                _last_sign_at = datetime.fromisoformat(raw_last_sign_at)
            except (TypeError, ValueError):
                # 记录被手工改坏或格式变更时按「今日已签到」处理:与其因为解析
                # 异常打死整个 run,不如少发一次;确需强制可用 `run-once`
                # (它走 force_rerun 分支)。
                self.log(
                    f"签到记录时间无法解析，按今日已签到处理: {raw_last_sign_at!r}",
                    level="WARNING",
                )
                return False
            if _last_sign_at.tzinfo is None:
                # 兼容历史上写入的 naive 时间戳:否则下面的比较会抛
                # TypeError(naive vs aware)并中断整个 run。
                _last_sign_at = _last_sign_at.replace(tzinfo=now.tzinfo)
            self.log(f"上次执行时间: {_last_sign_at}")
            _cron_it = croniter(sign_at, _last_sign_at)
            _next_run: datetime = _cron_it.next(datetime)
            if _next_run > now:
                self.log("当前未到下次执行时间，无需执行")
                return False
            return True

        # 回调对象只构造一次（filters.chat 的匹配集合要复用），注册则在每轮
        # 进入 client 之后按需补做 —— 见 _ensure_message_handlers。
        self._message_handlers = [
            MessageHandler(self.on_message, filters.chat(chat_ids)),
            EditedMessageHandler(self.on_edited_message, filters.chat(chat_ids)),
        ]
        # 签到进度按天记录：{日期: 本进程内已签到成功的 chat 路由}，
        # 以及 {日期: 部分失败的重试轮数}。见 sign_once。
        signed_route_keys: Dict[str, set] = {}
        partial_rounds: Dict[str, int] = {}

        while True:
            try:
                async with self.app:
                    # Client.__aexit__ 在引用归零时会 stop()，而 pyrogram 的
                    # stop() 默认 clear_handlers=True → dispatcher.groups.clear()。
                    # 每轮都重新 async with，所以第一轮结束后回调就被清空且再也
                    # 不会注册回来：第二轮起机器人回复没有任何 handler 接手，
                    # 所有点击/回复动作只能干等到 wait_for 超时，签到静默失败。
                    self._ensure_message_handlers()
                    now = get_now()
                    self.log(f"当前时间: {now}")
                    now_date_str = str(now.date())
                    self.context = self.ensure_ctx()
                    if need_sign(now_date_str):
                        if not await sign_once(now):
                            if only_once:
                                # run-once 必须把「全部 chat 均失败」如实返回给调用方:
                                # 原来这里只 break 出去、既不写记录也不抛异常,CLI
                                # 于是退出码 0 —— cron/监控会认为今天签到成功,而当天
                                # 不会再重试、记录里也查不到,失败被彻底吞掉。
                                return False
                            if (
                                partial_rounds.get(now_date_str, 0)
                                <= _MAX_ALL_FAILED_RETRIES
                            ):
                                # 全部失败:退避后重试本轮,而不是等到明天的计划时刻。
                                self.log(
                                    f"{_ALL_FAILED_RETRY_SECONDS}s 后重试本轮签到",
                                    level="WARNING",
                                )
                                await asyncio.sleep(_ALL_FAILED_RETRY_SECONDS)
                                continue

            except (OSError, errors.Unauthorized) as e:
                logger.exception(e)
                await asyncio.sleep(30)
                continue

            if only_once:
                break
            try:
                cron_it = croniter(sign_at, now)
                next_run: datetime = cron_it.next(datetime) + timedelta(
                    seconds=random.randint(0, int(config.random_seconds))
                )
            except CroniterError as e:
                # 配置层已校验,这里兜底防止手改的坏 cron 崩掉常驻任务。
                logger.exception(e)
                await asyncio.sleep(_ALL_FAILED_RETRY_SECONDS)
                continue
            self.log(f"下次运行时间: {next_run}")
            await asyncio.sleep((next_run - now).total_seconds())

        return True

    async def run_once(self, num_of_dialogs, folder: Optional[str] = None):
        return await self.run(
            num_of_dialogs,
            only_once=True,
            force_rerun=True,
            folder=folder,
        )

    async def send_text(
        self,
        chat_id: Union[int, str],
        text: str,
        delete_after: int = None,
        message_thread_id: Optional[int] = None,
    ):
        await self._run_cli_action(
            lambda: self.send_message(
                chat_id, text, delete_after, message_thread_id=message_thread_id
            )
        )

    async def send_dice_cli(
        self,
        chat_id: Union[str, int],
        emoji: str = "🎲",
        delete_after: int = None,
        message_thread_id: Optional[int] = None,
    ):
        await self._run_cli_action(
            lambda: self.send_dice(
                chat_id, emoji, delete_after, message_thread_id=message_thread_id
            )
        )

    async def _run_cli_action(self, action):
        await self._ensure_logged_in()
        async with self.app:
            await action()

    async def _on_message(self, client: Client, message: Message):
        message_thread_id = getattr(message, "message_thread_id", None)
        route_key = self.get_route_key(message.chat.id, message_thread_id)
        chats = self.context.sign_chats.get(route_key)
        if not chats and message_thread_id is not None:
            route_key = self.get_route_key(message.chat.id, None)
            chats = self.context.sign_chats.get(route_key)
        if not chats:
            self.log("忽略意料之外的聊天", level="WARNING")
            return
        self.context.chat_messages[route_key][message.id] = message

    async def on_message(self, client: Client, message: Message):
        self.log(
            f"收到来自「{_message_sender_label(message)}」的消息: {readable_message(message)}"
        )
        await self._on_message(client, message)

    async def on_edited_message(self, client, message: Message):
        self.log(
            f"收到来自「{_message_sender_label(message)}」对消息的更新，消息: {readable_message(message)}"
        )
        # 避免更新正在处理的消息，等待处理完成
        while (
            self.context.waiting_message
            and self.context.waiting_message.id == message.id
        ):
            await asyncio.sleep(0.3)
        await self._on_message(client, message)

    async def _click_keyboard_by_text(
        self, action: ClickKeyboardByTextAction, message: Message
    ):
        if reply_markup := message.reply_markup:
            if isinstance(reply_markup, InlineKeyboardMarkup):
                flat_buttons = (b for row in reply_markup.inline_keyboard for b in row)
                for btn in flat_buttons:
                    if action.text in btn.text:
                        self.log(f"点击按钮: {btn.text}")
                        return await self.request_callback_answer(
                            self.app,
                            message.chat.id,
                            message.id,
                            btn.callback_data,
                        )
        return False

    async def _reply_by_calculation_problem(self, message):
        text = message_text(message)
        if text:
            self.log("检测到文本回复，尝试调用大模型进行计算题回答")
            self.log(f"问题: \n{text}")
            option_to_btn = {}
            buttons = _get_inline_keyboard_buttons(message)
            if buttons:
                option_to_btn = {
                    _normalize_option_text(btn.text): btn for btn in buttons
                }
            query = text
            if option_to_btn:
                options = [btn.text for btn in option_to_btn.values()]
                query = (
                    f"{text}\n\n"
                    f"可选答案：{json.dumps(options, ensure_ascii=False)}\n"
                    "请只从可选答案中选择最匹配的一项，并原样回复该选项文本。"
                )
            answer = await self.get_ai_tools().calculate_problem(query)
            answer = answer.strip()
            self.log(f"回答为: {answer}")
            if option_to_btn:
                normalized_answer = _normalize_option_text(answer)
                target_btn = option_to_btn.get(normalized_answer)
                if not target_btn:
                    # 保留原样匹配的优先级，兼容模型为答案添加成对引号。
                    for opening, closing in [
                        ('"', '"'),
                        ("'", "'"),
                        ("“", "”"),
                        ("‘", "’"),
                        ("`", "`"),
                    ]:
                        if (
                            len(normalized_answer) >= 2
                            and normalized_answer.startswith(opening)
                            and normalized_answer.endswith(closing)
                        ):
                            target_btn = option_to_btn.get(normalized_answer[1:-1])
                            break
                if not target_btn:
                    self.log("未找到匹配的按钮", level="WARNING")
                    return False
                if not target_btn.callback_data:
                    self.log("匹配的按钮没有 callback_data，无法点击", level="WARNING")
                    return False
                self.log(f"点击按钮: {target_btn.text}")
                return await self.request_callback_answer(
                    self.app,
                    message.chat.id,
                    message.id,
                    target_btn.callback_data,
                )
            await self.send_message(
                message.chat.id,
                answer,
                message_thread_id=getattr(message, "message_thread_id", None),
            )
            return True
        return False

    def _find_previous_photo_message(self, messages: list[Message], message: Message):
        try:
            message_index = next(
                index for index, item in enumerate(messages) if item is message
            )
        except StopIteration:
            return None
        for previous_message in reversed(messages[:message_index]):
            if previous_message and previous_message.photo:
                return previous_message
        return None

    async def _choose_option_by_image(
        self,
        message,
        previous_messages: list[Message] = None,
    ):
        buttons = _get_inline_keyboard_buttons(message)
        photo_message = message
        if buttons and not message.photo and previous_messages:
            photo_message = self._find_previous_photo_message(
                previous_messages, message
            )
        if buttons and photo_message and photo_message.photo:
            options = [btn.text for btn in buttons]
            self.log("检测到图片，尝试调用大模型进行图片识别并选择选项")
            image_buffer: BinaryIO = await self.app.download_media(
                photo_message.photo.file_id, in_memory=True
            )
            image_buffer.seek(0)
            image_bytes = image_buffer.read()
            query = message_text(message) or "选择正确的选项"
            result_index = await self.get_ai_tools().choose_option_by_image(
                image_bytes,
                query,
                list(enumerate(options)),
            )
            if result_index < 0 or result_index >= len(buttons):
                self.log("图片识别返回的选项序号无效", level="WARNING")
                return False
            target_btn = buttons[result_index]
            self.log(f"选择结果为: {target_btn.text}")
            if not target_btn.callback_data:
                self.log("匹配的按钮没有 callback_data，无法点击", level="WARNING")
                return False
            return await self.request_callback_answer(
                self.app,
                message.chat.id,
                message.id,
                target_btn.callback_data,
            )
        return False

    async def wait_for(self, chat: SignChatV3, action: ActionT, timeout=30) -> bool:
        """执行一个动作，返回它是否**确实完成**。

        返回布尔值而不是 ``None`` 是关键：原来超时路径和成功路径都
        ``return None``，``sign_a_chat`` 又无条件记「处理完成」，于是「机器人
        压根没回复、按钮从没被点到」也被计入成功 —— 当天直接写入签到记录、
        run-once 退出码 0。而 ``sign_once`` 只靠异常判定失败，这条最常见的
        失败路径完全不被察觉，当天也不会再重试。
        """
        if isinstance(action, SendTextAction):
            await self.send_message(
                chat.chat_id,
                action.text,
                chat.delete_after,
                message_thread_id=chat.message_thread_id,
            )
            return True
        elif isinstance(action, SendDiceAction):
            await self.send_dice(
                chat.chat_id,
                action.dice,
                chat.delete_after,
                message_thread_id=chat.message_thread_id,
            )
            return True
        route_key = self.get_runtime_route_key(chat)
        start = time.perf_counter()
        # 逐条记录「已经处理过的那次对象」,用对象身份判断有没有新内容。
        # 不能只比对队尾:机器人把较早的一条消息编辑成带键盘的形态时队尾没有
        # 变化,只看队尾会把这次编辑永久忽略,一直等到超时(签到直接失败)。
        processed: dict[int, Message] = {}
        while time.perf_counter() - start < timeout:
            await asyncio.sleep(0.3)
            messages_dict = self.context.chat_messages.get(route_key)
            if not messages_dict:
                continue
            messages = list(messages_dict.values())
            for message in messages:
                if message is None or processed.get(message.id) is message:
                    continue
                processed[message.id] = message
                self.context.waiting_message = message
                try:
                    ok = False
                    if isinstance(action, ClickKeyboardByTextAction):
                        ok = await self._click_keyboard_by_text(action, message)
                    elif isinstance(action, ReplyByCalculationProblemAction):
                        ok = await self._reply_by_calculation_problem(message)
                    elif isinstance(action, ChooseOptionByImageAction):
                        ok = await self._choose_option_by_image(message, messages)
                finally:
                    # 必须无条件复位:动作处理抛异常时若不复位,waiting_message
                    # 会残留成这条消息,使 on_edited_message 的等待循环对同 id 的
                    # 编辑事件永远自旋下去(既不再处理编辑,也不报错)。
                    self.context.waiting_message = None
                if ok:
                    # 将消息ID对应value置为None，保证收到消息的编辑时消息所处的顺序
                    self.context.chat_messages[route_key][message.id] = None
                    return True
                self.log(f"忽略消息: {readable_message(message)}")
        self.log(f"等待超时: \nchat: \n{chat} \naction: {action}", level="WARNING")
        return False

    async def request_callback_answer(
        self,
        client: Client,
        chat_id: Union[int, str],
        message_id: int,
        callback_data: Union[str, bytes],
    ) -> bool:
        """点击按钮，返回是否真的点成功。

        原来把 ``BadRequest`` / ``TimeoutError`` 吞掉只记一条 ERROR 日志并隐式
        返回 ``None``，与成功路径完全无法区分，而三个调用方又都无条件
        ``return True`` —— 于是 ``MESSAGE_ID_INVALID`` / ``BUTTON_DATA_INVALID``
        / ``QUERY_ID_INVALID`` / ``MESSAGE_TOO_OLD`` 这类「按钮其实没点中」的
        情况一律被当成点击成功，``wait_for`` 随即认为动作已完成并写入签到记录。
        """
        try:
            await self._call_telegram_api(
                "messages.GetBotCallbackAnswer",
                lambda: client.request_callback_answer(
                    chat_id,
                    message_id,
                    callback_data=callback_data,
                ),
            )
            self.log("点击完成")
            return True
        except (errors.BadRequest, TimeoutError) as e:
            self.log(f"点击失败: {e}", level="ERROR")
            return False

    async def schedule_messages(
        self,
        chat_id: Union[int, str],
        text: str,
        crontab: str = None,
        next_times: int = 1,
        random_seconds: int = 0,
        message_thread_id: Optional[int] = None,
    ):
        now = get_now()
        # 负数会让 random.randint(0, random_seconds) 抛 ValueError(empty range)。
        random_seconds = max(int(random_seconds), 0)
        it = croniter(crontab, start_time=now)
        await self._ensure_logged_in()
        results = []
        async with self.app:
            for n in range(next_times):
                next_dt: datetime = it.next(ret_type=datetime) + timedelta(
                    seconds=random.randint(0, random_seconds)
                )
                results.append({"at": next_dt.isoformat(), "text": text})
                await self._call_telegram_api(
                    "messages.SendScheduledMessage",
                    lambda schedule_date=next_dt: self.app.send_message(
                        chat_id,
                        text,
                        schedule_date=schedule_date,
                        message_thread_id=message_thread_id,
                    ),
                    peer=chat_id,
                    call_with_peer=lambda target, schedule_date=next_dt: (
                        self.app.send_message(
                            target,
                            text,
                            schedule_date=schedule_date,
                            message_thread_id=message_thread_id,
                        )
                    ),
                )
                await asyncio.sleep(0.1)
                print(f"已配置次数：{n + 1}")
        self.log(f"已配置定时发送消息，次数{next_times}")
        return results

    async def get_schedule_messages(self, chat_id: Union[int, str]):
        await self._ensure_logged_in()
        async with self.app:
            messages = await self._call_telegram_api(
                "messages.GetScheduledHistory",
                lambda: self.app.get_scheduled_messages(chat_id),
                peer=chat_id,
                call_with_peer=self.app.get_scheduled_messages,
            )
            for message in messages:
                print(f"{message.date}: {message.text}")
