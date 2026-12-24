# apps/dashboards/dashboard_service.py
"""
Combined EHS dashboard: every number comes from these filtered querysets.
Activity is always one of Hazard / Injury / Inspection (default Hazard).

Buckets (used for the "Observation status" matrix)
  Open        = Hazard REPORTED, Injury REPORTED, Inspection SCHEDULED
  In Progress = Hazard ACTION_ASSIGNED, Injury INVESTIGATION_IN_PROGRESS, Inspection IN_PROGRESS
  Closed      = Hazard CLOSED_LATE, Injury CLOSED, Inspection CLOSED
  Overdue     = Hazard OVERDUE, Injury pending statuses, Inspection OVERDUE / past due date
  Others      = everything else.  Cancelled inspection schedules count under Others.

Date filter (?date_from / ?date_to, inclusive). With no dates, all records are counted.
  Hazard = incident date, Injury = incident date, Inspection = scheduled date.

List pages: every link carries ?dash=1 plus all filters. The list views must use
dashboard_queryset() / no_answer_queryset() so they show exactly what was counted.
"""
import calendar
from collections import defaultdict
from datetime import timedelta, date
from urllib.parse import urlencode

from django.contrib.auth import get_user_model
from django.db.models import (Q, F, Count, Case, When, Value, CharField, DateField, OuterRef, Subquery)
from django.db.models.functions import Coalesce, TruncDate, TruncMonth, TruncYear
from django.http import QueryDict
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date

from apps.accounts.models import Role
from apps.organizations.models import Plant, Zone, Location, SubLocation, Department
from apps.hazards.models import Hazard, HazardActionItem
from apps.accidents.models import Incident, IncidentType
from apps.inspections.models import (InspectionSchedule, InspectionSubmission, InspectionFinding,
                                     InspectionTemplate, InspectionCategory, InspectionResponse)

User = get_user_model()

BUCKETS = ['Open', 'In Progress', 'Closed', 'Overdue', 'Others']
PENDING = ('Open', 'In Progress', 'Overdue')
ACTIVITIES = ('Hazard', 'Injury', 'Inspection')
MODULES = ('Hazard', 'Injury', 'Inspection')
INJURY_PENDING = ('ACTION_PLAN_PENDING', 'PENDING_APPROVAL', 'PENDING_CLOSE')
OPEN_FINDING = ('OPEN', 'IN_PROGRESS')

FY_START_MONTH = 4              # financial year runs April to March

# query-string filters that every list link carries
FILTER_KEYS = ('plants', 'zones', 'locations', 'sublocations', 'departments', 'roles', 'users',
               'hazard_types', 'hazard_categories', 'risks', 'templates', 'categories',
               'incident_types')
# field holding the real status in each module queryset
STATUS_FIELD = {'Hazard': 'eff', 'Injury': 'status', 'Inspection': 'eff_status'}


def _hazard_statuses():
    """Model choices plus the computed statuses (same logic as Hazard.effective_status)."""
    s = dict(Hazard._meta.get_field('status').choices or [])
    s.pop('IN_PROGRESS', None)  # counted as Action Assigned
    for key, label in (('REPORTED', 'Reported'), ('ACTION_ASSIGNED', 'Action Assigned'), ('CLOSED', 'Closed'),
                       ('CLOSED_LATE', 'Closed Late'), ('OVERDUE', 'Overdue')):
        s.setdefault(key, label)
    return list(s.items())


HAZARD_STATUSES = _hazard_statuses()
# Risk field on inspection findings, if the model has one
FINDING_RISK = next((x.name for x in InspectionFinding._meta.fields
                     if x.name in ('risk_level', 'severity', 'priority') and x.choices), None)


# ============================================================ filters / permissions
def _fy_start(d):
    """Start year of the financial year (Apr-Mar) that contains date d."""
    return d.year if d.month >= FY_START_MONTH else d.year - 1


def parse_filters(g):
    ints = lambda n: [int(v) for v in g.getlist(n) if str(v).isdigit()]
    strs = lambda n: [v for v in g.getlist(n) if v]
    act = g.get('activity', 'Hazard')
    y = g.get('year') or ''
    year = int(y) if y.isdigit() else _fy_start(timezone.localdate())
    df, dt = parse_date(g.get('date_from') or ''), parse_date(g.get('date_to') or '')
    # No auto FY range — date_from/date_to stay None unless the user picked dates.
    return dict(
        plants=ints('plants'), zones=ints('zones'), locations=ints('locations'),
        sublocations=ints('sublocations'), departments=ints('departments'),
        roles=ints('roles'), users=ints('users'),
        activity=act if act in ACTIVITIES else 'Hazard', status=strs('status'),
        hazard_types=strs('hazard_types'), risks=strs('risks'), hazard_categories=strs('hazard_categories'),
        templates=ints('templates'), categories=ints('categories'), incident_types=ints('incident_types'),
        date_from=df, date_to=dt, year=year,
    )


def _is_admin(u):
    return bool(u.is_superuser or getattr(u, 'is_admin_user', False))


def _user_plant_ids(u):
    ids = {p.id for p in u.get_all_plants()}
    if getattr(u, 'plant_id', None):
        ids.add(u.plant_id)
    return ids


def accessible_plants(u):
    qs = Plant.objects.filter(is_active=True)
    return qs if _is_admin(u) else qs.filter(id__in=_user_plant_ids(u))


def _plant_scope(u, f):
    allowed = list(accessible_plants(u).values_list('id', flat=True))
    return [p for p in f['plants'] if p in allowed] if f['plants'] else allowed


def _name(u):
    return u.get_full_name() if u else '—'


# ============================================================ module querysets
def _hazards(u, f, pids):
    today = timezone.localdate()
    if _is_admin(u):
        base = Hazard.objects.all()
    else:
        vis = Q(reported_by=u)
        if u.has_permission('ACCESS_PLANT_HAZARD_DATA'):
            vis |= Q(plant_id__in=_user_plant_ids(u))
        base = Hazard.objects.filter(vis)
    latest = (HazardActionItem.objects.filter(hazard=OuterRef('pk'), completion_date__isnull=False)
              .order_by('-completion_date').values('completion_date')[:1])
    qs = base.filter(plant_id__in=pids).annotate(
        done_on=Coalesce('closure_date', 'action_completed_date', Subquery(latest),
                         TruncDate('updated_at'), output_field=DateField()),
        dept_id=Coalesce('assigned_to__department_id', 'reported_by__department_id'))
    late = Q(status='CLOSED', action_deadline__isnull=False, done_on__gt=F('action_deadline'))
    overdue = ~Q(status='CLOSED') & Q(action_deadline__lt=today)
    qs = qs.annotate(eff=Case(When(late, then=Value('CLOSED_LATE')), When(overdue, then=Value('OVERDUE')),
                              When(status='IN_PROGRESS', then=Value('ACTION_ASSIGNED')),
                              default=F('status'), output_field=CharField()))
    qs = qs.annotate(bucket=Case(
        When(eff='REPORTED', then=Value('Open')), When(eff='ACTION_ASSIGNED', then=Value('In Progress')),
        When(eff='CLOSED_LATE', then=Value('Closed')), When(eff='OVERDUE', then=Value('Overdue')),
        default=Value('Others'), output_field=CharField()))
    if f['zones']: qs = qs.filter(zone_id__in=f['zones'])
    if f['locations']: qs = qs.filter(location_id__in=f['locations'])
    if f['sublocations']: qs = qs.filter(sublocation_id__in=f['sublocations'])
    if f['departments']: qs = qs.filter(dept_id__in=f['departments'])
    if f['users']: qs = qs.filter(Q(assigned_to_id__in=f['users']) | Q(reported_by_id__in=f['users']))
    if f['roles']: qs = qs.filter(Q(assigned_to__role_id__in=f['roles']) | Q(reported_by__role_id__in=f['roles']))
    if f['date_from']: qs = qs.filter(incident_datetime__date__gte=f['date_from'])
    if f['date_to']: qs = qs.filter(incident_datetime__date__lte=f['date_to'])
    if f['activity'] == 'Hazard':
        if f['hazard_types']: qs = qs.filter(hazard_type__in=f['hazard_types'])
        if f['hazard_categories']: qs = qs.filter(hazard_category__in=f['hazard_categories'])
        if f['risks']: qs = qs.filter(severity__in=f['risks'])
    return qs


def _injuries(u, f, pids):
    if _is_admin(u):
        base = Incident.objects.all()
    elif u.has_permission('ACCESS_PLANT_INJURY_DATA'):
        base = Incident.objects.filter(plant_id__in=_user_plant_ids(u))
    else:
        base = Incident.objects.filter(reported_by=u)
    qs = base.filter(plant_id__in=pids).annotate(dept_id=F('affected_person_department_id'))
    qs = qs.annotate(bucket=Case(
        When(status='REPORTED', then=Value('Open')),
        When(status='INVESTIGATION_IN_PROGRESS', then=Value('In Progress')),
        When(status='CLOSED', then=Value('Closed')),
        When(status__in=INJURY_PENDING, then=Value('Overdue')),
        default=Value('Others'), output_field=CharField()))
    if f['zones']: qs = qs.filter(zone_id__in=f['zones'])
    if f['locations']: qs = qs.filter(location_id__in=f['locations'])
    if f['sublocations']: qs = qs.filter(sublocation_id__in=f['sublocations'])
    if f['departments']: qs = qs.filter(dept_id__in=f['departments'])
    if f['users']:
        qs = qs.filter(Q(reported_by_id__in=f['users']) | Q(assigned_to_id__in=f['users'])
                       | Q(investigator_id__in=f['users']))
    if f['roles']:
        qs = qs.filter(Q(reported_by__role_id__in=f['roles']) | Q(assigned_to__role_id__in=f['roles'])
                       | Q(investigator__role_id__in=f['roles']))
    if f['date_from']: qs = qs.filter(incident_date__gte=f['date_from'])
    if f['date_to']: qs = qs.filter(incident_date__lte=f['date_to'])
    if f['activity'] == 'Injury' and f['incident_types']:
        qs = qs.filter(incident_type_id__in=f['incident_types'])
    return qs


def _inspections(u, f, pids):
    today = timezone.localdate()
    base = InspectionSchedule.objects.filter(plants__id__in=pids)
    if not _is_admin(u):
        if u.has_permission('ACCESS_PLANT_DATA'):
            base = base.filter(plants__id__in=_user_plant_ids(u))
        else:
            base = base.filter(Q(assigned_to=u) | Q(assigned_users=u))
    if f['zones']: base = base.filter(zones__id__in=f['zones'])
    if f['locations']: base = base.filter(locations__id__in=f['locations'])
    if f['sublocations']: base = base.filter(sublocations__id__in=f['sublocations'])
    if f['departments']: base = base.filter(department_id__in=f['departments'])
    if f['users']: base = base.filter(Q(assigned_to_id__in=f['users']) | Q(assigned_users__id__in=f['users']))
    if f['roles']:
        base = base.filter(Q(assigned_to__role_id__in=f['roles']) | Q(assigned_users__role_id__in=f['roles']))
    if f['date_from']: base = base.filter(scheduled_date__gte=f['date_from'])
    if f['date_to']: base = base.filter(scheduled_date__lte=f['date_to'])
    if f['activity'] == 'Inspection':
        if f['templates']: base = base.filter(template_id__in=f['templates'])
        if f['categories']:
            base = base.filter(template__template_questions__question__category_id__in=f['categories'])
        if f['risks'] and FINDING_RISK:
            base = base.filter(pk__in=InspectionFinding.objects.filter(
                **{FINDING_RISK + '__in': f['risks']}).values('submission__schedule_id'))
    # re-select by pk so later aggregations never see duplicated join rows
    qs = InspectionSchedule.objects.filter(pk__in=base.values('pk')).annotate(
        dept_id=F('department_id'),
        eff_status=Case(When(Q(status__in=('SCHEDULED', 'IN_PROGRESS'), due_date__lt=today), then=Value('OVERDUE')),
                        default=F('status'), output_field=CharField()))
    return qs.annotate(bucket=Case(
        When(eff_status='SCHEDULED', then=Value('Open')), When(eff_status='IN_PROGRESS', then=Value('In Progress')),
        When(eff_status__in=('CLOSED', 'CLOSED_LATE'), then=Value('Closed')), When(eff_status='OVERDUE', then=Value('Overdue')),
        default=Value('Others'), output_field=CharField()))


def _base(u, f):
    pids = _plant_scope(u, f)
    act = f['activity']
    H, I, S = _hazards(u, f, pids), _injuries(u, f, pids), _inspections(u, f, pids)
    if act not in ('All', 'Hazard'): H = H.none()
    if act not in ('All', 'Injury'): I = I.none()
    if act not in ('All', 'Inspection'): S = S.none()
    return H, I, S, pids


def _apply_status(H, I, S, f):
    st, a = f['status'], f['activity']
    if not st: return H, I, S
    if a == 'All': return H.filter(bucket__in=st), I.filter(bucket__in=st), S.filter(bucket__in=st)
    if a == 'Hazard': return H.filter(eff__in=st), I, S
    if a == 'Injury': return H, I.filter(status__in=st), S
    return H, I, S.filter(eff_status__in=st)


# ============================================================ querysets for the list pages
def dashboard_queryset(module, user, g):
    """Exactly the records the dashboard counted. module = Hazard / Injury / Inspection."""
    f = parse_filters(g)
    build = {'Hazard': _hazards, 'Injury': _injuries, 'Inspection': _inspections}[module]
    qs = build(user, f, _plant_scope(user, f))
    statuses = g.getlist('statuses')
    if statuses:
        qs = qs.filter(**{STATUS_FIELD[module] + '__in': statuses})
    return qs


def _no_answer_qs(user, f, statuses):
    S = _inspections(user, f, _plant_scope(user, f))
    if statuses:
        S = S.filter(eff_status__in=statuses)
    return InspectionResponse.objects.filter(answer='No', submission__schedule_id__in=S.values('pk'))


def no_answer_queryset(user, g):
    """'No' answers behind the donut card. Used by the no-answers list page."""
    return _no_answer_qs(user, parse_filters(g), g.getlist('statuses'))


# ============================================================ inspection "No" answers -> hazards
def _no_answer_conversion(user, f, pids):
    """Inspection 'No' answers (total) and how many were converted into hazards."""
    statuses = f['status'] if f['activity'] == 'Inspection' else []
    qs = _no_answer_qs(user, f, statuses)

    converted_q = Q(converted_to_hazard__isnull=False)
    agg = qs.aggregate(total=Count('id', distinct=True),
                       converted=Count('id', filter=converted_q, distinct=True))
    total, converted = agg['total'] or 0, agg['converted'] or 0

    sched = 'submission__schedule__'
    rows = (qs.filter(**{sched + 'plants__id__in': pids}).order_by()
            .values(name=Coalesce(sched + 'plants__name', Value('Unassigned', output_field=CharField())))
            .annotate(total=Count('id', distinct=True),
                      converted=Count('id', filter=converted_q, distinct=True))
            .order_by('-total', 'name')[:15])

    url = reverse('inspections:no_answers_list') + '?' + urlencode(_dash_query(f, statuses))
    return dict(
        url=url,
        total=total, converted=converted, pending=total - converted,
        rate=round(converted * 100 / total, 1) if total else 0,
        by_plant=[dict(name=r['name'], total=r['total'], converted=r['converted'],
                       pending=r['total'] - r['converted']) for r in rows])


# ============================================================ list-page links
LIST_URLS = {'Hazard': 'hazards:hazard_list',
             'Injury': 'accidents:incident_list',
             'Inspection': 'inspections:schedule_list'}

# Dashboard bucket -> real statuses of each module
BUCKET_MAP = {
    'Hazard': {'Open': ['REPORTED'], 'In Progress': ['ACTION_ASSIGNED'],
               'Closed': ['CLOSED_LATE'], 'Overdue': ['OVERDUE']},
    'Injury': {'Open': ['REPORTED'], 'In Progress': ['INVESTIGATION_IN_PROGRESS'],
               'Closed': ['CLOSED'], 'Overdue': list(INJURY_PENDING)},
    'Inspection': {'Open': ['SCHEDULED'], 'In Progress': ['IN_PROGRESS'],
                   'Closed': ['CLOSED', 'CLOSED_LATE'], 'Overdue': ['OVERDUE']},
}


def _bucket_statuses(module, bucket, all_keys):
    mapped = BUCKET_MAP[module]
    if bucket != 'Others':
        return mapped[bucket]
    used = {s for v in mapped.values() for s in v}
    return [k for k in all_keys if k not in used]


def _dash_query(f, statuses=None):
    """Every dashboard filter as query-string pairs."""
    q = [('dash', 1), ('activity', f['activity'])]
    for k in FILTER_KEYS:
        q += [(k, v) for v in f[k]]
    for k in ('date_from', 'date_to'):
        if f[k]:
            q.append((k, f[k].isoformat()))
    q += [('statuses', s) for s in (statuses or [])]
    return q


def _list_url(module, f, statuses=None):
    """Link to the module's list page carrying all dashboard filters."""
    q = _dash_query(f, statuses)
    if module == 'Inspection':   # names the schedule list already reads
        if f['date_from']: q.append(('from_date', f['date_from'].isoformat()))
        if f['date_to']: q.append(('to_date', f['date_to'].isoformat()))
    return reverse(LIST_URLS[module]) + '?' + urlencode(q)


def _pending_statuses(module):
    m = BUCKET_MAP[module]
    return m['Open'] + m['In Progress'] + m['Overdue']


def _active_statuses(module):
    m = BUCKET_MAP[module]
    return m['Open'] + m['In Progress']


def _narrowed(f, statuses):
    """Keep a link's statuses inside the Status filter. '__none__' matches nothing."""
    if not f['status']:
        return statuses
    return [s for s in statuses if s in f['status']] or ['__none__']


def _within(f, a, b):
    """Filters for a clicked period, kept inside the selected date range."""
    if f['date_from']: a = max(a, f['date_from']) if a else f['date_from']
    if f['date_to']: b = min(b, f['date_to']) if b else f['date_to']
    return dict(f, date_from=a, date_to=b)


def _month_bounds(key):
    """'2026-04' -> (date(2026,4,1), date(2026,4,30))"""
    y, m = map(int, key.split('-'))
    return date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])


def _bucket_url(module, f, statuses):
    return _list_url(module, f, statuses) if statuses else None


# ============================================================ aggregation helpers
def _counts(qs, field):
    return {r[field]: r['n'] for r in qs.order_by().values(field).annotate(n=Count('id', distinct=True))}


def _bucket_by(qs, key):
    out = defaultdict(lambda: defaultdict(int))
    for r in qs.order_by().values(key, 'bucket').annotate(n=Count('id', distinct=True)):
        out[r[key]][r['bucket']] += r['n']
    return out


def _month_keys(n, today):
    y, m, out = today.year, today.month, []
    for _ in range(n):
        out.append(f'{y}-{m:02d}')
        m -= 1
        if m == 0: y, m = y - 1, 12
    return out[::-1]


def _range_months(f, today, default=12, cap=24):
    """Months to chart: the selected date range (max `cap` months), else the last `default`."""
    if not (f['date_from'] or f['date_to']):
        return _month_keys(default, today)
    end = min(f['date_to'] or today, today)
    end_i = end.year * 12 + end.month - 1
    start_i = (f['date_from'].year * 12 + f['date_from'].month - 1) if f['date_from'] else end_i - (default - 1)
    start_i = max(start_i, end_i - (cap - 1))
    if start_i > end_i:  # date_from after date_to: fall back to a single month
        start_i = end_i
    return [f'{i // 12}-{i % 12 + 1:02d}' for i in range(start_i, end_i + 1)]


def _monthly(qs, field):
    out = defaultdict(int)
    for r in qs.order_by().annotate(m=TruncMonth(field)).values('m').annotate(n=Count('id', distinct=True)):
        if r['m']: out[r['m'].strftime('%Y-%m')] += r['n']
    return out


def _heat_months(f, today):
    """Financial year Apr..Mar. Current FY: April up to the current month (a new April
    starts a fresh FY and drops all earlier months). Past FY: the full 12 months."""
    y = f.get('year') or _fy_start(today)
    cur = _fy_start(today)
    first = y * 12 + FY_START_MONTH - 1
    if y < cur:
        last = first + 11
    elif y == cur:
        last = today.year * 12 + today.month - 1
    else:
        last = first
    return [f'{i // 12}-{i % 12 + 1:02d}' for i in range(first, last + 1)]


def _years(user):
    """Years that have data (plus the current year), ascending."""
    f0 = dict(parse_filters(QueryDict('')), activity='All', date_from=None, date_to=None, status=[])
    H, I, S, _ = _base(user, f0)
    ys = {timezone.localdate().year}
    for qs, fld in ((H, 'incident_datetime'), (I, 'incident_date'), (S, 'scheduled_date')):
        for r in qs.order_by().annotate(y=TruncYear(fld)).values('y').distinct():
            if r['y']:
                ys.add(r['y'].year)
    return sorted(ys)


# ============================================================ table / drill-down rows
def _hazard_rows(qs, n, oldest_first=True):
    today = timezone.localdate()
    qs = qs.select_related('plant', 'assigned_to__department', 'reported_by__department')
    qs = qs.order_by('incident_datetime' if oldest_first else '-incident_datetime')[:n]
    lab, out = dict(HAZARD_STATUSES), []
    for h in qs:
        owner = h.assigned_to or h.reported_by
        dept = owner.department if owner and owner.department else (h.reported_by.department if h.reported_by else None)
        out.append(dict(ref=h.report_number, source='Hazard', plant=h.plant.name,
                        dept=dept.name if dept else 'Unassigned', desc=h.hazard_title, owner=_name(owner),
                        risk=h.get_severity_display(),
                        age=(today - timezone.localtime(h.incident_datetime).date()).days,
                        status=lab.get(h.eff, h.eff), bucket=h.bucket,
                        url=reverse('hazards:hazard_detail', args=[h.pk])))
    return out


def _injury_rows(qs, n, oldest_first=True):
    today = timezone.localdate()
    qs = qs.select_related('plant', 'assigned_to', 'reported_by', 'affected_person_department')
    qs = qs.order_by('incident_date' if oldest_first else '-incident_date')[:n]
    lab = dict(Incident.STATUS_CHOICES)
    return [dict(ref=i.report_number, source='Injury', plant=i.plant.name,
                 dept=i.affected_person_department.name if i.affected_person_department else 'Unassigned',
                 desc=(i.nature_of_injury or i.description or '')[:80], owner=_name(i.assigned_to or i.reported_by),
                 risk='—', age=(today - i.incident_date).days, status=lab.get(i.status, i.status), bucket=i.bucket,
                 url=reverse('accidents:incident_detail', args=[i.pk])) for i in qs]


def _inspection_rows(qs, n, oldest_first=True):
    today = timezone.localdate()
    qs = qs.select_related('template', 'department', 'assigned_to').prefetch_related('plants')
    qs = qs.order_by('scheduled_date' if oldest_first else '-scheduled_date')[:n]
    lab = dict(InspectionSchedule.STATUS_CHOICES)
    return [dict(ref=s.schedule_code, source='Inspection', plant=', '.join(p.name for p in s.plants.all()) or '—',
                 dept=s.department.name if s.department else 'Unassigned', desc=s.template.template_name,
                 owner=_name(s.assigned_to), risk='—', age=(today - s.scheduled_date).days,
                 status=lab.get(s.eff_status, s.eff_status), bucket=s.bucket,
                 url=reverse('inspections:schedule_detail', args=[s.pk])) for s in qs]


def _rows(H, I, S, n, oldest_first=True):
    rows = _hazard_rows(H, n, oldest_first) + _injury_rows(I, n, oldest_first) + _inspection_rows(S, n, oldest_first)
    rows.sort(key=lambda r: r['age'], reverse=oldest_first)
    return rows[:n]


# ============================================================ reports
def _report(H, I, S, plants, dept_names):
    Hagg = dict(total=Count('id'), closed=Count('id', filter=Q(eff__in=('CLOSED', 'CLOSED_LATE'))),
                overdue=Count('id', filter=Q(eff='OVERDUE')), critical=Count('id', filter=Q(severity='critical')))
    Iagg = dict(total=Count('id'), closed=Count('id', filter=Q(status='CLOSED')),
                pending=Count('id', filter=Q(status__in=INJURY_PENDING)))
    S = S.exclude(status='CANCELLED')
    Sagg = dict(assigned=Count('id', distinct=True), completed=Count('submission', distinct=True))
    found = InspectionFinding.objects.filter(status__in=OPEN_FINDING, submission__schedule_id__in=S.values('pk'))

    def grp(qs, key, agg):
        return {r[key]: r for r in qs.order_by().values(key).annotate(**agg)}

    def fnd(key):
        return {r[key]: r['n'] for r in found.order_by().values(key).annotate(n=Count('id', distinct=True))}

    hp, ip, sp = grp(H, 'plant_id', Hagg), grp(I, 'plant_id', Iagg), grp(S, 'plants__id', Sagg)
    fp = fnd('submission__schedule__plants__id')
    hd, idp, sd = grp(H, 'dept_id', Hagg), grp(I, 'dept_id', Iagg), grp(S, 'dept_id', Sagg)
    fd = fnd('submission__schedule__department_id')

    def entry(h, i, s, fcount):
        g = lambda d, k: int((d or {}).get(k) or 0)
        return {'hazard': {k: g(h, k) for k in ('total', 'closed', 'overdue', 'critical')},
                'injury': {k: g(i, k) for k in ('total', 'closed', 'pending')},
                'inspection': {'assigned': g(s, 'assigned'), 'completed': g(s, 'completed'),
                               'findings': fcount or 0}}

    out_p = {p.name: entry(hp.get(p.id), ip.get(p.id), sp.get(p.id), fp.get(p.id)) for p in plants}
    out_d = {}
    for k in set(hd) | set(idp) | set(sd):
        e = entry(hd.get(k), idp.get(k), sd.get(k), fd.get(k))
        if e['hazard']['total'] or e['injury']['total'] or e['inspection']['assigned']:
            out_d[dept_names.get(k, 'Unassigned')] = e
    overall = entry(H.order_by().aggregate(**Hagg), I.order_by().aggregate(**Iagg),
                    S.order_by().aggregate(**Sagg), found.count())
    return {'plants': out_p, 'depts': dict(sorted(out_d.items())), 'overall': overall}


def _type_rows(qs, field, model, name_field, module, filter_key, f):
    """Count per template / injury type, with a link to the filtered list."""
    counts = _counts(qs, field)
    names = dict(model.objects.filter(pk__in=[k for k in counts if k])
                 .values_list('id', name_field))
    rows = [dict(id=k, name=names[k], count=n,
                 url=_list_url(module, dict(f, **{filter_key: [k]}), f['status'] or None))
            for k, n in counts.items() if k in names]
    return sorted(rows, key=lambda r: (-r['count'], r['name']))


def _filter_counts(user, f):
    """Counts for the active module's dropdowns. Each ignores its own selection."""
    dropdowns = {
        'Hazard': {'hazard_types': 'hazard_type',
                   'hazard_categories': 'hazard_category'},
        'Injury': {'incident_types': 'incident_type_id'},
        'Inspection': {'templates': 'template_id',
                       'categories': 'template__template_questions__question__category_id'},
    }[f['activity']]

    out = {}
    for key, field in dropdowns.items():
        f2 = dict(f, **{key: []})
        H, I, S, _ = _base(user, f2)
        H, I, S = _apply_status(H, I, S, f2)
        qs = {'Hazard': H, 'Injury': I, 'Inspection': S}[f['activity']]
        out[key] = _counts(qs, field)
    return out


# ============================================================ main dashboard payload
def build_dashboard(user, g):
    f = parse_filters(g)
    today = timezone.localdate()
    H0, I0, S0, pids = _base(user, f)
    H, I, S = _apply_status(H0, I0, S0, f)
    plants = list(Plant.objects.filter(id__in=pids).order_by('name'))
    dept_names = dict(Department.objects.values_list('id', 'name'))
    act = f['activity']
    st = f['status'] or None
    insp_statuses = list(InspectionSchedule.STATUS_CHOICES)
    if 'OVERDUE' not in dict(insp_statuses):
        insp_statuses.append(('OVERDUE', 'Overdue'))
    module = {'Hazard': (H0, H, 'eff', HAZARD_STATUSES),
              'Injury': (I0, I, 'status', Incident.STATUS_CHOICES),
              'Inspection': (S0, S, 'eff_status', insp_statuses)}

    # status dropdown (counted before the status filter) and status chart (after it)
    qs0, qs, field, opts = module[act]
    before, after = _counts(qs0, field), _counts(qs, field)
    total_act = qs0.count()
    status_options = [dict(value=k, label=l, count=before.get(k, 0)) for k, l in opts]
    rows = [dict(key=k, label=l, counts={act: after.get(k, 0)},
                 urls={act: _list_url(act, f, _narrowed(f, [k]))}) for k, l in opts]
    status_cards = ([dict(key='TOTAL', label='Total', count=total_act, url=_list_url(act, f))]
                    + [dict(key=k, label=l, count=before.get(k, 0), url=_list_url(act, f, [k]))
                       for k, l in opts])
    for r in rows: r['total'] = sum(r['counts'].values())
    matrix = dict(mode=act, modules=[act], rows=rows)

    # Hazard / Injury / Inspection total cards
    Ht, It, St, _p = _base(user, dict(f, activity='All', status=[]))
    tot = {'Hazard': Ht.count(), 'Injury': It.count(), 'Inspection': St.count()}
    tot[act] = total_act  # the active card also applies the activity-only filters
    totals = [dict(module=m, label='Total ' + lbl, count=tot[m], url=_list_url(m, f))
              for m, lbl in (('Hazard', 'Hazards'), ('Injury', 'Injuries'), ('Inspection', 'Inspections'))]

    # KPIs
    nH, nI, nS = H.count(), I.count(), S.count()
    bt = defaultdict(int)
    for q_ in (H, I, S):
        for k, n in _counts(q_, 'bucket').items(): bt[k] += n
    done = S.filter(submission__isnull=False).distinct().count()
    nS_active = S.exclude(status='CANCELLED').count()
    kpis = dict(total=nH + nI + nS, open=bt['Open'], in_progress=bt['In Progress'], closed=bt['Closed'],
                overdue=bt['Overdue'], others=bt['Others'],
                high_risk=H.filter(severity__in=('critical', 'high')).exclude(eff__in=('CLOSED', 'CLOSED_LATE')).count(),
                inspection_completion=round(done * 100 / nS_active, 1) if nS_active else 0, inspections_done=done,
                hazards=nH, injuries=nI, inspections=nS,
                open_findings=InspectionFinding.objects.filter(
                    status__in=OPEN_FINDING, submission__schedule_id__in=S.values('pk')).count())

    sev = _counts(H, 'severity')
    risk = [dict(key=k, label=l, count=sev.get(k, 0),
                 url=_list_url('Hazard', dict(f, risks=[k]), st))
            for k, l in reversed(Hazard.SEVERITY_CHOICES)]

    cat = _counts(H, 'hazard_category')
    hazard_category = sorted(
        (dict(key=k, label=str(l), count=cat.get(k, 0),
              url=_list_url('Hazard', dict(f, hazard_categories=[k]), st))
         for k, l in Hazard.HAZARD_CATEGORIES if cat.get(k)),
        key=lambda r: -r['count'])

    # monthly trend: selected dates, else the financial year April-March
    if f['date_from'] or f['date_to']:
        months = _range_months(f, today)
    else:
        first = f['year'] * 12 + FY_START_MONTH - 1
        months = [f'{i // 12}-{i % 12 + 1:02d}' for i in range(first, first + 12)]
    th, ti = _monthly(H, 'incident_datetime'), _monthly(I, 'incident_date')
    ts = _monthly(S, 'scheduled_date')
    trend = dict(labels=months, hazards=[th.get(k, 0) for k in months],
                 injuries=[ti.get(k, 0) for k in months], inspections=[ts.get(k, 0) for k in months])
    trend['urls'] = [_list_url(act, _within(f, *_month_bounds(m)), st) for m in months]

    # open workload (Open + In Progress + Overdue)
    def workload(key_h, key_i, key_s, names, limit=12, url_fn=None, keys=None):
        tot_ = defaultdict(lambda: defaultdict(int))
        for q_, k in ((H, key_h), (I, key_i), (S, key_s)):
            for key, bs in _bucket_by(q_, k).items():
                for b, n in bs.items(): tot_[key][b] += n
        out = [dict(id=k, name=names.get(k, 'Unassigned'), open=sum(v.get(b, 0) for b in PENDING),
                    overdue=v.get('Overdue', 0), **(url_fn(k) if url_fn and k is not None else {}))
               for k, v in tot_.items() if keys is None or k in keys]
        return sorted([r for r in out if r['open']], key=lambda r: -r['open'])[:limit]

    plant_names = {p.id: p.name for p in plants}
    people = {u.id: u.get_full_name() for u in User.objects.filter(
        id__in=set(H.values_list('assigned_to_id', flat=True)) | set(I.values_list('assigned_to_id', flat=True))
        | set(S.values_list('assigned_to_id', flat=True)))}
    pend, active, over = _pending_statuses(act), _active_statuses(act), BUCKET_MAP[act]['Overdue']

    def links(fx):
        return dict(url=_list_url(act, fx, _narrowed(f, pend)),
                    url_active=_list_url(act, fx, _narrowed(f, active)),
                    url_overdue=_list_url(act, fx, _narrowed(f, over)))

    # keys=plant_names: a multi-plant inspection must not add plants outside the filter
    plant_load = workload('plant_id', 'plant_id', 'plants__id', plant_names,
                          url_fn=lambda k: links(dict(f, plants=[k])), keys=plant_names)
    dept_load = workload('dept_id', 'dept_id', 'dept_id', dept_names,
                         url_fn=lambda k: links(dict(f, departments=[k])))
    person_load = workload('assigned_to_id', 'assigned_to_id', 'assigned_to_id', people, 10)

    # aging of pending items (always measured from today)
    d = lambda n: today - timedelta(days=n)

    def aging(q_, lookup):
        p = q_.filter(bucket__in=PENDING)
        q = lambda **kw: Q(**{lookup + k: v for k, v in kw.items()})
        return [p.filter(q(__gte=d(7))).count(), p.filter(q(__lt=d(7)), q(__gte=d(15))).count(),
                p.filter(q(__lt=d(15)), q(__gte=d(30))).count(), p.filter(q(__lt=d(30))).count()]

    ag = [sum(x) for x in zip(aging(H, 'incident_datetime__date'), aging(I, 'incident_date'),
                              aging(S, 'scheduled_date'))]
    aging_rows = [dict(label=l, count=n) for l, n in zip(['0–7 days', '8–15 days', '16–30 days', '>30 days'], ag)]
    one = timedelta(days=1)
    # first window has no upper limit, matching the count above (includes future scheduled items)
    windows = [(d(7), None), (d(15), d(7) - one), (d(30), d(15) - one), (None, d(30) - one)]
    for row, (a, b) in zip(aging_rows, windows):
        row['url'] = _list_url(act, _within(f, a, b), _narrowed(f, pend))

    # plant x month performance (closed / overdue / total per plant and month)
    hm_months = _heat_months(f, today)
    cell = defaultdict(lambda: [0, 0, 0])      # total, closed, overdue

    def heat(q_, key, fld, closed_q):
        for r in q_.order_by().annotate(m=TruncMonth(fld)).values(key, 'm').annotate(
                t=Count('id', distinct=True), c=Count('id', filter=closed_q, distinct=True),
                o=Count('id', filter=Q(bucket='Overdue'), distinct=True)):
            if r['m'] and r['m'].strftime('%Y-%m') in hm_months and r[key] in plant_names:
                x = cell[(r[key], r['m'].strftime('%Y-%m'))]
                x[0] += r['t']; x[1] += r['c']; x[2] += r['o']

    heat(H, 'plant_id', 'incident_datetime', Q(eff__in=('CLOSED', 'CLOSED_LATE')))
    heat(I, 'plant_id', 'incident_date', Q(status='CLOSED'))
    heat(S.exclude(status='CANCELLED'), 'plants__id', 'scheduled_date', Q(eff_status__in=('CLOSED', 'CLOSED_LATE')))
    mb = [_month_bounds(m) for m in hm_months]
    heatmap = dict(months=hm_months, rows=[dict(
        id=p.id, name=p.name, url=_list_url(act, dict(f, plants=[p.id]), st),
        urls=[_list_url(act, _within(dict(f, plants=[p.id]), a, b), st) for a, b in mb],
        values=[round(cell[(p.id, m)][1] * 100 / cell[(p.id, m)][0]) if cell[(p.id, m)][0] else None
                for m in hm_months]) for p in plants])
    plant_month = dict(months=hm_months, rows=[dict(name=p.name, cells=[
        dict(total=cell[(p.id, m)][0], closed=cell[(p.id, m)][1], overdue=cell[(p.id, m)][2])
        for m in hm_months]) for p in plants])

    tables = dict(
        pending=_rows(H.filter(bucket__in=('Open', 'In Progress')), I.filter(bucket__in=('Open', 'In Progress')),
                      S.filter(bucket__in=('Open', 'In Progress')), 6),
        overdue=_rows(H.filter(bucket='Overdue'), I.filter(bucket='Overdue'), S.filter(bucket='Overdue'), 6),
        recent=_rows(H, I, S, 6, oldest_first=False))

    echo = {k: (v.isoformat() if hasattr(v, 'isoformat') else v) for k, v in f.items()}
    out = dict(filters=echo, kpis=kpis, status_cards=status_cards, totals=totals,
               status_options=status_options, matrix=matrix,
               activity_mix=dict(Hazard=nH, Injury=nI, Inspection=nS), risk=risk,
               trend=trend, plant_load=plant_load, dept_load=dept_load, person_load=person_load,
               aging=aging_rows, heatmap=heatmap, plant_month=plant_month, tables=tables,
               years=_years(user), year=f['year'],
               no_answer_conv=_no_answer_conversion(user, f, pids),
               generated_at=timezone.now().isoformat(timespec='seconds'))
    out['hazard_category'] = hazard_category
    out['inspection_template'] = _type_rows(
        S, 'template_id', InspectionTemplate, 'template_name', 'Inspection', 'templates', f)
    out['injury_type'] = _type_rows(
        I, 'incident_type_id', IncidentType, 'name', 'Injury', 'incident_types', f)
    out['filter_counts'] = _filter_counts(user, f)
    out.update(_report(H, I, S, plants, dept_names))
    return out


# ============================================================ drill-down
def build_records(user, g):
    f = parse_filters(g)
    H, I, S, _ = _base(user, f)
    H, I, S = _apply_status(H, I, S, f)
    module, key = g.get('module', ''), g.get('key', '')

    def sel(qs, m):
        if module not in ('', m): return qs.none()
        if not key: return qs
        return qs.filter(bucket=key) if f['activity'] == 'All' else qs.filter(**{STATUS_FIELD[m]: key})

    return dict(rows=_rows(sel(H, 'Hazard'), sel(I, 'Injury'), sel(S, 'Inspection'), 300))


# ============================================================ dependent dropdown options
def build_options(user, g):
    f = parse_filters(g)
    allowed = accessible_plants(user)
    pids = _plant_scope(user, f)
    zones = Zone.objects.filter(is_active=True, plant_id__in=pids).order_by('plant__name', 'name')
    locs = Location.objects.filter(is_active=True, zone__plant_id__in=pids)
    if f['zones']: locs = locs.filter(zone_id__in=f['zones'])
    subs = SubLocation.objects.filter(is_active=True, location__zone__plant_id__in=pids)
    if f['zones']: subs = subs.filter(location__zone_id__in=f['zones'])
    if f['locations']: subs = subs.filter(location_id__in=f['locations'])
    # user dropdown: users of the selected plants (all accessible plants when none is selected)
    scope_users = (
        User.objects
        .filter(is_active=True, is_superuser=False)
        .filter(Q(plant_id__in=pids) | Q(assigned_plants__id__in=pids))
        # exclude admin-role users and is_admin_user flag
        .exclude(role__name__iexact='ADMIN')
        .exclude(**({'is_admin_user': True}
                    if 'is_admin_user' in {x.name for x in User._meta.get_fields()} else {}))
        .distinct()
    )

    depts = Department.objects.filter(is_active=True, users__in=scope_users).distinct().order_by('name')
    roles = Role.objects.all().order_by('name')
    if not _is_admin(user):
        roles = roles.exclude(name__iexact='ADMIN')

    users = scope_users
    if f['departments']:
        users = users.filter(department_id__in=f['departments'])
    if f['roles']:
        users = users.filter(role_id__in=f['roles'])
    nm = lambda qs, a='name': [dict(id=o.id, name=getattr(o, a)) for o in qs]
    ch = lambda choices: [dict(id=k, name=l) for k, l in choices]
    return dict(
        plants=nm(allowed.order_by('name')), zones=nm(zones), locations=nm(locs.order_by('name')),
        sublocations=nm(subs.order_by('name')), departments=nm(depts), roles=nm(roles),
        users=[dict(id=u.id, name=u.get_full_name()) for u in users.order_by('first_name', 'last_name')[:500]],
        hazard_types=ch(Hazard.HAZARD_TYPE_CHOICES), hazard_categories=ch(Hazard.HAZARD_CATEGORIES), risks=ch(Hazard.SEVERITY_CHOICES),
        finding_risks=ch(InspectionFinding._meta.get_field(FINDING_RISK).choices) if FINDING_RISK else [],
        templates=nm(InspectionTemplate.objects.filter(is_active=True).order_by('template_name'), 'template_name'),
        categories=nm(InspectionCategory.objects.filter(is_active=True).order_by('category_name'), 'category_name'),
        incident_types=nm(IncidentType.objects.filter(is_active=True).order_by('name')))