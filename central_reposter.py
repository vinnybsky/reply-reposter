import json
import logging
import os
import time
from pathlib import Path

from atproto import Client

# ============================================================
# EYESCANDY CENTRAL REPOSTER
#
# EyesCandy replies with routing emojis. The script reposts the
# DIRECT PARENT POST (not the reply) to the selected accounts.
#
# Commands:
#   ⚪  BlondeHeaven
#   🔴  RedheadHeaven
#   🟣  SapphicHeaven
#   🔵  HottiesHeaven
#   🟢  BootyBoobs
#   🖤🤍 or 🤍🖤  BlackandWhites
#
# GitHub Actions is started manually by cron-job.org via
# workflow_dispatch. There is intentionally no GitHub schedule.
# ============================================================

STATE_FILE = Path("state.json")
FEED_PAGE_SIZE = 100
MAX_FEED_PAGES = 20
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
    if not STATE_FILE.exists():
        return {"processed_reply_uris": []}
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("state root is not an object")
        data.setdefault("processed_reply_uris", [])
        return data
    except Exception as exc:
        raise RuntimeError(f"Could not read {STATE_FILE}: {exc}") from exc


def save_state(state):
    uris = list(dict.fromkeys(state.get("processed_reply_uris", [])))
    state["processed_reply_uris"] = uris[-MAX_STORED_REPLY_URIS:]
    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def login(prefix):
    handle = required_env(f"{prefix}_USERNAME")
    password = required_env(f"{prefix}_PASSWORD")
    client = Client()
    client.login(handle, password)
    logging.info("Logged in: %s", handle)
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

    if getattr(embed, "images", None):
        return True
    if getattr(embed, "video", None):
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

    # Preserve order, remove any accidental duplicate.
    return list(dict.fromkeys(targets))


def get_original_post(eyes_client, parent_uri):
    response = eyes_client.get_posts(uris=[parent_uri])
    posts = getattr(response, "posts", None) or []
    if not posts:
        return None

    post = posts[0]
    # The direct parent must itself be an original post, not another reply.
    if is_reply(post.record):
        logging.info("Skipping parent because it is itself a reply: %s", parent_uri)
        return None

    if not has_media(post):
        logging.info("Skipping non-media parent post: %s", parent_uri)
        return None

    return post


def already_reposted(target_client, target_handle, original_uri):
    """Check recent target feed entries for an existing repost of this URI."""
    cursor = None
    for _ in range(3):
        response = target_client.get_author_feed(
            actor=target_handle,
            limit=100,
            cursor=cursor,
        )
        feed = getattr(response, "feed", None) or []
        for item in feed:
            reason = getattr(item, "reason", None)
            reason_type = getattr(reason, "py_type", "") if reason else ""
            if reason and ("Repost" in reason_type or "repost" in reason_type.lower()):
                item_post = getattr(item, "post", None)
                if item_post and getattr(item_post, "uri", None) == original_uri:
                    return True

        cursor = getattr(response, "cursor", None)
        if not cursor or len(feed) < 100:
            break
        time.sleep(REQUEST_DELAY_SECONDS)
    return False


def repost_to_target(original_post, prefix, display_name):
    target_client, target_handle = login(prefix)
    original_uri = original_post.uri
    original_cid = original_post.cid

    if already_reposted(target_client, target_handle, original_uri):
        logging.info("Already reposted on %s: %s", display_name, original_uri)
        return True

    target_client.repost(original_uri, original_cid)
    logging.info("REPOST SUCCESS -> %s | %s", display_name, original_uri)
    time.sleep(REQUEST_DELAY_SECONDS)
    return True


def collect_new_replies(eyes_client, processed):
    new_replies = []
    cursor = None

    for page in range(MAX_FEED_PAGES):
        response = eyes_client.get_author_feed(
            actor=required_env("EYESCANDY_USERNAME"),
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

            # Only replies authored by the logged-in EyesCandy account.
            author = getattr(post, "author", None)
            author_handle = getattr(author, "handle", "")
            if author_handle.lower() != required_env("EYESCANDY_USERNAME").lower():
                continue

            if not is_reply(post.record):
                continue

            if post.uri in processed:
                continue

            reply_text = record_value(post.record, "text", "") or ""
            targets = get_reply_targets(reply_text)
            if not targets:
                # Mark replies without a routing emoji as checked too.
                processed.add(post.uri)
                continue

            # Use the thread root, so a reply to another reply still routes
            # the original top-level post rather than somebody else's reply.
            root_uri = get_reply_root_uri(post.record)
            if not root_uri:
                processed.add(post.uri)
                continue

            new_replies.append((post, root_uri, targets))

        cursor = getattr(response, "cursor", None)
        if not cursor or len(feed) < FEED_PAGE_SIZE:
            break
        time.sleep(REQUEST_DELAY_SECONDS)

    return new_replies


def main():
    setup_logging()
    state = load_state()
    processed = set(state.get("processed_reply_uris", []))

    eyes_client, eyes_handle = login("EYESCANDY")
    logging.info("Checking new replies from %s", eyes_handle)

    new_replies = collect_new_replies(eyes_client, processed)
    logging.info("New routing replies found: %d", len(new_replies))

    for reply_post, root_uri, targets in new_replies:
        logging.info("Reply detected: %s | targets=%s", reply_post.uri, targets)

        original_post = get_original_post(eyes_client, root_uri)
        if original_post is None:
            processed.add(reply_post.uri)
            continue

        all_targets_succeeded = True
        for prefix, display_name in targets:
            try:
                repost_to_target(original_post, prefix, display_name)
            except Exception:
                all_targets_succeeded = False
                logging.exception("Failed repost to %s", display_name)

        # Only mark a command complete when every requested target succeeded.
        # If one target fails, the next run retries the whole command; the
        # duplicate check above prevents reposting targets that already worked.
        if all_targets_succeeded:
            processed.add(reply_post.uri)

    state["processed_reply_uris"] = list(processed)
    save_state(state)
    logging.info("Finished. Stored processed replies: %d", len(processed))


if __name__ == "__main__":
    main()
