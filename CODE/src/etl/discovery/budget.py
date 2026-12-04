"""Crash-safe per-call budget reservations in the existing accounting file.

Successful metered responses commit once. Failed/ambiguous calls remain reserved
as uncertain, never silently refunded; old-month reservations retain history but
do not consume the new local-calendar month. This is configured usage, not billing.
"""
import uuid
from src.workflow import discovery_settings as settings

METERED_PROVIDERS = {'brave', 'serpapi', 'greenhouse', 'lever', 'ashby'}


def reserve(provider, *, operation_key=None):
    if provider not in METERED_PROVIDERS:raise ValueError('Only metered Discovery providers reserve quota')
    token=operation_key or uuid.uuid4().hex
    def claim(block):
        ledger=block.setdefault('reservations',{})
        if token in ledger:
            if ledger[token]['provider']!=provider:raise ValueError('Reservation key belongs to another provider')
            return {**ledger[token],'token':token,'replayed':True}
        month=settings.current_usage_month()
        usage=block.get('usage',{}).get(provider,{})
        count=int(usage.get('count') or 0) if not usage.get('month') or usage['month']==month else 0
        limit=int(block.get('budgets',{}).get(provider+'_monthly',settings.DEFAULTS['budgets'][provider+'_monthly']))
        pending=sum(r['provider']==provider and r['month']==month and r['status'] in {'reserved','uncertain'} for r in ledger.values())
        if count+pending>=limit:return {'allowed':False,'reason':f'budget exhausted ({count}+{pending}/{limit})'}
        ledger[token]={'provider':provider,'month':month,'status':'reserved','allowed':True}
        return {**ledger[token],'token':token,'replayed':False}
    return settings.mutate_discovery(claim)


def settle(token, outcome):
    if outcome not in {'committed','uncertain','not_sent'}:raise ValueError('Unknown reservation outcome')
    def finish(block):
        record=block.setdefault('reservations',{}).get(token)
        if record is None:raise ValueError('Unknown budget reservation')
        if record['status'] in {'committed','not_sent'}:return dict(record)
        record['status']=outcome
        if outcome=='committed':
            usage=block.setdefault('usage',{});entry=usage.setdefault(record['provider'],{})
            # An older in-flight call must not reset a newer month's counter.
            if record['month']==settings.current_usage_month():
                count=int(entry.get('count') or 0) if not entry.get('month') or entry['month']==record['month'] else 0
                entry.update(month=record['month'],count=count+1)
        return dict(record)
    return settings.mutate_discovery(finish)


def metered_call(provider, call, *, before_send=None):
    reservation=reserve(provider)
    if not reservation['allowed']:return None,reservation['reason']
    if reservation.get('replayed'):raise RuntimeError('Existing reservation requires reconciliation, not another call')
    if before_send is not None:
        try:
            before_send()
        except Exception:
            settle(reservation["token"], "not_sent")
            raise
    try:payload=call()
    except Exception:
        settle(reservation['token'],'uncertain')
        raise
    settle(reservation['token'],'committed')
    return payload,''
