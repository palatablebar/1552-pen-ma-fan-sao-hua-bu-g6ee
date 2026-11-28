"""联动试扫安排。

试扫推断复用当班冻结的特征版本、缺陷树桩模型和独立校准：
动作只替换联动量测，再走同一条 ``numeric_fields → predict_one → check_point``
链路，因此训练与试扫特征完全一致，输出可对账的校准缺陷上沿。
"""

from collections import Counter, defaultdict
from dataclasses import replace
from math import isfinite

from ..print_quality_terms.contracts import RAW_KEYS
from ..print_quality_terms import joint as joint
from ..print_quality_terms.service import numeric_fields
from ..defect_stumps.service import predict_one
from ..rescan_quality.service import check_point
from .contracts import (
    MISSING_MEASURE,
    OUTSIDE_TRAINING,
    PAUSED_LOT,
    TrialOption,
    TrialPlan,
    TrialSelection,
    UPPER_NOT_LOWERED,
    ZoneTrialLedger,
)

# 五个联动动作模拟器，试扫评估逐一过检（含缺测量的显式拒签）。
_ACTION_SIMULATORS = (
    joint.simulate_slow_rescan,
    joint.simulate_reset_reflection,
    joint.simulate_clean_ink_circuit,
    joint.simulate_trial_matte_film,
    joint.simulate_steady_print,
)


def _calibrated(vector, kernel, calibration):
    """同一模型与校准下的（估计，缺陷上沿）。"""
    assessment = check_point(predict_one(kernel, vector), calibration)
    return assessment.estimate, assessment.upper


def evaluate_options(vectors, job_states, kernel, calibration, feature_state):
    """逐单逐联动动作重算校准上沿，给出可签/拒签依据。

    与画布联动推演共用同一批动作模拟器，但试扫口径把"动作依赖缺测量"
    显式记为拒签，而不是在入口静默过滤。
    """
    catalogue = []
    for vector in vectors:
        state, _reason = job_states[vector.key]
        base_estimate, base_upper = _calibrated(vector, kernel, calibration)
        missing = frozenset(vector.missing)
        for simulator in _ACTION_SIMULATORS:
            action = simulator(vector.input_values, missing)
            if action is None:
                # 模拟器门控未通过：若依赖字段缺测，留一条显式拒签证据。
                touched = _simulator_fields(simulator)
                missing_fields = tuple(name for name in touched if name in missing)
                if not missing_fields:
                    continue
                catalogue.append(TrialOption(
                    key=vector.key, zone=vector.cohort,
                    action=_SIMULATOR_NAMES[simulator], work_units=0,
                    precondition='动作量测缺失，无法定量试扫',
                    base_estimate=base_estimate, revised_estimate=float('nan'),
                    base_upper=base_upper if base_upper is not None else float('nan'),
                    revised_upper=float('nan'), upper_drop=0.0,
                    changes=tuple((name, vector.input_values[RAW_KEYS.index(name)],
                                   float('nan')) for name in missing_fields),
                    outside=False, missing_fields=missing_fields,
                    rejected=True, reason=MISSING_MEASURE,
                ))
                continue
            touched = tuple(action.changes)
            missing_fields = tuple(name for name in touched if name in vector.missing)
            adjusted = tuple(action.changes[name][1] if name in action.changes else value
                             for name, value in zip(RAW_KEYS, vector.input_values, strict=True))
            normalized, measured, signals = numeric_fields(adjusted, feature_state)
            scenario = replace(vector, values=normalized, factors=measured,
                               input_values=adjusted, excursions=signals)
            revised_estimate, revised_upper = _calibrated(scenario, kernel, calibration)
            changes = tuple((name, action.changes[name][0], action.changes[name][1])
                            for name in touched)
            reject = None
            if state == '暂停':
                reject = PAUSED_LOT
            elif missing_fields:
                reject = MISSING_MEASURE
            elif signals:
                reject = OUTSIDE_TRAINING
            elif base_upper is None or revised_upper is None or not isfinite(base_upper) \
                    or not isfinite(revised_upper) or revised_upper >= base_upper:
                reject = UPPER_NOT_LOWERED
            upper_drop = (base_upper - revised_upper) if reject is None else 0.0
            catalogue.append(TrialOption(
                key=vector.key,
                zone=vector.cohort,
                action=action.case,
                work_units=action.work_units,
                precondition=action.notes,
                base_estimate=base_estimate,
                revised_estimate=revised_estimate,
                base_upper=base_upper if base_upper is not None else float('nan'),
                revised_upper=revised_upper if revised_upper is not None else float('nan'),
                upper_drop=upper_drop,
                changes=changes,
                outside=bool(signals),
                missing_fields=missing_fields,
                rejected=reject is not None,
                reason=reject,
            ))
    return tuple(catalogue)


_SIMULATOR_NAMES = {
    joint.simulate_slow_rescan: '低速补拍',
    joint.simulate_reset_reflection: '控光张力重置',
    joint.simulate_clean_ink_circuit: '换墨缩距',
    joint.simulate_trial_matte_film: '低反光胶片试印',
    joint.simulate_steady_print: '退喷距放慢节拍',
}

_SIMULATOR_FIELDS = {
    joint.simulate_slow_rescan: ('speed', 'frames'),
    joint.simulate_reset_reflection: ('film_tension', 'specular'),
    joint.simulate_clean_ink_circuit: ('head_gap', 'ink_age'),
    joint.simulate_trial_matte_film: ('specular', 'frames'),
    joint.simulate_steady_print: ('speed', 'head_gap'),
}


def _simulator_fields(simulator):
    return _SIMULATOR_FIELDS[simulator]


def _best_option_per_lot(catalogue):
    """每张单据只留上沿降幅最大的一种可签动作。"""
    best = {}
    for option in catalogue:
        if option.rejected:
            continue
        current = best.get(option.key)
        if current is None or (option.upper_drop, -option.work_units, option.action) > \
                (current.upper_drop, -current.work_units, current.action):
            best[option.key] = option
    return best


def _zone_choices(best):
    grouped = defaultdict(list)
    for option in best.values():
        grouped[option.zone].append(option)
    for zone in grouped:
        grouped[zone].sort(key=lambda o: (-o.upper_drop, o.work_units, o.key, o.action))
    return grouped


def plan_trial_scan(catalogue, dispatched_by_zone, capacity, group_quota):
    """按覆盖区数优先、再比全班上沿总降幅的词序目标选单。

    已派工位照常保留，试扫只占用全班与各区的结余额度；同批只试一种动作。
    """
    best = _best_option_per_lot(catalogue)
    grouped = _zone_choices(best)

    opening_global = capacity - sum(dispatched_by_zone.values())
    if opening_global < 0:
        raise ArithmeticError('已派工位超过本班额度')
    opening_zone = {zone: group_quota - used for zone, used in dispatched_by_zone.items()}
    for zone in grouped:
        opening_zone.setdefault(zone, group_quota)

    ordered_zones = tuple(sorted(grouped))
    picked_by_zone = _lexicographic_pick(ordered_zones, grouped, opening_global, opening_zone)

    selections = []
    zone_trial_cost = Counter()
    total_drop = 0.0
    global_before = opening_global
    zone_before = dict(opening_zone)
    for zone in ordered_zones:
        for option in picked_by_zone[zone]:
            cost = option.work_units
            selections.append(TrialSelection(
                key=option.key,
                zone=zone,
                action=option.action,
                work_units=cost,
                base_upper=option.base_upper,
                revised_upper=option.revised_upper,
                upper_drop=option.upper_drop,
                precondition=option.precondition,
                zone_budget_before=zone_before[zone],
                zone_budget_after=zone_before[zone] - cost,
                global_budget_before=global_before,
                global_budget_after=global_before - cost,
            ))
            zone_before[zone] -= cost
            global_before -= cost
            zone_trial_cost[zone] += cost
            total_drop += option.upper_drop

    selections.sort(key=lambda item: (item.zone, -item.upper_drop, item.key))
    ledgers = tuple(ZoneTrialLedger(
        zone=zone,
        dispatched_cost=dispatched_by_zone.get(zone, 0),
        group_quota=group_quota,
        opening_balance=opening_zone[zone],
        trial_cost=zone_trial_cost.get(zone, 0),
        closing_balance=opening_zone[zone] - zone_trial_cost.get(zone, 0),
    ) for zone in sorted(opening_zone))

    covered = sum(1 for zone in ordered_zones if picked_by_zone[zone])
    return TrialPlan(
        selections=tuple(selections),
        options=catalogue,
        zone_ledgers=ledgers,
        capacity=capacity,
        group_quota=group_quota,
        dispatched_total=sum(dispatched_by_zone.values()),
        opening_global_balance=opening_global,
        trial_total=sum(zone_trial_cost.values()),
        closing_global_balance=opening_global - sum(zone_trial_cost.values()),
        covered_zones=covered,
        total_upper_drop=total_drop,
    )


def _lexicographic_pick(ordered_zones, grouped, opening_global, opening_zone):
    """逐区 0/1 背包，词序最大化（覆盖区数，上沿总降幅，负用量）。

    前沿以 ``(已用额度, 覆盖区数)`` 为键，同键只保留总降幅最大的路径；
    降幅也相同则保留字典序更小的单据选择，保证结果可复算。
    """
    frontier = {(0, 0): (0.0, {})}
    for zone in ordered_zones:
        choices = grouped[zone]
        zone_budget = min(opening_zone[zone], opening_global)
        next_frontier = {}
        for (used, covered), (drop, path) in frontier.items():
            # 方案一：本区不安排试扫
            _offer(next_frontier, used, covered, drop, path, zone, ())
            # 方案二：在区结余内枚举本区的任意单据子集（每单最多一种动作）
            for cost, added_drop, picked in _zone_subsets(choices, zone_budget):
                if used + cost > opening_global:
                    continue
                _offer(next_frontier, used + cost, covered + 1,
                       drop + added_drop, path, zone, picked)
        frontier = next_frontier
    _key, (_drop, best_path) = max(
        frontier.items(),
        key=lambda item: (item[0][1], item[1][0], -item[0][0],
                          tuple(sorted(o.key for picks in item[1][1].values() for o in picks))),
    )
    return {zone: best_path.get(zone, ()) for zone in ordered_zones}


def _offer(frontier, used, covered, drop, path, zone, picked):
    key = (used, covered)
    signature = tuple(option.key for option in picked)
    incumbent = frontier.get(key)
    if incumbent is None:
        frontier[key] = (drop, {**path, zone: picked})
        return
    old_drop, old_path = incumbent
    old_signature = tuple(option.key for option in old_path.get(zone, ()))
    if drop > old_drop or (drop == old_drop and signature < old_signature):
        frontier[key] = (drop, {**path, zone: picked})


def _zone_subsets(choices, budget):
    """区内 0/1 背包：返回预算内的（用量，降幅，选中动作）非空子集。

    每个用量只保留降幅最大的组合；同降幅保留单号字典序更小的组合，
    既不丢最优解，也避免子集数随单据数组合爆炸。
    """
    best_by_cost = {0: (0.0, ())}
    for option in choices:
        for cost, (drop, picked) in list(best_by_cost.items()):
            next_cost = cost + option.work_units
            if next_cost > budget:
                continue
            candidate = (round(drop + option.upper_drop, 10), picked + (option,))
            incumbent = best_by_cost.get(next_cost)
            signature = tuple(item.key for item in candidate[1])
            if incumbent is None or candidate[0] > incumbent[0] or \
                    (candidate[0] == incumbent[0]
                     and signature < tuple(item.key for item in incumbent[1])):
                best_by_cost[next_cost] = candidate
    return [(cost, drop, picked) for cost, (drop, picked) in best_by_cost.items() if picked]


def build_trial_plan(vectors, jobs, kernel, calibration, feature_state, capacity, group_quota):
    """对外主入口：从当班向量与处置 Job 生成试扫签单。"""
    job_states = {job.key: (job.state, job.reason) for job in jobs}
    dispatched_by_zone = Counter()
    for job in jobs:
        if job.state == '已分派':
            dispatched_by_zone[job.cohort] += job.cost
    catalogue = evaluate_options(vectors, job_states, kernel, calibration, feature_state)
    return plan_trial_scan(catalogue, dict(dispatched_by_zone), capacity, group_quota)
