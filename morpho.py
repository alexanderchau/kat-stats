"""
KAT Farmer — avKAT held as Morpho Blue collateral, credited to its borrowers.

Morpho Blue is one contract that holds the collateral of every market, so its
avKAT balance (190M of 265M avKAT on 2026-12-03) counted as a single holder.
This finds every avKAT-collateral market and every address that ever supplied
collateral to one, then reads each position's current collateral.

Collateral only enters a position through SupplyCollateral(onBehalf), so the
(market, onBehalf) pairs from those events cover every position that can hold
collateral. The scan is incremental: state.json keeps the markets, the pairs
and the block cursor.
"""
import rpc

# CreateMarket(Id indexed id, MarketParams marketParams)
T_CREATE_MARKET = '0xac4b2400f169220b0c0afdde7a0b32e775ba727ea1cb30b35f935cdaab8683ac'
# SupplyCollateral(Id indexed id, address indexed caller, address indexed onBehalf, uint256 assets)
T_SUPPLY_COLLATERAL = '0xa3b9472a1399e17e123f3c2e6586c23e504184d504de59cdaa2b375e880c6184'
SEL_POSITION = '0x93c52062'   # position(bytes32 id, address user) → (supplyShares, borrowShares, collateral)

# These events are sparse, so the scan asks for wide ranges (the public RPC
# accepts 500k blocks, rejects 2M). A range the RPC refuses is retried in
# FALLBACK_CHUNK pieces, the range every Katana getLogs accepts.
SCAN_CHUNK = 200_000
FALLBACK_CHUNK = 29_999


def _get_logs(rpc_url, morpho, frm, to):
    """Logs for [frm, to], splitting the range if the RPC refuses it. None on failure."""
    query = lambda a, b: rpc.rpc_call(rpc_url, 'eth_getLogs', [{
        'fromBlock': hex(a),
        'toBlock':   hex(b),
        'address':   morpho,
        'topics':    [[T_CREATE_MARKET, T_SUPPLY_COLLATERAL]],
    }], retries=3 if b - a + 1 > FALLBACK_CHUNK else 6)
    logs = query(frm, to)
    if isinstance(logs, list) or to - frm + 1 <= FALLBACK_CHUNK:
        return logs if isinstance(logs, list) else None
    out = []
    for a in range(frm, to + 1, FALLBACK_CHUNK):
        part = query(a, min(a + FALLBACK_CHUNK - 1, to))
        if not isinstance(part, list):
            return None
        out.extend(part)
    return out


def scan_morpho_avkat(state, rpc_url, morpho, avkat, start_block, latest, log_chunk=SCAN_CHUNK):
    """Update state with avKAT-collateral markets and (market, user) pairs.

    Returns (pairs, complete): pairs is a sorted list of (market_id, user);
    complete is False if a getLogs chunk failed, in which case the cursor
    stops there and the next run resumes from it.
    """
    markets = set(state.get('morphoAvkatMarkets', []))
    pairs = {tuple(p) for p in state.get('morphoAvkatPairs', [])}
    scan_from = state.get('morphoAvkatBlock', start_block - 1) + 1
    collateral_word = avkat.lower()[2:].zfill(64)
    complete = True

    if scan_from <= latest:
        chunks = [(f, min(f + log_chunk - 1, latest)) for f in range(scan_from, latest + 1, log_chunk)]
        print(f'  Morpho avKAT collateral: {len(chunks)} chunks ({scan_from:,} → {latest:,})…')
        cursor = scan_from - 1
        for frm, to in chunks:
            logs = _get_logs(rpc_url, morpho, frm, to)
            if logs is None:
                print(f'\n  ⚠ Morpho: getLogs failed at {frm:,}; resuming from there next run')
                complete = False
                break
            # Logs come back in chain order, so a market is known before its first supply.
            for log in logs:
                topics = log.get('topics', [])
                if not topics:
                    continue
                if topics[0] == T_CREATE_MARKET and len(topics) >= 2:
                    data = log.get('data', '0x')[2:]
                    if data[64:128] == collateral_word:
                        markets.add(topics[1].lower())
                elif topics[0] == T_SUPPLY_COLLATERAL and len(topics) >= 4:
                    if topics[1].lower() in markets:
                        pairs.add((topics[1].lower(), '0x' + topics[3][26:].lower()))
            cursor = to
        state['morphoAvkatBlock'] = cursor

    state['morphoAvkatMarkets'] = sorted(markets)
    state['morphoAvkatPairs'] = sorted([m, u] for m, u in pairs)
    print(f'  Morpho avKAT collateral: {len(markets)} markets, {len(pairs):,} (market, user) pairs')
    return sorted(pairs), complete


def morpho_positions(rpc_url, morpho, pairs, decimals, block='latest'):
    """Read collateral for each (market, user). Returns ({user: avKAT}, unresolved)."""
    if not pairs:
        return {}, 0
    calls = [(morpho, SEL_POSITION + m[2:] + rpc._word(int(u, 16))) for m, u in pairs]
    res = rpc.multicall(rpc_url, calls, block=block)
    out, unresolved = {}, 0
    for (_, user), r in zip(pairs, res):
        if r is None:
            unresolved += 1
            continue
        ok, data = r
        if not ok or len(data) < 2 + 192:
            unresolved += 1          # position() never reverts for a real market
            continue
        collateral = int(data[2 + 128:2 + 192], 16)
        if collateral:
            out[user] = out.get(user, 0.0) + collateral / 10 ** decimals
    return out, unresolved
