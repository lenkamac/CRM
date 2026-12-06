from django.db import migrations, models


def put_received_emails_into_inbox(apps, schema_editor):
    """Until now only INBOX was synced: every received email belongs to the INBOX folder."""
    Email = apps.get_model('inbox', 'Email')
    MailFolder = apps.get_model('inbox', 'MailFolder')
    owners = Email.objects.filter(folder='inbox').values_list('owner_id', flat=True).order_by().distinct()
    for owner_id in owners:
        emails = Email.objects.filter(owner_id=owner_id, folder='inbox')
        last_uid = emails.aggregate(m=models.Max('imap_uid'))['m']
        inbox, _ = MailFolder.objects.get_or_create(owner_id=owner_id, imap_name='INBOX',
                                                    defaults={'name': 'INBOX', 'last_uid': last_uid})
        emails.update(mail_folder=inbox)


class Migration(migrations.Migration):
    # Separate from 0003: on PostgreSQL the indexes created there cannot be built in the same
    # transaction as the row updates below ("pending trigger events")

    dependencies = [
        ('inbox', '0003_mail_folders'),
    ]

    operations = [
        migrations.RunPython(put_received_emails_into_inbox, migrations.RunPython.noop),
    ]
