"""Every report as plain data.

The CLI renders these dicts as rich tables, the web API serves them as JSON.
Neither one knows any SQL, and there is exactly one implementation of each
question so the terminal and the browser can never disagree.
"""

import datetime

SCORE = ("(SUM(CASE result WHEN 'win' THEN 1.0 WHEN 'draw' THEN 0.5 ELSE 0 END) "
         "* 100.0 / COUNT(*))")

MOVE_BUCKET = """CASE
    WHEN m.move_no <= 10 THEN '1-10'
    WHEN m.move_no <= 20 THEN '11-20'
    WHEN m.move_no <= 30 THEN '21-30'
    WHEN m.move_no <= 40 THEN '31-40'
    ELSE '41+' END"""

CLOCK_BUCKET = """CASE
    WHEN m.clock_secs * 1.0 / g.base_seconds >= 0.75 THEN '75-100% left'
    WHEN m.clock_secs * 1.0 / g.base_seconds >= 0.50 THEN '50-75% left'
    WHEN m.clock_secs * 1.0 / g.base_seconds >= 0.25 THEN '25-50% left'
    WHEN m.clock_secs * 1.0 / g.base_seconds >= 0.10 THEN '10-25% left'
    ELSE 'under 10% left' END"""

CLOCK_ORDER = ["75-100% left", "50-75% left", "25-50% left", "10-25% left",
               "under 10% left"]

OPP_BUCKET = """CASE
    WHEN opp_rating - my_rating < -150 THEN '150+ below you'
    WHEN opp_rating - my_rating <  -50 THEN '50-150 below'
    WHEN opp_rating - my_rating <=  50 THEN 'within 50'
    WHEN opp_rating - my_rating <= 150 THEN '50-150 above'
    ELSE '150+ above you' END"""

OPP_ORDER = ["150+ below you", "50-150 below", "within 50", "50-150 above",
             "150+ above you"]


# Blunders by the tracked player in one row of `games`. The unary plus keeps
# SQLite off the (is_player, judgment) index, which would read every blunder in
# the database again for each game. The primary key reads only that game.
GAME_BLUNDERS = """(SELECT COUNT(*) FROM moves m WHERE m.game_uuid = games.uuid
    AND +m.is_player = 1 AND +m.judgment = 'blunder')"""


class Filters:
    """Shared WHERE-clause builder so every report honours the same flags."""

    def __init__(self, player, time_class=None, since=None, until=None,
                 color=None, rated_only=False, min_games=3):
        self.player = player
        self.time_class = time_class
        self.since = since
        self.until = until
        self.color = color
        self.rated_only = rated_only
        self.min_games = min_games

    def where(self, alias="games", analyzed_only=False):
        clauses = [f"{alias}.player = ?"]
        params = [self.player]
        if self.time_class:
            clauses.append(f"{alias}.time_class = ?")
            params.append(self.time_class)
        if self.color:
            clauses.append(f"{alias}.color = ?")
            params.append(self.color)
        if self.rated_only:
            clauses.append(f"{alias}.rated = 1")
        if self.since:
            clauses.append(f"{alias}.played_at >= ?")
            params.append(to_epoch(self.since))
        if self.until:
            clauses.append(f"{alias}.played_at < ?")
            params.append(to_epoch(self.until) + 86400)
        if analyzed_only:
            clauses.append(f"{alias}.analyzed_at IS NOT NULL")
        return " AND ".join(clauses), params

    def describe(self):
        bits = [self.player]
        if self.time_class:
            bits.append(self.time_class)
        if self.color:
            bits.append(f"as {self.color}")
        if self.rated_only:
            bits.append("rated only")
        if self.since:
            bits.append(f"since {self.since}")
        if self.until:
            bits.append(f"until {self.until}")
        return " | ".join(bits)

    def to_dict(self):
        return {
            "player": self.player, "time_class": self.time_class,
            "color": self.color, "since": self.since, "until": self.until,
            "rated_only": self.rated_only, "min_games": self.min_games,
        }


def to_epoch(datestr):
    d = datetime.datetime.strptime(datestr, "%Y-%m-%d")
    return int(d.replace(tzinfo=datetime.timezone.utc).timestamp())


def _rows(cursor):
    return [dict(r) for r in cursor.fetchall()]


def _order_by(rows, key, order):
    rank = {name: i for i, name in enumerate(order)}
    return sorted(rows, key=lambda r: rank.get(r[key], len(order)))


# --------------------------------------------------------------------------- #

def summary(conn, f):
    where, params = f.where()
    totals = conn.execute(
        f"""SELECT COUNT(*) games,
                   SUM(result='win') wins, SUM(result='loss') losses,
                   SUM(result='draw') draws, {SCORE} score,
                   MIN(played_at) first_at, MAX(played_at) last_at,
                   AVG(my_acpl) acpl, AVG(my_accuracy) accuracy,
                   AVG(opp_acpl) opp_acpl,
                   SUM(analyzed_at IS NOT NULL) analyzed
            FROM games WHERE {where}""",
        params,
    ).fetchone()
    totals = dict(totals)

    # Averaged over every analyzed game, so a clean game counts as zero.
    analyzed_where, analyzed_params = f.where(analyzed_only=True)
    totals["blunders_per_game"] = conn.execute(
        f"SELECT AVG({GAME_BLUNDERS}) v FROM games WHERE {analyzed_where}",
        analyzed_params,
    ).fetchone()["v"]

    def group(col):
        return _rows(conn.execute(
            f"""SELECT {col} k, COUNT(*) games, SUM(result='win') wins,
                       SUM(result='loss') losses, SUM(result='draw') draws,
                       {SCORE} score, AVG(my_acpl) acpl, AVG(my_accuracy) accuracy
                FROM games WHERE {where} GROUP BY {col} ORDER BY games DESC""",
            params,
        ))

    endings = _rows(conn.execute(
        f"""SELECT result, COALESCE(termination,'unknown') termination, COUNT(*) games
            FROM games WHERE {where}
            GROUP BY result, termination ORDER BY result, games DESC""",
        params,
    ))
    per_result = {}
    for row in endings:
        per_result[row["result"]] = per_result.get(row["result"], 0) + row["games"]
    for row in endings:
        row["share"] = row["games"] * 100.0 / per_result[row["result"]]

    ratings = _rows(conn.execute(
        f"""SELECT time_class, MIN(my_rating) low, MAX(my_rating) high,
                   COUNT(*) games FROM games
            WHERE {where} AND rated = 1 AND my_rating IS NOT NULL
            GROUP BY time_class ORDER BY games DESC""",
        params,
    ))
    for row in ratings:
        latest = conn.execute(
            f"""SELECT my_rating FROM games WHERE {where} AND rated = 1
                AND time_class = ? AND my_rating IS NOT NULL
                ORDER BY played_at DESC LIMIT 1""",
            params + [row["time_class"]],
        ).fetchone()
        row["latest"] = latest["my_rating"] if latest else None

    return {
        "totals": totals,
        "by_color": group("color"),
        "by_time_class": group("time_class"),
        "endings": endings,
        "ratings": ratings,
    }


def rating_series(conn, f, bucket="day"):
    """Rating after the last game of each day, per time class.

    The closing rating, not the day's average: after a long session the average
    can sit far below the rating you finished on, and the end of the line must
    show your current rating. With MAX(played_at) in the select, SQLite takes
    the bare my_rating from the row of the last game.
    """
    where, params = f.where()
    fmt = {"day": "%Y-%m-%d", "week": "%Y-%m-%d", "month": "%Y-%m"}[bucket]
    rows = _rows(conn.execute(
        f"""SELECT time_class, strftime('{fmt}', played_at, 'unixepoch') date,
                   MAX(played_at) last_at, my_rating rating, COUNT(*) games
            FROM games WHERE {where} AND rated = 1 AND my_rating IS NOT NULL
            GROUP BY time_class, date ORDER BY date""",
        params,
    ))
    series = {}
    for row in rows:
        series.setdefault(row["time_class"], []).append(
            {"date": row["date"], "rating": row["rating"], "games": row["games"]}
        )
    return [{"name": k, "points": v} for k, v in
            sorted(series.items(), key=lambda kv: -len(kv[1]))]


def openings(conn, f, by="opening", limit=25, worst_first=True):
    where, params = f.where()
    col = "eco" if by == "eco" else "opening"
    order = "score ASC, games DESC" if worst_first else "games DESC"
    return _rows(conn.execute(
        f"""SELECT COALESCE({col},'(unknown)') opening, color, COUNT(*) games,
                   SUM(result='win') wins, SUM(result='loss') losses,
                   SUM(result='draw') draws, {SCORE} score, AVG(my_acpl) acpl
            FROM games WHERE {where}
            GROUP BY opening, color HAVING games >= ?
            ORDER BY {order} LIMIT ?""",
        params + [f.min_games, limit],
    ))


def move_quality(conn, f):
    where, params = f.where(alias="g", analyzed_only=True)
    base = f"FROM moves m JOIN games g ON g.uuid = m.game_uuid WHERE {where}"
    total = conn.execute(f"SELECT COUNT(DISTINCT g.uuid) n {base}", params
                         ).fetchone()["n"]

    by_who = []
    for label, flag in (("You", 1), ("Opponents", 0)):
        r = dict(conn.execute(
            f"""SELECT COUNT(*) moves, SUM(m.judgment='blunder') blunders,
                       SUM(m.judgment='mistake') mistakes,
                       SUM(m.judgment='inaccuracy') inaccuracies,
                       AVG(m.cp_loss) acpl, AVG(m.accuracy) accuracy
                {base} AND m.is_player = ?""",
            params + [flag],
        ).fetchone())
        r["who"] = label
        r["per_game"] = ((r["blunders"] or 0) + (r["mistakes"] or 0)) / total if total else None
        r["blunders_per_game"] = (r["blunders"] or 0) / total if total else None
        by_who.append(r)

    by_phase = _rows(conn.execute(
        f"""SELECT m.phase, COUNT(*) moves, SUM(m.judgment='blunder') blunders,
                   SUM(m.judgment='mistake') mistakes, AVG(m.cp_loss) acpl
            {base} AND m.is_player = 1
            GROUP BY m.phase ORDER BY CASE m.phase
                WHEN 'opening' THEN 1 WHEN 'middlegame' THEN 2 ELSE 3 END""",
        params,
    ))
    by_move = _rows(conn.execute(
        f"""SELECT {MOVE_BUCKET} bucket, COUNT(*) moves,
                   SUM(m.judgment='blunder') blunders,
                   SUM(m.judgment='mistake') mistakes, AVG(m.cp_loss) acpl
            {base} AND m.is_player = 1 GROUP BY bucket ORDER BY MIN(m.move_no)""",
        params,
    ))
    for rows in (by_phase, by_move):
        for row in rows:
            row["blunder_rate"] = (row["blunders"] * 100.0 / row["moves"]
                                   if row["moves"] else 0)
    return {"games": total, "by_who": by_who, "by_phase": by_phase,
            "by_move": by_move}


def clock(conn, f):
    where, params = f.where(alias="g", analyzed_only=True)
    rows = _rows(conn.execute(
        f"""SELECT {CLOCK_BUCKET} bucket, COUNT(*) moves,
                   SUM(m.judgment='blunder') blunders,
                   SUM(m.judgment='mistake') mistakes, AVG(m.cp_loss) acpl
            FROM moves m JOIN games g ON g.uuid = m.game_uuid
            WHERE {where} AND m.is_player = 1 AND m.clock_secs IS NOT NULL
              AND g.base_seconds > 0
            GROUP BY bucket""",
        params,
    ))
    for row in rows:
        row["blunder_rate"] = (row["blunders"] * 100.0 / row["moves"]
                               if row["moves"] else 0)
    return _order_by(rows, "bucket", CLOCK_ORDER)


def blunders(conn, f, limit=20, phase=None):
    where, params = f.where(alias="g", analyzed_only=True)
    extra = ""
    if phase:
        extra = " AND m.phase = ?"
        params = params + [phase]
    return _rows(conn.execute(
        f"""SELECT g.uuid, g.url, g.color, g.result, g.opening, g.played_at,
                   m.move_no, m.side, m.san, m.uci, m.best_san, m.best_uci,
                   m.winp_loss, m.cp_loss, m.phase, m.fen_before
            FROM moves m JOIN games g ON g.uuid = m.game_uuid
            WHERE {where} AND m.is_player = 1 AND m.judgment = 'blunder'{extra}
            ORDER BY m.winp_loss DESC LIMIT ?""",
        params + [limit],
    ))


def sessions(conn, f, gap_minutes=60):
    where, params = f.where()
    rows = _rows(conn.execute(
        f"""WITH g AS (
                SELECT uuid, played_at, result, my_acpl,
                       LAG(played_at) OVER (ORDER BY played_at) prev
                FROM games WHERE {where}
            ), flagged AS (
                SELECT *, CASE WHEN prev IS NULL OR played_at - prev > ?
                               THEN 1 ELSE 0 END AS new_session FROM g
            ), s AS (
                SELECT *, SUM(new_session) OVER (
                    ORDER BY played_at ROWS UNBOUNDED PRECEDING) sid FROM flagged
            ), idx AS (
                SELECT *, ROW_NUMBER() OVER (
                    PARTITION BY sid ORDER BY played_at) pos FROM s
            )
            SELECT CASE WHEN pos >= 6 THEN '6+' ELSE CAST(pos AS TEXT) END bucket,
                   COUNT(*) games, SUM(result='win') wins,
                   SUM(result='loss') losses, SUM(result='draw') draws,
                   {SCORE} score, AVG(my_acpl) acpl
            FROM idx GROUP BY bucket ORDER BY MIN(pos)""",
        params + [gap_minutes * 60],
    ))
    return rows


def opponents(conn, f):
    where, params = f.where()
    rows = _rows(conn.execute(
        f"""SELECT {OPP_BUCKET} bucket, COUNT(*) games, SUM(result='win') wins,
                   SUM(result='loss') losses, SUM(result='draw') draws,
                   {SCORE} score, AVG(my_acpl) acpl
            FROM games WHERE {where} AND my_rating IS NOT NULL
              AND opp_rating IS NOT NULL
            GROUP BY bucket""",
        params,
    ))
    return _order_by(rows, "bucket", OPP_ORDER)


BANNED_STATUS = "closed:fair_play_violations"

OPP_NAME = ("LOWER(CASE games.color WHEN 'white' THEN games.black_username "
            "ELSE games.white_username END)")


def banned_opponents(conn, f, limit=100):
    """Opponents that Chess.com closed for fair-play violations (cheating).

    With MAX(played_at) in the select, SQLite takes the bare columns
    (last_uuid, last_rating) from the row of the last game.

    `checked` and `unchecked` count the distinct opponents in the filtered games,
    so the number is honest while the first checks are still running.
    """
    where, params = f.where()
    totals = dict(conn.execute(
        f"""SELECT COUNT(DISTINCT {OPP_NAME}) opponents,
                   COUNT(DISTINCT CASE WHEN o.checked_at IS NOT NULL
                         THEN {OPP_NAME} END) checked,
                   COUNT(DISTINCT CASE WHEN o.status = ?
                         THEN {OPP_NAME} END) banned,
                   COUNT(*) games,
                   SUM(o.status = ?) banned_games,
                   SUM(o.status = ? AND games.result = 'win') wins,
                   SUM(o.status = ? AND games.result = 'loss') losses,
                   SUM(o.status = ? AND games.result = 'draw') draws,
                   MAX(o.checked_at) last_checked
            FROM games LEFT JOIN opponents o ON o.username = {OPP_NAME}
            WHERE {where}""",
        [BANNED_STATUS] * 5 + params,
    ).fetchone())
    for key in ("banned_games", "wins", "losses", "draws"):
        totals[key] = totals[key] or 0
    totals["unchecked"] = totals["opponents"] - totals["checked"]
    totals["share"] = (totals["banned"] * 100.0 / totals["checked"]
                       if totals["checked"] else None)

    rows = _rows(conn.execute(
        f"""SELECT {OPP_NAME} username, COUNT(*) games,
                   SUM(result='win') wins, SUM(result='loss') losses,
                   SUM(result='draw') draws, MAX(played_at) last_played,
                   games.uuid last_uuid, games.opp_rating last_rating,
                   o.banned_seen
            FROM games JOIN opponents o ON o.username = {OPP_NAME}
            WHERE {where} AND o.status = ?
            GROUP BY {OPP_NAME}
            ORDER BY last_played DESC LIMIT ?""",
        params + [BANNED_STATUS, limit],
    ))
    return {"totals": totals, "rows": rows}


def trend(conn, f, bucket="month"):
    where, params = f.where()
    fmt = {"month": "%Y-%m", "week": "%Y-W%W", "day": "%Y-%m-%d"}[bucket]
    return _rows(conn.execute(
        f"""SELECT strftime('{fmt}', played_at, 'unixepoch') bucket, COUNT(*) games,
                   SUM(result='win') wins, SUM(result='loss') losses,
                   SUM(result='draw') draws, {SCORE} score, AVG(my_acpl) acpl,
                   AVG(my_accuracy) accuracy, AVG(my_rating) rating,
                   AVG(CASE WHEN analyzed_at IS NOT NULL
                       THEN {GAME_BLUNDERS} END) blunders_per_game
            FROM games WHERE {where} GROUP BY bucket ORDER BY bucket""",
        params,
    ))


def progress(conn, f, window=20):
    """ACPL and blunders for each analyzed game, oldest first.

    Single games are noisy, so each point also has the average over the last
    `window` games. The average starts at game 5 (or at `window`, if smaller).
    `recent` and `previous` compare the last `window` games with the same
    number of games before them. `previous` is None without enough games.
    """
    where, params = f.where(analyzed_only=True)
    rows = _rows(conn.execute(
        f"""SELECT uuid, played_at, time_class, color, result, opening,
                   my_acpl acpl, {GAME_BLUNDERS} blunders
            FROM games WHERE {where} AND my_acpl IS NOT NULL
            ORDER BY played_at, uuid""",
        params,
    ))

    def average(chunk):
        return {"games": len(chunk),
                "acpl": sum(r["acpl"] for r in chunk) / len(chunk),
                "blunders": sum(r["blunders"] for r in chunk) / len(chunk)}

    for i, row in enumerate(rows):
        chunk = rows[max(0, i + 1 - window):i + 1]
        avg = average(chunk) if len(chunk) >= min(5, window) else None
        row["acpl_avg"] = avg["acpl"] if avg else None
        row["blunders_avg"] = avg["blunders"] if avg else None

    return {
        "window": window,
        "games": rows,
        "recent": average(rows[-window:]) if rows else None,
        "previous": (average(rows[-2 * window:-window])
                     if len(rows) >= 2 * window else None),
    }


# A position counts as winning from this win probability (about +3.8 pawns).
WINNING = 80.0
# Longer mates are engine trivia: the move that "loses" one usually still wins.
SHORT_MATE = 3

MISSED_MATE = f"""(m.mate_before BETWEEN 1 AND {SHORT_MATE}
    AND (m.mate_after IS NULL OR m.mate_after <= 0))"""
OPP_ERRED = "COALESCE(o.judgment IN ('mistake', 'blunder'), 0)"


def giveaways(conn, f, window=50):
    """Points that were on the board and got away, per game and as rates.

    wins:    games where you had a winning position, and how many you did not win
    replies: your moves right after an opponent mistake or blunder, and how many
             of those were blunders
    mates:   moves that let go of a forced mate in 3 or less

    Each game carries the rate over the last `window` games. The rates start at
    game 10 (or at `window`, if smaller).
    """
    where, params = f.where(alias="g", analyzed_only=True)
    rows = _rows(conn.execute(
        f"""SELECT g.uuid, g.played_at, g.time_class, g.result, g.termination,
                   g.opening, MAX(m.winp_before) peak,
                   SUM({OPP_ERRED}) replies,
                   SUM({OPP_ERRED} AND m.judgment = 'blunder') bad_replies,
                   SUM({MISSED_MATE}) missed_mates
            FROM games g
            JOIN moves m ON m.game_uuid = g.uuid AND +m.is_player = 1
            LEFT JOIN moves o ON o.game_uuid = m.game_uuid AND o.ply = m.ply - 1
            WHERE {where}
            GROUP BY g.uuid ORDER BY g.played_at, g.uuid""",
        params,
    ))
    for row in rows:
        row["had_win"] = int(row["peak"] >= WINNING)
        row["threw_win"] = int(row["had_win"] and row["result"] != "win")
        row["missed_mates"] = row["missed_mates"] or 0

    def rates(chunk):
        total = {k: sum(r[k] for r in chunk) for k in
                 ("had_win", "threw_win", "replies", "bad_replies", "missed_mates")}
        return {
            "games": len(chunk), **total,
            "wins_rate": (total["threw_win"] * 100.0 / total["had_win"]
                          if total["had_win"] else None),
            "replies_rate": (total["bad_replies"] * 100.0 / total["replies"]
                             if total["replies"] else None),
            "mates_rate": total["missed_mates"] / len(chunk),
        }

    for i, row in enumerate(rows):
        chunk = rows[max(0, i + 1 - window):i + 1]
        rolling = rates(chunk) if len(chunk) >= min(10, window) else {}
        for key in ("wins_rate", "replies_rate", "mates_rate"):
            row[key] = rolling.get(key)

    return {
        "window": window,
        "games": rows,
        "total": rates(rows) if rows else None,
        "recent": rates(rows[-window:]) if rows else None,
        "previous": (rates(rows[-2 * window:-window])
                     if len(rows) >= 2 * window else None),
    }


def giveaway_positions(conn, f, kind="wins", limit=24):
    """The positions behind one `giveaways` number, most recent game first.

    For `wins` this is your last move from a winning position. Games where that
    move was fine (you ran out of time, for example) have nothing to practice
    and are left out.
    """
    where, params = f.where(alias="g", analyzed_only=True)
    if kind == "wins":
        extra = f"""g.result != 'win' AND m.winp_loss >= 5 AND m.ply = (
            SELECT MAX(w.ply) FROM moves w WHERE w.game_uuid = g.uuid
            AND +w.is_player = 1 AND w.winp_before >= {WINNING})"""
    elif kind == "replies":
        extra = f"{OPP_ERRED} AND m.judgment = 'blunder'"
    elif kind == "mates":
        extra = MISSED_MATE
    else:
        raise ValueError(f"unknown kind: {kind}")
    return _rows(conn.execute(
        f"""SELECT g.uuid, g.color, g.result, g.termination, g.opening,
                   g.played_at, g.time_class, m.ply, m.move_no, m.side, m.san,
                   m.uci, m.best_san, m.best_uci, m.winp_before, m.winp_after,
                   m.winp_loss, m.mate_before, m.fen_before,
                   o.san opp_san, o.uci opp_uci
            FROM games g
            JOIN moves m ON m.game_uuid = g.uuid AND +m.is_player = 1
            LEFT JOIN moves o ON o.game_uuid = m.game_uuid AND o.ply = m.ply - 1
            WHERE {where} AND {extra}
            ORDER BY g.played_at DESC, m.ply DESC LIMIT ?""",
        params + [limit],
    ))


def games(conn, f, limit=50, offset=0, result=None, analyzed=None):
    where, params = f.where()
    if result:
        where += " AND games.result = ?"
        params = params + [result]
    if analyzed is True:
        where += " AND games.analyzed_at IS NOT NULL"
    elif analyzed is False:
        where += " AND games.analyzed_at IS NULL"
    total = conn.execute(f"SELECT COUNT(*) n FROM games WHERE {where}",
                         params).fetchone()["n"]
    rows = _rows(conn.execute(
        f"""SELECT uuid, url, played_at, color, result, termination, opening, eco,
                   time_class, time_control, my_rating, opp_rating, my_acpl,
                   opp_acpl, my_accuracy, analyzed_at, ply_count,
                   white_username, black_username
            FROM games WHERE {where} ORDER BY played_at DESC LIMIT ? OFFSET ?""",
        params + [limit, offset],
    ))
    return {"total": total, "games": rows}


def game_detail(conn, uuid):
    game = conn.execute("SELECT * FROM games WHERE uuid = ?", (uuid,)).fetchone()
    if not game:
        return None
    game = dict(game)
    game.pop("pgn", None)
    moves = _rows(conn.execute(
        """SELECT ply, move_no, side, is_player, san, uci, fen_before, clock_secs,
                  eval_before, eval_after, mate_before, mate_after, best_san,
                  best_uci, cp_loss, winp_before, winp_after, winp_loss, accuracy,
                  judgment, special, material_swing, alt_winp_gap, phase
           FROM moves WHERE game_uuid = ? ORDER BY ply""", (uuid,)))
    return {"game": game, "moves": moves}


def game_pgn(conn, uuid):
    row = conn.execute("SELECT pgn FROM games WHERE uuid = ?", (uuid,)).fetchone()
    return row["pgn"] if row else None


def players(conn):
    return [dict(r) for r in conn.execute(
        """SELECT player, COUNT(*) games, MAX(played_at) last_at,
                  SUM(analyzed_at IS NULL) pending
           FROM games GROUP BY player ORDER BY games DESC""")]


def coverage(conn, player):
    """What the dashboard header needs: how much is fetched and analyzed."""
    row = conn.execute(
        """SELECT COUNT(*) games, SUM(analyzed_at IS NOT NULL) analyzed,
                  SUM(analyzed_at IS NULL) pending, MAX(played_at) last_played,
                  MAX(fetched_at) last_fetched
           FROM games WHERE player = ?""", (player,)).fetchone()
    return dict(row) if row else {}
