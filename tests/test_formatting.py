from src.formatting import inr, rs


def test_inr_lakh_crore_grouping():
    assert inr(999) == "999"
    assert inr(12345) == "12,345"
    assert inr(100000) == "1,00,000"
    assert inr(2398494) == "23,98,494"
    assert inr(12345678.9, 2) == "1,23,45,678.90"


def test_rs_sign_before_symbol():
    assert rs(300098.34, 2) == "₹3,00,098.34"
    assert rs(-52302) == "-₹52,302"
    assert rs(1250, sign=True) == "+₹1,250"
    assert rs(-0.001, 2) == "₹0.00"
