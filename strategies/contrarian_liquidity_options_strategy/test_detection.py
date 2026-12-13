"""The strategy document's worked example (section 19), run through detection.py.

Every expected number below is printed in the document; if a rule is coded differently from the document,
one of these fails. Run: .venv/bin/python -m pytest strategies/contrarian_liquidity_options_strategy -q
"""

from datetime import date, datetime, timedelta

import pytest

from strategies.contrarian_liquidity_options_strategy import detection as d

DAY = date(2026, 9, 28)


def at(hhmm):
    h, m = map(int, hhmm.split(':'))
    return datetime(DAY.year, DAY.month, DAY.day, h, m)


# Table "Hypothetical aggregated large-order observations of X": time, spot bid, spot ask, fut bid, fut ask
ROWS = [
    ('09:20', 4200, 0, 1650, 550), ('09:22', 3900, 1300, 0, 1100), ('09:24', 0, 2600, 1100, 0),
    ('09:26', 5100, 0, 2200, 0), ('09:28', 4700, 900, 0, 1100), ('09:30', 3800, 0, 1650, 550),
    ('09:32', 0, 1800, 1100, 0), ('09:34', 4600, 0, 2200, 0), ('09:36', 5200, 0, 0, 1100),
    ('09:38', 3900, 1200, 1650, 0), ('09:40', 4400, 0, 2200, 550), ('09:42', 0, 1900, 1100, 0),
    ('09:44', 5000, 0, 0, 1100), ('09:46', 4800, 700, 1650, 0), ('09:48', 4100, 0, 2200, 0),
    ('09:50', 4500, 900, 1100, 550), ('09:52', 3700, 0, 1650, 0), ('09:54', 5200, 0, 0, 1100),
    ('09:56', 4900, 0, 2200, 0), ('09:58', 0, 2100, 1650, 0), ('10:00', 4600, 0, 1100, 550),
    ('10:02', 4300, 800, 2200, 0), ('10:04', 5100, 0, 1650, 0), ('10:06', 4700, 0, 0, 1100),
    ('10:08', 4400, 900, 2200, 0), ('10:10', 0, 1700, 1100, 550),
]
SPOT_C = [1.000, 1.500, 0.500, 1.500, 2.179, 3.179, 2.179, 3.179, 4.179, 4.708, 5.708, 4.708, 5.708, 6.453,
          7.453, 8.120, 9.120, 10.120, 11.120, 10.120, 11.120, 11.806, 12.806, 13.806, 14.467, 13.467]
FUT_C = [0.500, -0.500, 0.500, 1.500, 0.500, 1.000, 2.000, 3.000, 2.000, 3.000, 3.600, 4.600, 3.600, 4.600,
         5.600, 5.933, 6.933, 5.933, 6.933, 7.933, 8.267, 9.267, 10.267, 9.267, 10.267, 10.600]


def venue(upto, spot=True):
    rows = [r for r in ROWS if at(r[0]) <= at(upto)]
    if spot:
        return d.cumulate([at(r[0]) for r in rows], [r[1] for r in rows], [r[2] for r in rows])
    return d.cumulate([at(r[0]) for r in rows], [r[3] for r in rows], [r[4] for r in rows])


# Step 4: 25 stock-futures book snapshots 09:16-10:04 rising from 1.08 to 1.36 (the document gives only the ends)
BOOK = [(at('09:16') + timedelta(minutes=2 * j), round(1.08 + 0.28 * (j / 24) ** 0.35, 4)) for j in range(25)]
PARTICIPATION = [(at('10:04'), 0.24), (at('10:07'), 0.27), (at('10:09'), 0.31)]  # step 5
NIFTY = d.cumulate([at('09:16') + timedelta(minutes=2 * j) for j in range(27)], [1100] * 27, [550] * 27)  # step 6


def scan(t):
    return d.detect('X', at(t), venue(t), venue(t, spot=False), [b for b in BOOK if b[0] <= at(t)], None,
                    [r for r in PARTICIPATION if r[0] <= at(t)], NIFTY)


def test_cumulative_imbalance_matches_table():
    assert [round(c, 3) for c in venue('10:10').C] == SPOT_C
    assert [round(c, 3) for c in venue('10:10', spot=False).C] == FUT_C


@pytest.mark.parametrize(('t', 'k', 'C', 'ret', 'mono', 'smooth'), [
    ('09:26', 4, 1.500, 66.67, 0.667, 0.906), ('09:36', 9, 4.179, 23.93, 0.750, 0.932),
    ('09:46', 14, 6.453, 15.50, 0.769, 0.929), ('09:52', 17, 9.120, 10.96, 0.812, 0.931),
    ('09:58', 20, 10.120, 9.88, 0.789, 0.936), ('10:02', 22, 11.806, 8.47, 0.810, 0.936),
    ('10:04', 23, 12.806, 7.81, 0.818, 0.937), ('10:10', 26, 13.467, 7.43, 0.800, 0.938),
])
def test_online_statistics_table(t, k, C, ret, mono, smooth):
    path = venue('10:10')
    s = d.shape_stats(path.C, 1)[k - 1]
    assert path.times[k - 1] == at(t)
    assert round(path.C[k - 1], 3) == C
    assert (round(s.cons, 2), round(s.ret_pct, 2), round(s.mono, 3), round(s.smooth, 3)) == (1.0, ret, mono, smooth)
    assert s.zero_crossings == 0 and s.reversals == 0


def test_step2_direction_onset_and_series_instant():
    spot, fut = venue('10:10'), venue('10:10', spot=False)
    assert d.first_crossing(spot.C)[:2] == (d.BULLISH, pytest.approx(14.467, abs=1e-3))
    assert spot.times[d.onset_index(spot.C, 1)] == at('09:36')
    assert spot.times[d.series_instant(spot.C, 1)] == at('10:04')
    direction, extreme, crossed = d.first_crossing(fut.C)  # never crosses ±12, falls back to the larger extreme
    assert (direction, round(extreme, 3), crossed) == (d.BULLISH, 10.6, False)


def test_step3_joint_instant_and_overcome():
    tau, overcome, O, _A = d.joint_instant(venue('10:10'), venue('10:10', spot=False))
    assert tau == at('10:04') and overcome and O == pytest.approx(0.5)


def test_step5_scans_before_participation_form_no_record():
    for t in ('10:04', '10:06', '10:08'):
        record, reason = scan(t)
        assert record is None and reason == 'participation not confirmed', t


def test_steps_3_to_7_record_at_10_10():
    x, reason = scan('10:10')
    assert reason is None
    assert (x.dominant, x.pressure, x.direction, x.tau, x.joint) == ('spot', d.BULLISH, d.SELL, at('10:04'), True)
    assert (x.alignment_time, x.waited_for_alignment, x.r_sig) == (at('10:04'), False, 1.36)
    assert x.participation_time == at('10:09')
    assert (x.nsn, x.n_index) == (d.SELL, 27)
    assert round(x.ret_dom_pct, 2) == 6.91
    assert [round(c, 2) for c in x.components] == [28.93, 17, 20.16, 14.40, 1.87]
    assert round(x.strength, 2) == pytest.approx(82.36, abs=0.02)
    assert d.admit(x) == (True, None)


def test_step8_signal_gates():
    x, _ = scan('10:10')
    assert d.signal_gate(x, at('10:10'), {}, 1244.00, 1244.00 / 1.018, set()) == (True, True, None)  # +1.80%
    assert d.signal_gate(x, at('11:02'), {}, 1244, 1222, set())[0] is False
    assert d.signal_gate(x, at('10:10'), {d.SELL: 3}, 1244, 1222, set()) == (False, False, 'direction slots used')
    assert d.signal_gate(x, at('10:10'), {}, 1244, 1222, {'X'})[2] == 'sector excluded'
    assert d.signal_gate(x, at('10:10'), {}, 1244, 1160, set())[2].startswith('at or near the price band')
    assert d.signal_gate(x, at('10:10'), {}, None, 1222, set())[0] is False  # fails closed without a quote


def test_step9_option_selection():
    strikes = range(1150, 1340, 10)
    assert d.option_type(d.SELL) == 'PE'
    assert d.atm_strike(strikes, 1244.00) == 1240
    assert d.first_otm_strike(strikes, 1240, 'PE') == 1230
    assert d.first_otm_strike(strikes, 1240, 'CE') == 1250
    e1, e2 = DAY + timedelta(days=14), DAY + timedelta(days=42)
    assert d.choose_expiry([e1, e2], DAY) == e1
    assert d.choose_expiry([e1, e2], e1 - timedelta(days=3)) == e2  # roll inside θ39 = 3 days


def test_step14_futures_target_exits_the_option():
    target, stop = d.futures_barriers(1248.60, d.SELL)
    assert round(target, 2) == 1232.37 and round(stop, 2) == 1274.82
    assert d.barrier_hit(1232.30, target, stop, d.SELL) == 'target'
    assert d.barrier_hit(1240.00, target, stop, d.SELL) is None


def test_admission_rejections():
    x, _ = scan('10:10')
    for change, reason in [({'nsn': d.BUY}, 'index regime BUY against the trade'),
                           ({'r_sig': 1.1}, 'futures book inside the neutral corridor'),
                           ({'strength': 70.0}, 'strength 70.0 too low'),
                           ({'ret_dom_pct': 0.0}, 'dominant retracement 0.0% outside (0, θ8]')]:
        y = d.Record(**{**x.__dict__, **change})
        assert d.admit(y) == (False, reason)
    # strength 68-72 passes only with the lenient book condition (SELL needs r_sig ≤ 1.18; here r_sig = 0.70)
    lenient = d.Record(**{**x.__dict__, 'strength': 70.0, 'r_sig': 0.70})
    assert d.admit(lenient) == (True, None)


def test_index_regime_cases():
    assert d.index_regime([]) is None
    assert d.index_regime([5, 10, 3]) == d.SELL  # clean buy side: exhausted, contrarian
    assert d.index_regime([-2, 5, 4]) == d.BUY  # flipped without dominance (4 < 6 × 2): persistent
    assert d.index_regime([-1, 8]) == d.SELL  # flipped with dominance (8 ≥ 6 × 1): exhausted
    assert d.index_regime([-4, -9, 0]) == d.BUY  # v = 0 counts as the sell side; clean -> exhausted -> BUY
    assert d.index_regime([3, -20]) == d.BUY  # sell side dominating an earlier buy episode (20 ≥ 18): exhausted
    assert d.index_regime([3, -10]) == d.SELL  # sell side without dominance: persistent
