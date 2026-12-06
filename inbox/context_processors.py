from .models import Email, MailAccount, MailFolder


def unread_emails(request):
    """Unread email count for the sidebar badge."""
    if not request.user.is_authenticated:
        return {}
    account = MailAccount.objects.filter(user=request.user).first()
    if not (account and account.is_connected):
        return {}  # no badge while the mailbox is disconnected
    unread = Email.objects.filter(owner=request.user, mail_folder__imap_name=MailFolder.INBOX, is_read=False)
    return {'inbox_unread_count': unread.count()}
