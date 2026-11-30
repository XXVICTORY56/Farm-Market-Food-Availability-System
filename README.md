# Local Farm and Market Food Availability System

COSC444 Database Systems – Fall 2026-2027 – Khalifa University (Section B3)
Python · MySQL · Flask · LangChain (Gemini). All data is fictional.

## Requirements

* Python 3.10+
* MySQL Server 8.0.16+
* A Gemini API key (https://aistudio.google.com → Get API key) – only needed for the assistant page

## Run

```bash
pip install -r requirements.txt
copy .env.example .env        # macOS/Linux: cp .env.example .env
#   edit .env: DB_PASSWORD = your MySQL root password, GEMINI_API_KEY = your key
python setup_db.py            # creates the farm_market database with sample data (drops an existing one)
python app.py                 # open http://127.0.0.1:5000 and choose a demo user (top right)
```

`sql/farm_market.sql` can also be run directly in MySQL Workbench instead of `setup_db.py`.

## Demo users

| User | Role |
|---|---|
| Khalid Farmer, Mariam Farmer | Farmer |
| Omar, Fatima, Saeed, Layla Buyer | Market buyer |
| Noura Admin | Administrator |

## Structure

```
app.py               Flask routes (GUI)
setup_db.py          runs sql/farm_market.sql through mysql.connector
sql/farm_market.sql  tables, constraints, triggers, views, sample data, images, read-only user
farm_market/
  db.py              connection, transactions, error messages
  services/          business logic with parameterized SQL
    matching.py      advanced feature 1: smart match
    analytics.py     advanced feature 2: analytics and reports
  assistant/         LangChain assistant (Gemini, read-only tools, SQL guard)
  templates/ static/ HTML pages and CSS
tests/               pytest tests
docs/Poster.pdf      poster
```

## Tests

```bash
python -m pytest -q          # rebuilds the database for each test; run python setup_db.py afterwards
```
