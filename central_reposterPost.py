import json
import logging
import os
import time
from collections import defaultdict
from pathlib import Path

from atproto import Client

# ============================================================
# EYESCANDY CENTRAL REPOSTER
#
# FLOW:
# 1. Log in to EyesCandy once.
# 2. Collect routing replies and resolve all original media posts.
# 3. Group repost jobs by destination account.
# 4. Log in to each destination account ONCE per run.
# 5. Scan each destination's recent feed once for existing reposts.
# 6. Process all reposts for that destination.
#
# Failed destinations are not logged into repeatedly in the same run.
# Successful reply/target combinations are saved separately, so a failed
# destination can be retried on the next run without repeating successes.
# ============================================================

STATE_FILE = Path("state.json")
FEED_PAGE_SIZE = 100
MAX_FEED_PAGES = 20
MAX_TARGET_FEED_PAGES = 3
MAX_STORED_REPLY_URIS = 5000
REQUEST_DELAY_SECONDS = 0.35

ROUTES = [
    ("⚪", "BLONDE", "BlondeHeaven"),
    ("🔴", "REDHEAD", "RedheadHeaven"),
    ("🟣", "SAPPHIC", "SapphicHeaven"),
    ("🔵", "HOTTIES", "HottiesHeaven"),
    ("🟢", "BOOTY", "BootyBoobs"),
]
BLACK_AND_WHITES = ("🖤🤍", "🤍🖤", "BLACKANDWHITES", "BlackandWhites")


def setup_logging():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(message)s",
    )


def required_env(name):
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing GitHub Secret/environment variable: {name}")
    return value


def load_state():
    default = {"processed_reply_uris": [], "completed_targets": {}}
    if not STATE_FILE.exists():
        return default

    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("state root is not an object")
        if not isinstance(data.get("processed_reply_uris"), list):
            data["processed_reply_uris"] = []
        if not isinstance(data.get("completed_targets"), dict):
            data["completed_targets"] = {}
        return data
    except Exception as exc:
        raise RuntimeError(f"Could not read {STATE_FILE}: {exc}") from exc


def save_state(state):
    processed = list(dict.fromkeys(state.get("processed_reply_uris", [])))
    state["processed_reply_uris"] = processed[-MAX_STORED_REPLY_URIS:]
    processed_set = set(state["processed_reply_uris"])

    # Keep partial target progress only for replies not yet fully completed.
    state["completed_targets"] = {
        uri: sorted(set(prefixes))
        for uri, prefixes in state.get("completed_targets", {}).items()
        if uri not in processed_set
    }

    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def login(prefix):
    """Create one authenticated client. Called once per account per run."""
    handle = required_env(f"{prefix}_USERNAME")
    password = required_env(f"{prefix}_PASSWORD")
    client = Client()
    client.login(handle, password)
    logging.info("Logged in once: %s", handle)
    return client, handle


def record_value(record, key, default=None):
    if isinstance(record, dict):
        return record.get(key, default)
    return getattr(record, key, default)


def has_media(post):
    """Accept image/video posts, including recordWithMedia embeds."""
    embed = getattr(post, "embed", None)
    if embed is None:
        return False

    kind = getattr(embed, "py_type", "") or getattr(embed, "$type", "")
    if "images" in kind or "video" in kind:
        return True
    if getattr(embed, "images", None) or getattr(embed, "video", None):
        return True

    media = getattr(embed, "media", None)
    if media is not None:
        media_kind = getattr(media, "py_type", "") or getattr(media, "$type", "")
        if "images" in media_kind or "video" in media_kind:
            return True
        if getattr(media, "images", None) or getattr(media, "video", None):
            return True

    return False


def is_reply(record):
    return record_value(record, "reply") is not None


def get_reply_root_uri(record):
    reply_ref = record_value(record, "reply")
    root = record_value(reply_ref, "root")
    return record_value(root, "uri")


def get_reply_targets(text):
    targets = []
    for emoji, prefix, display_name in ROUTES:
        if emoji in text:
            targets.append((prefix, display_name))

    if BLACK_AND_WHITES[0] in text or BLACK_AND_WHITES[1] in text:
        targets.append((BLACK_AND_WHITES[2], BLACK_AND_WHITES[3]))

    return list(dict.fromkeys(targets))


def get_original_post(eyes_client, parent_uri):
    response = eyes_client.get_posts(uris=[parent_uri])
    posts = getattr(response, "posts", None) or []
    if not posts:
        logging.warning("Original post not found: %s", parent_uri)
        return None

    post = posts[0]
    if is_reply(post.record):
        logging.info("Skipping parent because it is itself a reply: %s", parent_uri)
        return None

    if not has_media(post):
        logging.info("Skipping non-media parent post: %s", parent_uri)
        return None

    return post


def collect_new_replies(eyes_client, eyes_handle, processed):
    """Collect routing replies only. No destination account is logged in here."""
    new_replies = []
    cursor = None

    for _ in range(MAX_FEED_PAGES):
        response = eyes_client.get_author_feed(
            actor=eyes_handle,
            limit=FEED_PAGE_SIZE,
            cursor=cursor,
        )
        feed = getattr(response, "feed", None) or []
        if not feed:
            break

        for item in feed:
            post = getattr(item, "post", None)
            if not post:
                continue

            author = getattr(post, "author", None)
            author_handle = getattr(author, "handle", "")
            if author_handle.lower() != eyes_handle.lower():
                continue
            if not is_reply(post.record) or post.uri in processed:
                continue

            reply_text = record_value(post.record, "text", "") or ""
            targets = get_reply_targets(reply_text)
            if not targets:
                processed.add(post.uri)
                continue

            root_uri = get_reply_root_uri(post.record)
            if not root_uri:
                logging.warning("Reply has no root URI; marking checked: %s", post.uri)
                processed.add(post.uri)
                continue

            new_replies.append((post, root_uri, targets))

        cursor = getattr(response, "cursor", None)
        if not cursor or len(feed) < FEED_PAGE_SIZE:
            break
        time.sleep(REQUEST_DELAY_SECONDS)

    return new_replies


def collect_originals_and_jobs(eyes_client, new_replies, completed_targets):
    """
    Resolve every original before destination logins.
    jobs[prefix][original_uri] groups identical reposts for that account.
    """
    jobs = defaultdict(dict)
    reply_targets = {}
    invalid_replies = set()

    logging.info("Resolving original posts before destination logins...")

    for reply_post, root_uri, targets in new_replies:
        logging.info("Reply detected: %s | targets=%s", reply_post.uri, targets)

        already_done = set(completed_targets.get(reply_post.uri, []))
        pending_targets = [
            (prefix, name) for prefix, name in targets
            if prefix not in already_done
        ]

        if not pending_targets:
            reply_targets[reply_post.uri] = {prefix for prefix, _ in targets}
            continue

        original_post = get_original_post(eyes_client, root_uri)
        if original_post is None:
            invalid_replies.add(reply_post.uri)
            continue

        reply_targets[reply_post.uri] = {prefix for prefix, _ in targets}

        for prefix, display_name in pending_targets:
            entry = jobs[prefix].setdefault(
                original_post.uri,
                {
                    "post": original_post,
                    "display_name": display_name,
                    "reply_uris": set(),
                },
            )
            entry["reply_uris"].add(reply_post.uri)

    return jobs, reply_targets, invalid_replies


def get_existing_reposts(target_client, target_handle):
    """Scan recent target feed once, instead of once for every repost."""
    existing = set()
    cursor = None

    for _ in range(MAX_TARGET_FEED_PAGES):
        response = target_client.get_author_feed(
            actor=target_handle,
            limit=100,
            cursor=cursor,
        )
        feed = getattr(response, "feed", None) or []

        for item in feed:
            reason = getattr(item, "reason", None)
            reason_type = ""
            if reason:
                reason_type = (
                    getattr(reason, "py_type", "")
                    or getattr(reason, "$type", "")
                )

            if reason and "repost" in reason_type.lower():
                item_post = getattr(item, "post", None)
                original_uri = getattr(item_post, "uri", None) if item_post else None
                if original_uri:
                    existing.add(original_uri)

        cursor = getattr(response, "cursor", None)
        if not cursor or len(feed) < 100:
            break
        time.sleep(REQUEST_DELAY_SECONDS)

    logging.info(
        "Existing recent reposts found for %s: %d",
        target_handle,
        len(existing),
    )
    return existing


def process_target(prefix, target_jobs):
    """One login for this target, then process its entire collected batch."""
    if not target_jobs:
        return set()

    display_name = next(iter(target_jobs.values()))["display_name"]
    logging.info(
        "Starting destination batch: %s | unique posts=%d",
        display_name,
        len(target_jobs),
    )

    try:
        target_client, target_handle = login(prefix)
    except Exception:
        logging.exception(
            "Login failed for %s. No more login attempts for this account in this run.",
            display_name,
        )
        return set()

    try:
        existing_reposts = get_existing_reposts(target_client, target_handle)
    except Exception:
        logging.exception(
            "Could not scan recent feed for %s. Skipping this account to avoid duplicates.",
            display_name,
        )
        return set()

    completed_reply_uris = set()

    for original_uri, entry in target_jobs.items():
        original_post = entry["post"]
        try:
            if original_uri in existing_reposts:
                logging.info("Already reposted on %s: %s", display_name, original_uri)
            else:
                target_client.repost(original_uri, original_post.cid)
                logging.info("REPOST SUCCESS -> %s | %s", display_name, original_uri)
                existing_reposts.add(original_uri)
                time.sleep(REQUEST_DELAY_SECONDS)

            completed_reply_uris.update(entry["reply_uris"])

        except Exception:
            logging.exception(
                "Failed repost to %s | original=%s",
                display_name,
                original_uri,
            )

    return completed_reply_uris


def main():
    setup_logging()
    state = load_state()
    processed = set(state.get("processed_reply_uris", []))
    completed_targets = state.get("completed_targets", {})

    # PHASE 1: one EyesCandy login and collect all new commands.
    eyes_client, eyes_handle = login("EYESCANDY")
    logging.info("Collecting routing replies from %s", eyes_handle)

    new_replies = collect_new_replies(eyes_client, eyes_handle, processed)
    logging.info("New routing replies found: %d", len(new_replies))

    # PHASE 2: resolve originals and prepare all target batches.
    jobs, reply_targets, invalid_replies = collect_originals_and_jobs(
        eyes_client,
        new_replies,
        completed_targets,
    )
    processed.update(invalid_replies)

    total_jobs = sum(len(account_jobs) for account_jobs in jobs.values())
    logging.info(
        "Collection complete: %d destination accounts, %d unique repost jobs. "
        "Destination logins start now.",
        len(jobs),
        total_jobs,
    )

    # PHASE 3: one login per destination account, regardless of post count.
    for prefix, target_jobs in jobs.items():
        successful_replies = process_target(prefix, target_jobs)

        for reply_uri in successful_replies:
            completed_targets.setdefault(reply_uri, [])
            if prefix not in completed_targets[reply_uri]:
                completed_targets[reply_uri].append(prefix)

    # A reply is complete only after every requested destination has succeeded.
    for reply_post, _root_uri, targets in new_replies:
        requested = {prefix for prefix, _name in targets}
        done = set(completed_targets.get(reply_post.uri, []))
        if requested.issubset(done):
            processed.add(reply_post.uri)

    state["processed_reply_uris"] = list(processed)
    state["completed_targets"] = completed_targets
    save_state(state)

    pending = sum(1 for reply_uri in reply_targets if reply_uri not in processed)
    logging.info(
        "Finished. Stored processed replies: %d | pending replies: %d",
        len(processed),
        pending,
    )


if __name__ == "__main__":
    main()
