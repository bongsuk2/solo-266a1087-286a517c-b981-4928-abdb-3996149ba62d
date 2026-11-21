"""Rent supplement table rules for the orchard equipment survey.

The cooperative keeps a separate rent ledger.  A batch may be configured once
with:

* the single-choice *source* question (e.g. 设备来源) and its rental option
  (e.g. 租赁);
* the questionnaire's last question, which must be a numeric *fee* question
  (e.g. 年费用合计).

A rent CSV then maps household numbers to non-negative rents.  The supplement
can only fill the fee of a household whose current walk actually chose the
rental option at the source question and reached the fee question.

Precedence for the fee value is identical on the edit page and in the export:

1. a manually saved answer on the fee question (blanks stay blank);
2. the supplement amount, only when the household opted in for that path and
   its number is listed in the current rent table;
3. blank.

This module is framework free so the rules can be tested in isolation.
"""

from __future__ import annotations

import math

import engine
import importer

RENT_HEADERS = ("租金", "租金（元）", "租金(元)", "租赁费", "租赁金额",
                "rent", "rent_amount", "amount")
SUPPLEMENT = "supplement"
MANUAL = "manual"
BLANK = "blank"


class RentError(ValueError):
    """The rent configuration or rent CSV cannot be accepted."""


def last_number_question(definition):
    """The fee question: the questionnaire's last question if it is numeric."""
    if not definition:
        return None
    last = definition[-1]
    return last["id"] if last.get("type") == engine.NUMBER else None


def validate_config(definition, source_qid, rental_option, fee_qid=None):
    """Validate a rent supplement configuration.

    Returns the normalized config dict ``{source_qid, rental_option,
    fee_qid}``; raises :class:`RentError` otherwise.
    """
    by_qid = {question["id"]: question for question in definition}
    source_qid = (source_qid or "").strip()
    rental_option = (rental_option or "").strip()
    if not source_qid:
        raise RentError("请选择设备来源单选题")
    source = by_qid.get(source_qid)
    if source is None:
        raise RentError("来源题 %s 不存在" % source_qid)
    if source.get("type") != engine.SINGLE:
        raise RentError("题 %s 不是单选题" % source_qid)
    if not rental_option:
        raise RentError("请选择租赁选项")
    if rental_option not in (source.get("options") or []):
        raise RentError("题 %s 没有选项「%s」" % (source_qid, rental_option))

    expected_fee = last_number_question(definition)
    if expected_fee is None:
        raise RentError("问卷末题不是数值题，无法确定费用题")
    fee_qid = (fee_qid or expected_fee).strip()
    if fee_qid != expected_fee:
        raise RentError("费用题必须是问卷末题 %s" % expected_fee)
    fee = by_qid.get(fee_qid)
    if fee is None or fee.get("type") != engine.NUMBER:
        raise RentError("题 %s 不是数值题" % fee_qid)

    return {"source_qid": source_qid, "rental_option": rental_option,
            "fee_qid": fee_qid}


def parse_amount(cell):
    """Parse a non-negative numeric rent cell; return its canonical text.

    Integers render without a trailing ``.0`` so the values stay close to what
    the ledger wrote.  Raises :class:`RentError` on anything else.
    """
    text = (cell or "").strip()
    if text == "":
        raise RentError("租金不能为空")
    try:
        number = float(text)
    except ValueError:
        raise RentError("租金「%s」不是数值" % text)
    if not math.isfinite(number):
        raise RentError("租金「%s」不是有效数值" % text)
    if number < 0:
        raise RentError("租金「%s」不能为负数" % text)
    if number.is_integer():
        return str(int(number))
    return ("%.10f" % number).rstrip("0").rstrip(".")


def parse_rent_csv(raw, known_household_nos):
    """Validate a rent CSV and return ``{household_no: rent_text}``.

    The file needs exactly a household column and a rent column.  Duplicate or
    unknown household numbers, non-numeric or negative rents, and empty files
    all reject the whole upload so the previously accepted table stays in use.
    """
    rows = importer.read_csv(raw)
    headers = [importer._clean_header(header) for header in rows[0]]
    if not any(headers):
        raise RentError("CSV 表头为空")

    household_position = importer.find_household_column(headers)
    rent_position = _find_rent_column(headers, household_position)
    if rent_position is None:
        raise RentError("CSV 中找不到租金列（表头需含「租金」）")

    known = set(known_household_nos)
    entries = {}
    for row_number, raw_row in enumerate(rows[1:], start=1):
        if not any((cell or "").strip() for cell in raw_row):
            continue
        household_no = (raw_row[household_position]
                        if household_position < len(raw_row) else "").strip()
        if not household_no:
            raise RentError("CSV 第 %d 行缺少户号" % (row_number + 1))
        if household_no in entries:
            raise RentError("户号 %s 在租金表中重复出现" % household_no)
        if household_no not in known:
            raise RentError("户号 %s 不在本批次中" % household_no)
        cell = (raw_row[rent_position]
                if rent_position < len(raw_row) else "")
        entries[household_no] = parse_amount(cell)

    if not entries:
        raise RentError("CSV 中没有数据行")
    return entries


def _find_rent_column(headers, household_position):
    for position, header in enumerate(headers):
        if position == household_position:
            continue
        lowered = header.lower()
        if lowered in RENT_HEADERS or "租金" in header or "租赁费" in header:
            return position
    return None


def eligible_steps(steps, config):
    """Steps of the current walk that may use the supplement.

    A step is eligible when the walk answered the source question with the
    rental option and reached the fee question.  Returns
    ``(source_step, fee_step)`` or ``(None, None)``.
    """
    if not config:
        return None, None
    source_step = next((step for step in steps
                        if step["qid"] == config["source_qid"]), None)
    if source_step is None or not source_step["answered"] or \
            source_step["value"] != config["rental_option"]:
        return None, None
    fee_step = next((step for step in steps
                     if step["qid"] == config["fee_qid"]), None)
    if fee_step is None:
        return None, None
    return source_step, fee_step


def is_eligible(steps, config):
    source_step, fee_step = eligible_steps(steps, config)
    return source_step is not None and fee_step is not None


def effective_fee(manual_value, decisions, fee_prefix, rent_value,
                  config_present):
    """Resolve the fee value with the manual → supplement → blank precedence.

    Returns ``(value, source)`` where source is one of :data:`MANUAL`,
    :data:`SUPPLEMENT` or :data:`BLANK`.  ``decisions`` maps path prefixes to
    the per-path opt-in boolean; ``fee_prefix`` is the path at which the
    current walk reached the fee question.
    """
    if not engine.is_blank(manual_value):
        return str(manual_value).strip(), MANUAL
    if config_present and decisions.get(fee_prefix) and rent_value:
        return str(rent_value), SUPPLEMENT
    return "", BLANK


def annotate_steps(steps, config, decisions, rent_value):
    """Copy walk steps with effective fee values and source markers.

    Every step gains ``effective_value`` and ``fee_source``; the fee step also
    carries ``eligible`` (the current walk chose rental and reached the fee),
    ``supplement_value`` (when available), ``can_supplement`` and the
    ``use_supplement`` choice that should be preselected.
    """
    out = []
    source_step, fee_step = eligible_steps(steps, config) if config \
        else (None, None)
    eligible = source_step is not None and fee_step is not None
    for step in steps:
        item = dict(step)
        item["effective_value"] = step["value"]
        item["fee_source"] = None
        item["eligible"] = False
        item["can_supplement"] = False
        item["supplement_value"] = ""
        item["use_supplement"] = False
        if config and fee_step is not None and \
                step["qid"] == config["fee_qid"] and \
                step["prefix"] == fee_step["prefix"]:
            prefix = fee_step["prefix"]
            opted = bool(decisions.get(prefix))
            item["eligible"] = eligible
            item["can_supplement"] = eligible
            item["supplement_value"] = str(rent_value or "")
            item["use_supplement"] = (eligible and opted and bool(rent_value)
                                      and engine.is_blank(step["value"]))
            if not engine.is_blank(step["value"]):
                item["effective_value"] = str(step["value"]).strip()
                item["fee_source"] = MANUAL
            elif eligible and opted and rent_value:
                item["effective_value"] = str(rent_value)
                item["fee_source"] = SUPPLEMENT
            else:
                item["fee_source"] = BLANK
        out.append(item)
    return out


def first_effective_missing(annotated):
    """First step still blank after applying eligible supplement values."""
    for step in annotated:
        if not step["effective_value"]:
            return step
    return None


def plan_household(definition, stored, submitted, fee_modes, config):
    """Plan answer edits together with supplement decisions for one save.

    ``fee_modes`` maps fee prefixes to ``supplement`` / ``manual`` /
    ``blank``.  Every question first goes through :func:`engine.plan_changes`
    so stale off-path fields are rejected exactly as on a batch without a
    supplement.  The fee question's answer changes are then reconciled with
    the per-path opt-in:

    * ``supplement`` on an eligible path never writes a value into the
      answer table; an existing manual answer keeps precedence and stays
      stored, while a blank cell is filled at view/export time;
    * ``manual`` keeps the submitted text as an ordinary answer and clears
      the opt-in;
    * ``blank`` deletes the answer and the opt-in.

    Returns ``(answer_changes, decision_changes, ignored, warnings)``.
    """
    fee_qid = config["fee_qid"] if config else None
    answer_changes, ignored = engine.plan_changes(
        definition, stored, submitted)

    # Re-walk the path produced by the just-accepted edits before deciding
    # whether a supplement request is still valid.
    staged = dict(stored)
    for key, value in answer_changes.items():
        if value is None:
            staged.pop(key, None)
        else:
            staged[key] = value
    steps = engine.walk_stored(definition, staged)
    _, fee_step = eligible_steps(steps, config) if config else (None, None)

    decision_changes = {}
    warnings = []

    if fee_step is not None:
        prefix = fee_step["prefix"]
        key = (prefix, fee_qid)
        mode = (fee_modes.get(prefix) or "").strip() or MANUAL
        if mode == SUPPLEMENT:
            # plan_changes may have deleted a recorded manual answer because
            # the text box was empty while the radio asked for the supplement;
            # manual values always win, so keep that answer untouched.
            answer_changes.pop(key, None)
            decision_changes[prefix] = True
        else:
            # manual / blank: the engine change already reflects the text box,
            # including deletions; only remember that the opt-in is off.
            decision_changes[prefix] = False
    else:
        # The walk no longer reaches a supplement-eligible fee: a supplement
        # request carried by a stale field must not create a decision.
        stale = {tuple(prefix) for qid, prefix, _ in submitted
                 if qid == fee_qid and
                 (fee_modes.get(tuple(prefix)) or "") == SUPPLEMENT}
        if stale:
            warnings.append("当前路径不符合补表条件，费用题的补表选择未保存")

    return answer_changes, decision_changes, ignored, warnings
