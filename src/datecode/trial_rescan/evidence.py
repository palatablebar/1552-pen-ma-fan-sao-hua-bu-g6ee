"""试扫签单的页面证据与额度对账。"""

from collections import Counter

from .contracts import NO_CAPACITY, REJECT_REASONS


def selection_evidence(plan):
    """入选签单：含每笔扣位前后的全班、分区余额。"""
    return [item.evidence() for item in plan.selections]


def option_evidence(plan):
    """逐单逐动作的入选依据；可签但未入选者标注为结余不足。"""
    chosen = {item.key for item in plan.selections}
    rows = []
    for option in plan.options:
        line = option.evidence()
        if not option.rejected:
            line['入选状态'] = '入选试扫' if option.key in chosen else REJECT_REASONS[NO_CAPACITY]
        else:
            line['入选状态'] = '拒签'
        rows.append(line)
    rows.sort(key=lambda row: (row['作业区'], row['单号'], row['试扫动作']))
    return rows


def rejection_summary(plan):
    """按拒签原因码汇总，页面上解释为什么不签。"""
    counts = Counter()
    for option in plan.options:
        if option.rejected:
            counts[(option.reason, REJECT_REASONS[option.reason])] += 1
    chosen = {item.key for item in plan.selections}
    unscheduled = sum(1 for option in plan.options
                      if not option.rejected and option.key not in chosen)
    rows = [{'原因码': code, '判定依据': meaning, '动作条数': count}
            for (code, meaning), count in sorted(counts.items())]
    if unscheduled:
        rows.append({'原因码': NO_CAPACITY,
                     '判定依据': REJECT_REASONS[NO_CAPACITY], '动作条数': unscheduled})
    return rows


def ledger_evidence(plan):
    return [ledger.evidence() for ledger in plan.zone_ledgers]


def reconcile_trial_plan(plan):
    """签单扣位与余量守恒校验，不平时抛错，不允许导出对不上的签单。"""
    selected_cost = sum(item.work_units for item in plan.selections)
    if selected_cost != plan.trial_total:
        raise ArithmeticError('试扫签单扣位合计与分区台账不符')
    if plan.opening_global_balance - plan.trial_total != plan.closing_global_balance:
        raise ArithmeticError('试扫全班余额扣减不平')
    if plan.closing_global_balance < 0 or plan.trial_total > plan.opening_global_balance:
        raise ArithmeticError('试扫超出全班结余额度')
    by_zone = Counter()
    for item in plan.selections:
        by_zone[item.zone] += item.work_units
    for ledger in plan.zone_ledgers:
        if ledger.opening_balance - ledger.trial_cost != ledger.closing_balance:
            raise ArithmeticError(f'{ledger.zone} 试扫余额扣减不平')
        if ledger.closing_balance < 0 or by_zone[ledger.zone] != ledger.trial_cost:
            raise ArithmeticError(f'{ledger.zone} 试扫超出分区结余额度')
    # 已派工位 + 试扫扣位 + 最终结余 = 全班额度
    if plan.dispatched_total + plan.trial_total + plan.closing_global_balance != plan.capacity:
        raise ArithmeticError('试扫签单与全班额度无法对账')
    if len({item.key for item in plan.selections}) != len(plan.selections):
        raise ArithmeticError('同批单据出现多种试扫动作')
    return plan.reconciliation()
