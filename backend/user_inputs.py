"""What the user tells us: session effort ratings and morning check-ins.

Effort load is session RPE: effort (1-10, rated after any workout, grouped like
Apple Watch as Easy/Moderate/Hard/All Out) x minutes, in arbitrary units (Foster
2001; Lea et al. 2022 for resistance training). It is shown on its own and never
converted into the heart-rate 0-21 Strain.

Morning check-ins (1-5) are a single-item wellness rating (Saw et al. 2015). They
are stored so Recovery can later be compared with how the user felt.

Both live in Postgres (effort_ratings, morning_checkins); every function takes a psycopg connection.
"""

from datetime import date


def save_effort(conn, user: int, activity_id: str, day: date, rpe: int, minutes: float) -> dict:
    conn.execute('INSERT INTO effort_ratings (user_id, activity_id, activity_date, rpe, minutes) VALUES (%s, %s, %s, %s, %s) '
                 'ON CONFLICT (user_id, activity_id) DO UPDATE SET activity_date = excluded.activity_date, '
                 'rpe = excluded.rpe, minutes = excluded.minutes, updated_at = now()',
                 (user, activity_id, day, rpe, minutes))
    return effort_row(activity_id, day.isoformat(), rpe, minutes)


def delete_effort(conn, user: int, activity_id: str) -> None:
    conn.execute('DELETE FROM effort_ratings WHERE user_id = %s AND activity_id = %s', (user, activity_id))


def effort_row(activity_id: str, day: str, rpe: int, minutes: float) -> dict:
    return {'activity_id': activity_id, 'date': day, 'rpe': rpe, 'minutes': minutes, 'load': round(rpe * minutes)}


def efforts(conn, user: int, start: date, end: date) -> dict:
    rows = conn.execute('SELECT activity_id, activity_date, rpe, minutes FROM effort_ratings '
                        'WHERE user_id = %s AND activity_date BETWEEN %s AND %s ORDER BY activity_date, activity_id',
                        (user, start, end)).fetchall()
    ratings = [effort_row(activity, day.isoformat(), rpe, minutes) for activity, day, rpe, minutes in rows]
    daily = {}
    for rating in ratings:
        daily[rating['date']] = daily.get(rating['date'], 0) + rating['load']
    return {'ratings': ratings, 'daily_load': daily}


def save_checkin(conn, user: int, day: date, feeling: int) -> dict:
    conn.execute('INSERT INTO morning_checkins (user_id, checkin_date, feeling) VALUES (%s, %s, %s) '
                 'ON CONFLICT (user_id, checkin_date) DO UPDATE SET feeling = excluded.feeling, updated_at = now()',
                 (user, day, feeling))
    return {'date': day.isoformat(), 'feeling': feeling}


def checkins(conn, user: int, start: date, end: date) -> list[dict]:
    rows = conn.execute('SELECT checkin_date, feeling FROM morning_checkins WHERE user_id = %s '
                        'AND checkin_date BETWEEN %s AND %s ORDER BY checkin_date', (user, start, end)).fetchall()
    return [{'date': day.isoformat(), 'feeling': feeling} for day, feeling in rows]
