"""Flask app: import survey CSV + JSON jump table, edit per household, export.

Key behaviours:

* Import walks the routing rules for every CSV row and keeps only the values
  on the questions the walk actually reached (stopping at the first blank).
* Every answer is stored under the path (question-id sequence) that reached
  it, so two routes into the same question keep separate answers and the
  earlier route's answers reappear when the walk returns to it.
* Exports show each household's current path, its effective answers, and its
  first unanswered question.
* A rent supplement ledger can fill the last numeric question for rental
  paths; see ``rent.py`` for the eligibility and precedence rules.
* Saves happen in one transaction; if anything fails, both the web page and
  the download keep showing the previously saved answers.
"""

from __future__ import annotations

import csv
import io
import json
import os
import sqlite3

from flask import (Flask, abort, flash, redirect, render_template, request,
                   send_file, url_for)

import engine
import importer
import rent
import storage

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 32 * 1024 * 1024
app.secret_key = os.environ.get("SURVEY_SECRET", "orchard-survey-dev")


@app.template_filter("path_key")
def path_key_filter(prefix):
    """Dot-joined path key for form field names (empty path -> ``root``)."""
    return ".".join(prefix) if prefix else "root"

DB_PATH = storage.db_path_from_env()


def get_db():
    directory = os.path.dirname(os.path.abspath(DB_PATH))
    os.makedirs(directory, exist_ok=True)
    return storage.connect(DB_PATH)


@app.errorhandler(sqlite3.Error)
def database_unavailable(error):
    """A storage failure never exposes half-written answers.

    Saves run in a transaction, so the previously committed survey is still
    intact; both the pages and the CSV download keep serving it once storage
    is reachable again.
    """
    app.logger.exception("database error")
    return render_template(
        "error.html",
        title="数据库暂时不可用",
        message="本次操作没有保存，网页和下载都会继续使用上次成功保存的答卷。",
        detail=str(error)), 503


@app.errorhandler(413)
def too_large(error):
    flash("上传文件过大（上限 32 MB）", "error")
    return redirect(url_for("index"))


def load_batch_or_404(connection, batch_id):
    info = storage.get_batch(connection, batch_id)
    if info is None:
        abort(404)
    return info


@app.get("/")
def index():
    connection = get_db()
    batches = storage.list_batches(connection)
    connection.close()
    return render_template("index.html", batches=batches)


@app.post("/upload")
def upload():
    csv_file = request.files.get("csv_file")
    json_file = request.files.get("json_file")
    if csv_file is None or not csv_file.filename:
        flash("请选择答卷 CSV 文件", "error")
        return redirect(url_for("index"))
    if json_file is None or not json_file.filename:
        flash("请选择 JSON 跳题表", "error")
        return redirect(url_for("index"))

    try:
        definition, warnings, rows, _, _ = importer.parse(
            csv_file.read(), json_file.read())
    except (importer.ImportError_, engine.DefinitionError) as error:
        flash("导入失败：%s" % error, "error")
        return redirect(url_for("index"))

    answers = importer.to_import_answers(definition, rows)
    name = request.form.get("batch_name", "").strip() or \
        os.path.splitext(os.path.basename(csv_file.filename))[0]

    connection = get_db()
    try:
        batch_id = storage.create_batch(
            connection, name, definition,
            [(row["household_no"], row["row_number"]) for row in rows],
            answers)
    finally:
        connection.close()

    flash("已导入 %d 户，%d 道题" % (len(rows), len(definition)), "success")
    if warnings:
        flash("；".join(dict.fromkeys(warnings)), "warning")
    return redirect(url_for("batch", batch_id=batch_id))


@app.get("/batch/<int:batch_id>")
def batch(batch_id):
    connection = get_db()
    info = load_batch_or_404(connection, batch_id)
    definition = info["definition"]
    households = storage.list_households(connection, batch_id)
    rent_config = storage.get_rent_config(connection, batch_id)
    rent_entries = storage.load_rent_entries(connection, batch_id) \
        if rent_config else {}
    rent_file = storage.get_rent_file(connection, batch_id) if rent_config \
        else None

    summaries = []
    for household in households:
        stored = storage.load_answers(connection, household["id"])
        steps = engine.walk_stored(definition, stored)
        missing = engine.first_missing(steps)
        item = {
            "id": household["id"],
            "household_no": household["household_no"],
            "route": engine.route(steps),
            "missing": missing["qid"] if missing else None,
            "answered": sum(1 for step in steps if step["answered"]),
            "rent_eligible": False,
            "rent_listed": household["household_no"] in rent_entries,
        }
        if rent_config:
            decisions = storage.load_rent_decisions(connection, household["id"])
            annotated = rent.annotate_steps(
                steps, rent_config, decisions,
                rent_entries.get(household["household_no"], ""))
            item["rent_eligible"] = rent.is_eligible(steps, rent_config)
            item["rent_using"] = any(
                step["fee_source"] == rent.SUPPLEMENT for step in annotated)
            effective_missing = rent.first_effective_missing(annotated)
            item["missing"] = effective_missing["qid"] \
                if effective_missing else None
        summaries.append(item)
    connection.close()

    single_questions = [question for question in definition
                        if question["type"] == engine.SINGLE]
    fee_qid = rent.last_number_question(definition)
    return render_template(
        "batch.html", batch=info, households=summaries,
        question_count=len(definition), rent_config=rent_config,
        rent_file=rent_file, rent_count=len(rent_entries),
        single_questions=single_questions, fee_qid=fee_qid)


@app.post("/batch/<int:batch_id>/rent/config")
def rent_config(batch_id):
    connection = get_db()
    info = load_batch_or_404(connection, batch_id)
    try:
        config = rent.validate_config(
            info["definition"],
            request.form.get("source_qid", ""),
            request.form.get("rental_option", ""),
            request.form.get("fee_qid", ""))
        storage.save_rent_config(
            connection, batch_id, config["source_qid"],
            config["rental_option"], config["fee_qid"])
    except rent.RentError as error:
        connection.close()
        flash("补表设置未保存：%s（仍使用上次的设置）" % error, "error")
    except Exception as error:  # transaction rolled back; nothing changed
        connection.close()
        app.logger.exception("rent config failed")
        flash("补表设置未保存：%s（仍使用上次的设置）" % error, "error")
    else:
        connection.close()
        flash("补表已设置：%s 选「%s」时，可用末题 %s 的租金补值"
              % (config["source_qid"], config["rental_option"],
                 config["fee_qid"]), "success")
    return redirect(url_for("batch", batch_id=batch_id))


@app.post("/batch/<int:batch_id>/rent/upload")
def rent_upload(batch_id):
    connection = get_db()
    info = load_batch_or_404(connection, batch_id)
    config = storage.get_rent_config(connection, batch_id)
    if config is None:
        connection.close()
        flash("请先在批次页选择设备来源单选题和租赁选项，再上传租金补表",
              "error")
        return redirect(url_for("batch", batch_id=batch_id))

    rent_file = request.files.get("rent_file")
    if rent_file is None or not rent_file.filename:
        connection.close()
        flash("请选择租金 CSV 文件", "error")
        return redirect(url_for("batch", batch_id=batch_id))

    known = [household["household_no"]
             for household in storage.list_households(connection, batch_id)]
    try:
        entries = rent.parse_rent_csv(rent_file.read(), known)
        # The whole replacement is one transaction: any failure here keeps
        # the previously accepted table in use.
        storage.replace_rent_table(
            connection, batch_id,
            os.path.basename(rent_file.filename), entries)
    except (rent.RentError, importer.ImportError_) as error:
        connection.close()
        flash("租金补表未生效：%s（继续使用上次的表）" % error, "error")
    except Exception as error:
        connection.close()
        app.logger.exception("rent upload failed")
        flash("租金补表未生效：%s（继续使用上次的表）" % error, "error")
    else:
        connection.close()
        flash("租金补表已更新：%d 户" % len(entries), "success")
    return redirect(url_for("batch", batch_id=batch_id))


@app.get("/batch/<int:batch_id>/household/<int:household_id>")
def household(batch_id, household_id):
    connection = get_db()
    info = load_batch_or_404(connection, batch_id)
    record = storage.get_household(connection, batch_id, household_id)
    if record is None:
        connection.close()
        abort(404)
    stored = storage.load_answers(connection, household_id)
    rent_context = _load_rent_context(connection, batch_id, record, stored)
    connection.close()
    return _render_household(info, record, stored, rent_context)


@app.post("/batch/<int:batch_id>/household/<int:household_id>")
def save_household(batch_id, household_id):
    connection = get_db()
    info = load_batch_or_404(connection, batch_id)
    record = storage.get_household(connection, batch_id, household_id)
    if record is None:
        connection.close()
        abort(404)

    submitted = collect_submitted(request.form)
    fee_modes = collect_fee_modes(request.form)
    stored = storage.load_answers(connection, household_id)
    rent_config = storage.get_rent_config(connection, batch_id)
    try:
        if rent_config:
            answer_changes, decision_changes, ignored, rent_warnings = \
                rent.plan_household(info["definition"], stored, submitted,
                                    fee_modes, rent_config)
        else:
            answer_changes, ignored = engine.plan_changes(
                info["definition"], stored, submitted)
            decision_changes, rent_warnings = {}, []
        if decision_changes:
            storage.save_rent_changes(
                connection, household_id, answer_changes, decision_changes)
        else:
            storage.save_answers(connection, household_id, answer_changes)
    except engine.DefinitionError as error:
        connection.close()
        flash("保存失败：%s（网页和下载仍显示上次保存的答卷）" % error, "error")
        return redirect(url_for("household", batch_id=batch_id,
                                household_id=household_id))
    except Exception as error:  # transaction rolled back; nothing changed
        connection.close()
        app.logger.exception("save failed")
        flash("保存失败：%s（网页和下载仍显示上次保存的答卷）" % error, "error")
        return redirect(url_for("household", batch_id=batch_id,
                                household_id=household_id))

    current = storage.load_answers(connection, household_id)
    rent_context = _load_rent_context(connection, batch_id, record, current)
    connection.close()
    if ignored:
        flash("题 %s 不在当前路径上，未保存" % "、".join(dict.fromkeys(ignored)),
              "warning")
    for warning in rent_warnings:
        flash(warning, "warning")
    saved = sum(1 for value in answer_changes.values() if value is not None)
    flash("已保存 %d 处修改" % saved, "success")
    return _render_household(info, record, current, rent_context)


def collect_submitted(form):
    """Turn the edit form into ``[(qid, prefix, value)]`` in page order."""
    entries = []
    index = 1
    while ("k_qid_%d" % index) in form:
        qid = form["k_qid_%d" % index]
        prefix = form.get("k_prefix_%d" % index, "[]")
        try:
            parsed = json.loads(prefix)
            prefix = tuple(str(item) for item in parsed)
        except (TypeError, ValueError):
            prefix = ()
        entries.append((qid, prefix, form.get("v_%d" % index, "")))
        index += 1
    return entries


def collect_fee_modes(form):
    """Per-path fee choice (``supplement`` / ``manual`` / ``blank``).

    Field names carry the path as a dot-joined key
    (``fee_mode_Q1.Q5``; the empty path is ``fee_mode_root``).
    """
    modes = {}
    for key in form:
        if not key.startswith("fee_mode_"):
            continue
        raw_prefix = key[len("fee_mode_"):]
        prefix = () if raw_prefix == "root" else tuple(raw_prefix.split("."))
        mode = form.get(key, "").strip()
        if mode in (rent.SUPPLEMENT, rent.MANUAL, rent.BLANK):
            modes[prefix] = mode
    return modes


def _load_rent_context(connection, batch_id, record, stored):
    """Everything the edit page/export need to resolve the fee question."""
    config = storage.get_rent_config(connection, batch_id)
    if config is None:
        return None
    entries = storage.load_rent_entries(connection, batch_id)
    decisions = storage.load_rent_decisions(connection, record["id"])
    rent_value = entries.get(record["household_no"], "")
    return {"config": config, "rent_value": rent_value,
            "listed": record["household_no"] in entries,
            "decisions": decisions}


def _render_household(info, record, stored, rent_context=None):
    definition = info["definition"]
    steps = engine.walk_stored(definition, stored)
    if rent_context is not None:
        annotated = rent.annotate_steps(
            steps, rent_context["config"], rent_context["decisions"],
            rent_context["rent_value"])
        missing = rent.first_effective_missing(annotated)
    else:
        annotated = [{**step, "effective_value": step["value"]}
                     for step in steps]
        missing = engine.first_missing(steps)
    return render_template(
        "household.html",
        batch=info,
        household=record,
        steps=annotated,
        missing=missing,
        others=engine.other_path_answers(definition, stored, steps),
        rent_context=rent_context,
    )


@app.get("/batch/<int:batch_id>/export.csv")
def export_csv(batch_id):
    connection = get_db()
    info = load_batch_or_404(connection, batch_id)
    definition = info["definition"]
    households = storage.list_households(connection, batch_id)
    rent_config = storage.get_rent_config(connection, batch_id)
    rent_entries = storage.load_rent_entries(connection, batch_id) \
        if rent_config else {}

    qids = [question["id"] for question in definition]
    titles = {question["id"]: question["title"] for question in definition}

    output = io.StringIO()
    writer = csv.writer(output)
    header = ["户号", "当前路径", "已答题数"]
    header += ["%s %s" % (qid, titles[qid]) for qid in qids]
    header += ["首个漏答题", "漏答题干"]
    writer.writerow(header)

    for household in households:
        stored = storage.load_answers(connection, household["id"])
        steps = engine.walk_stored(definition, stored)
        if rent_config:
            decisions = storage.load_rent_decisions(connection, household["id"])
            annotated = rent.annotate_steps(
                steps, rent_config, decisions,
                rent_entries.get(household["household_no"], ""))
            values = {step["qid"]: step["effective_value"] for step in annotated
                      if step["effective_value"] != ""}
            missing = rent.first_effective_missing(annotated)
        else:
            values = {step["qid"]: step["value"] for step in steps
                      if step["answered"]}
            missing = engine.first_missing(steps)
        row = [household["household_no"], " → ".join(engine.route(steps)),
               len(values)]
        row += [values.get(qid, "") for qid in qids]
        row += [missing["qid"] if missing else "",
                missing["title"] if missing else ""]
        writer.writerow(row)

    connection.close()
    data = output.getvalue().encode("utf-8-sig")
    return send_file(io.BytesIO(data), mimetype="text/csv",
                     as_attachment=True,
                     download_name="survey_%d_export.csv" % batch_id)


@app.get("/batch/<int:batch_id>/definition.json")
def export_definition(batch_id):
    connection = get_db()
    info = load_batch_or_404(connection, batch_id)
    connection.close()
    return info["definition"]


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")),
            debug=os.environ.get("SURVEY_DEBUG") == "1")
