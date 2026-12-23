"""Selector-specific parsing and shared utilities for existing callers."""

import json
import random
import re
import sqlite3

# Re-export the shared helpers without duplicating their implementations.
from core.utils import (
    AGG_OPS as AGG_OPS,
    CLAUSE_KEYWORDS as CLAUSE_KEYWORDS,
    COND_OPS as COND_OPS,
    HARDNESS as HARDNESS,
    JOIN_KEYWORDS as JOIN_KEYWORDS,
    ORDER_OPS as ORDER_OPS,
    SQL_OPS as SQL_OPS,
    TABLE_TYPE as TABLE_TYPE,
    UNIT_OPS as UNIT_OPS,
    WHERE_OPS as WHERE_OPS,
    add_prefix as add_prefix,
    check_selector_response as check_selector_response,
    count_agg as count_agg,
    count_component1 as count_component1,
    count_component2 as count_component2,
    count_others as count_others,
    eval_hardness as eval_hardness,
    extract_table_names as extract_table_names,
    extract_world_info as extract_world_info,
    get_all_tables as get_all_tables,
    get_files as get_files,
    get_nestedSQL as get_nestedSQL,
    get_used_tables as get_used_tables,
    has_agg as has_agg,
    is_email as is_email,
    is_valid_date as is_valid_date,
    is_valid_date_column as is_valid_date_column,
    load_json_file as load_json_file,
    load_jsonl_file as load_jsonl_file,
    parse_qa_pairs as parse_qa_pairs,
    parse_sql as parse_sql,
    parse_subq as parse_subq,
    read_txt_file as read_txt_file,
    rename_file as rename_file,
    replace_multiple_spaces as replace_multiple_spaces,
    save_file as save_file,
    save_json_file as save_json_file,
    save_jsonl_file as save_jsonl_file,
)


# Keep the gold schema cache local to this module.
gold_schema = []


def get_gold_columns(idx, db_path) -> dict:
    global gold_schema
    if gold_schema == []:
        input_file = "data/bird/dev_gold_schema.json"
        with open(input_file, encoding='utf8') as f:
            gold_schema = json.load(f)
    table2cols = gold_schema[idx]["columns_map"]

    sch = {}
    conn = sqlite3.connect(db_path)
    conn.text_factory = lambda b: b.decode(errors="ignore")
    cursor = conn.cursor()
    cursor.execute("SELECT name FROM sqlite_master WHERE type=\'table\'")
    tables = cursor.fetchall()
    table_names = [a[0] for a in tables if a[0] != 'sqlite_sequence']
    for table_name in table_names:
        cursor.execute(f"PRAGMA table_info(`{table_name}`)")
        columns = cursor.fetchall()
        all_columns = [cinfo[1] for cinfo in columns]
        gold_columns = table2cols.get(table_name, [])
        gold_columns = [str(item).replace('`', '') for item in gold_columns]
        unused_columns = list(set(all_columns).difference(set(gold_columns)))
        random.shuffle(unused_columns)
        sch[table_name] = {
            "chosen columns": gold_columns + unused_columns[:3],  # used golden cols + unused random 3 cols
            "discarded columns": []
        }
    return sch


def parse_json(text: str, *, verbose: bool = True) -> dict:
    if "json" in text:
        start = text.find("```json")
        end = text.find("```", start + 7)
        if start != -1 and end != -1:
            json_string = text[start + 7: end]
            if verbose:
                print(json_string)
            try:
                json_data = json.loads(json_string)
                return json_data
            except:
                if verbose:
                    print(f"error: parse json error!\n")
                    print(f"json_string: {json_string}\n\n")
                pass
    elif "```" in text:
        start = text.find("```")
        end = text.find("```", start + 3)
        if start != -1 and end != -1:
            json_string = text[start + 3: end]

            try:
                json_data = json.loads(json_string)
                return json_data
            except:
                if verbose:
                    print(f"error: parse json error!\n")
                    print(f"json_string: {json_string}\n\n")
                pass
    else:
        start =  text.find("{")
        end = text.find("}", start + 1)
        if start != -1:
            json_string = text[start: end + 1]
            try:
                json_data = json.loads(json_string)
                return json_data
            except:
                if verbose:
                    print(f"error: parse json error!\n")
                    print(f"json_string: {json_string}\n\n")
                pass
    return {}


def check_letter(s):
    for char in s:
        if char.isalpha():
            return True
    return False


def contain_value(s):
    pattern = r"\s+'(.*?)'"
    r = re.compile(pattern)
    if r.search(s) != None:
        return re.findall(pattern, s)
    else:
        return None


def get_chosen_schema(raw_linked_schema:dict) -> dict:
    if raw_linked_schema == {}:
        return {}
    try:
        linked_schema = dict()
        for key,value in raw_linked_schema.items():
            for column in value:
                table = column.split('.')[0]
                col = column.split('.')[1]
                if linked_schema.get(table) == None:
                    linked_schema[table] = {col}
                else:
                    linked_schema[table].add(col)
        for key in linked_schema.keys():
            linked_schema[key] = list(linked_schema[key])
        return linked_schema
    except:
        return {}


def parse_single_sql(res: str) -> str:  # if do not need decompose, just one code block is OK!
    """Return SQL in markdown block"""
    lines = res.split('\n')
    iter, start_idx, end_idx = -1, -1, -1
    for idx in range(iter + 1, len(lines)):
        if '```' in lines[idx]:
            start_idx = idx
            break
    if start_idx == -1: return ""
    for idx in range(start_idx + 1, len(lines)):
        if '```' in lines[idx]:
            end_idx = idx
            break
    if end_idx == -1: return ""

    return " ".join(lines[start_idx + 1: end_idx])


def extract_sql(a: str) -> str:
    k = a.split("```")
    check_format = False
    sql_list = []
    for statement in k:
        if 'sql' in statement:
            sql_list.append(statement)
            check_format = True
    if not check_format:
        for statement in k:
            if 'SELECT' in statement:
                sql_list.append(statement)

    if len(sql_list) > 0:
        sql = sql_list[-1]
        token_list = sql.split('\n')
        for i in range(len(token_list)):
            if "--" in token_list[i]:
                token_list[i] = token_list[i].split("--")[0]
            token_list[i] = token_list[i].strip()
        final_sql = ' '.join(token_list).replace('sql ','')
    else:
        final_sql = None
    return final_sql


def extract_subquery(reply:str) -> list:
    try:
        answer = reply.split('\n')
        subqueries = []
        for i in range(len(answer)):
            if "##" in answer[i]:
                sublist = answer[i].split(":")
                subqueries.append(sublist[1].strip())
    except:
        subqueries = []
    return subqueries


def divide_targets_conditions(reply: str) -> list:
    decomposition = "Targets:" + reply.split("Targets:")[1]
    temp = decomposition.split("Conditions:")
    targets = temp[0].strip()
    conditions = "Conditions:" + temp[1].strip()
    return [targets,conditions]


def extract_new_CoT(reply: str) -> str:
    if "**" in reply:
        return reply.split("**")[2]
    else:
        return reply


def detect_special_char(name):
    for special_char in ['(', '-', ')', ' ', '/']:
        if special_char in name:
            return True

    return False


def add_quotation_mark(s):
    return "`" + s + "`"


def get_matched_content_sequence(matched_contents):
    content_sequence = ""
    if matched_contents == None:
        content_sequence = "NULL"
    elif len(matched_contents) != 0:
        for tc_name, contents in matched_contents.items():
            table_name = tc_name.split(".")[0]
            column_name = tc_name.split(".")[1]
            column_name = add_quotation_mark(column_name)
            content_sequence += table_name + "." + column_name + " ( " + " , ".join(contents) + " )\n"
    else:
        content_sequence = "NULL"

    return content_sequence.strip()
