-- Keep stored dates representable by Python's datetime.date, including
-- writes through the Data API rather than the HTML application.
alter table public.expenses
    add constraint expenses_supported_date
    check (expense_date between date '0001-01-01' and date '9999-12-31');
