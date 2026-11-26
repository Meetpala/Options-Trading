import sqlite3, json

conn = sqlite3.connect("apex3_journal.db")
conn.row_factory = sqlite3.Row
c = conn.cursor()

# Tables
c.execute("SELECT name FROM sqlite_master WHERE type='table'")
tables = [r[0] for r in c.fetchall()]
print("TABLES:", tables)

for t in tables:
    c.execute(f"SELECT COUNT(*) FROM [{t}]")
    n = c.fetchone()[0]
    print(f"  {t}: {n} rows")

# Try events/trades tables
for t in tables:
    if any(x in t.lower() for x in ["event", "trade", "order", "fill", "journal"]):
        print(f"\n--- {t} (last 20) ---")
        c.execute(f"SELECT * FROM [{t}] ORDER BY rowid DESC LIMIT 20")
        rows = c.fetchall()
        if rows:
            print("Columns:", list(rows[0].keys()))
            for r in rows:
                print(dict(r))

conn.close()
