Given the Database schema, Evidence and Question, write a SQLite query that answers the complete Question. Identify the requested output grain and filters before writing the final SQL. Return only the final query in a single fenced sql block.

## Constraints

- In `SELECT <column>`, just select needed columns in the **Question** without any unnecessary column or value
- In `FROM <table>` or `JOIN <table>`, do not include unnecessary table
- Identify what one output row represents. Use only the tables needed for that answer. When joining grouped results, join on the key of the group. MAX and MIN need no extra table by themselves.
- Match the filters to the question. Preserve explicit literal values and comparison operators. Use a NULL filter only if the requested answer needs it.
- ORDER BY sorts existing rows. Use GROUP BY only for a requested grouping or aggregate at that grain. Use DISTINCT only for a requested unique result or to preserve the requested entity grain.
- If include more than one table, use `JOIN <table>`
- If use `JOIN <table>`, the connected columns should be in the **Foreign keys**
- If evidence gives a formula for calculating a value, try to use that formula
- For ranking or extrema, match the requested direction, number of answers and tie behavior. Add LIMIT only when the question calls for it.

---

## Database schema

```text
# head: [head_ID (INT), name (TEXT), born_state (TEXT), age (REAL)]
# department: [Department_ID (INT), Name (TEXT), Creation (TEXT), Ranking (INT), Budget_in_Billions (REAL), Num_Employees (REAL)]
# management: [department_ID (INT), head_ID (INT), temporary_acting (TEXT)]
```

## Primary keys

head.head_ID | department.Department_ID | management.(department_ID, head_ID)

## Foreign keys

management.head_ID = head.head_ID
management.department_ID = department.Department_ID

## Detailed descriptions of tables and columns

## Evidence

## Question

List the name, born state and age of the heads of departments ordered by age.

## Matched values

No matched values.

Write the final SQLite query in a single fenced sql block.

```sql
SELECT name, born_state, age
FROM head
ORDER BY age
```

---

## Database schema

```text
# city: [City_ID (INT), City (TEXT), Hanzi (TEXT), Hanyu_Pinyin (TEXT), Regional_Population (INT), GDP (REAL)]
# hosting_city: [Year (INT), Match_ID (INT), Host_City (TEXT)]
# match: [Match_ID (INT), Date (TEXT), Venue (TEXT), Score (TEXT), Result (TEXT), Competition (TEXT)]
```

## Primary keys

city.City_ID | hosting_city.Year | match.Match_ID

## Foreign keys

hosting_city.Match_ID = match.Match_ID
hosting_city.Host_City = city.City_ID

## Detailed descriptions of tables and columns

## Evidence

## Question

Which city has hosted the most events?

## Matched values

No matched values.

Write the final SQLite query in a single fenced sql block.

```sql
SELECT T1.city
FROM city AS T1
JOIN hosting_city AS T2 ON T1.city_id = T2.host_city
GROUP BY T2.host_city
ORDER BY COUNT(*) DESC LIMIT 1
```

---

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

## Evidence

{evidence}

## Question

{query}

## Matched values

Since some of the specific values in Question and evidence match the data in the database, here are some matches retrieved from the database that may help you to generate SQL (Matched values may contain useless information and you should ignore matches that are not relevant to the question):
{matched_list}

Write the final SQLite query in a single fenced sql block.
