from __future__ import annotations

import abc
from copy import deepcopy
import json
import os
import sqlite3
import sys
import time
from typing import List

import pandas as pd
from tqdm import tqdm, trange

from core.bridge_content_encoder import get_matched_entries
from core.const import (
    JOIN_PATH_GUARD_NAME,
    PCSL_TOP_K,
    SAGE_DRIVEN_DECOMPOSER_NAME,
    SAGE_DRIVEN_SELECTOR_NAME,
    SAGE_REFINER_NAME,
    decomposer_template,
    selector_template,
    summarizer_template,
)
from core.json_response import InvalidJSONObject
from core.match_cache import (
    get_match_cache_key,
    get_match_cache_metadata,
    get_match_cache_path,
    load_match_cache,
    save_match_cache,
)
from core.schema_graph import SchemaRegistry
from core.prompts import spider_decomposer_prompt_path
from core.utils import parse_sql_from_string
from core.utils_difficult import (
    extract_world_info,
    get_chosen_schema,
    get_matched_content_sequence,
    is_email,
    is_valid_date_column,
    load_json_file,
)

LLM_API_FUC = None
try:
    from core import llm
    LLM_API_FUC = llm.safe_call_llm
    print(f"Use func from core.llm in agents.py")
except:
    print("Please prepare the code related to the large language model.")


class BaseAgent(metaclass=abc.ABCMeta):
    def __init__(self):
        pass

    @abc.abstractmethod
    def talk(self, message: dict):
        pass


class SAGE_Driven_Selector(BaseAgent):
    """
    Get database description and then extract entities from questions before selecting related schema
    """
    name = SAGE_DRIVEN_SELECTOR_NAME
    description = "Get database description and then extract entities from questions before selecting related schema"

    def __init__(self, dataset_mode: str, data_path: str, tables_json_path: str, model_name: str,
                 dataset_name: str, dataset_path: str, lazy: bool = False, without_selector: bool = False,
                 enable_pcsl: bool = True, schema_registry: SchemaRegistry | None = None):
        super().__init__()
        self.data_path = data_path.rstrip('/').rstrip('\\')
        self.tables_json_path = tables_json_path
        self.model_name = model_name
        self.dataset_name = dataset_name
        self.dataset_path = dataset_path
        self.dataset_mode = dataset_mode
        # summary of db (stay in the memory during generating prompt)
        self.db2infos = {}  
        # store all db to tables.json dict by tables_json_path
        self.db2dbjsons = {}
        self.init_db2jsons()
        if not lazy:
            self._load_all_db_info()
        self.total_content_dict = {}
        # match the related values in database
        self.match_dict = self._data_prematch()
        self._message = {}
        # summarize each table
        if self.dataset_name != "spider":
            self.db_summary = self._get_summary()
        else:
            self.db_summary = {}
        self.without_selector = without_selector
        self.enable_pcsl = enable_pcsl
        self.schema_registry = schema_registry
    
    def init_db2jsons(self):
        if not os.path.exists(self.tables_json_path):
            raise FileNotFoundError(f"tables.json not found in {self.tables_json_path}")
        data = load_json_file(self.tables_json_path)
        for item in data:
            db_id = item['db_id']
            
            table_names = item['table_names']
            item['table_count'] = len(table_names)
            
            column_count_lst = [0] * len(table_names)
            for tb_idx, col in item['column_names']:
                if tb_idx >= 0:
                    column_count_lst[tb_idx] += 1
            item['max_column_count'] = max(column_count_lst)
            item['total_column_count'] = sum(column_count_lst)
            item['avg_column_count'] = sum(column_count_lst) // len(table_names)
            
            time.sleep(0.2)
            self.db2dbjsons[db_id] = item

    def _get_column_attributes(self, cursor, table):
        cursor.execute(f"PRAGMA table_info(`{table}`)")
        columns = cursor.fetchall()
        return [row[1] for row in columns], [row[2] for row in columns]

    def _get_unique_column_values_str(self, cursor, table, column_names, column_types, 
                                      json_column_names, is_key_column_lst):

        col_to_values_str_lst = []
        col_to_values_str_dict = {}

        key_col_list = [json_column_names[i] for i, flag in enumerate(is_key_column_lst) if flag]

        for idx, column_name in enumerate(column_names):
            # Skip primary and foreign keys.
            if column_name in key_col_list:
                continue
            
            lower_column_name: str = column_name.lower()
            if lower_column_name.endswith('id') or \
                lower_column_name.endswith('email') or \
                lower_column_name.endswith('url'):
                values_str = ''
                col_to_values_str_dict[column_name] = values_str
                continue

            sql = f"SELECT `{column_name}` FROM `{table}` GROUP BY `{column_name}` ORDER BY COUNT(*) DESC"
            cursor.execute(sql)
            values = cursor.fetchall()
            values = [value[0] for value in values]

            values_str = ''
            try:
                values_str = self._get_value_examples_str(values, column_types[idx])
            except Exception as e:
                print(f"\nerror: get_value_examples_str failed, Exception:\n{e}\n")

            col_to_values_str_dict[column_name] = values_str

        for k, column_name in enumerate(json_column_names):
            values_str = ''

            is_key = is_key_column_lst[k]

            # pk or fk do not need value str
            if is_key:
                values_str = ''
            elif column_name in col_to_values_str_dict:
                values_str = col_to_values_str_dict[column_name]
            else:
                print(col_to_values_str_dict)
                time.sleep(3)
                print(f"error: column_name: {column_name} not found in col_to_values_str_dict")
            
            col_to_values_str_lst.append([column_name, values_str])
        
        return col_to_values_str_lst
    

    def _get_value_examples_str(self, values: List[object], col_type: str):
        # Get the values stored in a column and refine them according to the column's specific situation
        if not values:
            return ''
        if len(values) > 10 and col_type in ['INTEGER', 'REAL', 'NUMERIC', 'FLOAT', 'INT']:
            return ''
        
        vals = []
        has_null = False
        for v in values:
            if v is None:
                has_null = True
            else:
                tmp_v = str(v).strip()
                if tmp_v == '':
                    continue
                else:
                    vals.append(v)
        if not vals:
            return ''
        
        # drop meaningless values
        if col_type in ['TEXT', 'VARCHAR']:
            new_values = []
            
            for v in vals:
                if not isinstance(v, str):
                    
                    new_values.append(v)
                else:
                    if self.dataset_name == 'spider':
                        v = v.strip()
                    if v == '': # exclude empty string
                        continue
                    elif ('https://' in v) or ('http://' in v): # exclude url
                        return ''
                    elif is_email(v): # exclude email
                        return ''
                    else:
                        new_values.append(v)
            vals = new_values
            tmp_vals = [len(str(a)) for a in vals]
            if not tmp_vals:
                return ''
            max_len = max(tmp_vals)
            if max_len > 50:
                return ''
        
        if not vals:
            return ''
        
        vals = vals[:6]

        is_date_column = is_valid_date_column(vals)
        if is_date_column:
            vals = vals[:1]

        if has_null:
            vals.insert(0, None)
        
        val_str = str(vals)
        return val_str
    
    def _load_single_db_info(self, db_id: str) -> dict:
        table2coldescription = {} # Dict {table_name: [(column_name, full_column_name, column_description), ...]}
        table2primary_keys = {} # DIct {table_name: [primary_key_column_name,...]}
        
        table_foreign_keys = {} # Dict {table_name: [(from_col, to_table, to_col), ...]}
        table_unique_column_values = {} # Dict {table_name: [(column_name, examples_values_str)]}

        db_dict = self.db2dbjsons[db_id]

        important_key_id_lst = []
        keys = db_dict['primary_keys'] + db_dict['foreign_keys']
        for col_id in keys:
            if isinstance(col_id, list):
                important_key_id_lst.extend(col_id)
            else:
                important_key_id_lst.append(col_id)


        db_path = f"{self.data_path}/{db_id}/{db_id}.sqlite"
        conn = sqlite3.connect(db_path)
        conn.text_factory = lambda b: b.decode(errors="ignore")  # avoid gbk/utf8 error, copied from sql-eval.exec_eval
        cursor = conn.cursor()

        table_names_original_lst = db_dict['table_names_original']
        for tb_idx, tb_name in enumerate(table_names_original_lst):
            # Iterate over the original column names in this list
            all_column_names_original_lst = db_dict['column_names_original']
            all_column_names_full_lst = db_dict['column_names']
            col2dec_lst = []

            pure_column_names_original_lst = []
            is_key_column_lst = []
            # column_names, column_types
            all_sqlite_column_names_lst, all_sqlite_column_types_lst = self._get_column_attributes(cursor, tb_name)
            col_coltype_dict = dict(zip(all_sqlite_column_names_lst,all_sqlite_column_types_lst))
            for col_idx, (root_tb_idx, orig_col_name) in enumerate(all_column_names_original_lst):
                if root_tb_idx != tb_idx:
                    continue
                pure_column_names_original_lst.append(orig_col_name)
                if col_idx in important_key_id_lst:
                    is_key_column_lst.append(True)
                else:
                    is_key_column_lst.append(False)
                full_col_name: str = all_column_names_full_lst[col_idx][1]
                full_col_name = full_col_name.replace('_', ' ')
                col_type = col_coltype_dict[orig_col_name]
                cur_desc_obj = [orig_col_name, full_col_name, col_type, '']
                col2dec_lst.append(cur_desc_obj)
            table2coldescription[tb_name] = col2dec_lst
            
            table_foreign_keys[tb_name] = []
            table_unique_column_values[tb_name] = []
            table2primary_keys[tb_name] = []

            # column_names, column_types
            all_sqlite_column_names_lst, all_sqlite_column_types_lst = self._get_column_attributes(cursor, tb_name)
            col_to_values_str_lst = self._get_unique_column_values_str(cursor, tb_name, all_sqlite_column_names_lst, all_sqlite_column_types_lst, pure_column_names_original_lst, is_key_column_lst)
            table_unique_column_values[tb_name] = col_to_values_str_lst
        
        # table_foreign_keys
        foreign_keys_lst = db_dict['foreign_keys']

        for from_col_idx, to_col_idx in foreign_keys_lst:
            from_col_name = all_column_names_original_lst[from_col_idx][1]
            from_tb_idx = all_column_names_original_lst[from_col_idx][0]
            from_tb_name = table_names_original_lst[from_tb_idx]

            to_col_name = all_column_names_original_lst[to_col_idx][1]
            to_tb_idx = all_column_names_original_lst[to_col_idx][0]
            to_tb_name = table_names_original_lst[to_tb_idx]

            table_foreign_keys[from_tb_name].append((from_col_name, to_tb_name, to_col_name))
        

        # table2primary_keys
        for pk_idx in db_dict['primary_keys']:
            # if pk_idx is int
            pk_idx_lst = []
            if isinstance(pk_idx, int):
                pk_idx_lst.append(pk_idx)
            elif isinstance(pk_idx, list):
                pk_idx_lst = pk_idx
            else:
                err_message = f"pk_idx: {pk_idx} is not int or list"
                print(err_message)
                raise Exception(err_message)
            for cur_pk_idx in pk_idx_lst:
                tb_idx = all_column_names_original_lst[cur_pk_idx][0]
                col_name = all_column_names_original_lst[cur_pk_idx][1]
                tb_name = table_names_original_lst[tb_idx]
                table2primary_keys[tb_name].append(col_name)
        
        cursor.close()
        time.sleep(3)

        # wrap result and return
        result = {
            "desc_dict": table2coldescription,
            "value_dict": table_unique_column_values,
            "pk_dict": table2primary_keys,
            "fk_dict": table_foreign_keys
        }
        return result

    def _load_all_db_info(self):
        print("\nLoading all database info...", file=sys.stdout, flush=True)
        db_ids = [item for item in os.listdir(self.data_path)]
        for i in trange(len(db_ids)):
            db_id = db_ids[i]
            db_info = self._load_single_db_info(db_id)
            self.db2infos[db_id] = db_info

    def _data_prematch(self):
        # Value matching based on LCS algorithm
        matched_dict_path = get_match_cache_path(self.dataset_path)
        dataset = load_json_file(self.dataset_path)
        cache_metadata = get_match_cache_metadata(
            self.dataset_path, self.tables_json_path, self.data_path, dataset
        )
        match_dict = load_match_cache(matched_dict_path, cache_metadata)
        if match_dict is not None:
            print(f"load json file from {matched_dict_path}")
            return match_dict
        else:
            # coarse-grained matching between the input text and all contents in database
            match_dict = {}
            spider = self.dataset_name == "spider"
            print("Get matched values from database: ")
            for data_idx, data in enumerate(tqdm(dataset)):
                db_id = data["db_id"]
                db_dict = self.db2dbjsons[db_id]
                db_path = f"{self.data_path}/{db_id}/{db_id}.sqlite"
                table_names_original_lst = db_dict['table_names_original']
                if self.total_content_dict.get(db_id) == None:
                    self.total_content_dict[db_id] = {}
                    with sqlite3.connect(db_path) as conn:
                        conn.text_factory = lambda b: b.decode(errors="ignore")  # avoid gbk/utf8 error, copied from sql-eval.exec_eval
                        cursor = conn.cursor()
                        for tb_idx, tb_name in enumerate(table_names_original_lst):
                            self.total_content_dict[db_id][tb_name] = {}
                            # Iterate over the original column names in this list
                            all_column_names_original_lst = db_dict['column_names_original']
                            all_sqlite_column_names_lst, all_sqlite_column_types_lst = self._get_column_attributes(cursor, tb_name)
                            col_coltype_dict = dict(zip(all_sqlite_column_names_lst,all_sqlite_column_types_lst))
                            for col_idx, (root_tb_idx, orig_col_name) in enumerate(all_column_names_original_lst):
                                if orig_col_name != '*':
                                    if root_tb_idx != tb_idx:
                                        continue
                                    col_type = col_coltype_dict[orig_col_name]
                                    if col_type != "TEXT" and not (
                                        spider and any(kind in col_type.upper() for kind in ("CHAR", "CLOB", "TEXT"))
                                    ):
                                        continue
                                    sql = f"SELECT `{orig_col_name}` FROM `{tb_name}` GROUP BY `{orig_col_name}` ORDER BY COUNT(*) DESC"
                                    if spider:
                                        sql += " LIMIT 2001"
                                    cursor.execute(sql)
                                    values = cursor.fetchall()
                                    values = [value[0] for value in values]
                                    if spider:
                                        if len(values) > 2000:
                                            continue
                                        values = [value for value in values if isinstance(value, str)]
                                    check = False
                                    for value in values:
                                        if value != None:
                                            if not value.isdecimal():
                                                check = True
                                    if not check:
                                        continue
                                    self.total_content_dict[db_id][tb_name][orig_col_name] = values
                inputs = (data.get('evidence') or "") + ". " + data['question']
                matched_list = []
                for tb_name, contents_dict in self.total_content_dict[db_id].items():
                    for col_name,contents in contents_dict.items():
                        if len(contents) > 2000:
                            continue
                        fm_contents = get_matched_entries(inputs, contents)
                        if fm_contents is None:
                            continue
                        for _match_str, (field_value, _s_match_str, match_score, s_match_score, _match_size,) in fm_contents:
                            if match_score < 0.9:
                                continue
                            if field_value.isdecimal() or len(field_value) == 1:
                                continue
                            matched_list.append(f"{tb_name}.`{col_name}` = \'" + field_value + "\'")
                matched_list = list(set(matched_list))
                if spider:
                    matched_list.sort()
                matched_list_top10 = sorted(matched_list, key=len, reverse=True)[:10]
                cache_key = get_match_cache_key(data, fallback_idx=data_idx)
                match_dict[cache_key] = matched_list_top10
            save_match_cache(matched_dict_path, cache_metadata, match_dict)
            return match_dict
    
    
    def _load_descripition(self, db_id, table_name):
        # If there is a description of each column, save it.
        try:
            db_path = f"{self.data_path}/{db_id}/database_description/{table_name}.csv"
            col_desc_dict = pd.read_csv(db_path)
            col_name_list = list(col_desc_dict['original_column_name'])
            for i in range(len(col_name_list)):
                col_name_list[i] = col_name_list[i].strip()
            col_desc = list(col_desc_dict['column_description'].fillna(''))
            col_desc_dict = dict(zip(col_name_list,col_desc))
            return col_desc_dict
        except:
            return {}
        
        
    def _build_bird_table_schema_sqlite_str(self, table_name, new_columns_desc, new_columns_val):
        schema_desc_str = ''
        schema_desc_str += f"CREATE TABLE {table_name}\n"
        extracted_column_infos = []
        for (col_name, full_col_name, col_type, col_extra_desc), (_, col_values_str) in zip(new_columns_desc, new_columns_val):
            # district_id INTEGER PRIMARY KEY, -- location of branch
            col_line_text = ''
            col_extra_desc = 'And ' + str(col_extra_desc) if col_extra_desc != '' and str(col_extra_desc) != 'nan' else ''
            col_extra_desc = col_extra_desc[:100]
            col_line_text = ''
            col_line_text += f"  {col_name},  --"
            if full_col_name != '':
                full_col_name = full_col_name.strip()
                col_line_text += f" {full_col_name},"
            if col_values_str != '':
                col_line_text += f" Value examples: {col_values_str}."
            if col_extra_desc != '':
                col_line_text += f" {col_extra_desc}"
            extracted_column_infos.append(col_line_text)
        schema_desc_str += '{\n' + '\n'.join(extracted_column_infos) + '\n}' + '\n'
        return schema_desc_str
    
    def _build_part_bird_table_schema_list_str(self, table_name, new_columns_desc, new_columns_val, db_id):
        # Schema Representation without description and value examples
        schema_desc_str = ''
        schema_desc_str += f"# {table_name}: "
        extracted_column_infos = []

        for (col_name, full_col_name, col_type, col_extra_desc), (_, col_values_str) in zip(new_columns_desc, new_columns_val):
            col_line_text = ''
            col_line_text += f"{col_name} ("
            col_line_text += f"{col_type}), "
            extracted_column_infos.append(col_line_text)
        schema_desc_str += '[' + ', '.join(extracted_column_infos).strip(',') + ']' + '\n'
        
        return schema_desc_str
    
    def _build_total_bird_table_schema_list_str(self, table_name, new_columns_desc, new_columns_val, db_id):
        # Complete Schema Representation
        descrip_dict = self._load_descripition(table_name=table_name,db_id=db_id)
        schema_desc_str = ''
        schema_desc_str += f"# Table: {table_name}\n"
        extracted_column_infos = []
        for (col_name, full_col_name, col_type, col_extra_desc), (_, col_values_str) in zip(new_columns_desc, new_columns_val):
            col_extra_desc = 'And ' + str(col_extra_desc) if col_extra_desc != '' and str(col_extra_desc) != 'nan' else ''
            col_extra_desc = col_extra_desc[:100]

            col_line_text = ''
            col_line_text += f'  ('
            col_line_text += f"{col_name} <{col_type}>, "
            if full_col_name != '':
                full_col_name = full_col_name.strip()
                if descrip_dict != {}:
                    desc_col = str(descrip_dict.get(col_name, '')).strip()
                    if len(desc_col) > len(full_col_name):
                        col_line_text += f" {desc_col}." 
                    else:
                        col_line_text += f" {full_col_name}."
                else:
                    col_line_text += f" {full_col_name}."
            if col_values_str != '':
                col_line_text += f" Value examples: {col_values_str}."
            if col_extra_desc != '':
                col_line_text += f" {col_extra_desc}"
            col_line_text += '),'
            extracted_column_infos.append(col_line_text)
        schema_desc_str += '[\n' + '\n'.join(extracted_column_infos).strip(',') + '\n]' + '\n'
        return schema_desc_str
        
    def _get_related_details(self, table_name, new_columns_desc, new_columns_val, extracted_schema, db_id):
        # Add the appropriate description and value examples to each column of data
        descrip_dict = self._load_descripition(table_name=table_name,db_id=db_id)
        related_details = ''
        llm_chosen_columns = extracted_schema.get(table_name,[])
        for i in range(len(llm_chosen_columns)):
            llm_chosen_columns[i] = llm_chosen_columns[i].strip('`')
        for (col_name, full_col_name, col_type, col_extra_desc), (_, col_values_str) in zip(new_columns_desc, new_columns_val):
            if col_name in llm_chosen_columns:
                col_details = ''
                col_details += f"{table_name}.`{col_name}`: "
                if full_col_name != '':
                    full_col_name = full_col_name.strip()
                    if descrip_dict != {}:
                        desc_col = str(descrip_dict.get(col_name, '')).strip()
                        if len(desc_col) > len(full_col_name):
                            col_details += f"The column \'{col_name}\' in Table <{table_name}> has column descriptions of \"{desc_col}\". "
                        else:
                            col_details += f"The column \'{col_name}\' in Table <{table_name}> has column descriptions of \"{full_col_name}\". "
                    else:
                        col_details += f"The column \'{col_name}\' in Table <{table_name}> has column descriptions of \"{full_col_name}\". "
                if col_values_str != '':
                    col_details += f" Value examples: {col_values_str}."
                if col_extra_desc != '':
                    col_details += f" {col_extra_desc}"
                col_details += "\n"
                related_details += col_details
        return related_details
    
    def _get_db_desc_str(self,
                         db_id: str,
                         extracted_schema: dict,
                         matched_content_dict: dict = None,
                         use_gold_schema: bool = False,
                         complete: bool = True) -> List[str]:
        """
        Add foreign keys, and value descriptions of focused columns.
        :param db_id: name of sqlite database
        :param extracted_schema: {table_name: "keep_all" or "drop_all" or ['col_a', 'col_b']}
        :return: Detailed columns info of db; foreign keys info of db
        """
        if self.db2infos.get(db_id, {}) == {}:  # lazy load
            self.db2infos[db_id] = self._load_single_db_info(db_id)
        db_info = self.db2infos[db_id]

        desc_info = db_info['desc_dict']  # table:str -> columns[(column_name, full_column_name, extra_column_desc): str]
        value_info = db_info['value_dict']  # table:str -> columns[(column_name, value_examples_str): str]
        pk_info = db_info['pk_dict']  # table:str -> primary keys[column_name: str]
        fk_info = db_info['fk_dict']  # table:str -> foreign keys[(column_name, to_table, to_column): str]

        tables_1, tables_2, tables_3 = desc_info.keys(), value_info.keys(), fk_info.keys()
        assert set(tables_1) == set(tables_2)
        assert set(tables_2) == set(tables_3)


        schema_desc_str = ''
        related_details_str = ''
        db_fk_infos = []
        db_pk_infos = []
        filtered_matched_content_dict = {}

        print(f"db_id: {db_id}")
        # For selector recall and compression rate calculation
        chosen_db_schem_dict = {} # {table_name: ['col_a', 'col_b'], ..}

        for (table_name, columns_desc), (_, columns_val), (_, fk_info), (_, pk_info) in \
                zip(desc_info.items(), value_info.items(), fk_info.items(), pk_info.items()):
            
            new_columns_desc = deepcopy(columns_desc)
            new_columns_val = deepcopy(columns_val)

            chosen_db_schem_dict[table_name] = [col_name for col_name, _, _, _ in new_columns_desc]

            if matched_content_dict != None:
                for col_name, _, _ in new_columns_desc:
                    correponding_column = table_name + '.' + col_name
                    if correponding_column.lower() in matched_content_dict.keys():
                        filtered_matched_content_dict[correponding_column] = matched_content_dict[correponding_column.lower()]
            else:
                filtered_matched_content_dict = None
            if complete:
                schema_desc_str += self._build_total_bird_table_schema_list_str(table_name, new_columns_desc, new_columns_val, db_id)
            else:
                schema_desc_str += self._build_part_bird_table_schema_list_str(table_name, new_columns_desc, new_columns_val, db_id)

            related_details_str += self._get_related_details(table_name, new_columns_desc, new_columns_val, extracted_schema, db_id)

            for col_name, to_table, to_col in fk_info:
                from_table = table_name
                if '`' not in str(col_name):
                    col_name = f"`{col_name}`"
                if '`' not in str(to_col):
                    to_col = f"`{to_col}`"
                fk_link_str = f"{from_table}.{col_name} = {to_table}.{to_col}"
                if fk_link_str not in db_fk_infos:
                    db_fk_infos.append(fk_link_str)

            if len(pk_info) > 0: 
                pk_str = f"{table_name}.`{pk_info[0]}`"
            else:
                pk_str = ""
            db_pk_infos.append(pk_str)

        fk_desc_str = '\n'.join(db_fk_infos)
        pk_desc_str = ' | '.join(db_pk_infos)
        schema_desc_str = schema_desc_str.strip()
        fk_desc_str = fk_desc_str.strip()
        pk_desc_str = pk_desc_str.strip()
        match_desc_str = get_matched_content_sequence(filtered_matched_content_dict)

        return schema_desc_str, fk_desc_str, pk_desc_str, chosen_db_schem_dict, match_desc_str, related_details_str

    def _get_summary(self):
        if self.dataset_mode == "dev":
            summary_file_path = "./data/bird/dev/devSummary/db_summary.json"
        else:
            summary_file_path = "./data/bird/test/testSummary/db_summary.json"

        if os.path.exists(summary_file_path):
            with open(summary_file_path, 'r', encoding='utf-8') as f:
                db_summary = json.load(f)
            print("Loaded db_summary from local file.")
            return db_summary

        dataset = load_json_file(self.dataset_path)
        db_ids = set([data["db_id"] for data in dataset])
        db_schema_dict = {}
        db_summary = {}

        for db_id in db_ids:
            db_schema, db_fk, db_pk, chosen_db_schem_dict, match_content, column_details = self._get_db_desc_str(
                db_id=db_id, extracted_schema={}, use_gold_schema=False, complete=True)
            db_schema_dict[db_id] = db_schema

        for key, value in db_schema_dict.items():
            prompt = summarizer_template.format(db_id=key, desc_str=value)
            try:
                summary_dict = LLM_API_FUC(prompt, expect_json=True, db_id=key, send_to="db_summary")
            except InvalidJSONObject as exc:
                raise InvalidJSONObject(f"Database summary failed for {key}: {exc}") from exc
            temp_str = ''
            for tb_name, tb_summary in summary_dict.items():
                temp_str += f"# {tb_name}: {tb_summary}\n"
            db_summary[key] = temp_str.strip()

        dir_name = os.path.dirname(summary_file_path)

        if not os.path.exists(dir_name):
            os.makedirs(dir_name)

        with open(summary_file_path, 'w', encoding='utf-8') as f:
            json.dump(db_summary, f, ensure_ascii=False, indent=4)

        print("Generated and saved db_summary.")
        return db_summary
            
    def _is_need_prune(self, db_id: str, db_schema: str):
        # We can judge whether to filter by the number of columns and the number of tables, or by the number of tokens obtained after the database schema in the prompt has been encoded
        """
        encoder = tiktoken.get_encoding("cl100k_base")
        tokens = encoder.encode(db_schema)
        return len(tokens) >= 25000
        """
        db_dict = self.db2dbjsons[db_id]
        avg_column_count = db_dict['avg_column_count']
        total_column_count = db_dict['total_column_count']
        return avg_column_count > 5 or total_column_count > 25

    def _prune(self,
               db_id: str,
               query: str,
               db_schema: str,
               db_pk: str,
               db_fk: str,
               evidence: str = None,
               matched_list: list = []) -> dict:

        if matched_list:
            matched_str = '; '.join(matched_list)
        else:
            matched_str = 'No matched values.'
        if self.dataset_name == "spider" and evidence is None:
            evidence = ""
        prompt = selector_template.format(db_id=db_id, query=query, evidence=evidence, desc_str=db_schema,
                                 fk_str=db_fk, pk_str=db_pk, matched_list=matched_str)
        word_info = extract_world_info(self._message)
        parsed = LLM_API_FUC(prompt, expect_json=True, **word_info)
        if self.enable_pcsl:
            return parsed
        return get_chosen_schema(parsed)

    @staticmethod
    def _merge_schema_columns(target: dict, additions: dict) -> None:
        for table, columns in additions.items():
            target.setdefault(table, [])
            for column in columns:
                if column not in target[table]:
                    target[table].append(column)

    def _apply_pcsl(self, *, db_id: str, evidence: str | None, selector_schema_raw: dict,
                    matched_list: list[str]) -> dict:
        if self.schema_registry is None:
            raise RuntimeError("PCSL is enabled but no SchemaRegistry was provided")
        graph = self.schema_registry.get(db_id)
        entity_schema, selected, invalid_columns = graph.normalize_entity_schema(selector_schema_raw)
        terminal_tables = []
        for columns in entity_schema.values():
            if columns:
                table = columns[0].split(".", 1)[0]
                if table not in terminal_tables:
                    terminal_tables.append(table)

        soft_schema = {table: list(columns) for table, columns in selected.items()}
        matched_schema = graph.matched_value_schema(matched_list)
        self._merge_schema_columns(soft_schema, matched_schema)
        self._merge_schema_columns(selected, matched_schema)

        # Evidence identifiers are hard anchors only when the catalog resolves
        # them to exactly one physical column.
        for reference in graph.unique_evidence_columns(evidence):
            table, column = reference.split(".", 1)
            self._merge_schema_columns(selected, {table: [column]})
            self._merge_schema_columns(soft_schema, {table: [column]})
            if table not in terminal_tables:
                terminal_tables.append(table)

        closure = graph.close_schema(
            selected, terminal_tables, soft_schema=soft_schema,
            invalid_selector_columns=invalid_columns, top_k=PCSL_TOP_K,
        )
        closure_dict = closure.to_dict()
        paths = graph.format_verified_paths(closure_dict) if closure_dict["bridge_tables"] else ""
        message_fields = {
            "selector_schema_raw": selector_schema_raw,
            "entity_schema": entity_schema,
            "schema_linking": closure_dict,
            "extracted_schema": get_chosen_schema(selector_schema_raw),
            "verified_join_path_str": paths,
        }
        return message_fields

    def talk(self, message: dict):
        """
        :param message: {"db_id": database_name,
                         "query": user_query,
                         "evidence": extra_info,
                         "extracted_schema": None if no preprocessed result found},
                         "matched_contents": the matched values from 
        :return: extracted database schema {"desc_str": extracted_db_schema, "fk_str": foreign_keys_of_db}
        """
        if message['send_to'] != self.name: return
        self._message = message
        idx, db_id, ext_sch, query, evidence = message.get('idx'), \
                                            message.get('db_id'), \
                                            message.get('extracted_schema', {}), \
                                            message.get('query'), \
                                            message.get('evidence'), \

        use_gold_schema = False
        if ext_sch:
            use_gold_schema = True

        cache_key = get_match_cache_key({
            "question_id": message.get("question_id", idx),
            "db_id": db_id,
            "question": query,
            "evidence": message.get("evidence", ""),
        })
        matched_list = self.match_dict.get(cache_key, [])
        message['matched_list'] = matched_list
        db_schema, db_fk, db_pk, chosen_db_schem_dict, match_content, column_details = self._get_db_desc_str(db_id=db_id, extracted_schema=ext_sch, use_gold_schema=use_gold_schema, complete=True)
        message['complete_desc_str'] = db_schema
        need_prune = self._is_need_prune(db_id, db_schema)
        if self.without_selector:
            need_prune = False
        if ext_sch == {} and need_prune:
            raw_extracted_schema_dict = self._prune(
                db_id=db_id, query=query, db_schema=db_schema, db_fk=db_fk, db_pk=db_pk,
                evidence=evidence, matched_list=matched_list,
            )
            if self.enable_pcsl:
                pcsl_fields = self._apply_pcsl(
                    db_id=db_id,
                    evidence=evidence,
                    selector_schema_raw=raw_extracted_schema_dict,
                    matched_list=matched_list,
                )
                message.update(pcsl_fields)
                raw_extracted_schema_dict = pcsl_fields["extracted_schema"]
            db_schema, db_fk, db_pk, chosen_db_schem_dict, match_content, column_details = self._get_db_desc_str(db_id=db_id, extracted_schema=raw_extracted_schema_dict, use_gold_schema=use_gold_schema, complete=False)
            bridge_paths = message.get("verified_join_path_str")
            if bridge_paths:
                column_details = (
                    (column_details or "").rstrip() + "\n\n### Foreign-key paths for the linked entities\n\n"
                    "Use the paths relevant to the question.\n\n" + bridge_paths
                ).lstrip("\n")
            
            message['extracted_schema'] = raw_extracted_schema_dict
            message['chosen_db_schem_dict'] = chosen_db_schem_dict
            message['desc_str'] = db_schema
            message['fk_str'] = db_fk
            message['pk_str'] = db_pk
            message['pruned'] = True
            message['match_content_str'] = match_content
            message['columns_details_str'] = column_details
            message['send_to'] = SAGE_DRIVEN_DECOMPOSER_NAME
        else:
            if self.enable_pcsl:
                skip_reason = (
                    "skipped_without_selector"
                    if self.without_selector
                    else "skipped_small_schema"
                )
                if ext_sch:
                    skip_reason = "skipped_supplied_schema"
                message['selector_schema_raw'] = {}
                message['entity_schema'] = {}
                message['schema_linking'] = {
                    "status": skip_reason,
                    "terminal_tables": [],
                    "path_closed_schema": {},
                    "paths": [],
                    "bridge_tables": [],
                    "invalid_selector_columns": [],
                    "connected": True,
                    "ambiguous": False,
                    "candidate_paths": {},
                    "fallback_reason": "",
                }
                message['verified_join_path_str'] = ""
            message['chosen_db_schem_dict'] = chosen_db_schem_dict
            message['desc_str'] = db_schema
            message['fk_str'] = db_fk
            message['pk_str'] = db_pk
            message['pruned'] = False
            message['match_content_str'] = match_content
            message['send_to'] = SAGE_DRIVEN_DECOMPOSER_NAME


class SAGE_Driven_Decomposer(BaseAgent):
    """
    Decompose the question and solve them using CoT
    """
    name = SAGE_DRIVEN_DECOMPOSER_NAME
    description = "Decompose the question and solve them using CoT"

    def __init__(self, dataset_name: str, *, enable_guard: bool = False):
        super().__init__()
        self.dataset_name = dataset_name
        self.enable_guard = enable_guard
        self._decomposer_template = (
            spider_decomposer_prompt_path().read_text(encoding="utf-8")
            if dataset_name == "spider" else decomposer_template
        )
        self._message = {}

    def talk(self, message: dict):
        """
        :param message: {"query": user_query,
                        "evidence": extra_info,
                        "desc_str": description of db schema,
                        "fk_str": foreign keys of database}
        :return: decompose question into sub ones and solve them in generated SQL
        """
        if message['send_to'] != self.name: return
        self._message = message
        context = {
            "query": message["query"],
            "desc_str": message.get("desc_str"),
            "fk_str": message.get("fk_str"),
            "pk_str": message.get("pk_str"),
            "detailed_str": message.get("columns_details_str"),
        }
        evidence = message.get("evidence")
        if self.dataset_name == "spider":
            evidence = evidence or ""
            context["detailed_str"] = context["detailed_str"] or ""
        matches = message.get("matched_list") or []
        prompt = self._decomposer_template.format(
            **context, evidence=evidence,
            matched_list="; ".join(matches) if matches else "No matched values.",
        )

        word_info = extract_world_info(self._message)

        reply = LLM_API_FUC(prompt, **word_info).strip()

        res = ''
        qa_pairs = reply

        try:
            res = parse_sql_from_string(reply)
        except Exception as e:
            res = f'error: {str(e)}'
            print(res)
            time.sleep(1)

        message['final_sql'] = res
        message['qa_pairs'] = qa_pairs
        message['fixed'] = False
        message['send_to'] = (
            JOIN_PATH_GUARD_NAME
            if self.enable_guard
            else SAGE_REFINER_NAME
        )
