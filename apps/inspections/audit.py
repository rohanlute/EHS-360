# apps/inspections/audit.py
from datetime import timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import render, redirect, get_object_or_404

from .models import InspectionAuditLog, InspectionSchedule


def log_action(schedule, action, user=None, detail=''):
    InspectionAuditLog.objects.create(
        schedule=schedule, action=action, user=user, detail=detail
    )


def snapshot(schedule):
    """Readable copy of the editable fields, used to describe what changed."""
    def names(qs):
        return ', '.join(sorted(str(getattr(o, 'name', o)) for o in qs.all()))

    def person(u):
        return (u.get_full_name() or u.username) if u else ''

    return {
        'Template': schedule.template.template_name,
        'Assigned to': person(schedule.assigned_to),
        'Assigned users': ', '.join(sorted(person(u) for u in schedule.assigned_users.all())),
        'Department': str(schedule.department or ''),
        'Scheduled date': str(schedule.scheduled_date or ''),
        'Due date': str(schedule.due_date or ''),
        'End date': str(schedule.scheduled_end_date or ''),
        'Notes': schedule.assignment_notes or '',
        'Plants': names(schedule.plants),
        'Zones': names(schedule.zones),
        'Locations': names(schedule.locations),
        'Sub-locations': names(schedule.sublocations),
    }


def describe_changes(before, after):
    return '\n'.join(
        f'{key}: {before[key] or "empty"} → {after[key] or "empty"}'
        for key in before if before[key] != after[key]
    )


def build_timeline(schedule):
    """Saved log entries, plus what can be recovered for older records."""
    logs = list(schedule.audit_logs.select_related('user'))
    logged = {log.action for log in logs}
    events = [
        {'action': l.action, 'label': l.get_action_display(), 'user': l.user,
         'when': l.created_at, 'detail': l.detail}
        for l in logs
    ]

    def older(action, user, when, detail=''):
        if when and action not in logged:
            label = dict(InspectionAuditLog.ACTION_CHOICES)[action]
            events.append({'action': action, 'label': label, 'user': user,
                           'when': when, 'detail': detail})

    submission = getattr(schedule, 'submission', None)
    older('CREATED', schedule.assigned_by, schedule.created_at)
    older('STARTED', schedule.assigned_to, schedule.started_at)
    older('REMINDER', None, schedule.reminder_sent_at)
    older('COMPLETED', submission.submitted_by if submission else None, schedule.closed_at)

    # Old records only kept the time of the last change, not who made it
    if not logs and schedule.updated_at:
        known = [e['when'] for e in events]
        if all(abs(schedule.updated_at - t) > timedelta(minutes=1) for t in known):
            older('UPDATED', None, schedule.updated_at, 'Last change before audit logging.')

    return sorted(events, key=lambda e: e['when'])


def _can_view(user, schedule):
    """Same rules as schedule_detail."""
    if user.is_superuser or user.is_admin_user:
        return True
    plant_ids = [p.id for p in user.get_all_plants()]
    if not plant_ids and user.plant_id:
        plant_ids = [user.plant_id]
    if not schedule.plants.filter(id__in=plant_ids).exists():
        return False
    if user.has_permission('ACCESS_PLANT_DATA'):
        return True
    return bool(user.has_permission('CONDUCT_INSPECTION')
                and schedule.assigned_to_id == user.id)


@login_required
def schedule_audit_log(request, pk):
    schedule = get_object_or_404(
        InspectionSchedule.objects.select_related('template', 'assigned_to', 'assigned_by'),
        pk=pk,
    )
    if not _can_view(request.user, schedule):
        messages.error(request, 'You do not have permission to view this audit log.')
        return redirect('inspections:schedule_list')

    events = build_timeline(schedule)

    latest = {}
    for e in events:
        if e['action'] == 'RESTARTED':
            # a restart clears the earlier start and completion
            latest.pop('STARTED', None)
            latest.pop('COMPLETED', None)
        latest[e['action']] = e

    return render(request, 'inspections/schedule_audit_log.html', {
        'schedule': schedule,
        'events': events,
        'milestones': [
            ('Created by', latest.get('CREATED')),
            ('Started by', latest.get('STARTED')),
            ('Completed by', latest.get('COMPLETED')),
        ],
    })