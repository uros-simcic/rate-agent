#!/usr/bin/env python3
"""Email command channel: polls the agent's mailbox for candidate command
messages, gates them by sender, subject keyword, and Gmail authentication, then runs
accepted candidates through agent.py's parse -> validate -> apply ->
reply pipeline.

Command text is untrusted input (see agent.py's parse_command) -- the
three gates decide whether a message is even a CANDIDATE for that
pipeline. They do not themselves authorize any config/state change; only
validate_command()'s allowlist/bounds checks decide that. Every message
is marked \\Seen after processing, win or lose, so it is never
reprocessed on the next poll.
"""

import email
from email import policy
from email.errors import MessageError
import imaplib
import os
import re
import ssl

import agent
import check
import mailer

REPLY_SUBJECT_PREFIX = "Agent: "


def signed_command(signature, domain, selector, prefix):
    """Match Gmail's verified signature, including the entire command body."""
    tags = {}
    for part in signature.split(";"):
        if not part.strip():
            continue
        name, sep, value = part.partition("=")
        name = name.strip().lower()
        if not sep or not name or name in tags:
            return False
        tags[name] = value.strip()
    covered = {h.strip().lower() for h in tags.get("h", "").split(":")}
    return (
        tags.get("d", "").lower() == domain and tags.get("s") == selector
        and "".join(tags.get("b", "").split()).startswith(prefix)
        and {"from", "subject"} <= covered and "l" not in tags
    )


def aligned_gmail_auth(msg, domain):
    """Trust only the direct Gmail inbox receiver, never ARC or a forwarded result."""
    # Do not let encoded words turn untrusted text into authentication tokens.
    results = [v for k, v in msg.raw_items() if k.lower() == "authentication-results"]
    signatures = [v for k, v in msg.raw_items() if k.lower() == "dkim-signature"]
    if len(results) != 1 or len(signatures) != 1:
        return False
    receiver, *clauses = results[0].split(";")
    if receiver.strip().lower() != "mx.google.com":
        return False

    methods = {}
    for clause in clauses:
        # Gmail includes policy details and SPF explanations in comments.
        clause = re.sub(r"\([^()]*\)", " ", clause).strip()
        if not clause:
            continue
        match = re.fullmatch(r"([\w-]+)\s*=\s*(\w+)(.*)", clause, re.ASCII | re.S)
        if not match:
            return False
        method, result, detail = match.groups()
        method = method.lower()
        if method not in ("dkim", "dmarc"):
            continue
        if method in methods or result.lower() != "pass":
            return False
        fields = {}
        for token in detail.split():
            key, sep, value = token.partition("=")
            key = key.lower()
            if not sep or not key.startswith("header.") or key in fields:
                return False
            fields[key] = value
        methods[method] = fields

    if methods.get("dmarc", {}).get("header.from", "").lower() != domain:
        return False
    dkim = methods.get("dkim", {})
    if not ("header.d" in dkim or "header.i" in dkim):
        return False
    if dkim.get("header.d", domain).lower() != domain:
        return False
    identity = dkim.get("header.i", "@" + domain)
    if identity.count("@") != 1 or identity.split("@")[1].lower() != domain:
        return False
    selector = dkim.get("header.s")
    prefix = dkim.get("header.b", "")
    if prefix.startswith('"') and prefix.endswith('"'):
        prefix = prefix[1:-1]
    return bool(selector and re.fullmatch(r"[A-Za-z0-9+/]{8,}", prefix)
                and signed_command(signatures[0], domain, selector, prefix))


def passes_gates(msg, command_sender, command_keyword):
    """Fail closed on ambiguous or malformed headers before parsing commands."""
    gates = {"from": False, "subject": False, "dkim": False}
    local, sep, domain = command_sender.rpartition("@")
    domain = domain.lower()
    if not (local and sep and domain and command_keyword.strip()) or msg.defects:
        return False, gates
    try:
        # Direct personal Gmail commands have no separate sending agent.
        if any(name in msg for name in ("Sender", "Resent-From", "Resent-Sender")):
            return False, gates
        # The address parser silently drops a trailing empty mailbox.
        if any(v.rstrip().endswith(",") for k, v in msg.raw_items() if k.lower() == "from"):
            return False, gates
        senders = msg.get_all("From", [])
        subjects = msg.get_all("Subject", [])
        if len(senders) != 1 or len(subjects) != 1:
            return False, gates
        sender, subject = senders[0], subjects[0]
        if (sender.defects or subject.defects or len(sender.addresses) != 1
                or any(group.display_name is not None for group in sender.groups)):
            return False, gates
        address = sender.addresses[0]
        gates["from"] = address.username == local and address.domain.lower() == domain
        gates["subject"] = command_keyword.casefold() in str(subject).casefold()
        gates["dkim"] = aligned_gmail_auth(msg, domain)
    except (MessageError, ValueError, IndexError, RecursionError):
        return False, gates
    return all(gates.values()), gates


def extract_body(msg, max_chars=2000):
    """Prefer the text/plain part; fall back to the raw payload if the
    message isn't multipart. Capped at max_chars -- this text goes to
    Gemini and nowhere else."""
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain":
                payload = part.get_payload(decode=True) or b""
                charset = part.get_content_charset() or "utf-8"
                return payload.decode(charset, "replace")[:max_chars]
        return ""
    payload = msg.get_payload(decode=True) or b""
    charset = msg.get_content_charset() or "utf-8"
    return payload.decode(charset, "replace")[:max_chars]


def fetch_candidates(imap):
    """Search UNSEEN, return [(msg_id_bytes, email.message.Message), ...].

    Uses BODY.PEEK[] rather than RFC822 to read each message: a plain
    RFC822 fetch implicitly sets \\Seen as a side effect, which would mark
    a message read merely by examining it -- so a message we skip (gate
    reject, or a transient parse outage we want to retry) would silently
    never be seen again, and even a dry run would consume the inbox.
    PEEK fetches without touching the flag; \\Seen is set explicitly by
    the caller only after a message is actually processed."""
    status, data = imap.search(None, "UNSEEN")
    if status != "OK" or not data or not data[0]:
        return []
    candidates = []
    for msg_id in data[0].split():
        status, msg_data = imap.fetch(msg_id, "(BODY.PEEK[])")
        if status != "OK":
            continue
        msg = email.message_from_bytes(msg_data[0][1], policy=policy.default)
        candidates.append((msg_id, msg))
    return candidates


def build_reply_subject(reply_text, command_keyword):
    """"Agent: " + a short summary, with the command keyword stripped out
    if it ever appeared. Replies go to MAIL_TO, never the polled inbox, so
    this can't actually create a poll loop -- the strip is defense in
    depth per §7, not the only thing preventing one."""
    first_line = reply_text.splitlines()[0] if reply_text else "command result"
    subject = REPLY_SUBJECT_PREFIX + first_line
    if command_keyword:
        subject = re.sub(re.escape(command_keyword), "[keyword]", subject, flags=re.IGNORECASE)
    return subject


def main():
    for name in ("MAIL_USERNAME", "MAIL_APP_PASSWORD", "MAIL_TO",
                 "COMMAND_SENDER", "COMMAND_KEYWORD", "GEMINI_API_KEY"):
        if not os.environ.get(name):
            raise SystemExit("missing required environment variable: %s" % name)

    command_sender = os.environ["COMMAND_SENDER"]
    command_keyword = os.environ["COMMAND_KEYWORD"]
    gemini_api_key = os.environ["GEMINI_API_KEY"]
    dry_run = os.environ.get("DRY_RUN", "").lower() in ("1", "true")

    def scrub(text):
        return text.replace(gemini_api_key, "<GEMINI_API_KEY>") if gemini_api_key else text

    config = check.load_json(check.CONFIG_PATH, None)
    state = check.load_json(check.STATE_PATH, {})
    allowlist = agent.load_allowlist()
    model = config.get("gemini_model", "gemini-3.5-flash")

    imap = imaplib.IMAP4_SSL(
        "imap.gmail.com", ssl_context=ssl.create_default_context(), timeout=30
    )
    imap.login(os.environ["MAIL_USERNAME"], os.environ["MAIL_APP_PASSWORD"])
    imap.select("INBOX")
    try:
        candidates = fetch_candidates(imap)
        print("found %d unseen candidate(s)" % len(candidates))
        for msg_id, msg in candidates:
            passed, gates = passes_gates(msg, command_sender, command_keyword)
            # Logging rule (§7.6): message-id and gate results/validated
            # action only -- never header values, never the body.
            print("candidate %s: from=%s subject=%s dkim=%s -> %s" % (
                msg_id.decode(), gates["from"], gates["subject"], gates["dkim"],
                "accepted" if passed else "rejected"))

            if passed:
                text = extract_body(msg)
                try:
                    verdict, changes, reply_text = agent.handle_command(
                        text, config, state, allowlist, model, gemini_api_key)
                except agent.GeminiError as err:
                    # Transient parse outage (503/quota/network after
                    # retries): leave the message UNSEEN so the next poll
                    # retries it, rather than consuming the command and
                    # replying "couldn't parse". Skip straight to the next
                    # candidate without marking this one seen.
                    print("candidate %s: parse temporarily unavailable (%s) -- "
                          "left unread to retry" % (msg_id.decode(), scrub(str(err))))
                    continue
                except Exception as err:
                    verdict, changes = "unknown", None
                    reply_text = "Couldn't process that command."
                    print("ERROR handling %s: %s" % (msg_id.decode(), scrub(str(err))))
                print("candidate %s: validated action=%s" % (msg_id.decode(), verdict))

                if dry_run:
                    print("DRY RUN: would apply %r and reply %r" % (changes, reply_text))
                else:
                    agent.apply_changes(changes, config, state)
                    subject = build_reply_subject(reply_text, command_keyword)
                    try:
                        mailer.send_email(subject, reply_text)
                    except Exception as err:
                        print("ERROR replying to %s: %s" % (msg_id.decode(), scrub(str(err))))

            # Marked \Seen whether or not it parsed -- processed once,
            # never reprocessed. Dry runs skip this too: nothing should
            # be consumed by a preview. (A transient parse outage above
            # `continue`s past this, so it stays unread for the next poll.)
            if not dry_run:
                imap.store(msg_id, "+FLAGS", "\\Seen")
    finally:
        imap.logout()

    if not dry_run:
        check.save_json(check.CONFIG_PATH, config)
        check.save_json(check.STATE_PATH, state)


if __name__ == "__main__":
    main()
