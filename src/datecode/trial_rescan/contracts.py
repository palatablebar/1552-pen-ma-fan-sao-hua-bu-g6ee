"""试扫安排的数据契约。"""

from dataclasses import dataclass


# 拒签原因码
PAUSED_LOT = 'TRIAL_PAUSED'
MISSING_MEASURE = 'TRIAL_MISSING_MEASURE'
OUTSIDE_TRAINING = 'TRIAL_OUTSIDE_TRAINING'
UPPER_NOT_LOWERED = 'TRIAL_UPPER_NOT_LOWERED'
NO_CAPACITY = 'TRIAL_NO_CAPACITY'

REJECT_REASONS = {
    PAUSED_LOT: '单据实测暂停，先解除停线判读',
    MISSING_MEASURE: '动作依赖缺测量，无法定量试扫',
    OUTSIDE_TRAINING: '改动后超出训练量程，需人工判读',
    UPPER_NOT_LOWERED: '校准后缺陷上沿未下降',
    NO_CAPACITY: '结余额度不足，未入选试扫',
}


@dataclass(frozen=True, slots=True)
class TrialOption:
    """单张单据的一个联动动作，按当班模型与校准重算上沿。"""
    key: str
    zone: str
    action: str
    work_units: int
    precondition: str
    base_estimate: float
    revised_estimate: float
    base_upper: float
    revised_upper: float
    upper_drop: float
    changes: tuple[tuple[str, float, float], ...]
    outside: bool
    missing_fields: tuple[str, ...]
    rejected: bool
    reason: str | None

    def evidence(self):
        def clean(value):
            return None if value != value else round(value, 4)  # NaN → None，保证 JSON 可导出
        return {
            '单号': self.key,
            '作业区': self.zone,
            '试扫动作': self.action,
            '用量': self.work_units,
            '先决条件': self.precondition,
            '原缺陷上沿': clean(self.base_upper),
            '动作后上沿': clean(self.revised_upper),
            '上沿降幅': clean(self.upper_drop),
            '原校准估计': clean(self.base_estimate),
            '动作后估计': clean(self.revised_estimate),
            '超训练量程': self.outside,
            '缺测动作量': list(self.missing_fields),
            '可签': not self.rejected,
            '拒签原因': REJECT_REASONS.get(self.reason) if self.reason else None,
            '联动量测': [{'量测': name,
                       '原值': clean(before),
                       '替换值': clean(after)}
                       for name, before, after in self.changes],
        }


@dataclass(frozen=True, slots=True)
class TrialSelection:
    """入选试扫签单：同批只保留一种动作。"""
    key: str
    zone: str
    action: str
    work_units: int
    base_upper: float
    revised_upper: float
    upper_drop: float
    precondition: str
    zone_budget_before: int
    zone_budget_after: int
    global_budget_before: int
    global_budget_after: int

    def evidence(self):
        return {
            '单号': self.key,
            '作业区': self.zone,
            '试扫动作': self.action,
            '用量': self.work_units,
            '先决条件': self.precondition,
            '原缺陷上沿': round(self.base_upper, 4),
            '动作后上沿': round(self.revised_upper, 4),
            '上沿降幅': round(self.upper_drop, 4),
            '区余额(扣前→扣后)': f'{self.zone_budget_before} → {self.zone_budget_after}',
            '全班余额(扣前→扣后)': f'{self.global_budget_before} → {self.global_budget_after}',
        }


@dataclass(frozen=True, slots=True)
class ZoneTrialLedger:
    zone: str
    dispatched_cost: int
    group_quota: int
    opening_balance: int
    trial_cost: int
    closing_balance: int

    def evidence(self):
        return {
            '作业区': self.zone,
            '已派工位': self.dispatched_cost,
            '分区额度': self.group_quota,
            '试扫前结余': self.opening_balance,
            '试扫扣位': self.trial_cost,
            '试扫后结余': self.closing_balance,
            '对账': f'{self.opening_balance} - {self.trial_cost} = {self.closing_balance}',
        }


@dataclass(frozen=True, slots=True)
class TrialPlan:
    selections: tuple[TrialSelection, ...]
    options: tuple[TrialOption, ...]
    zone_ledgers: tuple[ZoneTrialLedger, ...]
    capacity: int
    group_quota: int
    dispatched_total: int
    opening_global_balance: int
    trial_total: int
    closing_global_balance: int
    covered_zones: int
    total_upper_drop: float

    def reconciliation(self):
        rows = [
            {'核对项': '全班复核额度', '数量': self.capacity},
            {'核对项': '已派工位保留', '数量': self.dispatched_total},
            {'核对项': '试扫前全班结余', '数量': self.opening_global_balance},
            {'核对项': '试扫扣位合计', '数量': self.trial_total},
            {'核对项': '试扫后全班结余', '数量': self.closing_global_balance},
            {'核对项': '覆盖作业区数', '数量': self.covered_zones},
            {'核对项': '入选上沿总降幅', '数量': round(self.total_upper_drop, 4)},
            {'核对项': '入选单据数', '数量': len(self.selections)},
        ]
        return rows
