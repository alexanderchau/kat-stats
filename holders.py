"""
KAT Farmer — who counts as a vKAT / avKAT holder (pure functions, no RPC).

indexer.py (live counts + stakers table) and backfill_holder_counts.py (past
days) both go through here so the two can't drift apart.

Rules:
  * A holder needs at least HOLDER_MIN_BALANCE of a token. Withdrawing from
    avKAT leaves wei-level share dust (1e-18 .. 1e-7) in ~60 wallets that no
    longer stake anything; counting them inflated the total by ~1.5%.
  * Protocol contracts in `exclude` (avKAT strategy, voting escrow, Morpho
    Blue) are never holders themselves.
  * Morpho Blue holds avKAT as collateral for its borrowers (72% of all avKAT
    on 2026-12-03). Those borrowers are the stakers, so their collateral is
    credited to them ("look-through") and Morpho's own balance is excluded.
"""


def apply_lookthrough(avkat_balances, wrapper_positions):
    """Return {addr: avKAT} with each wrapper user's position added to their balance.

    avkat_balances: {addr: avKAT held directly}
    wrapper_positions: {addr: avKAT held for them inside a wrapper (Morpho collateral)}
    The wrapper's own address must be in the exclude set passed to holder_sets.
    """
    out = dict(avkat_balances)
    for addr, amount in wrapper_positions.items():
        out[addr] = out.get(addr, 0.0) + amount
    return out


def holder_sets(vkat_amounts, avkat_amounts, exclude, min_balance):
    """Return (vkat_holders, avkat_holders) as sets of lowercase addresses."""
    vk = {a.lower() for a, v in vkat_amounts.items() if v >= min_balance}
    av = {a.lower() for a, v in avkat_amounts.items() if v >= min_balance}
    return vk - exclude, av - exclude
