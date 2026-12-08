"""Tests for the holder definition (dust floor, exclusions, Morpho look-through). No network."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))

import rpc
import morpho
from builders import build_stakers_output
from holders import apply_lookthrough, holder_sets
from integrity import lookthrough_problems

W = rpc._word
MORPHO = '0xd50f2dfffd62f94ee4aed9ca05c61d0753268abc'
AVKAT = '0x7231dbaCdFc968E07656D12389AB20De82FbfCeB'
MKT = '0x' + 'ab' * 32
OTHER_MKT = '0x' + 'cd' * 32
EXCLUDE = {MORPHO, '0xstrategy'}


def test_dust_is_not_a_holder():
    vk, av = holder_sets({'0xa': 5.0, '0xb': 1e-9}, {'0xc': 2.0, '0xd': 7.6e-8, '0xe': 0.0},
                         set(), 1e-6)
    assert vk == {'0xa'} and av == {'0xc'}


def test_floor_is_inclusive():
    _, av = holder_sets({}, {'0xa': 1e-6}, set(), 1e-6)
    assert av == {'0xa'}


def test_wrapper_excluded_and_borrowers_credited():
    direct = {MORPHO: 190.0, '0xa': 10.0}
    positions = {'0xa': 90.0, '0xb': 100.0}       # 0xb only holds avKAT through Morpho
    amounts = apply_lookthrough(direct, positions)
    assert amounts['0xa'] == 100.0 and amounts['0xb'] == 100.0
    vk, av = holder_sets({'0xb': 3.0}, amounts, EXCLUDE, 1e-6)
    assert av == {'0xa', '0xb'}
    assert vk | av == {'0xa', '0xb'}              # 0xb counted once across tokens


def test_apply_lookthrough_does_not_mutate_input():
    direct = {'0xa': 1.0}
    apply_lookthrough(direct, {'0xa': 2.0})
    assert direct == {'0xa': 1.0}


class TestLookthroughGate:
    def test_ok(self):
        assert lookthrough_problems(190.0, 190.1, True, 0) == []

    def test_shortfall_blocks(self):
        assert any('drift' in p for p in lookthrough_problems(100.0, 190.0, True, 0))

    def test_incomplete_scan_blocks(self):
        assert lookthrough_problems(190.0, 190.0, False, 0)

    def test_unresolved_blocks(self):
        assert lookthrough_problems(190.0, 190.0, True, 3)

    def test_unreadable_balance_blocks(self):
        assert lookthrough_problems(190.0, None, True, 0)


def _position(collateral_wei):
    return (True, '0x' + W(0) + W(0) + W(collateral_wei))


def test_morpho_positions_sums_markets_and_drops_zero(monkeypatch):
    pairs = [(MKT, '0x' + '11' * 20), (OTHER_MKT, '0x' + '11' * 20), (MKT, '0x' + '22' * 20)]
    monkeypatch.setattr(rpc, 'multicall', lambda url, calls, **kw:
                        [_position(3 * 10**18), _position(2 * 10**18), _position(0)])
    out, unresolved = morpho.morpho_positions('u', MORPHO, pairs, 18)
    assert out == {'0x' + '11' * 20: 5.0} and unresolved == 0


def test_morpho_positions_counts_failed_reads(monkeypatch):
    pairs = [(MKT, '0x' + '11' * 20), (MKT, '0x' + '22' * 20)]
    monkeypatch.setattr(rpc, 'multicall', lambda url, calls, **kw: [None, (False, '0x')])
    out, unresolved = morpho.morpho_positions('u', MORPHO, pairs, 18)
    assert out == {} and unresolved == 2


def _create(mid, collateral):
    data = '0x' + W(0) + collateral.lower()[2:].zfill(64) + W(0) * 3
    return {'topics': [morpho.T_CREATE_MARKET, mid], 'data': data}


def _supply(mid, user):
    return {'topics': [morpho.T_SUPPLY_COLLATERAL, mid, '0x' + W(0), '0x' + user[2:].zfill(64)],
            'data': '0x' + W(1)}


def test_scan_keeps_only_avkat_markets_and_resumes(monkeypatch):
    other_token = '0x' + '99' * 20
    user, stranger = '0x' + '11' * 20, '0x' + '33' * 20
    chunks = {
        100: [_create(MKT, AVKAT), _create(OTHER_MKT, other_token), _supply(MKT, user)],
        110: [_supply(OTHER_MKT, stranger)],
    }
    monkeypatch.setattr(rpc, 'rpc_call', lambda url, m, p, **kw: chunks.get(int(p[0]['fromBlock'], 16), []))
    state = {}
    pairs, ok = morpho.scan_morpho_avkat(state, 'u', MORPHO, AVKAT, 100, 119, 10)
    assert ok and pairs == [(MKT, user)] and state['morphoAvkatBlock'] == 119

    # The next run resumes from the cursor and keeps what it already knew.
    chunks = {120: [_supply(MKT, stranger)]}
    pairs, ok = morpho.scan_morpho_avkat(state, 'u', MORPHO, AVKAT, 100, 129, 10)
    assert ok and pairs == sorted([(MKT, user), (MKT, stranger)])


def test_scan_failure_stops_cursor(monkeypatch):
    monkeypatch.setattr(rpc, 'rpc_call', lambda url, m, p, **kw:
                        None if int(p[0]['fromBlock'], 16) == 110 else [])
    state = {}
    _, ok = morpho.scan_morpho_avkat(state, 'u', MORPHO, AVKAT, 100, 129, 10)
    assert not ok and state['morphoAvkatBlock'] == 109


def test_stakers_table_drops_dust_per_token():
    stake_raw = {'0xa': {}, '0xb': {}}
    bals = {'0xa': {'kat': 0.0, 'avkat': 1e-9}, '0xb': {'kat': 0.0, 'avkat': 1e-9}}
    locks = {'0xa': {'amount': 50.0, 'endTime': 0}}
    out = build_stakers_output(stake_raw, bals, locks, min_balance=1e-6)
    assert [r['address'] for r in out] == ['0xa']          # 0xb holds only dust
    assert out[0]['avkatAmount'] == 0 and not out[0]['stakedAvKAT']


def test_scan_splits_a_refused_wide_range(monkeypatch):
    monkeypatch.setattr(morpho, 'FALLBACK_CHUNK', 10)
    user = '0x' + '11' * 20
    by_start = {100: [_create(MKT, AVKAT)], 120: [_supply(MKT, user)]}

    def fake(url, m, p, **kw):
        a, b = int(p[0]['fromBlock'], 16), int(p[0]['toBlock'], 16)
        if b - a + 1 > 10:
            return None                      # the RPC refuses the wide range
        return by_start.get(a, [])
    monkeypatch.setattr(rpc, 'rpc_call', fake)
    state = {}
    pairs, ok = morpho.scan_morpho_avkat(state, 'u', MORPHO, AVKAT, 100, 129, 30)
    assert ok and pairs == [(MKT, user)] and state['morphoAvkatBlock'] == 129


def test_block_at_finds_last_block_at_or_before(monkeypatch):
    import backfill_holder_counts as bf
    # Mostly 1s blocks with a 5s gap and a repeated second, to break pure interpolation.
    stamps = [1000 + n + (4 if n > 500 else 0) - (1 if n > 700 else 0) for n in range(1001)]
    monkeypatch.setattr(rpc, 'rpc_call', lambda url, m, p, **kw: {'timestamp': hex(stamps[int(p[0], 16)])})
    for ts in (1001, 1300, 1501, 1503, 1504, 1505, 1800, 2002):
        want = max(n for n in range(1, 1001) if stamps[n] <= ts)
        assert bf.block_at(ts, head=1000) == want, ts
