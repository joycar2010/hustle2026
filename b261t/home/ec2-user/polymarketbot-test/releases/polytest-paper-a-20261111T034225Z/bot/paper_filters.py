"""Paper-only, auditable admission filters and forward-only probability bins.

No signer, exchange client or live configuration is imported. Missing evidence
blocks admission; an estimated payout headroom is never called a probability.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import hashlib
import json
import math
from statistics import median
from typing import Any


def finite(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError, OverflowError):
        return None


@dataclass(frozen=True)
class FilterPolicy:
    breakout_hold_sec: float = 5.0
    history_min_sec: float = 8.0
    history_min_samples: int = 6
    max_anchor_crossings: int = 1
    momentum_retention: float = .60
    momentum_decay_ratio: float = .40
    max_spread: float = .03
    depth_multiple: float = 1.25
    min_net_edge_per_share: float = .01
    uncertainty_buffer: float = .005
    exit_fee_reserve_per_share: float = .01
    max_book_age_sec: float = 1.5
    min_order_size: float = 5.0
    max_positions: int = 3
    model_min_markets_per_bin: int = 30


class FeatureWindow:
    """Consumes the shared, timestamped settlement-source observation once."""
    def __init__(self, retention_sec: float = 180.):
        self.retention_sec = retention_sec
        self._markets: dict[str, deque] = {}
        self._prices: deque = deque()

    def observe(self, market_id: str, ts: float, price: float, anchor: float) -> bool:
        values = [finite(x) for x in (ts, price, anchor)]
        if None in values or price <= 0 or anchor <= 0:
            return False
        series = self._markets.setdefault(market_id, deque())
        if series and ts <= series[-1][0]:
            return False
        if not self._prices or ts > self._prices[-1][0]:
            self._prices.append((ts, price))
        series.append((ts, price - anchor))
        while series and ts - series[0][0] > self.retention_sec:
            series.popleft()
        while self._prices and ts - self._prices[0][0] > self.retention_sec:
            self._prices.popleft()
        # Bound old markets while retaining enough context for final snapshots.
        if len(self._markets) > 12:
            oldest = min(self._markets, key=lambda key: self._markets[key][-1][0])
            self._markets.pop(oldest, None)
        return True

    def features(self, market_id: str, side: str, *, now: float, remaining: float,
                 threshold: float = 10.) -> dict:
        sign = 1. if side.upper() == 'UP' else -1.
        rows = [row for row in self._markets.get(market_id, ()) if 0 <= now-row[0] <= 30.]
        span = rows[-1][0]-rows[0][0] if len(rows)>1 else 0.
        result = {'sample_count': len(rows), 'span_sec': span, 'side': side.upper(),
                  'observed_at': now, 'remaining_sec': remaining}
        if not rows:
            return {**result, 'ready': False, 'reason': 'FEATURE_WARMUP'}
        signed = [(ts, sign*delta) for ts,delta in rows]
        latest = signed[-1][1]
        hold_start = signed[-1][0]
        for ts,value in reversed(signed):
            if value < threshold:
                break
            hold_start = ts
        crossings = sum((a[1] > 0) != (b[1] > 0) for a,b in zip(rows,rows[1:])
                        if a[1] != 0 and b[1] != 0)
        recent = [r for r in signed if r[0]>=now-4.]
        prior = [r for r in signed if now-10.<=r[0]<now-4.]
        def velocity(window):
            return ((window[-1][1]-window[0][1])/(window[-1][0]-window[0][0])
                    if len(window)>1 and window[-1][0]>window[0][0] else None)
        recent_v, prior_v = velocity(recent), velocity(prior)
        local = [r for r in self._prices if 0<=now-r[0]<=60.]
        squared_rates = [(b[1]-a[1])**2/(b[0]-a[0]) for a,b in zip(local,local[1:])
                         if .05 <= b[0]-a[0] <= 5.]
        # This is a normalized feature; only settled forward samples give it
        # any probability interpretation. No Gaussian win-probability claim.
        sigma = max(math.sqrt(median(squared_rates)), .5) if len(squared_rates)>=5 else None
        z = latest/(sigma*math.sqrt(max(remaining,1.))) if sigma is not None else None
        maximum = max(value for _,value in signed)
        ready = len(rows)>=6 and span>=8. and sigma is not None
        payload = {**result, 'ready': ready, 'reason': None if ready else 'FEATURE_WARMUP',
            'signed_delta_usd': latest, 'breakout_hold_sec': max(0., now-hold_start) if latest>=threshold else 0.,
            'anchor_crossings': crossings, 'recent_velocity': recent_v, 'prior_velocity': prior_v,
            'momentum_ratio': recent_v/prior_v if prior_v is not None and prior_v>0 and recent_v is not None else None,
            'delta_retention': latest/maximum if maximum>0 else 0.,
            'volatility_usd_sqrt_sec': sigma, 'normalized_delta': z}
        payload['feature_hash'] = hashlib.sha256(json.dumps(payload,sort_keys=True,separators=(',',':')).encode()).hexdigest()[:20]
        return payload


class BinnedCalibration:
    """Pre-registered four-bin empirical model; one sample per settled market.

    All observed windows (including no-trade windows) are eligible. The caller
    records a fixed-time observation and only later supplies official outcome.
    A model may never learn an unsettled or future sample before prediction.
    """
    VERSION = 'paper-forward-bins-v1'
    EDGES = (0., 1., 2., 4.)

    def __init__(self, min_markets: int = 30, snapshot: dict | None = None):
        self.min_markets = max(int(min_markets), 1)
        self._samples: dict[str,dict] = {}
        self._bins: dict[str,dict] = {}
        if snapshot:
            if snapshot.get('version') != self.VERSION:
                raise ValueError('unsupported probability model version')
            self._samples = dict(snapshot.get('samples') or {})
            self._bins = dict(snapshot.get('bins') or {})

    @classmethod
    def bin_for(cls, z: float) -> str:
        value = finite(z)
        if value is None:
            raise ValueError('missing normalized delta')
        value = max(0.,value)
        return 'z_ge_4' if value>=4 else 'z_2_4' if value>=2 else 'z_1_2' if value>=1 else 'z_0_1'

    def record(self, market_id: str, *, observed_at: float, end_ts: float,
               side: str, normalized_delta: float, feature_hash: str = '') -> bool:
        if market_id in self._samples:
            return False
        if observed_at>=end_ts or side not in {'UP','DOWN'}:
            raise ValueError('calibration sample must precede official outcome')
        self._samples[market_id] = {'market_id': market_id, 'observed_at': observed_at,
            'end_ts': end_ts, 'side': side, 'bin': self.bin_for(normalized_delta),
            'feature_hash':feature_hash, 'outcome':None, 'resolved_at':None}
        return True

    def resolve(self, market_id: str, winner: str, *, resolved_at: float, source: str) -> bool:
        sample = self._samples.get(market_id)
        if not sample or sample.get('outcome') is not None:
            return False
        if winner not in {'UP','DOWN'} or resolved_at<sample['end_ts'] or not source.startswith('gamma_closed'):
            raise ValueError('only official closed Gamma outcome may train bins')
        sample.update(outcome=winner,resolved_at=resolved_at,source=source)
        bucket = self._bins.setdefault(sample['bin'],{'markets':0,'wins':0,'trained_through':0.})
        bucket['markets']+=1
        bucket['wins']+=int(winner==sample['side'])
        bucket['trained_through']=max(bucket['trained_through'],resolved_at)
        return True

    def estimate(self, z: float | None, *, now: float) -> dict:
        if finite(z) is None:
            return {'available':False,'reason':'PROBABILITY_FEATURE_UNAVAILABLE','markets':0,
                    'min_markets':self.min_markets,'model_version':self.VERSION}
        bin_id = self.bin_for(z)
        bucket=self._bins.get(bin_id) or {}
        n,w=int(bucket.get('markets',0)),int(bucket.get('wins',0))
        base={'bin':bin_id,'markets':n,'min_markets':self.min_markets,
              'model_version':self.VERSION,'trained_through':bucket.get('trained_through')}
        if n<self.min_markets or float(bucket.get('trained_through') or 0)>now:
            return {**base,'available':False,'reason':'PROBABILITY_WARMUP','p_win':None,'p_lower':None}
        p=w/n
        z95=1.96
        center=p+z95*z95/(2*n)
        radius=z95*math.sqrt(p*(1-p)/n+z95*z95/(4*n*n))
        lower=(center-radius)/(1+z95*z95/n)
        return {**base,'available':True,'reason':None,'p_win':p,'p_lower':lower,
                'scope':'forward_official_settled_market_bin','confidence':'wilson_95_lower'}

    def progress(self) -> dict:
        return {'version':self.VERSION,'min_markets_per_bin':self.min_markets,
                'observed_markets':len(self._samples),
                'settled_markets':sum(x.get('outcome') is not None for x in self._samples.values()),
                'bins':{key:{**value,'ready':value['markets']>=self.min_markets} for key,value in self._bins.items()}}

    def snapshot(self) -> dict:
        return {'version':self.VERSION,'min_markets':self.min_markets,
                'samples':self._samples,'bins':self._bins}


def inventory_reason(*, cash: float, quantity: float, price: float, entry_fee: float,
                     budget: float, reserved_buy_usd: float=0., held_cost_usd: float=0.,
                     open_positions: int=0, market_buy_count: int=0,
                     min_size: float=5., max_positions: int=3) -> str | None:
    numbers=[finite(x) for x in (cash,quantity,price,entry_fee,budget,reserved_buy_usd,held_cost_usd)]
    if None in numbers or any(x<0 for x in numbers):
        return 'INVENTORY_UNKNOWN'
    if quantity+1e-9<min_size:
        return 'MINIMUM_ORDER_SIZE'
    if market_buy_count:
        return 'MARKET_ALREADY_ENTERED'
    if open_positions>=max_positions:
        return 'MAXIMUM_OPEN_POSITIONS'
    cost=quantity*price+entry_fee
    if cost+reserved_buy_usd+held_cost_usd>budget+1e-8:
        return 'MARKET_RISK_BUDGET'
    if cost>cash-reserved_buy_usd+1e-8:
        return 'AVAILABLE_CASH'
    return None


def evaluate_filters(features: dict, probability: dict, *, book, quantity: float,
                     executable_cost_usd: float | None, entry_fee_usd: float | None,
                     now: float, policy: FilterPolicy | None=None,
                     exit_fee_reserve_usd: float | None=None) -> dict:
    policy=policy or FilterPolicy()
    reasons=[]
    if not features.get('ready') or features.get('sample_count',0)<policy.history_min_samples or features.get('span_sec',0)<policy.history_min_sec:
        reasons.append('FEATURE_WARMUP')
    if features.get('breakout_hold_sec',0)<policy.breakout_hold_sec or features.get('anchor_crossings',0)>policy.max_anchor_crossings:
        reasons.append('FALSE_BREAKOUT')
    recent=features.get('recent_velocity')
    prior=features.get('prior_velocity')
    ratio=features.get('momentum_ratio')
    if (recent is not None and recent<0 or features.get('delta_retention',0)<policy.momentum_retention
            or prior is not None and prior>0 and ratio is not None and ratio<policy.momentum_decay_ratio):
        reasons.append('MOMENTUM_DECAY')
    bid,ask=finite(getattr(book,'best_bid',None)),finite(getattr(book,'best_ask',None))
    stamped=finite(getattr(book,'fetched_at',None))
    if bid is None or ask is None or ask<=bid or stamped is None or not 0<=now-stamped<=policy.max_book_age_sec:
        reasons.append('STALE_OR_INVALID_BOOK')
    elif ask-bid>policy.max_spread+1e-9:
        reasons.append('WIDE_SPREAD')
    depth=sum(level.size for level in getattr(book,'asks',()) if ask is not None and level.price<=ask+.01+1e-9)
    if depth+1e-9<quantity*policy.depth_multiple:
        reasons.append('INSUFFICIENT_DEPTH')
    net_edge=None
    exit_reserve=max(policy.exit_fee_reserve_per_share,
        exit_fee_reserve_usd/quantity if exit_fee_reserve_usd is not None and quantity>0 else 0.)
    if not probability.get('available'):
        reasons.append(probability.get('reason') or 'PROBABILITY_WARMUP')
    elif quantity<=0 or finite(executable_cost_usd) is None or finite(entry_fee_usd) is None:
        reasons.append('EXECUTABLE_COST_UNAVAILABLE')
    else:
        average=(executable_cost_usd+entry_fee_usd)/quantity
        net_edge=probability['p_lower']-average-exit_reserve-policy.uncertainty_buffer
        if net_edge<policy.min_net_edge_per_share-1e-9:
            reasons.append('INSUFFICIENT_NET_EDGE')
    return {'allow':not reasons,'reasons':list(dict.fromkeys(reasons)),
            'net_edge_per_share':net_edge,'probability':probability,
            'features':features,'fee_scope':'entry_actual_estimate_plus_conservative_exit_reserve',
            'exit_fee_reserve_per_share':exit_reserve,
            'uncertainty_buffer':policy.uncertainty_buffer}
