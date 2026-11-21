import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "app"))

import engine  # noqa: E402
import rent  # noqa: E402


def definition():
    return [
        {"id": "Q1", "title": "设备来源", "type": "single",
         "options": ["自购", "租赁"], "jumps": {"租赁": "Q5", "自购": "Q2"}},
        {"id": "Q2", "title": "自购设备类型", "type": "single",
         "options": ["喷药机", "采摘平台"], "jumps": {"采摘平台": "Q7"}},
        {"id": "Q3", "title": "自购台数", "type": "number",
         "options": [], "jumps": {}},
        {"id": "Q4", "title": "是否享受补贴", "type": "single",
         "options": ["有", "无"], "jumps": {"有": "Q7", "无": "Q7"}},
        {"id": "Q5", "title": "租赁方式", "type": "single",
         "options": ["按年", "按季"], "jumps": {}},
        {"id": "Q6", "title": "租赁台数", "type": "number",
         "options": [], "jumps": {}},
        {"id": "Q7", "title": "年费用", "type": "number",
         "options": [], "jumps": {}},
    ]


CONFIG = {"source_qid": "Q1", "rental_option": "租赁", "fee_qid": "Q7"}
RENT_PREFIX = ("Q1", "Q5", "Q6")
SELF_PREFIX = ("Q1", "Q2", "Q3", "Q4")


def walk(defn, answers):
    return engine.walk_plain(defn, answers)


def test_last_number_question_requires_numeric_ending():
    assert rent.last_number_question(definition()) == "Q7"
    text_end = definition()[:-1] + [
        {"id": "Q8", "title": "备注", "type": "text", "options": [],
         "jumps": {}}]
    assert rent.last_number_question(text_end) is None


def test_validate_config_accepts_source_single_and_last_number():
    config = rent.validate_config(definition(), "Q1", "租赁")
    assert config == CONFIG


def test_validate_config_rejects_non_single_source():
    with pytest.raises(rent.RentError):
        rent.validate_config(definition(), "Q3", "x")


def test_validate_config_rejects_unknown_option():
    with pytest.raises(rent.RentError):
        rent.validate_config(definition(), "Q1", "借用")


def test_validate_config_rejects_wrong_fee_question():
    with pytest.raises(rent.RentError):
        rent.validate_config(definition(), "Q1", "租赁", fee_qid="Q6")


def test_validate_config_rejects_when_last_question_is_text():
    defn = definition()[:-1] + [
        {"id": "Q7", "title": "年费用", "type": "text", "options": [],
         "jumps": {}}]
    with pytest.raises(rent.RentError):
        rent.validate_config(defn, "Q1", "租赁")


def test_parse_amount_accepts_non_negative_numbers():
    assert rent.parse_amount("0") == "0"
    assert rent.parse_amount(" 1200 ") == "1200"
    assert rent.parse_amount("12.50") == "12.5"


def test_parse_amount_rejects_blank_negative_and_non_numeric():
    for bad in ("", "  ", "abc", "-1", "-0.1", "nan", "inf", "1e999"):
        with pytest.raises(rent.RentError):
            rent.parse_amount(bad)


def test_parse_rent_csv_accepts_two_columns_and_finds_rent_by_header():
    raw = "户号,租金（元）\nH1,8000\nH2, 0\n".encode("gb18030")
    assert rent.parse_rent_csv(raw, ["H1", "H2"]) == {"H1": "8000", "H2": "0"}


def test_parse_rent_csv_accepts_english_headers():
    raw = b"household_no,rent\nH1,8000.5\n"
    assert rent.parse_rent_csv(raw, ["H1"]) == {"H1": "8000.5"}


def test_parse_rent_csv_rejects_unknown_household():
    with pytest.raises(rent.RentError):
        rent.parse_rent_csv("户号,租金\nH9,100\n".encode(), ["H1"])


def test_parse_rent_csv_rejects_duplicate_household():
    raw = "户号,租金\nH1,100\nH1,200\n".encode()
    with pytest.raises(rent.RentError):
        rent.parse_rent_csv(raw, ["H1"])


def test_parse_rent_csv_rejects_negative_and_blank_rent():
    with pytest.raises(rent.RentError):
        rent.parse_rent_csv("户号,租金\nH1,-3\n".encode(), ["H1"])
    with pytest.raises(rent.RentError):
        rent.parse_rent_csv("户号,租金\nH1,\n".encode(), ["H1"])


def test_parse_rent_csv_rejects_missing_rent_column():
    with pytest.raises(rent.RentError):
        rent.parse_rent_csv("户号,备注\nH1,x\n".encode(), ["H1"])


def test_parse_rent_csv_rejects_empty_data_and_missing_household():
    with pytest.raises(rent.RentError):
        rent.parse_rent_csv("户号,租金\n".encode(), ["H1"])
    with pytest.raises(rent.RentError):
        rent.parse_rent_csv("户号,租金\n,100\n".encode(), ["H1"])


def test_eligibility_requires_rental_answer_and_reached_fee():
    defn = definition()
    rental = walk(defn, {"Q1": "租赁", "Q5": "按年", "Q6": "3"})
    assert rent.is_eligible(rental, CONFIG)
    self_buy = walk(defn, {"Q1": "自购", "Q2": "喷药机", "Q3": "2",
                           "Q4": "无"})
    assert not rent.is_eligible(self_buy, CONFIG)
    # Walk stops at the first blank: Q7 is never reached.
    stopped = walk(defn, {"Q1": "租赁", "Q5": "按年"})
    assert not rent.is_eligible(stopped, CONFIG)
    assert not rent.is_eligible(rental, None)


def test_effective_fee_manual_wins_over_supplement():
    value, source = rent.effective_fee("8000", {RENT_PREFIX: True},
                                       RENT_PREFIX, "7500", True)
    assert (value, source) == ("8000", rent.MANUAL)


def test_effective_fee_uses_supplement_only_when_blank_and_opted_in():
    value, source = rent.effective_fee("", {RENT_PREFIX: True},
                                       RENT_PREFIX, "7500", True)
    assert (value, source) == ("7500", rent.SUPPLEMENT)
    # Not opted in.
    value, source = rent.effective_fee("", {}, RENT_PREFIX, "7500", True)
    assert (value, source) == ("", rent.BLANK)
    # Opted in but no longer listed in the new table.
    value, source = rent.effective_fee("", {RENT_PREFIX: True},
                                       RENT_PREFIX, "", True)
    assert (value, source) == ("", rent.BLANK)
    # No configuration at all.
    value, source = rent.effective_fee("", {RENT_PREFIX: True},
                                       RENT_PREFIX, "7500", False)
    assert (value, source) == ("", rent.BLANK)


def test_annotate_steps_marks_supplement_value_and_source():
    defn = definition()
    steps = walk(defn, {"Q1": "租赁", "Q5": "按年", "Q6": "3"})
    annotated = rent.annotate_steps(steps, CONFIG, {RENT_PREFIX: True},
                                    "7500")
    fee = next(step for step in annotated if step["qid"] == "Q7")
    assert fee["effective_value"] == "7500"
    assert fee["fee_source"] == rent.SUPPLEMENT
    assert fee["use_supplement"] is True
    assert fee["can_supplement"] is True
    other = [step for step in annotated if step["qid"] != "Q7"]
    assert all(step["fee_source"] is None for step in other)


def test_annotate_steps_manual_answer_blocks_supplement():
    defn = definition()
    steps = walk(defn, {"Q1": "租赁", "Q5": "按年", "Q6": "3",
                        "Q7": "8000"})
    annotated = rent.annotate_steps(steps, CONFIG, {RENT_PREFIX: True},
                                    "7500")
    fee = next(step for step in annotated if step["qid"] == "Q7")
    assert fee["effective_value"] == "8000"
    assert fee["fee_source"] == rent.MANUAL
    assert fee["use_supplement"] is False


def test_first_effective_missing_ignores_supplemented_fee():
    defn = definition()
    steps = walk(defn, {"Q1": "租赁", "Q5": "按年", "Q6": "3"})
    annotated = rent.annotate_steps(steps, CONFIG, {RENT_PREFIX: True},
                                    "7500")
    assert rent.first_effective_missing(annotated) is None
    without = rent.annotate_steps(steps, CONFIG, {}, "7500")
    assert rent.first_effective_missing(without)["qid"] == "Q7"


def test_plan_household_supplement_keeps_manual_answer_and_sets_decision():
    defn = definition()
    stored = {((), "Q1"): "租赁", (("Q1",), "Q5"): "按年",
              (("Q1", "Q5"), "Q6"): "3", (RENT_PREFIX, "Q7"): "8000"}
    changes, decisions, ignored, warnings = rent.plan_household(
        defn, stored,
        [("Q1", (), "租赁"), ("Q5", ("Q1",), "按年"),
         ("Q6", ("Q1", "Q5"), "3"), ("Q7", RENT_PREFIX, "")],
        {RENT_PREFIX: rent.SUPPLEMENT}, CONFIG)
    # Manual fee answer is never deleted: it keeps precedence.
    assert (RENT_PREFIX, "Q7") not in changes
    assert decisions == {RENT_PREFIX: True}
    assert ignored == [] and warnings == []


def test_plan_household_keeps_supplement_amount_out_of_answers():
    defn = definition()
    stored = {((), "Q1"): "租赁", (("Q1",), "Q5"): "按年",
              (("Q1", "Q5"), "Q6"): "3"}
    # The text field stays empty even though the form carries 7500; only the
    # mode radio asks for the supplement.
    changes, decisions, _, _ = rent.plan_household(
        defn, stored, [("Q1", (), "租赁"), ("Q7", RENT_PREFIX, "")],
        {RENT_PREFIX: rent.SUPPLEMENT}, CONFIG)
    assert (RENT_PREFIX, "Q7") not in changes
    assert decisions == {RENT_PREFIX: True}
    merged = dict(stored)
    assert all(value != "7500" for value in merged.values())


def test_plan_household_manual_mode_saves_text_and_clears_decision():
    defn = definition()
    stored = {((), "Q1"): "租赁", (("Q1",), "Q5"): "按年",
              (("Q1", "Q5"), "Q6"): "3"}
    changes, decisions, _, _ = rent.plan_household(
        defn, stored, [("Q7", RENT_PREFIX, "9000")],
        {RENT_PREFIX: rent.MANUAL}, CONFIG)
    assert changes == {(RENT_PREFIX, "Q7"): "9000"}
    assert decisions == {RENT_PREFIX: False}


def test_plan_household_blank_mode_deletes_answer_and_decision():
    defn = definition()
    stored = {((), "Q1"): "租赁", (("Q1",), "Q5"): "按年",
              (("Q1", "Q5"), "Q6"): "3", (RENT_PREFIX, "Q7"): "9000"}
    changes, decisions, _, _ = rent.plan_household(
        defn, stored, [("Q7", RENT_PREFIX, "")],
        {RENT_PREFIX: rent.BLANK}, CONFIG)
    assert changes == {(RENT_PREFIX, "Q7"): None}
    assert decisions == {RENT_PREFIX: False}


def test_plan_household_rejects_supplement_when_path_leaves_rental_branch():
    defn = definition()
    # Rental household switches its source to 自购; the fee now sits on the
    # self-buy prefix and cannot take a supplement.
    stored = {((), "Q1"): "租赁", (("Q1",), "Q5"): "按年",
              (("Q1", "Q5"), "Q6"): "3", (RENT_PREFIX, "Q7"): "8000"}
    changes, decisions, _, warnings = rent.plan_household(
        defn, stored,
        [("Q1", (), "自购"), ("Q2", ("Q1",), "喷药机"),
         ("Q3", ("Q1", "Q2"), "2"), ("Q4", SELF_PREFIX[:3], "无"),
         ("Q7", RENT_PREFIX, "")],
        {RENT_PREFIX: rent.SUPPLEMENT}, CONFIG)
    assert RENT_PREFIX not in decisions
    assert any("补表条件" in warning for warning in warnings)
    # Rental branch answers remain stored under their own path.
    assert (RENT_PREFIX, "Q7") not in changes


def test_plan_household_supplement_restores_manual_answer_engine_deleted():
    defn = definition()
    # A recorded manual fee plus an empty text box: plan_changes would delete
    # the answer, but choosing the supplement must keep the manual value.
    stored = {((), "Q1"): "租赁", (("Q1",), "Q5"): "按年",
              (("Q1", "Q5"), "Q6"): "3", (RENT_PREFIX, "Q7"): "8000"}
    changes, decisions, _, _ = rent.plan_household(
        defn, stored,
        [("Q1", (), "租赁"), ("Q5", ("Q1",), "按年"),
         ("Q6", ("Q1", "Q5"), "3"), ("Q7", RENT_PREFIX, "")],
        {RENT_PREFIX: rent.SUPPLEMENT}, CONFIG)
    assert (RENT_PREFIX, "Q7") not in changes
    assert decisions == {RENT_PREFIX: True}


def test_plan_household_manual_fee_still_saves_on_ineligible_self_buy_path():
    defn = definition()
    stored = {((), "Q1"): "自购", (("Q1",), "Q2"): "喷药机",
              (("Q1", "Q2"), "Q3"): "2",
              (SELF_PREFIX[:3], "Q4"): "无"}
    changes, decisions, _, warnings = rent.plan_household(
        defn, stored,
        [("Q1", (), "自购"), ("Q2", ("Q1",), "喷药机"),
         ("Q3", ("Q1", "Q2"), "2"), ("Q4", SELF_PREFIX[:3], "无"),
         ("Q7", SELF_PREFIX, "13000")],
        {SELF_PREFIX: rent.MANUAL}, CONFIG)
    assert changes == {(SELF_PREFIX, "Q7"): "13000"}
    # Ineligible paths keep ordinary answers but never get a decision row.
    assert decisions == {}
    assert warnings == []


def test_plan_household_without_config_uses_plain_engine():
    defn = definition()
    stored = {((), "Q1"): "租赁"}
    changes, decisions, _, _ = rent.plan_household(
        defn, stored, [("Q1", (), "自购")], {}, None)
    assert changes == {((), "Q1"): "自购"}
    assert decisions == {}
