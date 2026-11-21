import io
import json
import os
import re
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("SURVEY_DB", str(tmp_path / "survey.sqlite3"))
    monkeypatch.setenv("SURVEY_SECRET", "test")
    for module in ("storage", "engine", "importer", "rent", "main"):
        sys.modules.pop(module, None)
    import main
    main.app.config.update(TESTING=True)
    with main.app.test_client() as test_client:
        yield test_client


CSV_TEXT = """户号,Q1 设备来源,Q2 自购设备类型,Q3 自购台数,Q4 是否享受购置补贴,Q5 租赁方式,Q6 租赁台数,Q7 年费用合计（元）
H1,自购,喷药机,2,无,,,12000
H2,租赁,喷药机,2,有,按年整租,3,8000
H3,租赁,,,有,按季短租,,,
H4,自购,,,,,,9000
"""

JUMPS = {
    "order": ["Q1", "Q2", "Q3", "Q4", "Q5", "Q6", "Q7"],
    "titles": {
        "Q1": "设备来源", "Q2": "自购设备类型", "Q3": "自购台数",
        "Q4": "是否享受购置补贴", "Q5": "租赁方式", "Q6": "租赁台数",
        "Q7": "年费用合计（元）",
    },
    "types": {"Q1": "single", "Q2": "single", "Q4": "single",
              "Q5": "single", "Q3": "number", "Q6": "number",
              "Q7": "number"},
    "options": {"Q1": ["自购", "租赁"], "Q2": ["喷药机", "采摘平台"],
                "Q4": ["有", "无"], "Q5": ["按年整租", "按季短租"]},
    "jumps": {"Q1": {"自购": "Q2", "租赁": "Q5"},
              "Q2": {"采摘平台": "Q7"},
              "Q4": {"有": "Q7", "无": "Q7"}},
}

RENT_PREFIX = ("Q1", "Q5", "Q6")
RENT_FIELD = "fee_mode_Q1.Q5.Q6"


def upload_survey(client):
    response = client.post("/upload", data={
        "csv_file": (io.BytesIO(CSV_TEXT.encode("utf-8")), "answers.csv"),
        "json_file": (io.BytesIO(json.dumps(JUMPS).encode("utf-8")),
                      "jumps.json"),
        "batch_name": "补表批次",
    }, content_type="multipart/form-data", follow_redirects=True)
    assert response.status_code == 200


def configure(client, source="Q1", option="租赁", fee="Q7"):
    return client.post("/batch/1/rent/config", data={
        "source_qid": source, "rental_option": option, "fee_qid": fee,
    }, follow_redirects=True).get_data(as_text=True)


def upload_rent(client, text, filename="rent.csv"):
    return client.post("/batch/1/rent/upload", data={
        "rent_file": (io.BytesIO(text.encode("utf-8")), filename),
    }, content_type="multipart/form-data",
       follow_redirects=True).get_data(as_text=True)


def clear_h2_fee(client):
    """Remove H2's imported manual fee so the blank cell can be supplemented."""
    client.post("/batch/1/household/2", data={
        "k_qid_1": "Q1", "k_prefix_1": "[]", "v_1": "租赁",
        "k_qid_2": "Q5", "k_prefix_2": '["Q1"]', "v_2": "按年整租",
        "k_qid_3": "Q6", "k_prefix_3": '["Q1", "Q5"]', "v_3": "3",
        "k_qid_4": "Q7", "k_prefix_4": '["Q1", "Q5", "Q6"]', "v_4": "",
        RENT_FIELD: "blank",
    }, follow_redirects=True)


def h2_rental_form(fee_value="", mode=None):
    """Full rental-path form for H2 (Q1 → Q5 → Q6 → Q7)."""
    data = {
        "k_qid_1": "Q1", "k_prefix_1": "[]", "v_1": "租赁",
        "k_qid_2": "Q5", "k_prefix_2": '["Q1"]', "v_2": "按年整租",
        "k_qid_3": "Q6", "k_prefix_3": '["Q1", "Q5"]', "v_3": "3",
        "k_qid_4": "Q7", "k_prefix_4": '["Q1", "Q5", "Q6"]',
        "v_4": fee_value,
    }
    if mode:
        data[RENT_FIELD] = mode
    return data


def export_rows(client):
    text = client.get("/batch/1/export.csv").data.decode("utf-8-sig")
    lines = text.strip().splitlines()
    header = lines[0].split(",")
    return header, {line.split(",", 1)[0]: line.split(",") for line in
                    lines[1:]}


def test_batch_page_offers_config_before_setup(client):
    upload_survey(client)
    body = client.get("/batch/1").get_data(as_text=True)
    assert "租金补表" in body
    assert 'name="source_qid"' in body and 'name="rental_option"' in body
    assert "Q7" in body  # fee question prefilled as the last question


def test_config_validates_single_source_and_option(client):
    upload_survey(client)
    body = configure(client, source="Q7")
    assert "补表设置未保存" in body and "单选题" in body
    body = configure(client, option="借用")
    assert "补表设置未保存" in body and "选项" in body
    # Nothing saved: upload still rejected.
    body = upload_rent(client, "户号,租金\nH2,100\n")
    assert "请先" in body


def test_config_success_then_upload_form_appears(client):
    upload_survey(client)
    body = configure(client)
    assert "补表已设置" in body
    assert 'name="rent_file"' in body
    assert "租赁" in body and "Q7" in body


def test_changing_config_keeps_uploaded_table(client):
    upload_survey(client)
    configure(client)
    upload_rent(client, "户号,租金\nH2,7500\n")
    # Re-save with the same values: table metadata and entries stay.
    body = configure(client)
    assert "补表已设置" in body
    page = client.get("/batch/1/household/2").get_data(as_text=True)
    assert "补表金额：<strong>7500</strong>" in page
    # An invalid change must be rejected without touching anything.
    body = configure(client, source="Q3")
    assert "补表设置未保存" in body
    page = client.get("/batch/1/household/2").get_data(as_text=True)
    assert "补表金额：<strong>7500</strong>" in page


def test_upload_without_config_is_rejected(client):
    upload_survey(client)
    body = upload_rent(client, "户号,租金\nH2,100\n")
    assert "请先" in body


def test_rent_csv_rejects_unknown_household_and_keeps_old_table(client):
    upload_survey(client)
    configure(client)
    body = upload_rent(client, "户号,租金\nH2,100\n")
    assert "租金补表已更新：1 户" in body
    body = upload_rent(client, "户号,租金\nH99,200\n")
    assert "未生效" in body and "不在本批次" in body
    # Old table still in effect.
    assert "rent.csv" in client.get("/batch/1").get_data(as_text=True)
    header, rows = export_rows(client)
    assert rows["H2"][header.index("Q7 年费用合计（元）")] == "8000"


def test_rent_csv_rejects_duplicate_rows(client):
    upload_survey(client)
    configure(client)
    body = upload_rent(client, "户号,租金\nH2,100\nH2,200\n")
    assert "未生效" in body and "重复" in body


def test_rent_csv_rejects_negative_and_non_numeric_rent(client):
    upload_survey(client)
    configure(client)
    body = upload_rent(client, "户号,租金\nH2,-1\n")
    assert "未生效" in body and "负数" in body
    body = upload_rent(client, "户号,租金\nH2,abc\n")
    assert "未生效" in body and "不是数值" in body


def test_rent_csv_requires_rent_column(client):
    upload_survey(client)
    configure(client)
    body = upload_rent(client, "户号,备注\nH2,x\n")
    assert "未生效" in body and "租金列" in body


def test_rent_save_failure_keeps_previous_table(client, monkeypatch):
    upload_survey(client)
    configure(client)
    upload_rent(client, "户号,租金\nH2,100\n")
    import storage

    def explode(connection, batch_id, filename, entries):
        raise RuntimeError("disk full")

    monkeypatch.setattr(storage, "replace_rent_table", explode)
    body = upload_rent(client, "户号,租金\nH2,200\n")
    assert "未生效" in body and "disk full" in body
    header, rows = export_rows(client)
    # Household page still reads the previous table once storage is restored.
    monkeypatch.undo()
    page = client.get("/batch/1/household/2").get_data(as_text=True)
    assert "补表金额：<strong>100</strong>" in page


def test_household_page_shows_supplement_only_for_eligible_household(client):
    upload_survey(client)
    configure(client)
    upload_rent(client, "户号,租金\nH2,7500\nH3,500\n")
    # H2: rental walk reaches Q7 -> controls present.
    body = client.get("/batch/1/household/2").get_data(as_text=True)
    assert RENT_FIELD in body
    assert "补表金额：<strong>7500</strong>" in body
    # H1: self-buy -> no supplement controls.
    body = client.get("/batch/1/household/1").get_data(as_text=True)
    assert 'class="rent-box"' not in body
    # H3: rental walk stops at blank Q6, Q7 not reached -> no controls.
    body = client.get("/batch/1/household/3").get_data(as_text=True)
    assert 'class="rent-box"' not in body


def test_household_not_listed_in_table_can_only_manual_or_blank(client):
    upload_survey(client)
    configure(client)
    body = client.get("/batch/1/household/2").get_data(as_text=True)
    assert "未列在当前租金表" in body
    # Only the hidden manual marker, no selectable supplement radio.
    assert 'value="supplement"' not in body


def test_supplement_selection_fills_blank_but_keeps_manual_answer(client):
    upload_survey(client)
    configure(client)
    upload_rent(client, "户号,租金\nH2,7500\n")
    # Clear the imported manual fee first so the blank cell can be filled.
    clear_h2_fee(client)
    body = client.post("/batch/1/household/2",
                       data=h2_rental_form(mode="supplement"),
                       follow_redirects=True).get_data(as_text=True)
    assert "费用来自补表" in body
    assert "当前取值来自租金补表：<strong>7500</strong>" in body

    # The amount is never stored as a manual answer.
    import storage
    connection = storage.connect(os.environ["SURVEY_DB"])
    answers = storage.load_answers(connection, 2)
    assert all(value != "7500" for value in answers.values())
    decisions = storage.load_rent_decisions(connection, 2)
    assert decisions[RENT_PREFIX] is True
    connection.close()

    # Export uses the same rule.
    header, rows = export_rows(client)
    assert rows["H2"][header.index("Q7 年费用合计（元）")] == "7500"
    assert rows["H2"][header.index("首个漏答题")] == ""


def test_manual_answer_takes_precedence_over_supplement(client):
    upload_survey(client)
    configure(client)
    upload_rent(client, "户号,租金\nH2,7500\n")
    # H2 already has manual 8000; opting in must not overwrite it.
    body = client.post("/batch/1/household/2",
                       data=h2_rental_form(fee_value="", mode="supplement"),
                       follow_redirects=True).get_data(as_text=True)
    assert "手填费用" in body and 'value="8000"' in body
    assert "当前取值为手填答案" in body
    header, rows = export_rows(client)
    assert rows["H2"][header.index("Q7 年费用合计（元）")] == "8000"
    # The manual note stays after an explicit manual save as well.
    body = client.post("/batch/1/household/2",
                       data=h2_rental_form(fee_value="8000", mode="manual"),
                       follow_redirects=True).get_data(as_text=True)
    assert "当前取值为手填答案" in body


def test_explicit_blank_stays_blank(client):
    upload_survey(client)
    configure(client)
    upload_rent(client, "户号,租金\nH3,500\nH2,7500\n")
    # H3 never reaches Q7, so it cannot be supplemented; its fee stays blank.
    header, rows = export_rows(client)
    assert rows["H3"][header.index("Q7 年费用合计（元）")] == ""
    assert rows["H3"][header.index("首个漏答题")] == "Q6"


def test_editing_other_questions_does_not_persist_supplement_as_manual(client):
    upload_survey(client)
    configure(client)
    upload_rent(client, "户号,租金\nH2,7500\n")
    clear_h2_fee(client)
    client.post("/batch/1/household/2",
                data=h2_rental_form(mode="supplement"),
                follow_redirects=True)
    # Change only an earlier question; the fee field submits an empty text.
    body = client.post("/batch/1/household/2", data={
        "k_qid_1": "Q1", "k_prefix_1": "[]", "v_1": "租赁",
        "k_qid_2": "Q5", "k_prefix_2": '["Q1"]', "v_2": "按季短租",
        "k_qid_3": "Q6", "k_prefix_3": '["Q1", "Q5"]', "v_3": "3",
        "k_qid_4": "Q7", "k_prefix_4": '["Q1", "Q5", "Q6"]', "v_4": "",
        RENT_FIELD: "supplement",
    }, follow_redirects=True).get_data(as_text=True)
    assert "7500" in body and "费用来自补表" in body
    import storage
    connection = storage.connect(os.environ["SURVEY_DB"])
    answers = storage.load_answers(connection, 2)
    assert (RENT_PREFIX, "Q7") not in answers
    connection.close()


def test_switching_branch_restores_that_branch_decision(client):
    upload_survey(client)
    configure(client)
    upload_rent(client, "户号,租金\nH2,7500\n")
    clear_h2_fee(client)
    # Opt into the supplement on the rental path.
    client.post("/batch/1/household/2",
                data=h2_rental_form(mode="supplement"),
                follow_redirects=True)
    # Move onto the self-buy branch (no supplement there).
    body = client.post("/batch/1/household/2", data={
        "k_qid_1": "Q1", "k_prefix_1": "[]", "v_1": "自购",
        "k_qid_2": "Q2", "k_prefix_2": '["Q1"]', "v_2": "喷药机",
        "k_qid_3": "Q3", "k_prefix_3": '["Q1", "Q2"]', "v_3": "4",
        "k_qid_4": "Q4", "k_prefix_4": '["Q1", "Q2", "Q3"]', "v_4": "无",
        "k_qid_5": "Q7",
        "k_prefix_5": '["Q1", "Q2", "Q3", "Q4"]', "v_5": "",
    }, follow_redirects=True).get_data(as_text=True)
    assert 'class="rent-box"' not in body
    # Return to rental: the supplement decision is restored and still applies.
    body = client.post("/batch/1/household/2",
                       data=h2_rental_form(mode="supplement"),
                       follow_redirects=True).get_data(as_text=True)
    assert "费用来自补表" in body and "7500" in body
    import storage
    connection = storage.connect(os.environ["SURVEY_DB"])
    assert storage.load_rent_decisions(connection, 2) == \
        {RENT_PREFIX: True}
    connection.close()


def test_replacing_table_drops_supplement_for_unlisted_household(client):
    upload_survey(client)
    configure(client)
    upload_rent(client, "户号,租金\nH2,7500\n")
    clear_h2_fee(client)
    client.post("/batch/1/household/2",
                data=h2_rental_form(mode="supplement"),
                follow_redirects=True)
    header, rows = export_rows(client)
    assert rows["H2"][header.index("Q7 年费用合计（元）")] == "7500"
    # New table no longer lists H2: old supplement value is withdrawn.
    upload_rent(client, "户号,租金\nH1,100\n", filename="rent2.csv")
    header, rows = export_rows(client)
    assert rows["H2"][header.index("Q7 年费用合计（元）")] == ""
    assert rows["H2"][header.index("首个漏答题")] == "Q7"
    page = client.get("/batch/1/household/2").get_data(as_text=True)
    assert "未列在当前租金表" in page


def test_page_open_before_replacement_reads_new_table_on_save(client):
    upload_survey(client)
    configure(client)
    upload_rent(client, "户号,租金\nH2,7500\n")
    clear_h2_fee(client)
    # The page was opened against the old table; meanwhile the ledger changes.
    upload_rent(client, "户号,租金\nH2,9100\n", filename="rent2.csv")
    body = client.post("/batch/1/household/2", data={
        RENT_FIELD: "supplement",
    }, follow_redirects=True).get_data(as_text=True)
    assert "9100" in body and "7500" not in body
    header, rows = export_rows(client)
    assert rows["H2"][header.index("Q7 年费用合计（元）")] == "9100"


def test_page_and_export_always_agree(client):
    upload_survey(client)
    configure(client)
    upload_rent(client, "户号,租金\nH2,7500\n")
    clear_h2_fee(client)
    client.post("/batch/1/household/2",
                data=h2_rental_form(mode="supplement"),
                follow_redirects=True)
    page = client.get("/batch/1/household/2").get_data(as_text=True)
    page_value = re.search(r"当前取值来自租金补表：<strong>([^<]+)</strong>",
                           page).group(1)
    header, rows = export_rows(client)
    export_value = rows["H2"][header.index("Q7 年费用合计（元）")]
    assert page_value == export_value == "7500"


def test_supplement_request_on_ineligible_path_is_ignored(client):
    upload_survey(client)
    configure(client)
    upload_rent(client, "户号,租金\nH2,7500\n")
    # Self-buy household trying to post a rental-path supplement marker.
    body = client.post("/batch/1/household/1", data={
        RENT_FIELD: "supplement",
    }, follow_redirects=True).get_data(as_text=True)
    assert "7500" not in body
    import storage
    connection = storage.connect(os.environ["SURVEY_DB"])
    assert storage.load_rent_decisions(connection, 1) == {}
    connection.close()


def test_manual_fee_still_saves_on_self_buy_path(client):
    upload_survey(client)
    configure(client)
    upload_rent(client, "户号,租金\nH2,7500\n")
    # H1 walks the self-buy branch and reaches Q7 without supplement rights;
    # its ordinary text answer must still save.
    body = client.post("/batch/1/household/1", data={
        "k_qid_1": "Q1", "k_prefix_1": "[]", "v_1": "自购",
        "k_qid_2": "Q2", "k_prefix_2": '["Q1"]', "v_2": "喷药机",
        "k_qid_3": "Q3", "k_prefix_3": '["Q1", "Q2"]', "v_3": "2",
        "k_qid_4": "Q4", "k_prefix_4": '["Q1", "Q2", "Q3"]', "v_4": "无",
        "k_qid_5": "Q7",
        "k_prefix_5": '["Q1", "Q2", "Q3", "Q4"]', "v_5": "13000",
    }, follow_redirects=True).get_data(as_text=True)
    assert 'value="13000"' in body
    header, rows = export_rows(client)
    assert rows["H1"][header.index("Q7 年费用合计（元）")] == "13000"


def test_batch_table_marks_supplement_status(client):
    upload_survey(client)
    configure(client)
    upload_rent(client, "户号,租金\nH2,7500\nH3,500\n")
    body = client.get("/batch/1").get_data(as_text=True)
    assert "可补" in body  # eligible + listed, not yet opted in
    clear_h2_fee(client)
    client.post("/batch/1/household/2",
                data=h2_rental_form(mode="supplement"),
                follow_redirects=True)
    body = client.get("/batch/1").get_data(as_text=True)
    assert "使用补值" in body


def test_batch_missing_question_clears_when_supplement_fills_it(client):
    upload_survey(client)
    configure(client)
    # H2's only blank after the rental walk is the fee question Q7.
    upload_rent(client, "户号,租金\nH2,7500\n")
    body = client.get("/batch/1").get_data(as_text=True)
    h2_row = re.search(r"<tr>\s*<td class=\"strong\">H2</td>.*?</tr>",
                       body, re.S).group(0)
    assert "Q7" in h2_row
    clear_h2_fee(client)
    client.post("/batch/1/household/2",
                data=h2_rental_form(mode="supplement"),
                follow_redirects=True)
    body = client.get("/batch/1").get_data(as_text=True)
    h2_row = re.search(r"<tr>\s*<td class=\"strong\">H2</td>.*?</tr>",
                       body, re.S).group(0)
    assert "badge missing" not in h2_row and "无" in h2_row


def test_bad_file_does_not_replace_metadata(client):
    upload_survey(client)
    configure(client)
    upload_rent(client, "户号,租金\nH2,100\n", filename="good.csv")
    upload_rent(client, "户号,租金\nH2,bad\n", filename="bad.csv")
    body = client.get("/batch/1").get_data(as_text=True)
    assert "good.csv" in body and "bad.csv" not in body


def test_export_without_config_is_unchanged(client):
    upload_survey(client)
    header, rows = export_rows(client)
    # H2 manual fee remains; no supplement column or altered logic.
    assert rows["H2"][header.index("Q7 年费用合计（元）")] == "8000"
    assert 'class="rent-box"' not in client.get("/batch/1/household/2") \
        .get_data(as_text=True)
