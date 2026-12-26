"""CSV serialization for the team expense report."""

import csv
from io import StringIO
from unicodedata import category

from teamledger.expenses import Expense


def spreadsheet_text(value: str) -> str:
    # Also detect formula prefixes after leading spaces and invisible control
    # characters. Only the exported representation changes, not stored text.
    leading = 0
    for char in value:
        if not (char.isspace() or category(char) in {"Cc", "Cf"}):
            break
        leading += 1
    if value.startswith(("\t", "\r", "\n")) or value[leading:].startswith(
        ("=", "+", "-", "@", "＝", "＋", "－", "＠")
    ):
        return "'" + value
    return value


def expenses_csv(expenses: list[Expense], currency: str) -> str:
    output = StringIO(newline="")
    writer = csv.writer(output, quoting=csv.QUOTE_ALL)
    writer.writerow([
        "expense_id", "expense_date", "description", "status", "amount_minor",
        "currency", "submitted_by",
    ])
    for expense in expenses:
        writer.writerow([
            expense.id, expense.expense_date.isoformat(), spreadsheet_text(expense.description),
            expense.status, expense.amount_minor, currency, expense.submitted_by,
        ])
    return output.getvalue()
