# شيفتات الكافيه — Cafe Attendance & Shifts

Django 5.1 app: import fingerprint punches (CSV) → weekly schedule → engine computes lateness / early leave / overtime / absence → supervisor reviews exceptions only → monthly Excel for the accountant.

## Run
```
python -m venv venv && venv\Scripts\activate      # Windows
pip install -r requirements.txt
python manage.py migrate
python manage.py seed_demo        # optional demo data + users
python manage.py runserver
```
Open http://127.0.0.1:8000 — log in as `supervisor` or `accountant` (password `change-me-now`; change it with `python manage.py changepassword <user>`).

Production env vars: `DJANGO_SECRET_KEY`, `DJANGO_DEBUG=0`, `DJANGO_ALLOWED_HOSTS=host1,host2`.

## Roles
- `is_staff` = supervisor: schedule, import, review, export.
- `is_superuser` = accountant/admin: also lock/reopen month and edit policy.
- Nobody can approve their own overtime/corrections (link the Employee to a User).

## Rules (engine v1)
Grace 10 min late / early leave; OT only after 30 min past shift end, rounded to nearest 15 and **needs approval**; raw punches are immutable; month lock stores an immutable snapshot.

## Tests
`python manage.py test` (53 tests: engine, import, lock, export, views).

## Not in this slice
Branch agent / ADMS push, device dashboard, employee requests, mobile page, notifications.
