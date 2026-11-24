from datetime import date, datetime, timezone

from conftest import NOW, quote

from rh_agent import risk
from rh_agent.models import AccountState, Position, Proposal

UNIVERSE = ["AAPL", "MSFT"]


def state(**kw) -> AccountState:
    base = dict(equity=1000.0, buying_power=1000.0)
    base.update(kw)
    return AccountState(**base)


def entry(**kw) -> Proposal:
    base = dict(symbol="AAPL", side="buy", quantity=1, limit_price=100.1, stop_price=95.0,
                target_price=108.5, intent="entry")
    base.update(kw)
    return Proposal(**base)


def test_position_size_respects_risk_and_notional(limits):
    # 1% of 1000 = $10 risk / $5 stop distance = 2 shares; 20% notional cap = 2 shares at $100
    assert risk.position_size(1000, 100, 95, limits) == 2
    # Tight stop: risk allows 10 shares but the 20% notional cap allows only 2
    assert risk.position_size(1000, 100, 99, limits) == 2
    assert risk.position_size(1000, 100, 95, limits, size_factor=0.5) == 1
    assert risk.position_size(1000, 100, 101, limits) == 0  # stop above entry
    assert risk.position_size(1000, 100, 95, limits, size_factor=5) == 2  # factor capped at 1


def test_clean_entry_passes(limits):
    v = risk.check_entry(entry(), state(), quote("AAPL", 100.0), limits, NOW, None, UNIVERSE)
    assert v.approved, v.reasons


def test_entry_rejections(limits):
    q = quote("AAPL", 100.0)
    cases = {
        "short": (entry(side="sell"), state(), q, NOW, None),
        "window": (entry(), state(), q, datetime(2026, 11, 24, 14, 35, tzinfo=timezone.utc), None),  # 9:35 ET
        "weekend": (entry(), state(), q, datetime(2026, 11, 28, 16, 0, tzinfo=timezone.utc), None),
        "universe": (entry(symbol="TSLA"), state(), quote("TSLA", 100.0), NOW, None),
        "spread": (entry(), state(), quote("AAPL", 100.0, spread=1.5), NOW, None),
        "fat finger": (entry(limit_price=103.0, stop_price=98.0, target_price=111.0), state(), q, NOW, None),
        "too big": (entry(quantity=5), state(), q, NOW, None),
        "no stop": (entry(stop_price=None), state(), q, NOW, None),
        "wide stop": (entry(stop_price=80.0, target_price=150.0), state(), q, NOW, None),
        "bad rr": (entry(target_price=102.0), state(), q, NOW, None),
        "earnings": (entry(), state(), q, NOW, date(2026, 11, 26)),
        "daily loss": (entry(), state(realized_pnl_today=-25, unrealized_pnl=-10), q, NOW, None),
        "max orders": (entry(), state(orders_today=6), q, NOW, None),
        "max positions": (entry(), state(positions={s: Position(symbol=s, quantity=1, avg_cost=1)
                                                    for s in "ABCDE"}), q, NOW, None),
        "already held": (entry(), state(positions={"AAPL": Position(symbol="AAPL", quantity=1, avg_cost=1)}),
                         q, NOW, None),
        "penny": (entry(limit_price=3.0, stop_price=2.9, target_price=3.2), state(), quote("AAPL", 3.0, 0.01),
                  NOW, None),
        "no quote": (entry(), state(), None, NOW, None),
    }
    for name, (p, st, qq, now, earn) in cases.items():
        v = risk.check_entry(p, st, qq, limits, now, earn, UNIVERSE)
        assert not v.approved, f"{name} should be rejected"


def test_exit_allowed_even_after_daily_loss(limits):
    st = state(realized_pnl_today=-500, positions={"AAPL": Position(symbol="AAPL", quantity=2, avg_cost=110)})
    p = Proposal(symbol="AAPL", side="sell", quantity=2, limit_price=99.9, intent="exit", exit_reason="stop")
    assert risk.check_exit(p, st, quote("AAPL", 100.0), limits).approved


def test_exit_cannot_oversell_or_sell_unheld(limits):
    st = state(positions={"AAPL": Position(symbol="AAPL", quantity=1, avg_cost=110)})
    over = Proposal(symbol="AAPL", side="sell", quantity=2, limit_price=99.9, intent="exit")
    unheld = Proposal(symbol="MSFT", side="sell", quantity=1, limit_price=99.9, intent="exit")
    assert not risk.check_exit(over, st, quote("AAPL", 100.0), limits).approved
    assert not risk.check_exit(unheld, st, quote("MSFT", 100.0), limits).approved


def test_drawdown(limits):
    assert risk.drawdown_breached(850, 1000, limits)
    assert not risk.drawdown_breached(900, 1000, limits)
    assert not risk.drawdown_breached(900, None, limits)


def test_fractional_sizing(limits):
    frac = limits.model_copy(update={"fractional_shares": True})
    assert risk.position_size(1000, 400, 380, limits) == 0  # whole shares: $10 risk / $20 stop = 0.5
    assert risk.position_size(1000, 400, 380, frac) == 0.5
