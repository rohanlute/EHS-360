
import json

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import render, redirect, get_object_or_404
from django.views.decorators.http import require_GET, require_POST
from apps.email_management.tasks import recalculate_next_execution
from apps.organizations.models import Plant, Department
from apps.accounts.models import Role
from apps.hazards.models import Hazard
from apps.accidents.models import Incident, IncidentType
from apps.inspections.models import (
    InspectionCategory,
    InspectionTemplate,
    InspectionSchedule,
)
from .models import EmailConfiguration, EmailConfigurationRecipient
from apps.email_management.services.summary_email_delivery import (
    send_test_summary_email,
)


User = get_user_model()

PERMISSION_CODE = 'ACCESS_EMAIL_CONFIGURATION'


# ============================================================
# COMMON HELPERS
# ============================================================

def has_email_configuration_permission(user):
    return (
        user.is_authenticated
        and user.has_permission(PERMISSION_CODE)
    )


def get_selected_ids(request, parameter, method='GET'):
    """
    Read multiple selected IDs from GET or POST.

    Example:
        plants=1&plants=2
    """

    data = request.GET if method == 'GET' else request.POST

    ids = []

    for value in data.getlist(parameter):
        try:
            ids.append(int(value))
        except (TypeError, ValueError):
            continue

    return list(set(ids))


def permission_denied_response():
    return JsonResponse(
        {
            'success': False,
            'message': 'You do not have permission to access Email Configuration.'
        },
        status=403
    )


def get_error_message(error):
    if hasattr(error, 'message_dict'):
        return '; '.join(
            message
            for field_errors in error.message_dict.values()
            for message in field_errors
        )

    if hasattr(error, 'messages'):
        return '; '.join(error.messages)

    return str(error)


# ============================================================
# PLANT API
# ============================================================

@login_required
@require_GET
def email_plants_api(request):

    if not has_email_configuration_permission(request.user):
        return permission_denied_response()

    plants = Plant.objects.filter(
        is_active=True
    ).order_by('name')

    data = [
        {
            'id': plant.id,
            'name': plant.name,
            'code': plant.code,
        }
        for plant in plants
    ]

    return JsonResponse({
        'success': True,
        'count': len(data),
        'results': data,
    })


# ============================================================
# DEPARTMENT API
# ============================================================

@login_required
@require_GET
def email_departments_api(request):

    if not has_email_configuration_permission(request.user):
        return permission_denied_response()

    departments = Department.objects.filter(
        is_active=True
    ).order_by('name')

    data = [
        {
            'id': department.id,
            'name': department.name,
            'code': department.code,
        }
        for department in departments
    ]

    return JsonResponse({
        'success': True,
        'count': len(data),
        'results': data,
    })


# ============================================================
# ROLE API
# ============================================================

@login_required
@require_GET
def email_roles_api(request):

    if not has_email_configuration_permission(request.user):
        return permission_denied_response()

    roles = Role.objects.all().order_by('name')

    data = [
        {
            'id': role.id,
            'name': role.name,
        }
        for role in roles
    ]

    return JsonResponse({
        'success': True,
        'count': len(data),
        'results': data,
    })


# ============================================================
# USER API
# ============================================================

@login_required
@require_GET
def email_users_api(request):

    if not has_email_configuration_permission(request.user):
        return permission_denied_response()

    plant_ids = get_selected_ids(request, 'plant_ids')
    department_ids = get_selected_ids(request, 'department_ids')
    role_ids = get_selected_ids(request, 'role_ids')

    users = User.objects.filter(
        is_active=True,
        is_active_employee=True,
    ).exclude(
        email__isnull=True
    ).exclude(
        email=''
    )

    # Plant filter: primary plant OR assigned plants.
    if plant_ids:
        users = users.filter(
            Q(plant_id__in=plant_ids) |
            Q(assigned_plants__id__in=plant_ids)
        )

    # Department filter.
    if department_ids:
        users = users.filter(
            department_id__in=department_ids
        )

    # Role filter.
    if role_ids:
        users = users.filter(
            role_id__in=role_ids
        )

    users = users.select_related(
        'plant',
        'department',
        'role',
    ).distinct().order_by(
        'first_name',
        'last_name',
        'username',
    )

    data = []

    for user in users:
        all_plants = user.get_all_plants()

        data.append({
            'id': user.id,
            'name': user.get_full_name() or user.username,
            'username': user.username,
            'email': user.email,

            # Primary Plant
            'plant': user.plant.name if user.plant else '',

            # All assigned Plants, including primary Plant
            'plants': [
                {
                    'id': plant.id,
                    'name': plant.name,
                    'code': plant.code,
                }
                for plant in all_plants
            ],

            'department': user.department.name if user.department else '',
            'role': user.role.name if user.role else '',
        })

    return JsonResponse({
        'success': True,
        'count': len(data),
        'results': data,
    })


# ============================================================
# EMAIL CONFIGURATION LIST
# ============================================================


@login_required
def email_configuration_list(request):

    if not has_email_configuration_permission(request.user):
        return permission_denied_response()

    configurations = (
        EmailConfiguration.objects
        .prefetch_related(
            'plants',
            'departments',
            'roles',
        )
        .order_by('-created_at')
    )

    configuration_ids = list(
        configurations.values_list('id', flat=True)
    )

    recipient_records = (
        EmailConfigurationRecipient.objects
        .filter(configuration_id__in=configuration_ids)
        .select_related('user')
    )

    recipients_map = {}

    for record in recipient_records:
        recipients_map.setdefault(
            record.configuration_id, []
        ).append(record.user)

    for configuration in configurations:
        configuration.selected_recipients = (
            recipients_map.get(configuration.id, [])
        )

    context = {
        'configurations': configurations,
        'active_count': configurations.filter(is_active=True).count(),
        'inactive_count': configurations.filter(is_active=False).count(),
    }

    return render(
        request,
        'email_management/email_configuration_list.html',
        context
    )



# ============================================================
# EMAIL CONFIGURATION CREATE / SAVE
# ============================================================

@login_required
def email_configuration_create(request):

    if not has_email_configuration_permission(request.user):
        return permission_denied_response()

    if request.method == 'GET':
        return render(
            request,
            'email_management/email_configuration_form.html'
        )

    if request.method != 'POST':
        return JsonResponse({
            'success': False,
            'message': 'Invalid request method.'
        }, status=405)

    try:

        with transaction.atomic():

            # ------------------------------------------------
            # BASIC CONFIGURATION DETAILS
            # ------------------------------------------------

            configuration_name = request.POST.get(
                'configuration_name', ''
            ).strip()

            frequency = request.POST.get('frequency', '').strip()

            start_date = request.POST.get('start_date') or None
            end_date = request.POST.get('end_date') or None
            send_time = request.POST.get('send_time') or None

            if not configuration_name:
                raise ValidationError(
                    'Configuration name is required.'
                )

            if EmailConfiguration.objects.filter(
                configuration_name__iexact=configuration_name
            ).exists():
                raise ValidationError(
                    'This configuration name already exists.'
                )

            # ------------------------------------------------
            # SCHEDULE DETAILS
            # ------------------------------------------------

            exclude_sunday = (
                request.POST.get('exclude_sunday') == 'on'
            )

            weekly_day = (
                request.POST.get('weekly_day') or None
            )

            custom_days = (
                request.POST.get('custom_days') or None
            )

            is_active = (
                request.POST.get('is_active') == 'on'
            )

            configuration = EmailConfiguration(
                configuration_name=configuration_name,
                frequency=frequency,
                start_date=start_date,
                end_date=end_date,
                send_time=send_time,
                exclude_sunday=exclude_sunday,
                weekly_day=weekly_day,
                custom_days=custom_days,
                is_active=is_active,
                created_by=request.user,
            )

            configuration.full_clean()
            configuration.save()

            # ------------------------------------------------
            # SELECTED PLANTS
            # ------------------------------------------------

            plant_ids = get_selected_ids(
                request, 'plants', method='POST'
            )

            selected_plants = Plant.objects.filter(
                id__in=plant_ids,
                is_active=True
            )

            configuration.plants.set(selected_plants)

            # ------------------------------------------------
            # SELECTED DEPARTMENTS
            # ------------------------------------------------

            department_ids = get_selected_ids(
                request, 'departments', method='POST'
            )

            selected_departments = Department.objects.filter(
                id__in=department_ids,
                is_active=True
            )

            configuration.departments.set(selected_departments)

            # ------------------------------------------------
            # SELECTED ROLES
            # ------------------------------------------------

            role_ids = get_selected_ids(
                request, 'roles', method='POST'
            )

            selected_roles = Role.objects.filter(
                id__in=role_ids
            )

            configuration.roles.set(selected_roles)

            # ------------------------------------------------
            # NOTIFICATION CRITERIA
            # ------------------------------------------------

            criteria_raw = request.POST.get(
                'criteria', '{}'
            )

            try:
                criteria = json.loads(criteria_raw)
            except (json.JSONDecodeError, TypeError):
                raise ValidationError(
                    'Invalid notification criteria JSON.'
                )

            if not isinstance(criteria, dict):
                raise ValidationError(
                    'Notification criteria must be a JSON object.'
                )

            configuration.criteria = criteria

            configuration.save(
                update_fields=['criteria']
            )

            # ------------------------------------------------
            # SELECTED RECIPIENTS
            # ------------------------------------------------

            recipient_ids = get_selected_ids(
                request, 'recipients', method='POST'
            )

            if not recipient_ids:
                raise ValidationError(
                    'Please select at least one email recipient.'
                )

            recipients = User.objects.filter(
                id__in=recipient_ids,
                is_active=True,
                is_active_employee=True,
            ).exclude(
                email__isnull=True
            ).exclude(
                email=''
            )

            # Apply the same recipient filters selected in UI.
            if plant_ids:
                recipients = recipients.filter(
                    Q(plant_id__in=plant_ids) |
                    Q(assigned_plants__id__in=plant_ids)
                )

            if department_ids:
                recipients = recipients.filter(
                    department_id__in=department_ids
                )

            if role_ids:
                recipients = recipients.filter(
                    role_id__in=role_ids
                )

            recipients = recipients.distinct()

            valid_recipient_ids = set(
                recipients.values_list('id', flat=True)
            )

            invalid_recipient_ids = (
                set(recipient_ids) - valid_recipient_ids
            )

            if invalid_recipient_ids:
                raise ValidationError(
                    'One or more selected recipients are inactive, '
                    'do not have an email address, or do not match '
                    'the selected recipient filters.'
                )

            EmailConfigurationRecipient.objects.bulk_create([
                EmailConfigurationRecipient(
                    configuration=configuration,
                    user=user
                )
                for user in recipients
            ])

        messages.success(
            request,
            'Email configuration created successfully.'
        )

        return redirect(
            'email_management:email_configuration_list'
        )

    except ValidationError as error:

        messages.error(
            request,
            get_error_message(error)
        )

    except Exception as error:

        messages.error(
            request,
            f'Unable to save Email Configuration: {str(error)}'
        )

    return render(
        request,
        'email_management/email_configuration_form.html'
    )




@login_required
def email_configuration_detail(request, pk):
    if not has_email_configuration_permission(request.user):
        return permission_denied_response()

    config = get_object_or_404(
        EmailConfiguration.objects.prefetch_related(
            'plants',
            'departments',
            'roles',
        ),
        pk=pk
    )

    # --------------------------------------------------
    # RECIPIENTS
    # --------------------------------------------------

    recipient_records = (
        EmailConfigurationRecipient.objects
        .filter(configuration=config)
        .select_related('user')
    )

    selected_recipients = [
        record.user for record in recipient_records
    ]

    # --------------------------------------------------
    # SAVED CRITERIA
    # --------------------------------------------------

    criteria = config.criteria or {}

    hazard_criteria = criteria.get('hazard') or {}
    injury_criteria = criteria.get('injury') or {}
    inspection_criteria = criteria.get('inspection') or {}

    # --------------------------------------------------
    # COMMON HELPERS
    # --------------------------------------------------

    def normalize_values(values):
        if values is None or values == '':
            return []

        if isinstance(values, (list, tuple, set)):
            return [
                str(value)
                for value in values
                if value is not None and value != ''
            ]

        return [str(values)]

    def get_choice_labels(values, choices):
        values = normalize_values(values)

        if not values:
            return ['All']

        choice_map = {
            str(value): str(label)
            for value, label in choices
        }

        return [
            choice_map.get(
                value,
                value.replace('_', ' ').title()
            )
            for value in values
        ]

    def get_model_labels(
        values,
        queryset,
        label_field,
        include_code=False
    ):
        values = normalize_values(values)

        if not values:
            return ['All']

        valid_ids = []

        for value in values:
            try:
                valid_ids.append(int(value))
            except (TypeError, ValueError):
                continue

        objects = queryset.filter(
            id__in=valid_ids
        )

        label_map = {}

        for obj in objects:
            label = str(getattr(obj, label_field))

            if include_code:
                code = getattr(obj, 'template_code', None)
                if code:
                    label = f'{code} - {label}'

            label_map[str(obj.id)] = label

        return [
            label_map.get(
                value,
                f'Unavailable (ID: {value})'
            )
            for value in values
        ]

    # --------------------------------------------------
    # HAZARD EFFECTIVE STATUS CHOICES
    # --------------------------------------------------

    hazard_status_choices = [
        ('REPORTED', 'Reported'),
        ('ACTION_ASSIGNED', 'Action Assigned'),
        ('OVERDUE', 'Overdue'),
        ('CLOSED', 'Closed'),
        ('CLOSED_LATE', 'Closed Late'),
    ]

    # --------------------------------------------------
    # HAZARD CRITERIA
    # --------------------------------------------------

    hazard_items = [
        {
            'label': 'Hazard Type',
            'icon': 'fas fa-exclamation-triangle',
            'values': get_choice_labels(
                hazard_criteria.get('type'),
                Hazard.HAZARD_TYPE_CHOICES
            ),
        },
        {
            'label': 'Risk Level',
            'icon': 'fas fa-shield-alt',
            'values': get_choice_labels(
                hazard_criteria.get('risk'),
                Hazard.SEVERITY_CHOICES
            ),
        },
        {
            'label': 'Status',
            'icon': 'fas fa-tasks',
            'values': get_choice_labels(
                hazard_criteria.get('status'),
                hazard_status_choices
            ),
        },
    ]

    # --------------------------------------------------
    # INJURY CRITERIA
    # --------------------------------------------------

    injury_items = [
        {
            'label': 'Injury Type',
            'icon': 'fas fa-user-injured',
            'values': get_model_labels(
                injury_criteria.get('type'),
                IncidentType.objects.all(),
                'name'
            ),
        },
        {
            'label': 'Status',
            'icon': 'fas fa-tasks',
            'values': get_choice_labels(
                injury_criteria.get('status'),
                Incident.STATUS_CHOICES
            ),
        },
    ]

    # --------------------------------------------------
    # INSPECTION CRITERIA
    # --------------------------------------------------

    inspection_items = [
        {
            'label': 'Inspection Category',
            'icon': 'fas fa-folder',
            'values': get_model_labels(
                inspection_criteria.get('category'),
                InspectionCategory.objects.all(),
                'category_name'
            ),
        },
        {
            'label': 'Inspection Template',
            'icon': 'fas fa-clipboard-list',
            'values': get_model_labels(
                inspection_criteria.get('template_type'),
                InspectionTemplate.objects.all(),
                'template_name',
                include_code=True
            ),
        },
        {
            'label': 'Status',
            'icon': 'fas fa-tasks',
            'values': get_choice_labels(
                inspection_criteria.get('status'),
                InspectionSchedule.STATUS_CHOICES
            ),
        },
    ]

    # --------------------------------------------------
    # FINAL DISPLAY STRUCTURE
    # --------------------------------------------------

    criteria_display = [
        {
            'title': 'Hazard',
            'subtitle': 'Hazard notification filters',
            'icon': 'fas fa-exclamation-triangle',
            'items': hazard_items,
        },
        {
            'title': 'Injury',
            'subtitle': 'Injury notification filters',
            'icon': 'fas fa-user-injured',
            'items': injury_items,
        },
        {
            'title': 'Inspection',
            'subtitle': 'Inspection notification filters',
            'icon': 'fas fa-clipboard-check',
            'items': inspection_items,
        },
    ]

    context = {
        'config': config,
        'selected_recipients': selected_recipients,
        'criteria_display': criteria_display,
    }

    return render(
        request,
        'email_management/email_configuration_detail.html',
        context
    )





@login_required
def email_configuration_edit(request, pk):

    if not has_email_configuration_permission(request.user):
        return permission_denied_response()

    config = get_object_or_404(
        EmailConfiguration.objects.prefetch_related(
            'plants',
            'departments',
            'roles',
        ),
        pk=pk
    )

    def get_form_context():
        recipient_ids = list(
            EmailConfigurationRecipient.objects.filter(
                configuration=config
            ).values_list('user_id', flat=True)
        )

        return {
            'config': config,
            'is_edit': True,
            'selected_plant_ids': list(
                config.plants.values_list('id', flat=True)
            ),
            'selected_department_ids': list(
                config.departments.values_list('id', flat=True)
            ),
            'selected_role_ids': list(
                config.roles.values_list('id', flat=True)
            ),
            'selected_recipient_ids': recipient_ids,
            'criteria_data': config.criteria or {},
        }

    if request.method == 'GET':
        return render(
            request,
            'email_management/email_configuration_edit.html',
            get_form_context()
        )

    if request.method != 'POST':
        return JsonResponse({
            'success': False,
            'message': 'Invalid request method.'
        }, status=405)

    try:
        with transaction.atomic():

            # -----------------------------------------
            # BASIC DETAILS
            # -----------------------------------------

            configuration_name = request.POST.get(
                'configuration_name', ''
            ).strip()

            if not configuration_name:
                raise ValidationError(
                    'Configuration name is required.'
                )

            duplicate = EmailConfiguration.objects.filter(
                configuration_name__iexact=configuration_name
            ).exclude(pk=config.pk).exists()

            if duplicate:
                raise ValidationError(
                    'This configuration name already exists.'
                )

            frequency = request.POST.get('frequency', '').strip()

            start_date = request.POST.get('start_date') or None
            end_date = request.POST.get('end_date') or None
            send_time = request.POST.get('send_time') or None

            exclude_sunday = (
                request.POST.get('exclude_sunday') == 'on'
            )

            weekly_day = (
                request.POST.get('weekly_day') or None
            )

            custom_days = (
                request.POST.get('custom_days') or None
            )

            is_active = (
                request.POST.get('is_active') == 'on'
            )

            # -----------------------------------------
            # NOTIFICATION CRITERIA
            # -----------------------------------------

            try:
                criteria = json.loads(
                    request.POST.get('criteria', '{}')
                )
            except (json.JSONDecodeError, TypeError):
                raise ValidationError(
                    'Invalid notification criteria.'
                )

            if not isinstance(criteria, dict):
                raise ValidationError(
                    'Notification criteria must be a JSON object.'
                )

            # -----------------------------------------
            # SELECTED IDs
            # -----------------------------------------

            plant_ids = get_selected_ids(
                request, 'plants', method='POST'
            )

            department_ids = get_selected_ids(
                request, 'departments', method='POST'
            )

            role_ids = get_selected_ids(
                request, 'roles', method='POST'
            )

            recipient_ids = get_selected_ids(
                request, 'recipients', method='POST'
            )

            if not recipient_ids:
                raise ValidationError(
                    'Please select at least one email recipient.'
                )

            # -----------------------------------------
            # VALIDATE MASTER RECORDS
            # -----------------------------------------

            selected_plants = Plant.objects.filter(
                id__in=plant_ids,
                is_active=True
            )

            if selected_plants.count() != len(plant_ids):
                raise ValidationError(
                    'One or more selected plants are invalid or inactive.'
                )

            selected_departments = Department.objects.filter(
                id__in=department_ids,
                is_active=True
            )

            if selected_departments.count() != len(department_ids):
                raise ValidationError(
                    'One or more selected departments are invalid or inactive.'
                )

            selected_roles = Role.objects.filter(
                id__in=role_ids
            )

            if selected_roles.count() != len(role_ids):
                raise ValidationError(
                    'One or more selected roles are invalid.'
                )

            # -----------------------------------------
            # VALIDATE RECIPIENTS
            # -----------------------------------------

            recipients = User.objects.filter(
                id__in=recipient_ids,
                is_active=True,
                is_active_employee=True,
            ).exclude(
                email__isnull=True
            ).exclude(
                email=''
            )

            if plant_ids:
                recipients = recipients.filter(
                    Q(plant_id__in=plant_ids) |
                    Q(assigned_plants__id__in=plant_ids)
                )

            if department_ids:
                recipients = recipients.filter(
                    department_id__in=department_ids
                )

            if role_ids:
                recipients = recipients.filter(
                    role_id__in=role_ids
                )

            recipients = recipients.distinct()

            valid_recipient_ids = set(
                recipients.values_list('id', flat=True)
            )

            if set(recipient_ids) != valid_recipient_ids:
                raise ValidationError(
                    'One or more selected recipients are inactive, '
                    'have no email address, or do not match the filters.'
                )

            # -----------------------------------------
            # UPDATE CONFIGURATION
            # -----------------------------------------

            config.configuration_name = configuration_name
            config.frequency = frequency
            config.start_date = start_date
            config.end_date = end_date
            config.send_time = send_time
            config.exclude_sunday = exclude_sunday
            config.weekly_day = weekly_day
            config.custom_days = custom_days
            config.is_active = is_active
            config.criteria = criteria

            config.full_clean()
            # Recalculate next execution using the updated schedule.
            config.next_execution = recalculate_next_execution(config)
            config.save()

            # -----------------------------------------
            # UPDATE MANY-TO-MANY RELATIONS
            # -----------------------------------------

            config.plants.set(selected_plants)
            config.departments.set(selected_departments)
            config.roles.set(selected_roles)

            # -----------------------------------------
            # REPLACE RECIPIENT MAPPINGS
            # -----------------------------------------

            EmailConfigurationRecipient.objects.filter(
                configuration=config
            ).delete()

            EmailConfigurationRecipient.objects.bulk_create([
                EmailConfigurationRecipient(
                    configuration=config,
                    user=user
                )
                for user in recipients
            ])

        messages.success(
            request,
            'Email configuration updated successfully.'
        )

        return redirect(
            'email_management:email_configuration_list'
        )

    except ValidationError as error:
        messages.error(
            request,
            get_error_message(error)
        )

    except Exception as error:
        messages.error(
            request,
            f'Unable to update Email Configuration: {str(error)}'
        )

    return render(
        request,
        'email_management/email_configuration_edit.html',
        get_form_context()
    )






@login_required
@require_POST
def toggle_email_configuration(request, pk):

    if not has_email_configuration_permission(request.user):
        return permission_denied_response()

    configuration = get_object_or_404(
        EmailConfiguration,
        pk=pk
    )

    configuration.is_active = not configuration.is_active

    configuration.save(update_fields=['is_active', 'updated_at'])

    return JsonResponse({
        'success': True,
        'is_active': configuration.is_active,
        'status': 'Active' if configuration.is_active else 'Paused',
        'message': (
            'Email sending resumed successfully.'
            if configuration.is_active
            else 'Email sending paused successfully.'
        )
    })



# ============================================================
# HAZARD NOTIFICATION CRITERIA API
# ============================================================


@login_required
@require_GET
def email_hazard_criteria_api(request):

    if not has_email_configuration_permission(request.user):
        return permission_denied_response()

    hazard_status_choices = [
        ('REPORTED', 'Reported'),
        ('ACTION_ASSIGNED', 'Action Assigned'),
        ('OVERDUE', 'Overdue'),
        ('CLOSED', 'Closed'),
        ('CLOSED_LATE', 'Closed Late'),
    ]

    return JsonResponse({
        'success': True,
        'data': {
            'type': [
                {
                    'value': value,
                    'label': label
                }
                for value, label in Hazard.HAZARD_TYPE_CHOICES
            ],

            'risk': [
                {
                    'value': value,
                    'label': label
                }
                for value, label in Hazard.SEVERITY_CHOICES
            ],

            'status': [
                {
                    'value': value,
                    'label': label
                }
                for value, label in hazard_status_choices
            ],
        }
    })



# ============================================================
# INJURY NOTIFICATION CRITERIA API
# ============================================================

@login_required
@require_GET
def email_injury_criteria_api(request):

    if not has_email_configuration_permission(request.user):
        return permission_denied_response()

    injury_types = IncidentType.objects.filter(
        is_active=True
    ).order_by('name')

    return JsonResponse({
        'success': True,
        'data': {
            'type': [
                {
                    'value': str(item.id),
                    'label': item.name
                }
                for item in injury_types
            ],

            'status': [
                {
                    'value': value,
                    'label': label
                }
                for value, label in Incident.STATUS_CHOICES
            ],
        }
    })


# ============================================================
# INSPECTION NOTIFICATION CRITERIA API
# ============================================================

@login_required
@require_GET
def email_inspection_criteria_api(request):
    if not has_email_configuration_permission(request.user):
        return permission_denied_response()

    categories = InspectionCategory.objects.filter(
        is_active=True
    ).order_by('category_name')

    inspection_templates = InspectionTemplate.objects.filter(
        is_active=True
    ).order_by('template_name')

    return JsonResponse({
        'success': True,
        'data': {
            'category': [
                {
                    'value': str(item.id),
                    'label': item.category_name
                }
                for item in categories
            ],
            'template_type': [
                {
                    'value': str(item.id),
                    'label': f"{item.template_code} - {item.template_name}"
                }
                for item in inspection_templates
            ],
            'status': [
                {
                    'value': value,
                    'label': label
                }
                for value, label in InspectionSchedule.STATUS_CHOICES
            ],
        }
    })






@login_required
@require_POST
def test_summary_email(request, pk):
    if not has_email_configuration_permission(request.user):
        return permission_denied_response()

    configuration = get_object_or_404(
        EmailConfiguration,
        pk=pk,
    )

    recipient_id = request.POST.get("recipient_id")

    if not recipient_id:
        return JsonResponse({
            "success": False,
            "message": "Please select a mapped recipient.",
        }, status=400)

    User = get_user_model()

    user = get_object_or_404(
        User,
        pk=recipient_id,
    )

    try:
        result = send_test_summary_email(
            configuration=configuration,
            user=user,
        )

        return JsonResponse({
            "success": result["success"],
            "message": (
                "Test email sent successfully."
                if result["success"]
                else "Test email failed."
            ),
            "result": result,
        })

    except Exception as exc:
        return JsonResponse({
            "success": False,
            "message": str(exc),
        }, status=400)