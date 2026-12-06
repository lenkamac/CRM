import email
import imaplib
import tempfile
from email.message import EmailMessage as PyEmailMessage
from unittest import mock

from django.contrib.auth.models import User
from django.core import mail as django_mail
from django.test import TestCase, override_settings
from django.urls import reverse

from client.models import Client
from . import imap_utf7
from .gmail_service import fetch_emails
from .models import Email, MailAccount, MailFolder


def _raw_message(uid, message_id=None, subject=None):
    msg = PyEmailMessage()
    msg['From'] = 'Jane Doe <jane@example.com>'
    msg['To'] = 'me@gmail.com'
    msg['Subject'] = subject or f'Offer {uid}'
    msg['Date'] = 'Mon, 12 Oct 2026 10:00:00 +0200'
    msg['Message-ID'] = message_id or f'<msg-{uid}@example.com>'
    msg.set_content('Hello, here is the offer.')
    msg.add_alternative('<p>Hello, <b>offer</b></p>', subtype='html')
    msg.add_attachment(b'PDFDATA', maintype='application', subtype='pdf', filename='offer.pdf')
    return msg.as_bytes()


def _account(user, address, password):
    account = MailAccount(user=user, email_address=address, imap_host='imap.gmail.com',
                          smtp_host='smtp.gmail.com')
    account.password = password
    account.save()
    return account


def _unquote(name):
    return name[1:-1].replace('\\"', '"').replace('\\\\', '\\') if name.startswith('"') else name


class FakeIMAP:
    """In-memory IMAP server with folders: mailboxes = {name: {'messages': {uid: raw}, 'seen': set(), ...}}."""
    mailboxes = {}
    logins = []
    capabilities = ('IMAP4REV1', 'MOVE', 'NAMESPACE', 'UIDPLUS')

    @classmethod
    def reset(cls):
        cls.mailboxes = {}
        cls.add_mailbox('INBOX', {uid: _raw_message(uid) for uid in (1, 2, 3)})
        cls.add_mailbox('[Gmail]', flags=b'\\Noselect \\HasChildren')
        cls.add_mailbox('[Gmail]/Sent Mail', {1: _raw_message(1, '<sent-1@example.com>')}, flags=b'\\Sent')
        cls.logins = []

    @classmethod
    def add_mailbox(cls, name, messages=None, flags=b'\\HasNoChildren', uidvalidity=1):
        messages = messages or {}
        cls.mailboxes[name] = {'messages': dict(messages), 'seen': set(), 'deleted': set(), 'flags': flags,
                               'uidvalidity': uidvalidity, 'next_uid': max(messages, default=0) + 1}
        return cls.mailboxes[name]

    @classmethod
    def box(cls, name='INBOX'):
        return cls.mailboxes[name]

    def __init__(self, host, port=993, timeout=None):
        self.host = host
        self.selected = None
        self.untagged = {}

    def login(self, user, password):
        if password == 'wrong':
            raise imaplib.IMAP4.error('[AUTHENTICATIONFAILED] Invalid credentials')
        FakeIMAP.logins.append((self.host, user, password))

    def capability(self):
        return 'OK', [' '.join(type(self).capabilities).encode()]

    def namespace(self):
        return 'OK', [b'(("" "/")) NIL NIL']

    def list(self, directory='""', pattern='*'):
        if pattern == '""':
            return 'OK', [b'(\\Noselect) "/" ""']
        return 'OK', [b'(%s) "/" "%s"' % (box['flags'], name.encode()) for name, box in self.mailboxes.items()]

    def select(self, mailbox, readonly=False):
        name = _unquote(mailbox)
        box = self.mailboxes.get(name)
        if box is None or b'\\Noselect' in box['flags']:
            return 'NO', [b'Mailbox does not exist']
        self.selected = name
        self.untagged = {'UIDVALIDITY': [str(box['uidvalidity']).encode()]}
        return 'OK', [str(len(box['messages'])).encode()]

    def response(self, code):
        return code, self.untagged.pop(code, [None])

    def close(self):
        self.selected = None
        return 'OK', [b'']

    def create(self, mailbox):
        name = _unquote(mailbox)
        if name in self.mailboxes:
            return 'NO', [b'Mailbox already exists']
        self.add_mailbox(name)
        return 'OK', [b'Created']

    def delete(self, mailbox):
        name = _unquote(mailbox)
        if self.mailboxes.pop(name, None) is None:
            return 'NO', [b'Mailbox does not exist']
        return 'OK', [b'Deleted']

    def subscribe(self, mailbox):
        return 'OK', [b'']

    def unsubscribe(self, mailbox):
        return 'OK', [b'']

    def copy(self, message_set, mailbox):
        assert message_set == '1:*'
        return self._copy(list(self.box(self.selected)['messages']), _unquote(mailbox))

    def _copy(self, uids, target_name):
        source, target = self.box(self.selected), self.mailboxes.get(target_name)
        if target is None:
            return 'NO', [b'[TRYCREATE] Mailbox does not exist']
        new_uids = []
        for uid in uids:
            new_uid = target['next_uid']
            target['next_uid'] += 1
            target['messages'][new_uid] = source['messages'][uid]
            new_uids.append(new_uid)
            if uid in source['seen']:
                target['seen'].add(new_uid)
        if uids and 'UIDPLUS' in type(self).capabilities:
            self.untagged['COPYUID'] = [b'%d %s %s' % (target['uidvalidity'], ','.join(map(str, uids)).encode(),
                                                       ','.join(map(str, new_uids)).encode())]
        # Like a real server: OK even if none of the UIDs exist
        return 'OK', [b'Done']

    def _expunge(self, uids=None):
        box = self.box(self.selected)
        for uid in list(box['deleted']):
            if uids is None or uid in uids:
                box['messages'].pop(uid, None)
                box['seen'].discard(uid)
                box['deleted'].discard(uid)

    def _flags(self, box, uid):
        return b'\\Seen' if uid in box['seen'] else b''

    @staticmethod
    def _uid_set(value, existing):
        if ':' in value:
            low, high = value.split(':')
            return [u for u in existing if int(low) <= u <= int(high)]
        return [int(u) for u in value.split(',') if int(u) in existing]

    def uid(self, command, *args):
        command = command.lower()
        box = self.box(self.selected)
        uids = sorted(box['messages'])
        if command == 'search':
            criteria = args[1]
            if criteria == 'UID':
                found = self._uid_set(args[2], uids)
            elif criteria == 'ALL':
                found = uids
            else:
                low = int(criteria.split()[1].split(':')[0])
                # like a real server, "n:*" returns the newest message even if it is below n
                found = [u for u in uids if u >= low] or uids[-1:]
            return 'OK', [' '.join(str(u) for u in found).encode()]
        if command == 'store':
            message_set, op, flags = args
            target = box['seen'] if 'Seen' in flags else box['deleted']
            for uid in self._uid_set(message_set, uids):
                (target.add if op.startswith('+') else target.discard)(uid)
            return 'OK', [None]
        if command in ('move', 'copy'):
            selected = self._uid_set(args[0], uids)
            result = self._copy(selected, _unquote(args[1]))
            if command == 'move' and result[0] == 'OK':
                box['deleted'].update(selected)
                self._expunge(set(selected))
            return result
        if command == 'expunge':
            self._expunge(set(self._uid_set(args[0], uids)))
            return 'OK', [None]
        # fetch
        selected = self._uid_set(args[0], uids)
        if args[1] == '(FLAGS)':
            return 'OK', [b'%d (UID %d FLAGS (%s))' % (u, u, self._flags(box, u)) for u in selected] or [None]
        data = []
        for uid in selected:
            raw = box['messages'][uid]
            if 'HEADER.FIELDS' in args[1]:
                message_id = email.message_from_bytes(raw)['Message-ID']
                body = f'Message-ID: {message_id}\r\n\r\n'.encode()
                header = b'%d (UID %d BODY[HEADER.FIELDS (MESSAGE-ID)] {%d}' % (uid, uid, len(body))
                # FLAGS after the literal, as some servers send it
                data += [(header, body), b' FLAGS (%s))' % self._flags(box, uid)]
            else:
                header = b'%d (UID %d BODY[] {%d}' % (uid, uid, len(raw))
                data += [(header, raw), b')']
        return 'OK', data

    def logout(self):
        pass


def _seen(name='INBOX'):
    return FakeIMAP.box(name)['seen']


@override_settings(MEDIA_ROOT=tempfile.mkdtemp(),
                   EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class InboxTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('lenka', password='pw')
        self.client_obj = Client.objects.create(email='jane@example.com', last_name='Doe', created_by=self.user)
        self.client.login(username='lenka', password='pw')
        self.account = _account(self.user, 'me@gmail.com', 'secret')
        FakeIMAP.reset()

    @mock.patch('inbox.gmail_service.imaplib.IMAP4_SSL', FakeIMAP)
    def test_fetch_parses_links_and_deduplicates(self):
        self.assertEqual(fetch_emails(self.user), 3)
        mail = Email.objects.get(imap_uid=2)
        self.assertEqual(mail.sender_email, 'jane@example.com')
        self.assertEqual(mail.sender_name, 'Jane Doe')
        self.assertIn('offer', mail.body_text)
        self.assertIn('<b>offer</b>', mail.body_html)
        self.assertEqual(mail.client, self.client_obj)
        self.assertEqual(mail.attachments.get().filename, 'offer.pdf')
        # Second sync only fetches UIDs above the last stored one
        self.assertEqual(fetch_emails(self.user), 0)

    @mock.patch('inbox.gmail_service.imaplib.IMAP4_SSL', FakeIMAP)
    def test_list_detail_and_unread(self):
        fetch_emails(self.user)
        response = self.client.get(reverse('inbox:list'))
        self.assertContains(response, 'Offer 1')
        self.assertEqual(response.context['inbox_unread_count'], 3)

        mail = Email.objects.get(imap_uid=1)
        response = self.client.get(reverse('inbox:detail', args=[mail.pk]))
        self.assertContains(response, 'offer.pdf')
        mail.refresh_from_db()
        self.assertTrue(mail.is_read)
        # Reading in the CRM marks the message read in Gmail as well
        self.assertEqual(_seen(), {1})
        fetch_emails(self.user)
        mail.refresh_from_db()
        self.assertTrue(mail.is_read)

    @mock.patch('inbox.gmail_service.imaplib.IMAP4_SSL', FakeIMAP)
    def test_read_state_syncs_both_ways(self):
        FakeIMAP.box()['seen'] = {2}
        fetch_emails(self.user)
        self.assertTrue(Email.objects.get(imap_uid=2).is_read)
        self.assertFalse(Email.objects.get(imap_uid=1).is_read)

        # Changes made in Gmail are picked up on the next sync
        FakeIMAP.box()['seen'] = {1}
        fetch_emails(self.user)
        self.assertTrue(Email.objects.get(imap_uid=1).is_read)
        self.assertFalse(Email.objects.get(imap_uid=2).is_read)

        # Bulk mark as unread / read in the CRM updates Gmail
        ids = list(Email.objects.values_list('pk', flat=True))
        self.client.post(reverse('inbox:bulk_action'), {'email_ids': ids, 'action': 'read'})
        self.assertEqual(_seen(), {1, 2, 3})
        mail = Email.objects.get(imap_uid=3)
        self.client.post(reverse('inbox:toggle_read', args=[mail.pk]))
        self.assertEqual(_seen(), {1, 2})

    def test_other_users_cannot_see_email(self):
        other = User.objects.create_user('other', password='pw')
        mail = Email.objects.create(owner=other, message_id='<x>', subject='Secret', received_at='2026-10-01T10:00Z')
        response = self.client.get(reverse('inbox:detail', args=[mail.pk]))
        self.assertEqual(response.status_code, 404)

    @mock.patch('inbox.gmail_service.get_connection')
    def test_reply_sends_and_stores_sent_copy(self, get_connection):
        from django.core.mail import get_connection as real_get_connection
        get_connection.return_value = real_get_connection('django.core.mail.backends.locmem.EmailBackend')
        original = Email.objects.create(owner=self.user, message_id='<orig@example.com>', subject='Hi',
                                        sender_email='jane@example.com', received_at='2026-10-01T10:00Z')
        response = self.client.post(reverse('inbox:reply', args=[original.pk]), {
            'to': 'jane@example.com', 'subject': 'Re: Hi', 'body': 'Thanks!',
        })
        self.assertRedirects(response, reverse('inbox:detail', args=[original.pk]))
        self.assertEqual(len(django_mail.outbox), 1)
        self.assertEqual(django_mail.outbox[0].extra_headers['In-Reply-To'], '<orig@example.com>')
        sent = Email.objects.get(folder=Email.SENT)
        self.assertEqual(sent.client, self.client_obj)
        self.assertEqual(sent.in_reply_to, '<orig@example.com>')

    def test_next_redirect_rejects_external_url(self):
        mail = Email.objects.create(owner=self.user, message_id='<y>', received_at='2026-10-01T10:00Z')
        response = self.client.post(reverse('inbox:toggle_star', args=[mail.pk]), {'next': 'https://evil.com/'})
        self.assertRedirects(response, reverse('inbox:list'))


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class MailSettingsTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('lenka', password='pw')
        self.client.login(username='lenka', password='pw')
        FakeIMAP.reset()

    def _post(self, **extra):
        data = {'email_address': 'lenka@gmail.com', 'imap_host': 'imap.gmail.com', 'imap_port': 993,
                'smtp_host': 'smtp.gmail.com', 'smtp_port': 587, 'smtp_security': 'starttls',
                'password': 'app-pass', 'test_connection': 'on'}
        data.update(extra)
        return self.client.post(reverse('inbox:settings'), data)

    @mock.patch('inbox.gmail_service.get_connection')
    @mock.patch('inbox.gmail_service.imaplib.IMAP4_SSL', FakeIMAP)
    def test_connect_stores_encrypted_password(self, get_connection):
        response = self._post()
        self.assertRedirects(response, reverse('inbox:list'))
        account = MailAccount.objects.get(user=self.user)
        self.assertTrue(account.is_connected)
        self.assertEqual(account.password, 'app-pass')
        self.assertNotIn('app-pass', account.password_encrypted)
        self.assertEqual(FakeIMAP.logins, [('imap.gmail.com', 'lenka@gmail.com', 'app-pass')])
        get_connection.return_value.open.assert_called_once()

        # Saving again without a password keeps the stored one
        self._post(password='', display_name='Lenka', test_connection='')
        account.refresh_from_db()
        self.assertEqual((account.password, account.display_name), ('app-pass', 'Lenka'))

    @mock.patch('inbox.gmail_service.get_connection')
    @mock.patch('inbox.gmail_service.imaplib.IMAP4_SSL', FakeIMAP)
    def test_failed_connection_is_not_saved(self, get_connection):
        response = self._post(password='wrong')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Incoming mail (IMAP) failed')
        self.assertFalse(MailAccount.objects.exists())

    def test_changing_mailbox_requires_password_and_resets_sync(self):
        _account(self.user, 'lenka@gmail.com', 'app-pass')
        inbox = MailFolder.objects.create(owner=self.user, imap_name='INBOX', name='INBOX')
        mail = Email.objects.create(owner=self.user, imap_uid=7, message_id='<a>', mail_folder=inbox,
                                    received_at='2026-10-01T10:00Z')
        response = self._post(email_address='lenka@seznam.cz', password='', test_connection='')
        self.assertContains(response, 'Enter the password again')
        self._post(email_address='lenka@seznam.cz', imap_host='imap.seznam.cz', password='new', test_connection='')
        mail.refresh_from_db()
        self.assertIsNone(mail.imap_uid)
        # Folders of the old mailbox are forgotten, its emails are kept as archived
        self.assertIsNone(mail.mail_folder)
        self.assertFalse(MailFolder.objects.exists())
        self.assertEqual(MailAccount.objects.get().email_address, 'lenka@seznam.cz')

    def test_disconnect_blocks_sending(self):
        _account(self.user, 'lenka@gmail.com', 'app-pass')
        Email.objects.create(owner=self.user, message_id='<a>', received_at='2026-10-01T10:00Z')
        response = self.client.post(reverse('inbox:disconnect'))
        self.assertRedirects(response, reverse('inbox:not_connected'))
        account = MailAccount.objects.get()
        self.assertFalse(account.is_connected)
        self.assertEqual(account.password_encrypted, '')
        self.assertEqual(Email.objects.count(), 1)

        response = self.client.post(reverse('inbox:compose'), {'to': 'x@example.com', 'subject': 'Hi', 'body': 'Hi'})
        self.assertRedirects(response, reverse('inbox:not_connected'))
        self.assertEqual(Email.objects.filter(folder=Email.SENT).count(), 0)

        self.client.post(reverse('inbox:disconnect'), {'remove_emails': '1'})
        self.assertEqual(Email.objects.count(), 0)

    def test_disconnected_inbox_hides_emails(self):
        _account(self.user, 'lenka@gmail.com', 'app-pass')
        inbox = MailFolder.objects.create(owner=self.user, imap_name='INBOX', name='INBOX')
        mail = Email.objects.create(owner=self.user, message_id='<a>', subject='Hidden offer', mail_folder=inbox,
                                    received_at='2026-10-01T10:00Z')
        self.client.post(reverse('inbox:disconnect'))

        for url in (reverse('inbox:list'), reverse('inbox:detail', args=[mail.pk])):
            response = self.client.get(url, follow=True)
            self.assertRedirects(response, reverse('inbox:not_connected'))
            self.assertNotContains(response, 'Hidden offer')
            self.assertContains(response, 'not connected')
            self.assertContains(response, reverse('inbox:settings'))

        # After reconnecting the inbox is shown again
        account = MailAccount.objects.get()
        account.password = 'app-pass'
        account.is_active = True
        account.save()
        self.assertRedirects(self.client.get(reverse('inbox:not_connected')), reverse('inbox:list'))
        self.assertContains(self.client.get(reverse('inbox:list')), 'Hidden offer')

    def test_inbox_without_account_shows_not_connected(self):
        self.assertRedirects(self.client.get(reverse('inbox:list')), reverse('inbox:not_connected'))

    @mock.patch('inbox.gmail_service.imaplib.IMAP4_SSL', FakeIMAP)
    def test_each_user_syncs_own_mailbox(self):
        other = User.objects.create_user('other', password='pw')
        _account(self.user, 'lenka@gmail.com', 'pass-1')
        _account(other, 'other@gmail.com', 'pass-2')
        fetch_emails(self.user)
        fetch_emails(other)
        self.assertEqual([(u, p) for _, u, p in FakeIMAP.logins],
                         [('lenka@gmail.com', 'pass-1'), ('other@gmail.com', 'pass-2')])
        self.assertEqual(Email.objects.filter(owner=other).count(), 3)

    def test_settings_page_of_other_user_is_not_shown(self):
        other = User.objects.create_user('other', password='pw')
        _account(other, 'other@gmail.com', 'pass-2')
        response = self.client.get(reverse('inbox:settings'))
        self.assertNotContains(response, 'other@gmail.com')
        self.assertContains(response, 'No mailbox connected yet')


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
@mock.patch('inbox.gmail_service.imaplib.IMAP4_SSL', FakeIMAP)
class MailFolderTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('lenka', password='pw')
        self.client_obj = Client.objects.create(email='jane@example.com', last_name='Doe', created_by=self.user)
        self.client.login(username='lenka', password='pw')
        _account(self.user, 'me@gmail.com', 'secret')
        FakeIMAP.reset()
        FakeIMAP.add_mailbox('Clients', {5: _raw_message(5, '<c-5@example.com>', 'Contract')}, flags=b'\\HasChildren')
        FakeIMAP.add_mailbox('Clients/Acme', {7: _raw_message(7, '<acme-7@example.com>', 'Acme order')})
        FakeIMAP.add_mailbox('Trash', {1: _raw_message(1, '<trash@example.com>', 'Old')}, flags=b'\\Trash')
        FakeIMAP.add_mailbox(imap_utf7.encode('Koš'), {1: _raw_message(1, '<kos@example.com>', 'Old 2')})

    def _folder(self, imap_name):
        return MailFolder.objects.get(owner=self.user, imap_name=imap_name)

    def test_utf7_folder_names(self):
        for name in ('Účty & faktury', 'Clients', 'Smlouvy – 2026', '日本'):
            self.assertEqual(imap_utf7.decode(imap_utf7.encode(name)), name)
        self.assertEqual(imap_utf7.encode('Odeslané'), 'Odeslan&AOk-')
        self.assertEqual(imap_utf7.encode('A&B'), 'A&-B')

    def test_sync_lists_folders_and_fetches_their_emails(self):
        self.assertEqual(fetch_emails(self.user), 5)
        names = sorted(MailFolder.objects.values_list('name', flat=True))
        # Special folders (sent, trash, Gmail system folders) are not synced
        self.assertEqual(names, ['Clients', 'Clients/Acme', 'INBOX'])
        acme = self._folder('Clients/Acme')
        mail = acme.emails.get()
        self.assertEqual((mail.subject, mail.imap_uid, mail.client), ('Acme order', 7, self.client_obj))
        self.assertEqual((acme.display_name, acme.depth, acme.path_display), ('Acme', 1, 'Clients / Acme'))

        response = self.client.get(reverse('inbox:list'))
        self.assertContains(response, 'Offer 1')
        self.assertNotContains(response, 'Acme order')
        self.assertContains(response, f'?folder={acme.pk}')
        response = self.client.get(reverse('inbox:list'), {'folder': acme.pk})
        self.assertContains(response, 'Acme order')
        self.assertNotContains(response, 'Offer 1')

        # Messages in Gmail-like subfolders are read-synced as well
        FakeIMAP.box('Clients/Acme')['seen'] = {7}
        fetch_emails(self.user)
        mail.refresh_from_db()
        self.assertTrue(mail.is_read)
        self.client.post(reverse('inbox:toggle_read', args=[mail.pk]))
        self.assertEqual(_seen('Clients/Acme'), set())
        self.assertEqual(_seen('INBOX'), set())

    def test_create_folder_in_mailbox(self):
        fetch_emails(self.user)
        clients = self._folder('Clients')
        response = self.client.post(reverse('inbox:folder_create'), {'name': 'Účty', 'parent': clients.pk})
        folder = self._folder('Clients/' + imap_utf7.encode('Účty'))
        self.assertRedirects(response, f"{reverse('inbox:list')}?folder={folder.pk}")
        self.assertEqual(folder.path_display, 'Clients / Účty')
        self.assertIn('Clients/&ANoBDQ-ty', FakeIMAP.mailboxes)

        self.client.post(reverse('inbox:folder_create'), {'name': 'Projects'})
        self.assertIn('Projects', FakeIMAP.mailboxes)
        # A new folder survives the next sync and is still there
        fetch_emails(self.user)
        self.assertTrue(MailFolder.objects.filter(imap_name='Projects').exists())

        # The hierarchy delimiter cannot be part of a name, existing folders are not created twice
        for name in ('A/B', 'Projects'):
            response = self.client.post(reverse('inbox:folder_create'), {'name': name}, follow=True)
            errors = [m for m in response.context['messages'] if m.level_tag == 'error']
            self.assertEqual(len(errors), 1, name)
        self.assertNotIn('A/B', FakeIMAP.mailboxes)

    def test_move_emails_between_folders(self):
        fetch_emails(self.user)
        mail = Email.objects.get(mail_folder__imap_name='INBOX', imap_uid=2)
        mail.is_starred = True
        mail.save()
        acme = self._folder('Clients/Acme')

        response = self.client.post(reverse('inbox:bulk_action'), {
            'email_ids': [mail.pk], 'action': 'move', 'target_folder': acme.pk,
        })
        self.assertRedirects(response, reverse('inbox:list'))
        self.assertEqual(sorted(FakeIMAP.box('INBOX')['messages']), [1, 3])
        self.assertEqual(sorted(FakeIMAP.box('Clients/Acme')['messages']), [7, 8])
        # The same CRM email (links, star) is now in the folder, with the new UID
        mail.refresh_from_db()
        self.assertEqual((mail.mail_folder, mail.imap_uid, mail.is_starred), (acme, 8, True))
        self.assertEqual(Email.objects.filter(message_id='<msg-2@example.com>').count(), 1)

        # Moving back without the MOVE extension uses COPY + delete
        inbox = self._folder('INBOX')
        with mock.patch.object(FakeIMAP, 'capabilities', ('IMAP4REV1', 'UIDPLUS')):
            self.client.post(reverse('inbox:bulk_action'), {
                'email_ids': [mail.pk], 'action': 'move', 'target_folder': inbox.pk,
            })
        self.assertEqual(sorted(FakeIMAP.box('Clients/Acme')['messages']), [7])
        mail.refresh_from_db()
        self.assertEqual((mail.mail_folder, mail.imap_uid), (inbox, 4))

    def test_move_without_uidplus_matches_by_message_id(self):
        fetch_emails(self.user)
        mail = Email.objects.get(mail_folder__imap_name='INBOX', imap_uid=1)
        clients = self._folder('Clients')
        with mock.patch.object(FakeIMAP, 'capabilities', ('IMAP4REV1', 'MOVE')):
            self.client.post(reverse('inbox:bulk_action'), {
                'email_ids': [mail.pk], 'action': 'move', 'target_folder': clients.pk,
            })
        mail.refresh_from_db()
        self.assertEqual((mail.mail_folder, mail.imap_uid), (clients, 6))

    def test_move_email_deleted_in_mailbox_since_last_sync(self):
        fetch_emails(self.user)
        mail = Email.objects.get(mail_folder__imap_name='INBOX', imap_uid=2)
        other = Email.objects.get(mail_folder__imap_name='INBOX', imap_uid=3)
        del FakeIMAP.box('INBOX')['messages'][2]  # deleted in Gmail, the CRM does not know yet
        acme = self._folder('Clients/Acme')

        response = self.client.post(reverse('inbox:bulk_action'), {
            'email_ids': [mail.pk, other.pk], 'action': 'move', 'target_folder': acme.pk,
        }, follow=True)
        self.assertContains(response, '1 email(s) moved')
        self.assertContains(response, 'no longer exist in your mailbox')
        mail.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual((mail.mail_folder, mail.imap_uid), (None, None))
        self.assertEqual((other.mail_folder, other.imap_uid), (acme, 8))
        self.assertEqual(sorted(FakeIMAP.box('Clients/Acme')['messages']), [7, 8])

        # It can be moved back to the Inbox again
        self.client.post(reverse('inbox:bulk_action'), {
            'email_ids': [other.pk], 'action': 'move', 'target_folder': self._folder('INBOX').pk,
        })
        other.refresh_from_db()
        self.assertEqual((other.mail_folder.imap_name, other.imap_uid), ('INBOX', 4))

    def test_sync_archives_emails_stuck_without_server_message(self):
        fetch_emails(self.user)
        acme = self._folder('Clients/Acme')
        # e.g. moved in an older version while the message was already deleted in the mailbox
        stuck = Email.objects.create(owner=self.user, mail_folder=acme, message_id='<gone@example.com>',
                                     subject='Gone', received_at='2026-10-01T10:00Z')
        fetch_emails(self.user)
        stuck.refresh_from_db()
        self.assertIsNone(stuck.mail_folder)
        self.assertEqual(acme.emails.count(), 1)

    def test_sent_emails_cannot_be_moved(self):
        fetch_emails(self.user)
        sent = Email.objects.create(owner=self.user, folder=Email.SENT, message_id='<s>', received_at='2026-10-01T10:00Z')
        response = self.client.post(reverse('inbox:bulk_action'), {
            'email_ids': [sent.pk], 'action': 'move', 'target_folder': self._folder('Clients').pk,
        }, follow=True)
        self.assertContains(response, 'were not moved')
        sent.refresh_from_db()
        self.assertIsNone(sent.mail_folder)

    def test_delete_folder_moves_its_emails_to_inbox(self):
        fetch_emails(self.user)
        clients = self._folder('Clients')
        acme_mail = self._folder('Clients/Acme').emails.get()
        self.client.post(reverse('inbox:link_contact', args=[acme_mail.pk]), {'client': '', 'lead': ''})

        response = self.client.post(reverse('inbox:folder_delete', args=[clients.pk]))
        self.assertRedirects(response, reverse('inbox:list'))
        self.assertNotIn('Clients', FakeIMAP.mailboxes)
        self.assertNotIn('Clients/Acme', FakeIMAP.mailboxes)
        self.assertEqual(len(FakeIMAP.box('INBOX')['messages']), 5)
        self.assertEqual(list(MailFolder.objects.values_list('imap_name', flat=True)), ['INBOX'])
        # The CRM emails were kept (same rows, manual link changes too) and are synced in the Inbox
        acme_mail.refresh_from_db()
        self.assertEqual(acme_mail.mail_folder, self._folder('INBOX'))
        self.assertIsNotNone(acme_mail.imap_uid)
        self.assertIsNone(acme_mail.client)
        self.assertEqual(Email.objects.filter(owner=self.user).count(), 5)

    def test_inbox_and_other_users_folders_cannot_be_deleted(self):
        fetch_emails(self.user)
        inbox = self._folder('INBOX')
        self.client.post(reverse('inbox:folder_delete', args=[inbox.pk]))
        self.assertIn('INBOX', FakeIMAP.mailboxes)

        other = User.objects.create_user('other', password='pw')
        folder = MailFolder.objects.create(owner=other, imap_name='Secret', name='Secret')
        self.assertEqual(self.client.post(reverse('inbox:folder_delete', args=[folder.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('inbox:list'), {'folder': folder.pk}).context['folder'], 'inbox')

    def test_changes_made_in_other_mail_programs(self):
        fetch_emails(self.user)
        mail = Email.objects.get(mail_folder__imap_name='INBOX', imap_uid=1)
        mail.is_starred = True
        mail.save()

        # Moved to a folder in another mail program: the CRM email follows it (keeps star / links)
        FakeIMAP.box('Clients')['messages'][6] = FakeIMAP.box('INBOX')['messages'].pop(1)
        # Deleted / archived: kept in the CRM as "Archived"
        del FakeIMAP.box('INBOX')['messages'][3]
        # Whole folder removed: its emails are archived too
        del FakeIMAP.mailboxes['Clients/Acme']

        self.assertEqual(fetch_emails(self.user), 0)
        mail.refresh_from_db()
        self.assertEqual((mail.mail_folder, mail.imap_uid, mail.is_starred), (self._folder('Clients'), 6, True))
        archived = Email.objects.filter(owner=self.user, mail_folder__isnull=True)
        self.assertEqual(sorted(archived.values_list('subject', flat=True)), ['Acme order', 'Offer 3'])
        self.assertFalse(MailFolder.objects.filter(imap_name='Clients/Acme').exists())
        response = self.client.get(reverse('inbox:list'), {'folder': 'archived'})
        self.assertContains(response, 'Acme order')
        self.assertNotContains(response, 'Offer 1')

    def test_uidvalidity_change_rematches_emails(self):
        fetch_emails(self.user)
        mail = Email.objects.get(mail_folder__imap_name='INBOX', imap_uid=3)
        box = FakeIMAP.box('INBOX')
        box['messages'] = {10 + uid: raw for uid, raw in box['messages'].items()}
        box['uidvalidity'] = 2
        self.assertEqual(fetch_emails(self.user), 0)
        mail.refresh_from_db()
        self.assertEqual(mail.imap_uid, 13)
        self.assertEqual(Email.objects.filter(mail_folder__imap_name='INBOX').count(), 3)


class ContactExtractTests(TestCase):
    def _mail(self, subject, body, sender_name='Me Forwarder', sender_email='boss@company.com'):
        return Email(subject=subject, body_text=body, sender_name=sender_name, sender_email=sender_email)

    def test_normal_email_uses_header_sender(self):
        from .contact_extract import original_contact
        c = original_contact(self._mail('Offer', 'Hi,\nTel: +420 777 123 456', 'Jane Doe', 'jane@example.com'))
        self.assertEqual((c['email'], c['first_name'], c['last_name'], c['phone'], c['forwarded']),
                         ('jane@example.com', 'Jane', 'Doe', '+420 777 123 456', False))

    def test_gmail_forward(self):
        from .contact_extract import original_contact
        body = ('FYI\n\nBoss\n+420 111 222 333\n\n---------- Forwarded message ---------\n'
                'From: Jane Doe <jane@example.com>\nDate: 2026-10-12 10:00\nSubject: Offer\n'
                'To: <boss@company.com>\n\nHello,\nJane\nMobile: 605 987 654\n')
        c = original_contact(self._mail('Fwd: Offer', body))
        self.assertTrue(c['forwarded'])
        self.assertEqual((c['email'], c['first_name'], c['last_name'], c['phone']),
                         ('jane@example.com', 'Jane', 'Doe', '605 987 654'))

    def test_outlook_forward_with_mailto(self):
        from .contact_extract import original_contact
        body = ('See below\n\n________________________________\n'
                'From: Doe, Jane [mailto:Jane@Example.com]\nSent: Monday\nSubject: Offer\n\nHi')
        c = original_contact(self._mail('FW: Offer', body))
        self.assertEqual((c['email'], c['first_name'], c['last_name']), ('Jane@Example.com', 'Jane', 'Doe'))

    def test_czech_forward(self):
        from .contact_extract import original_contact
        body = '-------- Přeposlaná zpráva --------\nOd: Jan Novák <jan@novak.cz>\nDatum: 12.10.2026\n\nTel. 777 888 999'
        c = original_contact(self._mail('PŘ: Nabídka', body))
        self.assertEqual((c['email'], c['first_name'], c['last_name'], c['phone']),
                         ('jan@novak.cz', 'Jan', 'Novák', '777 888 999'))

    def test_forward_chain_uses_deepest_sender(self):
        from .contact_extract import original_contact
        fwd = '---------- Forwarded message ---------\n'
        body = ('FYI\n\n' + fwd + 'From: Bob Middle <bob@company.com>\nSubject: Fwd: Fwd: Offer\n\nsee below\nTel: 111 111 111\n\n'
                + fwd + 'From: Alice Second <alice@company.com>\nSubject: Fwd: Offer\n\nfor you\n\n'
                + fwd + 'From: Jane Doe <jane@example.com>\nSubject: Offer\n\nHello\nTel: 605 987 654\n')
        c = original_contact(self._mail('Fwd: Fwd: Fwd: Offer', body))
        self.assertEqual((c['email'], c['last_name'], c['phone']), ('jane@example.com', 'Doe', '605 987 654'))

    def test_outlook_forward_chain(self):
        from .contact_extract import original_contact
        sep = '-----Original Message-----\n'
        body = (sep + 'From: Bob Middle <bob@company.com>\nSent: Tue\n\nfyi\n\n'
                + sep + 'From: Jane Doe [mailto:jane@example.com]\nSent: Mon\n\nHello')
        c = original_contact(self._mail('FW: FW: Offer', body))
        self.assertEqual(c['email'], 'jane@example.com')

    def test_reply_quoted_inside_original_is_not_treated_as_forward(self):
        from .contact_extract import original_contact
        body = ('---------- Forwarded message ---------\nFrom: Jane Doe <jane@example.com>\n\n'
                'Yes, agreed.\n\n________________________________\nFrom: Bob Middle <bob@company.com>\nSent: Mon\n\nDeal?')
        c = original_contact(self._mail('Fwd: Re: Deal', body))
        self.assertEqual(c['email'], 'jane@example.com')

    def test_own_address_is_skipped(self):
        from .contact_extract import original_contact
        fwd = '---------- Forwarded message ---------\n'
        body = (fwd + 'From: Jane Doe <jane@example.com>\n\nplease handle\n\n'
                + fwd + 'From: Me <me@gmail.com>\n\nmy own note')
        c = original_contact(self._mail('Fwd: Fwd: Note', body), exclude=('me@gmail.com',))
        self.assertEqual(c['email'], 'jane@example.com')

    def test_mixed_client_chain_with_text_in_separator(self):
        """Gmail -> Thunderbird -> OTRS forward chain; the last separator carries the sender after the keyword."""
        from .contact_extract import original_contact
        body = ('---------- Forwarded message ---------\nFrom: Jordan Popov <popov@softmaker.de>\n'
                'To: <softmakersales@gmail.com>\n\ns.u.\n\n'
                '-------- Forwarded Message --------\nSubject:\tFwd: Ticket\n'
                'From:\tSoftMaker Sales Team <sales@softmaker.de>\nTo:\tpopov@softmaker.de\n\n'
                '--\nSoftMaker Software GmbH\nTelefon: 0911/936386-0, Telefax: 0911/303796\n'
                '---- Weitergeleitete Nachricht von "Steinwandel, Jürgen" <Juergen.Steinwandel@ZfP-Zentrum.de> ---\n \n'
                'Von: "Steinwandel, Jürgen" <Juergen.Steinwandel@ZfP-Zentrum.de>\n'
                'An: "\'sales@softmaker.de\'" <sales@softmaker.de>\nBetreff: Softmaker-Office\n')
        c = original_contact(self._mail('Fwd: Fwd: Fwd: Ticket', body), exclude=('softmakersales@gmail.com',))
        self.assertEqual((c['email'], c['first_name'], c['last_name'], c['phone']),
                         ('Juergen.Steinwandel@ZfP-Zentrum.de', 'Jürgen', 'Steinwandel', ''))
