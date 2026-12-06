# DHIS2 bulk user creation

`main.py` reads `KHIS-NEW-ACCOUNTS.csv`, validates each row, checks whether the
username already exists, and creates missing users in DHIS2. It updates the
CSV `status` column after every attempted user so an interrupted import can be
resumed safely.

Install its dependency once:

```bash
python3 -m pip install -r requirements.txt
```

The KHIS server URL is configured in `KHIS` near the top of `main.py`.
Configure the administrator credentials with environment variables:

```bash
export KHIS_USERNAME="admin-username"
export KHIS_PASSWORD="admin-password"
```

Every imported user receives the shared `Facility Online` role
(`CBr4MINBMPL`). Shared roles are configured once in `USER_ROLE_UIDS` near the
top of `main.py`; they are not read from an environment variable or the CSV.

First validate the CSV with a dry run:

```bash
python3 main.py
```

Create the users after reviewing the dry-run output:

```bash
python3 main.py --execute
```

Use `--csv /path/to/accounts.csv` for another file. Completed rows are skipped
unless `--retry-completed` is supplied. `DHIS2_TIMEOUT` optionally changes the
HTTP timeout from its 30-second default.
