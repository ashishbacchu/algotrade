"""Contrarian Liquidity Options: the strategy document's decision rules as pure functions. No orders.

Source: contrarian_liquidity_options_strategy_details.pdf (v3.0, 28 Sep 2026) in this folder. Section and
equation numbers in comments refer to it; parameter values are its Appendix A (PARAMS below).

Covered: detection (section 5, the document's 4.1-4.9), admission (4.10), signal gates (5.1), option
selection (3.6-3.8) and the companion futures barriers that exit the option (8.1, θ59/θ60).
Not covered: subscriber fan-out, ladders, priority sets and order monitors (sections 6.3-10). They serve a
platform with many client accounts and don't change which trade is taken.

Inputs are plain lists, so the rules can be checked against the document's worked example
(test_detection.py) and replayed on recorded order-book data. Times are datetimes stamped to the minute.

Where the document leaves a choice open, the choice made here is marked INTERPRETATION.
"""

import math
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta

PARAMS = {
    # Large-order streams (2.3)
    'large_quantile': 0.85,  # θ1
    'quantile_min_observations': 150_000,  # θ2
    # Cumulative imbalance path (4.1-4.5)
    'primary_threshold': 12,  # θ3
    'secondary_level': 7,  # θ4
    'dead_band': 3,  # θ5
    'min_series_length': 14,  # θ6
    'one_sided_floor': 0.70,  # θ7
    'retracement_ceiling': 35,  # θ8, percent
    'monotonicity_floor': 0.55,  # θ9
    'zero_crossing_allowance': 4,  # θ10
    'major_reversal_allowance': 4,  # θ11
    'major_reversal_magnitude': 3.5,  # θ12
    'smoothness_floor': 0.35,  # θ13
    'zero_crossing_half_band': 0.8,  # θ14
    'onset_level': 4,  # θ15
    'smoothness_scale': 3,  # θ16
    'opposition_floor': 6,  # θ17
    'overcome_multiplier': 8,  # θ18
    'small_opposition_ceiling': 12,  # θ19
    'alt_overcome_multiplier': 3,  # θ20
    'min_paired_length': 8,  # θ21
    # Stock-futures book and participation (4.7)
    'book_upper': 1.25,  # θ22
    'book_lower': 0.78,  # θ23
    'recency_tilt': 1.5,  # θ24
    'alignment_grace_min': 12,  # θ25
    'participation_floor': 0.18,  # θ26
    'participation_pace': 2,  # θ27
    'participation_lookback_days': 30,  # θ28
    'participation_window_min': 25,  # θ29
    # NIFTY futures regime (4.8)
    'index_dominance': 6,  # θ30
    'index_min_observations': 5,  # θ31
    # Admission (4.10)
    'strength_admit': 72,  # θ32
    'strength_tolerance': 68,  # θ33
    'lenient_long': 0.85,  # θ34
    'lenient_short': 1.18,  # θ35
    # Gates (5.1)
    'price_band_pct': 7,  # θ36
    'slots_per_direction': 3,  # θ38
    # Option and exit (3.6, 8.1)
    'expiry_roll_days': 3,  # θ39
    'futures_target': 0.013,  # θ59
    'futures_stop': 0.021,  # θ60
}

MARKET_OPEN = time(9, 15)
DECISION_END = time(11, 0)  # positions only from scans at or before 11:00 (2.1)
SESSION_MINUTES = 375  # 09:15-15:30
BULLISH, BEARISH, NEUTRAL = 'BULLISH', 'BEARISH', 'NEUTRAL'
BUY, SELL = 'BUY', 'SELL'


# ─── 4.1 Venue cumulative imbalance process ─────────────────────────────────────────────────────

@dataclass
class VenuePath:
    """One venue's aggregated large-order observations and the processes built on them (4.1-4.2)."""
    times: list
    bids: list
    asks: list
    rho: list = field(default_factory=list)
    C: list = field(default_factory=list)  # cumulative normalised imbalance (4.2)
    N: list = field(default_factory=list)  # cumulative net large-order quantity (4.2)

    def __len__(self):
        return len(self.times)


def aggregate(records):
    """Large-order records [(time, side 'b'/'a', quantity)] -> VenuePath, one observation per distinct time (4.1)."""
    by_time = {}
    for when, side, qty in records:
        b, a = by_time.get(when, (0, 0))
        by_time[when] = (b + qty, a) if side == 'b' else (b, a + qty)
    times = sorted(by_time)
    return cumulate(times, [by_time[t][0] for t in times], [by_time[t][1] for t in times])


def cumulate(times, bids, asks):
    """(4.1)-(4.2): ρ_k = (b−a)/(b+a), C_k = Σρ, N_k = Σb − Σa."""
    path = VenuePath(list(times), list(bids), list(asks))
    c = n = 0.0
    for b, a in zip(bids, asks, strict=True):
        rho = (b - a) / (b + a) if b + a else 0.0
        c += rho
        n += b - a
        path.rho.append(rho)
        path.C.append(c)
        path.N.append(n)
    return path


# ─── 4.2 First-crossing direction ───────────────────────────────────────────────────────────────

def first_crossing(C, p=PARAMS):
    """Definition 4.1: (direction δ, dominant extreme C^dom, crossed) where crossed says ±θ3 was reached."""
    if not C:
        return NEUTRAL, 0.0, False
    th = p['primary_threshold']
    k_up = next((k for k, c in enumerate(C) if c >= th), math.inf)
    k_down = next((k for k, c in enumerate(C) if c <= -th), math.inf)
    if k_up < k_down:
        return BULLISH, max(C), True
    if k_down < k_up:
        return BEARISH, min(C), True
    hi, lo = max(C), min(C)
    extreme = hi if abs(hi) >= abs(lo) else lo  # INTERPRETATION: equal magnitudes -> the positive one
    if extreme > p['dead_band']:
        return BULLISH, extreme, False
    if extreme < -p['dead_band']:
        return BEARISH, extreme, False
    return NEUTRAL, extreme, False


def peak(C, p=PARAMS):
    """|C^v|^pk for the strength map (4.9): the extreme on the first-crossing side, else the larger extreme."""
    if not C:
        return 0.0
    return abs(first_crossing(C, p)[1])


def direction_of(c, p=PARAMS):
    """(4.8) dir(c) with the dead-band θ5."""
    if c > p['dead_band']:
        return BULLISH
    if c < -p['dead_band']:
        return BEARISH
    return NEUTRAL


# ─── 4.3 Path-shape statistics and the series signal instant ────────────────────────────────────

@dataclass
class ShapeStats:
    cons: float
    ret_pct: float
    mono: float
    smooth: float
    zero_crossings: int
    reversals: int


def shape_stats(C, sigma, p=PARAMS):
    """Online statistics (4.3)-(4.6) and Definitions 4.2-4.3 for every prefix: a list of ShapeStats, one per k."""
    out = []
    on_side = up_steps = 0
    extreme = None  # running σ-extreme M
    worst_pullback = 0.0  # Ret_k
    abs_steps = []  # |ΔC_i|, i ≥ 2
    s1 = s2 = 0.0  # running sums of |ΔC| and |ΔC|² for the coefficient of variation
    band = p['zero_crossing_half_band']
    last_side = 0  # last side of zero C was on outside ±θ14 (Definition 4.2)
    crossings = 0
    swing_ref, swing = C[0] if C else 0.0, 0  # Definition 4.3
    reversals = 0
    mag = p['major_reversal_magnitude']

    for k, c in enumerate(C):
        on_side += sigma * c > 0
        extreme = c if extreme is None else (max(extreme, c) if sigma >= 0 else min(extreme, c))
        worst_pullback = max(worst_pullback, sigma * extreme - sigma * c)
        if k:
            step = c - C[k - 1]
            up_steps += sigma * step >= 0
            abs_steps.append(abs(step))
            s1 += abs(step)
            s2 += step * step

        if c > band:
            crossings += last_side == -1
            last_side = 1
        elif c < -band:
            crossings += last_side == 1
            last_side = -1

        if k:
            if swing == 0:
                if c > swing_ref + mag:
                    swing, swing_ref = 1, c
                elif c < swing_ref - mag:
                    swing, swing_ref = -1, c
            elif swing == 1:
                if c > swing_ref:
                    swing_ref = c
                elif c < swing_ref - mag:
                    reversals, swing, swing_ref = reversals + 1, -1, c
            elif c < swing_ref:
                swing_ref = c
            elif c > swing_ref + mag:
                reversals, swing, swing_ref = reversals + 1, 1, c

        n = len(abs_steps)
        if n:
            mean = s1 / n
            sd = math.sqrt(max(0.0, s2 / n - mean * mean))  # population sd, as the worked example's Smooth values show
            cv = sd / mean if mean else 0.0
        else:
            cv = 0.0
        out.append(ShapeStats(
            cons=on_side / (k + 1),
            ret_pct=100 * worst_pullback / abs(c) if c else math.inf,
            mono=up_steps / k if k else 1.0,
            smooth=max(0.0, 1 - cv / p['smoothness_scale']),
            zero_crossings=crossings,
            reversals=reversals,
        ))
    return out


def onset_index(C, sigma, p=PARAMS):
    """Definition 4.4: first k ≥ 2 (one-based) with σ·C_k > θ15, as a zero-based index; 0 if none."""
    return next((k for k in range(1, len(C)) if sigma * C[k] > p['onset_level']), 0)


def series_instant(C, sigma, p=PARAMS):
    """Definition 4.5 / (4.7): zero-based index k* of the series signal instant, or None."""
    stats = shape_stats(C, sigma, p)
    onset = onset_index(C, sigma, p)
    for k in range(max(p['min_series_length'] - 1, onset), len(C)):
        s = stats[k]
        if (abs(C[k]) >= p['primary_threshold'] and s.cons >= p['one_sided_floor']
                and s.ret_pct <= p['retracement_ceiling'] and s.mono >= p['monotonicity_floor']
                and s.zero_crossings <= p['zero_crossing_allowance']
                and s.reversals <= p['major_reversal_allowance'] and s.smooth >= p['smoothness_floor']):
            return k
    return None


# ─── 4.5 Joint cross-venue instant and the overcome test ────────────────────────────────────────

def joint_instant(spot, fut, p=PARAMS):
    """(4.9)-(4.11): (τ**, overcome passed, O, A); τ** is None if the venues never jointly qualify.

    INTERPRETATION: before a venue's first observation its carried value is 0 (C starts at zero).
    """
    events = sorted({*spot.times, *fut.times})
    si = fi = 0
    cs = cf = 0.0
    opposite = {1: 0.0, -1: 0.0}  # largest excursion against each sign so far, over both venues
    th3, th4 = p['primary_threshold'], p['secondary_level']
    for when in events:
        while si < len(spot) and spot.times[si] <= when:
            cs = spot.C[si]
            si += 1
        while fi < len(fut) and fut.times[fi] <= when:
            cf = fut.C[fi]
            fi += 1
        if cs * cf > 0 and ((abs(cs) >= th3 and abs(cf) >= th4) or (abs(cf) >= th3 and abs(cs) >= th4)):
            beta = 1 if cs > 0 else -1
            O = opposite[beta]
            A = max(abs(cs), abs(cf))
            overcome = (O <= p['opposition_floor'] or A > p['overcome_multiplier'] * O
                        or (O <= p['small_opposition_ceiling'] and A > p['alt_overcome_multiplier'] * O))
            return when, overcome, O, A
        for beta in (1, -1):  # strictly before τ**: only updated after the test at this instant
            opposite[beta] = max(opposite[beta], -beta * cs, -beta * cf, 0.0)
    return None, False, 0.0, 0.0


# ─── 4.7 Futures-book alignment and participation ───────────────────────────────────────────────

def weighted_ratio(snapshots, until, day_start, p=PARAMS):
    """(4.12): recency-weighted average of book ratios r over [09:15, until]; 1 (neutral) with no snapshot."""
    window = [r for when, r in snapshots if day_start <= when <= until]
    n = len(window)
    if not n:
        return 1.0
    if n == 1:
        return window[0]
    weights = [1 + (p['recency_tilt'] - 1) * j / (n - 1) for j in range(n)]
    return sum(w * r for w, r in zip(weights, window, strict=True)) / sum(weights)


def aligned(pressure, r, p=PARAMS):
    """(4.13)."""
    return (pressure == BULLISH and r > p['book_upper']) or (pressure == BEARISH and r < p['book_lower'])


def alignment(pressure, snapshots, day_mean, tau, scan_time, day_start, p=PARAMS):
    """Section 4.7 alignment stage: (passed, alignment instant or None, waited, r_sig).

    snapshots are (time, bid qty / ask qty) of the stock future's whole book, oldest first.
    """
    usable = [(w, r) for w, r in snapshots if w <= scan_time]
    if usable:
        r_sig = min(usable, key=lambda s: abs((s[0] - tau).total_seconds()))[1]
        if aligned(pressure, weighted_ratio(usable, tau, day_start, p), p):
            return True, tau, False, r_sig
        grace_end = tau + timedelta(minutes=p['alignment_grace_min'])
        for when, _ in usable:
            if tau < when <= grace_end and aligned(pressure, weighted_ratio(usable, when, day_start, p), p):
                return True, when, True, r_sig
        return False, None, False, r_sig
    if day_mean is not None:
        return aligned(pressure, day_mean, p), tau, False, day_mean
    return True, tau, False, None  # no book record at all: no condition


def participation_instant(series, tau, scan_time, day_start, p=PARAMS):
    """(4.14): first minute t_R ≥ ⌊τ*⌋ with R > θ26 and R > θ27·m/375, within θ29 of τ*; None otherwise.

    series is [(minute, R)] with R = cumulative cash volume / mean daily volume over θ28 sessions.
    """
    floor_tau = tau.replace(second=0, microsecond=0)
    for when, r in series:
        if when < floor_tau or when > scan_time:
            continue
        m = max(1, int((when - day_start).total_seconds() // 60))
        if r > p['participation_floor'] and r > p['participation_pace'] * m / SESSION_MINUTES:
            gap = abs((when - tau).total_seconds()) / 60
            return when if gap <= p['participation_window_min'] else None
    return None


# ─── 4.8 NIFTY futures large-order regime ───────────────────────────────────────────────────────

def index_regime(nifty_N, p=PARAMS):
    """Definition 4.9 / (4.15): NSN in {BUY, SELL}, or None with no index points.

    nifty_N is the NIFTY futures cumulative net large-order quantity N(τ) for τ in [09:15, t_N].
    """
    if not nifty_N:
        return None
    v = nifty_N[-1]
    buy_side = v > 0
    opp, same = (SELL, BUY) if buy_side else (BUY, SELL)
    against = [abs(n) for n in nifty_N if (n < 0 if buy_side else n > 0)]
    if not against:
        return opp  # clean: one-sided all along, read as exhausted
    m_opp = max(against)
    if m_opp > 0 and abs(v) >= p['index_dominance'] * m_opp:
        return opp
    return same


# ─── 4.9 Composite strength (Appendix A form of Φ_str) ──────────────────────────────────────────

def strength(peak_spot, peak_fut, cons, mono, smooth, r_sig, accumulation_minutes):
    """(4.16): sum of five capped components, capped at 100. Returns (total, components)."""
    a = min(33, 2 * max(peak_spot, peak_fut))
    lesser = min(peak_spot, peak_fut)
    b = 17 if lesser >= 9 else 12 if lesser >= 6 else 6 if lesser >= 3 else 2
    c = min(22, 8 * cons + 7 * mono + 7 * smooth)
    d = min(18, 40 * abs(r_sig - 1)) if r_sig is not None else 0.0
    e = min(8, max(0.0, accumulation_minutes) / 15)
    return min(100.0, a + b + c + d + e), (a, b, c, d, e)


# ─── The detection map 𝒜 (section 5) ────────────────────────────────────────────────────────────

@dataclass
class Record:
    """The candidate record x_s of one symbol (sections 4.1-4.9)."""
    symbol: str
    scan_time: datetime
    pressure: str  # BULLISH / BEARISH: the side of the large resting orders
    direction: str  # BUY / SELL: contrarian, the trade
    dominant: str  # 'spot' or 'fut'
    tau: datetime  # τ*: series or joint signal instant
    onset: datetime  # τ^acc of the dominant venue
    joint: bool
    overcome_O: float
    overcome_A: float
    alignment_time: datetime
    waited_for_alignment: bool
    r_sig: float | None
    participation_time: datetime
    nsn: str | None
    n_index: int
    nifty_book_direction: str | None  # diagnostic only (4.7)
    nifty_C: float | None  # diagnostic only (4.8)
    peak_spot: float
    peak_fut: float
    cons: float
    mono: float
    smooth: float
    zero_crossings: int
    reversals: int
    ret_dom_pct: float
    strength: float
    components: tuple


def detect(symbol, scan_time, spot, fut, book, book_day_mean, participation, nifty, nifty_book=(), p=PARAMS):
    """𝒜(s, t): (Record, None) if every detection stage passes, else (None, reason). Section 5, (14.1).

    spot, fut, nifty: VenuePath built only from observations visible at scan_time (stamped ≤ scan_time).
    book: [(time, bid qty / ask qty)] of the stock future; book_day_mean: its running mean or None.
    participation: [(minute, R)]. nifty_book: NIFTY futures book ratios, for the diagnostic only.
    A None result leaves the symbol unconsumed (Definition 3.1); a Record consumes it for the day.
    """
    day_start = datetime.combine(scan_time.date(), MARKET_OPEN)
    venues = {name: path for name, path in (('spot', spot), ('fut', fut)) if path is not None and len(path)}
    if not venues:
        return None, 'no large-order observations'

    # 4.4 qualification, agreement, dominance
    qualifying = {name: abs(path.C[-1]) for name, path in venues.items() if abs(path.C[-1]) > p['primary_threshold']}
    if not qualifying:
        return None, 'no venue beyond ±θ3'
    if len(venues) == 2:
        dirs = {direction_of(path.C[-1], p) for path in venues.values()}
        if {BULLISH, BEARISH} <= dirs:
            return None, 'venues disagree'
    dominant = max(qualifying, key=lambda n: (qualifying[n], n == 'spot'))  # ties go to spot
    dom = venues[dominant]
    pressure, c_dom, _ = first_crossing(dom.C, p)
    if pressure == NEUTRAL:
        return None, 'neutral pressure'
    sigma = 1 if c_dom > 0 else -1
    k_star = series_instant(dom.C, sigma, p)
    if k_star is None:
        return None, 'dominant venue not one-sided'
    tau = dom.times[k_star]

    # 4.5 joint instant
    joint, O, A = False, 0.0, 0.0
    if len(venues) == 2 and min(len(spot), len(fut)) >= p['min_paired_length']:
        tau_joint, overcome, O, A = joint_instant(spot, fut, p)
        if tau_joint is None:
            return None, 'no joint cross-venue instant'
        if not overcome:
            return None, 'earlier opposite accumulation not overcome'
        tau, joint = tau_joint, True

    # 4.6 contrarian direction
    direction = SELL if pressure == BULLISH else BUY

    # 4.7 alignment and participation
    ok, aligned_at, waited, r_sig = alignment(pressure, book, book_day_mean, tau, scan_time, day_start, p)
    if not ok:
        return None, 'futures book not aligned'
    t_r = participation_instant(participation, tau, scan_time, day_start, p)
    if t_r is None:
        return None, 'participation not confirmed'

    # 4.8 index regime at t_N = max(τ*, t_R)
    t_n = max(tau, t_r)
    n_index = [n for when, n in zip(nifty.times, nifty.N, strict=True) if day_start <= when <= t_n] if nifty else []
    nsn = index_regime(n_index, p)
    nifty_dir = None
    if nifty_book:
        nifty_dir = SELL if weighted_ratio(nifty_book, t_n, day_start, p) >= 1 else BUY
    nifty_C = nifty.C[-1] if nifty and len(nifty) else None

    # 4.9 strength, on whole-path statistics of the dominant venue
    whole = shape_stats(dom.C, sigma, p)[-1]
    ret_dom = 100 * max(sigma * m - sigma * c for m, c in zip(_running_extreme(dom.C, sigma), dom.C, strict=True)) / abs(c_dom)
    onset = dom.times[onset_index(dom.C, sigma, p)]
    pk_spot = peak(spot.C, p) if 'spot' in venues else 0.0
    pk_fut = peak(fut.C, p) if 'fut' in venues else 0.0
    total, parts = strength(pk_spot, pk_fut, whole.cons, whole.mono, whole.smooth, r_sig,
                            (tau - onset).total_seconds() / 60)
    return Record(
        symbol=symbol, scan_time=scan_time, pressure=pressure, direction=direction, dominant=dominant, tau=tau,
        onset=onset, joint=joint, overcome_O=O, overcome_A=A, alignment_time=aligned_at, waited_for_alignment=waited,
        r_sig=r_sig, participation_time=t_r, nsn=nsn, n_index=len(n_index), nifty_book_direction=nifty_dir,
        nifty_C=nifty_C, peak_spot=pk_spot, peak_fut=pk_fut, cons=whole.cons, mono=whole.mono, smooth=whole.smooth,
        zero_crossings=whole.zero_crossings, reversals=whole.reversals, ret_dom_pct=ret_dom, strength=total,
        components=parts,
    ), None


def _running_extreme(C, sigma):
    out, ext = [], None
    for c in C:
        ext = c if ext is None else (max(ext, c) if sigma > 0 else min(ext, c))
        out.append(ext)
    return out


# ─── 4.10 Admission ─────────────────────────────────────────────────────────────────────────────

def admit(x, p=PARAMS):
    """(4.17)-(4.18): (admitted, reason if not).

    INTERPRETATION: a record with no book ratio at all (r_sig None) cannot pass the corridor test.
    """
    if x.nsn is None:
        return False, 'no index regime'
    if x.r_sig is None or p['book_lower'] < x.r_sig < p['book_upper']:
        return False, 'futures book inside the neutral corridor'
    lenient = (x.direction == BUY and x.r_sig >= p['lenient_long']) or (x.direction == SELL and x.r_sig <= p['lenient_short'])
    if not (x.strength >= p['strength_admit'] or (x.strength >= p['strength_tolerance'] and lenient)):
        return False, f'strength {x.strength:.1f} too low'
    if not 0 < x.ret_dom_pct <= p['retracement_ceiling']:
        return False, f'dominant retracement {x.ret_dom_pct:.1f}% outside (0, θ8]'
    if x.nsn != x.direction:
        return False, f'index regime {x.nsn} against the trade'
    return True, None


# ─── 5.1 Signal-level gates ─────────────────────────────────────────────────────────────────────

def signal_gate(x, scan_time, slots_used, last_price, prev_close, excluded, p=PARAMS):
    """(5.1) for an admitted record: (pass, consumes a slot, reason). Trading-day check is the scheduler's.

    slots_used: {BUY: n, SELL: n} creation attempts so far in this scan (Definition 3.3).
    excluded: the sector exclusion set 𝔅 (Automobile & IT symbols).
    """
    if scan_time.time() > DECISION_END:
        return False, False, 'after 11:00'
    if slots_used.get(x.direction, 0) >= p['slots_per_direction']:
        return False, False, 'direction slots used'
    if x.n_index <= p['index_min_observations']:
        return False, True, 'too few index observations'
    if x.symbol in excluded:
        return False, True, 'sector excluded'
    if not last_price or not prev_close or abs(last_price / prev_close - 1) * 100 >= p['price_band_pct']:
        return False, True, 'at or near the price band (or no quote)'
    return True, True, None


# ─── 3.6-3.8 Option selection ───────────────────────────────────────────────────────────────────

def option_type(direction):
    """Definition 3.5: CE for a BUY pick, PE for a SELL pick; always bought."""
    return 'CE' if direction == BUY else 'PE'


def choose_expiry(expiries, today, p=PARAMS):
    """(3.3): nearest listed expiry after today, or the next one if it is θ39 calendar days away or less."""
    later = sorted(e for e in expiries if e > today)
    if not later:
        return None
    if (later[0] - today).days <= p['expiry_roll_days'] and len(later) > 1:
        return later[1]
    return later[0]


def atm_strike(strikes, cash_price):
    """(3.4): listed strike nearest the cash price (INTERPRETATION: the lower strike on an exact tie)."""
    return min(sorted(strikes), key=lambda k: abs(k - cash_price))


def first_otm_strike(strikes, atm, opt_type):
    """Definition 3.8: adjacent strike out of the money, if at least two OTM strikes are listed; else None."""
    if opt_type == 'CE':
        side = sorted(k for k in strikes if k > atm)
        return side[0] if len(side) >= 2 else None
    side = sorted((k for k in strikes if k < atm), reverse=True)
    return side[0] if len(side) >= 2 else None


# ─── 8.1 Exit: the companion futures barriers ───────────────────────────────────────────────────

def futures_barriers(entry_futures_price, direction, p=PARAMS):
    """(target, stop) futures prices; the option is exited when the futures price reaches either (8.1, 17.2)."""
    d = 1 if direction == BUY else -1
    return (entry_futures_price * (1 + d * p['futures_target']),
            entry_futures_price * (1 - d * p['futures_stop']))


def barrier_hit(futures_price, target, stop, direction):
    """'target', 'stop' or None for one futures print."""
    if direction == BUY:
        return 'target' if futures_price >= target else 'stop' if futures_price <= stop else None
    return 'target' if futures_price <= target else 'stop' if futures_price >= stop else None
