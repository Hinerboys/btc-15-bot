from scoring import decide, move_points, reversal_points, share_points, volatility_points


def test_move_points():
    assert move_points(5) == 0 and move_points(15) == 1 and move_points(-50) == -2 and move_points(150) == -3


def test_reversal_and_share_go_against_the_streak():
    assert reversal_points(['yes'] * 3) == -4 and reversal_points(['no'] * 4) == 7
    assert share_points(['yes'] * 8 + ['no'] * 2, 10) == -3
    assert share_points(['yes'] * 5, 10) == 0


def test_volatility_steps():
    assert [volatility_points(x) for x in (None, 0.1, 0.2, 0.3, 0.5)] == [0, 0, 1, 2, 3]


def test_decide_stay_and_forced_pick():
    d, _ = decide(0, 0, 0, 0, 0, [])
    assert d == 'STAY'
    d, _ = decide(0, 0, 0, 0, 0, [], may_stay=False)
    assert d == 'UP'
    d, _ = decide(0, 0, 0, 0, 0, ['yes'] * 4, may_stay=False)
    assert d == 'DOWN'
