"""战双模拟抽卡 - 核心抽卡逻辑

规则对齐官方研发说明：
- 主题活动角色 / 命运主题活动角色：S 级占 100% 为所选 UP（主题 0.5% 概率、60 抽保底；
  命运 1.5% 概率、每轮在 80~100 抽之间随机一个保底值，出 S 后重新随机）。
- 狙击武器研发：6 星 5%、30 抽保底、占 6 星出率 80%、歪了触发校准系统（下个 6 星必为 UP）。
- 辅助机狙击：S 级 5.82%、20 抽保底、占 S 级出率 80%，无校准系统
  （版本新辅助机上线期间为 100%）。
- 每 10 抽必出次级稀有度（A 级角色 / 5 星武器 / A 级辅助机）。
"""

import random
from typing import TypedDict


class GachaItem(TypedDict, total=False):
    name: str
    mainIcon: str
    shardsIcon: str
    figure: str
    # 联动角色官方宣传图（卡池选择图联动卡优先使用）
    promo: str


class GachaResult(TypedDict):
    name: str
    level: int
    category: str
    icon: str
    figure: str
    amount: int
    is_up: bool
    pity_count: int
    shards_icon: str
    position: int


def _roll_memory_position() -> int:
    """意识随机 1~6 号位置，在抽卡时定死，避免同批多图渲染出不同位置"""
    return random.randint(1, 6)


class PityData(TypedDict):
    current_count: int
    sub_count: int
    guaranteed_up: bool
    total_count: int
    up_count: int
    since_up: int
    # 命运池本轮保底目标（80~100 随机），0 表示本轮尚未抽取目标
    fate_target: int


class PoolData(TypedDict, total=False):
    id: str
    name: str
    type: str
    target: str
    total: int
    weights: dict[str, float]
    up_s: list[str]
    up_w6: list[str]
    up_rate_s: float
    up_rate_w6: float
    # 是否启用校准系统（歪了之后下个最高稀有度必为 UP）
    calibration: bool


class VersionData(TypedDict, total=False):
    name: str
    icon: str
    role: str
    weapon: str
    support: str
    rerun: bool


class GachaData(TypedDict):
    characters: dict[str, list[GachaItem]]
    weapons: dict[str, list[GachaItem]]
    materials: dict[str, list[GachaItem]]
    support: dict[str, list[GachaItem]]
    versions: list[VersionData]
    standard_s: list[str]


def empty_pity() -> PityData:
    return PityData(
        current_count=0,
        sub_count=0,
        guaranteed_up=False,
        total_count=0,
        up_count=0,
        since_up=0,
        fate_target=0,
    )


def _weighted_choice(weights: list[tuple[str, float]]) -> str:
    if not weights:
        return ""
    total = sum(weight for _, weight in weights)
    if total <= 0:
        # 权重配置异常（全 0 或负值）时返回空串，让调用方走兜底分支而不是误中首个档
        return ""
    roll = random.random() * total
    upto = 0.0
    for name, weight in weights:
        upto += weight
        if roll <= upto:
            return name
    return weights[-1][0]


def _item_str(item: GachaItem, key: str) -> str:
    if key in item:
        val = item[key]
        if isinstance(val, str):
            return val
    return ""


class GachaService:
    """战双抽卡核心服务"""

    def _pick(self, items: list[GachaItem]) -> GachaItem | None:
        return random.choice(items) if items else None

    def _make_result(
        self,
        item: GachaItem | None,
        level: int,
        category: str,
        is_up: bool,
        pity_count: int,
        use_shards: bool = False,
        amount: int = 1,
        position: int = 0,
    ) -> GachaResult:
        if item is None:
            return GachaResult(
                name="未知",
                level=level,
                category=category,
                icon="",
                figure="",
                amount=amount,
                is_up=is_up,
                pity_count=pity_count,
                shards_icon="",
                position=position,
            )
        name = _item_str(item, "name") or "未知"
        shards_icon = _item_str(item, "shardsIcon")
        main_icon = _item_str(item, "mainIcon")
        figure = "" if category == "fragment" else _item_str(item, "figure")

        if use_shards:
            icon = shards_icon or main_icon
        else:
            icon = main_icon or shards_icon

        return GachaResult(
            name=name,
            level=level,
            category=category,
            icon=icon,
            figure=figure,
            amount=amount,
            is_up=is_up,
            pity_count=pity_count,
            shards_icon=shards_icon,
            position=position,
        )

    def _pick_up(
        self,
        up_items: list[GachaItem],
        fallback_items: list[GachaItem],
        up_rate: float,
        guaranteed_up: bool,
        calibration: bool = True,
    ) -> tuple[GachaItem | None, bool, bool]:
        """按概率抽取 UP 或非 UP 物品，返回 (item, is_up, next_guaranteed_up)。

        官方规则：
        - 出最高稀有度时先判定 UP 占比（如武器 80%）；命中 UP 后清除大保底。
        - 未命中时从「非 UP」池中随机，不再包含 UP 本体，避免歪回 UP 还记成歪。
        - 仅当该池启用校准系统（calibration=True）时，歪了才把下个最高稀有度设为必 UP；
          辅助机池没有校准系统，歪了就是歪了。
        """
        if up_items and (guaranteed_up or random.random() * 100.0 < up_rate):
            return random.choice(up_items), True, False
        up_names = {_item_str(item, "name") for item in up_items}
        fallback_pool = [item for item in fallback_items if _item_str(item, "name") not in up_names]
        if not fallback_pool:
            fallback_pool = fallback_items
        chosen = random.choice(fallback_pool) if fallback_pool else None
        if not up_items:
            # up_items 为空（未配置 UP）时不清除既有大保底
            next_guaranteed = guaranteed_up
        elif calibration:
            next_guaranteed = True
        else:
            next_guaranteed = False
        return chosen, False, next_guaranteed

    def perform_draw(
        self,
        pool: PoolData,
        data: GachaData,
        pity: PityData,
        count: int = 10,
    ) -> list[GachaResult]:
        pool_type = pool["type"] if "type" in pool else ""
        if pool_type.startswith("weapon"):
            results = self._draw_weapon(pool, data, pity, count)
        elif pool_type == "support_unit":
            results = self._draw_support(pool, data, pity, count)
        else:
            results = self._draw_char(pool, data, pity, count)
        pity["total_count"] += count
        # UP 记录：每抽 +1，抽出 6★ UP 时累计次数并归零重计
        for result in results:
            pity["since_up"] += 1
            if result["is_up"] and result["level"] >= 6:
                pity["up_count"] += 1
                pity["since_up"] = 0
        return results

    def _draw_char(
        self,
        pool: PoolData,
        data: GachaData,
        pity: PityData,
        count: int,
    ) -> list[GachaResult]:
        results: list[GachaResult] = []
        characters = data["characters"]
        materials = data["materials"]
        weights = pool["weights"] if "weights" in pool else {}
        current = pity["current_count"]
        sub = pity["sub_count"]
        guaranteed_up = pity["guaranteed_up"]
        fate_target = pity["fate_target"]

        a_list = characters["A"] if "A" in characters else []
        b_list = characters["B"] if "B" in characters else []
        s_list = characters["S"] if "S" in characters else []
        a_len = len(a_list)
        b_len = len(b_list)
        ab_total = weights["AB"] if "AB" in weights else 0.0
        a_weight = ab_total * a_len / (a_len + b_len) if (a_len + b_len) > 0 else 0.0
        b_weight = ab_total * b_len / (a_len + b_len) if (a_len + b_len) > 0 else 0.0

        base_s_weight = weights["S"] if "S" in weights else 0.5
        types = [
            ("S", base_s_weight),
            ("A", a_weight),
            ("B", b_weight),
            ("fragment", weights["fragment"] if "fragment" in weights else 0.0),
            ("memory", weights["memory"] if "memory" in weights else 0.0),
            ("overclock", weights["overclock"] if "overclock" in weights else 0.0),
            ("exp", weights["exp"] if "exp" in weights else 0.0),
            ("cogs", weights["cogs"] if "cogs" in weights else 0.0),
        ]

        pool_type = pool["type"] if "type" in pool else ""
        # char_fate / char_collab_fate 均为命运池：每轮 80~100 随机保底，S 基础 1.5%
        is_fate = pool_type.endswith("_fate")
        is_standard = pool_type == "char_standard"
        calibration = bool(pool["calibration"]) if "calibration" in pool else False
        # 命运池的硬上限是 100（本轮目标在 80~100 间随机）；其他池为固定保底
        pity_s = pool["total"] if "total" in pool else (100 if is_fate else 60)
        pity_a = 10
        up_rate_s = pool["up_rate_s"] if "up_rate_s" in pool else 100.0
        up_s = pool["up_s"] if "up_s" in pool else []

        standard_names = set(data["standard_s"]) if "standard_s" in data else set()
        standard_items = [item for item in s_list if _item_str(item, "name") in standard_names] or s_list
        up_items = [item for item in s_list if _item_str(item, "name") in up_s]
        # 无校准系统的池子不继承历史遗留的大保底状态
        effective_guaranteed = guaranteed_up if calibration else False

        for _ in range(count):
            if is_fate and fate_target <= 0:
                # 官方命运池：每轮出 S 后在 80~100 之间随机一个保底次数
                fate_target = random.randint(80, min(100, pity_s)) if pity_s >= 80 else pity_s
            current += 1
            sub += 1
            hard_pity = fate_target if is_fate else pity_s

            # 最高稀有度硬保底检查（优先于随机）
            if current >= hard_pity:
                if is_standard:
                    item = self._pick(standard_items)
                    is_up = False
                else:
                    item, is_up, guaranteed_up = self._pick_up(
                        up_items, standard_items, up_rate_s, effective_guaranteed, calibration
                    )
                    effective_guaranteed = guaranteed_up
                results.append(self._make_result(item, 6, "character", is_up, current))
                current = 0
                sub = 0
                fate_target = 0
                continue

            prize_type = _weighted_choice(types)

            # 自然抽中 S 级
            if prize_type == "S":
                if is_standard:
                    item = self._pick(standard_items)
                    is_up = False
                else:
                    item, is_up, guaranteed_up = self._pick_up(
                        up_items, standard_items, up_rate_s, effective_guaranteed, calibration
                    )
                    effective_guaranteed = guaranteed_up
                results.append(self._make_result(item, 6, "character", is_up, current))
                current = 0
                sub = 0
                fate_target = 0
                continue

            # 未出S时检查 A 级次级保底
            if sub >= pity_a or prize_type == "A":
                item = self._pick(a_list)
                results.append(self._make_result(item, 5, "character", False, sub))
                sub = 0
                continue

            if prize_type == "B":
                item = self._pick(b_list)
                results.append(self._make_result(item, 4, "character", False, 0))
                # B 级角色不重置 A 级保底 sub 计数
            elif prize_type == "fragment":
                s_shards = [it for it in s_list if _item_str(it, "shardsIcon")]
                a_shards = [it for it in a_list if _item_str(it, "shardsIcon")]
                b_shards = [it for it in b_list if _item_str(it, "shardsIcon")]
                roll_val = random.random()
                if roll_val < 0.2 and s_shards:
                    item = self._pick(s_shards)
                elif roll_val < 0.6 and a_shards:
                    item = self._pick(a_shards)
                else:
                    item = self._pick(b_shards or a_shards or s_list)
                res = self._make_result(item, 4, "fragment", False, 0, use_shards=True, amount=2)
                res["figure"] = ""
                res["name"] = f"{res['name']}碎片×2"
                results.append(res)
            elif prize_type == "memory":
                mem_list = materials["memories4"] if "memories4" in materials else []
                item = self._pick(mem_list)
                position = _roll_memory_position() if item is not None and _item_str(item, "figure") else 0
                results.append(self._make_result(item, 4, "material", False, 0, position=position))
            elif prize_type == "overclock":
                oc_list = materials["overClock"] if "overClock" in materials else []
                item = self._pick(oc_list)
                lvl = 3 if item is not None and "初" in _item_str(item, "name") else 4
                results.append(self._make_result(item, lvl, "material", False, 0))
            elif prize_type == "exp":
                exp_list = materials["expPods"] if "expPods" in materials else []
                item = self._pick(exp_list)
                results.append(self._make_result(item, 4, "material", False, 0))
            else:
                cogs_list = materials["cogs"] if "cogs" in materials else []
                item = self._pick(cogs_list)
                results.append(self._make_result(item, 4, "material", False, 0))

        pity["current_count"] = current
        pity["sub_count"] = sub
        pity["guaranteed_up"] = effective_guaranteed
        pity["fate_target"] = fate_target
        return results

    def _draw_support(
        self,
        pool: PoolData,
        data: GachaData,
        pity: PityData,
        count: int,
    ) -> list[GachaResult]:
        results: list[GachaResult] = []
        support = data["support"]
        materials = data["materials"]
        weights = pool["weights"] if "weights" in pool else {}
        current = pity["current_count"]
        sub = pity["sub_count"]
        guaranteed_up = pity["guaranteed_up"]

        types = [
            ("S", weights["S"] if "S" in weights else 0.0),
            ("A", weights["A"] if "A" in weights else 0.0),
            ("exp", weights["exp"] if "exp" in weights else 0.0),
            ("overclock", weights["overclock"] if "overclock" in weights else 0.0),
            ("skill", weights["skill"] if "skill" in weights else 0.0),
            ("fragment", weights["fragment"] if "fragment" in weights else 0.0),
            ("cogs", weights["cogs"] if "cogs" in weights else 0.0),
        ]
        pity_s = pool["total"] if "total" in pool else 20
        pity_a = 10
        # UP 率从卡池配置读取，缺省时回退到 80
        up_rate_s = pool["up_rate_s"] if "up_rate_s" in pool else 80.0
        calibration = bool(pool["calibration"]) if "calibration" in pool else False
        s_items = support["S"] if "S" in support else []
        a_items = support["A"] if "A" in support else []
        up_s = pool["up_s"] if "up_s" in pool else []
        up_s_items = [entry for entry in s_items if _item_str(entry, "name") in up_s]
        effective_guaranteed = guaranteed_up if calibration else False

        for _ in range(count):
            current += 1
            sub += 1

            # S级保底判定
            if current >= pity_s:
                item, is_up, guaranteed_up = self._pick_up(
                    up_s_items, s_items, up_rate_s, effective_guaranteed, calibration
                )
                effective_guaranteed = guaranteed_up
                results.append(self._make_result(item, 6, "support", is_up, current))
                current = 0
                sub = 0
                continue

            prize_type = _weighted_choice(types)

            # 自然出 S 级
            if prize_type == "S":
                item, is_up, guaranteed_up = self._pick_up(
                    up_s_items, s_items, up_rate_s, effective_guaranteed, calibration
                )
                effective_guaranteed = guaranteed_up
                results.append(self._make_result(item, 6, "support", is_up, current))
                current = 0
                sub = 0
                continue

            # 次级 A 级保底或自然出 A
            if sub >= pity_a or prize_type == "A":
                item = self._pick(a_items)
                results.append(self._make_result(item, 5, "support", False, sub))
                sub = 0
                continue

            if prize_type == "exp":
                exp_list = support["exp"] if "exp" in support else []
                item = self._pick(exp_list)
                lvl = 3 if item is not None and "小" in _item_str(item, "name") else 4
                results.append(self._make_result(item, lvl, "material", False, 0))
            elif prize_type == "overclock":
                oc_list = support["overClock"] if "overClock" in support else []
                item = self._pick(oc_list)
                lvl = 3 if item is not None and "小" in _item_str(item, "name") else 4
                results.append(self._make_result(item, lvl, "material", False, 0))
            elif prize_type == "skill":
                skill_list = support["skill"] if "skill" in support else []
                item = self._pick(skill_list)
                results.append(self._make_result(item, 4, "material", False, 0))
            elif prize_type == "fragment":
                s_shards = [it for it in s_items if _item_str(it, "shardsIcon")]
                a_shards = [it for it in a_items if _item_str(it, "shardsIcon")]
                if random.random() < 0.5 and s_shards:
                    item = self._pick(s_shards)
                else:
                    item = self._pick(a_shards or s_items)
                res = self._make_result(item, 4, "fragment", False, 0, use_shards=True, amount=2)
                res["figure"] = ""
                res["name"] = f"支援架构零件-{res['name']}"
                results.append(res)
            else:
                cogs_list = materials["cogs"] if "cogs" in materials else []
                item = self._pick(cogs_list)
                results.append(self._make_result(item, 4, "material", False, 0))

        pity["current_count"] = current
        pity["sub_count"] = sub
        pity["guaranteed_up"] = effective_guaranteed
        return results

    def _draw_weapon(
        self,
        pool: PoolData,
        data: GachaData,
        pity: PityData,
        count: int,
    ) -> list[GachaResult]:
        results: list[GachaResult] = []
        weapons = data["weapons"]
        materials = data["materials"]
        weights = pool["weights"] if "weights" in pool else {}
        current = pity["current_count"]
        sub = pity["sub_count"]
        guaranteed_up = pity["guaranteed_up"]

        types = [
            ("6", weights["6"] if "6" in weights else 0.0),
            ("5", weights["5"] if "5" in weights else 0.0),
            ("4", weights["4"] if "4" in weights else 0.0),
            ("3", weights["3"] if "3" in weights else 0.0),
            ("overclock", weights["overclock"] if "overclock" in weights else 0.0),
            ("cogs", weights["cogs"] if "cogs" in weights else 0.0),
        ]
        pity_6 = pool["total"] if "total" in pool else 30
        pity_5 = 10
        up_rate_w6 = pool["up_rate_w6"] if "up_rate_w6" in pool else 80.0
        calibration = bool(pool["calibration"]) if "calibration" in pool else True
        up_w6 = pool["up_w6"] if "up_w6" in pool else []
        w6_items = weapons["6"] if "6" in weapons else []
        w5_items = weapons["5"] if "5" in weapons else []
        w4_items = weapons["4"] if "4" in weapons else []
        w3_items = weapons["3"] if "3" in weapons else []
        w6_up_items = [item for item in w6_items if _item_str(item, "name") in up_w6]
        effective_guaranteed = guaranteed_up if calibration else False

        for _ in range(count):
            current += 1
            sub += 1

            # 6星保底检查
            if current >= pity_6:
                item, is_up, guaranteed_up = self._pick_up(
                    w6_up_items, w6_items, up_rate_w6, effective_guaranteed, calibration
                )
                effective_guaranteed = guaranteed_up
                results.append(self._make_result(item, 6, "weapon", is_up, current))
                current = 0
                sub = 0
                continue

            prize_type = _weighted_choice(types)

            # 自然抽中 6星
            if prize_type == "6":
                item, is_up, guaranteed_up = self._pick_up(
                    w6_up_items, w6_items, up_rate_w6, effective_guaranteed, calibration
                )
                effective_guaranteed = guaranteed_up
                results.append(self._make_result(item, 6, "weapon", is_up, current))
                current = 0
                sub = 0
                continue

            # 5星次级保底检查或自然抽中 5星
            if sub >= pity_5 or prize_type == "5":
                item = self._pick(w5_items)
                results.append(self._make_result(item, 5, "weapon", False, sub))
                sub = 0
                continue

            if prize_type == "4":
                item = self._pick(w4_items)
                results.append(self._make_result(item, 4, "weapon", False, 0))
            elif prize_type == "3":
                item = self._pick(w3_items)
                results.append(self._make_result(item, 3, "weapon", False, 0))
            elif prize_type == "overclock":
                oc_list = materials["overClock"] if "overClock" in materials else []
                item = self._pick(oc_list)
                results.append(self._make_result(item, 4, "material", False, 0))
            else:
                cogs_list = materials["cogs"] if "cogs" in materials else []
                item = self._pick(cogs_list)
                results.append(self._make_result(item, 4, "material", False, 0))

        pity["current_count"] = current
        pity["sub_count"] = sub
        pity["guaranteed_up"] = effective_guaranteed
        return results


gacha_service = GachaService()
