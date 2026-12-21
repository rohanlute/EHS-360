# apps/email_management/services.py

from apps.organizations.models import Plant


def is_recipient_admin(user):
    """
    Same admin recognition used by the Summary module.
    """
    role = getattr(user, 'role', None)

    return bool(
        user.is_superuser
        or getattr(user, 'is_admin_user', False)
        or (role and role.name == 'ADMIN')
    )


def get_recipient_plants(user, configuration=None):
    """
    Return only active plants assigned to this recipient.

    If the email configuration has selected plants, intersect
    those plants with the recipient's assigned plants.

    A configuration must never grant access to an unassigned plant.
    """

    assigned_plant_ids = set()

    # Primary plant and additional assigned plants.
    if hasattr(user, 'get_all_plants'):
        assigned_plant_ids = {
            plant.id for plant in user.get_all_plants()
        }

    # Fallback to primary plant.
    if not assigned_plant_ids and getattr(user, 'plant_id', None):
        assigned_plant_ids.add(user.plant_id)

    plants = Plant.objects.filter(
        id__in=assigned_plant_ids,
        is_active=True
    )

    # Restrict to configuration-selected plants when configured.
    if configuration and configuration.plants.exists():
        selected_plant_ids = set(
            configuration.plants.values_list('id', flat=True)
        )

        plants = plants.filter(id__in=selected_plant_ids)

    return plants.order_by('name')


def get_recipient_module_permissions(user):
    """
    Resolve permissions separately for each email recipient.

    These checks follow the existing SummaryView permission rules.
    """

    from apps.hazards.views import can_view_plant_data

    admin = is_recipient_admin(user)

    return {
        'hazard': bool(can_view_plant_data(user)),
        'injury': (
            admin
            or user.has_permission('ACCESS_PLANT_INJURY_DATA')
        ),
        'inspection': (
            admin
            or user.has_permission('ACCESS_PLANT_DATA')
        ),
    }


def get_recipient_access(user, configuration=None):
    """
    Central access resolver for scheduled email notifications.

    Returns:
        recipient
        plants
        plant_ids
        permissions
        module-level plant access
    """

    plants = get_recipient_plants(
        user=user,
        configuration=configuration
    )

    permissions = get_recipient_module_permissions(user)

    plant_ids = list(
        plants.values_list('id', flat=True)
    )

    return {
        'recipient': user,
        'recipient_id': user.id,
        'recipient_email': user.email,

        'plants': plants,
        'plant_ids': plant_ids,

        'permissions': permissions,

        'hazard': {
            'can_view_plant_data': permissions['hazard'],
            'plant_ids': (
                plant_ids if permissions['hazard'] else []
            ),
        },

        'injury': {
            'can_view_plant_data': permissions['injury'],
            'plant_ids': (
                plant_ids if permissions['injury'] else []
            ),
        },

        'inspection': {
            'can_view_plant_data': permissions['inspection'],
            'plant_ids': (
                plant_ids if permissions['inspection'] else []
            ),
        },
    }