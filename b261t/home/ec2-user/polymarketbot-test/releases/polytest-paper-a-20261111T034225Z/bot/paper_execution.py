"""Deterministic, fee-inclusive counterfactual CLOB execution; no real client.

Maker orders require subsequent, directional trade volume to clear visible
queue ahead. A quote touching a price or a disappearing book level never
creates a fill. Orders reserve cash/shares through cancellation latency.
Every comparison lane must receive the same events and execution settings.
"""
from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass
from decimal import Decimal, ROUND_HALF_UP
import time
from typing import Any

from bot.book import BookLevel, TopOfBook
from bot.execution_costs import FeeSchedule, estimate_execution, number

ZERO=Decimal(0)
EPS=Decimal('0.00000001')
TERMINAL={'FILLED','CANCELLED','REJECTED','EXPIRED','CLOSED_UNFILLED','SETTLED_CANCELLED'}


@dataclass
class PaperOrder:
    order_id: str
    token_id: str
    side: str
    quantity: Decimal
    limit_price: Decimal
    kind: str
    post_only: bool
    submitted_at: float
    eligible_at: float
    status: str='PENDING'
    filled: Decimal=ZERO
    cancel_at: float | None=None
    expiration: float | None=None
    rejection_reason: str | None=None

    @property
    def filled_size(self): return float(self.filled)

    @property
    def remaining_size(self): return float(max(self.quantity-self.filled,ZERO))

    @property
    def terminal(self): return self.status in TERMINAL


class PaperBroker:
    """One isolated cash/inventory/queue ledger for a Paper comparison lane."""
    def __init__(self,starting_cash=100.,schedule=None,*,submission_latency_sec=.1,
                 cancel_latency_sec=.1,max_book_age_sec=1.5,min_size=5.,min_notional=1.,
                 queue_multiplier=1.):
        self._cash=number(starting_cash,'initial Paper cash',minimum=0)
        self.initial_cash=self._cash
        self.default_schedule=schedule
        if schedule is not None and not isinstance(schedule,FeeSchedule):
            raise ValueError('Invalid Paper fee schedule')
        self.submission_latency_sec=float(number(submission_latency_sec,'submission latency',minimum=0))
        self.cancel_latency_sec=float(number(cancel_latency_sec,'cancellation latency',minimum=0))
        self.max_book_age_sec=float(number(max_book_age_sec,'maximum book age',minimum=0))
        self.min_size=number(min_size,'minimum shares',minimum=0)
        self.min_notional=number(min_notional,'minimum BUY notional',minimum=0)
        self.queue_multiplier=number(queue_multiplier,'queue multiplier',minimum=1)
        self.markets={}; self.books={}; self.orders={}; self._positions={}; self.queues={}
        self._book_consumed={}
        self._counter=0; self._fill_counter=0; self._pending_fills=[]
        self._seen=set(); self._seen_queue=deque(); self._settled={}
        self._last_trade_ts={}; self._book_sequence={}; self._watermark=0.
        self.realized=ZERO; self.fees_paid=ZERO; self.coverage_issues=set()

    @property
    def cash(self): return float(self._cash)

    def register_market(self,token,schedule=None,*,tick_size=.01,min_size=None,min_notional=None):
        schedule=schedule or self.default_schedule
        if not isinstance(schedule,FeeSchedule): raise ValueError('Missing explicit market fee schedule')
        tick=number(tick_size,'market tick',minimum=0,maximum=1)
        if tick<=0: raise ValueError('Market tick must be positive')
        self.markets[str(token)]={'schedule':schedule,'tick':tick,
            'min_size':number(self.min_size if min_size is None else min_size,'market minimum size',minimum=0),
            'min_notional':number(self.min_notional if min_notional is None else min_notional,'market minimum notional',minimum=0)}

    def inventory(self,token):
        p=self._positions.get(str(token),(ZERO,ZERO,ZERO))
        reserved=self._reserved_shares(str(token))
        return {'quantity':float(p[0]),'cost_usd':float(p[1]),'entry_fees_usd':float(p[2]),
                'available_quantity':float(max(p[0]-reserved,ZERO)),'reserved_quantity':float(reserved)}

    def _market(self,token):
        token=str(token)
        if token not in self.markets and self.default_schedule is not None:
            self.register_market(token,self.default_schedule)
        return self.markets.get(token)

    def _reserved_shares(self,token,excluding=None):
        return sum((o.quantity-o.filled for o in self.orders.values() if o.token_id==token
            and o.side=='SELL' and o.status not in TERMINAL and o.order_id!=excluding),ZERO)

    def _order_cash_reserve(self,order):
        if order.side!='BUY' or order.status in TERMINAL:return ZERO
        market=self._market(order.token_id)
        left=max(order.quantity-order.filled,ZERO)
        role='MAKER' if order.post_only else 'TAKER'
        return left*order.limit_price+market['schedule'].fee(left,order.limit_price,role=role,conservative=True)

    def reserved_cash(self,excluding=None):
        return sum((self._order_cash_reserve(o) for o in self.orders.values() if o.order_id!=excluding),ZERO)

    def _terminal(self,order,status,reason=None):
        order.status=status; order.rejection_reason=reason
        key=(order.token_id,order.side,str(order.limit_price))
        if not any(o.status not in TERMINAL and o.status!='PENDING' and
                   (o.token_id,o.side,str(o.limit_price))==key for o in self.orders.values()):
            self.queues.pop(key,None)

    def on_book(self,token,book,ts=None,sequence=None):
        token=str(token)
        stamp=float(number(getattr(book,'fetched_at',None) if ts is None else ts,'book timestamp',minimum=0))
        previous=self.books.get(token)
        if previous is not None and stamp<previous.fetched_at:
            self.coverage_issues.add('out_of_order_book');return False
        if sequence is not None:
            seq=number(sequence,'book sequence',minimum=0)
            if token in self._book_sequence and seq<=self._book_sequence[token]:return False
            self._book_sequence[token]=seq
        if not isinstance(book,TopOfBook):raise ValueError('Paper book must be TopOfBook')
        # An explicit receive stamp must not accidentally leave an older/future
        # fetched_at in the estimator. All levels remain immutable.
        self.books[token]=TopOfBook(book.best_bid,book.bid_size,book.best_ask,book.ask_size,
                                  book.bids,book.asks,stamp)
        self._book_consumed[token]={}
        return True

    def get_order(self,order_id):return self.orders.get(str(order_id))

    def submit(self,side,token,qty,limit,kind='FOK',post_only=False,now=None,*,expiration=None):
        now=time.time() if now is None else float(number(now,'submission time',minimum=0))
        self.advance(now)
        token,side,kind=str(token),str(side).upper(),str(kind).upper()
        quantity=number(qty,'order quantity',minimum=0)
        price=number(limit,'order limit',minimum=0,maximum=1)
        # Quoting code often arrives through float arithmetic (e.g. 70*.01).
        # Normalise only sub-nanounit representation noise, never a real tick
        # or lot violation, so the simulated order matches SDK rounding.
        market=self._market(token)
        rounded_q=quantity.quantize(Decimal('.01'),rounding=ROUND_HALF_UP)
        if abs(rounded_q-quantity)<=Decimal('.000000001'):quantity=rounded_q
        if market:
            rounded_p=(price/market['tick']).to_integral_value(rounding=ROUND_HALF_UP)*market['tick']
            if abs(rounded_p-price)<=Decimal('.000000001'):price=rounded_p
        if expiration is not None:expiration=float(number(expiration,'order expiration',minimum=0))
        self._counter+=1
        order=PaperOrder(f'paper-{self._counter}',token,side,quantity,price,kind,bool(post_only),
                         now,now+self.submission_latency_sec,expiration=expiration)
        self.orders[order.order_id]=order
        reason=None
        if token in self._settled:reason='market_already_settled'
        elif side not in {'BUY','SELL'} or kind not in {'FOK','FAK','GTC','GTD'}:reason='invalid_side_or_kind'
        elif market is None:reason='fee_schedule_unavailable'
        elif price<=0 or price>=1 or quantity<=0:reason='invalid_size_or_price'
        elif quantity+EPS<market['min_size']:reason='below_minimum_shares'
        elif quantity%Decimal('.01')!=0:reason='invalid_quantity_step'
        elif price%market['tick']!=0:reason='invalid_tick'
        elif side=='BUY' and quantity*price+EPS<market['min_notional']:reason='below_minimum_notional'
        elif post_only and kind not in {'GTC','GTD'}:reason='post_only_requires_resting_order'
        elif kind=='GTD' and (expiration is None or float(expiration)<=order.eligible_at):reason='invalid_expiration'
        elif side=='SELL' and quantity>self._positions.get(token,(ZERO,ZERO,ZERO))[0]-self._reserved_shares(token,order.order_id)+EPS:
            reason='insufficient_available_shares'
        elif side=='BUY' and self._order_cash_reserve(order)>self._cash-self.reserved_cash(order.order_id)+EPS:
            reason='insufficient_available_cash'
        if reason:self._terminal(order,'REJECTED',reason)
        elif self.submission_latency_sec==0:self.advance(now)
        return order

    def cancel(self,order_id,now=None):
        now=time.time() if now is None else float(number(now,'cancel time',minimum=0))
        self.advance(now)
        order=self.orders.get(str(order_id))
        if order is None:return False
        if order.status in TERMINAL:return order.status in {'CANCELLED','FILLED','EXPIRED'}
        if order.cancel_at is None:order.cancel_at=now+self.cancel_latency_sec
        if order.status!='PENDING':order.status='CANCEL_PENDING'
        if self.cancel_latency_sec==0:self.advance(now)
        return True

    def _fresh_book(self,order,now):
        book=self.books.get(order.token_id)
        if book is None or book.fetched_at<=0 or now-book.fetched_at>self.max_book_age_sec or book.fetched_at>now+.25:
            return None
        return book

    def _activate(self,order,now):
        book=self._fresh_book(order,now)
        if book is None:
            self._terminal(order,'REJECTED','book_stale_or_unavailable');return
        crossed=(order.side=='BUY' and book.best_ask is not None and order.limit_price>=number(book.best_ask,'best ask')) or (
            order.side=='SELL' and book.best_bid is not None and order.limit_price<=number(book.best_bid,'best bid'))
        if order.post_only and crossed:
            self._terminal(order,'REJECTED','post_only_would_cross');return
        if order.kind in {'FOK','FAK'} or crossed:
            consumed=self._book_consumed.setdefault(order.token_id,{})
            def left(levels,side):
                return tuple(BookLevel(l.price,max(float(number(l.size,'book shares')-
                    consumed.get((side,str(number(l.price,'book price'))),ZERO)),0.)) for l in levels)
            executable=TopOfBook(book.best_bid,book.bid_size,book.best_ask,book.ask_size,
                                 left(book.bids,'SELL'),left(book.asks,'BUY'),book.fetched_at)
            estimate=estimate_execution(executable,order.side,order.quantity-order.filled,order.limit_price,
                self.markets[order.token_id]['schedule'],now=now,max_book_age_sec=self.max_book_age_sec,
                require_complete=order.kind=='FOK',conservative_fees=False)
            if not estimate.available:
                if order.kind in {'FOK','FAK'}:
                    self._terminal(order,'CLOSED_UNFILLED',estimate.reason);return
            else:
                for p,q,_fee in estimate.levels:
                    previous=order.filled
                    self._fill(order,number(q,'fill quantity'),number(p,'fill price'),'TAKER',now)
                    actual=order.filled-previous
                    key=(order.side,str(number(p,'fill price')))
                    consumed[key]=consumed.get(key,ZERO)+actual
                if order.status=='FILLED':return
            if order.kind in {'FOK','FAK'}:
                self._terminal(order,'CANCELLED','unfilled_immediate_remainder');return
        order.status='CANCEL_PENDING' if order.cancel_at is not None else 'OPEN'
        key=(order.token_id,order.side,str(order.limit_price))
        if key not in self.queues:
            levels=book.bids if order.side=='BUY' else book.asks
            visible=sum((number(x.size,'visible queue',minimum=0) for x in levels
                         if number(x.price,'visible price')==order.limit_price),ZERO)
            self.queues[key]=visible*self.queue_multiplier

    def advance(self,now):
        now=float(number(now,'simulation time',minimum=0))
        if now+1e-9<self._watermark:
            self.coverage_issues.add('out_of_order_time');return
        self._watermark=max(self._watermark,now)
        for order in sorted(self.orders.values(),key=lambda o:(o.eligible_at,o.submitted_at,o.order_id)):
            if order.status in TERMINAL:continue
            # A delayed scheduler must not execute a pending order against a
            # later book after its cancellation/expiry has already completed.
            # No historical fill evidence exists to backdate that execution.
            if order.cancel_at is not None and order.cancel_at<=now:
                self._terminal(order,'CANCELLED');continue
            if order.expiration is not None and float(order.expiration)<=now:
                self._terminal(order,'EXPIRED');continue
            if order.status=='PENDING' and order.eligible_at<=now:
                self._activate(order,now)
            if order.status in TERMINAL:continue
            if order.cancel_at is not None and order.cancel_at<=now:
                self._terminal(order,'CANCELLED');continue
            if order.expiration is not None and float(order.expiration)<=now:
                self._terminal(order,'EXPIRED')

    def _remember(self,key):
        if key in self._seen:return False
        self._seen.add(key);self._seen_queue.append(key)
        while len(self._seen_queue)>10000:self._seen.discard(self._seen_queue.popleft())
        return True

    def on_trade(self,token,price,size,aggressor,ts,event_id,received_at=None):
        token=str(token);stamp=float(number(ts,'trade time',minimum=0))
        price=number(price,'trade price',minimum=0,maximum=1)
        volume=number(size,'trade size',minimum=0)
        direction=str(aggressor).upper()
        if not event_id:
            self.coverage_issues.add('trade_identity_missing');return []
        key=f'trade:{token}:{event_id}'
        if key in self._seen:return []
        if stamp+1e-9<self._last_trade_ts.get(token,0):
            self.coverage_issues.add('out_of_order_trade');self._remember(key);return []
        if received_at is not None:
            received=float(number(received_at,'trade receipt time',minimum=0))
            if received-stamp>self.max_book_age_sec or stamp-received>.25:
                self.coverage_issues.add('delayed_or_future_trade');self._remember(key);return []
        # Different token streams may arrive interleaved. The replay timestamp
        # is the observed event time; prior wall-clock advance never rewinds.
        self.advance(max(stamp,self._watermark))
        self._last_trade_ts[token]=stamp
        self._remember(key)
        if token in self._settled or direction not in {'BUY','SELL'} or volume<=0:return []
        resting_side='BUY' if direction=='SELL' else 'SELL'
        eligible=[o for o in self.orders.values() if o.token_id==token and o.side==resting_side and
                  o.status in {'OPEN','CANCEL_PENDING'} and o.eligible_at<stamp and
                  ((o.side=='BUY' and price<=o.limit_price) or (o.side=='SELL' and price>=o.limit_price))]
        eligible.sort(key=lambda o:((-o.limit_price if o.side=='BUY' else o.limit_price),o.submitted_at,o.order_id))
        start=len(self._pending_fills);cleared=set()
        for order in eligible:
            if volume<=0:break
            level=(token,order.side,str(order.limit_price))
            if level not in cleared:
                ahead=self.queues.get(level,ZERO)
                consumed=min(ahead,volume);volume-=consumed
                self.queues[level]=max(ahead-consumed,ZERO)
                cleared.add(level)
            if volume<=0 or self.queues.get(level,ZERO)>0:continue
            qty=min(order.quantity-order.filled,volume)
            if qty>0:
                self._fill(order,qty,order.limit_price,'MAKER',stamp)
                volume-=qty
        return list(self._pending_fills[start:])

    def _fill(self,order,qty,price,role,stamp):
        qty=min(qty,order.quantity-order.filled)
        if qty<=0:return
        fee=self.markets[order.token_id]['schedule'].fee(qty,price,role=role)
        gross=qty*price
        shares,cost,entry_fees=self._positions.get(order.token_id,(ZERO,ZERO,ZERO))
        realized=ZERO;released=ZERO
        if order.side=='BUY':
            spend=gross+fee
            # Reservations protect this path; this final invariant also catches
            # corrupted snapshots or incompatible rounding before fake fills.
            if spend>self._cash-self.reserved_cash(order.order_id)+EPS:
                self._terminal(order,'REJECTED','cash_invariant');return
            self._cash-=spend
            self._positions[order.token_id]=(shares+qty,cost+gross,entry_fees+fee)
            delta=-spend
        else:
            if qty>shares-self._reserved_shares(order.token_id,order.order_id)+EPS:
                self._terminal(order,'REJECTED','share_invariant');return
            fraction=qty/shares
            allocated_cost=cost*fraction;allocated_fee=entry_fees*fraction
            released=allocated_cost+allocated_fee
            delta=gross-fee;self._cash+=delta;realized=delta-released
            self._positions[order.token_id]=(max(shares-qty,ZERO),max(cost-allocated_cost,ZERO),max(entry_fees-allocated_fee,ZERO))
        self.realized+=realized;self.fees_paid+=fee
        order.filled+=qty
        if order.quantity-order.filled<=EPS:self._terminal(order,'FILLED')
        self._fill_counter+=1
        self._pending_fills.append({'fill_id':f'paper-fill-{self._fill_counter}', 'order_id':order.order_id,
            'token_id':order.token_id,'side':order.side,'quantity':float(qty),'size':float(qty),
            'price':float(price),'gross_amount_usd':float(gross),'fee_usd':-float(fee),
            'cashflow_usd':float(delta),'net_cashflow_usd':float(delta),'realized_pnl_usd':float(realized),
            'cost_basis_released_usd':float(released),'ts':stamp,'liquidity_role':role,
            'cashflow_fee_inclusive':True,'source':'pessimistic_paper_execution_v1'})

    def settle(self,token,payout,now,event_id):
        token=str(token);price=number(payout,'resolved payout',minimum=0,maximum=1)
        if price not in {ZERO,Decimal(1)}:raise ValueError('Settlement requires official binary payout 0 or 1')
        if not event_id:raise ValueError('Settlement identity is required')
        key=f'settle:{token}:{event_id}'
        if key in self._seen or token in self._settled:return []
        now=float(number(now,'settlement time',minimum=0));self.advance(now)
        for order in list(self.orders.values()):
            if order.token_id==token and order.status not in TERMINAL:self._terminal(order,'SETTLED_CANCELLED')
        self._remember(key);self._settled[token]={'payout':float(price),'ts':now}
        shares,cost,fees=self._positions.get(token,(ZERO,ZERO,ZERO))
        if shares<=0:return []
        delta=shares*price;realized=delta-cost-fees
        self._cash+=delta;self.realized+=realized;self._positions[token]=(ZERO,ZERO,ZERO)
        self._fill_counter+=1
        fill={'fill_id':f'paper-fill-{self._fill_counter}','order_id':None,'token_id':token,'side':'REDEEM',
            'quantity':float(shares),'size':float(shares),'price':float(price),'gross_amount_usd':float(delta),
            'fee_usd':0.,'cashflow_usd':float(delta),'net_cashflow_usd':float(delta),
            'realized_pnl_usd':float(realized),'cost_basis_released_usd':float(cost+fees),
            'ts':now,'liquidity_role':'SETTLEMENT','cashflow_fee_inclusive':True,
            'source':'pessimistic_paper_execution_v1'}
        self._pending_fills.append(fill);return [fill]

    def drain_fills(self):
        fills=self._pending_fills;self._pending_fills=[];return fills

    def snapshot(self):
        orders=[]
        for order in self.orders.values():
            item=asdict(order)
            for key,value in list(item.items()):
                if isinstance(value,Decimal):item[key]=str(value)
            orders.append(item)
        books={token:{'best_bid':b.best_bid,'bid_size':b.bid_size,'best_ask':b.best_ask,'ask_size':b.ask_size,
                      'bids':[[l.price,l.size] for l in b.bids],'asks':[[l.price,l.size] for l in b.asks],
                      'fetched_at':b.fetched_at} for token,b in self.books.items()}
        positions={token:{**self.inventory(token),'quantity_decimal':str(p[0]),'cost_decimal':str(p[1]),
                          'entry_fees_decimal':str(p[2])} for token,p in self._positions.items()}
        return {'schema_version':1,'simulation_model':'pessimistic_paper_execution_v1',
            'cash':self.cash,'cash_decimal':str(self._cash),'initial_cash_decimal':str(self.initial_cash),
            'realized_pnl_usd':float(self.realized),'realized_decimal':str(self.realized),
            'fees_paid_usd':float(self.fees_paid),'fees_decimal':str(self.fees_paid),
            'reserved_cash_usd':float(self.reserved_cash()),'positions':positions,'orders':orders,
            'simulation_coverage_complete':not self.coverage_issues,'coverage_issues':sorted(self.coverage_issues),
            'config':{'submission_latency_sec':self.submission_latency_sec,'cancel_latency_sec':self.cancel_latency_sec,
                'max_book_age_sec':self.max_book_age_sec,'min_size':str(self.min_size),
                'min_notional':str(self.min_notional),'queue_multiplier':str(self.queue_multiplier)},
            'markets':{token:{'schedule':asdict(m['schedule']),'tick':str(m['tick']),
                'min_size':str(m['min_size']),'min_notional':str(m['min_notional'])} for token,m in self.markets.items()},
            'default_schedule':asdict(self.default_schedule) if self.default_schedule else None,
            'books':books,'queues':[[*key,str(value)] for key,value in self.queues.items()],
            'book_consumed':{token:[[side,price,str(q)] for (side,price),q in levels.items()]
                             for token,levels in self._book_consumed.items()},
            'processed_event_ids':list(self._seen_queue),'settled':dict(self._settled),
            'last_trade_ts':dict(self._last_trade_ts),'book_sequence':{k:str(v) for k,v in self._book_sequence.items()},
            'watermark':self._watermark,'counter':self._counter,'fill_counter':self._fill_counter,
            'pending_fills':list(self._pending_fills)}

    @classmethod
    def from_snapshot(cls,payload):
        if not isinstance(payload,dict) or payload.get('schema_version')!=1:
            raise ValueError('Unsupported Paper broker snapshot')
        config=payload['config'];schedule=payload.get('default_schedule')
        broker=cls(payload['initial_cash_decimal'],FeeSchedule(**schedule) if schedule else None,**config)
        broker._cash=number(payload['cash_decimal'],'saved cash',minimum=0)
        broker.realized=number(payload['realized_decimal'],'saved realized')
        broker.fees_paid=number(payload['fees_decimal'],'saved fees',minimum=0)
        for token,m in payload['markets'].items():
            broker.register_market(token,FeeSchedule(**m['schedule']),tick_size=m['tick'],
                                   min_size=m['min_size'],min_notional=m['min_notional'])
        for token,p in payload['positions'].items():
            broker._positions[token]=(number(p['quantity_decimal'],'saved shares',minimum=0),
                number(p['cost_decimal'],'saved cost',minimum=0),number(p['entry_fees_decimal'],'saved entry fees',minimum=0))
        for item in payload['orders']:
            values=dict(item)
            for key in ('quantity','limit_price','filled'):values[key]=number(values[key],'saved order '+key,minimum=0)
            order=PaperOrder(**values)
            if order.filled>order.quantity+EPS:raise ValueError('Saved filled quantity exceeds order')
            broker.orders[order.order_id]=order
        for token,b in payload['books'].items():
            broker.books[token]=TopOfBook(b['best_bid'],b['bid_size'],b['best_ask'],b['ask_size'],
                tuple(BookLevel(*v) for v in b['bids']),tuple(BookLevel(*v) for v in b['asks']),b['fetched_at'])
        broker.queues={(t,s,p):number(q,'saved queue',minimum=0) for t,s,p,q in payload['queues']}
        broker._book_consumed={token:{(side,price):number(q,'consumed depth',minimum=0) for side,price,q in rows}
                               for token,rows in (payload.get('book_consumed') or {}).items()}
        for key in payload['processed_event_ids']:broker._remember(str(key))
        broker._settled=dict(payload['settled']);broker._last_trade_ts=dict(payload['last_trade_ts'])
        broker._book_sequence={k:number(v,'saved sequence',minimum=0) for k,v in payload['book_sequence'].items()}
        broker._watermark=float(payload['watermark']);broker._counter=int(payload['counter'])
        broker._fill_counter=int(payload['fill_counter']);broker._pending_fills=list(payload['pending_fills'])
        broker.coverage_issues=set(payload.get('coverage_issues') or [])
        if broker.reserved_cash()>broker._cash+EPS:raise ValueError('Saved cash reservations exceed balance')
        for token,p in broker._positions.items():
            if broker._reserved_shares(token)>p[0]+EPS:raise ValueError('Saved share reservations exceed inventory')
        return broker
