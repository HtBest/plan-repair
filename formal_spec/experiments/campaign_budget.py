"""Durable request reservations shared by every batch in one campaign.

SQLite serializes concurrent reservations. A crashed request retains its entire
reservation until usage is known; a new process never resets earlier spending.
Amounts round upwards to microdollars so rounding cannot increase the budget.
An "unlimited" campaign (stored as -1) never refuses a reservation but still
records every request; switching an existing ledger to unlimited is logged.
"""
from __future__ import annotations

from contextlib import contextmanager
from decimal import Decimal, ROUND_CEILING
import math
from pathlib import Path
import sqlite3
import uuid


def microdollars(amount):
    if not isinstance(amount,(int,float)) or not math.isfinite(amount) or amount<0:
        raise ValueError('Budget amounts must be finite and nonnegative')
    return int((Decimal(str(amount))*1_000_000).to_integral_value(rounding=ROUND_CEILING))


UNLIMITED=-1


class CampaignBudget:
    def __init__(self,path: Path,budget,provider: str):
        self.path=Path(path).resolve()
        self.path.parent.mkdir(parents=True,exist_ok=True)
        limit=UNLIMITED if budget=='unlimited' else microdollars(budget)
        if not limit or not provider:raise ValueError('Campaign needs a positive or "unlimited" budget and explicit provider')
        with self.transaction() as db:
            db.execute('CREATE TABLE IF NOT EXISTS campaign (id INTEGER PRIMARY KEY CHECK(id=1), budget INTEGER NOT NULL, provider TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS requests (id TEXT PRIMARY KEY, run_path TEXT NOT NULL, reserved INTEGER NOT NULL, accounted INTEGER NOT NULL, state TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS budget_changes (changed_at TEXT NOT NULL, old_budget INTEGER NOT NULL, new_budget INTEGER NOT NULL)')
            row=db.execute('SELECT budget,provider FROM campaign WHERE id=1').fetchone()
            if row is None:db.execute('INSERT INTO campaign VALUES (1,?,?)',(limit,provider))
            elif row[1]==provider and limit==UNLIMITED and row[0]!=UNLIMITED:
                db.execute('UPDATE campaign SET budget=? WHERE id=1',(UNLIMITED,))
                db.execute("INSERT INTO budget_changes VALUES (datetime('now'),?,?)",(row[0],UNLIMITED))
            elif row!=(limit,provider):raise ValueError('Campaign budget/provider differs from the existing durable ledger')

    @contextmanager
    def transaction(self):
        db=sqlite3.connect(self.path,timeout=30,isolation_level=None)
        try:
            db.execute('BEGIN IMMEDIATE')
            yield db
            db.execute('COMMIT')
        except BaseException:
            if db.in_transaction:db.execute('ROLLBACK')
            raise
        finally:db.close()

    def reserve(self,cost: float,run_path: Path):
        amount=microdollars(cost);request_id=uuid.uuid4().hex
        with self.transaction() as db:
            limit=db.execute('SELECT budget FROM campaign WHERE id=1').fetchone()[0]
            spent=db.execute('SELECT COALESCE(SUM(accounted),0) FROM requests').fetchone()[0]
            if limit!=UNLIMITED and spent+amount>limit:raise ValueError('Shared campaign monetary budget exhausted before next API call')
            db.execute('INSERT INTO requests VALUES (?,?,?,?,?)',(request_id,str(run_path.resolve()),amount,amount,'PENDING'))
        return request_id

    def reconcile(self,request_id: str,cost: float | None):
        with self.transaction() as db:
            row=db.execute('SELECT reserved,state FROM requests WHERE id=?',(request_id,)).fetchone()
            if row is None or row[1]!='PENDING':raise ValueError('Unknown or already reconciled campaign reservation')
            amount=row[0] if cost is None else microdollars(cost)
            db.execute('UPDATE requests SET accounted=?,state=? WHERE id=?',(amount,'RESERVED_UNKNOWN' if cost is None else 'USAGE_PRICED',request_id))

    def summary(self):
        with self.transaction() as db:
            limit,provider=db.execute('SELECT budget,provider FROM campaign WHERE id=1').fetchone()
            spent,count=db.execute('SELECT COALESCE(SUM(accounted),0),COUNT(*) FROM requests').fetchone()
            pending=db.execute("SELECT COUNT(*) FROM requests WHERE state='PENDING'").fetchone()[0]
        unlimited=limit==UNLIMITED
        return {'ledger':str(self.path),'provider':provider,'budget_usd':'unlimited' if unlimited else limit/1_000_000,
                'accounted_cost_usd':spent/1_000_000,'remaining_budget_usd':None if unlimited else max(0,limit-spent)/1_000_000,
                'requests':count,'pending_requests':pending}
