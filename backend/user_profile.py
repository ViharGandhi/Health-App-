"""The user's effective-dated profile (birth date, sex, time zone) in Postgres user_profile_versions.

A version applies from `effective_from` until the next one. A recorded version is immutable: a different update on
the same date needs a new effective date. Max HR is not stored here: Strain takes it from the request (X-User-Max-HR).
"""
from __future__ import annotations

from datetime import date
from typing import Optional
from zoneinfo import ZoneInfo


def age_on(birth_date, day) -> int:
    birth, day = date.fromisoformat(str(birth_date)), date.fromisoformat(str(day))
    return day.year - birth.year - ((day.month, day.day) < (birth.month, birth.day))


def profile(conn, user: int, day) -> Optional[dict]:
    """The version in force on `day`, with `age` on that day (from the birth date, else the stored age)."""
    row = conn.execute(
        'SELECT profile_version_id, effective_from, birth_date, age_years, sex, time_zone FROM user_profile_versions '
        'WHERE user_id = %s AND effective_from <= %s ORDER BY effective_from DESC LIMIT 1',
        (user, date.fromisoformat(str(day)))).fetchone()
    if row is None:
        return None
    version, effective, birth, age_years, sex, zone = row
    return {'profile_version_id': version, 'user_id': user, 'effective_from': effective.isoformat(),
            'birth_date': birth.isoformat() if birth else None, 'age_years': age_years, 'sex': sex, 'timezone': zone,
            'age': age_on(birth, day) if birth else age_years}


def save_profile(conn, user: int, effective, *, birth_date=None, age_years=None, sex='unknown',
                 timezone_name='UTC') -> int:
    """Records a version from `effective`; returns its id. ValueError for an invalid zone or birth date, or when a
    different version already exists for that date."""
    effective = date.fromisoformat(str(effective))
    try:
        ZoneInfo(timezone_name)
    except (ValueError, KeyError, OSError) as error:
        raise ValueError('Unknown time zone') from error
    if birth_date is not None:
        birth_date = date.fromisoformat(str(birth_date))
        if birth_date > effective or not 0 <= age_on(birth_date, effective) <= 120:
            raise ValueError('Birth date must precede the profile date and imply a valid age')
    values = (birth_date, age_years, sex, timezone_name)
    with conn.transaction():
        existing = conn.execute(
            'SELECT profile_version_id, birth_date, age_years, sex, time_zone FROM user_profile_versions '
            'WHERE user_id = %s AND effective_from = %s', (user, effective)).fetchone()
        if existing:
            if tuple(existing[1:]) != values:
                raise ValueError('A different profile version already exists for this date')
            return existing[0]
        version = conn.execute(
            'INSERT INTO user_profile_versions (user_id, effective_from, birth_date, age_years, sex, time_zone) '
            'VALUES (%s, %s, %s, %s, %s, %s) RETURNING profile_version_id', (user, effective, *values)).fetchone()[0]
        conn.execute('UPDATE users SET time_zone = %s WHERE user_id = %s', (timezone_name, user))
    return version


# --- Optional body profile (user_body_profile, 0007) ----------------------------------------------------------
# Sex and weight for the fitness level and Health Age's VO2 max domain. Deliberately not user_profile_versions.sex,
# which Strain reads for its sex coefficients: setting these never changes Strain.

def body(conn, user: int) -> dict:
    row = conn.execute('SELECT sex, weight_kg FROM user_body_profile WHERE user_id = %s', (user,)).fetchone()
    return {'sex': row[0] if row else None, 'weight_kg': float(row[1]) if row and row[1] is not None else None}


def save_body(conn, user: int, sex: Optional[str], weight_kg: Optional[float]) -> dict:
    """Replaces both values (None clears one). ValueError outside female/male or 25-400 kg."""
    if sex not in (None, 'female', 'male'):
        raise ValueError('Sex must be female or male')
    if weight_kg is not None and not 25 <= weight_kg <= 400:
        raise ValueError('Weight must be between 25 and 400 kg')
    conn.execute('INSERT INTO user_body_profile (user_id, sex, weight_kg) VALUES (%s, %s, %s) ON CONFLICT (user_id) '
                 'DO UPDATE SET sex = excluded.sex, weight_kg = excluded.weight_kg, updated_at = now()',
                 (user, sex, weight_kg))
    return body(conn, user)
