"""Database layer. Uses SQLite locally and Postgres when DATABASE_URL is set."""
import datetime as dt
import os
import time

from dotenv import load_dotenv
from sqlalchemy import (
    BigInteger, DateTime, Float, Integer, String, Text,
    case, create_engine, delete, func, select,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

load_dotenv()


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


_url = os.getenv("DATABASE_URL", "sqlite:///data.db")
if _url.startswith("postgres://"):
    _url = "postgresql://" + _url[len("postgres://"):]
if _url.startswith("postgresql://"):
    try:
        import psycopg2  # noqa: F401  (installed on Render via psycopg2-binary)
        _driver = "psycopg2"
    except ImportError:
        _driver = "psycopg"  # psycopg 3: the PostgreSQL driver Wasmer can install
    _url = f"postgresql+{_driver}://" + _url[len("postgresql://"):]
    
IS_SQLITE = _url.startswith("sqlite")

engine = create_engine(
    _url,
    pool_pre_ping=True,
    pool_recycle=300,
    **({"connect_args": {"check_same_thread": False, "timeout": 30}} if IS_SQLITE else {"connect_args": {"connect_timeout": 10}}),
)
Session = sessionmaker(engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


class Server(Base):
    __tablename__ = "servers"
    guild_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    name: Mapped[str] = mapped_column(String(200), default="")
    added_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class Member(Base):
    __tablename__ = "members"
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    username: Mapped[str] = mapped_column(String(200), default="")
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending|approved|denied
    guild_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    requested_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    decided_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)


class NameRecord(Base):
    """One name a member used for a stretch of time: their username, display name or server nickname.
    A new row starts when the name changes; last_seen is bumped while it stays the same."""
    __tablename__ = "name_records"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    kind: Mapped[str] = mapped_column(String(12), default="username")   # username | display | nick
    name: Mapped[str] = mapped_column(String(200), default="")
    guild_id: Mapped[int] = mapped_column(BigInteger, default=0)        # the server for a nickname; 0 = global
    first_seen: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)
    last_seen: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class UsageLog(Base):
    __tablename__ = "usage_logs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    username: Mapped[str] = mapped_column(String(200), default="")
    guild_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    guild_name: Mapped[str] = mapped_column(String(200), default="")
    command: Mapped[str] = mapped_column(String(50), default="")
    prompt: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(20), default="ok")  # ok|error|denied
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str] = mapped_column(Text, default="")


class Job(Base):
    __tablename__ = "jobs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    guild_id: Mapped[int] = mapped_column(BigInteger)
    channel_id: Mapped[int] = mapped_column(BigInteger)
    prompt: Mapped[str] = mapped_column(Text, default="")
    interval_s: Mapped[int] = mapped_column(Integer, default=600)
    next_run: Mapped[float] = mapped_column(Float, default=0.0)
    created_by: Mapped[int] = mapped_column(BigInteger, default=0)


class JoinRequest(Base):
    """A member who joined an approved server (join gate log + approvals)."""
    __tablename__ = "join_requests"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    guild_id: Mapped[int] = mapped_column(BigInteger, index=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    username: Mapped[str] = mapped_column(String(200), default="")
    avatar_url: Mapped[str] = mapped_column(String(500), default="")
    account_created: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    joined_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending|approved|denied|banned|left|allowed
    flags: Mapped[str] = mapped_column(String(300), default="")
    decided_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)


class Registration(Base):
    """A member who registered to use prompt commands. Gets a sequential number."""
    __tablename__ = "registrations"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    guild_id: Mapped[int] = mapped_column(BigInteger, index=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    username: Mapped[str] = mapped_column(String(200), default="")
    number: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending|approved|denied
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    decided_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)


class PromptUse(Base):
    """One prompt command use, for counting per niche."""
    __tablename__ = "prompt_uses"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    guild_id: Mapped[int] = mapped_column(BigInteger, index=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    niche: Mapped[str] = mapped_column(String(40), index=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class PromptLog(Base):
    """One prompt a member got from the panel: the full history (who, which niche, the prompt text, when)."""
    __tablename__ = "prompt_log"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    guild_id: Mapped[int] = mapped_column(BigInteger, index=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    username: Mapped[str] = mapped_column(String(200), default="")
    niche: Mapped[str] = mapped_column(String(40), index=True)
    niche_label: Mapped[str] = mapped_column(String(80), default="")
    prompt_id: Mapped[int] = mapped_column(Integer, default=0)
    prompt_text: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)


class LinkBlock(Base):
    """One link the filter deleted: who sent it, what it said, where, and when."""
    __tablename__ = "link_blocks"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    guild_id: Mapped[int] = mapped_column(BigInteger, index=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    username: Mapped[str] = mapped_column(String(200), default="")
    content: Mapped[str] = mapped_column(Text, default="")
    channel_id: Mapped[int] = mapped_column(BigInteger, default=0)
    channel_name: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)


class DeletedMsg(Base):
    """One message that was unsent/deleted: who wrote it, what it said, where, when it was sent and deleted."""
    __tablename__ = "deleted_msgs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    guild_id: Mapped[int] = mapped_column(BigInteger, index=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    username: Mapped[str] = mapped_column(String(200), default="")
    content: Mapped[str] = mapped_column(Text, default="")
    channel_id: Mapped[int] = mapped_column(BigInteger, default=0)
    channel_name: Mapped[str] = mapped_column(String(120), default="")
    sent_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    deleted_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)


class PingSample(Base):
    """One latency reading, for the status graph. Global (the bot has one gateway ping)."""
    __tablename__ = "ping_samples"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)
    ping: Mapped[int | None] = mapped_column(Integer, nullable=True)


class WebUser(Base):
    """A member's website account (self-registered with a Discord code). For the videos page."""
    __tablename__ = "web_users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(200), default="")
    discord_user_id: Mapped[int] = mapped_column(BigInteger, index=True, default=0)
    discord_name: Mapped[str] = mapped_column(String(200), default="")
    active: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class AccessCode(Base):
    """A strong, single-use code the owner generates and hands to one person to unlock prompts + tutorials."""
    __tablename__ = "access_codes"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    label: Mapped[str] = mapped_column(String(80), default="")
    guild_id: Mapped[int] = mapped_column(BigInteger, default=0)
    for_uid: Mapped[int] = mapped_column(BigInteger, default=0)
    used_by_uid: Mapped[int] = mapped_column(BigInteger, default=0)
    used_by_name: Mapped[str] = mapped_column(String(120), default="")
    used_by_number: Mapped[int] = mapped_column(Integer, default=0)
    used_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class RedeemLog(Base):
    """Successful access-code redemptions for the admin web Logcat and Discord notifications."""
    __tablename__ = "redeem_logs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    guild_id: Mapped[int] = mapped_column(BigInteger, index=True, default=0)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    username: Mapped[str] = mapped_column(String(120), default="")
    masked_code: Mapped[str] = mapped_column(String(40), default="")
    member_number: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)




class InviteStat(Base):
    """Successful member joins attributed to an invite creator, grouped per server."""
    __tablename__ = "invite_stats"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    guild_id: Mapped[int] = mapped_column(BigInteger, index=True)
    inviter_id: Mapped[int] = mapped_column(BigInteger, index=True)
    inviter_name: Mapped[str] = mapped_column(String(200), default="")
    invite_code: Mapped[str] = mapped_column(String(32), default="")
    total: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class Video(Base):
    """A tutorial video (Google Drive). Managed on the dashboard, no redeploy."""
    __tablename__ = "videos"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(200), default="")
    description: Mapped[str] = mapped_column(Text, default="")
    drive_id: Mapped[str] = mapped_column(String(100), default="")
    thumb: Mapped[str] = mapped_column(String(500), default="")
    active: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class Resource(Base):
    """A tool/link shown in the Resources pop-up on the tutorials page (e.g. CapCut)."""
    __tablename__ = "resources"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(80), default="")
    url: Mapped[str] = mapped_column(String(500), default="")
    description: Mapped[str] = mapped_column(String(300), default="")
    active: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class VideoView(Base):
    """One viewing session of a tutorial by a member (kept alive by pings from the page)."""
    __tablename__ = "video_views"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(40), index=True)
    discord_name: Mapped[str] = mapped_column(String(200), default="")
    video_id: Mapped[int] = mapped_column(Integer, index=True)
    title: Mapped[str] = mapped_column(String(200), default="")
    started_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    last_seen: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)
    seconds: Mapped[int] = mapped_column(Integer, default=0)


class MemberDevice(Base):
    """The one device a website member account is locked to (anti account-sharing)."""
    __tablename__ = "member_devices"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    user_id: Mapped[int] = mapped_column(Integer, default=0)
    token_hash: Mapped[str] = mapped_column(String(64), default="")
    label: Mapped[str] = mapped_column(String(80), default="")
    linked_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    last_seen: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    blocked: Mapped[int] = mapped_column(Integer, default=0)
    blocked_label: Mapped[str] = mapped_column(String(80), default="")
    blocked_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    last_reset_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)


class LessonFeedback(Base):
    """A member's feedback on one tutorial lesson (one per member per lesson)."""
    __tablename__ = "lesson_feedback"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(40), index=True)
    video_id: Mapped[int] = mapped_column(Integer, index=True)
    title: Mapped[str] = mapped_column(String(200), default="")
    rating: Mapped[int] = mapped_column(Integer, default=0)
    comment: Mapped[str] = mapped_column(String(500), default="")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)


class Feedback(Base):
    """General feedback / concerns from members (website or Discord), emailed to the owner."""
    __tablename__ = "feedback"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source: Mapped[str] = mapped_column(String(16), default="web")       # "web" or "discord"
    who: Mapped[str] = mapped_column(String(120), default="")            # username or discord tag
    who_id: Mapped[str] = mapped_column(String(32), default="")          # discord user id, if any
    guild_id: Mapped[int] = mapped_column(BigInteger, default=0)
    category: Mapped[str] = mapped_column(String(40), default="")        # optional topic
    message: Mapped[str] = mapped_column(Text, default="")
    contact: Mapped[str] = mapped_column(String(254), default="")        # optional email they leave
    emailed: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)


class DeviceResetRequest(Base):
    """A member's request (from the Discord panel) to have their one-device lock reset."""
    __tablename__ = "device_reset_requests"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    guild_id: Mapped[int] = mapped_column(BigInteger, default=0)
    discord_id: Mapped[int] = mapped_column(BigInteger, index=True, default=0)
    discord_name: Mapped[str] = mapped_column(String(200), default="")
    username: Mapped[str] = mapped_column(String(40), default="")        # matched website account, if any
    reason: Mapped[str] = mapped_column(String(500), default="")
    status: Mapped[str] = mapped_column(String(16), default="pending")   # pending / code_sent / done
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)


class PendingVerification(Base):
    """A member redeemed their code in the community server and is waiting for the admin to approve."""
    __tablename__ = "pending_verifications"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    guild_id: Mapped[int] = mapped_column(BigInteger, index=True, default=0)   # the community server
    discord_id: Mapped[int] = mapped_column(BigInteger, index=True, default=0)
    discord_name: Mapped[str] = mapped_column(String(200), default="")
    code: Mapped[str] = mapped_column(String(32), default="")
    status: Mapped[str] = mapped_column(String(16), default="pending")   # pending / approved
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)


class MemberTrace(Base):
    __tablename__ = "member_trace_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    guild_id: Mapped[int] = mapped_column(BigInteger, index=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    username: Mapped[str] = mapped_column(String(200), default="")
    display_name: Mapped[str] = mapped_column(String(200), default="")
    avatar_url: Mapped[str] = mapped_column(String(500), default="")
    event: Mapped[str] = mapped_column(String(32), default="JOIN")
    account_created_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    server_joined_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    event_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)




class ConsentLocation(Base):
    __tablename__ = "consent_locations"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    discord_user_id: Mapped[int] = mapped_column(BigInteger, index=True, default=0)
    username: Mapped[str] = mapped_column(String(40), index=True, default="")
    latitude: Mapped[float] = mapped_column(Float)
    longitude: Mapped[float] = mapped_column(Float)
    accuracy_m: Mapped[float] = mapped_column(Float, default=0)
    consented_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)
    consent_text: Mapped[str] = mapped_column(String(300), default="Member explicitly shared one-time browser GPS location")


class VerificationAudit(Base):
    __tablename__ = "verification_audit"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    guild_id: Mapped[int] = mapped_column(BigInteger, index=True, default=0)
    discord_id: Mapped[int] = mapped_column(BigInteger, index=True, default=0)
    username: Mapped[str] = mapped_column(String(200), default="")
    display_name: Mapped[str] = mapped_column(String(200), default="")
    avatar_url: Mapped[str] = mapped_column(String(500), default="")
    status: Mapped[str] = mapped_column(String(32), default="")
    code: Mapped[str] = mapped_column(String(32), default="")
    details: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)


class ImageGen(Base):
    """One image a member made with the tutorials page image generator."""
    __tablename__ = "image_gens"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(40), index=True)
    prompt: Mapped[str] = mapped_column(String(600), default="")
    ratio: Mapped[str] = mapped_column(String(8), default="")
    model: Mapped[str] = mapped_column(String(40), default="")
    ok: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)


class Niche(Base):
    """A prompt niche (slash dropdown option). Created/edited on the dashboard, no restart."""
    __tablename__ = "niches"
    key: Mapped[str] = mapped_column(String(40), primary_key=True)
    label: Mapped[str] = mapped_column(String(60), default="")
    emoji: Mapped[str] = mapped_column(String(16), default="")
    active: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class Prompt(Base):
    """A prompt for a niche slash command (e.g. /ghibli). Edited on the dashboard."""
    __tablename__ = "prompts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    niche: Mapped[str] = mapped_column(String(40), index=True)
    text: Mapped[str] = mapped_column(Text, default="")
    active: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class Warning(Base):
    """A warning an admin gave a member, with a timestamp and reason."""
    __tablename__ = "warnings"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    guild_id: Mapped[int] = mapped_column(BigInteger, index=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    username: Mapped[str] = mapped_column(String(200), default="")
    reason: Mapped[str] = mapped_column(String(500), default="")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    active: Mapped[bool] = mapped_column(default=True)


class DeviceCheck(Base):
    """Security verification attempt; raw IP/UA are retained for admin security review."""
    __tablename__ = "device_checks"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    guild_id: Mapped[int] = mapped_column(BigInteger, index=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    username: Mapped[str] = mapped_column(String(200), default="")
    join_id: Mapped[int] = mapped_column(Integer, index=True)
    cookie_hash: Mapped[str] = mapped_column(String(64), index=True, default="")
    fp_hash: Mapped[str] = mapped_column(String(64), index=True, default="")
    ip_hash: Mapped[str] = mapped_column(String(64), index=True, default="")
    device: Mapped[str] = mapped_column(String(200), default="")
    tz: Mapped[str] = mapped_column(String(64), default="")
    screen: Mapped[str] = mapped_column(String(32), default="")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    ip_address: Mapped[str] = mapped_column(String(64), default="")
    user_agent: Mapped[str] = mapped_column(String(500), default="")
    device_model: Mapped[str] = mapped_column(String(120), default="")
    result: Mapped[str] = mapped_column(String(24), default="checked")


class UploadChannel(Base):
    """Where upload-time / exchange-rate reports go, per approved server."""
    __tablename__ = "upload_channels"
    guild_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    default_ch: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    yt_ch: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    fb_ch: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    schedule_ch: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    fx_ch: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class Setting(Base):
    """Small key/value store for bot settings (pause, intervals...)."""
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(50), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")


class DenyReason(Base):
    """Why a join request was denied, in full (no length limit), and whether the member got it by DM."""
    __tablename__ = "deny_reasons"
    join_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    reason: Mapped[str] = mapped_column(Text, default="")
    dm: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class Ticket(Base):
    """One support ticket = one private channel opened from the ticket panel."""
    __tablename__ = "tickets"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    guild_id: Mapped[int] = mapped_column(BigInteger, index=True)
    channel_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True)
    member_id: Mapped[int] = mapped_column(BigInteger, default=0, index=True)
    member_name: Mapped[str] = mapped_column(String(200), default="")
    topic: Mapped[str] = mapped_column(String(20), default="")
    lang: Mapped[str] = mapped_column(String(8), default="en")
    reason: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(12), default="open", index=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


def create_ticket(guild_id: int, channel_id: int, member_id: int, member_name: str,
                  topic: str, lang: str, reason: str) -> None:
    with Session.begin() as s:
        s.add(Ticket(guild_id=guild_id, channel_id=channel_id, member_id=member_id,
                     member_name=(member_name or "")[:200], topic=(topic or "")[:20],
                     lang=(lang or "en")[:8], reason=(reason or "")[:2000]))


def get_ticket(channel_id: int):
    with Session() as s:
        return s.scalars(select(Ticket).where(Ticket.channel_id == channel_id)).first()


def close_ticket(channel_id: int) -> bool:
    with Session.begin() as s:
        t = s.scalars(select(Ticket).where(Ticket.channel_id == channel_id)).first()
        if t is None or t.status != "open":
            return False
        t.status = "closed"
        return True


def open_ticket_count(guild_id: int, member_id: int) -> int:
    with Session() as s:
        return len(s.scalars(select(Ticket).where(Ticket.guild_id == guild_id,
                   Ticket.member_id == member_id, Ticket.status == "open")).all())


def ticket_stats(guild_id: int | None = None) -> dict:
    """Return aggregate ticket counts for the admin dashboard."""
    with Session() as s:
        q = select(Ticket.status, func.count()).group_by(Ticket.status)
        topic_q = select(Ticket.topic, func.count()).where(Ticket.status == "open").group_by(Ticket.topic)
        if guild_id:
            q = q.where(Ticket.guild_id == guild_id)
            topic_q = topic_q.where(Ticket.guild_id == guild_id)
        statuses = dict(s.execute(q).all())
        topics = dict(s.execute(topic_q).all())
        return {
            "open": int(statuses.get("open", 0)),
            "closed": int(statuses.get("closed", 0)),
            "yta_open": int(topics.get("yta", 0)),
            "fba_open": int(topics.get("fba", 0)),
            "total": int(sum(statuses.values())),
        }


def init() -> None:
    Base.metadata.create_all(engine)
    # Whop campaign history is a JSON array and routinely exceeds 500 chars.
    # Widen the existing PostgreSQL column in-place; SQLite TEXT affinity is
    # already effectively unbounded and requires no ALTER.
    if not IS_SQLITE:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE settings ALTER COLUMN value TYPE TEXT USING value::text"))

# Safe additive migration for existing Render PostgreSQL / SQLite databases.
def migrate_device_check_columns() -> None:
    from sqlalchemy import inspect, text
    inspector = inspect(engine)
    if "device_checks" not in inspector.get_table_names():
        return
    existing = {c["name"] for c in inspector.get_columns("device_checks")}
    additions = {
        "ip_address": "VARCHAR(64) NOT NULL DEFAULT ''",
        "user_agent": "VARCHAR(500) NOT NULL DEFAULT ''",
        "device_model": "VARCHAR(120) NOT NULL DEFAULT ''",
        "result": "VARCHAR(24) NOT NULL DEFAULT 'checked'",
    }
    with engine.begin() as conn:
        for name, sql_type in additions.items():
            if name not in existing:
                conn.execute(text(f"ALTER TABLE device_checks ADD COLUMN {name} {sql_type}"))

migrate_device_check_columns()


def migrate_video_thumb_column() -> None:
    from sqlalchemy import inspect, text
    inspector = inspect(engine)
    if "videos" not in inspector.get_table_names():
        return
    existing = {c["name"] for c in inspector.get_columns("videos")}
    if "thumb" not in existing:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE videos ADD COLUMN thumb VARCHAR(500) NOT NULL DEFAULT ''"))


migrate_video_thumb_column()


def migrate_access_code_number_column() -> None:
    from sqlalchemy import inspect, text
    inspector = inspect(engine)
    if "access_codes" not in inspector.get_table_names():
        return
    existing = {c["name"] for c in inspector.get_columns("access_codes")}
    if "used_by_number" not in existing:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE access_codes ADD COLUMN used_by_number INTEGER NOT NULL DEFAULT 0"))


migrate_access_code_number_column()


def migrate_access_code_for_uid_column() -> None:
    from sqlalchemy import inspect, text
    inspector = inspect(engine)
    if "access_codes" not in inspector.get_table_names():
        return
    existing = {c["name"] for c in inspector.get_columns("access_codes")}
    if "for_uid" not in existing:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE access_codes ADD COLUMN for_uid BIGINT NOT NULL DEFAULT 0"))


migrate_access_code_for_uid_column()


# ---------- servers ----------
def allowed_guild_ids() -> set[int]:
    with Session() as s:
        return set(s.scalars(select(Server.guild_id)))


def add_server(guild_id: int, name: str = "") -> None:
    with Session.begin() as s:
        if s.get(Server, guild_id) is None:
            s.add(Server(guild_id=guild_id, name=name))


def remove_server(guild_id: int) -> None:
    with Session.begin() as s:
        s.execute(delete(Server).where(Server.guild_id == guild_id))
        s.execute(delete(Job).where(Job.guild_id == guild_id))
        s.execute(delete(UploadChannel).where(UploadChannel.guild_id == guild_id))


def set_guild_name(guild_id: int, name: str) -> None:
    with Session.begin() as s:
        sv = s.get(Server, guild_id)
        if sv:
            sv.name = name


# ---------- members ----------
def member_status(user_id: int) -> str | None:
    with Session() as s:
        m = s.get(Member, user_id)
        return m.status if m else None


def member_statuses() -> dict[int, str]:
    """Return the current access status for every registered bot member."""
    with Session() as s:
        rows = s.execute(select(Member.user_id, Member.status)).all()
        return {int(user_id): status for user_id, status in rows}


def request_access(user_id: int, username: str, guild_id: int | None) -> str:
    with Session.begin() as s:
        m = s.get(Member, user_id)
        if m is None:
            s.add(Member(user_id=user_id, username=username, status="pending", guild_id=guild_id))
            return "pending"
        m.username = username
        return m.status


def set_member(user_id: int, status: str, username: str | None = None) -> None:
    with Session.begin() as s:
        m = s.get(Member, user_id)
        if status == "remove":
            if m:
                s.delete(m)
            return
        if m is None:
            m = Member(user_id=user_id, username=username or "")
            s.add(m)
        m.status = status
        m.decided_at = None if status == "pending" else utcnow()
        if username:
            m.username = username


# ---------- usage ----------
def log_usage(user_id, username, guild_id, guild_name, command, prompt, status, duration_ms, error=""):
    with Session.begin() as s:
        s.add(UsageLog(
            user_id=user_id, username=username, guild_id=guild_id, guild_name=guild_name,
            command=command, prompt=(prompt or "")[:500], status=status,
            duration_ms=int(duration_ms), error=(error or "")[:300],
        ))
        m = s.get(Member, user_id)
        if m is not None and username:
            m.username = username


def count_recent_ok(user_id: int, hours: int = 24) -> int:
    since = utcnow() - dt.timedelta(hours=hours)
    with Session() as s:
        return s.scalar(
            select(func.count()).select_from(UsageLog).where(
                UsageLog.user_id == user_id, UsageLog.status == "ok", UsageLog.ts >= since
            )
        ) or 0


def usage_summary(since: dt.datetime | None) -> list[dict]:
    ok = func.sum(case((UsageLog.status == "ok", 1), else_=0))
    err = func.sum(case((UsageLog.status == "error", 1), else_=0))
    den = func.sum(case((UsageLog.status == "denied", 1), else_=0))
    avg_ok = func.avg(case((UsageLog.status == "ok", UsageLog.duration_ms)))
    q = (
        select(
            UsageLog.user_id,
            func.max(UsageLog.username).label("username"),
            func.count().label("total"),
            ok.label("ok"), err.label("errors"), den.label("denied"),
            avg_ok.label("avg_ms"),
            func.min(UsageLog.ts).label("first"),
            func.max(UsageLog.ts).label("last"),
        )
        .group_by(UsageLog.user_id)
        .order_by(func.count().desc())
    )
    if since:
        q = q.where(UsageLog.ts >= since)
    with Session() as s:
        return [dict(r._mapping) for r in s.execute(q)]


def recent_logs(since: dt.datetime | None, user_id: int | None = None, limit: int = 200) -> list[UsageLog]:
    q = select(UsageLog).order_by(UsageLog.ts.desc()).limit(limit)
    if since:
        q = q.where(UsageLog.ts >= since)
    if user_id:
        q = q.where(UsageLog.user_id == user_id)
    with Session() as s:
        return list(s.scalars(q))


# ---------- automations ----------
def upsert_job(guild_id, channel_id, prompt, interval_s, created_by) -> None:
    with Session.begin() as s:
        j = s.scalar(select(Job).where(Job.guild_id == guild_id, Job.channel_id == channel_id))
        if j is None:
            j = Job(guild_id=guild_id, channel_id=channel_id)
            s.add(j)
        j.prompt, j.interval_s, j.created_by = prompt, interval_s, created_by
        j.next_run = time.time() + interval_s


def remove_job(guild_id: int, channel_id: int) -> bool:
    with Session.begin() as s:
        res = s.execute(delete(Job).where(Job.guild_id == guild_id, Job.channel_id == channel_id))
        return res.rowcount > 0


def list_jobs(guild_id: int) -> list[Job]:
    with Session() as s:
        return list(s.scalars(select(Job).where(Job.guild_id == guild_id)))


def due_jobs(now: float) -> list[Job]:
    with Session() as s:
        return list(s.scalars(select(Job).where(Job.next_run <= now)))


def bump_job(job_id: int, next_run: float) -> None:
    with Session.begin() as s:
        j = s.get(Job, job_id)
        if j:
            j.next_run = next_run


# ---------- device checks ----------
def add_device_check(**kw) -> None:
    with Session.begin() as s:
        s.add(DeviceCheck(**kw))


def list_device_checks(limit=300):
    """Recent consented website verification checks, including their submitted IP."""
    with Session() as s:
        q = select(DeviceCheck).order_by(DeviceCheck.created_at.desc(), DeviceCheck.id.desc()).limit(max(1, min(1000, limit)))
        return list(s.scalars(q))


def latest_device(join_id: int):
    with Session() as s:
        return s.scalars(select(DeviceCheck).where(DeviceCheck.join_id == join_id)
                         .order_by(DeviceCheck.created_at.desc()).limit(1)).first()


def device_matches(guild_id: int, user_id: int, cookie_h: str, fp_h: str, ip_h: str) -> list[dict]:
    """Other accounts in this server seen on the same browser, device or network."""
    with Session() as s:
        rows = s.scalars(select(DeviceCheck).where(
            DeviceCheck.guild_id == guild_id, DeviceCheck.user_id != user_id)).all()
    found = {}
    for r in rows:
        if cookie_h and r.cookie_hash == cookie_h:
            kind, rank = "same browser", 3
        elif fp_h and ip_h and r.fp_hash == fp_h and r.ip_hash == ip_h:
            kind, rank = "same device", 2
        elif ip_h and r.ip_hash == ip_h:
            kind, rank = "same network", 1
        else:
            continue
        if r.user_id not in found or found[r.user_id]["rank"] < rank:
            found[r.user_id] = {"user_id": r.user_id, "username": r.username, "kind": kind, "rank": rank}
    return sorted(found.values(), key=lambda x: -x["rank"])


def set_join_flags(join_id: int, flags: str) -> None:
    with Session.begin() as s:
        row = s.get(JoinRequest, join_id)
        if row:
            row.flags = (flags or "")[:300]


# ---------- registrations ----------
def get_registration(guild_id: int, user_id: int):
    with Session() as s:
        return s.scalars(select(Registration).where(
            Registration.guild_id == guild_id, Registration.user_id == user_id)).first()


def register_user(guild_id: int, user_id: int, username: str) -> tuple:
    """Return (registration, created). Assigns the next number on first register."""
    with Session.begin() as s:
        row = s.scalars(select(Registration).where(
            Registration.guild_id == guild_id, Registration.user_id == user_id)).first()
        if row is not None:
            if username:
                row.username = username[:200]
            s.expunge(row)
            return row, False
        nxt = (s.scalar(select(func.max(Registration.number)).where(Registration.guild_id == guild_id)) or 0) + 1
        row = Registration(guild_id=guild_id, user_id=user_id, username=(username or "")[:200], number=nxt)
        s.add(row)
        s.flush()
        s.expunge(row)
        return row, True


def get_registration_by_id(reg_id: int):
    with Session() as s:
        r = s.get(Registration, reg_id)
        if r is not None:
            s.expunge(r)
        return r


def set_registration_status(reg_id: int, status: str) -> None:
    with Session.begin() as s:
        row = s.get(Registration, reg_id)
        if row:
            row.status = status
            row.decided_at = utcnow()


def list_registrations(guild_id: int | None = None, status: str | None = None, limit: int = 500) -> list:
    with Session() as s:
        q = select(Registration)
        if guild_id is not None:
            q = q.where(Registration.guild_id == guild_id)
        if status is not None:
            q = q.where(Registration.status == status)
        return list(s.scalars(q.order_by(Registration.number)))


def is_registered_approved(guild_id: int, user_id: int) -> bool:
    with Session() as s:
        return s.scalar(select(func.count()).select_from(Registration).where(
            Registration.guild_id == guild_id, Registration.user_id == user_id,
            Registration.status == "approved")) > 0


def reset_registrations(guild_id: int | None = None) -> list[int]:
    """Delete all prompt registrations (ID numbers, names, approval) so numbering restarts at 1.
    Returns the Discord user IDs that were removed. Access codes and their history are left untouched."""
    with Session.begin() as s:
        q = select(Registration.user_id)
        d = delete(Registration)
        if guild_id:
            q = q.where(Registration.guild_id == guild_id)
            d = d.where(Registration.guild_id == guild_id)
        uids = sorted({int(u) for u in s.scalars(q).all()})
        s.execute(d)
        return uids


# ---------- access codes (owner-generated unlock codes) ----------
def add_access_code(code_hash: str, label: str, guild_id: int, for_uid: int = 0) -> int:
    with Session.begin() as s:
        row = AccessCode(code_hash=code_hash, label=(label or "")[:80],
                         guild_id=guild_id or 0, for_uid=for_uid or 0)
        s.add(row)
        s.flush()
        return row.id


def redeem_access_code(code_hash: str, uid: int, name: str, max_age_seconds: int = 0) -> str:
    """Try to redeem a code. Returns 'ok', 'used', 'expired', or 'invalid'."""
    with Session.begin() as s:
        row = s.scalars(select(AccessCode).where(AccessCode.code_hash == code_hash)).first()
        if row is None:
            return "invalid"
        if row.used_at is not None:
            return "used"
        if row.for_uid and int(row.for_uid) != int(uid):
            return "wrong_user"
        if max_age_seconds and row.created_at is not None and \
                (utcnow() - row.created_at).total_seconds() > max_age_seconds:
            return "expired"
        row.used_by_uid = uid
        row.used_by_name = (name or "")[:120]
        row.used_at = utcnow()
        return "ok"


def delete_registration(guild_id: int, user_id: int) -> bool:
    """Remove one member's prompt registration (revokes prompt + tutorials access). True if one existed."""
    with Session.begin() as s:
        res = s.execute(delete(Registration).where(
            Registration.guild_id == guild_id, Registration.user_id == user_id))
        return (res.rowcount or 0) > 0


def set_access_code_number(code_hash: str, number: int) -> None:
    """Record the member's ID number (e.g. 26 -> ID0026) on the redeemed code, for the history."""
    with Session.begin() as s:
        row = s.scalars(select(AccessCode).where(AccessCode.code_hash == code_hash)).first()
        if row is not None:
            row.used_by_number = int(number or 0)


def list_access_codes(guild_id: int | None = None, limit: int = 300) -> list:
    with Session() as s:
        q = select(AccessCode)
        if guild_id:
            q = q.where(AccessCode.guild_id == guild_id)
        return list(s.scalars(q.order_by(AccessCode.created_at.desc()).limit(limit)))


def get_access_code(code_id: int):
    with Session() as s:
        row = s.get(AccessCode, code_id)
        if row is not None:
            s.expunge(row)
        return row


def delete_access_code(code_id: int) -> None:
    with Session.begin() as s:
        row = s.get(AccessCode, code_id)
        if row:
            s.delete(row)


def unused_code_exists_for(guild_id: int, for_uid: int) -> bool:
    """True if this Discord user already has an unused code (to avoid duplicates)."""
    if not for_uid:
        return False
    with Session() as s:
        q = select(func.count()).select_from(AccessCode).where(
            AccessCode.for_uid == for_uid, AccessCode.used_at.is_(None))
        if guild_id:
            q = q.where(AccessCode.guild_id == guild_id)
        return (s.scalar(q) or 0) > 0


def access_code_counts(guild_id: int | None = None) -> dict:
    with Session() as s:
        q = select(AccessCode)
        if guild_id:
            q = q.where(AccessCode.guild_id == guild_id)
        rows = list(s.scalars(q))
        used = sum(1 for r in rows if r.used_at is not None)
        return {"total": len(rows), "used": used, "unused": len(rows) - used}


def add_redeem_log(guild_id: int, user_id: int, username: str,
                   masked_code: str, member_number: int = 0) -> None:
    with Session.begin() as s:
        s.add(RedeemLog(guild_id=guild_id, user_id=user_id,
                        username=(username or "")[:120],
                        masked_code=(masked_code or "")[:40],
                        member_number=int(member_number or 0)))


def list_redeem_logs(guild_id: int | None = None, limit: int = 300) -> list:
    with Session() as s:
        q = select(RedeemLog)
        if guild_id:
            q = q.where(RedeemLog.guild_id == guild_id)
        return list(s.scalars(q.order_by(RedeemLog.created_at.desc()).limit(max(1, min(int(limit), 1000)))))


def redeemed_user_ids(guild_id: int) -> set[int]:
    """Every user with a numbered redemption in this server. No row cap, so kicks never miss a real member."""
    with Session() as s:
        q = (select(RedeemLog.user_id)
             .where(RedeemLog.guild_id == guild_id, RedeemLog.member_number > 0)
             .distinct())
        return {int(u) for u in s.scalars(q)}


# ---------- prompt usage ----------
def log_prompt_use(guild_id: int, user_id: int, niche: str) -> None:
    with Session.begin() as s:
        s.add(PromptUse(guild_id=guild_id, user_id=user_id, niche=niche))


def prompt_use_counts() -> dict:
    with Session() as s:
        rows = s.execute(select(PromptUse.niche, func.count()).group_by(PromptUse.niche)).all()
    return {n: c for n, c in rows}


def prompt_use_total() -> int:
    with Session() as s:
        return s.scalar(select(func.count()).select_from(PromptUse)) or 0


def log_prompt(guild_id: int, user_id: int, username: str, niche: str, niche_label: str,
               prompt_id: int, prompt_text: str) -> None:
    """Record one prompt a member got: keeps the per-niche count AND the full history."""
    with Session.begin() as s:
        s.add(PromptUse(guild_id=guild_id, user_id=user_id, niche=niche))
        s.add(PromptLog(guild_id=guild_id, user_id=user_id, username=(username or "")[:200], niche=niche,
                        niche_label=(niche_label or "")[:80], prompt_id=prompt_id or 0,
                        prompt_text=(prompt_text or "")[:6000]))


def prompt_logs(limit: int = 300, guild_id: int | None = None):
    """Recent prompts members got, newest first."""
    with Session() as s:
        q = select(PromptLog).order_by(PromptLog.id.desc()).limit(max(1, min(2000, limit)))
        if guild_id is not None:
            q = q.where(PromptLog.guild_id == guild_id)
        return list(s.scalars(q))


def prompt_log_total() -> int:
    with Session() as s:
        return s.scalar(select(func.count()).select_from(PromptLog)) or 0


def prompt_user_counts(limit: int = 12) -> list:
    """Who got the most prompts: [(username, user_id, count), ...] newest-name wins, busiest first."""
    with Session() as s:
        rows = s.execute(select(PromptLog.user_id, func.count()).group_by(PromptLog.user_id)).all()
        counts = {uid: c for uid, c in rows}
        names = {}
        for pl in s.scalars(select(PromptLog).order_by(PromptLog.id.desc())):
            if pl.user_id not in names:
                names[pl.user_id] = pl.username or str(pl.user_id)
    out = [(names.get(uid, str(uid)), uid, c) for uid, c in counts.items()]
    out.sort(key=lambda r: r[2], reverse=True)
    return out[:max(1, limit)]


# ---------- web users (members) + videos ----------
def create_web_user(username: str, password_hash: str, discord_user_id: int, discord_name: str) -> bool:
    with Session.begin() as s:
        exists = s.scalar(select(func.count()).select_from(WebUser).where(WebUser.username == username))
        if exists:
            return False
        s.add(WebUser(username=username[:40], password_hash=password_hash,
                      discord_user_id=discord_user_id, discord_name=(discord_name or "")[:200]))
        return True


def set_web_password(username: str, password_hash: str) -> bool:
    """Replace a member's password hash (admin password reset). Returns False if the account doesn't exist."""
    with Session.begin() as s:
        u = s.scalars(select(WebUser).where(WebUser.username == username)).first()
        if u is None:
            return False
        u.password_hash = password_hash
        return True


def get_web_user(username: str):
    with Session() as s:
        u = s.scalars(select(WebUser).where(WebUser.username == username)).first()
        if u is not None:
            s.expunge(u)
        return u

def link_web_user_discord(username: str, discord_user_id: int, discord_name: str = "") -> str:
    """Admin-assisted linking; reject unknown usernames and Discord IDs owned by another account."""
    clean_username = (username or "").strip()
    if not clean_username or not discord_user_id:
        return "invalid"
    with Session.begin() as s:
        user = s.scalars(select(WebUser).where(func.lower(WebUser.username) == clean_username.lower())).first()
        if user is None:
            return "no_user"
        other = s.scalars(select(WebUser).where(
            WebUser.discord_user_id == discord_user_id, WebUser.id != user.id
        )).first()
        if other is not None:
            return "discord_in_use"
        user.discord_user_id = discord_user_id
        if discord_name:
            user.discord_name = discord_name[:200]
        for req in s.scalars(select(DeviceResetRequest).where(
            DeviceResetRequest.discord_id == discord_user_id, DeviceResetRequest.status != "done"
        )):
            req.username = user.username
        return "linked"



def resolve_web_user_for_discord(discord_user_id: int, discord_name: str = "") -> str:
    """The website username linked to this Discord ID. If none is linked yet, auto-link an
    unlinked account whose saved Discord name matches exactly (only when it's unambiguous),
    so matching keeps working without manual linking. Returns '' if nothing matches."""
    if not discord_user_id:
        return ""
    with Session.begin() as s:
        u = s.scalars(select(WebUser).where(WebUser.discord_user_id == discord_user_id)).first()
        if u is not None:
            return u.username
        name = (discord_name or "").strip()
        if name:
            cands = list(s.scalars(select(WebUser).where(
                func.lower(WebUser.discord_name) == name.lower(),
                WebUser.discord_user_id == 0)))
            if len(cands) == 1:                      # unambiguous: safe to auto-link
                cands[0].discord_user_id = discord_user_id
                uname = cands[0].username
                for req in s.scalars(select(DeviceResetRequest).where(
                        DeviceResetRequest.discord_id == discord_user_id,
                        DeviceResetRequest.status != "done")):
                    req.username = uname
                return uname
    return ""


def get_web_user_by_id(uid: int):
    with Session() as s:
        u = s.get(WebUser, uid)
        if u is not None:
            s.expunge(u)
        return u


def web_user_exists_for_discord(discord_user_id: int) -> bool:
    with Session() as s:
        return (s.scalar(select(func.count()).select_from(WebUser)
                .where(WebUser.discord_user_id == discord_user_id)) or 0) > 0


def list_web_users(limit: int = 500) -> list:
    with Session() as s:
        return list(s.scalars(select(WebUser).order_by(WebUser.created_at.desc()).limit(limit)))


def delete_web_user(uid: int) -> None:
    with Session.begin() as s:
        u = s.get(WebUser, uid)
        if u:
            s.delete(u)


def list_videos(active_only: bool = False) -> list:
    with Session() as s:
        q = select(Video)
        if active_only:
            q = q.where(Video.active.is_(True))
        return list(s.scalars(q.order_by(Video.created_at.desc())))


def add_video(title: str, description: str, drive_id: str, thumb: str = "") -> int:
    with Session.begin() as s:
        v = Video(title=title[:200], description=(description or "")[:2000], drive_id=drive_id[:100],
                  thumb=(thumb or "")[:500])
        s.add(v)
        s.flush()
        return v.id


def update_video(vid: int, title: str, description: str, drive_id: str, thumb: str = "") -> None:
    with Session.begin() as s:
        v = s.get(Video, vid)
        if v:
            v.title = title[:200]
            v.description = (description or "")[:2000]
            v.drive_id = drive_id[:100]
            v.thumb = (thumb or "")[:500]


def toggle_video(vid: int) -> None:
    with Session.begin() as s:
        v = s.get(Video, vid)
        if v:
            v.active = not v.active


def delete_video(vid: int) -> None:
    with Session.begin() as s:
        v = s.get(Video, vid)
        if v:
            s.delete(v)


# ---------- resources (tutorials page pop-up) ----------
def list_resources(active_only: bool = False) -> list:
    with Session() as s:
        q = select(Resource)
        if active_only:
            q = q.where(Resource.active.is_(True))
        return list(s.scalars(q.order_by(Resource.created_at)))


def add_resource(name: str, url: str, description: str) -> int:
    with Session.begin() as s:
        r = Resource(name=name[:80], url=url[:500], description=(description or "")[:300])
        s.add(r)
        s.flush()
        return r.id


def update_resource(rid: int, name: str, url: str, description: str) -> None:
    with Session.begin() as s:
        r = s.get(Resource, rid)
        if r:
            r.name, r.url, r.description = name[:80], url[:500], (description or "")[:300]


def toggle_resource(rid: int) -> None:
    with Session.begin() as s:
        r = s.get(Resource, rid)
        if r:
            r.active = not r.active


def delete_resource(rid: int) -> None:
    with Session.begin() as s:
        r = s.get(Resource, rid)
        if r:
            s.delete(r)


# ---------- tutorial viewing (who is watching) ----------
def record_view_ping(username: str, discord_name: str, video_id: int, title: str, gap: int = 90) -> None:
    """Extend the member's open session for this video, or start a new one."""
    now = utcnow()
    with Session.begin() as s:
        row = s.scalars(select(VideoView).where(
            VideoView.username == username, VideoView.video_id == video_id,
            VideoView.last_seen >= now - dt.timedelta(seconds=gap))
            .order_by(VideoView.last_seen.desc()).limit(1)).first()
        if row is None:
            s.add(VideoView(username=username[:40], discord_name=(discord_name or "")[:200],
                            video_id=video_id, title=(title or "")[:200], started_at=now, last_seen=now))
            return
        row.seconds = (row.seconds or 0) + min(30, max(0, int((now - row.last_seen).total_seconds())))
        row.last_seen = now


def watching_now(window: int = 60) -> list:
    """Sessions that pinged within the last `window` seconds (one row per member)."""
    since = utcnow() - dt.timedelta(seconds=window)
    with Session() as s:
        rows = list(s.scalars(select(VideoView).where(VideoView.last_seen >= since)
                              .order_by(VideoView.last_seen.desc())))
    seen, out = set(), []
    for r in rows:
        if r.username not in seen:
            seen.add(r.username)
            out.append(r)
    return out


def recent_views(limit: int = 15) -> list:
    with Session() as s:
        return list(s.scalars(select(VideoView).order_by(VideoView.last_seen.desc()).limit(limit)))


def view_stats() -> dict:
    """Per-video session counts and unique viewers, plus totals."""
    with Session() as s:
        per = s.execute(select(VideoView.video_id, func.count(), func.count(func.distinct(VideoView.username)))
                        .group_by(VideoView.video_id)).all()
        total_seconds = s.scalar(select(func.coalesce(func.sum(VideoView.seconds), 0))) or 0
        viewers = s.scalar(select(func.count(func.distinct(VideoView.username)))) or 0
    return {"per_video": {v: {"views": c, "viewers": u} for v, c, u in per},
            "views": sum(c for _, c, _ in per), "viewers": viewers, "minutes": int(total_seconds // 60)}


# ---------- one device per member account ----------
# Members' device cookies belong to the old Render address, so on the new domain every locked
# account looks like a "new device". A lock made before this moment may move ONCE, on a password
# login, to the browser used on the new domain. (11:30 PM, 5 Dec 2026, Manila time.)
DEVICE_MOVE_CUTOFF = dt.datetime(2026, 12, 5, 15, 30)
DEVICE_MOVED_KEY = "device_moved_users"


def device_check(username: str, user_id: int, token_hash: str, label: str, mode: str,
                 user_created=None, allow_move: bool = False) -> str:
    """mode 'login': link this device if the account has none.  mode 'watch': link only if never linked.
    Returns 'ok' (same device), 'bound' (just linked), 'other' (locked to another device), 'reset' (owner reset it)."""
    import hmac as _hmac
    now = utcnow()
    with Session.begin() as s:
        d = s.scalars(select(MemberDevice).where(MemberDevice.username == username)).first()
        if d is not None and (d.user_id != user_id or (user_created and d.linked_at < user_created)):
            # leftover from a deleted account with the same name
            s.delete(d)
            s.flush()
            d = None
        if d is None or not d.token_hash:
            if d is not None and mode != "login":
                return "reset"
            if d is None:
                d = MemberDevice(username=username, user_id=user_id)
                s.add(d)
            d.token_hash, d.label, d.linked_at, d.last_seen = token_hash, (label or "")[:80], now, now
            return "bound"
        if _hmac.compare_digest(d.token_hash, token_hash):
            if (now - d.last_seen).total_seconds() > 60:
                d.last_seen = now
            return "ok"
        if allow_move and mode == "login" and d.linked_at and d.linked_at < DEVICE_MOVE_CUTOFF:
            import json as _json
            row = s.get(Setting, DEVICE_MOVED_KEY)
            try:
                moved = _json.loads(row.value) if row and row.value else []
            except Exception:
                moved = []
            if username not in moved:
                moved.append(username)
                if row is None:
                    s.add(Setting(key=DEVICE_MOVED_KEY, value=_json.dumps(moved)))
                else:
                    row.value = _json.dumps(moved)
                d.token_hash, d.label, d.linked_at, d.last_seen = token_hash, (label or "")[:80], now, now
                return "bound"
        d.blocked = (d.blocked or 0) + 1
        d.blocked_label, d.blocked_at = (label or "")[:80], now
        return "other"


def device_reset(username: str) -> None:
    """Clear the device lock and ALWAYS start the 17-hour reset cooldown.

    Keep a MemberDevice row even when the member had no linked device yet;
    otherwise there is nowhere to persist last_reset_at and the cooldown can
    be bypassed by redeeming another code.
    """
    username = (username or "").strip()[:40]
    if not username:
        return
    now = utcnow()
    with Session.begin() as s:
        d = s.scalars(select(MemberDevice).where(MemberDevice.username == username)).first()
        if d is None:
            d = MemberDevice(username=username, user_id=0, token_hash="", label="",
                             blocked=0, blocked_label="", blocked_at=None,
                             last_reset_at=now)
            s.add(d)
        else:
            d.token_hash, d.label, d.blocked, d.blocked_label, d.blocked_at = "", "", 0, "", None
            d.last_reset_at = now


def admin_device_reset(username: str) -> None:
    """Admin override: clear the device lock and remove cooldown, without starting a member cooldown."""
    username = (username or "").strip()[:40]
    if not username:
        return
    with Session.begin() as s:
        dev = s.scalars(select(MemberDevice).where(MemberDevice.username == username)).first()
        if dev is None:
            dev = MemberDevice(username=username, user_id=0, token_hash="", label="",
                              blocked=0, blocked_label="", blocked_at=None, last_reset_at=None)
            s.add(dev)
        else:
            dev.token_hash, dev.label, dev.blocked, dev.blocked_label, dev.blocked_at = "", "", 0, "", None
            dev.last_reset_at = None


def device_last_reset_at(username: str):
    """Return the timestamp of the latest successful reset for this member."""
    with Session() as s:
        d = s.scalars(select(MemberDevice).where(MemberDevice.username == username)).first()
        return d.last_reset_at if d is not None else None


def device_reset_cooldown_seconds(username: str, interval_hours: int = 17) -> int:
    """Seconds remaining before this account can be reset again."""
    with Session() as s:
        d = s.scalars(select(MemberDevice).where(MemberDevice.username == username)).first()
        if d is None or d.last_reset_at is None:
            return 0
        elapsed = (utcnow() - d.last_reset_at).total_seconds()
        return max(0, int(interval_hours * 3600 - elapsed))


def device_map() -> dict:
    with Session() as s:
        return {d.username: {"user_id": d.user_id, "linked": bool(d.token_hash), "label": d.label,
                             "linked_at": d.linked_at, "last_seen": d.last_seen, "blocked": d.blocked or 0,
                             "blocked_label": d.blocked_label, "blocked_at": d.blocked_at}
                for d in s.scalars(select(MemberDevice))}


def get_web_user_by_discord(discord_user_id: int):
    with Session() as s:
        return s.scalars(select(WebUser).where(WebUser.discord_user_id == discord_user_id)
                         .order_by(WebUser.created_at)).first()


def device_locked(username: str) -> bool:
    """True if this website account currently has a device linked (locked)."""
    with Session() as s:
        d = s.scalars(select(MemberDevice).where(MemberDevice.username == username)).first()
        return bool(d and d.token_hash)


# ---------- device-reset requests (Discord panel -> dashboard) ----------
def add_device_reset_request(guild_id: int, discord_id: int, discord_name: str, username: str = "", reason: str = "") -> int:
    """Create a pending request, or refresh the member's existing open one (no duplicates)."""
    with Session.begin() as s:
        r = s.scalars(select(DeviceResetRequest).where(DeviceResetRequest.discord_id == discord_id,
                                                        DeviceResetRequest.status != "done")).first()
        if r is None:
            r = DeviceResetRequest(guild_id=guild_id or 0, discord_id=discord_id,
                                   discord_name=(discord_name or "")[:200], username=(username or "")[:40],
                                   reason=" ".join((reason or "").split())[:500], status="pending", created_at=utcnow())
            s.add(r)
            s.flush()
        else:
            if discord_name:
                r.discord_name = discord_name[:200]
            if username:
                r.username = username[:40]
            r.reason = " ".join((reason or "").split())[:500]
            r.status = "pending"
            r.created_at = utcnow()
        return r.id


def list_device_reset_requests(limit: int = 100) -> list:
    with Session() as s:
        return list(s.scalars(select(DeviceResetRequest)
                              .order_by(DeviceResetRequest.created_at.desc()).limit(limit)))


def get_device_reset_request(rid: int):
    with Session() as s:
        return s.get(DeviceResetRequest, rid)


def set_device_reset_request_status(rid: int, status: str) -> None:
    with Session.begin() as s:
        r = s.get(DeviceResetRequest, rid)
        if r is not None:
            r.status = (status or "pending")[:16]


def mark_device_requests_done(discord_id: int) -> None:
    """Close any open requests from this member (e.g. after their device is reset)."""
    with Session.begin() as s:
        for r in s.scalars(select(DeviceResetRequest).where(DeviceResetRequest.discord_id == discord_id,
                                                            DeviceResetRequest.status != "done")):
            r.status = "done"


def delete_device_reset_request(rid: int) -> None:
    with Session.begin() as s:
        r = s.get(DeviceResetRequest, rid)
        if r is not None:
            s.delete(r)


# ---------- pending verifications (redeem -> admin approves) ----------
def record_member_trace(guild_id: int, user_id: int, username: str, display_name: str, avatar_url: str, event: str, account_created_at=None, server_joined_at=None) -> int:
    def naive(v):
        if v is None: return None
        if getattr(v, "tzinfo", None): return v.astimezone(dt.timezone.utc).replace(tzinfo=None)
        return v
    with Session.begin() as s:
        row=MemberTrace(guild_id=guild_id,user_id=user_id,username=(username or "")[:200],display_name=(display_name or "")[:200],avatar_url=(avatar_url or "")[:500],event=(event or "JOIN")[:32],account_created_at=naive(account_created_at),server_joined_at=naive(server_joined_at),event_at=utcnow())
        s.add(row);s.flush();return row.id


def list_member_trace(guild_id: int, limit: int = 500) -> list:
    with Session() as s:
        return list(s.scalars(select(MemberTrace).where(MemberTrace.guild_id==guild_id).order_by(MemberTrace.event_at.desc()).limit(max(1,min(limit,1000)))))




def save_consent_location(discord_user_id: int, username: str, latitude: float, longitude: float, accuracy_m: float) -> int:
    with Session.begin() as s:
        row = ConsentLocation(discord_user_id=discord_user_id, username=(username or "")[:40], latitude=float(latitude), longitude=float(longitude), accuracy_m=max(0.0, float(accuracy_m)), consented_at=utcnow())
        s.add(row); s.flush(); return row.id


def list_consent_locations(limit: int = 300) -> list:
    with Session() as s:
        return list(s.scalars(select(ConsentLocation).order_by(ConsentLocation.consented_at.desc()).limit(max(1, min(limit, 1000)))))

def record_verification_audit(guild_id: int, discord_id: int, username: str, display_name: str, avatar_url: str, status: str, code: str = "", details: str = "") -> int:
    with Session.begin() as s:
        row = VerificationAudit(guild_id=guild_id or 0, discord_id=discord_id or 0,
            username=(username or "")[:200], display_name=(display_name or "")[:200],
            avatar_url=(avatar_url or "")[:500], status=(status or "")[:32],
            code=(code or "")[:32], details=(details or "")[:4000], created_at=utcnow())
        s.add(row)
        s.flush()
        return row.id


def list_verification_audit(guild_id: int = 0, limit: int = 100) -> list:
    with Session() as s:
        q = select(VerificationAudit)
        if guild_id:
            q = q.where(VerificationAudit.guild_id == guild_id)
        return list(s.scalars(q.order_by(VerificationAudit.created_at.desc()).limit(limit)))


def add_pending_verification(guild_id: int, discord_id: int, discord_name: str, code: str) -> int:
    """Create (or refresh) a pending verification for this member in this community server."""
    with Session.begin() as s:
        r = s.scalars(select(PendingVerification).where(
            PendingVerification.guild_id == guild_id, PendingVerification.discord_id == discord_id,
            PendingVerification.status != "approved")).first()
        if r is None:
            r = PendingVerification(guild_id=guild_id or 0, discord_id=discord_id,
                                    discord_name=(discord_name or "")[:200], code=(code or "")[:32],
                                    status="pending", created_at=utcnow())
            s.add(r)
            s.flush()
        else:
            if discord_name:
                r.discord_name = discord_name[:200]
            r.code = (code or "")[:32]
            r.status = "pending"
            r.created_at = utcnow()
        return r.id


def list_pending_verifications(guild_id: int = 0, limit: int = 200) -> list:
    with Session() as s:
        q = select(PendingVerification).where(PendingVerification.status == "pending")
        if guild_id:
            q = q.where(PendingVerification.guild_id == guild_id)
        return list(s.scalars(q.order_by(PendingVerification.created_at.desc()).limit(limit)))


def get_pending_verification(pid: int):
    with Session() as s:
        return s.get(PendingVerification, pid)


def delete_pending_verification(pid: int) -> None:
    with Session.begin() as s:
        r = s.get(PendingVerification, pid)
        if r is not None:
            s.delete(r)


# ---------- lesson feedback ----------
def save_feedback(username: str, video_id: int, title: str, rating: int, comment: str | None) -> None:
    """rating: 1 helpful, -1 not helpful. comment None keeps the old comment."""
    now = utcnow()
    with Session.begin() as s:
        f = s.scalars(select(LessonFeedback).where(LessonFeedback.username == username,
                                                   LessonFeedback.video_id == video_id)).first()
        if f is None:
            f = LessonFeedback(username=username[:40], video_id=video_id, created_at=now)
            s.add(f)
        f.title, f.rating, f.updated_at = (title or "")[:200], rating, now
        if comment is not None:
            f.comment = comment[:500]


def get_feedback(username: str, video_id: int):
    with Session() as s:
        return s.scalars(select(LessonFeedback).where(LessonFeedback.username == username,
                                                      LessonFeedback.video_id == video_id)).first()


def list_feedback(limit: int = 60) -> list:
    with Session() as s:
        return list(s.scalars(select(LessonFeedback).order_by(LessonFeedback.updated_at.desc()).limit(limit)))


def feedback_counts() -> dict:
    with Session() as s:
        rows = s.execute(select(LessonFeedback.video_id, LessonFeedback.rating, func.count())
                         .group_by(LessonFeedback.video_id, LessonFeedback.rating)).all()
    out: dict = {}
    for vid, rating, n in rows:
        d = out.setdefault(vid, {"up": 0, "down": 0})
        d["up" if rating > 0 else "down"] += n
    return out


def delete_feedback(fid: int) -> None:
    with Session.begin() as s:
        f = s.get(LessonFeedback, fid)
        if f:
            s.delete(f)


# ---------- general feedback / concerns (website + Discord) ----------
def add_feedback(source: str, who: str, message: str, who_id: str = "", guild_id: int = 0,
                 category: str = "", contact: str = "", emailed: bool = False) -> int:
    with Session.begin() as s:
        f = Feedback(source=(source or "web")[:16], who=(who or "")[:120], who_id=(who_id or "")[:32],
                     guild_id=guild_id or 0, category=(category or "")[:40], message=(message or "")[:4000],
                     contact=(contact or "")[:254], emailed=bool(emailed), created_at=utcnow())
        s.add(f)
        s.flush()
        return f.id


def mark_feedback_emailed(fid: int, ok: bool = True) -> None:
    with Session.begin() as s:
        f = s.get(Feedback, fid)
        if f:
            f.emailed = bool(ok)


def list_general_feedback(limit: int = 100) -> list:
    with Session() as s:
        return list(s.scalars(select(Feedback).order_by(Feedback.created_at.desc()).limit(limit)))


def delete_general_feedback(fid: int) -> None:
    with Session.begin() as s:
        f = s.get(Feedback, fid)
        if f:
            s.delete(f)


# ---------- image generator (tutorials page) ----------
def log_image_gen(username: str, prompt: str, ratio: str, model: str, ok: bool) -> None:
    now = utcnow()
    with Session.begin() as s:
        s.add(ImageGen(username=username[:40], prompt=prompt[:600], ratio=ratio[:8], model=model[:40], ok=ok, created_at=now))
        s.execute(delete(ImageGen).where(ImageGen.created_at < now - dt.timedelta(days=90)))


def image_gens_since(username: str, hours: int = 24) -> int:
    """Images this member made (successfully) in the last N hours."""
    since = utcnow() - dt.timedelta(hours=hours)
    with Session() as s:
        return s.scalar(select(func.count()).select_from(ImageGen).where(
            ImageGen.username == username, ImageGen.ok.is_(True), ImageGen.created_at >= since)) or 0


def image_gen_stats() -> dict:
    now = utcnow()
    with Session() as s:
        def n(hours):
            return s.scalar(select(func.count()).select_from(ImageGen).where(
                ImageGen.ok.is_(True), ImageGen.created_at >= now - dt.timedelta(hours=hours))) or 0
        people = s.scalar(select(func.count(func.distinct(ImageGen.username))).where(
            ImageGen.ok.is_(True), ImageGen.created_at >= now - dt.timedelta(days=7))) or 0
        return {"day": n(24), "week": n(24 * 7), "people": people}


def recent_image_gens(limit: int = 15) -> list:
    with Session() as s:
        return list(s.scalars(select(ImageGen).order_by(ImageGen.created_at.desc()).limit(limit)))



# ---------- niches (dynamic, dashboard-managed) ----------
import re as _re


def _slug(label: str) -> str:
    s = _re.sub(r"[^a-z0-9]+", "-", (label or "").lower()).strip("-")
    return (s or "niche")[:40]


def seed_niches(defaults: dict) -> None:
    """On first run, fill the niches table from the built-in defaults."""
    with Session.begin() as s:
        if s.scalar(select(func.count()).select_from(Niche)):
            return
        for key, (label, emoji, *_rest) in defaults.items():
            s.add(Niche(key=key, label=label, emoji=emoji or ""))


def list_niches(active_only: bool = False) -> list:
    with Session() as s:
        q = select(Niche)
        if active_only:
            q = q.where(Niche.active.is_(True))
        return list(s.scalars(q.order_by(func.lower(Niche.label), Niche.key)))   # A to Z


def get_niche(key: str):
    with Session() as s:
        n = s.get(Niche, key)
        if n is not None:
            s.expunge(n)
        return n


def add_niche(label: str, emoji: str = "") -> str:
    base = _slug(label)
    with Session.begin() as s:
        key, i = base, 2
        while s.get(Niche, key) is not None:
            key = f"{base}-{i}"[:40]
            i += 1
        s.add(Niche(key=key, label=(label or key)[:60], emoji=(emoji or "")[:16]))
        return key


def update_niche(key: str, label: str = None, emoji: str = None, active: bool = None) -> None:
    with Session.begin() as s:
        n = s.get(Niche, key)
        if not n:
            return
        if label is not None:
            n.label = label[:60]
        if emoji is not None:
            n.emoji = emoji[:16]
        if active is not None:
            n.active = active


def delete_niche(key: str) -> None:
    with Session.begin() as s:
        n = s.get(Niche, key)
        if n:
            s.delete(n)
        for p in s.scalars(select(Prompt).where(Prompt.niche == key)):
            s.delete(p)


# ---------- prompts ----------
def list_prompts(niche: str, active_only: bool = False) -> list:
    with Session() as s:
        q = select(Prompt).where(Prompt.niche == niche)
        if active_only:
            q = q.where(Prompt.active.is_(True))
        return list(s.scalars(q.order_by(Prompt.id.desc())))


def prompt_counts() -> dict:
    with Session() as s:
        rows = s.execute(select(Prompt.niche, func.count(), func.sum(func.cast(Prompt.active, Integer)))
                         .group_by(Prompt.niche)).all()
    return {n: {"total": t, "active": int(a or 0)} for n, t, a in rows}


def add_prompt(niche: str, text: str) -> int:
    with Session.begin() as s:
        p = Prompt(niche=niche, text=text.strip())  # no length limit
        s.add(p)
        s.flush()
        return p.id


def update_prompt(prompt_id: int, text: str) -> None:
    with Session.begin() as s:
        p = s.get(Prompt, prompt_id)
        if p:
            p.text = text.strip()  # no length limit


def toggle_prompt(prompt_id: int) -> None:
    with Session.begin() as s:
        p = s.get(Prompt, prompt_id)
        if p:
            p.active = not p.active


def delete_prompt(prompt_id: int) -> None:
    with Session.begin() as s:
        p = s.get(Prompt, prompt_id)
        if p:
            s.delete(p)


def random_prompt(niche: str):
    import random
    rows = list_prompts(niche, active_only=True)
    return random.choice(rows) if rows else None


# ---------- warnings & member history ----------
def add_warning(guild_id: int, user_id: int, username: str, reason: str) -> int:
    with Session.begin() as s:
        w = Warning(guild_id=guild_id, user_id=user_id, username=(username or "")[:200], reason=(reason or "")[:500])
        s.add(w)
        s.flush()
        return w.id


def remove_warning(warn_id: int) -> None:
    with Session.begin() as s:
        w = s.get(Warning, warn_id)
        if w:
            w.active = False


def list_warnings(guild_id: int, user_id: int) -> list:
    with Session() as s:
        return list(s.scalars(select(Warning).where(
            Warning.guild_id == guild_id, Warning.user_id == user_id)
            .order_by(Warning.created_at.desc())))


def warning_count(guild_id: int, user_id: int) -> int:
    with Session() as s:
        return s.scalar(select(func.count()).select_from(Warning).where(
            Warning.guild_id == guild_id, Warning.user_id == user_id, Warning.active.is_(True))) or 0


def record_name(user_id: int, kind: str, name: str, guild_id: int = 0, when=None) -> None:
    """Note the name a member is using now. Adds a history row only when it changed."""
    name = (name or "").strip()
    if not user_id or not name:
        return
    when = when or utcnow()
    with Session.begin() as s:
        latest = s.scalars(select(NameRecord).where(
            NameRecord.user_id == user_id, NameRecord.kind == kind, NameRecord.guild_id == (guild_id or 0))
            .order_by(NameRecord.first_seen.desc(), NameRecord.id.desc()).limit(1)).first()
        if latest is not None and latest.name == name[:200]:
            if when > latest.last_seen:
                latest.last_seen = when
            return
        s.add(NameRecord(user_id=user_id, kind=kind, name=name[:200], guild_id=guild_id or 0,
                         first_seen=when, last_seen=when))


def name_seed_from_existing() -> int:
    """One-time backfill: build name history from every timestamped name the bot already recorded."""
    with Session() as s:
        if (s.scalar(select(func.count()).select_from(NameRecord)) or 0) > 0:
            return 0
        rows = []
        for jr in s.scalars(select(JoinRequest)):
            rows.append((jr.joined_at, jr.user_id, (jr.username or "").strip()))
        for ul in s.scalars(select(UsageLog).order_by(UsageLog.id).limit(40000)):
            rows.append((ul.ts, ul.user_id, (ul.username or "").strip()))
        PL = globals().get("PromptLog")          # may not exist if the prompt-log update isn't applied
        if PL is not None:
            for pl in s.scalars(select(PL)):
                rows.append((pl.created_at, pl.user_id, (pl.username or "").strip()))
        for m in s.scalars(select(Member)):
            rows.append((m.requested_at, m.user_id, (m.username or "").strip()))
    far = dt.datetime(1970, 1, 1)
    rows = [(t or far, u, n) for (t, u, n) in rows if u and n]
    rows.sort(key=lambda r: (r[1], r[0]))
    out, cur_user, last_name, cur = [], None, None, None
    for ts, uid, nm in rows:
        if uid != cur_user:
            cur_user, last_name, cur = uid, None, None
        if nm == last_name:
            if cur is not None and ts > cur.last_seen:
                cur.last_seen = ts
            continue
        cur = NameRecord(user_id=uid, kind="username", name=nm[:200], guild_id=0, first_seen=ts, last_seen=ts)
        out.append(cur)
        last_name = nm
    with Session.begin() as s:
        for r in out:
            s.add(r)
    set_setting("name_seeded", "1")
    return len(out)


def name_overview(q: str = "", limit: int = 80) -> list:
    """Members and every name they've used, the most recently changed first; q filters by name or Discord ID."""
    q = (q or "").strip()
    with Session() as s:
        order = s.execute(select(NameRecord.user_id, func.max(NameRecord.last_seen).label("m"))
                          .group_by(NameRecord.user_id).order_by(func.max(NameRecord.last_seen).desc())).all()
        uids = [u for (u, _m) in order]
        if q:
            if q.isdigit():
                uids = [u for u in uids if q in str(u)]
            else:
                hit = set(s.scalars(select(NameRecord.user_id).where(func.lower(NameRecord.name).like(f"%{q.lower()}%"))))
                uids = [u for u in uids if u in hit]
        uids = uids[:max(1, min(500, limit))]
        recs = list(s.scalars(select(NameRecord).where(NameRecord.user_id.in_(uids)))) if uids else []
    by = {}
    for r in recs:
        by.setdefault(r.user_id, []).append(r)
    out = []
    for uid in uids:
        rs = sorted(by.get(uid, []), key=lambda r: (r.first_seen, r.id))
        latest = {}
        for r in rs:
            latest[r.kind] = r.name
        out.append({"user_id": uid, "username": latest.get("username", ""), "display": latest.get("display", ""),
                    "nick": latest.get("nick", ""), "count": len(rs), "last": max((r.last_seen for r in rs), default=None),
                    "history": [{"kind": r.kind, "name": r.name, "first": r.first_seen, "last": r.last_seen} for r in rs]})
    return out


def name_record_total() -> int:
    with Session() as s:
        return s.scalar(select(func.count()).select_from(NameRecord)) or 0


def name_user_total() -> int:
    with Session() as s:
        return s.scalar(select(func.count(func.distinct(NameRecord.user_id)))) or 0


def log_link_block(guild_id: int, user_id: int, username: str, content: str, channel_id: int, channel_name: str) -> None:
    with Session.begin() as s:
        s.add(LinkBlock(guild_id=guild_id, user_id=user_id, username=(username or "")[:200],
                        content=(content or "")[:4000], channel_id=channel_id or 0, channel_name=(channel_name or "")[:120]))


def link_blocks(limit: int = 200, guild_id: int | None = None):
    with Session() as s:
        q = select(LinkBlock).order_by(LinkBlock.id.desc()).limit(max(1, min(1000, limit)))
        if guild_id is not None:
            q = q.where(LinkBlock.guild_id == guild_id)
        return list(s.scalars(q))


def link_block_total() -> int:
    with Session() as s:
        return s.scalar(select(func.count()).select_from(LinkBlock)) or 0


def log_deleted_msg(guild_id: int, user_id: int, username: str, content: str, channel_id: int,
                    channel_name: str, sent_at=None) -> None:
    with Session.begin() as s:
        s.add(DeletedMsg(guild_id=guild_id, user_id=user_id, username=(username or "")[:200],
                         content=(content or "")[:4000], channel_id=channel_id or 0,
                         channel_name=(channel_name or "")[:120], sent_at=sent_at))


def deleted_msgs(limit: int = 200, guild_id: int | None = None):
    with Session() as s:
        q = select(DeletedMsg).order_by(DeletedMsg.id.desc()).limit(max(1, min(1000, limit)))
        if guild_id is not None:
            q = q.where(DeletedMsg.guild_id == guild_id)
        return list(s.scalars(q))


def deleted_msg_total() -> int:
    with Session() as s:
        return s.scalar(select(func.count()).select_from(DeletedMsg)) or 0


def add_ping_sample(ping) -> None:
    with Session.begin() as s:
        s.add(PingSample(ping=(int(ping) if ping is not None else None)))


def ping_samples(hours: int = 6, limit: int = 400):
    """Return [(ts, ping), ...] within the last `hours`, oldest first."""
    since = utcnow() - dt.timedelta(hours=max(1, hours))
    with Session() as s:
        rows = s.scalars(select(PingSample).where(PingSample.ts >= since)
                         .order_by(PingSample.ts.asc()).limit(max(1, min(2000, limit))))
        return [(r.ts, r.ping) for r in rows]


def prune_ping_samples(keep_hours: int = 48) -> None:
    cutoff = utcnow() - dt.timedelta(hours=keep_hours)
    with Session.begin() as s:
        s.execute(delete(PingSample).where(PingSample.ts < cutoff))


def member_joins(guild_id: int, user_id: int) -> list:
    with Session() as s:
        return list(s.scalars(select(JoinRequest).where(
            JoinRequest.guild_id == guild_id, JoinRequest.user_id == user_id)
            .order_by(JoinRequest.joined_at.desc())))


def member_devices(guild_id: int, user_id: int) -> list:
    with Session() as s:
        return list(s.scalars(select(DeviceCheck).where(
            DeviceCheck.guild_id == guild_id, DeviceCheck.user_id == user_id)
            .order_by(DeviceCheck.created_at.desc())))


def find_members(guild_id: int, query: str, limit: int = 40) -> list[dict]:
    """Distinct members seen in join records, newest first, optionally filtered by name or id."""
    q = (query or "").strip().lower()
    with Session() as s:
        rows = s.scalars(select(JoinRequest).where(JoinRequest.guild_id == guild_id)
                         .order_by(JoinRequest.joined_at.desc())).all()
    out, seen = [], set()
    for r in rows:
        if r.user_id in seen:
            continue
        if q and q not in (r.username or "").lower() and q not in str(r.user_id):
            continue
        seen.add(r.user_id)
        out.append({"user_id": r.user_id, "username": r.username, "joined_at": r.joined_at, "status": r.status})
        if len(out) >= limit:
            break
    return out


# ---------- join gate ----------
def add_join(guild_id: int, user_id: int, username: str, avatar_url: str,
             account_created, flags: str, status: str) -> int:
    with Session.begin() as s:
        row = JoinRequest(guild_id=guild_id, user_id=user_id, username=(username or "")[:200],
                          avatar_url=(avatar_url or "")[:500], account_created=account_created,
                          flags=(flags or "")[:300], status=status)
        s.add(row)
        s.flush()
        return row.id


def get_join(join_id: int):
    with Session() as s:
        return s.get(JoinRequest, join_id)


def set_join_status(join_id: int, status: str) -> None:
    with Session.begin() as s:
        row = s.get(JoinRequest, join_id)
        if row:
            row.status = status
            row.decided_at = utcnow()


def save_deny_reason(join_id: int, reason: str, dm: bool) -> None:
    with Session.begin() as s:
        row = s.get(DenyReason, join_id)
        if row is None:
            row = DenyReason(join_id=join_id)
            s.add(row)
        row.reason, row.dm = reason or "", 1 if dm else 0


def set_discord_member_banned(guild_id: int, user_id: int, banned: bool = True) -> None:
    with Session.begin() as s:
        rows = list(s.scalars(select(JoinRequest).where(JoinRequest.guild_id==int(guild_id), JoinRequest.user_id==int(user_id))))
        if rows:
            for row in rows:
                row.status = "banned" if banned else "approved"
                row.decided_at = utcnow()
        else:
            s.add(JoinRequest(guild_id=int(guild_id), user_id=int(user_id), username=str(user_id),
                              status="banned" if banned else "approved", joined_at=utcnow(), decided_at=utcnow()))


def discord_user_is_banned(discord_user_id: int) -> bool:
    if not discord_user_id:
        return False
    with Session() as s:
        return s.scalar(select(func.count()).select_from(JoinRequest).where(
            JoinRequest.user_id == int(discord_user_id), JoinRequest.status == "banned"
        )) > 0


def decided_joins(status: str, limit: int = 300) -> list:
    """Join requests with this status (denied, banned...), newest decision first."""
    with Session() as s:
        q = (select(JoinRequest).where(JoinRequest.status == status)
             .order_by(JoinRequest.decided_at.desc(), JoinRequest.id.desc()).limit(limit))
        return list(s.scalars(q))


def deny_reasons(ids) -> dict:
    """{join_id: {"text": reason, "dm": told them by DM}} for these join requests."""
    ids = list(ids)
    if not ids:
        return {}
    with Session() as s:
        rows = s.scalars(select(DenyReason).where(DenyReason.join_id.in_(ids)))
        return {r.join_id: {"text": r.reason or "", "dm": bool(r.dm)} for r in rows}


def mark_join_left(guild_id: int, user_id: int) -> list:
    """Pending requests of someone who left become "left". Returns their ids."""
    ids = []
    with Session.begin() as s:
        rows = s.scalars(select(JoinRequest).where(
            JoinRequest.guild_id == guild_id, JoinRequest.user_id == user_id,
            JoinRequest.status == "pending"))
        for row in rows:
            row.status = "left"
            row.decided_at = utcnow()
            ids.append(row.id)
    return ids


def was_approved_before(guild_id: int, user_id: int) -> bool:
    with Session() as s:
        return s.scalar(select(func.count()).select_from(JoinRequest).where(
            JoinRequest.guild_id == guild_id, JoinRequest.user_id == user_id,
            JoinRequest.status == "approved")) > 0


def list_joins(guild_id: int | None = None, pending: bool = False, limit: int = 100) -> list:
    with Session() as s:
        q = select(JoinRequest)
        if guild_id is not None:
            q = q.where(JoinRequest.guild_id == guild_id)
        if pending:
            q = q.where(JoinRequest.status == "pending")
        q = q.order_by(JoinRequest.joined_at.desc()).limit(limit)
        return list(s.scalars(q))


# ---------- upload reports ----------
UPLOAD_KINDS = ("default", "yt", "fb", "schedule", "fx")


def get_upload_channels(guild_id: int) -> dict:
    with Session() as s:
        row = s.get(UploadChannel, guild_id)
        return {k: (getattr(row, f"{k}_ch") if row else None) for k in UPLOAD_KINDS}


def set_upload_channels(guild_id: int, channels: dict) -> None:
    with Session.begin() as s:
        row = s.get(UploadChannel, guild_id)
        if row is None:
            row = UploadChannel(guild_id=guild_id)
            s.add(row)
        for k in UPLOAD_KINDS:
            v = channels.get(k)
            setattr(row, f"{k}_ch", int(v) if v else None)


def get_setting(key: str, default: str = "") -> str:
    with Session() as s:
        row = s.get(Setting, key)
        return row.value if row else default


def set_setting(key: str, value) -> None:
    with Session.begin() as s:
        row = s.get(Setting, key)
        if row is None:
            s.add(Setting(key=key, value=str(value)))
        else:
            row.value = str(value)


# ---------- dashboard ----------

def record_invite_use(guild_id: int, inviter_id: int, inviter_name: str, invite_code: str = "", amount: int = 1) -> None:
    with Session.begin() as s:
        row = s.scalar(select(InviteStat).where(
            InviteStat.guild_id == guild_id, InviteStat.inviter_id == inviter_id
        ).limit(1))
        if row is None:
            row = InviteStat(guild_id=guild_id, inviter_id=inviter_id,
                             inviter_name=(inviter_name or str(inviter_id))[:200], total=0)
            s.add(row)
        row.inviter_name = (inviter_name or str(inviter_id))[:200]
        row.invite_code = (invite_code or "")[:32]
        row.total = int(row.total or 0) + max(1, int(amount))
        row.updated_at = utcnow()


def top_inviters(guild_id: int, limit: int = 10) -> list[dict]:
    with Session() as s:
        rows = s.scalars(select(InviteStat).where(InviteStat.guild_id == guild_id)
                         .order_by(InviteStat.total.desc(), InviteStat.updated_at.asc())
                         .limit(max(1, min(int(limit), 50)))).all()
        return [{"inviter_id": int(r.inviter_id), "inviter_name": r.inviter_name,
                 "total": int(r.total or 0)} for r in rows]


def public_stats() -> dict:
    """Safe aggregate numbers for the public landing page (no names or IDs)."""
    with Session() as s:
        servers = s.scalar(select(func.count()).select_from(Server)) or 0
        members = s.scalar(select(func.count(func.distinct(JoinRequest.user_id)))) or 0
        banned = s.scalar(select(func.count(func.distinct(JoinRequest.user_id)))
                          .where(JoinRequest.status == "banned")) or 0
        approved = s.scalar(select(func.count()).select_from(Registration)
                            .where(Registration.status == "approved")) or 0
        prompts_available = s.scalar(select(func.count()).select_from(Prompt)
                                     .where(Prompt.active.is_(True))) or 0
        prompts_sent = s.scalar(select(func.count()).select_from(PromptUse)) or 0
    return {"servers": servers, "members": members, "banned": banned, "approved": approved,
            "prompts_available": prompts_available, "prompts_sent": prompts_sent}


def overview() -> dict:
    since = utcnow() - dt.timedelta(hours=24)
    with Session() as s:
        servers = list(s.scalars(select(Server).order_by(Server.added_at)))
        members = list(s.scalars(select(Member).order_by(Member.requested_at.desc())))
        gen24 = s.scalar(
            select(func.count()).select_from(UsageLog).where(UsageLog.ts >= since, UsageLog.status == "ok")
        ) or 0
        jobs = s.scalar(select(func.count()).select_from(Job)) or 0
        regs_total = s.scalar(select(func.count()).select_from(Registration).where(Registration.status == "approved")) or 0
        regs_pending = s.scalar(select(func.count()).select_from(Registration).where(Registration.status == "pending")) or 0
    return {"servers": servers, "members": members, "gen24": gen24, "jobs": jobs,
            "regs_total": regs_total, "regs_pending": regs_pending}


class DeviceLog(Base):
    """Consent-based browser diagnostics; never stores request bodies or credentials."""
    __tablename__ = "device_logs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)
    platform: Mapped[str] = mapped_column(String(20), default="unknown")
    browser: Mapped[str] = mapped_column(String(80), default="")
    device: Mapped[str] = mapped_column(String(120), default="")
    event_type: Mapped[str] = mapped_column(String(40), default="error")
    message: Mapped[str] = mapped_column(Text, default="")
    page: Mapped[str] = mapped_column(String(200), default="")
    user_agent: Mapped[str] = mapped_column(String(500), default="")
    ip_address: Mapped[str] = mapped_column(String(64), default="")


def add_device_log(platform, browser, device, event_type, message, page, user_agent, ip_address=""):
    with Session.begin() as s:
        s.add(DeviceLog(platform=(platform or "unknown")[:20], browser=(browser or "")[:80], device=(device or "")[:120], event_type=(event_type or "error")[:40], message=(message or "")[:2000], page=(page or "")[:200], user_agent=(user_agent or "")[:500], ip_address=(ip_address or "")[:64]))




def migrate_device_log_ip_column() -> None:
    from sqlalchemy import inspect, text
    inspector = inspect(engine)
    if "device_logs" not in inspector.get_table_names():
        return
    existing = {c["name"] for c in inspector.get_columns("device_logs")}
    if "ip_address" not in existing:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE device_logs ADD COLUMN ip_address VARCHAR(64) NOT NULL DEFAULT ''"))


migrate_device_log_ip_column()

def list_device_logs(limit=300):
    with Session() as s:
        q = select(DeviceLog).order_by(DeviceLog.created_at.desc()).limit(max(1, min(1000, limit)))
        return list(s.scalars(q))


class AndroidLogcatEntry(Base):
    """Opt-in Android Logcat lines sent by a paired companion app."""
    __tablename__ = "android_logcat_entries"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)
    device_id: Mapped[str] = mapped_column(String(100), default="", index=True)
    device_name: Mapped[str] = mapped_column(String(160), default="")
    app_version: Mapped[str] = mapped_column(String(40), default="")
    priority: Mapped[str] = mapped_column(String(12), default="I", index=True)
    tag: Mapped[str] = mapped_column(String(120), default="")
    message: Mapped[str] = mapped_column(Text, default="")


def add_android_logcat_entries(entries):
    with Session.begin() as s:
        for item in entries[:100]:
            s.add(AndroidLogcatEntry(
                device_id=str(item.get("device_id", ""))[:100],
                device_name=str(item.get("device_name", ""))[:160],
                app_version=str(item.get("app_version", ""))[:40],
                priority=str(item.get("priority", "I"))[:12],
                tag=str(item.get("tag", ""))[:120],
                message=str(item.get("message", ""))[:4000],
            ))


def list_android_logcat_entries(limit=300):
    with Session() as s:
        q = select(AndroidLogcatEntry).order_by(AndroidLogcatEntry.created_at.desc()).limit(max(1, min(1000, limit)))
        return list(s.scalars(q))

 
def migrate_device_reset_reason_column() -> None:
    from sqlalchemy import inspect, text
    inspector = inspect(engine)
    if "device_reset_requests" not in inspector.get_table_names():
        return
    existing = {c["name"] for c in inspector.get_columns("device_reset_requests")}
    if "reason" not in existing:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE device_reset_requests ADD COLUMN reason VARCHAR(500) NOT NULL DEFAULT ''"))


migrate_device_reset_reason_column()

def migrate_member_device_reset_time_column() -> None:
    from sqlalchemy import inspect, text
    inspector = inspect(engine)
    if "member_devices" not in inspector.get_table_names():
        return
    existing = {col["name"] for col in inspector.get_columns("member_devices")}
    if "last_reset_at" not in existing:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE member_devices ADD COLUMN last_reset_at TIMESTAMP NULL"))


migrate_member_device_reset_time_column()
