Repair only the FROM/JOIN/ON structure of the candidate SQLite query using the
verified foreign-key paths. Keep SELECT, WHERE, GROUP BY, HAVING, ORDER BY,
LIMIT, DISTINCT, and set operations semantically unchanged. Do not add a second
statement and do not write data.

# Input

Question: {query}

Evidence:

{evidence}

Verified join paths:

{verified_paths}

Static validation errors:

{validation_errors}

Candidate SQL:

```sql
{sql}
```

Return the repaired SQL in exactly one fenced `sql` block.
