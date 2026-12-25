"""战双模拟抽卡 - 命令注册"""

import types
import asyncio
from typing import Literal

from httpx import HTTPError
from sqlalchemy.exc import IntegrityError

from gsuid_core.sv import SV, Plugins, get_plugin_available_prefix
from gsuid_core.aps import scheduler
from gsuid_core.bot import Bot
from gsuid_core.logger import logger
from gsuid_core.models import Event
from gsuid_core.segment import MessageSegment
from gsuid_core.ai_core.trigger_bridge import ai_return
from gsuid_core.utils.database.write_gate import WriteGateTimeout
from gsuid_core.utils.database.base_models import DatabaseWriteTimeout

from .write_tx import TransientTransactionError, run_gacha_transaction
from .data_manager import data_manager
from .gacha_config import GachaSimConfig
from .gacha_update import update_current_pools
from .pool_manager import pool_manager
from .gacha_service import GachaResult, VersionData, gacha_service
from .draw_gacha_result import (
    _build_items,
    _get_bg_base64,
    _image_to_base64,
    format_text_result,
    render_pool_select,
    render_gacha_result,
    render_bailian_summary,
    render_gacha_results_batch,
)
from .gacha_help.get_help import get_help

Plugins(name="PGRGachaSim", force_prefix=["pgr", "zs"], allow_empty_prefix=False)

sv_gacha = SV("战双模拟抽卡", priority=1)

# uid -> (引用计数, 锁)；计数归零即删除，字典只随并发用户数临时增长
_USER_LOCKS: dict[str, tuple[int, asyncio.Lock]] = {}
# 瞬时写竞争的重试次数（事务已整体回滚，重入安全）
_WRITE_TX_ATTEMPTS = 3


def _get_user_lock(uid: str) -> asyncio.Lock:
    """取（必要时创建）用户锁；引用计数保证同一 uid 永远拿到同一把锁"""
    entry = _USER_LOCKS.get(uid)
    if entry is not None:
        _USER_LOCKS[uid] = (entry[0] + 1, entry[1])
        return entry[1]
    lock = asyncio.Lock()
    _USER_LOCKS[uid] = (1, lock)
    return lock


def _release_user_lock(uid: str) -> None:
    # 计数归零即删除，所以字典里只会有「正在用/排队」的条目，不会无限增长
    entry = _USER_LOCKS.get(uid)
    if entry is None:
        return
    if entry[0] <= 1:
        del _USER_LOCKS[uid]
    else:
        _USER_LOCKS[uid] = (entry[0] - 1, entry[1])


class _UserLock:
    """同一用户同一时间只允许一个抽卡协程"""

    def __init__(self, uid: str) -> None:
        self._uid = uid
        self._lock: asyncio.Lock | None = None

    async def __aenter__(self) -> None:
        lock = _get_user_lock(self._uid)
        try:
            await lock.acquire()
        except BaseException:
            # 取消/异常时没拿到锁，必须还掉引用计数，否则条目永不释放
            _release_user_lock(self._uid)
            raise
        self._lock = lock

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: types.TracebackType | None,
    ) -> None:
        lock = self._lock
        self._lock = None
        if lock is None:
            return
        if lock.locked():
            lock.release()
        _release_user_lock(self._uid)


def _format_rarity(rarity: str) -> str:
    mapping = {"6": "6★ [S级]", "5": "5★ [A级]", "4": "4★ [B级]", "3": "3★"}
    return mapping[rarity] if rarity in mapping else rarity


def _ai_return_draw_results(results: list[GachaResult], pool_name: str) -> None:
    """提取本次抽卡结果摘要，通过 ai_return 返回给 AI（用户直接触发时静默）"""
    try:
        lines = [f"【{pool_name} 模拟抽卡结果】共 {len(results)} 抽"]
        for result in results:
            if result["level"] >= 4:
                up_tag = " [UP]" if result["is_up"] and result["level"] >= 6 else ""
                rarity_text = _format_rarity(str(result["level"]))
                lines.append(f"{rarity_text} {result['name']}{up_tag} - 第{result['pity_count']}抽")
        if len(lines) == 1:
            lines.append("未出 4★ 及以上稀有度物品")
        ai_return("\n".join(lines))
    except Exception as error:
        logger.warning(f"[战双·模拟抽卡] ai_return 抽卡结果提取失败: {error}")


async def _check_daily_limit(bot: Bot, ev: Event, pool_type: str, count: int) -> bool:
    if not GachaSimConfig.get_config("PGRGachaEnabled").data:
        await bot.send("模拟抽卡功能已关闭", bool(ev.group_id))
        return False

    daily_limit = int(GachaSimConfig.get_config("PGRGachaDailyLimit").data)
    if daily_limit <= 0:
        return True

    master_unlimited = GachaSimConfig.get_config("PGRGachaMasterUnlimited").data
    if master_unlimited and ev.user_pm == 0:
        return True

    daily_count = await data_manager.get_daily_count(ev.user_id, ev.bot_id, pool_type)
    if daily_count + count <= daily_limit:
        return True

    remaining = max(0, daily_limit - daily_count)
    await bot.send(
        f"今日该池已抽 {daily_count} 次，剩余 {remaining} 次，本次需要 {count} 次",
        bool(ev.group_id),
    )
    return False


def _up_versions(versions: list[VersionData]) -> list[VersionData]:
    """过滤掉标记为复刻（rerun）的版本条目，只保留当期 UP。"""
    return [entry for entry in versions if not entry.get("rerun")]


# 角色池里通过「池类型:角色名」指定单个 UP 的前缀（主题/命运/联动狙击/命运联动狙击）
_CHAR_UP_PREFIXES = ("char_theme:", "char_fate:", "char_collab:", "char_collab_fate:")
# 联动角色池：官方为在当期联动角色中任选其一 UP、出 S 100% 为所选角色，不能多人均分
_COLLAB_CHAR_POOL_TYPES = ("char_collab", "char_collab_fate")
# 单 UP 角色池：官方主题/命运主题/联动狙击每期只有一个 UP 占满 S 级 100%，
# 配置或自动同步若写入多个名字，未显式指定角色时只锁定首位，避免概率被均分
_SINGLE_UP_CHAR_POOL_TYPES = ("char_theme", "char_fate", *_COLLAB_CHAR_POOL_TYPES)


def _lock_pool_up(pool: dict, up_name: str) -> dict:
    """把角色池的 UP 锁定为单个角色，返回新 dict。

    - 显式指定（池类型:角色名）时直接用该角色；
    - 单 UP 角色池未指定时回退 up_s 名单首位，避免历史选择的裸池或
      自动同步写入的多个 UP 被均分概率。
    """
    pool_type = pool["type"] if "type" in pool else ""
    if up_name:
        pool = pool.copy()
        pool["up_s"] = [up_name]
    elif pool_type in _SINGLE_UP_CHAR_POOL_TYPES:
        names = pool["up_s"] if "up_s" in pool else []
        if names:
            pool = pool.copy()
            pool["up_s"] = [names[0]]
    return pool


def _normalize_pool_text(text: str) -> str:
    """卡池名称匹配用的归一化：去空白与分隔符并转小写。"""
    for char in (" ", "\u3000", "·", "-", "_", "/", "—", "－", "，", ","):
        text = text.replace(char, "")
    return text.lower()


def _match_pool_options(text: str, options: list[tuple[str, str]]) -> list[tuple[int, str, str]]:
    """按编号以外的文本匹配卡池，返回 [(编号, option_id, label)]。

    支持：
    - 完整名称（如 "卡俄斯·卡俄斯-命运主题研发"）；
    - 子串（如 "基准"、"联动武器"）；
    - 「角色 + 类型」多关键词（如 "卡俄斯 命运"、"时崎狂三 命运联动"、"卡俄斯命运"）。
    多个候选时由调用方决定提示选择还是采用常规池优先。
    """
    tokens = [token for token in text.replace("\u3000", " ").split() if token]
    if not tokens:
        return []
    exact = [(index, option_id, label) for index, (option_id, label) in enumerate(options, 1) if text == label]
    if exact:
        return exact
    norm_tokens = [_normalize_pool_text(token) for token in tokens]
    norm_text = _normalize_pool_text(text)
    matches: list[tuple[int, str, str]] = []
    for index, (option_id, label) in enumerate(options, 1):
        norm_label = _normalize_pool_text(label)
        if norm_text and norm_text in norm_label:
            matches.append((index, option_id, label))
        elif all(token in norm_label for token in norm_tokens):
            matches.append((index, option_id, label))
    return matches


# 武器/辅助机池按「角色 + 类型」绑定时用到的关键词（按优先级顺序匹配）
_VERSION_POOL_KEYWORDS = (
    ("联动武器", "weapon_collab"),
    ("辅助机", "support_unit"),
    ("武器", "weapon"),
)


def _match_version_pool_text(text: str, versions: list[dict]) -> tuple[str, str] | None:
    """解析「角色 + 武器/辅助机」写法，返回 (池 id, 对应版本名)。

    例如 "卡俄斯 武器" 选中武器研发并把武器 UP 绑定到卡俄斯所在版本，
    "卡俄斯 辅助机" 同理绑定辅助机 UP。文本未同时包含角色与池关键词时返回 None，
    交给常规名称匹配处理（如单独的 "武器研发"、"卡俄斯 命运"）。
    """
    norm_text = _normalize_pool_text(text)
    pool_id = ""
    for keyword, candidate_id in _VERSION_POOL_KEYWORDS:
        if keyword in norm_text:
            pool_id = candidate_id
            break
    if not pool_id:
        return None

    matched_role = ""
    matched_version = ""
    for version in versions:
        if version.get("rerun"):
            continue
        role = version.get("role", "")
        if not role:
            continue
        # 角色名可能带前缀（卡俄斯·卡俄斯、莱亚·祈星），任一片段命中都算
        parts = [part for part in role.split("·") if part]
        if any(_normalize_pool_text(part) in norm_text for part in parts) and len(role) > len(matched_role):
            matched_role = role
            matched_version = version.get("name", "")
    if not matched_role:
        return None
    return pool_id, matched_version


def _apply_version_up(pool: dict, pool_type: str, version_data: dict) -> dict:
    """把版本数据里的联动 UP 覆盖到 pool 上，返回新 dict。
    同一大版本（如 V4.8）可能有多个角色，它们共享同一批武器/辅助机 UP，
    所以先从匹配到的 version 提取 patch 前缀，再合并同 patch 下所有 weapon/support。
    """
    updated = pool.copy()
    all_data = pool_manager.get_data()
    versions = all_data["versions"] if "versions" in all_data else []

    # 取 patch 前缀（版本 name 空格前的部分），匹配同 patch 下所有条目
    name = version_data.get("name", "") if isinstance(version_data, dict) else ""
    patch = name.split(" ", 1)[0] if name else ""

    weapon_names: list[str] = []
    support_names: list[str] = []
    if not patch:
        # 版本名为空时无法确定 patch 前缀，跳过聚合避免误合并全部版本
        return updated
    for entry in versions:
        if entry.get("rerun"):
            continue
        if not entry.get("name", "").startswith(patch):
            continue
        w = entry.get("weapon")
        if isinstance(w, str) and w and w not in weapon_names:
            weapon_names.append(w)
        s = entry.get("support")
        if isinstance(s, str) and s and s not in support_names:
            support_names.append(s)

    if pool_type == "weapon" and weapon_names:
        updated["up_w6"] = weapon_names
    elif pool_type == "support_unit" and support_names:
        updated["up_s"] = support_names
        up_versions = _up_versions(versions)
        latest_name = up_versions[0]["name"] if up_versions and "name" in up_versions[0] else ""
        # 官方：新 S 级角色对应的辅助机上线期间占 S 级出率 100%；过往辅助机为 80% 且无校准系统
        updated["up_rate_s"] = 100.0 if version_data.get("name") == latest_name else 80.0
    return updated


async def _do_draw(bot: Bot, ev: Event, pool_id: str, count: int, version_name: str = "") -> None:
    if not GachaSimConfig.get_config("PGRGachaEnabled").data:
        await bot.send("模拟抽卡功能已关闭", bool(ev.group_id))
        return

    base_id, _, up_name = pool_id.partition(":")
    pool = pool_manager.get_pool(base_id)
    if pool is None:
        await bot.send("当前没有可用的卡池，请检查 gacha_data.json", bool(ev.group_id))
        return
    pool = _lock_pool_up(pool, up_name)

    # 联动当前版本的武器/辅助机/UP A 级：version_name 为空时回退最新版本
    pool_type = pool["type"] if "type" in pool else ""
    all_data = pool_manager.get_data()
    versions = all_data["versions"] if "versions" in all_data else []
    effective_name = version_name
    if not effective_name:
        up_versions = _up_versions(versions)
        if up_versions:
            effective_name = up_versions[0]["name"] if "name" in up_versions[0] else ""
    if effective_name and versions:
        version_data = next(
            (entry for entry in versions if "name" in entry and entry["name"] == effective_name),
            None,
        )
        if version_data is not None:
            pool = _apply_version_up(pool, pool_type, version_data)

    uid = ev.user_id
    avatar = await data_manager.get_avatar(uid)
    # 锁只覆盖「读保底 → 算结果 → 落库」，渲染与发送在锁外做，避免单用户串行等待出图
    async with _UserLock(uid):
        if not await _check_daily_limit(bot, ev, pool_type, count):
            return

        # 已拥有名单取抽卡写库前的快照，避免本次刚写入记录的角色被误判为重复
        owned_names = await data_manager.get_owned_names(uid, ev.bot_id)

        async def _draw_once() -> list[GachaResult]:
            pity = await data_manager.get_pity_data(uid, ev.bot_id, pool_type)
            drawn = gacha_service.perform_draw(pool, pool_manager.get_data(), pity, count)
            await data_manager.save_pity_data(uid, ev.bot_id, pool_type, pity)
            await data_manager.add_daily_count(uid, ev.bot_id, pool_type, count)
            for result in drawn:
                if result["level"] >= 4:
                    await data_manager.add_record(uid, ev.bot_id, pool_type, result)
            return drawn

        try:
            results = await run_gacha_transaction(_draw_once)
        except (WriteGateTimeout, DatabaseWriteTimeout, TransientTransactionError, IntegrityError) as error:
            logger.warning(f"[战双·模拟抽卡] 抽卡写库失败，已回滚: {error}")
            await bot.send("数据库繁忙，本次抽卡未生效，请稍后重试", bool(ev.group_id))
            return
        # 事务内变量在闭包里，出事务后再取一次，避免依赖作用域副作用
        pity = await data_manager.get_pity_data(uid, ev.bot_id, pool_type)

        signature_code = await data_manager.get_signature(uid, ev.bot_id)
        if not signature_code:
            try:
                signature_code = await data_manager.generate_signature(uid, ev.bot_id)
            except ValueError as error:
                logger.warning(f"[战双·模拟抽卡] 生成特征码失败: {error}")
                signature_code = ""
        daily_count = await data_manager.get_daily_count(uid, ev.bot_id, pool_type)

    pool_name = pool["name"] if "name" in pool else "活动研发"
    _ai_return_draw_results(results, pool_name)
    image = await render_gacha_result(
        results,
        pool_name,
        signature_code,
        count,
        avatar_path=avatar,
        daily_count=daily_count,
        owned_names=owned_names,
        up_count=pity["up_count"],
        since_up=pity["since_up"],
    )
    at_sender = bool(ev.group_id)
    if image is not None:
        await bot.send(MessageSegment.image(image), at_sender=at_sender)
    elif GachaSimConfig.get_config("PGRGachaTextFallback").data:
        await bot.send((" " if at_sender else "") + format_text_result(results, pool_name, signature_code), at_sender)
    else:
        await bot.send("图片渲染失败", at_sender)


async def _ask_up_pool_choice(bot: Bot, ev: Event) -> str | None:
    """展示当前版本 UP 池供用户选择主题/命运主题池。

    返回 pool_id（如 char_theme:破渊）；无 UP 池数据返回 None（走默认流程）；
    用户超时/取消返回空字符串（调用方直接结束）。
    """
    at_sender = bool(ev.group_id)
    data = pool_manager.get_data()
    versions = _up_versions(data["versions"] if "versions" in data else [])
    if not versions:
        return None
    latest_name = versions[0]["name"] if "name" in versions[0] else ""
    if not latest_name:
        return None
    # 同一大版本可能有多个 UP 角色，name 带角色后缀（如 V4.8 远信回响·破渊），
    # 按 "·" 前缀归组收集全部 UP 角色（复刻条目已在 _up_versions 中剔除）
    latest_key = latest_name.split("·")[0].strip()
    roles: list[str] = []
    for entry in versions:
        e_name = entry["name"] if "name" in entry else ""
        if e_name.split("·")[0].strip() == latest_key:
            role = entry["role"] if "role" in entry else ""
            if role and role not in roles:
                roles.append(role)
    if not roles:
        return None

    options: list[tuple[str, str]] = []
    for role in roles:
        options.append((f"char_theme:{role}", f"{role} · 主题池"))
        options.append((f"char_fate:{role}", f"{role} · 命运主题池"))

    lines = [f"当前版本 UP：{latest_key}"]
    for index, (_, label) in enumerate(options, 1):
        lines.append(f"{index}. {label}")
    lines.append("60 秒内回复编号选择卡池后开始抽卡~")

    # 清掉上一次交互超时残留的回复，否则会被本次 receive_resp 立刻吃掉
    bot.resp.clear()
    resp = None
    try:
        resp = await bot.receive_resp(
            "\n".join(lines),
            [label for _, label in options],
            unsuported_platform=True,
            timeout=60,
            command_tips="回复编号或名称选择：",
            at_sender=at_sender,
        )
    except asyncio.CancelledError:
        # 取消也会留下未消费的回复，不清掉下次抽卡会误吃
        bot.resp.clear()
        raise
    except Exception as error:
        logger.warning(f"[战双·模拟抽卡] 等待选池回复异常: {error}")
        return ""
    finally:
        if resp is not None:
            bot.resp.clear()

    if resp is None:
        bot.resp.clear()
        await bot.send("超时未选择，已取消本次抽卡~", at_sender)
        return ""

    text = resp.text.strip() if resp.text else ""
    if text.isdigit():
        index = int(text)
        if 1 <= index <= len(options):
            return options[index - 1][0]
    # 精确名称优先，其次子串 / 多关键词匹配（如 卡俄斯 命运）
    matches = _match_pool_options(text, options)
    if len(matches) > 1 and "命" not in text:
        normal = [match for match in matches if "命运" not in match[2]]
        if len(normal) == 1:
            matches = normal
    if len(matches) == 1:
        return matches[0][1]
    if matches:
        # 交互已结束不会再等二次输入，所以提示必须给出可直接复述的完整名称
        tips = "\n".join(f"· {label}" for _, _, label in matches)
        await bot.send(f"'{text}' 可能指多个卡池，请回复完整卡池名称重试：\n{tips}", at_sender)
        return ""
    reply = f"未识别选择 '{text}'，已取消本次抽卡~" if text else "未收到有效选择，已取消本次抽卡~"
    await bot.send(reply, at_sender)
    return ""


async def _resolve_draw_pool(bot: Bot, ev: Event) -> tuple[str, str] | None:
    """抽卡前置：优先使用用户已选定的卡池；仅从未选过时展示当前版本 UP 池供选择。

    返回 (pool_id, version_name)；用户取消返回 None。
    """
    # 已通过 切换卡池 或上次抽卡选定过卡池时直接使用，不再重复询问
    selected = await data_manager.get_selected_pool(ev.user_id, ev.bot_id, "gacha")
    if selected:
        version = await data_manager.get_selected_version(ev.user_id, ev.bot_id)
        return selected, version
    picked = await _ask_up_pool_choice(bot, ev)
    if picked == "":
        return None
    if picked:
        role = picked.split(":", 1)[1] if ":" in picked else ""
        version_name = ""
        data = pool_manager.get_data()
        versions = _up_versions(data["versions"] if "versions" in data else [])
        for entry in versions:
            if "role" in entry and entry["role"] == role:
                version_name = entry["name"] if "name" in entry else ""
                break
        await data_manager.set_selected_pool(ev.user_id, ev.bot_id, "gacha", picked)
        await data_manager.set_selected_version(ev.user_id, ev.bot_id, version_name)
        return picked, version_name
    selected = await data_manager.get_selected_pool(ev.user_id, ev.bot_id, "gacha") or "char_theme"
    version = await data_manager.get_selected_version(ev.user_id, ev.bot_id)
    return selected, version


@sv_gacha.on_fullmatch(
    ("抽卡", "战双抽卡"),
    block=True,
    to_ai="""战双模拟抽卡十连

    当用户想进行战双帕弥什模拟抽卡、十连抽、研发角色时调用。
    使用用户当前选定的卡池；若返回提示需先选择卡池，请先调用「切换战双抽卡卡池」工具选定后再抽。

    Args:
        text: 无需参数，留空即可
    """,
    covers=["抽卡", "十连", "模拟抽卡", "研发", "战双抽卡"],
    aliases=["战双·模拟抽卡十连"],
)
async def draw_selected(bot: Bot, ev: Event) -> None:
    resolved = await _resolve_draw_pool(bot, ev)
    if resolved is None:
        return
    await _do_draw(bot, ev, resolved[0], 10, resolved[1])


@sv_gacha.on_fullmatch(
    ("单抽", "战双单抽"),
    block=True,
    to_ai="""战双模拟抽卡单抽

    当用户想进行战双帕弥什单抽、只抽一次卡时调用。
    使用用户当前选定的卡池；若返回提示需先选择卡池，请先调用「切换战双抽卡卡池」工具选定后再抽。

    Args:
        text: 无需参数，留空即可
    """,
    covers=["单抽", "抽一次", "战双单抽"],
    aliases=["战双·模拟抽卡单抽"],
)
async def draw_selected_single(bot: Bot, ev: Event) -> None:
    resolved = await _resolve_draw_pool(bot, ev)
    if resolved is None:
        return
    await _do_draw(bot, ev, resolved[0], 1, resolved[1])


@sv_gacha.on_fullmatch(
    ("抽卡基准", "战双抽卡基准"),
    block=True,
    to_ai="""战双基准池十连抽卡

    当用户想在战双帕弥什基准角色研发池进行十连抽卡时调用。

    Args:
        text: 无需参数，留空即可
    """,
    covers=["基准池", "基准抽卡", "常驻池", "抽卡基准"],
    aliases=["战双·基准池十连"],
)
async def draw_standard(bot: Bot, ev: Event) -> None:
    await _do_draw(bot, ev, "char_standard", 10)


@sv_gacha.on_fullmatch(
    ("单抽基准", "战双单抽基准"),
    block=True,
    to_ai="""战双基准池单抽

    当用户想在战双帕弥什基准角色研发池单抽一次时调用。

    Args:
        text: 无需参数，留空即可
    """,
    covers=["基准池单抽", "单抽基准", "常驻单抽"],
    aliases=["战双·基准池单抽"],
)
async def draw_standard_single(bot: Bot, ev: Event) -> None:
    await _do_draw(bot, ev, "char_standard", 1)


@sv_gacha.on_fullmatch(
    ("抽卡武器", "战双抽卡武器"),
    block=True,
    to_ai="""战双武器池十连抽卡

    当用户想在战双帕弥什狙击武器研发池进行十连抽卡、抽武器时调用。

    Args:
        text: 无需参数，留空即可
    """,
    covers=["武器池", "抽武器", "武器研发", "抽卡武器"],
    aliases=["战双·武器池十连"],
)
async def draw_weapon(bot: Bot, ev: Event) -> None:
    version = await data_manager.get_selected_version(ev.user_id, ev.bot_id)
    await _do_draw(bot, ev, "weapon", 10, version)


@sv_gacha.on_fullmatch(
    ("单抽武器", "战双单抽武器"),
    block=True,
    to_ai="""战双武器池单抽

    当用户想在战双帕弥什狙击武器研发池单抽一次武器时调用。

    Args:
        text: 无需参数，留空即可
    """,
    covers=["单抽武器", "武器单抽", "武器池单抽"],
    aliases=["战双·武器池单抽"],
)
async def draw_weapon_single(bot: Bot, ev: Event) -> None:
    version = await data_manager.get_selected_version(ev.user_id, ev.bot_id)
    await _do_draw(bot, ev, "weapon", 1, version)


@sv_gacha.on_fullmatch(
    ("抽卡辅助机", "战双抽卡辅助机"),
    block=True,
    to_ai="""战双辅助机池十连抽卡

    当用户想在战双帕弥什辅助机研发池进行十连抽卡、抽辅助机时调用。

    Args:
        text: 无需参数，留空即可
    """,
    covers=["辅助机", "抽辅助机", "辅助机研发", "抽卡辅助机"],
    aliases=["战双·辅助机池十连"],
)
async def draw_support(bot: Bot, ev: Event) -> None:
    version = await data_manager.get_selected_version(ev.user_id, ev.bot_id)
    await _do_draw(bot, ev, "support_unit", 10, version)


@sv_gacha.on_fullmatch(
    ("单抽辅助机", "战双单抽辅助机"),
    block=True,
    to_ai="""战双辅助机池单抽

    当用户想在战双帕弥什辅助机研发池单抽一次辅助机时调用。

    Args:
        text: 无需参数，留空即可
    """,
    covers=["单抽辅助机", "辅助机单抽"],
    aliases=["战双·辅助机池单抽"],
)
async def draw_support_single(bot: Bot, ev: Event) -> None:
    version = await data_manager.get_selected_version(ev.user_id, ev.bot_id)
    await _do_draw(bot, ev, "support_unit", 1, version)


@sv_gacha.on_fullmatch(("抽卡百连辅助机", "战双抽卡百连辅助机"), block=True)
async def draw_bailian_support(bot: Bot, ev: Event) -> None:
    version = await data_manager.get_selected_version(ev.user_id, ev.bot_id)
    await _do_bailian(bot, ev, "support_unit", version)


async def _do_bailian(bot: Bot, ev: Event, pool_id: str, version_name: str = "") -> None:
    if not GachaSimConfig.get_config("PGRGachaEnabled").data:
        await bot.send("模拟抽卡功能已关闭", bool(ev.group_id))
        return
    if not GachaSimConfig.get_config("PGRGachaEnableBailian").data:
        await bot.send("百连功能未开启，请联系管理员在 WebConsole 开启", bool(ev.group_id))
        return

    base_id, _, up_name = pool_id.partition(":")
    pool = pool_manager.get_pool(base_id)
    if pool is None:
        await bot.send("当前没有可用的卡池，请检查 gacha_data.json", bool(ev.group_id))
        return
    pool = _lock_pool_up(pool, up_name)

    pool_type = pool["type"] if "type" in pool else ""
    all_data = pool_manager.get_data()
    versions = all_data["versions"] if "versions" in all_data else []
    effective_name = version_name
    if not effective_name:
        up_versions = _up_versions(versions)
        if up_versions:
            effective_name = up_versions[0]["name"] if "name" in up_versions[0] else ""
    if effective_name and versions:
        version_data = next(
            (entry for entry in versions if "name" in entry and entry["name"] == effective_name),
            None,
        )
        if version_data is not None:
            pool = _apply_version_up(pool, pool_type, version_data)
    uid = ev.user_id
    at_sender = bool(ev.group_id)
    pool_name = pool["name"] if "name" in pool else "活动研发"

    async with _UserLock(uid):
        if not await _check_daily_limit(bot, ev, pool_type, 100):
            return
        # 次数校验通过后再发提示，避免超限时先收到「开始」再收到拒绝
        await bot.send(f"🎰 开始 {pool_name} 百连（10 次十连，共 100 抽），请稍候...", at_sender)

        # 已拥有名单取抽卡写库前的快照，百连各图共用这份历史拥有集合
        owned_names = await data_manager.get_owned_names(uid, ev.bot_id)

        async def _bailian_once() -> list[GachaResult]:
            draw_pity = await data_manager.get_pity_data(uid, ev.bot_id, pool_type)
            batched: list[list[GachaResult]] = []
            for _ in range(10):
                batched.append(gacha_service.perform_draw(pool, pool_manager.get_data(), draw_pity, 10))
            await data_manager.save_pity_data(uid, ev.bot_id, pool_type, draw_pity)
            await data_manager.add_daily_count(uid, ev.bot_id, pool_type, 100)
            high = [result for results in batched for result in results if result["level"] >= 4]
            await data_manager.add_records_batch(uid, ev.bot_id, pool_type, high)
            return [result for results in batched for result in results]

        try:
            flat_results = await run_gacha_transaction(_bailian_once)
        except (WriteGateTimeout, DatabaseWriteTimeout, TransientTransactionError, IntegrityError) as error:
            logger.warning(f"[战双·模拟抽卡] 百连写库失败，已回滚: {error}")
            await bot.send("数据库繁忙，本次抽卡未生效，请稍后重试", at_sender)
            return

        signature_code = await data_manager.get_signature(uid, ev.bot_id)
        if not signature_code:
            try:
                signature_code = await data_manager.generate_signature(uid, ev.bot_id)
            except ValueError as error:
                logger.warning(f"[战双·模拟抽卡] 生成特征码失败: {error}")
                signature_code = ""
        daily_count = await data_manager.get_daily_count(uid, ev.bot_id, pool_type)

    # pity 取抽卡后状态；owned_names 已在抽卡前取好快照
    pity = await data_manager.get_pity_data(uid, ev.bot_id, pool_type)
    _ai_return_draw_results(flat_results, f"{pool_name} 百连")

    # 百连展示方式由控制台开关决定：协议端开启后发 10 张十连图并合并转发；
    # 官方机器人保持关闭，只发单张汇总图，避免刷屏
    if GachaSimConfig.get_config("PGRGachaBailianMerge").data:
        avatar = await data_manager.get_avatar(uid)
        avatar_b64 = _image_to_base64(avatar) if avatar is not None else ""
        bg_base64 = _get_bg_base64()
        # 每 10 抽切一张图，与「十连图」版式一致
        chunks = [flat_results[index : index + 10] for index in range(0, len(flat_results), 10)]
        batches = [
            {
                "pool_name": pool_name,
                "draw_type": 10,
                "items": _build_items(results, owned_names),
                "signature_code": signature_code,
                "avatar": avatar_b64,
                "daily_count": daily_count,
                "up_count": pity["up_count"],
                "since_up": pity["since_up"],
                "background": bg_base64,
            }
            for results in chunks
        ]
        images = await render_gacha_results_batch(batches)
        # 缺一张就不发合并转发：凑不齐的转发会变成单条图，语义上误导用户
        if batches and len(images) == len(batches) and all(image is not None for image in images):
            nodes = [MessageSegment.image(image) for image in images if image is not None]
            if at_sender:
                await bot.send(" 百连结果已完成", at_sender=True)
            await bot.send(MessageSegment.node(nodes))
            return
        logger.warning("[战双·模拟抽卡] 百连合并转发有图缺失，回退汇总图")

    image = await render_bailian_summary(
        _build_items(flat_results, owned_names),
        pool_name,
        signature_code,
        daily_count,
        pity["up_count"],
        pity["since_up"],
    )

    if image is None:
        high = [result for result in flat_results if result["level"] >= 5]
        lines = [
            f"【{pool_name} 百连】6★UP ×{pity['up_count']} · 距上次 UP {pity['since_up']} 抽",
        ]
        if high:
            lines.append("高稀有度：")
            for result in high[:30]:
                up_tag = " [UP]" if result["is_up"] and result["level"] >= 6 else ""
                rarity_text = _format_rarity(str(result["level"]))
                lines.append(f"{rarity_text} {result['name']}{up_tag} · 第{result['pity_count']}抽")
        else:
            lines.append("本次百连未出现 5★ 及以上")
        await bot.send((" " if at_sender else "") + "\n".join(lines), at_sender)
        return

    await bot.send(MessageSegment.image(image), at_sender=at_sender)


@sv_gacha.on_fullmatch(("抽卡百连", "战双抽卡百连"), block=True)
async def draw_bailian(bot: Bot, ev: Event) -> None:
    resolved = await _resolve_draw_pool(bot, ev)
    if resolved is None:
        return
    await _do_bailian(bot, ev, resolved[0], resolved[1])


@sv_gacha.on_fullmatch(("抽卡百连武器", "战双抽卡百连武器"), block=True)
async def draw_bailian_weapon(bot: Bot, ev: Event) -> None:
    version = await data_manager.get_selected_version(ev.user_id, ev.bot_id)
    await _do_bailian(bot, ev, "weapon", version)


async def _switch_pool(bot: Bot, ev: Event) -> None:
    if not GachaSimConfig.get_config("PGRGachaEnabled").data:
        await bot.send("模拟抽卡功能已关闭", bool(ev.group_id))
        return

    at_sender = bool(ev.group_id)
    prefix = get_plugin_available_prefix("PGRGachaSim")
    data = pool_manager.get_data()
    options: list[tuple[str, str]] = []

    version_roles: list[str] = []
    versions = _up_versions(data["versions"] if "versions" in data else [])
    for version in versions:
        role = version["role"] if "role" in version else ""
        if role and role not in version_roles:
            version_roles.append(role)
    for name in version_roles:
        options.append((f"char_theme:{name}", f"{name}-主题研发"))
        options.append((f"char_fate:{name}", f"{name}-命运主题研发"))

    # 联动角色池：官方为「在当期联动角色中任选其一 UP，出 S 100% 为所选角色」，
    # 所以按角色展开成单选选项，不提供裸池（多个 UP 会被均分概率）
    for collab_id, collab_title in (
        ("char_collab", "联动狙击"),
        ("char_collab_fate", "命运联动狙击"),
    ):
        collab_pool = pool_manager.get_pool(collab_id)
        if collab_pool is None:
            continue
        collab_names = collab_pool["up_s"] if "up_s" in collab_pool else []
        for collab_name in collab_names:
            options.append((f"{collab_id}:{collab_name}", f"{collab_name}-{collab_title}"))

    for option_id, label in (
        ("char_standard", "基准研发"),
        ("weapon", "武器研发"),
        ("weapon_collab", "联动武器狙击"),
        ("support_unit", "辅助机研发"),
    ):
        options.append((option_id, label))

    # 按版本合并：同版本多个 UP 角色共用一张卡片，卡内逐行列出角色与编号
    version_cards: list[dict[str, object]] = []
    for version in versions:
        role = version["role"] if "role" in version else ""
        if not role:
            continue
        theme_no = 0
        fate_no = 0
        for index, (option_id, _) in enumerate(options, 1):
            if option_id == f"char_theme:{role}":
                theme_no = index
            elif option_id == f"char_fate:{role}":
                fate_no = index
        v_name = version["name"] if "name" in version else ""
        # 同版本多 UP 角色 name 带角色后缀（V4.8 远信回响·破渊），按 "·" 前缀合并到一张卡
        group_key = v_name.split("·")[0].strip()
        icon_url = version["icon"] if "icon" in version else ""
        existing = next((c for c in version_cards if c["name"] == group_key), None)
        if existing is None:
            existing = {"name": group_key, "figure": icon_url, "roles": []}
            version_cards.append(existing)
        roles_list = existing["roles"]
        if isinstance(roles_list, list):
            roles_list.append({"name": role, "theme_no": theme_no, "fate_no": fate_no})

    # 联动角色卡：每名联动角色一张卡，卡内列出「联动狙击 / 命运联动狙击」编号
    # 卡片配图优先用官方联动宣传图（promo），其次版本主视觉（version icon），最后才回退立绘
    s_figures: dict[str, str] = {}
    promo_figures: dict[str, str] = {}
    s_items = data["characters"]["S"] if "S" in data["characters"] else []
    for s_item in s_items:
        s_name = s_item["name"] if "name" in s_item else ""
        if not s_name:
            continue
        if s_name not in s_figures:
            s_figures[s_name] = s_item["figure"] if "figure" in s_item else ""
        if s_name not in promo_figures:
            promo_figures[s_name] = s_item["promo"] if "promo" in s_item else ""
    version_promos: dict[str, str] = {}
    for version in data["versions"] if "versions" in data else []:
        v_role = version["role"] if "role" in version else ""
        v_icon = version["icon"] if "icon" in version else ""
        if v_role and v_icon and v_role not in version_promos:
            version_promos[v_role] = v_icon

    collab_names: list[str] = []
    for option_id, _ in options:
        if option_id.startswith(_COLLAB_CHAR_POOL_TYPES) and ":" in option_id:
            collab_name = option_id.split(":", 1)[1]
            if collab_name not in collab_names:
                collab_names.append(collab_name)

    collab_cards: list[dict[str, object]] = []
    for collab_name in collab_names:
        collab_no = 0
        collab_fate_no = 0
        for index, (option_id, _) in enumerate(options, 1):
            if option_id == f"char_collab:{collab_name}":
                collab_no = index
            elif option_id == f"char_collab_fate:{collab_name}":
                collab_fate_no = index
        if not collab_no and not collab_fate_no:
            continue
        collab_cards.append(
            {
                "name": collab_name,
                "figure": (
                    promo_figures.get(collab_name, "")
                    or version_promos.get(collab_name, "")
                    or s_figures.get(collab_name, "")
                ),
                "roles": [
                    {
                        "name": "出 S 100% 为所选角色",
                        "theme_no": collab_no or "-",
                        "fate_no": collab_fate_no or "-",
                        "theme_label": "联动狙击",
                        "fate_label": "命运联动",
                    }
                ],
            }
        )

    current = await data_manager.get_selected_pool(ev.user_id, ev.bot_id, "gacha") or "char_theme"
    text = ev.text.strip() if ev.text else ""
    if not text:
        image = None
        if version_cards or collab_cards:
            image = await render_pool_select(version_cards, prefix, "版本卡池", collab_cards, "联动卡池")
        if image is not None:
            await bot.send(MessageSegment.image(image), at_sender=at_sender)
            # 联动池编号已画在卡池图里，文字只列非角色池，避免刷屏
            specials = [
                (index, label)
                for index, (option_id, label) in enumerate(options, 1)
                if not option_id.startswith(_CHAR_UP_PREFIXES)
            ]
            lines = ["其他卡池："]
            for index, label in specials:
                mark = "（当前）" if options[index - 1][0] == current else ""
                lines.append(f"{index}. {label}{mark}")
            collab_hint = "最右列为联动卡池（金色描边）；" if collab_cards else ""
            lines.append(
                f"\n{collab_hint}回复 {prefix}切换卡池 编号或名称 选择"
                f"（如：{prefix}切换卡池 卡俄斯 命运、{prefix}切换卡池 卡俄斯 武器、{prefix}切换卡池 卡俄斯 辅助机），"
                f"之后 {prefix}抽卡 使用选中卡池"
            )
            await bot.send((" " if at_sender else "") + "\n".join(lines), at_sender)
            return
        lines = [f"当前可选卡池（共 {len(options)} 个）："]
        for index, (option_id, label) in enumerate(options, 1):
            mark = "（当前）" if option_id == current else ""
            lines.append(f"{index}. {label}{mark}")
        lines.append(f"\n回复 {prefix}切换卡池 编号或名称 选择，之后 {prefix}抽卡 使用选中卡池")
        await bot.send((" " if at_sender else "") + "\n".join(lines), at_sender)
        return

    selected_id = ""
    bound_version = ""
    if text.isdigit():
        index = int(text)
        if 1 <= index <= len(options):
            selected_id = options[index - 1][0]
    if not selected_id:
        # 「角色 + 武器/辅助机」写法：选中池并记住要绑定的版本
        bound = _match_version_pool_text(text, versions)
        if bound is not None:
            selected_id, bound_version = bound
    if not selected_id:
        matches = _match_pool_options(text, options)
        if len(matches) > 1 and "命" not in text:
            # 没说「命运」时默认常规池（如：卡俄斯 → 主题研发）
            normal = [match for match in matches if "命运" not in match[2]]
            if len(normal) == 1:
                matches = normal
        if len(matches) > 1:
            lines = [f"'{text}' 匹配到多个卡池，请用编号或更完整的名称选择："]
            lines.extend(f"{index}. {label}" for index, _, label in matches)
            await bot.send("\n".join(lines), at_sender)
            return
        if matches:
            selected_id = matches[0][1]

    if not selected_id:
        await bot.send(f"未找到匹配 '{text}' 的卡池，请检查后重试~", at_sender)
        return

    label = next(label for option_id, label in options if option_id == selected_id)

    old_version = await data_manager.get_selected_version(ev.user_id, ev.bot_id)
    version_name = ""
    if selected_id.startswith(_CHAR_UP_PREFIXES):
        role = selected_id.split(":", 1)[1]
        for version in versions:
            if "role" in version and version["role"] == role:
                version_name = version["name"] if "name" in version else ""
                break
    elif bound_version:
        version_name = bound_version
    else:
        # 选非角色池时不清空已有版本，武器/辅助机需要它联动 UP
        version_name = old_version

    await data_manager.set_selected_pool(ev.user_id, ev.bot_id, "gacha", selected_id)
    await data_manager.set_selected_version(ev.user_id, ev.bot_id, version_name or old_version)
    bound_tip = f"（版本 UP：{bound_version}）" if bound_version else ""
    await bot.send(
        f"已切换到 {label}{bound_tip}，之后 {prefix}抽卡 / {prefix}抽卡武器 / {prefix}抽卡辅助机 使用该版本 UP~",
        at_sender,
    )


@sv_gacha.on_command(
    ("切换卡池", "战双切换卡池"),
    block=True,
    to_ai="""切换战双抽卡卡池

    当用户想更换模拟抽卡使用的卡池、查看当前可选卡池列表时调用。

    Args:
        text: 卡池编号、卡池名称或「角色 + 类型」关键词；留空则展示版本卡池图、联动卡池图和可选列表。
              例如 "2"、"3"、"基准研发"、"卡俄斯 命运"、"卡俄斯 武器"、"卡俄斯 辅助机"、"时崎狂三 联动"、"破渊-主题研发"
    """,
    covers=["切换卡池", "换卡池", "卡池列表", "选卡池"],
    aliases=["战双·切换抽卡卡池"],
)
async def switch_pool(bot: Bot, ev: Event) -> None:
    await _switch_pool(bot, ev)


@sv_gacha.on_command(
    ("抽卡排名", "战双抽卡排名"),
    block=True,
    to_ai="""查看战双抽卡欧气排名

    当用户想看模拟抽卡排行榜、谁最欧、抽卡排名时调用。

    Args:
        text: 统计周期，可填 "周" 或 "月"；留空默认按天统计。
              例如 "周"、"月"、""
    """,
    covers=["抽卡排名", "排行榜", "欧气排名", "谁最欧"],
    aliases=["战双·抽卡排名"],
)
async def draw_rank(bot: Bot, ev: Event) -> None:
    if not GachaSimConfig.get_config("PGRGachaEnabled").data:
        await bot.send("模拟抽卡功能已关闭", bool(ev.group_id))
        return
    text = ev.text.strip() if ev.text else ""
    period: Literal["day", "week", "month"] = "day"
    if "周" in text:
        period = "week"
    elif "月" in text:
        period = "month"
    rows = await data_manager.get_rank(ev.bot_id, period, 10)
    if not rows:
        await bot.send("暂无排名数据，先抽几发再来吧~", bool(ev.group_id))
        return
    if period == "week":
        label = "周"
    elif period == "month":
        label = "月"
    else:
        label = "天"
    lines = [f"【抽卡排名 · 按{label}】", "排名规则：UP 角色（S 级）越多、抽数越少排名越高"]
    for index, row in enumerate(rows, 1):
        lines.append(f"{index}. {row['user_id']}  抽数 {row['draws']}  UP {row['ups']}")
    await bot.send("\n".join(lines), bool(ev.group_id))


@sv_gacha.on_fullmatch(("更新卡池", "战双更新卡池"), block=True)
async def update_pools(bot: Bot, ev: Event) -> None:
    if ev.user_pm is None or ev.user_pm > 0:
        await bot.send("更新卡池仅限主人使用", bool(ev.group_id))
        return
    at_sender = bool(ev.group_id)
    await bot.send("正在从官方公告更新当期卡池...", at_sender)
    try:
        names = await update_current_pools()
    except (HTTPError, OSError, ValueError, KeyError, TypeError) as error:
        logger.error(f"[战双·模拟抽卡] 更新卡池失败: {error}")
        await bot.send(f"更新卡池失败: {error}", at_sender)
        return
    if not names:
        await bot.send("未找到当期研发公告，卡池未变化", at_sender)
        return
    await bot.send(f"卡池已更新，当期 UP: {'、'.join(names)}", at_sender)


@sv_gacha.on_fullmatch(
    ("抽卡记录", "战双抽卡记录"),
    block=True,
    to_ai="""查看战双抽卡出货记录

    当用户想查看自己的高稀有度出货记录、模拟抽卡历史时调用。

    Args:
        text: 无需参数，留空即可
    """,
    covers=["抽卡记录", "出货记录", "抽卡历史"],
    aliases=["战双·抽卡记录"],
)
async def draw_record(bot: Bot, ev: Event) -> None:
    if not GachaSimConfig.get_config("PGRGachaEnabled").data:
        await bot.send("模拟抽卡功能已关闭", bool(ev.group_id))
        return

    records = await data_manager.get_history(ev.user_id, ev.bot_id, limit=100)
    at_sender = bool(ev.group_id)
    if not records:
        await bot.send("暂无抽卡记录，快去抽卡吧~\n使用「模拟抽卡帮助」查看命令！", at_sender)
        return

    shown = records[:20]
    lines = [f"最近 {len(records)} 条高稀有度记录（仅显示最近 {len(shown)} 条）："]
    for record in shown:
        up_tag = " [UP]" if record["is_up"] and str(record["rarity"]) == "6" else ""
        rarity_str = str(record["rarity"])
        rarity_text = _format_rarity(rarity_str)
        pity_num = record["pity_count"]
        lines.append(f"{rarity_text} {record['name']}{up_tag} - 第{pity_num}抽")
    await bot.send("\n".join(lines), at_sender)


@sv_gacha.on_command(
    ("模拟绑定", "战双模拟绑定"),
    block=True,
    to_ai="""绑定战双抽卡特征码

    当用户想绑定或查询自己的模拟抽卡特征码（9位数字，展示在抽卡结果图上）时调用。

    Args:
        text: 9位数字特征码；留空则查询当前已绑定的特征码。
              例如 "123456789"
    """,
    covers=["模拟绑定", "特征码", "绑定特征码"],
    aliases=["战双·绑定抽卡特征码"],
)
async def bind_signature(bot: Bot, ev: Event) -> None:
    uid = ev.user_id
    user_input = ev.text.strip() if ev.text else ""
    at_sender = bool(ev.group_id)

    if not user_input:
        current = await data_manager.get_signature(uid, ev.bot_id)
        if current:
            await bot.send(f"你的当前特征码: {current}\n\n如需更换，请回复 模拟绑定123456789", at_sender)
        else:
            await bot.send("你还没有特征码，首次抽卡时会自动生成~\n\n如需手动生成，请回复 模拟绑定123456789", at_sender)
        return

    if not user_input.isdigit() or len(user_input) != 9:
        await bot.send("特征码必须是9位数字！", at_sender)
        return

    if await data_manager.check_code_exists(user_input):
        current = await data_manager.get_signature(uid, ev.bot_id)
        if current == user_input:
            await bot.send(f"这个特征码已经是你的了，当前特征码: {user_input}", at_sender)
        else:
            await bot.send("该特征码已被其他用户绑定，请更换一个~", at_sender)
        return

    try:
        await data_manager.set_signature(uid, ev.bot_id, user_input)
    except IntegrityError:
        # 查重与写入之间被人抢绑，unique 兜底，别让异常穿透成静默无响应
        await bot.send("该特征码刚被其他用户抢绑，请更换一个~", at_sender)
        return
    await bot.send(f"特征码绑定成功！\n你的特征码: {user_input}", at_sender)


@sv_gacha.on_fullmatch(
    ("保底", "战双保底", "垫抽", "战双垫抽"),
    block=True,
    to_ai="""查看战双抽卡保底进度

    当用户想查询各卡池垫抽次数、保底进度、大保底是否就绪时调用。

    Args:
        text: 无需参数，留空即可
    """,
    covers=["保底", "垫抽", "保底进度", "大保底"],
    aliases=["战双·抽卡保底进度"],
)
async def query_pity(bot: Bot, ev: Event) -> None:
    if not GachaSimConfig.get_config("PGRGachaEnabled").data:
        await bot.send("模拟抽卡功能已关闭", bool(ev.group_id))
        return

    uid = ev.user_id
    at_sender = bool(ev.group_id)
    pities = await data_manager.get_all_pity(uid, ev.bot_id)
    if not pities:
        await bot.send("你还没有任何抽卡保底记录，快去抽卡试试吧！", at_sender)
        return

    lines = ["【指挥官·研发保底进度】"]
    for p in pities:
        # 优先用卡池配置里的显示名，配置缺失时退回内置表，避免新增卡池忘改映射
        pity_pool = pool_manager.get_pool(p.pool_type)
        if pity_pool is not None and "name" in pity_pool:
            name = pity_pool["name"]
        else:
            name = {
                "char_theme": "主题研发",
                "char_fate": "命运主题研发",
                "char_standard": "基准研发",
                "weapon": "狙击武器研发",
                "support_unit": "辅助机研发",
                "char_collab": "联动成员狙击",
                "char_collab_fate": "命运联动狙击",
                "weapon_collab": "联动武器狙击",
            }.get(p.pool_type, p.pool_type)
        status_line = (
            f"• {name}：当前已垫 {p.current_count} 抽"
            f"（总抽数 {p.total_count} ｜ S/6★UP ×{p.up_count} ｜ 距上次 UP {p.since_up} 抽）"
        )
        if p.pool_type.endswith("_fate"):
            target_text = f"第 {p.fate_target} 抽" if 80 <= p.fate_target <= 100 else "80~100 抽随机"
            status_line += f" [本轮保底：{target_text}]"
        if p.guaranteed_up:
            status_line += " [大保底已就绪]"
        lines.append(status_line)

    await bot.send("\n".join(lines), at_sender)


@sv_gacha.on_command(
    ("重置保底", "战双重置保底"),
    block=True,
    to_ai="""重置战双模拟抽卡的全部保底记录

    当用户明确要求清空/重置自己的模拟抽卡垫抽、保底与大保底状态时调用。
    为防止误触，必须在用户确认后把 text 填为 "确认"，否则只会返回确认提示。

    Args:
        text: 确认词 "确认"；留空则返回确认提示，不执行重置
    """,
    covers=["重置保底", "清空保底", "清除保底"],
    aliases=["战双·重置抽卡保底"],
)
async def reset_user_pity(bot: Bot, ev: Event) -> None:
    if not GachaSimConfig.get_config("PGRGachaEnabled").data:
        await bot.send("模拟抽卡功能已关闭", bool(ev.group_id))
        return

    uid = ev.user_id
    at_sender = bool(ev.group_id)
    text = ev.text.strip() if ev.text else ""
    if text not in ("确认", "确定", "确认重置"):
        prefix = get_plugin_available_prefix("PGRGachaSim")
        await bot.send(
            "将清空你所有卡池的垫抽、UP 次数与大保底/命运池目标，且无法恢复。\n"
            f"确认请回复「{prefix}重置保底 确认」",
            at_sender,
        )
        return
    count = await data_manager.reset_pity(uid, ev.bot_id)
    await bot.send(f"已成功为你重置了 {count} 个卡池的垫抽与保底计数！", at_sender)


@sv_gacha.on_fullmatch(
    ("抽卡统计", "战双抽卡统计", "欧气分析", "战双欧气分析"),
    block=True,
    to_ai="""查看战双抽卡欧气统计

    当用户想看自己的累计抽数、S级出率、平均出货抽数、最近出货等欧气分析时调用。

    Args:
        text: 无需参数，留空即可
    """,
    covers=["抽卡统计", "欧气分析", "出率", "平均抽数"],
    aliases=["战双·抽卡欧气统计"],
)
async def query_stats(bot: Bot, ev: Event) -> None:
    if not GachaSimConfig.get_config("PGRGachaEnabled").data:
        await bot.send("模拟抽卡功能已关闭", bool(ev.group_id))
        return

    uid = ev.user_id
    at_sender = bool(ev.group_id)
    stats = await data_manager.get_user_stats(uid, ev.bot_id)
    total_pulls = stats["total_pulls"] if "total_pulls" in stats else 0
    if not total_pulls:
        await bot.send("暂无抽卡统计数据，先去抽几发吧！", at_sender)
        return

    s_count = stats["s_count"] if "s_count" in stats else 0
    a_count = stats["a_count"] if "a_count" in stats else 0
    avg_s = stats["avg_s_pulls"] if "avg_s_pulls" in stats else 0
    s_rate = stats["s_rate"] if "s_rate" in stats else 0.0

    lines = [
        "【指挥官·模拟抽卡欧气报告】",
        f"• 累计研发：{total_pulls} 抽",
        f"• 获得 S/6★：{s_count} 个（综合出率 {s_rate}%）",
        f"• 获得 A/5★：{a_count} 个",
        f"• 平均 S 抽数：{avg_s} 抽",
    ]
    latest_s = stats["latest_s"] if "latest_s" in stats and isinstance(stats["latest_s"], list) else []
    if latest_s:
        lines.append("\n最近出货记录：")
        for item in latest_s:
            if isinstance(item, dict):
                up_tag = " [UP]" if ("is_up" in item and item["is_up"]) else ""
                name_str = item["name"] if "name" in item else "未知"
                pity_str = item["pity_count"] if "pity_count" in item else "?"
                lines.append(f"  - {name_str}{up_tag} (第 {pity_str} 抽)")

    await bot.send("\n".join(lines), at_sender)


@scheduler.scheduled_job("cron", hour=4, minute=0)
async def _scheduled_sync_pools() -> None:
    """每日凌晨 4 点定时同步官方卡池公告"""
    logger.info("[战双·模拟抽卡] 正在执行每日卡池自动同步...")
    try:
        updated = await update_current_pools()
        if updated:
            # reload 已由 update_current_pools 内部完成，这里不再重复读盘
            logger.info("[战双·模拟抽卡] 每日卡池自动同步成功")
        else:
            logger.info("[战双·模拟抽卡] 每日卡池检查完成，暂无更新")
    # JSON 结构变化会抛 KeyError/TypeError，漏掉就等于定时任务天天静默崩
    except (HTTPError, OSError, ValueError, KeyError, TypeError) as e:
        logger.error(f"[战双·模拟抽卡] 每日卡池自动同步异常: {e}")


@sv_gacha.on_fullmatch(("模拟抽卡帮助", "战双模拟抽卡帮助", "战双抽卡帮助"), block=True)
async def send_gacha_help(bot: Bot, ev: Event) -> None:
    pm_val = ev.user_pm if ev.user_pm is not None else 6
    await bot.send_option(await get_help(pm_val), [])
