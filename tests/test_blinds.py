from foxdali.blinds import DOWN, UP, Travel


def test_partial_moves_and_end_stops():
    t = Travel(up_time=40, down_time=30, position=100)
    t.start(DOWN, 0)
    assert t.at(15) == 50
    t.stop(15)
    assert t.at(100) == 50
    t.start(UP, 100)
    assert t.at(110) == 75
    assert t.at(1000) == 100  # past the travel time: pinned to the end
    t.stop(1000)
    assert t.position == 100


def test_run_time():
    t = Travel(up_time=40, down_time=30, position=100)
    assert t.run_time(70, 0) == (DOWN, 9.0)
    assert t.run_time(100, 0) == (0, 0.0)
    t.position = 20
    assert t.run_time(70, 0) == (UP, 20.0)
