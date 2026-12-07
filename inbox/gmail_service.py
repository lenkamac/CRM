"""Mailbox integration: fetch messages over IMAP and send over SMTP.

Works with any provider (Gmail, Outlook, Yahoo, iCloud, Seznam, ...). Every CRM
user connects their own mailbox in Inbox -> Settings (inbox.models.MailAccount).
For Gmail use a Google App Password, not your normal password.
"""
import email
import imaplib
import re
import smtplib
from collections import defaultdict
from email.header import decode_header, make_header
from email.utils import getaddresses, make_msgid, parseaddr, parsedate_to_datetime

from django.core.files.base import ContentFile
from django.core.mail import EmailMultiAlternatives, get_connection
from django.db.models import Q
from django.utils import timezone

from client.models import Client
from lead.models import Lead
from . import imap_utf7
from .contact_extract import find_forwarded_sender, html_to_text
from .models import Email, EmailAttachment, MailAccount, MailFolder

INITIAL_FETCH_LIMIT = 50
# Newly found folders other than INBOX: only the newest messages are downloaded on the first sync
INITIAL_FOLDER_FETCH_LIMIT = 25
TIMEOUT = 20


class MailNotConfigured(Exception):
    pass


class MailError(Exception):
    """The mail server refused an operation - the message can be shown to the user."""


def get_account(user):
    """Return the user's connected mailbox or raise MailNotConfigured."""
    account = MailAccount.objects.filter(user=user).first()
    if not account or not account.is_active:
        raise MailNotConfigured('Your mailbox is not connected. Open Inbox -> Settings to connect it.')
    if not account.password:
        raise MailNotConfigured('The stored mailbox password is missing or invalid. Enter it again in Inbox -> Settings.')
    return account


def mailbox_address(user):
    """Email address of the user's mailbox ('' if none) - used to skip the user's own address."""
    return MailAccount.objects.filter(user=user).values_list('email_address', flat=True).first() or ''


def _smtp_connection(account, password=None):
    use_ssl = account.smtp_security == MailAccount.SSL
    return get_connection(
        backend='django.core.mail.backends.smtp.EmailBackend',
        host=account.smtp_host,
        port=account.smtp_port,
        username=account.login,
        password=password if password is not None else account.password,
        use_ssl=use_ssl,
        use_tls=not use_ssl,
        timeout=TIMEOUT,
        fail_silently=False,
    )


def check_connection(account, password):
    """Try to log in to IMAP and SMTP with the given (unsaved) settings. Returns a list of error messages."""
    errors = []
    try:
        imap = imaplib.IMAP4_SSL(account.imap_host, account.imap_port, timeout=TIMEOUT)
        try:
            imap.login(account.login, password)
        finally:
            _logout(imap)
    except (imaplib.IMAP4.error, OSError) as e:
        errors.append(f'Incoming mail (IMAP) failed: {e}')
    try:
        connection = _smtp_connection(account, password)
        connection.open()
        connection.close()
    except (smtplib.SMTPException, OSError) as e:
        errors.append(f'Outgoing mail (SMTP) failed: {e}')
    return errors


def _decode(value):
    if not value:
        return ''
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return str(value)


def _decode_payload(part):
    payload = part.get_payload(decode=True) or b''
    charset = part.get_content_charset() or 'utf-8'
    try:
        return payload.decode(charset, errors='replace')
    except LookupError:
        return payload.decode('utf-8', errors='replace')


def _parse_date(value):
    try:
        dt = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return timezone.now()
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt, timezone.get_default_timezone())
    return dt


def _format_addresses(value):
    pairs = getaddresses([_decode(value)]) if value else []
    return ', '.join(addr for _, addr in pairs if addr)


def _parse_message(msg):
    """Return (text, html, attachments) where attachments is a list of (filename, content_type, bytes)."""
    text, html, attachments = '', '', []
    for part in msg.walk():
        if part.is_multipart():
            continue
        content_type = part.get_content_type()
        filename = part.get_filename()
        # Non-ASCII header values come back as email.header.Header objects, not str
        disposition = str(part.get('Content-Disposition') or '').lower()
        if filename or 'attachment' in disposition:
            data = part.get_payload(decode=True)
            if data:
                attachments.append((_decode(filename) or 'attachment', content_type, data))
        elif content_type == 'text/plain' and not text:
            text = _decode_payload(part)
        elif content_type == 'text/html' and not html:
            html = _decode_payload(part)
    return text, html, attachments


def _match_contacts(user, address):
    """Link an email address to the user's client and lead records."""
    if not address:
        return None, None
    client = Client.objects.filter(created_by=user, email__iexact=address).first()
    lead = Lead.objects.filter(created_by=user, email__iexact=address).first()
    return client, lead


def _connect(account):
    imap = imaplib.IMAP4_SSL(account.imap_host, account.imap_port, timeout=TIMEOUT)
    imap.login(account.login, account.password)
    # Servers such as Gmail announce extensions (MOVE, UIDPLUS) only after login - imaplib keeps the old list
    try:
        typ, data = imap.capability()
        if typ == 'OK' and data and isinstance(data[-1], bytes):
            imap.capabilities = tuple(data[-1].decode('ascii', 'replace').upper().split())
    except imaplib.IMAP4.error:
        pass
    return imap


def _logout(imap):
    try:
        imap.logout()
    except Exception:
        pass


def _is_seen(fetch_response):
    """Return True if the \\Seen flag is in a FETCH response line."""
    return b'\\Seen' in imaplib.ParseFlags(fetch_response)


def _server_text(data):
    """Readable text of an IMAP NO/BAD response."""
    parts = [d.decode('utf-8', 'replace') if isinstance(d, bytes) else str(d) for d in data or [] if d]
    return ' '.join(parts) or 'the server refused the request'


# ---------------------------------------------------------------------------
# Folders
# ---------------------------------------------------------------------------

def _quote(name):
    """Quote a mailbox name for an IMAP command (imaplib does not do it)."""
    return '"' + name.replace('\\', '\\\\').replace('"', '\\"') + '"'


def _unquote(value):
    if value.startswith(b'"') and value.endswith(b'"'):
        return re.sub(rb'\\(.)', rb'\1', value[1:-1])
    return value


def _parse_namespace(line):
    """Parse a NAMESPACE response into [personal, other users, shared] - each None or [[prefix, delimiter], ...]."""
    stack = [[]]
    for token in re.findall(rb'\(|\)|NIL|"(?:[^"\\]|\\.)*"', line):
        if token == b'(':
            stack.append([])
        elif token == b')':
            if len(stack) > 1:
                group = stack.pop()
                stack[-1].append(group)
        elif token == b'NIL':
            stack[-1].append(None)
        else:
            stack[-1].append(_unquote(token).decode('utf-8', 'replace'))
    return (stack[0] + [None, None, None])[:3]


def _namespace(imap):
    """Return (personal prefix, its delimiter, prefixes of other users' and shared folders)."""
    if 'NAMESPACE' in getattr(imap, 'capabilities', ()):
        try:
            typ, data = imap.namespace()
        except imaplib.IMAP4.error:
            typ, data = 'NO', None
        if typ == 'OK' and data and isinstance(data[0], bytes):
            personal, other, shared = _parse_namespace(data[0])
            others = [ns[0] for group in (other, shared) if group for ns in group if isinstance(ns, list) and ns and ns[0]]
            if personal and isinstance(personal[0], list) and len(personal[0]) >= 2:
                return personal[0][0] or '', personal[0][1] or '', others
            return '', '', others
    return '', '', []


_LIST_RE = re.compile(rb'\((?P<flags>[^)]*)\)\s+(?P<delim>NIL|"(?:[^"\\]|\\.)*")\s*(?P<name>.*)$', re.S)


def _list_mailboxes(imap, pattern='*'):
    """Return [(flags, delimiter, imap_name)] of the mailboxes matching the pattern, or None if LIST failed."""
    typ, data = imap.list('""', pattern if pattern == '""' else _quote(pattern))
    if typ != 'OK':
        return None
    result = []
    for item in data or []:
        literal = None
        if isinstance(item, tuple):
            item, literal = item[0], item[1]
        if not isinstance(item, bytes):
            continue
        match = _LIST_RE.match(item.strip())
        if not match:
            continue
        delim = match['delim']
        delim = '' if delim == b'NIL' else _unquote(delim).decode('utf-8', 'replace')
        raw = literal if literal is not None else _unquote(match['name'].strip())
        flags = {f.lower() for f in match['flags'].split()}
        result.append((flags, delim, raw.decode('utf-8', 'replace')))
    return result


# Special folders that are not synced: sent mail is stored by the CRM itself, the rest is not useful here
SPECIAL_FLAGS = {b'\\sent', b'\\drafts', b'\\trash', b'\\junk', b'\\all', b'\\flagged', b'\\important'}
NOT_SELECTABLE_FLAGS = {b'\\noselect', b'\\nonexistent'}
# For servers that do not mark special folders (top-level names, lower case)
SPECIAL_NAMES = {
    'sent', 'sent items', 'sent messages', 'sent mail', 'drafts', 'draft', 'trash', 'deleted items',
    'deleted messages', 'bin', 'junk', 'junk e-mail', 'junk email', 'spam', 'outbox', 'notes', 'journal',
    'calendar', 'contacts', 'tasks', 'odeslané', 'odeslaná pošta', 'koncepty', 'koš', 'nevyžádaná pošta',
}


def _display_path(imap_name, prefix):
    if imap_name.upper() == MailFolder.INBOX:
        return MailFolder.INBOX
    if prefix and imap_name.startswith(prefix) and imap_name != prefix:
        imap_name = imap_name[len(prefix):]
    return imap_utf7.decode(imap_name)


def _synced_mailboxes(imap):
    """Folders of the mailbox that are synced to the CRM: {imap_name: (delimiter, readable path)}, or None."""
    mailboxes = _list_mailboxes(imap)
    if mailboxes is None or not any(name.upper() == MailFolder.INBOX for _, _, name in mailboxes):
        return None  # INBOX always exists - without it the listing is not trustworthy
    prefix, _, other_prefixes = _namespace(imap)
    special = [name for flags, _, name in mailboxes if flags & SPECIAL_FLAGS]
    result = {}
    for flags, delim, name in mailboxes:
        if name.upper() == MailFolder.INBOX:
            result[MailFolder.INBOX] = (delim, MailFolder.INBOX)
            continue
        if flags & (SPECIAL_FLAGS | NOT_SELECTABLE_FLAGS):
            continue
        if any(name.startswith(p) for p in other_prefixes):
            continue
        if delim and any(name.startswith(s + delim) for s in special):
            continue  # subfolder of e.g. Trash
        path = _display_path(name, prefix)
        top = path.split(delim)[0] if delim else path
        if top.lower() in SPECIAL_NAMES:
            continue
        result[name] = (delim, path)
    return result


def _refresh_folders(imap, user):
    """Update the user's MailFolder rows from the server; return them, INBOX first."""
    mailboxes = _synced_mailboxes(imap)
    folders = {f.imap_name: f for f in MailFolder.objects.filter(owner=user)}
    if mailboxes is None:
        return sorted(folders.values(), key=lambda f: f.sort_key)

    for imap_name, folder in list(folders.items()):
        if imap_name not in mailboxes:
            # Deleted or renamed in another mail program: its emails stay in the CRM as "Archived"
            folder.emails.update(mail_folder=None, imap_uid=None)
            folder.delete()
            del folders[imap_name]
    for imap_name, (delim, path) in mailboxes.items():
        folder = folders.get(imap_name)
        if folder is None:
            folders[imap_name] = MailFolder.objects.create(owner=user, imap_name=imap_name, name=path, delimiter=delim)
        elif (folder.name, folder.delimiter) != (path, delim):
            folder.name, folder.delimiter = path, delim
            folder.save(update_fields=['name', 'delimiter'])
    return sorted(folders.values(), key=lambda f: f.sort_key)


def _select(imap, folder, readonly=True):
    """Select the folder; return its UIDVALIDITY (0 if not reported) or None if it cannot be selected."""
    try:
        typ, _ = imap.select(_quote(folder.imap_name), readonly=readonly)
    except imaplib.IMAP4.error:
        return None
    if typ != 'OK':
        return None
    _, data = imap.response('UIDVALIDITY')
    try:
        return int(data[0]) if data and data[0] else 0
    except (TypeError, ValueError):
        return 0


def _select_checked(imap, folder, readonly=True):
    """Select the folder only if the stored UIDs are still valid for it."""
    uidvalidity = _select(imap, folder, readonly=readonly)
    if uidvalidity is None:
        return False
    return not (uidvalidity and folder.uidvalidity and uidvalidity != folder.uidvalidity)


def _inbox_folder(user):
    folder, _ = MailFolder.objects.get_or_create(owner=user, imap_name=MailFolder.INBOX,
                                                 defaults={'name': MailFolder.INBOX})
    return folder


# ---------------------------------------------------------------------------
# Sync
# ---------------------------------------------------------------------------

def _sync_read_flags(imap, folder):
    """Copy the read state of stored emails from the selected folder; emails no longer in it are detached."""
    known = dict(folder.emails.filter(imap_uid__isnull=False).values_list('imap_uid', 'is_read'))
    if not known:
        return
    typ, data = imap.uid('fetch', f'{min(known)}:{max(known)}', '(FLAGS)')
    if typ != 'OK':
        return
    present, read_uids, unread_uids = set(), [], []
    for item in data or []:
        line = item[0] if isinstance(item, tuple) else item
        if not isinstance(line, bytes):
            continue
        match = re.search(rb'UID (\d+)', line)
        if not match or int(match.group(1)) not in known:
            continue
        uid, seen = int(match.group(1)), _is_seen(line)
        present.add(uid)
        if seen != known[uid]:
            (read_uids if seen else unread_uids).append(uid)
    if read_uids:
        folder.emails.filter(imap_uid__in=read_uids).update(is_read=True)
    if unread_uids:
        folder.emails.filter(imap_uid__in=unread_uids).update(is_read=False)
    gone = set(known) - present
    if gone:
        # Moved or deleted in another mail program. If the message turns up in another synced folder
        # it is moved there on this sync (keeping its CRM links), otherwise it stays as "Archived".
        folder.emails.filter(imap_uid__in=gone).update(mail_folder=None, imap_uid=None)


def _scan_folder(imap, folder, limit):
    """First sync pass for a folder: read flags, removed messages. Returns (new UIDs, newest UID) or None."""
    uidvalidity = _select(imap, folder)
    if uidvalidity is None:
        return None
    if uidvalidity and folder.uidvalidity and uidvalidity != folder.uidvalidity:
        # The server renumbered the folder - stored UIDs are meaningless, messages are matched again
        folder.emails.update(imap_uid=None)
        folder.last_uid = None
    if uidvalidity and uidvalidity != folder.uidvalidity:
        folder.uidvalidity = uidvalidity
        folder.save(update_fields=['uidvalidity', 'last_uid'])

    _sync_read_flags(imap, folder)

    last_uid = folder.last_uid
    typ, data = imap.uid('search', None, f'UID {last_uid + 1}:*' if last_uid else 'ALL')
    if typ != 'OK' or not data or not data[0]:
        return [], None
    uids = sorted(int(u) for u in data[0].split())
    # "n:*" always returns the newest message, even if it is older than n
    uids = [u for u in uids if not last_uid or u > last_uid]
    if not uids:
        return [], None
    newest = uids[-1]
    if not last_uid:
        uids = uids[-limit:]
    return uids, newest


def _fetch_headers(imap, uids):
    """Return {uid: (Message-ID, is_read)} for the given UIDs of the selected folder."""
    result = {}
    for i in range(0, len(uids), 200):
        chunk = ','.join(str(u) for u in uids[i:i + 200])
        typ, data = imap.uid('fetch', chunk, '(FLAGS BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])')
        if typ != 'OK':
            continue
        records = []
        for item in data or []:
            if isinstance(item, tuple):
                records.append([item[0], item[1]])
            elif isinstance(item, bytes) and records:
                records[-1][0] += item  # FLAGS may come after the header literal
        for line, literal in records:
            match = re.search(rb'UID (\d+)', line)
            if match:
                headers = email.message_from_bytes(literal or b'')
                result[int(match.group(1))] = ((headers.get('Message-ID') or '').strip(), _is_seen(line))
    return result


def _download(imap, user, account, folder, uid, is_read):
    # BODY.PEEK keeps the message unread in the mailbox
    _, msg_data = imap.uid('fetch', str(uid), '(BODY.PEEK[])')
    if not msg_data or not isinstance(msg_data[0], tuple):
        return None
    msg = email.message_from_bytes(msg_data[0][1])
    message_id = (msg.get('Message-ID') or '').strip() or f'<imap-uid-{uid}@{account.imap_host}>'

    sender_name, sender_email = parseaddr(_decode(msg.get('From')))
    text, html, attachments = _parse_message(msg)
    subject = _decode(msg.get('Subject'))
    # For forwarded emails link to the original sender, not the person who forwarded it
    forwarded = find_forwarded_sender(subject, text or html_to_text(html), exclude=(account.email_address, user.email))
    client, lead = _match_contacts(user, forwarded[1] if forwarded else sender_email)
    if forwarded and not (client or lead):
        client, lead = _match_contacts(user, sender_email)

    mail = Email.objects.create(
        owner=user,
        folder=Email.INBOX,
        mail_folder=folder,
        imap_uid=uid,
        message_id=message_id,
        in_reply_to=(msg.get('In-Reply-To') or '').strip(),
        sender_name=sender_name,
        sender_email=sender_email,
        to=_format_addresses(msg.get('To')),
        cc=_format_addresses(msg.get('Cc')),
        subject=subject,
        body_text=text,
        body_html=html,
        received_at=_parse_date(msg.get('Date')),
        is_read=is_read,
        client=client,
        lead=lead,
    )
    for filename, content_type, data in attachments:
        attachment = EmailAttachment(email=mail, filename=filename, content_type=content_type, size=len(data))
        attachment.file.save(filename, ContentFile(data), save=True)
    return mail


def _fetch_new(imap, user, account, folder, uids, newest):
    """Second sync pass: store new messages of a folder. Returns the number of downloaded emails."""
    if not uids:
        return 0
    if not _select_checked(imap, folder):
        return 0
    created = 0
    for uid, (message_id, is_read) in sorted(_fetch_headers(imap, uids).items()):
        if folder.emails.filter(imap_uid=uid).exists():
            continue
        if message_id:
            # Already in the CRM: moved here from the CRM, or from a folder it disappeared from on this sync
            existing = Email.objects.filter(
                Q(mail_folder=folder) | Q(mail_folder__isnull=True),
                owner=user, folder=Email.INBOX, message_id=message_id, imap_uid__isnull=True,
            ).order_by('mail_folder_id').first()
            if existing:
                existing.mail_folder, existing.imap_uid, existing.is_read = folder, uid, is_read
                existing.save(update_fields=['mail_folder', 'imap_uid', 'is_read'])
                continue
        if _download(imap, user, account, folder, uid, is_read):
            created += 1
    folder.last_uid = max(newest or 0, folder.last_uid or 0)
    folder.save(update_fields=['last_uid'])
    return created


def _archive_unmatched(folder):
    """Emails of a folder that could not be matched to a message on the server are not really there
    (e.g. deleted in the mailbox before they were moved) - they are kept in the CRM as "Archived"."""
    folder.emails.filter(folder=Email.INBOX, imap_uid__isnull=True).update(mail_folder=None)


def _sync_folder(imap, user, account, folder):
    scan = _scan_folder(imap, folder, _fetch_limit(folder))
    if scan is None:
        return 0
    created = _fetch_new(imap, user, account, folder, *scan)
    _archive_unmatched(folder)
    return created


def _fetch_limit(folder):
    return INITIAL_FETCH_LIMIT if folder.is_inbox else INITIAL_FOLDER_FETCH_LIMIT


def fetch_emails(user, folder_ids=None):
    """Sync the INBOX and the user's own mailbox folders. Returns the number of new emails stored.

    folder_ids=None syncs all folders (cron); a list syncs only the INBOX plus those folders
    (a quick manual sync from the web UI).
    """
    account = get_account(user)
    imap = _connect(account)
    try:
        folders = _refresh_folders(imap, user)
        if folder_ids is not None:
            wanted = {int(pk) for pk in folder_ids}
            folders = [f for f in folders if f.is_inbox or f.pk in wanted]
        # Pass 1 for all folders first, so a message moved between folders elsewhere is recognised
        # in pass 2 and keeps its CRM data instead of being downloaded again
        scans = [(folder, _scan_folder(imap, folder, _fetch_limit(folder))) for folder in folders]
        created = 0
        for folder, scan in scans:
            if scan is not None:
                created += _fetch_new(imap, user, account, folder, *scan)
                _archive_unmatched(folder)
        return created
    finally:
        _logout(imap)


def set_read_flag(user, emails, is_read):
    """Mark the given CRM emails of the user as read/unread in the mailbox too."""
    by_folder = defaultdict(list)
    for m in emails:
        if m.owner_id == user.pk and m.mail_folder_id and m.imap_uid:
            by_folder[m.mail_folder_id].append(str(m.imap_uid))
    if not by_folder:
        return
    account = get_account(user)
    imap = _connect(account)
    try:
        for folder in MailFolder.objects.filter(owner=user, pk__in=by_folder):
            if _select_checked(imap, folder, readonly=False):
                imap.uid('store', ','.join(by_folder[folder.pk]), '+FLAGS' if is_read else '-FLAGS', '(\\Seen)')
    finally:
        _logout(imap)


def _parse_uid_set(value):
    """Expand an IMAP UID set like "4,7:9" into [4, 7, 8, 9]."""
    uids = []
    for part in value.split(','):
        low, _, high = part.partition(':')
        uids.extend(range(int(low), int(high or low) + 1))
    return uids


def _copyuid(imap):
    """Return ({old UID: new UID}, UIDVALIDITY of the target) from the last COPYUID response (RFC 4315)."""
    _, data = imap.response('COPYUID')
    try:
        validity, source, target = data[-1].decode().split()
        source, target = _parse_uid_set(source), _parse_uid_set(target)
    except (AttributeError, IndexError, TypeError, ValueError):
        return {}, None
    return (dict(zip(source, target)), int(validity)) if len(source) == len(target) else ({}, None)


def _existing_uids(imap, uids):
    """The UIDs of the selected folder that really exist on the server."""
    typ, data = imap.uid('search', None, 'UID', ','.join(str(u) for u in uids))
    if typ != 'OK' or not data or not data[0]:
        return set()
    return {int(u) for u in data[0].split()} & set(uids)


def move_emails(user, emails, target):
    """Move emails to another folder of the mailbox. Returns (moved, gone): emails that were no longer
    in the mailbox ("gone", e.g. deleted in Gmail since the last sync) are put into Archived instead.

    Only emails that exist in a synced mailbox folder can be moved (not sent copies or archived emails).
    """
    groups = defaultdict(list)
    for m in emails:
        if (m.owner_id == user.pk and m.folder == Email.INBOX and m.mail_folder_id and m.imap_uid
                and m.mail_folder_id != target.pk):
            groups[m.mail_folder_id].append(m)
    if not groups:
        return 0, 0
    account = get_account(user)
    imap = _connect(account)
    moved = gone = 0
    try:
        capabilities = getattr(imap, 'capabilities', ())
        for folder in MailFolder.objects.filter(owner=user, pk__in=groups):
            if not _select_checked(imap, folder, readonly=False):
                raise MailError(f'Folder "{folder.path_display}" is not available in your mailbox, sync first.')
            existing = _existing_uids(imap, [m.imap_uid for m in groups[folder.pk]])
            group = [m for m in groups[folder.pk] if m.imap_uid in existing]
            missing = [m.pk for m in groups[folder.pk] if m.imap_uid not in existing]
            if missing:
                Email.objects.filter(pk__in=missing).update(mail_folder=None, imap_uid=None)
                gone += len(missing)
            if not group:
                continue

            uids = ','.join(str(m.imap_uid) for m in group)
            imap.response('COPYUID')  # drop a stale response code
            if 'MOVE' in capabilities:
                typ, data = imap.uid('move', uids, _quote(target.imap_name))
            else:
                typ, data = imap.uid('copy', uids, _quote(target.imap_name))
            if typ != 'OK':
                raise MailError(f'Could not move the emails to "{target.path_display}": {_server_text(data)}')
            new_uids, validity = _copyuid(imap)
            if 'MOVE' not in capabilities:
                imap.uid('store', uids, '+FLAGS.SILENT', '(\\Deleted)')
                # Without UIDPLUS a plain EXPUNGE could also remove messages another mail program
                # marked as deleted - then they stay marked and the server removes them later
                if 'UIDPLUS' in capabilities:
                    imap.uid('expunge', uids)

            if validity and target.uidvalidity and validity != target.uidvalidity:
                new_uids = {}
            for m in group:
                # Without COPYUID the new UID is found by the sync of the target folder below (by Message-ID)
                Email.objects.filter(pk=m.pk).update(mail_folder=target, imap_uid=new_uids.get(m.imap_uid))
            moved += len(group)
        if moved:
            _sync_folder(imap, user, account, target)
    finally:
        _logout(imap)
    return moved, gone


def _hierarchy_delimiter(imap):
    mailboxes = _list_mailboxes(imap, '""') or []
    return next((delim for _, delim, _ in mailboxes if delim), '/')


def create_folder(user, name, parent=None):
    """Create a folder in the mailbox (below parent, or at the top level) and return the MailFolder."""
    account = get_account(user)
    name = name.strip()
    imap = _connect(account)
    try:
        prefix, ns_delim, _ = _namespace(imap)
        delim = (parent.delimiter if parent else '') or ns_delim or _hierarchy_delimiter(imap)
        if delim in name:
            raise MailError(f'The folder name cannot contain "{delim}". Choose a parent folder instead.')
        base = parent.imap_name + delim if parent else prefix
        imap_name = base + imap_utf7.encode(name)
        if MailFolder.objects.filter(owner=user, imap_name=imap_name).exists():
            raise MailError(f'Folder "{name}" already exists.')

        typ, data = imap.create(_quote(imap_name))
        if typ != 'OK':
            raise MailError(f'Could not create folder "{name}": {_server_text(data)}')
        imap.subscribe(_quote(imap_name))  # so that mail programs show it
        return MailFolder.objects.create(owner=user, imap_name=imap_name, name=_display_path(imap_name, prefix),
                                         delimiter=delim)
    finally:
        _logout(imap)


def delete_folder(user, folder):
    """Delete a folder and its subfolders in the mailbox. Their emails are moved to the Inbox first.

    Returns the number of deleted folders.
    """
    if folder.is_inbox:
        raise MailError('The Inbox cannot be deleted.')
    account = get_account(user)
    subtree = [f for f in MailFolder.objects.filter(owner=user) if f == folder or f.is_descendant_of(folder)]
    subtree.sort(key=lambda f: len(f.imap_name), reverse=True)  # subfolders first
    inbox = _inbox_folder(user)
    imap = _connect(account)
    try:
        for f in subtree:
            try:
                typ, data = imap.select(_quote(f.imap_name), readonly=True)
            except imaplib.IMAP4.error:
                typ, data = 'NO', None
            selectable = typ == 'OK'
            if selectable:
                if data and data[0] and int(data[0]):  # number of messages in the folder
                    typ, data = imap.copy('1:*', MailFolder.INBOX)
                    if typ != 'OK':
                        raise MailError(f'Could not move the emails of "{f.path_display}" to the Inbox: '
                                        f'{_server_text(data)}')
                imap.close()
            typ, data = imap.delete(_quote(f.imap_name))
            if typ != 'OK' and selectable:
                raise MailError(f'Could not delete folder "{f.path_display}": {_server_text(data)}')
            imap.unsubscribe(_quote(f.imap_name))
            f.emails.update(mail_folder=inbox, imap_uid=None)
            f.delete()
        _sync_folder(imap, user, account, inbox)
    finally:
        _logout(imap)
    return len(subtree)


def reset_mailbox(user):
    """A different mailbox was connected: its folders and UIDs are unrelated, stored emails become Archived."""
    Email.objects.filter(owner=user, folder=Email.INBOX).update(mail_folder=None, imap_uid=None)
    MailFolder.objects.filter(owner=user).delete()


def delete_emails(emails):
    """Remove emails (and their attachment files) from the CRM only."""
    for attachment in EmailAttachment.objects.filter(email__in=emails):
        attachment.file.delete(save=False)
    count = emails.count()
    emails.delete()
    return count


def send_email(user, to, subject, body, cc='', attachments=None, reply_to_email=None):
    """Send an email through the SMTP server and store a copy in the Sent folder."""
    account = get_account(user)

    to_list = [a for _, a in getaddresses([to]) if a]
    cc_list = [a for _, a in getaddresses([cc]) if a]
    message_id = make_msgid(domain=account.email_address.split('@')[-1])
    headers = {'Message-ID': message_id}
    if reply_to_email:
        headers['In-Reply-To'] = reply_to_email.message_id
        headers['References'] = reply_to_email.message_id

    connection = _smtp_connection(account)
    message = EmailMultiAlternatives(
        subject=subject,
        body=body,
        from_email=account.from_header,
        to=to_list,
        cc=cc_list,
        headers=headers,
        connection=connection,
    )
    attachments = attachments or []
    for f in attachments:
        f.seek(0)
        message.attach(f.name, f.read(), getattr(f, 'content_type', None))
    message.send()

    first_recipient = to_list[0] if to_list else ''
    client, lead = _match_contacts(user, first_recipient)
    if reply_to_email:
        client = client or reply_to_email.client
        lead = lead or reply_to_email.lead

    sent = Email.objects.create(
        owner=user,
        folder=Email.SENT,
        message_id=message_id,
        in_reply_to=reply_to_email.message_id if reply_to_email else '',
        sender_name=account.display_name or user.get_full_name() or user.username,
        sender_email=account.email_address,
        to=', '.join(to_list),
        cc=', '.join(cc_list),
        subject=subject,
        body_text=body,
        received_at=timezone.now(),
        is_read=True,
        client=client,
        lead=lead,
    )
    for f in attachments:
        f.seek(0)
        data = f.read()
        attachment = EmailAttachment(email=sent, filename=f.name, content_type=getattr(f, 'content_type', '') or '', size=len(data))
        attachment.file.save(f.name, ContentFile(data), save=True)
    return sent
