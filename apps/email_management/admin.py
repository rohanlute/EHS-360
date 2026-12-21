from django.contrib import admin
from .models import EmailConfiguration, EmailConfigurationRecipient


@admin.register(EmailConfiguration)
class EmailConfigurationAdmin(admin.ModelAdmin):

    list_display = (
        'configuration_name',
        'frequency',
        'start_date',
        'end_date',
        'send_time',
        'is_active',
        'next_execution',
        'created_by',
    )

    list_filter = (
        'is_active',
        'frequency',
        'start_date',
    )

    search_fields = ('configuration_name',)

    filter_horizontal = (
        'plants',
        'departments',
        'roles',
    )

    readonly_fields = (
        'next_execution',
        'last_execution',
        'last_sent_at',
        'last_error',
        'created_at',
        'updated_at',
    )


@admin.register(EmailConfigurationRecipient)
class EmailConfigurationRecipientAdmin(admin.ModelAdmin):
    list_display = (
        'configuration',
        'user',
        'created_at',
    )

    search_fields = (
        'configuration__configuration_name',
        'user__username',
        'user__email',
    )