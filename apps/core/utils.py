import secrets
import string
from datetime import date, timedelta


def generate_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def generate_password(length: int = 12) -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def daterange(start: date, end: date):
    """Inclusive range of dates."""
    for n in range((end - start).days + 1):
        yield start + timedelta(days=n)


def month_bounds(year: int, month: int):
    start = date(year, month, 1)
    end = (date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)) - timedelta(days=1)
    return start, end
