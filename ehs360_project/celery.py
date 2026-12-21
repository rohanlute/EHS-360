
import os
from celery import Celery
from celery.schedules import crontab

os.environ.setdefault(
    'DJANGO_SETTINGS_MODULE',
    'ehs360_project.settings'
)

app = Celery('ehs360_project')

app.config_from_object(
    'django.conf:settings',
    namespace='CELERY'
)

app.autodiscover_tasks()


# Periodic tasks
app.conf.beat_schedule = {

    # Investigation overdue notifications
    'check-investigation-overdue': {
        'task': 'apps.notifications.tasks.send_investigation_overdue_notifications',
        'schedule': crontab(hour=11, minute=0),
    },

    # Automatically create inspection schedules
    'auto-create-inspection-schedules': {
        'task': 'apps.inspections.tasks.auto_create_inspection_schedules',
        'schedule': crontab(hour=0, minute=0),
    },

    'process-due-summary-emails': {
        'task': (
            'apps.email_management.tasks.'
            'process_due_summary_emails'
        ),
        'schedule': 60.0,
    },
}

@app.task(bind=True)
def debug_task(self):
    print(f'Request: {self.request!r}')