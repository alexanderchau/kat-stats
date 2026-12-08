#!/usr/bin/env python3
"""
KAT Farmer Indexer
Scans Katana + ETH mainnet, writes data.json consumed by index.html.

Usage:
    python3 indexer.py              # incremental (only new blocks)
    python3 indexer.py --full       # ignore state.json, rescan from genesis

State is persisted in state.json so each run only fetches new blocks.
"""

import json, argparse
from pathlib import Path
from datetime import datetime, timezone, timedelta

from config import (
    KATANA_RPC, ETH_RPC, LOG_CHUNK, ETH_LOG_CHUNK,
    DISTRIBUTOR_ADDR, CLAIMED_TOPIC, TRANSFER_TOPIC,
    SWAP_V3_TOPIC, SWAP_V2_TOPIC,
    DEPLOY_BLOCK, KAT_ADDR, AVKAT_ADDR, KAT_DECIMALS,
    KAT_TOKENS, KAT_POOL_ADDRS, BRIDGE_DESTS, ZERO_ADDR,
    VOTING_ESCROW, LOCK_NFT, STAKE_DESTS,
    KAT_ETH_ADDR, ETH_KAT_START,
    KAT_BASE_ADDR, BUYER_MIN_KAT, STAKER_MIN_KAT, EXCLUDE_STAKERS,
    HOLDER_MIN_BALANCE, MORPHO_BLUE, MORPHO_SCAN_START,
)
import rpc
import fileio
from scanners import (
    scan_claimed, scan_transfers, scan_avkat_holders, scan_cex,
)
from balances import get_fresh_balances, get_eth_balances, enumerate_vkat_locks, enumerate_exit_queue
from builders import build_output, build_buyers_output, build_stakers_output
from integrity import holder_count_problems, lookthrough_problems, merge_snapshot
from holders import apply_lookthrough, holder_sets
from morpho import scan_morpho_avkat, morpho_positions

SCRIPT_DIR = Path(__file__).parent
STATE_PATH = SCRIPT_DIR / 'state.json'
DATA_PATH  = SCRIPT_DIR / 'data.json'

# Full defaults dict — defines the state schema with all keys.
# load_state merges loaded JSON against this, so old state.json files
# with missing keys still work.
STATE_DEFAULTS = {
    'katanaBlock':     DEPLOY_BLOCK - 1,
    'ethBlock':        ETH_KAT_START - 1,
    'claimedByAddr':   {},
    'dumpRaw':         {},
    'cexByAddr':       {},
    'buyRaw':          {},
    'stakeRaw':        {},
    'avkatHolders':    [],
    'avkatHolderBlock': DEPLOY_BLOCK - 1,
    'morphoAvkatMarkets': [],
    'morphoAvkatPairs':   [],
    'morphoAvkatBlock':   MORPHO_SCAN_START - 1,
}


def load_addresses():
    """Load the tracked address list from addresses.json."""
    path = SCRIPT_DIR / 'addresses.json'
    data = fileio.load_json(path)
    if not data or 'addresses' not in data:
        import sys
        sys.exit('ERROR: addresses.json missing or invalid')
    addrs = data['addresses']
    print(f'  Loaded {len(addrs)} addresses from addresses.json')
    return addrs


def main():
    parser = argparse.ArgumentParser(description='KAT Farmer Indexer')
    parser.add_argument('--full', action='store_true',
                        help='Rescan from genesis (ignore state.json)')
    args = parser.parse_args()

    print('KAT Farmer Indexer')
    print('=' * 50)

    addresses   = load_addresses()
    addr_set    = set(addresses)
    addr_data   = fileio.load_json(SCRIPT_DIR / 'addresses.json', {})
    cex_wallets = set(addr_data.get('cex_wallets', []))
    print(f'  Loaded {len(cex_wallets)} CEX wallets from addresses.json')
    print()

    if args.full:
        state = dict(STATE_DEFAULTS)
        print('  --full: starting from genesis')
    else:
        state = fileio.load_state(STATE_PATH, STATE_DEFAULTS)
        print(f'  State: katana={state["katanaBlock"]:,}, eth={state["ethBlock"]:,}')
    print()

    print('1/6 Scanning Claimed events…')
    claimed_by_addr, latest_katana = scan_claimed(
        state, addr_set, KATANA_RPC,
        DISTRIBUTOR_ADDR, CLAIMED_TOPIC, KAT_TOKENS, LOG_CHUNK,
    )
    state['claimedByAddr'] = claimed_by_addr
    print()

    print('2/6 Scanning Transfer events (dump + buyers + staking)…')
    dump_raw, buy_raw, stake_raw = scan_transfers(
        state, addr_set, cex_wallets, latest_katana, KATANA_RPC,
        KAT_TOKENS, KAT_POOL_ADDRS, TRANSFER_TOPIC,
        SWAP_V3_TOPIC, SWAP_V2_TOPIC,
        STAKE_DESTS, VOTING_ESCROW, BRIDGE_DESTS, ZERO_ADDR, LOG_CHUNK,
    )
    state['dumpRaw']  = dump_raw
    state['buyRaw']   = buy_raw
    state['stakeRaw'] = stake_raw
    print()

    print('3/6 Scanning aVKAT holders (share token transfers)…')
    avkat_holders, avkat_block = scan_avkat_holders(
        state, stake_raw, KATANA_RPC,
        AVKAT_ADDR, TRANSFER_TOPIC, ZERO_ADDR, DEPLOY_BLOCK, LOG_CHUNK,
    )
    state['avkatHolders']     = list(avkat_holders)
    state['avkatHolderBlock'] = avkat_block
    morpho_pairs, morpho_scan_ok = scan_morpho_avkat(
        state, KATANA_RPC, MORPHO_BLUE, AVKAT_ADDR, MORPHO_SCAN_START, avkat_block,
    )
    print()

    print('4/6 Scanning ETH mainnet CEX transfers…')
    cex_by_addr, latest_eth = scan_cex(
        state, addr_set, cex_wallets, dump_raw, ETH_RPC,
        KAT_ETH_ADDR, TRANSFER_TOPIC, ETH_LOG_CHUNK,
    )
    state['cexByAddr'] = cex_by_addr
    print()

    state['katanaBlock'] = latest_katana
    state['ethBlock']    = latest_eth

    extra_addrs = set(buy_raw.keys()) | set(stake_raw.keys())
    print('5/6 Fetching fresh balances…')
    addr_balances, dest_balances, dest_types, unresolved_addrs = get_fresh_balances(
        addresses, dump_raw, extra_addrs, KATANA_RPC,
        KAT_TOKENS, AVKAT_ADDR, KAT_POOL_ADDRS, STAKE_DESTS,
        BRIDGE_DESTS, DISTRIBUTOR_ADDR,
    )
    bridged_addrs = [a for a in addresses if dump_raw.get(a, {}).get('bridged', 0) > 0]
    eth_balances = get_eth_balances(bridged_addrs, ETH_RPC, KAT_ETH_ADDR)
    print()

    fileio.save_json(STATE_PATH, state, compact=True)
    print(f'  Saved state.json (katana={state["katanaBlock"]}, eth={state["ethBlock"]})')
    print()

    print('6/6 Building data.json…')
    vkat_locks, unresolved_locks = enumerate_vkat_locks(KATANA_RPC, LOCK_NFT, VOTING_ESCROW, KAT_DECIMALS)
    exit_queue, exit_rows = enumerate_exit_queue(KATANA_RPC, LOCK_NFT, VOTING_ESCROW, KAT_DECIMALS)
    address_data  = build_output(
        addresses, claimed_by_addr, dump_raw, cex_by_addr,
        addr_balances, dest_balances, dest_types, stake_raw=stake_raw,
        eth_balances=eth_balances,
    )
    buyers_data   = build_buyers_output(
        buy_raw, stake_raw, addr_set, addr_balances, vkat_locks, BUYER_MIN_KAT,
    )

    # avKAT posted as Morpho collateral belongs to the borrowers (holders.py).
    morpho_pos, morpho_unresolved = morpho_positions(KATANA_RPC, MORPHO_BLUE, morpho_pairs, KAT_DECIMALS)
    morpho_bal = rpc.decode_uint(
        rpc.multicall(KATANA_RPC, [rpc.balance_of_call(AVKAT_ADDR, MORPHO_BLUE)])[0], KAT_DECIMALS)
    avkat_amounts = apply_lookthrough(
        {a: b.get('avkat', 0.0) for a, b in addr_balances.items()}, morpho_pos)
    staker_balances = {a: {'kat': addr_balances.get(a, {}).get('kat', 0.0), 'avkat': v}
                       for a, v in avkat_amounts.items()}
    staker_raw = dict(stake_raw)
    for addr in morpho_pos:
        staker_raw.setdefault(addr, {'stakedVKAT': False, 'stakedAvKAT': True})
    print(f'  Morpho: {len(morpho_pos):,} borrowers hold {rpc.fmtM(sum(morpho_pos.values()))} avKAT '
          f'as collateral (Morpho balance {rpc.fmtM(morpho_bal or 0.0)})')

    stakers_data  = build_stakers_output(staker_raw, staker_balances, vkat_locks, STAKER_MIN_KAT,
                                         min_balance=HOLDER_MIN_BALANCE)

    total    = len(address_data)
    farmers  = sum(1 for d in address_data if d['status'] == 'farmer')
    hodlers  = sum(1 for d in address_data if d['status'] == 'hodler')
    partials = sum(1 for d in address_data if d['status'] == 'partial')
    inactive = sum(1 for d in address_data if d['status'] == 'inactive')
    print(f'  {total:,} airdrop addrs: {farmers} farmers, {hodlers} hodlers, {partials} partial, {inactive} inactive')

    b_total   = len(buyers_data)
    b_pure    = sum(1 for b in buyers_data if b['category'] == 'pure_buyer')
    b_airdrop = b_total - b_pure
    b_staked  = sum(1 for b in buyers_data if b['staked'])
    b_vkat    = sum(1 for b in buyers_data if b['stakedVKAT'])
    b_avkat   = sum(1 for b in buyers_data if b['stakedAvKAT'])
    if b_total:
        print(f'  {b_total:,} buyers: {b_pure} pure · {b_total - b_pure} airdrop+ · {b_staked} staked ({100*b_staked/b_total:.1f}%)')
    else:
        print('  0 buyers found')

    s_total        = len(stakers_data)
    s_total_staked = sum(s['totalStaked'] for s in stakers_data)

    # ── Accurate per-token holder counts (holders.py defines a holder) ────────
    # Independent of the stakers-table display floor (STAKER_MIN_KAT). vKAT comes
    # from the full Lock-NFT enumeration; avKAT from every balance-fetched holder
    # plus Morpho borrowers' collateral. Balances under HOLDER_MIN_BALANCE are
    # withdrawal dust; protocol contracts in EXCLUDE_STAKERS never count.
    vkat_holder_set, avkat_holder_set = holder_sets(
        {o: v['amount'] for o, v in vkat_locks.items()}, avkat_amounts,
        EXCLUDE_STAKERS, HOLDER_MIN_BALANCE)
    morpho_holders   = sum(1 for v in morpho_pos.values() if v >= HOLDER_MIN_BALANCE)
    vkat_holders     = len(vkat_holder_set)
    avkat_holders    = len(avkat_holder_set)
    total_holders    = len(vkat_holder_set | avkat_holder_set)

    floor_note = f' (table ≥{STAKER_MIN_KAT:g} KAT)' if STAKER_MIN_KAT else ''
    print(f'  {s_total:,} stakers{floor_note}: {rpc.fmtM(s_total_staked)} KAT total staked')
    print(f'  Holders (any balance): {vkat_holders:,} vKAT · {avkat_holders:,} avKAT · {total_holders:,} unique')

    # avKAT auto-compounds by locking its deposited KAT into the voting escrow
    # under its own contract address, so avKAT.totalAssets() is a subset of
    # VE.balanceOf(KAT). The VE balance also holds KAT in the exit queue, which
    # isn't staked any more. Staked total = VE balance - exit queue, broken down
    # into direct-vKAT (everyone who isn't avKAT) + avKAT. The avKAT strategy
    # never queues exits, so all queued KAT comes out of direct vKAT.
    ve_kat_total   = rpc.balance_of(KAT_BASE_ADDR, VOTING_ESCROW, KATANA_RPC, strict=True)
    on_chain_avkat = rpc.total_assets(AVKAT_ADDR, KATANA_RPC, strict=True)
    totals_ok      = ve_kat_total is not None and on_chain_avkat is not None
    # Fallback: the lock enumeration already sums the NFTs the escrow holds.
    queued_kat     = (exit_queue['amount'] if exit_queue
                      else vkat_locks.get(VOTING_ESCROW.lower(), {}).get('amount', 0.0))
    on_chain_total = (ve_kat_total or 0.0) - queued_kat
    on_chain_vkat  = on_chain_total - (on_chain_avkat or 0.0)
    if totals_ok:
        print(f'  On-chain: vKAT(direct)={rpc.fmtM(on_chain_vkat)}, aVKAT={rpc.fmtM(on_chain_avkat)}, '
              f'total={rpc.fmtM(on_chain_total)} (excl. {rpc.fmtM(queued_kat)} in exit queue)')
    else:
        print('  ⚠ On-chain totals unreadable (VE balance or avKAT totalAssets) — keeping previous')

    # ── Integrity gate ────────────────────────────────────────────────────────
    # Every locked KAT sits in the escrow, so the enumerated locks must add up
    # to its balance. If they don't, or any read failed, the holder counts are
    # an undercount: keep the last good ones instead of publishing a fake drop.
    enumerated_vkat = sum(v['amount'] for v in vkat_locks.values())
    problems = holder_count_problems(enumerated_vkat, ve_kat_total,
                                     unresolved_locks + len(unresolved_addrs))
    problems += lookthrough_problems(sum(morpho_pos.values()), morpho_bal,
                                     morpho_scan_ok, morpho_unresolved)
    counts_ok = not problems
    prev_meta = (fileio.load_json(DATA_PATH, {}) or {}).get('meta', {})
    prev_data = None
    if counts_ok:
        print(f'  ✓ Holder-count gate OK: enumerated={rpc.fmtM(enumerated_vkat)} ≈ VE balance={rpc.fmtM(ve_kat_total)}')
    else:
        print('  ' + '!' * 70)
        print('  ⛔ HOLDER COUNTS NOT PUBLISHED: ' + '; '.join(problems))
        print(f'     would have been {vkat_holders:,} vKAT / {avkat_holders:,} avKAT / {total_holders:,} unique;'
              f' keeping previous {prev_meta.get("stakerCount", "?")} from {prev_meta.get("holderCountsAt") or prev_meta.get("generatedAt", "?")}')
        print('  ' + '!' * 70)
        prev_data = fileio.load_json(DATA_PATH, {}) or {}

    count_meta = {
        'stakerCount':  total_holders,   # unique vKAT∪avKAT holders (holders.py rules)
        'vkatHolders':  vkat_holders,    # addresses holding a vKAT lock
        'avkatHolders': avkat_holders,   # addresses with avKAT ≥ HOLDER_MIN_BALANCE, incl. Morpho collateral
        'avkatViaMorpho': morpho_holders,  # borrowers with avKAT collateral on Morpho Blue
        'stakerRows':   s_total,         # rows in the stakers table (after display floor)
        'holderCountsAt': datetime.now(timezone.utc).isoformat(),
    }
    if not counts_ok and prev_meta.get('stakerCount'):
        count_meta = {k: prev_meta.get(k) for k in count_meta}
        stakers_data = prev_data.get('stakers', stakers_data)
    total_meta = {
        'onChainVkat':  round(on_chain_vkat, 6),
        'onChainAvkat': round(on_chain_avkat or 0.0, 6),
        'onChainTotal': round(on_chain_total, 6),
    }
    if not totals_ok and prev_meta.get('onChainTotal'):
        total_meta = {k: prev_meta.get(k) for k in total_meta}

    output = {
        'meta': {
            'generatedAt':  datetime.now(timezone.utc).isoformat(),
            'katanaBlock':  latest_katana,
            'ethBlock':     latest_eth,
            'addressCount': total,
            'buyerCount':   b_total,
            **count_meta,
            'holderCountsOk': counts_ok,
            **total_meta,
            # KAT in vKAT locks queued for withdrawal (NFTs held by the escrow).
            # Excluded from onChainTotal / onChainVkat and the holder counts.
            'exitQueue':    exit_queue,
        },
        'addresses': address_data,
        'buyers':    buyers_data,
        'stakers':   stakers_data,
        'exitQueue': exit_rows,   # one row per holder with locks in the exit queue
    }

    fileio.save_json(DATA_PATH, output, compact=True)
    size_kb = DATA_PATH.stat().st_size / 1024
    print(f'\n✓ Wrote {DATA_PATH.name} ({size_kb:.1f} KB)')

    # ── Save daily snapshot for growth stats ──────────────────────────────
    snap_path = SCRIPT_DIR / 'snapshots.json'
    try:
        snapshots = json.loads(snap_path.read_text()) if snap_path.exists() else {}
    except Exception:
        snapshots = {}
    today = datetime.now(timezone.utc).strftime('%Y-%m-%d')
    merge_snapshot(
        snapshots, today,
        totals={
            'totalStaked': round(on_chain_total, 2),
            'vkat': round(on_chain_vkat, 2),
            'avkat': round(on_chain_avkat or 0.0, 2),
        },
        count=total_holders,
        # Buyer-tab metrics (counts of wallets), nested to avoid colliding with
        # the staker 'vkat'/'avkat' KAT-amount keys above.
        buyers={
            'total':   b_total,
            'pure':    b_pure,
            'airdrop': b_airdrop,
            'staked':  b_staked,
            'vkat':    b_vkat,
            'avkat':   b_avkat,
        },
        counts_ok=counts_ok, totals_ok=totals_ok,
    )
    cutoff    = (datetime.now(timezone.utc) - timedelta(days=90)).strftime('%Y-%m-%d')
    snapshots = {k: v for k, v in snapshots.items() if k >= cutoff}
    fileio.save_json(snap_path, snapshots, compact=False)
    print(f'  Saved {snap_path.name} ({len(snapshots)} snapshots)')

    # Exit-queue history is kept in full (not pruned to 90 days like snapshots);
    # backfill_exit_queue.py seeded it from on-chain events.
    if exit_queue:
        eq_path = SCRIPT_DIR / 'exit_queue_history.json'
        try:
            eq_hist = json.loads(eq_path.read_text()) if eq_path.exists() else {}
        except Exception:
            eq_hist = {}
        eq_hist[today] = round(exit_queue['amount'], 2)
        fileio.save_json(eq_path, dict(sorted(eq_hist.items())), compact=False)
        print(f'  Saved {eq_path.name} ({len(eq_hist)} days)')

    print('Done.')


if __name__ == '__main__':
    main()
