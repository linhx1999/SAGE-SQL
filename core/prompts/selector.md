As an experienced and professional database administrator, your task is to analyze a user question and a database schema to provide relevant information. The database schema consists of table descriptions, each containing multiple column descriptions. Your goal is to extract the entities from question and identify the relevant tables and columns based on these entities and the evidence provided.

## Instruction

1. Extract the mentioned entities from the user question. Make sure all of the entities are extracted.
2. For each entity, keep at least 3 related columns.
3. Your output should include entity extraction, analysis and related database schema.
4. The related database schema should be in JSON format.
5. Each column's information in provided **Schema** is in this format: (column, description. Value examples<optional>)

## Requirements

1. Sort the related columns in each list corresponding to each entity in descending order of relevance.
2. The chosen columns should be in this format: <table.column>.
3. Make sure each chosen list is not empty. The value [] will be punished.
4.**Matched values** may contain redundant or useless information in addition to the correct matching values, so you need to select the useful information in conjunction with the specific column names and descriptions.
5. An entity may not have a corresponding evidence, which requires you to find the relevant columns yourself through your understanding of the database schema.

Here is a typical example:

---

## Database ID

banking_system

## Database schema

```text
# Table: account
[
  (account_id <INTEGER>, the id of the account. Value examples: [11382, 11362, 2, 1, 2367].),
  (district_id <INTEGER>, location of branch. Value examples: [77, 76, 2, 1, 39].),
  (frequency <TEXT>, frequency of the acount. Value examples: ['POPLATEK MESICNE', 'POPLATEK TYDNE', 'POPLATEK PO OBRATU'].),
  (date <DATE>, the creation date of the account. Value examples: ['1997-12-29', '1997-12-28'].)
]
# Table: client
[
  (client_id <INTEGER>, the unique number. Value examples: [13998, 13971, 2, 1, 2839].),
  (gender <TEXT>, gender. Value examples: ['M', 'F']. And F：female . M：male ),
  (birth_date <DATE>, birth date. Value examples: ['1987-09-27', '1986-08-13'].),
  (district_id <INTEGER>, location of branch. Value examples: [77, 76, 2, 1, 39].),
  (first_name <TEXT>, first_name.),
  (last_name <TEXT>, last_name.)
]
# Table: loan
[
  (loan_id <INTEGER>, the id number identifying the loan data. Value examples: [4959, 4960, 4961].),
  (account_id <INTEGER>, the id number identifying the account. Value examples: [10, 80, 55, 43].),
  (date <DATE>, the date when the loan is approved. Value examples: ['1998-07-12', '1998-04-19'].),
  (amount <INTEGER>, the id number identifying the loan data. Value examples: [1567, 7877, 9988].),
  (duration <INTEGER>, the id number identifying the loan data. Value examples: [60, 48, 24, 12, 36].),
  (payments <INTEGER>, the id number identifying the loan data. Value examples: [3456, 8972, 9845].),
  (status <TEXT>, the id number identifying the loan data. Value examples: ['C', 'A', 'D', 'B'].)
]
# Table: district
[
  (district_id <INTEGER>, location of branch. Value examples: [77, 76].),
  (A2 <REAL>, area in square kilometers. Value examples: [50.5, 48.9].),
  (A4 <INTEGER>, number of inhabitants. Value examples: [95907, 95616].),
  (A5 <INTEGER>, number of households. Value examples: [35678, 34892].),
  (A6 <REAL>, literacy rate. Value examples: [95.6, 92.3, 89.7].),
  (A7 <INTEGER>, number of entrepreneurs. Value examples: [1234, 1456].),
  (A8 <INTEGERt>, number of cities. Value examples: [5, 4].),
  (A9 <INTEGER>, number of schools. Value examples: [15, 12, 10].),
  (A10 <INTEGER>, number of hospitals. Value examples: [8, 6, 4].),
  (A11 <REAL>, average salary. Value examples: [12541.5, 11277].),
  (A12 <REAL>, poverty rate. Value examples: [12.4, 9.8].),
  (A13 <REAL>, unemployment rate. Value examples: [8.2, 7.9].),
  (A15 <INTEGER>, number of crimes. Value examples: [256, 189].)
]
```

## Primary keys

account.`account_id` | client.`client_id` | loan.`loan_id` | district.`district_id`

## Foreign keys

client.`district_id` = district.`district_id`

## Question

What is the gender of the youngest client who opened account in the lowest average salary branch and when did this client open the account? Please list their full name.

## Evidence

Later birthdate refers to younger age; A11 refers to average salary; Full name refers to first_name, last_name

## Matched values

Since some of the specific values in Question and evidence match the data in the database, here are some matches retrieved from the database that may help you in selecting columns (You need to ignore matches that are not relevant to the question):
No matched values.

## Answer

The entities extracted from the **Question** are:
1. gender;
2. youngest client;
3. account;
4. lowest average salary branch;
5. when did this client open the account;
6. full name

Extract the related evidence in **Evidence** for entities if **Evidence** is not None:
1. gender --no related evidence **the columns about gender are related**
2. youngest client  --Later birthdate refers to younger age; **the columns about birth date of client and the id of client are related**
3. account --no related evidence **the columns about account or account ids are related**
4. lowest average salary branch  --A11 refers to average salary **the columns about average salary and branch are related**
5. when did this client open the account --no related evidence **the columns about time or date of the account are related**
6. full name  --Full name refers to first_name, last_name **the columns about first_name, last_name of the client are related**

Therefore, we can select the related database schema based on these entities with **Evidence**:
```json
{{
  "gender": ["client.gender","client.client_id","loan.status"],
  "youngest client": ["client.birth_date","client.client_id","account.date","loan.date"],
  "account": ["account.account_id","loan.account_id","account.date"],
  "lowest average salary branch": ["district.A11","district.district_id","district.A13"],
  "when did this client open the account": ["account.date","loan.date","client.birth_date"],
  "full name": ["client.first_name","client.last_name","client.client_id"]
}}
```
Question Solved.

---

Here is a new example, please start answering:

## Database ID

{db_id}

## Database schema

```text
{desc_str}
```

## Primary keys

{pk_str}

## Foreign keys

{fk_str}

## Question

{query}

## Evidence

{evidence}

## Matched values

Since some of the specific values in Question and evidence match the data in the database, here are some matches retrieved from the database that may help you in selecting columns (You need to ignore matches that are not relevant to the question):
{matched_list}

## Answer
