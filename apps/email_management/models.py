
from django.db import models
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db.models import Q


class EmailConfiguration(models.Model):

    FREQUENCY_CHOICES = [
        ('DAILY', 'Daily'),
        ('WEEKLY', 'Weekly'),
        ('FIFTEEN_DAYS', '15 Days'),
        ('MONTHLY', 'Monthly'),
        ('QUARTERLY', 'Quarterly'),
        ('ANNUALLY', 'Annually'),
        ('CUSTOM', 'Customized Days'),
    ]

    WEEKDAY_CHOICES = [
        ('MONDAY', 'Monday'),
        ('TUESDAY', 'Tuesday'),
        ('WEDNESDAY', 'Wednesday'),
        ('THURSDAY', 'Thursday'),
        ('FRIDAY', 'Friday'),
        ('SATURDAY', 'Saturday'),
    ]

    configuration_name = models.CharField(
        max_length=150,
        unique=True
    )

    # Recipient selection
    plants = models.ManyToManyField(
        'organizations.Plant',
        blank=True,
        related_name='email_configurations'
    )

    departments = models.ManyToManyField(
        'organizations.Department',
        blank=True,
        related_name='email_configurations'
    )

    roles = models.ManyToManyField(
        'accounts.Role',
        blank=True,
        related_name='email_configurations'
    )

    # Selected recipients
    # Recipients are stored in EmailConfigurationRecipient.

    # EHS notification criteria
    criteria = models.JSONField(
        default=dict,
        blank=True
    )

    # Scheduling
    frequency = models.CharField(
        max_length=20,
        choices=FREQUENCY_CHOICES,
        default='WEEKLY'
    )

    exclude_sunday = models.BooleanField(
        default=False,
        help_text='Applicable only for Daily frequency.'
    )

    weekly_day = models.CharField(
        max_length=10,
        choices=WEEKDAY_CHOICES,
        null=True,
        blank=True,
        help_text='Applicable only for Weekly frequency.'
    )

    custom_days = models.PositiveIntegerField(
        null=True,
        blank=True
    )

    start_date = models.DateField()

    end_date = models.DateField(
        null=True,
        blank=True
    )

    send_time = models.TimeField()

    # Scheduler management
    next_execution = models.DateTimeField(
        null=True,
        blank=True,
        db_index=True
    )

    last_execution = models.DateTimeField(
        null=True,
        blank=True
    )

    last_sent_at = models.DateTimeField(
        null=True,
        blank=True
    )

    # Configuration status
    is_active = models.BooleanField(
        default=True,
        db_index=True
    )

    # Error tracking
    last_error = models.TextField(
        blank=True,
        null=True
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name='created_email_configurations'
    )

    created_at = models.DateTimeField(auto_now_add=True)

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Email Configuration'
        verbose_name_plural = 'Email Configurations'

        indexes = [
            models.Index(
                fields=['is_active', 'next_execution'],
                name='email_active_next_idx'
            ),
        ]

    def clean(self):
        super().clean()

        errors = {}

        # Daily validation
        if self.frequency != 'DAILY' and self.exclude_sunday:
            errors['exclude_sunday'] = (
                'Sunday exclusion is applicable only for Daily frequency.'
            )

        # Weekly validation
        if self.frequency == 'WEEKLY':
            if not self.weekly_day:
                errors['weekly_day'] = (
                    'Please select a weekday for Weekly frequency.'
                )
        elif self.weekly_day:
            errors['weekly_day'] = (
                'Weekday selection is applicable only for Weekly frequency.'
            )

        # Custom frequency validation
        if self.frequency == 'CUSTOM':
            if not self.custom_days or self.custom_days < 1:
                errors['custom_days'] = (
                    'Enter a valid interval of at least 1 day.'
                )
        elif self.custom_days:
            errors['custom_days'] = (
                'Customized days is applicable only for Custom frequency.'
            )

        # Date validation
        if self.end_date and self.end_date < self.start_date:
            errors['end_date'] = (
                'End date cannot be earlier than Start Date.'
            )

        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return self.configuration_name


class EmailConfigurationRecipient(models.Model):

    configuration = models.ForeignKey(
        EmailConfiguration,
        on_delete=models.CASCADE,
        related_name='recipients'
    )

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='email_configuration_recipients'
    )

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['configuration', 'user'],
                name='unique_email_config_recipient'
            )
        ]

        ordering = ['created_at']

        verbose_name = 'Email Configuration Recipient'
        verbose_name_plural = 'Email Configuration Recipients'

    def __str__(self):
        return f'{self.configuration} - {self.user}'






class EmailDeliveryLog(models.Model):

    STATUS_CHOICES = [
        ('PENDING', 'Pending'),
        ('SENDING', 'Sending'),
        ('SENT', 'Sent'),
        ('FAILED', 'Failed'),
        ('SKIPPED', 'Skipped'),
    ]

    DELIVERY_TYPE_CHOICES = [
        ('SCHEDULED', 'Scheduled'),
        ('TEST', 'Test'),
    ]

    configuration = models.ForeignKey(
        EmailConfiguration,
        on_delete=models.CASCADE,
        related_name='delivery_logs'
    )

    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='email_delivery_logs'
    )

    recipient_email = models.EmailField()

    delivery_type = models.CharField(
        max_length=20,
        choices=DELIVERY_TYPE_CHOICES,
        default='SCHEDULED'
    )

    # Scheduled execution time.
    # Null for test emails.
    scheduled_for = models.DateTimeField(
        null=True,
        blank=True,
        db_index=True
    )

    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default='PENDING',
        db_index=True
    )

    attempt_count = models.PositiveIntegerField(default=0)

    subject = models.CharField(
        max_length=255,
        blank=True
    )

    error_message = models.TextField(
        blank=True,
        null=True
    )

    sent_at = models.DateTimeField(
        null=True,
        blank=True
    )

    created_at = models.DateTimeField(auto_now_add=True)

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

        indexes = [
            models.Index(
                fields=['configuration', 'status'],
                name='email_log_config_status_idx'
            ),
            models.Index(
                fields=['recipient', 'created_at'],
                name='email_log_recipient_idx'
            ),
        ]

        constraints = [
            models.UniqueConstraint(
                fields=[
                    'configuration',
                    'recipient',
                    'scheduled_for'
                ],
                condition=models.Q(
                    delivery_type='SCHEDULED',
                    scheduled_for__isnull=False
                ),
                name='unique_scheduled_email_delivery'
            )
        ]

        verbose_name = 'Email Delivery Log'
        verbose_name_plural = 'Email Delivery Logs'

    def __str__(self):
        return (
            f'{self.configuration} - '
            f'{self.recipient_email} - '
            f'{self.status}'
        )
