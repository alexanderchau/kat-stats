#!/usr/bin/env python3
"""
Recompute snapshot holder counts for past days from archive state.

From ~2026-09-29 the public RPC's 429s made reads fail, the old code counted
each failure as a zero balance, and snapshots.json recorded counts as low as
2,384 when the true figure was ~4,250. This reads the chain as of 23:59:59 UTC
on each given day and rebuilds `count` (unique vKAT ∪ avKAT holders, the same
number indexer.py writes, with the same holder rules from holders.py: dust
floor, excluded protocol contracts, Morpho collateral credited to borrowers).
Days whose reads don't all resolve, whose lock sum doesn't match the escrow, or
whose Morpho positions don't add up to Morpho's avKAT balance are reported and
left unchanged.

The avKAT candidates are every address in any avKAT Transfer and the Morpho
(market, user) pairs from every SupplyCollateral, both scanned fresh up to the
chain head: a superset of the holders on any past day.

Usage:
    python3 backfill_holder_counts.py DAY [DAY ...] [--write]
    python3 backfill_holder_counts.py --all [--write]     # every day in snapshots.json
"""
import json, sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import rpc
import fileio
from config import (KATANA_RPC, LOCK_NFT, VOTING_ESCROW, KAT_DECIMALS,
                    KAT_BASE_ADDR, AVKAT_ADDR, EXCLUDE_STAKERS, HOLDER_MIN_BALANCE,
                    MORPHO_BLUE, MORPHO_SCAN_START, DEPLOY_BLOCK, LOG_CHUNK,
                    TRANSFER_TOPIC, ZERO_ADDR)
from integrity import holder_count_problems, lookthrough_problems
from holders import apply_lookthrough, holder_sets
from morpho import scan_morpho_avkat, morpho_positions
from scanners import scan_avkat_holders

SNAP_PATH = Path(__file__).parent / 'snapshots.json'
MULTICALL_CHUNK = 1000    # cheap view calls; 4x fewer RPC calls than rpc.multicall's default
SCAN_CHUNK = 200_000      # avKAT Transfers are sparse; the RPC accepts this range
WORKERS = 3               # days in parallel; the public RPC allows ~7 calls/s


def block_at(ts, head=None):
    """Last block with timestamp <= ts.

    Katana makes ~1 block a second, so interpolating on timestamps lands within
    a few blocks; alternating with bisection bounds the worst case.
    """
    def stamp(n):
        b = rpc.rpc_call(KATANA_RPC, 'eth_getBlockByNumber', [hex(n), False], retries=8)
        return int(b['timestamp'], 16)
    lo, hi = 1, head or rpc.get_block_number(KATANA_RPC)
    t_lo, t_hi = stamp(lo), stamp(hi)
    if ts >= t_hi:
        return hi
    step = 0
    while hi - lo > 1:          # invariant: stamp(lo) <= ts < stamp(hi)
        if step % 2 == 0 and t_hi > t_lo:
            guess = lo + (ts - t_lo) * (hi - lo) // (t_hi - t_lo)
            guess = min(max(guess, lo + 1), hi - 1)
        else:
            guess = (lo + hi) // 2
        t = stamp(guess)
        if t <= ts:
            lo, t_lo = guess, t
            # Blocks are at least a second apart, so ts - t more blocks can't overshoot by much.
            probe = min(guess + (ts - t) + 1, hi - 1)
            if probe > lo:
                tp = stamp(probe)
                if tp <= ts:
                    lo, t_lo = probe, tp
                else:
                    hi, t_hi = probe, tp
        else:
            hi, t_hi = guess, t
        step += 1
    return lo


def counts_at(block, avkat_candidates, morpho_pairs):
    tag = hex(block)
    pad = rpc._word
    r = rpc.rpc_call(KATANA_RPC, 'eth_call', [{'to': LOCK_NFT, 'data': '0x18160ddd'}, tag], retries=8)
    total = int(r, 16)
    ids = rpc.multicall(KATANA_RPC, [(LOCK_NFT, '0x4f6ccce7' + pad(i)) for i in range(total)], block=tag, chunk=MULTICALL_CHUNK)
    unresolved = ids.count(None)
    token_ids = [rpc.decode_uint(x) for x in ids if x is not None and x[0]]
    calls = []
    for tid in token_ids:
        calls += [(LOCK_NFT, '0x6352211e' + pad(tid)), (VOTING_ESCROW, '0xb45a3c0e' + pad(tid))]
    res = rpc.multicall(KATANA_RPC, calls, block=tag, chunk=MULTICALL_CHUNK)
    owners, lock_sum = {}, 0.0
    for k in range(len(token_ids)):
        o, l = res[2 * k], res[2 * k + 1]
        if o is None or l is None:
            unresolved += 1
            continue
        if not o[0] or not l[0] or len(l[1]) < 66:
            continue
        amount = int(l[1][2:66], 16) / 10 ** KAT_DECIMALS
        lock_sum += amount
        owner = '0x' + o[1][26:66].lower()
        owners[owner] = owners.get(owner, 0.0) + amount

    cands = sorted(avkat_candidates)
    bals = rpc.multicall(KATANA_RPC, [rpc.balance_of_call(AVKAT_ADDR, a) for a in cands], block=tag, chunk=MULTICALL_CHUNK)
    vals = [rpc.decode_uint(x, KAT_DECIMALS) for x in bals]
    unresolved += vals.count(None)
    avkat = {a: v for a, v in zip(cands, vals) if v}

    pos, pos_unresolved = morpho_positions(KATANA_RPC, MORPHO_BLUE, morpho_pairs, KAT_DECIMALS, block=tag)
    ve, morpho_bal = (rpc.decode_uint(x, KAT_DECIMALS) for x in rpc.multicall(KATANA_RPC, [
        rpc.balance_of_call(KAT_BASE_ADDR, VOTING_ESCROW),
        rpc.balance_of_call(AVKAT_ADDR, MORPHO_BLUE)], block=tag, chunk=MULTICALL_CHUNK))
    vk, av = holder_sets(owners, apply_lookthrough(avkat, pos), EXCLUDE_STAKERS, HOLDER_MIN_BALANCE)
    problems = holder_count_problems(lock_sum, ve, unresolved)
    problems += lookthrough_problems(sum(pos.values()), morpho_bal, True, pos_unresolved)
    return {'vkat': len(vk), 'avkat': len(av), 'count': len(vk | av),
            'viaMorpho': sum(1 for v in pos.values() if v >= HOLDER_MIN_BALANCE)}, problems


def main():
    days = [a for a in sys.argv[1:] if not a.startswith('--')]
    write = '--write' in sys.argv
    snaps = json.loads(SNAP_PATH.read_text())
    if '--all' in sys.argv:
        days = sorted(snaps)

    head = rpc.get_block_number(KATANA_RPC)
    scan_state = {}
    cands, cands_block = scan_avkat_holders(scan_state, {}, KATANA_RPC, AVKAT_ADDR, TRANSFER_TOPIC,
                                            ZERO_ADDR, DEPLOY_BLOCK, SCAN_CHUNK)
    pairs, pairs_ok = scan_morpho_avkat(scan_state, KATANA_RPC, MORPHO_BLUE, AVKAT_ADDR,
                                        MORPHO_SCAN_START, head)
    if cands_block < head or not pairs_ok:
        sys.exit('candidate scans did not reach the chain head; rerun')

    def one(day):
        ts = int(datetime.strptime(day + ' 23:59:59', '%Y-%m-%d %H:%M:%S')
                 .replace(tzinfo=timezone.utc).timestamp())
        block = block_at(ts, head)
        return day, block, *counts_at(block, cands, pairs)

    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        results = sorted(ex.map(one, days))
    for day, block, got, problems in results:
        old = snaps.get(day, {}).get('count')
        if problems:
            print(f'{day} block {block:,}: SKIPPED ({"; ".join(problems)})', flush=True)
            continue
        print(f'{day} block {block:,}: {got["vkat"]:,} vKAT / {got["avkat"]:,} avKAT / '
              f'{got["count"]:,} unique, {got["viaMorpho"]} via Morpho (snapshot had {old})', flush=True)
        if write and day in snaps:
            snaps[day]['count'] = got['count']
    if write:
        fileio.save_json(SNAP_PATH, snaps, compact=False)
        print(f'wrote {SNAP_PATH.name}')


if __name__ == '__main__':
    main()
