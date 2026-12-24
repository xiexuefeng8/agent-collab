"""Local pause and budget accounting. Caller holds the configuration-directory lock."""
import datetime
import time


def paused(state, name):
    rule=(state.get('paused') or {}).get(name)
    return bool(rule and (rule.get('until') is None or rule['until']>time.time()))


def budget_limit(state, name, limits, requested_seconds):
    """Check both daily limits without creating or charging a reservation."""
    day=datetime.date.today().isoformat()
    budget=state.get('budgets',{}).get(day,{}).get(name,{'calls':0,'seconds':0.0,'reserved':{}})
    if limits.get('daily_calls') is not None and budget['calls']>=limits['daily_calls']:
        raise ValueError('已到本地每日调用次数上限；这不是提供商剩余额度')
    seconds=requested_seconds
    if limits.get('daily_seconds') is not None:
        available=limits['daily_seconds']-budget['seconds']-sum(budget['reserved'].values())
        if available<=0.01:
            raise ValueError('已到本地每日时长上限（包含进行中的预留）')
        seconds=min(seconds,available)
    return day,seconds


def reserve(state, name, run_id, limits, requested_seconds):
    day,seconds = budget_limit(state, name, limits, requested_seconds)
    budget=state.setdefault('budgets',{}).setdefault(day,{}).setdefault(name,{'calls':0,'seconds':0.0,'reserved':{}})
    budget['calls']+=1
    budget['reserved'][run_id]=seconds
    return day,seconds


def settle(state, day, name, run_id, elapsed, *, launched=True):
    """Settle only this reservation. No process means no charge or elapsed time."""
    budget=state.get('budgets',{}).get(day,{}).get(name)
    if budget and run_id in budget['reserved']:
        budget['reserved'].pop(run_id)
        if launched:
            budget['seconds'] += max(0, elapsed)
        else:
            budget['calls'] -= 1
