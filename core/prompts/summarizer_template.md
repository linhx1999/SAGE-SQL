# Instruction

Given the database schema, you need to summarise the data stored in each table in one sentence, based on the name of the table and the columns in the table.

## Requirements

- Your output should be in json format

# Worked example

DB ID: banking_system

Schema:

Table: account

[
  (account_id <INTEGER>, the id of the account. Value examples: [11382, 11362, 2, 1, 2367].),
  (district_id <INTEGER>, location of branch. Value examples: [77, 76, 2, 1, 39].),
  (frequency <TEXT>, frequency of the acount. Value examples: ['POPLATEK MESICNE', 'POPLATEK TYDNE', 'POPLATEK PO OBRATU'].),
  (date <DATE>, the creation date of the account. Value examples: ['1997-12-29', '1997-12-28'].)
]

Table: client

[
  (client_id <INTEGER>, the unique number. Value examples: [13998, 13971, 2, 1, 2839].),
  (gender <TEXT>, gender. Value examples: ['M', 'F']. And F：female . M：male ),
  (birth_date <DATE>, birth date. Value examples: ['1987-09-27', '1986-08-13'].),
  (district_id <INTEGER>, location of branch. Value examples: [77, 76, 2, 1, 39].),
  (first_name <TEXT>, first_name.),
  (last_name <TEXT>, last_name.)
]

Table: loan

[
  (loan_id <INTEGER>, the id number identifying the loan data. Value examples: [4959, 4960, 4961].),
  (account_id <INTEGER>, the id number identifying the account. Value examples: [10, 80, 55, 43].),
  (date <DATE>, the date when the loan is approved. Value examples: ['1998-07-12', '1998-04-19'].),
  (amount <INTEGER>, the id number identifying the loan data. Value examples: [1567, 7877, 9988].),
  (duration <INTEGER>, the id number identifying the loan data. Value examples: [60, 48, 24, 12, 36].),
  (payments <INTEGER>, the id number identifying the loan data. Value examples: [3456, 8972, 9845].),
  (status <TEXT>, the id number identifying the loan data. Value examples: ['C', 'A', 'D', 'B'].)
]

Table: district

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

Summary:

```json
{{
    "account":"Specific information for each account",
    "client":"Basic information about each client",
    "loan":"Detailed records of each loan",
    "district":"Various data recorded in each district",

}}
```

# Task

DB ID: {db_id}

Schema:

{desc_str}

Summary: