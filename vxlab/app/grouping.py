"""Multicast-group trial solver for pending VNIs (standard library only).

The model deliberately follows the operator-facing rule:

* an existing VNI keeps the multicast group it already uses;
* a group's receive scope is the *union* of the members of every VNI in it;
* a broadcast frame of a VNI is delivered to every VTEP in that scope except
  the VNI's own sender;
* every delivery consumes the receiver's bandwidth, even when the receiver is
  not a member of the frame's VNI.

The solver enumerates every assignment of the pending VNIs to the available
groups (4**N, N <= 8), keeps only assignments that fit every VTEP's receive
cap, and minimises the total rate delivered to VTEPs that do not belong to the
frame's VNI.  Existing-VNI traffic is part of that total, so adding a member to
an existing group also increases the old VNIs' cross traffic in the
calculation.  Note that the objective counts *every* non-member delivery:
existing VNIs' traffic is included even when the operator has not changed their
groups, because "发往非本 VNI 成员的总速率" is a property of the whole plan.

The module is intentionally free of Flask; ``app.py`` only validates the HTTP
shape and supplies the actual-attachment membership of the selected step.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from itertools import product
from typing import Any

from engine import normalize_vni

MAX_GROUPS = 4
MAX_NEW_VNIS = 8
MAX_MBPS = 1_000_000
_MBPS_RE = re.compile(r"[0-9]+")
_MAX_GROUP_NAME = 64


class GroupingInputError(ValueError):
    """Raised for a user-visible validation error (HTTP 400)."""


@dataclass(frozen=True)
class VniSpec:
    vni: int
    members: frozenset[str]
    sender: str
    rate: int
    group: str | None
    kind: str  # "existing" | "new"


@dataclass(frozen=True)
class GroupingProblem:
    groups: tuple[str, ...]
    vtep_ids: tuple[str, ...]
    caps: dict[str, int]
    existing: tuple[VniSpec, ...]
    new: tuple[VniSpec, ...]


# ---------------------------------------------------------------------------
# request validation
# ---------------------------------------------------------------------------

def _mbps(value: Any, field: str) -> int:
    """Accept a JSON integer or a string of digits; reject floats/negatives."""
    if isinstance(value, bool):
        raise GroupingInputError(f"{field} 必须是非负整数（Mbps）")
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and _MBPS_RE.fullmatch(value.strip()):
        number = int(value.strip())
    else:
        raise GroupingInputError(f"{field} 必须是非负整数（Mbps），不能带小数")
    if not 0 <= number <= MAX_MBPS:
        raise GroupingInputError(f"{field} 必须在 0..{MAX_MBPS} Mbps 之间")
    return number


def _groups(payload: dict[str, Any]) -> tuple[str, ...]:
    raw = payload.get("groups")
    if not isinstance(raw, list):
        raise GroupingInputError("groups 必须是数组")
    if not 1 <= len(raw) <= MAX_GROUPS:
        raise GroupingInputError(f"可用组数量必须为 1..{MAX_GROUPS}")
    seen: set[str] = set()
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise GroupingInputError("组标识必须是字符串")
        name = item.strip()
        if not name:
            raise GroupingInputError("组标识不能为空（不用的组请从请求中移除）")
        if len(name) > _MAX_GROUP_NAME:
            raise GroupingInputError(f"组标识最长 {_MAX_GROUP_NAME} 个字符")
        if name in seen:
            raise GroupingInputError(f"组标识重复：{name}")
        seen.add(name)
        out.append(name)
    return tuple(out)


def _caps(payload: dict[str, Any], vtep_ids: tuple[str, ...]) -> dict[str, int]:
    raw = payload.get("caps")
    if not isinstance(raw, dict):
        raise GroupingInputError("caps 必须是对象：{VTEP: 整数 Mbps}")
    missing = [v for v in vtep_ids if v not in raw]
    if missing:
        raise GroupingInputError("缺少 VTEP 接收上限：" + "、".join(missing))
    extra = [k for k in raw if k not in vtep_ids]
    if extra:
        raise GroupingInputError("未知 VTEP 上限：" + "、".join(str(k) for k in extra))
    return {v: _mbps(raw[v], f"{v} 的接收上限") for v in vtep_ids}


def _members(raw: Any, vtep_ids: tuple[str, ...], field: str) -> frozenset[str]:
    if not isinstance(raw, list):
        raise GroupingInputError(f"{field} 成员必须是数组")
    members: set[str] = set()
    for item in raw:
        if not isinstance(item, str) or item not in vtep_ids:
            raise GroupingInputError(f"{field} 含未知 VTEP：{item}")
        members.add(item)
    if not members:
        raise GroupingInputError(f"{field} 至少需要一个成员 VTEP")
    return frozenset(members)


def _sender(raw: Any, members: frozenset[str], field: str) -> str:
    if not isinstance(raw, str) or raw not in members:
        raise GroupingInputError(f"{field} 的发端必须是本 VNI 的成员")
    return raw


def _vni_key(raw: Any, field: str) -> int:
    try:
        return normalize_vni(raw)
    except ValueError as exc:
        raise GroupingInputError(f"{field}：{exc}") from exc


def parse_grouping_payload(
    payload: Any,
    existing_members: dict[int, set[str]],
    vtep_ids: list[str],
) -> GroupingProblem:
    """Build a normalized problem.

    ``existing_members`` is authoritative: the API derives it from the selected
    step's actual attachment table, so the browser cannot silently invent or
    alter an existing VNI's members.
    """
    if not isinstance(payload, dict):
        raise GroupingInputError("请求体必须是 JSON 对象")

    groups = _groups(payload)
    vteps = tuple(vtep_ids)
    caps = _caps(payload, vteps)

    raw_existing = payload.get("existing")
    if not isinstance(raw_existing, list):
        raise GroupingInputError("existing 必须是数组")
    configs: dict[int, dict[str, Any]] = {}
    for item in raw_existing:
        if not isinstance(item, dict):
            raise GroupingInputError("existing 的每一项必须是对象")
        vni = _vni_key(item.get("vni"), "已有 VNI")
        if vni in configs:
            raise GroupingInputError(f"已有 VNI {vni} 配置重复")
        configs[vni] = item

    missing = sorted(set(existing_members) - set(configs))
    if missing:
        raise GroupingInputError(
            "当前步骤实际接入表中的已有 VNI 缺少配置："
            + "、".join(str(v) for v in missing)
        )
    extra = sorted(set(configs) - set(existing_members))
    if extra:
        raise GroupingInputError(
            "以下 VNI 在当前步骤没有实际接入，不能作为已有 VNI："
            + "、".join(str(v) for v in extra)
        )

    existing_specs: list[VniSpec] = []
    for vni in sorted(existing_members):
        item = configs[vni]
        group = item.get("group")
        if not isinstance(group, str) or group not in groups:
            raise GroupingInputError(f"已有 VNI {vni} 的原组必须是可用组之一")
        members = frozenset(existing_members[vni])
        existing_specs.append(
            VniSpec(
                vni=vni,
                members=members,
                sender=_sender(item.get("sender"), members, f"已有 VNI {vni}"),
                rate=_mbps(item.get("rate"), f"已有 VNI {vni} 的广播速率"),
                group=group,
                kind="existing",
            )
        )

    raw_new = payload.get("new")
    if not isinstance(raw_new, list):
        raise GroupingInputError("new 必须是数组")
    if len(raw_new) > MAX_NEW_VNIS:
        raise GroupingInputError(f"待开通 VNI 最多 {MAX_NEW_VNIS} 个")

    seen_vnis = set(existing_members)
    new_specs: list[VniSpec] = []
    for index, item in enumerate(raw_new, 1):
        if not isinstance(item, dict):
            raise GroupingInputError(f"待开通 VNI 第 {index} 项必须是对象")
        vni = _vni_key(item.get("vni"), f"待开通 VNI 第 {index} 项")
        if vni in seen_vnis:
            raise GroupingInputError(f"VNI {vni} 在已有/待开通列表中重复")
        seen_vnis.add(vni)
        members = _members(item.get("members"), vteps, f"待开通 VNI {vni}")
        new_specs.append(
            VniSpec(
                vni=vni,
                members=members,
                sender=_sender(item.get("sender"), members, f"待开通 VNI {vni}"),
                rate=_mbps(item.get("rate"), f"待开通 VNI {vni} 的广播速率"),
                group=None,
                kind="new",
            )
        )

    return GroupingProblem(
        groups=groups,
        vtep_ids=vteps,
        caps=caps,
        existing=tuple(existing_specs),
        new=tuple(new_specs),
    )


# ---------------------------------------------------------------------------
# evaluation
# ---------------------------------------------------------------------------

def _evaluate(
    problem: GroupingProblem,
    assignment: tuple[int, ...],
    *,
    baseline: bool = False,
) -> dict[str, Any]:
    """Evaluate one group assignment.

    ``baseline=True`` excludes every pending VNI (used to show how much old
    traffic co-grouping adds).  Otherwise ``assignment`` gives the group index
    for each pending VNI, in payload order.
    """
    scopes = {group: set() for group in problem.groups}
    specs: list[tuple[VniSpec, str]] = []
    for spec in problem.existing:
        scopes[spec.group].update(spec.members)
        specs.append((spec, spec.group))
    if not baseline:
        for spec, group_index in zip(problem.new, assignment):
            group = problem.groups[group_index]
            scopes[group].update(spec.members)
            specs.append((spec, group))

    loads = {v: 0 for v in problem.vtep_ids}
    existing_loads = {v: 0 for v in problem.vtep_ids}
    new_loads = {v: 0 for v in problem.vtep_ids}
    own_by_vtep = {v: 0 for v in problem.vtep_ids}
    cross_by_vtep = {v: 0 for v in problem.vtep_ids}
    group_vnis = {group: [] for group in problem.groups}
    vni_rows: list[dict[str, Any]] = []
    total_cross = 0
    existing_cross = 0
    new_cross = 0

    for spec, group in specs:
        scope = scopes[group]
        receivers = scope - {spec.sender}
        own = receivers & spec.members
        cross = receivers - spec.members
        cross_rate = len(cross) * spec.rate
        own_rate = len(own) * spec.rate
        total_cross += cross_rate
        if spec.kind == "existing":
            existing_cross += cross_rate
        else:
            new_cross += cross_rate
        for vtep in receivers:
            loads[vtep] += spec.rate
            own_by_vtep[vtep] += spec.rate if vtep in own else 0
            cross_by_vtep[vtep] += spec.rate if vtep in cross else 0
            if spec.kind == "existing":
                existing_loads[vtep] += spec.rate
            else:
                new_loads[vtep] += spec.rate
        group_vnis[group].append(spec.vni)
        vni_rows.append(
            {
                "vni": spec.vni,
                "kind": spec.kind,
                "group": group,
                "members": _ordered(spec.members, problem.vtep_ids),
                "sender": spec.sender,
                "rate": spec.rate,
                "receivers": _ordered(receivers, problem.vtep_ids),
                "own_receivers": _ordered(own, problem.vtep_ids),
                "cross_receivers": _ordered(cross, problem.vtep_ids),
                "own_rate": own_rate,
                "cross_rate": cross_rate,
            }
        )

    group_rows = []
    for group in problem.groups:
        group_rows.append(
            {
                "group": group,
                "scope": _ordered(scopes[group], problem.vtep_ids),
                "vnis": sorted(group_vnis[group]),
                "existing_vnis": sorted(
                    spec.vni
                    for spec, assigned in specs
                    if spec.kind == "existing" and assigned == group
                ),
                "new_vnis": sorted(
                    spec.vni
                    for spec, assigned in specs
                    if spec.kind == "new" and assigned == group
                ),
            }
        )

    return {
        "loads": loads,
        "existing_loads": existing_loads,
        "new_loads": new_loads,
        "own_by_vtep": own_by_vtep,
        "cross_by_vtep": cross_by_vtep,
        "total_cross": total_cross,
        "existing_cross": existing_cross,
        "new_cross": new_cross,
        "vni_rows": vni_rows,
        "group_rows": group_rows,
    }


def _ordered(values: set[str] | frozenset[str], vtep_ids: tuple[str, ...]) -> list[str]:
    return [v for v in vtep_ids if v in values]


# ---------------------------------------------------------------------------
# solve
# ---------------------------------------------------------------------------

def solve(problem: GroupingProblem) -> dict[str, Any]:
    """Brute-force all assignments and return a deterministic optimum."""
    baseline = _evaluate(problem, (), baseline=True)
    combinations = len(problem.groups) ** len(problem.new)
    min_loads: dict[str, int | None] = {v: None for v in problem.vtep_ids}
    best: tuple[tuple[int, ...], dict[str, Any]] | None = None
    best_key: tuple[Any, ...] | None = None

    for assignment in product(range(len(problem.groups)), repeat=len(problem.new)):
        stats = _evaluate(problem, assignment)
        for vtep in problem.vtep_ids:
            current = min_loads[vtep]
            if current is None or stats["loads"][vtep] < current:
                min_loads[vtep] = stats["loads"][vtep]
        if all(stats["loads"][vtep] <= problem.caps[vtep] for vtep in problem.vtep_ids):
            # Ties are broken deterministically by the assignment tuple, which
            # corresponds to the group order shown in the UI.
            key = (stats["total_cross"], assignment)
            if best_key is None or key < best_key:
                best_key = key
                best = (assignment, stats)

    if best is None:
        return _infeasible_result(problem, baseline, min_loads, combinations)

    assignment, stats = best
    vtep_rows = []
    for vtep in problem.vtep_ids:
        load = stats["loads"][vtep]
        cap = problem.caps[vtep]
        vtep_rows.append(
            {
                "id": vtep,
                "cap": cap,
                "load": load,
                "own": stats["own_by_vtep"][vtep],
                "cross": stats["cross_by_vtep"][vtep],
                "existing_load": stats["existing_loads"][vtep],
                "new_load": stats["new_loads"][vtep],
                "baseline_load": baseline["loads"][vtep],
                "headroom": cap - load,
                "utilization_pct": (
                    round(load * 100 / cap, 1) if cap else (0.0 if load == 0 else None)
                ),
            }
        )

    group_rows = []
    for row in stats["group_rows"]:
        group_rows.append(
            {
                "group": row["group"],
                "scope": row["scope"],
                "vnis": row["vnis"],
                "existing_vnis": row["existing_vnis"],
                "new_vnis": row["new_vnis"],
            }
        )

    return {
        "feasible": True,
        "assignment": [
            {"vni": spec.vni, "group": problem.groups[index]}
            for spec, index in zip(problem.new, assignment)
        ],
        "groups": group_rows,
        "vnis": stats["vni_rows"],
        "vteps": vtep_rows,
        "summary": {
            "total_cross_mbps": stats["total_cross"],
            "existing_cross_mbps": stats["existing_cross"],
            "new_cross_mbps": stats["new_cross"],
            "baseline_existing_cross_mbps": baseline["total_cross"],
            "co_group_extra_cross_mbps": stats["existing_cross"] - baseline["total_cross"],
            "total_received_mbps": sum(stats["loads"].values()),
            "combinations_checked": combinations,
        },
    }


def _infeasible_result(
    problem: GroupingProblem,
    baseline: dict[str, Any],
    min_loads: dict[str, int | None],
    combinations: int,
) -> dict[str, Any]:
    """Explain why no safe plan exists; deliberately returns no assignment."""
    vtep_rows = []
    conflicts = []
    for vtep in problem.vtep_ids:
        minimum = min_loads[vtep]
        cap = problem.caps[vtep]
        row = {
            "id": vtep,
            "cap": cap,
            "min_possible_load": minimum,
            "baseline_load": baseline["loads"][vtep],
            "over_by": max(0, minimum - cap),
        }
        vtep_rows.append(row)
        if minimum is not None and minimum > cap:
            conflicts.append(row)

    if conflicts:
        detail = "；".join(
            f"{row['id']} 最低也要接收 {row['min_possible_load']} Mbps，"
            f"超过上限 {row['cap']} Mbps"
            for row in conflicts
        )
        reason = f"无解：{detail}。任何分组方式都会让这些端点超限。"
    else:
        mins = "，".join(
            f"{row['id']} ≥ {row['min_possible_load']} Mbps"
            for row in vtep_rows
        )
        reason = (
            f"无解：已逐一核算 {combinations} 种分组组合，没有任何一套能让所有 "
            f"VTEP 同时不超限。各端单独可见的最低接收速率（{mins}）都不超过各自"
            "上限，但组接收范围是组内成员并集，多个 VNI 共组时会互相抬高流量，"
            "这些下限无法同时成立。"
        )

    return {
        "feasible": False,
        "reason": reason,
        "conflicts": conflicts,
        "vteps": vtep_rows,
        "summary": {
            "combinations_checked": combinations,
            "baseline_existing_cross_mbps": baseline["total_cross"],
        },
        "assignment": None,
    }
