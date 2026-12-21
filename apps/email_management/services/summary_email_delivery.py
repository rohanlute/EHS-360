
from django.core.mail import EmailMultiAlternatives
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.email_management.models import (
    EmailConfiguration,
    EmailConfigurationRecipient,
    EmailDeliveryLog,
)
from apps.email_management.services.summary_email_service import (
    SummaryEmailService,
)
from apps.email_management.services.summary_email_renderer import (
    SummaryEmailRenderer,
)


MAX_EMAIL_ATTEMPTS = 3


def build_summary_email(user, configuration):
    """
    Build one recipient-specific summary email.

    SummaryEmailService recalculates permissions and plant assignments
    at delivery time.
    """
    report = SummaryEmailService(
        user=user,
        configuration=configuration,
    ).build_report()

    html = SummaryEmailRenderer().render(report)

    subject = (
        f"EHS Notification Summary - "
        f"{configuration.configuration_name}"
    )

    return subject, html


def get_or_create_scheduled_log(
    configuration,
    user,
    scheduled_for,
):
    """
    Create or retrieve one unique scheduled delivery record.
    """
    try:
        with transaction.atomic():
            log, created = EmailDeliveryLog.objects.get_or_create(
                configuration=configuration,
                recipient=user,
                scheduled_for=scheduled_for,
                delivery_type="SCHEDULED",
                defaults={
                    "recipient_email": user.email or "",
                    "status": "PENDING",
                },
            )
            return log

    except IntegrityError:
        return EmailDeliveryLog.objects.get(
            configuration=configuration,
            recipient=user,
            scheduled_for=scheduled_for,
            delivery_type="SCHEDULED",
        )


def claim_delivery(log_id):
    """
    Atomically claim a delivery.

    SENT, SKIPPED and SENDING records are never claimed again.
    Failed deliveries can be retried up to MAX_EMAIL_ATTEMPTS.
    """
    with transaction.atomic():
        log = (
            EmailDeliveryLog.objects
            .select_for_update()
            .select_related("configuration", "recipient")
            .get(pk=log_id)
        )

        if log.status in ("SENT", "SKIPPED", "SENDING"):
            return None

        if log.status not in ("PENDING", "FAILED"):
            return None

        if log.attempt_count >= MAX_EMAIL_ATTEMPTS:
            log.status = "FAILED"
            log.error_message = (
                "Maximum delivery attempts reached."
            )
            log.save(update_fields=[
                "status",
                "error_message",
                "updated_at",
            ])
            return None

        # Test emails are allowed even when the configuration is paused.
        # Scheduled emails require an active configuration.
        if (
            log.delivery_type == "SCHEDULED"
            and not log.configuration.is_active
        ):
            log.status = "SKIPPED"
            log.error_message = (
                "Email configuration is inactive."
            )
            log.save(update_fields=[
                "status",
                "error_message",
                "updated_at",
            ])
            return None

        user = log.recipient

        if not user or not user.is_active or not user.email:
            log.status = "SKIPPED"
            log.error_message = (
                "Recipient is inactive or has no email address."
            )
            log.save(update_fields=[
                "status",
                "error_message",
                "updated_at",
            ])
            return None

        # Confirm the recipient is still explicitly mapped.
        if not EmailConfigurationRecipient.objects.filter(
            configuration=log.configuration,
            user=user,
        ).exists():
            log.status = "SKIPPED"
            log.error_message = (
                "Recipient mapping no longer exists."
            )
            log.save(update_fields=[
                "status",
                "error_message",
                "updated_at",
            ])
            return None

        log.status = "SENDING"
        log.attempt_count += 1
        log.recipient_email = user.email
        log.error_message = None

        log.save(update_fields=[
            "status",
            "attempt_count",
            "recipient_email",
            "error_message",
            "updated_at",
        ])

        return log


def deliver_log(log_id):
    """
    Send one email to one mapped recipient.

    No CC or BCC recipients are used.
    """
    log = claim_delivery(log_id)

    if not log:
        return {
            "success": False,
            "log_id": log_id,
            "message": "Delivery was not claimed.",
        }

    try:
        subject, html = build_summary_email(
            user=log.recipient,
            configuration=log.configuration,
        )

        message = EmailMultiAlternatives(
            subject=subject,
            body=(
                "Your EHS Notification Summary is available "
                "in HTML format. Please use an HTML-enabled "
                "email client to view the report."
            ),
            from_email=None,
            to=[log.recipient_email],
        )

        message.attach_alternative(html, "text/html")

        message.send(fail_silently=False)

        sent_at = timezone.now()

        EmailDeliveryLog.objects.filter(
            pk=log.pk,
            status="SENDING",
        ).update(
            status="SENT",
            subject=subject,
            sent_at=sent_at,
            error_message=None,
            updated_at=sent_at,
        )

        if log.delivery_type == "SCHEDULED":
            EmailConfiguration.objects.filter(
                pk=log.configuration_id
            ).update(
                last_sent_at=sent_at,
                last_error=None,
                updated_at=sent_at,
            )

        return {
            "success": True,
            "log_id": log.pk,
            "recipient": log.recipient_email,
        }

    except Exception as exc:
        failed_at = timezone.now()
        error = str(exc)[:5000]

        EmailDeliveryLog.objects.filter(
            pk=log.pk,
            status="SENDING",
        ).update(
            status="FAILED",
            error_message=error,
            updated_at=failed_at,
        )

        if log.delivery_type == "SCHEDULED":
            EmailConfiguration.objects.filter(
                pk=log.configuration_id
            ).update(
                last_error=error,
                updated_at=failed_at,
            )

        return {
            "success": False,
            "log_id": log.pk,
            "recipient": log.recipient_email,
            "error": error,
        }


def send_test_summary_email(configuration, user):
    """
    Send a test email only to one currently mapped recipient.

    Test emails are allowed when the configuration is inactive.
    """
    if not EmailConfigurationRecipient.objects.filter(
        configuration=configuration,
        user=user,
    ).exists():
        raise ValueError(
            "This user is not mapped to the selected configuration."
        )

    if not user.is_active or not user.email:
        raise ValueError(
            "The selected recipient is inactive or has no email address."
        )

    log = EmailDeliveryLog.objects.create(
        configuration=configuration,
        recipient=user,
        recipient_email=user.email,
        delivery_type="TEST",
        scheduled_for=None,
        status="PENDING",
    )

    return deliver_log(log.pk)
