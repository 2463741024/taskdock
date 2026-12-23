import json
from dataclasses import dataclass

from plugin_storage import Database


@dataclass(frozen=True)
class RedemptionClaim:
    state: str
    retcode: int | None = None
    expires_at: int | None = None
    was_uncertain: bool = False


class Store(Database):
    def ready_reports(self):
        with self.connection() as db:
            return db.execute("SELECT id, report FROM redemption_update WHERE report IS NOT NULL ORDER BY id").fetchall()

    def redeemed_count(self):
        with self.connection() as db:
            return db.execute("SELECT COUNT(*) FROM redemption WHERE retcode=0").fetchone()[0]

    def __init__(self, directory, games):
        super().__init__(directory, """CREATE TABLE IF NOT EXISTS redemption (
                    account TEXT NOT NULL, biz TEXT NOT NULL, region TEXT NOT NULL, uid TEXT NOT NULL,
                    code TEXT NOT NULL, retcode INTEGER NOT NULL,
                    PRIMARY KEY (account, biz, region, uid, code)
                );
CREATE TABLE IF NOT EXISTS redemption_attempt (
                    account TEXT NOT NULL, biz TEXT NOT NULL, region TEXT NOT NULL, uid TEXT NOT NULL,
                    code TEXT NOT NULL, state TEXT NOT NULL CHECK (state IN ('sending', 'uncertain')),
                    PRIMARY KEY (account, biz, region, uid, code)
                );
CREATE TABLE IF NOT EXISTS discovered_code (
                    biz TEXT NOT NULL, code TEXT NOT NULL, value TEXT, source TEXT,
                    collected_at INTEGER, expires_at INTEGER, title TEXT, content TEXT, published_at INTEGER, PRIMARY KEY (biz, code)
                );
CREATE TABLE IF NOT EXISTS redemption_update (
                    id INTEGER PRIMARY KEY, codes TEXT NOT NULL, report TEXT,
                    attempted INTEGER NOT NULL DEFAULT 0, sent INTEGER NOT NULL DEFAULT 0
                );
CREATE TABLE IF NOT EXISTS scan_schedule (
                    id INTEGER PRIMARY KEY CHECK(id=1), config TEXT NOT NULL, last_day TEXT NOT NULL
                );""")

        self.games = games
        self.migrate_legacy(("redemption", "discovered_code", "redemption_update"))
        # The previous process may have reached the upstream before it stopped.
        with self.connection() as db:
            db.execute("UPDATE redemption_attempt SET state='uncertain' WHERE state='sending'")

    def redemption_result(self, account, role, code):
        with self.connection() as db:
            row = db.execute(
                "SELECT retcode FROM redemption WHERE account=? AND biz=? AND region=? AND uid=? AND code=?",
                (account["uid"], *role, code.upper())).fetchone()
        return row[0] if row else None

    def claim_redemption(self, account, role, code, now, *, allow_uncertain=False, blocked=False, defer=False):
        key = (account["uid"], *role, code.upper())
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT retcode FROM redemption
                WHERE account=? AND biz=? AND region=? AND uid=? AND code=?
                """, key).fetchone()
            if row:
                return RedemptionClaim("complete", retcode=row[0])
            expiry = db.execute("SELECT expires_at FROM discovered_code WHERE biz=? AND code=?",
                                (role[0], key[-1])).fetchone()
            expires_at = expiry[0] if expiry else None
            if expires_at is not None and expires_at <= now:
                return RedemptionClaim("expired")
            row = db.execute("""SELECT state FROM redemption_attempt
                WHERE account=? AND biz=? AND region=? AND uid=? AND code=?
                """, key).fetchone()
            if row and (row[0] == "sending" or not allow_uncertain):
                return RedemptionClaim(row[0])
            if blocked:
                return RedemptionClaim("blocked")
            if defer:
                return RedemptionClaim("deferred")
            # Commit the claim before calling the exchange endpoint.
            db.execute("""INSERT INTO redemption_attempt VALUES (?, ?, ?, ?, ?, 'sending')
                ON CONFLICT(account, biz, region, uid, code) DO UPDATE SET state=excluded.state
                """, key)
            return RedemptionClaim("claimed", expires_at=expires_at, was_uncertain=row is not None)

    def finish_redemption_attempt(self, account, role, code, *, uncertain):
        key = (account["uid"], *role, code.upper())
        with self.connection() as db:
            if uncertain:
                db.execute("""UPDATE redemption_attempt SET state='uncertain'
                    WHERE account=? AND biz=? AND region=? AND uid=? AND code=? AND state='sending'
                    """, key)
            else:
                db.execute("""DELETE FROM redemption_attempt
                    WHERE account=? AND biz=? AND region=? AND uid=? AND code=? AND state='sending'
                    """, key)

    def set_redeemed(self, account, role, code, retcode):
        key = (account["uid"], *role, code.upper())
        with self.connection() as db:
            db.execute("INSERT OR REPLACE INTO redemption VALUES (?, ?, ?, ?, ?, ?)", (*key, retcode))
            db.execute("""DELETE FROM redemption_attempt
                WHERE account=? AND biz=? AND region=? AND uid=? AND code=?
                """, key)

    @staticmethod
    def merge_discovered_code(db, biz, code, now):
        value = dict(biz=biz, key=code.value.upper(), code=code.value, source=code.source,
                     now=now, expiry=code.expires_at, title=code.title.strip(),
                     content=code.content.strip(), published=code.published_at)
        inserted = db.execute("""
            INSERT OR IGNORE INTO discovered_code
                (biz, code, value, source, collected_at, expires_at, title, content, published_at)
            VALUES (:biz, :key, :code, :source, :now, :expiry, :title, :content, :published)
            """, value)
        if inserted.rowcount:
            return True
        db.execute("""
            UPDATE discovered_code
            SET value=CASE WHEN :source='miyoushe' THEN :code ELSE COALESCE(value, :code) END,
                source=CASE WHEN :source='miyoushe' THEN :source ELSE COALESCE(source, :source) END,
                collected_at=COALESCE(collected_at, :now),
                expires_at=CASE
                    WHEN :expiry IS NOT NULL AND (expires_at IS NULL OR :source='miyoushe' OR source=:source)
                    THEN :expiry ELSE expires_at END,
                title=COALESCE(NULLIF(TRIM(title), ''), NULLIF(:title, '')),
                content=CASE WHEN LENGTH(:content) > COALESCE(LENGTH(TRIM(content)), 0)
                    THEN :content ELSE content END,
                published_at=COALESCE(published_at, :published)
            WHERE biz=:biz AND code=:key
            """, value)
        return False

    def stage_code_update(self, by_game, now):
        new_codes = {}
        with self.connection() as db:
            for biz, codes in by_game.items():
                for code in codes:
                    if self.merge_discovered_code(db, biz, code, now):
                        new_codes.setdefault(biz, []).append(code.value)
            if new_codes:
                db.execute("INSERT INTO redemption_update(codes) VALUES (?)",
                           (json.dumps(new_codes),))

    def saved_codes(self):
        with self.connection() as db:
            rows = db.execute("""
                SELECT biz, COALESCE(value, code), source, collected_at, expires_at,
                       title, content, published_at
                FROM discovered_code ORDER BY COALESCE(published_at, collected_at) DESC, biz, code LIMIT 100
                """).fetchall()
        return [(self.games[biz].name, value, source, collected, expires, title, content, published)
                for biz, value, source, collected, expires, title, content, published in rows if biz in self.games]

    def save_code_history(self, codes, now):
        with self.connection() as db:
            for code in codes:
                self.merge_discovered_code(db, "hk4e_cn", code, now)

    def code_expired(self, biz, code, now):
        with self.connection() as db:
            return db.execute("""
                SELECT 1 FROM discovered_code WHERE biz=? AND code=? AND expires_at<=?
                """, (biz, code.upper(), now)).fetchone() is not None

    def redeemable_codes(self, biz, now):
        with self.connection() as db:
            return [row[0] for row in db.execute("""
                SELECT COALESCE(value, code) FROM discovered_code
                WHERE biz=? AND (expires_at IS NULL OR expires_at>?) ORDER BY code
                """, (biz, now))]

    def pending_code_updates(self, game=None):
        with self.connection() as db:
            rows = db.execute("SELECT id, codes FROM redemption_update WHERE report IS NULL ORDER BY id")
            updates = [(ident, json.loads(codes)) for ident, codes in rows]
        if game is None:
            return updates
        return [(ident, {game: codes[game]}) for ident, codes in updates if game in codes]

    def complete_code_update(self, ident, report, *, game=None):
        with self.connection() as db:
            if game is not None:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT codes FROM redemption_update WHERE id=? AND report IS NULL",
                                 (ident,)).fetchone()
                if not row:
                    return
                remainder = json.loads(row[0])
                if game not in remainder:
                    return
                processed = {game: remainder.pop(game)}
                if remainder:
                    db.execute("UPDATE redemption_update SET codes=? WHERE id=?", (json.dumps(remainder), ident))
                    db.execute("INSERT INTO redemption_update(codes, report) VALUES (?, ?)",
                               (json.dumps(processed), report))
                    return
            db.execute("UPDATE redemption_update SET report=? WHERE id=? AND report IS NULL", (report, ident))

