
import calendar

from datetime import datetime, timedelta

from celery import shared_task
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from apps.email_management.models import (
    EmailConfiguration,
    EmailConfigurationRecipient,
    EmailDeliveryLog,
)

from apps.email_management.services.summary_email_delivery import (
    get_or_create_scheduled_log,
    deliver_log,
    MAX_EMAIL_ATTEMPTS,
)


WEEKDAY_NUMBERS = {
    "MONDAY": 0,
    "TUESDAY": 1,
    "WEDNESDAY": 2,
    "THURSDAY": 3,
    "FRIDAY": 4,
    "SATURDAY": 5,
}


def make_execution_datetime(day, send_time):
    """
    Convert a local date and time into an aware datetime.
    """
    local_tz = timezone.get_current_timezone()
    naive = datetime.combine(day, send_time)

    return timezone.make_aware(naive, local_tz)


def add_months(day, months, anchor_day=None):
    """
    Add calendar months while preserving the original day of month
    where possible.

    Example:
        31 January -> 28 February -> 31 March
    """
    target_day = anchor_day or day.day

    month_index = day.month - 1 + months
    year = day.year + month_index // 12
    month = month_index % 12 + 1

    last_day = calendar.monthrange(year, month)[1]

    return day.replace(
        year=year,
        month=month,
        day=min(target_day, last_day),
    )


def next_execution_after(configuration, previous_execution):
    """
    Calculate the next scheduled execution.
    """
    previous_local = timezone.localtime(previous_execution)
    day = previous_local.date()
    frequency = configuration.frequency

    if frequency == "DAILY":
        next_day = day + timedelta(days=1)

        if configuration.exclude_sunday:
            while next_day.weekday() == 6:
                next_day += timedelta(days=1)

    elif frequency == "WEEKLY":
        if not configuration.weekly_day:
            raise ValueError(
                "Weekly schedule requires weekly_day."
            )

        target = WEEKDAY_NUMBERS[configuration.weekly_day]

        days_ahead = (target - day.weekday()) % 7

        if days_ahead == 0:
            days_ahead = 7

        next_day = day + timedelta(days=days_ahead)

    elif frequency == "FIFTEEN_DAYS":
        next_day = day + timedelta(days=15)

    elif frequency == "CUSTOM":
        if not configuration.custom_days:
            raise ValueError(
                "Custom schedule requires custom_days."
            )

        next_day = day + timedelta(
            days=configuration.custom_days
        )

    elif frequency in ("MONTHLY", "QUARTERLY", "ANNUALLY"):
        months = {
            "MONTHLY": 1,
            "QUARTERLY": 3,
            "ANNUALLY": 12,
        }[frequency]

        # Keep the original start-date day as the monthly anchor.
        anchor_day = configuration.start_date.day

        next_day = add_months(
            day,
            months,
            anchor_day=anchor_day,
        )

    else:
        raise ValueError(
            f"Unsupported frequency: {frequency}"
        )

    return make_execution_datetime(
        next_day,
        configuration.send_time,
    )


def initial_execution(configuration, now=None):
    """
    Calculate the first eligible execution.

    Missed dates before today are skipped.

    If today's scheduled time has already passed, today's execution
    is still returned. The scheduler will send it immediately.
    """
    now = now or timezone.now()
    today = timezone.localdate(now)

    first_day = max(
        configuration.start_date,
        today,
    )

    frequency = configuration.frequency

    if frequency == "DAILY":
        first_execution_day = first_day

        if configuration.exclude_sunday:
            while first_execution_day.weekday() == 6:
                first_execution_day += timedelta(days=1)

    elif frequency == "WEEKLY":
        if not configuration.weekly_day:
            raise ValueError(
                "Weekly schedule requires weekly_day."
            )

        target = WEEKDAY_NUMBERS[configuration.weekly_day]

        days_ahead = (target - first_day.weekday()) % 7

        first_execution_day = (
            first_day + timedelta(days=days_ahead)
        )

    else:
        # For other frequencies, start_date is the first occurrence.
        # Advance until the occurrence is today or a future date.
        first_execution_day = configuration.start_date

        while first_execution_day < today:
            current_execution = make_execution_datetime(
                first_execution_day,
                configuration.send_time,
            )

            next_execution = next_execution_after(
                configuration,
                current_execution,
            )

            first_execution_day = timezone.localtime(
                next_execution
            ).date()

    return make_execution_datetime(
        first_execution_day,
        configuration.send_time,
    )




def recalculate_next_execution(configuration, now=None):
    """
    Recalculate the next execution after a configuration edit.

    Allows a second email on the same date when the schedule
    is deliberately changed to a different time.
    """

    now = now or timezone.now()

    # Calculate the next eligible occurrence using the updated
    # start date, frequency and send time.
    scheduled_for = initial_execution(
        configuration,
        now=now,
    )

    scheduled_for = skip_missed_executions(
        configuration,
        scheduled_for,
        now,
    )

    # Respect the configured end date.
    if (
        configuration.end_date
        and timezone.localtime(scheduled_for).date()
        > configuration.end_date
    ):
        return None

    return scheduled_for




def skip_missed_executions(configuration, scheduled_for, now):
    """
    Skip executions whose local calendar date is before today.

    Do not skip today's execution just because its send_time has passed.
    This supports immediate delivery when the scheduler starts late.
    """
    today = timezone.localdate(now)

    while timezone.localtime(scheduled_for).date() < today:
        scheduled_for = next_execution_after(
            configuration,
            scheduled_for,
        )

    return scheduled_for


def process_configuration(configuration_id, now=None):
    """
    Initialize and process one due configuration.

    Schedule advancement and creation of all recipient delivery logs
    happen in the same transaction.

    Actual email sending happens after the transaction commits.
    """
    now = now or timezone.now()

    delivery_log_ids = []
    scheduled_for = None

    with transaction.atomic():
        configuration = (
            EmailConfiguration.objects
            .select_for_update()
            .get(pk=configuration_id)
        )

        if not configuration.is_active:
            return {
                "status": "inactive",
                "configuration_id": configuration_id,
            }

        if configuration.next_execution is None:
            scheduled_for = initial_execution(
                configuration,
                now=now,
            )
        else:
            scheduled_for = configuration.next_execution

            scheduled_for = skip_missed_executions(
                configuration,
                scheduled_for,
                now,
            )

        # The next execution is beyond the configured end date.
        if (
            configuration.end_date
            and timezone.localtime(scheduled_for).date()
            > configuration.end_date
        ):
            pending_exists = EmailDeliveryLog.objects.filter(
                configuration=configuration,
                delivery_type="SCHEDULED",
                status__in=["PENDING", "FAILED"],
                attempt_count__lt=MAX_EMAIL_ATTEMPTS,
            ).exists()

            if pending_exists:
                return {
                    "status": "waiting_for_pending_deliveries",
                    "configuration_id": configuration_id,
                }

            configuration.is_active = False
            configuration.save(update_fields=[
                "is_active",
                "updated_at",
            ])

            return {
                "status": "expired",
                "configuration_id": configuration_id,
            }

        if scheduled_for > now:
            # Save an adjusted next execution if missed dates were skipped.
            if configuration.next_execution != scheduled_for:
                configuration.next_execution = scheduled_for
                configuration.save(update_fields=[
                    "next_execution",
                    "updated_at",
                ])

            return {
                "status": "not_due",
                "configuration_id": configuration_id,
                "next_execution": scheduled_for.isoformat(),
            }

        # Re-read mapped recipients inside the transaction.
        recipient_ids = list(
            EmailConfigurationRecipient.objects.filter(
                configuration=configuration
            ).values_list("user_id", flat=True)
        )

        User = get_user_model()

        users = User.objects.filter(
            pk__in=recipient_ids,
            is_active=True,
        ).exclude(
            email__isnull=True
        ).exclude(
            email=""
        )

        # Create all logs before advancing the schedule.
        for user in users:
            log = get_or_create_scheduled_log(
                configuration=configuration,
                user=user,
                scheduled_for=scheduled_for,
            )

            delivery_log_ids.append(log.pk)

        configuration.last_execution = scheduled_for

        configuration.next_execution = next_execution_after(
            configuration,
            scheduled_for,
        )

        # Do not deactivate here, even if next_execution is
        # beyond end_date. The final execution's logs must be
        # allowed to send while the configuration remains active.

        configuration.save(update_fields=[
            "last_execution",
            "next_execution",
            "updated_at",
        ])

    # The transaction has committed. Delivery logs now exist in the DB.
    return {
        "status": "processed",
        "configuration_id": configuration_id,
        "scheduled_for": scheduled_for.isoformat(),
        "recipient_count": len(delivery_log_ids),
        "delivery_log_ids": delivery_log_ids,
    }


def process_pending_summary_deliveries():
    """
    Process pending and failed scheduled deliveries.

    This also recovers PENDING logs left behind if a worker stopped
    after schedule advancement but before sending all emails.
    """
    log_ids = list(
        EmailDeliveryLog.objects.filter(
            delivery_type="SCHEDULED",
            status__in=["PENDING", "FAILED"],
            attempt_count__lt=MAX_EMAIL_ATTEMPTS,
        )
        .order_by("created_at")
        .values_list("pk", flat=True)[:500]
    )

    results = []

    for log_id in log_ids:
        try:
            results.append(
                deliver_log(log_id)
            )

        except Exception as exc:
            results.append({
                "log_id": log_id,
                "success": False,
                "error": str(exc),
            })

    return results


@shared_task(
    name="apps.email_management.tasks.process_due_summary_emails"
)
def process_due_summary_emails():
    """
    Main scheduled task.

    Runs every minute:
    1. Finds active configurations.
    2. Initializes schedules where necessary.
    3. Processes due executions.
    4. Recovers pending and retryable failed deliveries.
    """
    now = timezone.now()

    configuration_ids = list(
        EmailConfiguration.objects.filter(
            is_active=True,
        ).values_list("id", flat=True)
    )

    configuration_results = []

    for configuration_id in configuration_ids:
        try:
            configuration_results.append(
                process_configuration(
                    configuration_id,
                    now=now,
                )
            )

        except Exception as exc:
            configuration_results.append({
                "configuration_id": configuration_id,
                "status": "error",
                "error": str(exc),
            })

    delivery_results = process_pending_summary_deliveries()

    return {
        "configurations": configuration_results,
        "deliveries": delivery_results,
    }
