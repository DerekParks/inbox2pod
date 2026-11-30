"""
Per-sender rules: which voice reads a sender's newsletters, and which mail from a sender to skip.

A sender pattern is one of:
- ``news@example.com``: exactly that address
- ``@example.com``:     any address at exactly that domain
- ``example.com``:      that domain and its subdomains (``mail.example.com``)

When several voice rules match, the most specific wins: address, then ``@domain``, then the longest
domain. Exclude filters are additive: mail is skipped if any matching filter applies. A filter with
``subject_contains`` only skips mail whose subject contains that text (case-insensitive), e.g. the
weekly sponsor roundup from a newsletter you otherwise want.

Rules belong to a feed; self-hosted installs use feed ``default``.
"""

import re

from sqlalchemy import Column, Integer, String, UniqueConstraint, inspect, text

from inbox2pod.episodes import Base, get_engine
from inbox2pod.episodes import make_session as _episode_session

DEFAULT_FEED = "default"
# Kokoro voice names: a language letter, a gender letter, underscore, a name (af_heart, bm_george)
VOICE = re.compile(r"^[a-z]{2}_[a-z0-9]+$")
_DOMAIN = re.compile(r"^(?=.{1,253}$)([a-z0-9-]+\.)+[a-z0-9-]+$")
_LOCAL = re.compile(r"^[^@\s]+$")


class SenderVoice(Base):
    __tablename__ = "sender_voices"
    __table_args__ = (UniqueConstraint("feed", "sender"),)

    id = Column(Integer, primary_key=True)
    feed = Column(String, nullable=False, default=DEFAULT_FEED, index=True)
    sender = Column(String, nullable=False)
    voice = Column(String, nullable=False)
    # Voice for quoted speech in this sender's newsletters; NULL = TTS_QUOTE_VOICE
    quote_voice = Column(String)


class SenderFilter(Base):
    __tablename__ = "sender_filters"

    id = Column(Integer, primary_key=True)
    feed = Column(String, nullable=False, default=DEFAULT_FEED, index=True)
    sender = Column(String, nullable=False)
    subject_contains = Column(String)


def add_missing_columns(engine) -> None:
    """Add columns that newer versions introduced to a table an older version created.

    Creating a table with checkfirst leaves an existing one as it is, so a database from before
    quote voices has no ``quote_voice`` column and every query on the table fails.
    """
    existing = {column["name"] for column in inspect(engine).get_columns(SenderVoice.__tablename__)}
    if "quote_voice" not in existing:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE sender_voices ADD COLUMN quote_voice VARCHAR"))


def make_session():
    engine = get_engine()
    for table in (SenderVoice.__table__, SenderFilter.__table__):
        table.create(engine, checkfirst=True)
    add_missing_columns(engine)
    return _episode_session()


def normalize_pattern(pattern: str) -> str:
    """Lowercase and validate a sender pattern. Raises ValueError when it isn't one of the three forms."""
    pattern = (pattern or "").strip().lower()
    local, at, domain = pattern.rpartition("@")
    if at:
        if not _DOMAIN.match(domain) or (local and not _LOCAL.match(local)):
            raise ValueError(f"not a sender address or @domain: {pattern!r}")
        return pattern
    if not _DOMAIN.match(pattern):
        raise ValueError(f"not a sender address, @domain or domain: {pattern!r}")
    return pattern


def pattern_matches(pattern: str, sender: str | None) -> bool:
    if not sender:
        return False
    sender = sender.strip().lower()
    domain = sender.rsplit("@", 1)[-1]
    if pattern.startswith("@"):
        return domain == pattern[1:]
    if "@" in pattern:
        return sender == pattern
    return domain == pattern or domain.endswith(f".{pattern}")


def specificity(pattern: str) -> tuple[int, int]:
    """Higher sorts first: address, then @domain, then longer domains."""
    if pattern.startswith("@"):
        return (2, len(pattern))
    if "@" in pattern:
        return (3, len(pattern))
    return (1, len(pattern))


def normalize_voice(voice: str) -> str:
    voice = (voice or "").strip().lower()
    if not VOICE.match(voice):
        raise ValueError(f"not a Kokoro voice name like af_heart: {voice!r}")
    return voice


class SenderRules:
    """Voice and exclude rules, per feed."""

    # --- voices -----------------------------------------------------------

    def set_voice(
        self, sender: str, voice: str, feed: str = DEFAULT_FEED, quote_voice: str | None = None
    ) -> SenderVoice:
        sender, voice = normalize_pattern(sender), normalize_voice(voice)
        quote_voice = normalize_voice(quote_voice) if quote_voice else None
        with make_session() as session:
            row = session.query(SenderVoice).filter_by(feed=feed, sender=sender).one_or_none()
            if row is None:
                row = SenderVoice(feed=feed, sender=sender, voice=voice, quote_voice=quote_voice)
                session.add(row)
            else:
                row.voice = voice
                row.quote_voice = quote_voice
            session.commit()
            return row

    def remove_voice(self, sender: str, feed: str = DEFAULT_FEED) -> bool:
        sender = normalize_pattern(sender)
        with make_session() as session:
            removed = session.query(SenderVoice).filter_by(feed=feed, sender=sender).delete()
            session.commit()
            return removed > 0

    def voices(self, feed: str = DEFAULT_FEED) -> list[SenderVoice]:
        with make_session() as session:
            rows = session.query(SenderVoice).filter_by(feed=feed).all()
        return sorted(rows, key=lambda r: (r.sender.rsplit("@", 1)[-1], r.sender))

    def voice_for(self, sender: str | None, feed: str = DEFAULT_FEED) -> str | None:
        """The voice for a sender, from the most specific matching rule; None = the default voice."""
        matches = [row for row in self.voices(feed) if pattern_matches(row.sender, sender)]
        if not matches:
            return None
        return max(matches, key=lambda row: specificity(row.sender)).voice

    def quote_voice_for(self, sender: str | None, feed: str = DEFAULT_FEED) -> str | None:
        """The quote voice from the most specific matching rule that sets one; None = the default."""
        matches = [row for row in self.voices(feed) if row.quote_voice and pattern_matches(row.sender, sender)]
        if not matches:
            return None
        return max(matches, key=lambda row: specificity(row.sender)).quote_voice

    # --- exclude filters --------------------------------------------------

    def add_filter(self, sender: str, subject_contains: str | None = None, feed: str = DEFAULT_FEED) -> SenderFilter:
        sender = normalize_pattern(sender)
        subject = (subject_contains or "").strip() or None
        with make_session() as session:
            row = SenderFilter(feed=feed, sender=sender, subject_contains=subject)
            session.add(row)
            session.commit()
            return row

    def remove_filter(self, filter_id: int, feed: str = DEFAULT_FEED) -> bool:
        with make_session() as session:
            removed = session.query(SenderFilter).filter_by(id=filter_id, feed=feed).delete()
            session.commit()
            return removed > 0

    def filters(self, feed: str = DEFAULT_FEED) -> list[SenderFilter]:
        with make_session() as session:
            return session.query(SenderFilter).filter_by(feed=feed).order_by(SenderFilter.id).all()

    def excluded_by(self, sender: str | None, subject: str | None, feed: str = DEFAULT_FEED) -> SenderFilter | None:
        """The first filter that skips this mail, or None to keep it."""
        subject = (subject or "").lower()
        for row in self.filters(feed):
            if pattern_matches(row.sender, sender) and (
                row.subject_contains is None or row.subject_contains.lower() in subject
            ):
                return row
        return None
