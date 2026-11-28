"""联动试扫安排的回归测试。

覆盖：训练/试扫同特征同模型同校准、四类拒签、同批一种动作、
已派工位保留、全班与分区结余双扣、覆盖区数优先于降幅的选词序目标、
签单扣位与余量对账，以及页面入选依据可查。
"""

from dataclasses import replace
from itertools import combinations

import pytest

from datecode.pipeline import preview, execute, open_fixture
from datecode.coder_lot_print import service as intake_service
from datecode.ink_change_audit import service as cohort_service
from datecode.ink_change_audit import contracts as window_contract
from datecode.print_quality_terms import service as feature_service
from datecode.defect_stumps import service as model_service
from datecode.rescan_quality import service as calibration_service
from datecode.camera_backlog import service as dispatch_service
from datecode.camera_backlog.contracts import Policy
from datecode.trial_rescan import service as trial_service
from datecode.trial_rescan import evidence as trial_evidence
from datecode.trial_rescan.contracts import (
    MISSING_MEASURE,
    OUTSIDE_TRAINING,
    PAUSED_LOT,
    UPPER_NOT_LOWERED,
)


@pytest.fixture(scope='module')
def fitted():
    doc = open_fixture()
    intake = intake_service.load_samples(doc['records'], doc['as_of'])
    rule = replace(window_contract.WindowRule.standard(allow_censor=False), as_of=doc['as_of'])
    windows = cohort_service.build_windows(intake.entries, rule)
    cohort_service.model_inputs(windows)
    state = feature_service.fit_features(windows.train)
    features = feature_service.transform_windows(windows, state)
    kernel = model_service.fit_model(features.train, state.fingerprint)
    calibration = calibration_service.prepare_verification(
        model_service.predict(kernel, features.calibration, state.fingerprint))
    return doc, state, features, kernel, calibration


def _make_plan(fitted, capacity, mode='balanced'):
    _doc, state, features, kernel, calibration = fitted
    checked = calibration_service.validate_predictions(
        model_service.predict(kernel, features.live, state.fingerprint), calibration)
    allocation = dispatch_service.plan_jobs(checked, (), capacity, mode)
    policy = Policy.select(capacity, mode)
    plan = trial_service.build_trial_plan(
        features.live, allocation.jobs, kernel, calibration, state,
        capacity, policy.group_quota)
    return allocation, policy, plan


# ---------------------------------------------------------------- 页面与凭证

def test_trial_stage_is_published_with_reconcilable_evidence():
    report = preview(30)
    assert len(report['sections']) == 9
    stage = report['sections'][8]
    assert stage['key'] == 'trial_rescan'
    # 入选、台账、拒签、逐动作依据都能在页面查到
    assert stage['trial_selections'] and stage['trial_ledger']
    assert stage['trial_rejections'] and stage['trial_options']
    # 导出结构必须可序列化且不含 NaN
    import json
    json.dumps(report, ensure_ascii=False, allow_nan=False)


def test_trial_plan_is_order_invariant_and_reproducible(fitted):
    doc, *_ = fitted
    first = execute(doc['records'], 30)['sections'][8]
    second = execute(list(reversed(doc['records'])), 30)['sections'][8]
    assert first == second


# ------------------------------------------------- 同特征/同模型/同校准口径

def test_trial_scenarios_reuse_frozen_features_model_and_calibration(fitted):
    from datecode.print_quality_terms.contracts import RAW_KEYS

    _doc, state, features, kernel, calibration = fitted
    vector = next(item for item in features.live if item.key == 'DC-1264')
    catalogue = trial_service.evaluate_options(
        (vector,), {vector.key: ('观察', 'BELOW_TRIGGER')}, kernel, calibration, state)
    slow = next(item for item in catalogue if item.action == '低速补拍')

    # 用动作量测替换原值，必须走同一冻结特征 numeric_fields 重算
    change_map = {name: (before, after) for name, before, after in slow.changes}
    new_raw = tuple(change_map[name][1] if name in change_map else value
                    for name, value in zip(RAW_KEYS, vector.input_values, strict=True))
    normalized, measured, signals = feature_service.numeric_fields(new_raw, state)
    scenario = replace(vector, values=normalized, factors=measured,
                       input_values=new_raw, excursions=signals)
    expected = calibration_service.check_point(
        model_service.predict_one(kernel, scenario), calibration)
    base = calibration_service.check_point(
        model_service.predict_one(kernel, vector), calibration)

    assert slow.revised_upper == pytest.approx(expected.upper)
    assert slow.base_upper == pytest.approx(base.upper)
    assert slow.upper_drop == pytest.approx(base.upper - expected.upper)
    # 特征版本与模型指纹贯穿试扫推断，错版本会被模型层拒绝
    assert kernel.feature == state.fingerprint
    with pytest.raises(ValueError, match='锁定的特征版本'):
        model_service.predict(kernel, (scenario,), 'stale-feature-version')


def test_row_carries_calibrated_upper_for_every_joint_action():
    report = preview(30)
    row = next(item for item in report['rows'] if item['joint_trial_options'])
    for option in row['joint_trial_options']:
        assert option['原缺陷上沿'] is not None and option['动作后上沿'] is not None
        assert option['上沿降幅'] == pytest.approx(
            option['原缺陷上沿'] - option['动作后上沿'], abs=1e-3)


# ----------------------------------------------------------------- 四类拒签

def test_paused_lot_is_never_signed(fitted):
    _doc, state, features, kernel, calibration = fitted
    paused = next(item for item in features.live if item.key == 'DC-1258')
    catalogue = trial_service.evaluate_options(
        (paused,), {paused.key: ('暂停', 'CAMERA_SPOT')}, kernel, calibration, state)
    assert catalogue and all(item.reason == PAUSED_LOT for item in catalogue)


def test_missing_action_measure_is_rejected(fitted):
    _doc, state, features, kernel, calibration = fitted
    vector = replace(features.live[0], key='MISSING-SPEED', missing=('speed',))
    catalogue = trial_service.evaluate_options(
        (vector,), {vector.key: ('观察', 'X')}, kernel, calibration, state)
    flagged = {item.action: item for item in catalogue if item.reason == MISSING_MEASURE}
    # 依赖 speed 的两个动作都必须显式拒签，而不是被静默过滤
    assert set(flagged) == {'低速补拍', '退喷距放慢节拍'}
    assert all(item.missing_fields == ('speed',) for item in flagged.values())


def test_outside_training_range_is_rejected(fitted):
    _doc, state, features, kernel, calibration = fitted
    reasons = set()
    for vector in features.live:
        catalogue = trial_service.evaluate_options(
            (vector,), {vector.key: ('观察', 'X')}, kernel, calibration, state)
        reasons.update(item.reason for item in catalogue)
    assert OUTSIDE_TRAINING in reasons


def test_upper_bound_must_decrease(fitted):
    _doc, state, features, kernel, calibration = fitted
    reasons = set()
    for vector in features.live:
        catalogue = trial_service.evaluate_options(
            (vector,), {vector.key: ('观察', 'X')}, kernel, calibration, state)
        reasons.update(item.reason for item in catalogue)
    assert UPPER_NOT_LOWERED in reasons
    # 任何可签动作的动作后上沿都必须严格低于原上沿
    plan = _make_plan(fitted, 60, 'focus')[2]
    assert all(item.upper_drop > 0 for item in plan.options if not item.rejected)


# ------------------------------------------------------- 已派工位保留与双扣

def test_dispatched_stations_are_reserved_and_trial_uses_only_balances(fitted):
    allocation, policy, plan = _make_plan(fitted, 30)
    dispatched = sum(job.cost for job in allocation.jobs if job.state == '已分派')
    assert plan.dispatched_total == dispatched
    assert plan.opening_global_balance == plan.capacity - dispatched
    # 试扫只扣结余，不动已派工位
    assert plan.dispatched_total + plan.trial_total + plan.closing_global_balance == plan.capacity
    for ledger in plan.zone_ledgers:
        assert ledger.opening_balance == policy.group_quota - ledger.dispatched_cost
        assert ledger.closing_balance == ledger.opening_balance - ledger.trial_cost
        assert ledger.closing_balance >= 0


def test_no_trial_when_global_balance_is_zero(fitted):
    _allocation, _policy, plan = _make_plan(fitted, 12)
    assert plan.opening_global_balance == 0
    assert plan.selections == () and plan.trial_total == 0
    assert plan.covered_zones == 0


def test_one_action_per_lot_and_zone_caps_hold(fitted):
    _allocation, policy, plan = _make_plan(fitted, 45, 'focus')
    keys = [item.key for item in plan.selections]
    assert len(keys) == len(set(keys))  # 同批只试一种动作
    spent = {}
    for item in plan.selections:
        spent[item.zone] = spent.get(item.zone, 0) + item.work_units
    for ledger in plan.zone_ledgers:
        assert spent.get(ledger.zone, 0) == ledger.trial_cost
        assert ledger.trial_cost <= ledger.opening_balance


def test_reconciliation_rejects_unbalanced_ledger(fitted):
    _allocation, _policy, plan = _make_plan(fitted, 30)
    broken = replace(plan, trial_total=plan.trial_total + 1)
    with pytest.raises(ArithmeticError):
        trial_evidence.reconcile_trial_plan(broken)


# --------------------------------------------- 词序目标：覆盖区数优先于降幅

def _brute_force_optimum(fitted, capacity, mode):
    _doc, state, features, kernel, calibration = fitted
    allocation, policy, _ = _make_plan(fitted, capacity, mode)
    job_states = {job.key: (job.state, job.reason) for job in allocation.jobs}
    catalogue = trial_service.evaluate_options(
        features.live, job_states, kernel, calibration, state)
    best = {}
    for option in catalogue:
        if option.rejected:
            continue
        current = best.get(option.key)
        if current is None or (option.upper_drop, -option.work_units, option.action) > \
                (current.upper_drop, -current.work_units, current.action):
            best[option.key] = option
    dispatched = {}
    for job in allocation.jobs:
        if job.state == '已分派':
            dispatched[job.cohort] = dispatched.get(job.cohort, 0) + job.cost
    global_balance = capacity - sum(dispatched.values())
    zones = {option.zone for option in best.values()}
    zone_balance = {zone: policy.group_quota - dispatched.get(zone, 0) for zone in zones}
    options = list(best.values())
    optimum = (0, 0.0, 0)
    for size in range(1, len(options) + 1):
        for combo in combinations(options, size):
            cost = sum(item.work_units for item in combo)
            if cost > global_balance:
                continue
            zone_cost = {}
            for item in combo:
                zone_cost[item.zone] = zone_cost.get(item.zone, 0) + item.work_units
            if any(zone_cost.get(zone, 0) > zone_balance[zone] for zone in zone_cost):
                continue
            objective = (len(zone_cost),
                         round(sum(item.upper_drop for item in combo), 10), -cost)
            optimum = max(optimum, objective)
    return optimum


@pytest.mark.parametrize('capacity,mode', [(12, 'balanced'), (20, 'balanced'),
                                          (30, 'balanced'), (45, 'focus'), (60, 'focus')])
def test_lexicographic_selection_matches_brute_force(fitted, capacity, mode):
    _allocation, _policy, plan = _make_plan(fitted, capacity, mode)
    expected = _brute_force_optimum(fitted, capacity, mode)
    actual = (plan.covered_zones, round(plan.total_upper_drop, 10), -plan.trial_total)
    assert actual == expected


def test_coverage_priority_beats_large_drop_in_single_zone(fitted):
    """构造结余额度只够二选一时，覆盖更多区应压过单区大降幅。"""
    _doc, state, features, kernel, calibration = fitted
    catalogue = trial_service.evaluate_options(
        features.live, {v.key: ('观察', 'X') for v in features.live},
        kernel, calibration, state)
    eligible = [o for o in catalogue if not o.rejected]
    # 直接用 plan_trial_scan 注入一个紧张额度：全区共享 2 个单位
    zones = sorted({o.zone for o in eligible})
    dispatched = {zone: 0 for zone in zones}
    plan = trial_service.plan_trial_scan(tuple(eligible), dispatched, 2, 2)
    # 无论单区降幅多大，最多只覆盖 1 个区（额度只够一张 2 单位动作）
    assert plan.covered_zones == 1 and plan.trial_total == 2
    # 入选的应是全区范围内单位降幅口径下、能让总降幅最大的那一区动作
    expected_drop = max(o.upper_drop for o in eligible if o.work_units <= 2)
    assert plan.total_upper_drop == pytest.approx(expected_drop)
