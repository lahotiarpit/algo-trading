from services.options.manual_paper import exit_reason, fees


def test_exit_reason_order():
    assert exit_reason(50, 60, 40, "10:00") is None
    assert exit_reason(60, 60, 40, "10:00") == "TARGET"
    assert exit_reason(40, 60, 40, "10:00") == "STOP"
    assert exit_reason(50, None, None, "15:20") == "SQUARE_OFF"
    assert exit_reason(39, 60, 40, "15:25") == "STOP"


def test_fees_flat_brokerage_and_stt_on_sell():
    assert 25 < fees(5053.75, True) < 27
    assert fees(5000, False) > fees(5000, True)
