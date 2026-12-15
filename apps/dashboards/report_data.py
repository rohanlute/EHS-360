# apps/dashboards/report_data.py
"""
Real data for the three EHS reports (plant-wise, department-wise, overall).
One reusable service so every card, sheet and table is computed from the same querysets.

Output shape (consumed by ehs-reports-engine.js):
{ "plants":  { "<plant name>": ENTRY, ... },
  "depts":   { "<department name>": ENTRY, ... },
  "overall": ENTRY, "generated_at": "..." }
ENTRY = {hazard:{total,closed,overdue,critical}, injury:{total,closed,pending},
         inspection:{assigned,completed,findings}}
"""
from django.db.models import (Q, F, Count, Case, When, Value, CharField, DateField,
                              OuterRef, Subquery)
from django.db.models.functions import Coalesce, TruncDate
from django.utils import timezone

from apps.organizations.models import Plant, Department
from apps.hazards.models import Hazard, HazardActionItem
from apps.hazards.views import visible_hazards            # reuse existing hazard permission logic
from apps.accidents.models import Incident
from apps.inspections.models import InspectionSchedule, InspectionFinding

INJURY_PENDING = ('ACTION_PLAN_PENDING', 'PENDING_APPROVAL', 'PENDING_CLOSE')  # stored values
OPEN_FINDING = ('OPEN', 'IN_PROGRESS')                                          # InspectionFinding
UNASSIGNED = 'Unassigned'


# ---------------------------------------------------------------- permissions
def _is_admin(user):
    return bool(user.is_superuser or getattr(user, 'is_admin_user', False))


def _user_plant_ids(user):
    ids = {p.id for p in user.get_all_plants()}
    if getattr(user, 'plant_id', None):
        ids.add(user.plant_id)
    return ids


def _plants_for(user, requested):
    qs = Plant.objects.filter(is_active=True)
    if not _is_admin(user):
        qs = qs.filter(id__in=_user_plant_ids(user))
    if requested:
        qs = qs.filter(id__in=requested)
    return list(qs.order_by('name'))


# ---------------------------------------------------------------- hazard
def _annotate_hazard_status(qs):
    """DB-side copy of Hazard.effective_status (CLOSED_LATE > OVERDUE > ACTION_ASSIGNED/stored)."""
    today = timezone.localdate()
    latest_completion = (HazardActionItem.objects
                         .filter(hazard=OuterRef('pk'), completion_date__isnull=False)
                         .order_by('-completion_date').values('completion_date')[:1])
    qs = qs.annotate(done_on=Coalesce('closure_date', 'action_completed_date',
                                      Subquery(latest_completion), TruncDate('updated_at'),
                                      output_field=DateField()))
    late = Q(status='CLOSED', action_deadline__isnull=False, done_on__gt=F('action_deadline'))
    overdue = ~Q(status='CLOSED') & Q(action_deadline__lt=today)
    return qs.annotate(eff=Case(
        When(late, then=Value('CLOSED_LATE')),
        When(overdue, then=Value('OVERDUE')),
        When(status='IN_PROGRESS', then=Value('ACTION_ASSIGNED')),
        default=F('status'), output_field=CharField()))


_H_AGG = dict(
    total=Count('id'),
    closed=Count('id', filter=Q(eff__in=('CLOSED', 'CLOSED_LATE'))),
    overdue=Count('id', filter=Q(eff='OVERDUE')),
    critical=Count('id', filter=Q(severity='critical')),
)


def _hazards(user, pids, d_from, d_to):
    qs = visible_hazards(user).filter(plant_id__in=pids)
    if d_from:
        qs = qs.filter(incident_datetime__date__gte=d_from)
    if d_to:
        qs = qs.filter(incident_datetime__date__lte=d_to)
    qs = _annotate_hazard_status(qs)
    by_plant = {r['plant_id']: r for r in qs.order_by().values('plant_id').annotate(**_H_AGG)}
    # department = assignee's department, else reporter's (same rule as the hazard dashboard filter)
    dq = qs.annotate(dept_id=Coalesce('assigned_to__department_id', 'reported_by__department_id'))
    by_dept = {r['dept_id']: r for r in dq.order_by().values('dept_id').annotate(**_H_AGG)}
    return by_plant, by_dept, qs.order_by().aggregate(**_H_AGG)


# ---------------------------------------------------------------- injury (Incident)
_I_AGG = dict(
    total=Count('id'),
    closed=Count('id', filter=Q(status='CLOSED')),
    pending=Count('id', filter=Q(status__in=INJURY_PENDING)),
)


def _injuries(user, pids, d_from, d_to):
    if _is_admin(user):
        qs = Incident.objects.all()
    elif user.has_permission('ACCESS_PLANT_INJURY_DATA'):
        qs = Incident.objects.filter(plant_id__in=_user_plant_ids(user))
    else:
        qs = Incident.objects.filter(reported_by=user)
    qs = qs.filter(plant_id__in=pids)
    if d_from:
        qs = qs.filter(incident_date__gte=d_from)
    if d_to:
        qs = qs.filter(incident_date__lte=d_to)
    by_plant = {r['plant_id']: r for r in qs.order_by().values('plant_id').annotate(**_I_AGG)}
    by_dept = {r['affected_person_department_id']: r for r in
               qs.order_by().values('affected_person_department_id').annotate(**_I_AGG)}
    return by_plant, by_dept, qs.order_by().aggregate(**_I_AGG)


# ---------------------------------------------------------------- inspection
def _inspections(user, pids, d_from, d_to):
    """
    assigned  = InspectionSchedule (cancelled excluded)
    completed = InspectionSubmission (a schedule alone is never counted as conducted)
    findings  = InspectionFinding still OPEN / IN_PROGRESS
    A schedule can hold several plants, so plant rows may overlap; 'overall' is computed
    on distinct schedules and is NOT the sum of the plant rows.
    """
    base = InspectionSchedule.objects.exclude(status='CANCELLED')
    if not _is_admin(user):
        if user.has_permission('ACCESS_PLANT_DATA'):
            base = base.filter(plants__id__in=_user_plant_ids(user))
        else:
            base = base.filter(Q(assigned_to=user) | Q(assigned_users=user))
    if d_from:
        base = base.filter(scheduled_date__gte=d_from)
    if d_to:
        base = base.filter(scheduled_date__lte=d_to)
    sched = base.filter(plants__id__in=pids).distinct()
    sched_ids = sched.values('pk')
    findings = InspectionFinding.objects.filter(status__in=OPEN_FINDING,
                                                submission__schedule_id__in=sched_ids)
    agg = dict(assigned=Count('id', distinct=True), completed=Count('submission', distinct=True))

    by_plant = {r['plants__id']: r for r in sched.order_by().values('plants__id').annotate(**agg)}
    f_plant = {r['submission__schedule__plants__id']: r['n'] for r in
               findings.order_by().values('submission__schedule__plants__id')
               .annotate(n=Count('id', distinct=True))}
    for k, r in by_plant.items():
        r['findings'] = f_plant.get(k, 0)

    by_dept = {r['department_id']: r for r in sched.order_by().values('department_id').annotate(**agg)}
    f_dept = {r['submission__schedule__department_id']: r['n'] for r in
              findings.order_by().values('submission__schedule__department_id')
              .annotate(n=Count('id', distinct=True))}
    for k, r in by_dept.items():
        r['findings'] = f_dept.get(k, 0)

    overall = sched.order_by().aggregate(**agg)
    overall['findings'] = findings.count()
    return by_plant, by_dept, overall


# ---------------------------------------------------------------- assembly
def _entry(h, i, n):
    h, i, n = h or {}, i or {}, n or {}
    g = lambda d, k: int(d.get(k) or 0)
    return {
        'hazard': {k: g(h, k) for k in ('total', 'closed', 'overdue', 'critical')},
        'injury': {k: g(i, k) for k in ('total', 'closed', 'pending')},
        'inspection': {k: g(n, k) for k in ('assigned', 'completed', 'findings')},
    }


def _is_empty(e):
    return not (e['hazard']['total'] or e['injury']['total'] or e['inspection']['assigned'])


def build_report_data(user, plant_ids=None, date_from=None, date_to=None):
    plants = _plants_for(user, plant_ids)
    pids = [p.id for p in plants]

    hp, hd, ho = _hazards(user, pids, date_from, date_to)
    ip, idp, io = _injuries(user, pids, date_from, date_to)
    np_, nd, no = _inspections(user, pids, date_from, date_to)

    out_plants = {p.name: _entry(hp.get(p.id), ip.get(p.id), np_.get(p.id)) for p in plants}

    dept_names = dict(Department.objects.values_list('id', 'name'))
    out_depts = {}
    for key in set(hd) | set(idp) | set(nd):
        e = _entry(hd.get(key), idp.get(key), nd.get(key))
        if _is_empty(e):
            continue
        out_depts[dept_names.get(key, UNASSIGNED)] = e
    out_depts = dict(sorted(out_depts.items()))

    return {'plants': out_plants, 'depts': out_depts,
            'overall': _entry(ho, io, no),
            'generated_at': timezone.now().isoformat(timespec='seconds')}