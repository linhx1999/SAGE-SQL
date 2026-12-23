Given a **Database schema** description, a knowledge **Evidence** and the **Question**, you need to use valid SQLite and understand the database and knowledge, and then decompose the question into subquestions for text-to-SQL generation.
When decomposing the question into subquestions, we should always consider Instructions:

## Instructions

1. Extract the mentioned entities from the user question. Make sure all of the entities are extracted.
2. Your output should include entity extraction, entity based intent analysis and entity based sub-question decomposition.
3. Generate corresponding SQL based on decomposed sub questions.
4. The final sub question should be **Question**.

When generating SQL, we should always consider constraints:

## Constraints

- In `SELECT <column>`, just select needed columns in the **Question** without any unnecessary column or value
- In `FROM <table>` or `JOIN <table>`, do not include unnecessary table
- If use max or min func, `JOIN <table>` FIRST, THEN use `SELECT MAX(<column>)` or `SELECT MIN(<column>)`
- If [Value examples] of <column> has 'None' or None, use `JOIN <table>` or `WHERE <column> is NOT NULL` is better
- If use `ORDER BY <column> ASC|DESC`, add `GROUP BY <column>` before to select distinct values
- If include more than one table, use `JOIN <table>`
- If use `JOIN <table>`, the connected columns should be in the **Foreign keys**
- If evidence gives a formula for calculating a value, try to use that formula
- If use `ORDER BY <column> ASC LIMIT <n>`, please use `ORDER BY <column> ASC NULLS LAST LIMIT <n>` to make sure the null values will not be selected

---

## Database schema

```text
# country: [origin (INTEGER), country(TEXT)]
# price: [ID (INTEGER), price (REAL)]
# data: [ID (INTEGER), mpg (REAL), cylinders (INTEGER), displacement (TEXT), horsepower (REAL), weight (REAL), acceleration (REAL), model (TEXT), car_name (TEXT)]
# production: [ID (INTEGER), model_year (INTEGER), country (INTEGER)]
```

## Primary keys

country.`origin` | price.`ID` | data.`ID` | production.`ID`

## Foreign keys

data.`ID` = price.`ID`
production.`ID` = price.`ID`
production.`ID` = data.`ID`
production.`country` = country.`origin`

## Detailed descriptions of tables and columns

country.`origin`: The column 'origin' in Table <country> has column descriptions of "the unique identifier for the origin country". Value examples: [1, 2, 3].
country.`country`: The column 'country' in Table <country> has column descriptions of "the origin country of the car". Value examples: ['USA', 'Japan', 'Europe'].
data.`horsepower`:  The column 'horsepower' in Table <data> has column descriptions of "horse power associated with the car".
data.`acceleration`:  The column 'acceleration' in Table <data> has column descriptions of "acceleration of the car in miles per squared hour".
production.`country`: The column 'country' in Table <production> has column descriptions of "country id to which the car belongs".  Value examples: [1, 2, 3].

## Evidence

the fastest refers to max(horsepower); name of the car refers to car_name

## Question

What is the price of the fastest car made by Japan?

## Matched values

Since some of the specific values in Question and evidence match the data in the database, here are some matches retrieved from the database that may help you to generate SQL (Matched values may contain useless information and you should ignore matches that are not relevant to the question):
country.`country` = 'Japan'

Decompose the question into sub questions, considering **Constraints**, and generate the SQL after thinking step by step:
Analysis:
The entities extracted: price; car; Japan;
Entity based intent analysis: The intent of the question is to find out the price of the fastest car manufactured in Japan. The question requires understanding the term "fastest" (which refers to the car with the maximum horsepower) and filtering the result based on the manufacturer country, Japan.
Entity based sub-question decomposition:
Sub question 1: What is the price of the fastest car? (This extracts the price of the fastest car without considering the manufacturing location.)
Sub question 2: What is the fastest car made by Japan? (This identifies the fastest car (by maximum horsepower) manufactured in Japan.)
Sub question 3: What is the price of the fastest car made by Japan? (The final question.)

Sub question 1: What is the price of the fastest car?
SQL
```sql
SELECT T1.`price`
  FROM price AS T1
  INNER JOIN data AS T2
  ON T2.`ID` = T1.`ID`
  ORDER BY T2.`horsepower`
  DESC LIMIT 1
```


Sub question 2: What is the fastest car made by Japan?
SQL
```sql
SELECT T1.`car_name`
  FROM data AS T1
  INNER JOIN production AS T2
  ON T1.`ID` = T2.`ID`
  INNER JOIN country AS T3
  ON T3.`origin` = T2.`country`
  WHERE T3.`country` = 'Japan'
  ORDER BY T1.`horsepower` DESC LIMIT 1
```

Sub question 3: What is the price of the fastest car made by Japan?
SQL
```sql
SELECT T1.`price`
  FROM price AS T1
  INNER JOIN data AS T2
  on T2.`ID` = T1.`ID`
  INNER JOIN production AS T3
  ON T3.`ID` = T2.`ID`
  INNER JOIN country AS T4
  ON T4.`origin` = T3.`country`
  WHERE T4.`country` = 'Japan'
  ORDER BY T2.`horsepower` DESC LIMIT 1
```
Question Solved.

---

## Database schema

```text
# institution_details: [unitid (INTEGER), chronname (TEXT), city (TEXT), state (TEXT), site (TEXT), student_count(TEXT)]
# institution_grads: [unitid (INTEGER), gender (TEXT), race (TEXT), cohhort (TEXT)]
```

## Primary keys

institution_details.`unitid` | institution_grads.`unitid`

## Foreign keys

institution_grads.`unitid` = institution_details.`unitid`

## Detailed descriptions of tables and columns

institution_details.`unitid`: The column 'unitid' in Table <institution_details> has column descriptions of "Education Unit ID number".
institution_details.`chronname`: The column 'chronname' in Table <institution_details> has column descriptions of "Institution name".
institution_details.`student_count`: The column 'student_count' in Table <institution_details> has column descriptions of "Total number of undergraduates in 2010".

## Evidence

number of students greater than the 90% of average = MULTIPLY(AVG(student_count), 90%) < student_count

## Question

List the race of institutions in Alabama with number of students greater than the 90% of average number of students of all institutions?

## Matched values

Since some of the specific values in Question and evidence match the data in the database, here are some matches retrieved from the database that may help you to generate SQL (Matched values may contain useless information and you should ignore matches that are not relevant to the question):
No matched values.

Decompose the question into sub questions, considering **Constraints**, and generate the SQL after thinking step by step:
Analysis:
The entities extracted: race; institutions in Alabama; number of students;
Entity based intent analysis: The question intends to retrieve the race of institutions in Alabama where the number of students is greater than 90% of the average number of students across all institutions.
Entity based sub-question decomposition:
Sub question 1: List the race of institution in Alabama. (This determines the race of institution in Alabama.)
Sub question 2: List the race of institutions in Alabama with number of students greater than the 90% of average number of students of all institutions? (The final question.)

Sub question 1: List the race of institution in Alabama.
SQL
```sql
SELECT DISTINCT T1.`race`
  FROM institution_grads AS T1
  INNER JOIN institution_details AS T2
  ON T1.`unitid` = T2.`unitid`
  WHERE T2.`state` = 'Alabama'
```

Sub question 2: List the race of institutions in Alabama with number of students greater than the 90% of average number of students of all institutions?
SQL
```sql
SELECT DISTINCT T1.`race`
  FROM institution_grads AS T1
  INNER JOIN institution_details AS T2
  ON T1.`unitid` = T2.`unitid`
  WHERE T2.`student_count` > (
    SELECT AVG(`student_count`) * 0.9 FROM institution_details
  )
  AND T2.`state` = 'Alabama'
```
Question Solved.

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

Decompose the question into sub questions, considering **Constraints**, and generate the SQL after thinking step by step:
