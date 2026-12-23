## Instruction

When executing SQL below, some errors occurred, please fix up SQL based on query and database info.
Solve the task step by step if you need to. Using SQL format in the code block, and indicate script type in the code block.
When you find an answer, verify the answer carefully. Include verifiable evidence in your response if possible.

## Possible error

When using nested SQL, using the MIN or MAX function in the sub-SQL may result in null data in the end. Because when multiple tables are joined, they are connected by foreign keys and contain only some data in common, the maximum or minimum value of a column in a table may not be in the joined table.

## Constraints

- The SQL should start with 'SELECT'
- In `SELECT <column>`, just select needed columns in the **Question** without any unnecessary column or value
- In `FROM <table>` or `JOIN <table>`, do not include unnecessary table
- If use `JOIN <table>`, the connected columns should be in the Foreign keys of **Database schema**
- If use `ORDER BY <column> ASC LIMIT <n>`, please use `ORDER BY <column> ASC NULLS LAST LIMIT <n>` to make sure the null values will not be selected
- There are columns with similar names but different meanings, you can find the most accurate columns in the right table based on the **Summary of each table**

## Response format

Your response should be in this format:
Analysis:
**[Your analysis]**
Correct SQL:
```sql
[the fixed SQL]
```

## Attention

Only SQL statements are allowed in [the fixed SQL], do not add any comments.

## Typical examples

For the error called "no data selected", here are some typical example.
1. Wrong SQL:
```
SELECT T1.`date` FROM recordtime AS T1 INNER JOIN information AS T2 ON T1.`id` = T2.`id` WHERE T2.`viewers` = ( SELECT MAX(`viewers`) FROM information)
```
Analysis: **Using the MAX function in a nested SQL statement will result in a mismatch because the maximum or minimum value of the column may not be in the joined table, so use `ORDER BY`!**
Correct SQL:
```sql
SELECT T1.`date`
  FROM recordtime AS T1
  INNER JOIN information AS T2
  ON T1.`id` = T2.`id`
  ORDER BY T2.`viewers` DESC
  LIMIT 1
```
2. Wrong SQL:
```
SELECT T1.`idea` FROM work AS T1 INNER JOIN student AS T2 ON T1.`ID` = T2.`ID` WHERE T2.`final_score` = ( SELECT MIN(`final_score`) FROM student)
```
Analysis: **Using the MIN function in a nested SQL statement will result in a mismatch because the maximum or minimum value of the column may not be in the joined table, so use `ORDER BY`!**
Correct SQL:
```sql
SELECT T1.`idea`
  FROM work AS T1
  INNER JOIN student AS T2
  ON T1.`ID` = T2.`ID`
  ORDER BY T2.`final_score` ASC
  LIMIT 1
```

Here is a new case for you.

## Evidence

{evidence}

## Question

-- {query}

## Database schema

```text
{desc_str}
```

## Primary keys

{pk_str}

## Foreign keys

{fk_str}

## Detailed descriptions of tables and columns

{detailed_str}

## Matched values

{matched_content}

## Previous SQL

```sql
{sql}
```

## SQLite error

{sqlite_error}

## Exception class

{exception_class}

Now please fixup old SQL and generate new SQL again.

## Correct SQL
