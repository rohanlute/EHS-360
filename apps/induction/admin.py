from django.contrib import admin
from .models import InductionEmailConfig


@admin.register(InductionEmailConfig)
class InductionEmailConfigAdmin(admin.ModelAdmin):
    list_display = (
        'plant',
        'is_enabled',
        'created_by',
        'updated_at',
    )

    list_filter = (
        'plant',
        'is_enabled',
    )

    search_fields = (
        'plant__name',
    )

    filter_horizontal = (
        'departments',
        'roles',
        'employees',
    )
