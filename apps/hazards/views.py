import logging
from urllib import request

from django.contrib.auth.mixins import LoginRequiredMixin
from django.views.generic import DeleteView, ListView, CreateView, UpdateView, DetailView, TemplateView
from django.urls import reverse, reverse_lazy
from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.db.models import Q, Value, Count
from django.db.models.functions import Coalesce, TruncMonth
from django.http import JsonResponse, HttpResponse
from django.utils import timezone
from django.utils.safestring import mark_safe
from django.contrib.auth import get_user_model
from django.views import View

import datetime
import json
import openpyxl
from openpyxl.utils import get_column_letter
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from dateutil.relativedelta import relativedelta

from apps.organizations.models import *
from apps.organizations.models import Plant, Zone, Location, SubLocation
from apps.common.image_utils import compress_image, compress_video
from apps.notifications.services import NotificationService
from apps.dashboards.dashboard_service import dashboard_queryset
from .models import Hazard, HazardPhoto, HazardVideo, HazardActionItem
from .forms import HazardForm
from .utils import generate_hazard_pdf


User = get_user_model()
logger = logging.getLogger(__name__)

# ============================================================================
# HELPERS
# ============================================================================

def is_hazard_admin(user):
    role = getattr(user, 'role', None)
    return bool(user.is_superuser or (role and role.name == 'ADMIN'))


def can_view_plant_data(user):
    return is_hazard_admin(user) or user.has_permission('ACCESS_PLANT_HAZARD_DATA')


def accessible_plants(user):
    """Plants to show in dropdowns. Empty without the permission."""
    if is_hazard_admin(user):
        return Plant.objects.filter(is_active=True).order_by('name')
    if not can_view_plant_data(user):
        return Plant.objects.none()
    ids = [p.id for p in user.get_all_plants()]
    if not ids and getattr(user, 'plant_id', None):
        ids = [user.plant_id]
    return Plant.objects.filter(id__in=ids, is_active=True).order_by('name')


def visible_hazards(user):
    if is_hazard_admin(user):
        return Hazard.objects.all()
    return Hazard.objects.filter(
        Q(reported_by=user) | Q(plant__in=accessible_plants(user))
    )


def _get_request_ids(request, name):
    return [v for v in request.GET.getlist(name) if v not in ('', None)]


def _get_request_int_ids(request, name):
    out = []
    for v in request.GET.getlist(name):
        if v and str(v).isdigit():
            iv = int(v)
            if iv not in out:
                out.append(iv)
    return out


def _month_q_from_ids(month_ids):
    mq = Q()
    has_any = False
    for mv in month_ids:
        try:
            y, m = map(int, mv.split('-'))
            mq |= Q(incident_datetime__year=y, incident_datetime__month=m)
            has_any = True
        except (ValueError, TypeError):
            continue
    return mq if has_any else None


HAZARD_STATUS_FILTER_CHOICES = [
    ('REPORTED', 'Reported'),
    ('ACTION_ASSIGNED', 'Action Assigned'),
    ('CLOSED', 'Closed'),
    ('OVERDUE', 'Overdue'),
    ('CLOSED_LATE', 'Closed Late'),
]

HAZARD_STATUS_LABELS = dict(HAZARD_STATUS_FILTER_CHOICES)


def filter_hazards_by_status(queryset, selected_status):
    """Apply a single computed hazard status filter without changing the model schema."""
    if not selected_status:
        return queryset

    normalized_status = selected_status.upper()

    if normalized_status == 'IN_PROGRESS':
        normalized_status = 'ACTION_ASSIGNED'

    if normalized_status == 'OPEN':
        return queryset.exclude(status='CLOSED')

    if normalized_status in {'REPORTED', 'ACTION_ASSIGNED'}:
        matched_hazard_ids = [
            hazard.pk for hazard in queryset.prefetch_related('action_items')
            if hazard.effective_status == normalized_status
        ]
        return queryset.filter(pk__in=matched_hazard_ids)

    if normalized_status in {'OVERDUE', 'CLOSED', 'CLOSED_LATE', 'LATE_CLOSED'}:
        target_status = 'CLOSED_LATE' if normalized_status == 'LATE_CLOSED' else normalized_status
        matched_hazard_ids = [
            hazard.pk for hazard in queryset.prefetch_related('action_items')
            if hazard.effective_status == target_status
        ]
        return queryset.filter(pk__in=matched_hazard_ids)

    return queryset.filter(status=selected_status)


def filter_hazards_by_statuses(queryset, selected_statuses):
    """Apply multiple computed hazard statuses (OR semantics)."""
    statuses = [s for s in (selected_statuses or []) if s]
    if not statuses:
        return queryset

    # Normalize aliases and de-duplicate
    normalized = []
    for s in statuses:
        s = s.upper()
        if s == 'IN_PROGRESS':
            s = 'ACTION_ASSIGNED'
        if s == 'LATE_CLOSED':
            s = 'CLOSED_LATE'
        if s not in normalized:
            normalized.append(s)

    # OPEN is a wildcard: everything except CLOSED
    if 'OPEN' in normalized:
        return queryset.exclude(status='CLOSED')

    # Statuses that depend on effective_status (computed in Python).
    # CLOSED must be here too, because Closed Late also has status='CLOSED' in the DB.
    COMPUTED = {'REPORTED', 'ACTION_ASSIGNED', 'OVERDUE', 'CLOSED', 'CLOSED_LATE'}

    # Anything else can be filtered directly on the model field
    db_statuses = [s for s in normalized if s not in COMPUTED]

    computed_statuses = [s for s in normalized if s in COMPUTED]

    hazard_pks = set()
    if computed_statuses:
        for hazard in queryset.prefetch_related('action_items'):
            if hazard.effective_status in computed_statuses:
                hazard_pks.add(hazard.pk)

    if db_statuses and hazard_pks:
        return queryset.filter(Q(status__in=db_statuses) | Q(pk__in=hazard_pks))
    if db_statuses:
        return queryset.filter(status__in=db_statuses)
    if hazard_pks:
        return queryset.filter(pk__in=hazard_pks)
    return queryset.none()


def _resolve_selected_statuses(params):
    """
    Read multi-check 'statuses' from a QueryDict and fold in any legacy
    single 'status' parameter. Returns (list, singular_alias).
    """
    status_list = [s for s in params.getlist('statuses') if s]
    legacy = params.get('status', '')
    if legacy and legacy not in status_list:
        status_list.append(legacy)
    singular = status_list[0] if len(status_list) == 1 else ''
    return status_list, singular

def _multi_values(params, plural, singular=None):
    """Return de-duplicated non-empty values from ?plural=a&plural=b (+ legacy ?singular=a)."""
    values = [v for v in params.getlist(plural) if v]
    if singular:
        legacy = params.get(singular, '')
        if legacy and legacy not in values:
            values.append(legacy)
    return list(dict.fromkeys(values))


def _multi_int_values(params, name):
    return [int(v) for v in _multi_values(params, name) if str(v).isdigit()]

# ============================================================================
# DASHBOARD (simple)
# ============================================================================

class HazardDashboardView(LoginRequiredMixin, TemplateView):
    """Hazard Management Dashboard"""
    template_name = 'hazards/dashboard.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user

        hazards = visible_hazards(user)
        context['can_view_plant_data'] = can_view_plant_data(user)

        context['total_hazards'] = hazards.count()
        context['open_hazards'] = hazards.exclude(status='CLOSED').count()
        context['this_month_hazards'] = hazards.filter(
            incident_datetime__month=datetime.date.today().month,
            incident_datetime__year=datetime.date.today().year
        ).count()

        context['critical_hazards'] = hazards.filter(severity='critical').count()
        context['low_risk'] = hazards.filter(severity='low').count()
        context['medium_risk'] = hazards.filter(severity='medium').count()
        context['high_risk'] = hazards.filter(severity='high').count()

        context['recent_hazards'] = hazards.order_by('-incident_datetime')[:10]

        return context


# ============================================================================
# HAZARD LIST
# ============================================================================

class HazardListView(LoginRequiredMixin, ListView):
    """
    Admin: all hazards.
    ACCESS_PLANT_HAZARD_DATA: assigned plants' hazards and own reports.
    Others: own reports only.
    """
    model = Hazard
    template_name = 'hazards/hazard_list.html'
    context_object_name = 'hazards'
    paginate_by = 20

    def get_available_plants(self):
        return accessible_plants(self.request.user)

    def get_selected_plant_ids(self, available_plants=None):
        if available_plants is None:
            available_plants = self.get_available_plants()
        allowed_ids = set(available_plants.values_list('pk', flat=True))
        selected_ids = []
        for raw_id in self.request.GET.getlist('plants'):
            try:
                plant_id = int(raw_id)
            except (TypeError, ValueError):
                continue
            if plant_id in allowed_ids and plant_id not in selected_ids:
                selected_ids.append(plant_id)
        return selected_ids

    def get_queryset(self):
        params = self.request.GET
        # ---- Opened from the dashboard ----
        if params.get('dash'):
            from apps.dashboards.dashboard_service import dashboard_queryset
            ids = dashboard_queryset('Hazard', self.request.user, params).values('pk')
            queryset = Hazard.objects.filter(pk__in=ids).select_related(
                'plant', 'location', 'reported_by'
            ).order_by('-incident_datetime')
            search = params.get('search', '')
            if search:
                queryset = queryset.filter(
                    Q(report_number__icontains=search) |
                    Q(hazard_title__icontains=search)
                )
            print("DASH FILTER COUNT:", queryset.count())
            return queryset
        
        queryset = visible_hazards(self.request.user).select_related(
            'plant', 'location', 'reported_by'
        ).order_by('-created_at', '-pk')
        # Summary links preserve their reporter filters so the linked list uses
        # the same population as the summary counts.
        summary_depts = [v for v in params.getlist('summary_dept') if v.isdigit()]
        summary_roles = params.getlist('summary_role')
        summary_users = [v for v in params.getlist('summary_user') if v.isdigit()]
        if summary_depts:
            queryset = queryset.filter(reported_by__department_id__in=summary_depts)
        if summary_roles:
            queryset = queryset.filter(reported_by__role__name__in=summary_roles)
        if summary_users:
            queryset = queryset.filter(reported_by_id__in=summary_users)

        # Multi-value plant filter (validated against user's accessible plants)
        selected_plant_ids = self.get_selected_plant_ids()
        if selected_plant_ids:
            queryset = queryset.filter(plant_id__in=selected_plant_ids)

        search = params.get('search', '')
        if search:
            queryset = queryset.filter(
                Q(report_number__icontains=search) |
                Q(hazard_title__icontains=search)
            )

        hazard_types = _multi_values(params, 'hazard_types', 'hazard_type')
        if hazard_types:
            queryset = queryset.filter(hazard_type__in=hazard_types)

        risk_levels = _multi_values(params, 'risk_levels', 'risk_level')
        if risk_levels:
            queryset = queryset.filter(severity__in=risk_levels)

        status_list, _ = _resolve_selected_statuses(params)
        if status_list:
            queryset = filter_hazards_by_statuses(queryset, status_list)

        assigned_by_ids = _multi_int_values(params, 'assigned_by')
        if assigned_by_ids:
            queryset = queryset.filter(reported_by_id__in=assigned_by_ids)

        assigned_to_ids = _multi_int_values(params, 'assigned_to')
        if assigned_to_ids:
            emails = User.objects.filter(
                id__in=assigned_to_ids
            ).values_list('email', flat=True)
            email_q = Q()
            for email in emails:
                if email:
                    email_q |= Q(action_items__responsible_emails__icontains=email)
            if email_q:
                queryset = queryset.filter(email_q).distinct()

        if params.get('date_from'):
            queryset = queryset.filter(incident_datetime__date__gte=params['date_from'])
        if params.get('date_to'):
            queryset = queryset.filter(incident_datetime__date__lte=params['date_to'])

        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        params = self.request.GET
        visible = visible_hazards(user)

        def user_label(u):
            return u.get_full_name() or u.username

        context['can_view_plant_data'] = can_view_plant_data(user)

        # Plant
        filter_plants = self.get_available_plants()
        selected_plant_ids = self.get_selected_plant_ids(filter_plants)
        context['plant_options'] = [(p.pk, p.name) for p in filter_plants]
        context['selected_plant_values'] = [str(i) for i in selected_plant_ids]

        # Assigned By
        assigned_by_users = User.objects.filter(
            hazards_reported__in=visible,
            is_active=True,
            is_superuser=False,
            is_active_employee=True
        ).distinct().order_by('first_name', 'last_name')
        context['assigned_by_options'] = [(u.pk, user_label(u)) for u in assigned_by_users]

        selected_assigned_by = _multi_int_values(params, 'assigned_by')

        # Assigned To (depends on Assigned By)
        action_items = HazardActionItem.objects.filter(
            hazard__in=visible
        ).exclude(responsible_emails='')
        if selected_assigned_by:
            action_items = action_items.filter(
                hazard__reported_by_id__in=selected_assigned_by
            )

        assigned_emails = {
            email.strip()
            for action in action_items
            for email in action.responsible_emails.split(',')
            if email.strip()
        }
        assigned_to_users = User.objects.filter(
            email__in=assigned_emails,
            is_active=True,
            is_superuser=False,
            is_active_employee=True
        ).distinct().order_by('first_name', 'last_name')
        valid_assigned_to = set(assigned_to_users.values_list('pk', flat=True))
        selected_assigned_to = [
            i for i in _multi_int_values(params, 'assigned_to') if i in valid_assigned_to
        ]
        context['assigned_to_options'] = [(u.pk, user_label(u)) for u in assigned_to_users]

        # Static choices
        context['hazard_types'] = Hazard.HAZARD_TYPE_CHOICES
        context['risk_levels'] = Hazard.SEVERITY_CHOICES
        context['status_choices'] = HAZARD_STATUS_FILTER_CHOICES

        # Selected values (strings, so the include can compare them)
        context['selected_hazard_types'] = _multi_values(params, 'hazard_types', 'hazard_type')
        context['selected_risk_levels'] = _multi_values(params, 'risk_levels', 'risk_level')
        status_list, _ = _resolve_selected_statuses(params)
        context['selected_status_ids'] = status_list
        context['selected_assigned_by_values'] = [str(i) for i in selected_assigned_by]
        context['selected_assigned_to_values'] = [str(i) for i in selected_assigned_to]

        context['search_query'] = params.get('search', '')

        query_params = params.copy()
        query_params.pop('page', None)
        context['query_params'] = query_params

        return context


# ============================================================================
# HAZARD CREATE / DETAIL / UPDATE / DELETE
# ============================================================================

class HazardCreateView(LoginRequiredMixin, CreateView):
    model = Hazard
    form_class = HazardForm
    template_name = 'hazards/hazard_create.html'
    success_url = reverse_lazy('hazards:hazard_list')

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['user'] = self.request.user
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user

        context['cancel_url'] = (self.request.GET.get('next') or self.request.META.get('HTTP_REFERER') or '/')
        context['user_assigned_plants'] = user.assigned_plants.filter(is_active=True)
        context['departments'] = Department.objects.filter(is_active=True).order_by('name')
        context['hazard_categories'] = Hazard.HAZARD_CATEGORIES
        return context

    def post(self, request, *args, **kwargs):
        self.object = None
        return self.handle_multiple_hazards(request)

    def handle_multiple_hazards(self, request):
        user = request.user
        hazard_count = int(request.POST.get('hazard_count', 1))

        created_hazards = []
        photos_uploaded_total = 0

        for hazard_index in range(hazard_count):
            hazard = Hazard()
            prefix = f'hazard_{hazard_index}_'

            hazard.reported_by = user
            hazard.reporter_name = user.get_full_name()
            hazard.reporter_email = user.email
            hazard.reporter_phone = getattr(user, 'phone', '')
            hazard.report_source = 'web_portal'

            hazard_type = request.POST.get(f'{prefix}hazard_type')
            hazard_category = request.POST.get(f'{prefix}hazard_category')
            severity = request.POST.get(f'{prefix}severity')
            hazard_description = request.POST.get(f'{prefix}hazard_description')
            immediate_action = request.POST.get(f'{prefix}immediate_action', '')

            if not hazard_type or not hazard_category or not severity or not hazard_description:
                messages.error(request, f'Missing required fields for Hazard #{hazard_index + 1}')
                return redirect('hazards:hazard_create')

            hazard.hazard_type = hazard_type
            hazard.hazard_category = hazard_category
            hazard.severity = severity
            hazard.hazard_description = hazard_description
            hazard.immediate_action = immediate_action

            plant_id = (
                request.POST.get('plant') or
                request.POST.get('id_plant') or
                request.POST.get(f'{prefix}plant') or
                request.POST.get(f'{prefix}id_plant')
            )
            zone_id = (
                request.POST.get('zone') or
                request.POST.get('id_zone') or
                request.POST.get(f'{prefix}zone') or
                request.POST.get(f'{prefix}id_zone')
            )
            location_id = (
                request.POST.get('location') or
                request.POST.get('id_location') or
                request.POST.get(f'{prefix}location') or
                request.POST.get(f'{prefix}id_location')
            )
            sublocation_id = (
                request.POST.get('sublocation') or
                request.POST.get('id_sublocation') or
                request.POST.get(f'{prefix}sublocation') or
                request.POST.get(f'{prefix}id_sublocation')
            )

            if not plant_id and user.plant:
                plant_id = user.plant.id
            if not zone_id and hasattr(user, 'zone') and user.zone:
                zone_id = user.zone.id
            if not location_id and hasattr(user, 'location') and user.location:
                location_id = user.location.id

            if not plant_id:
                messages.error(request, f'Plant is required for Hazard #{hazard_index + 1}')
                return redirect('hazards:hazard_create')

            if not location_id:
                messages.error(request, f'Location is required for Hazard #{hazard_index + 1}')
                return redirect('hazards:hazard_create')

            hazard.plant_id = plant_id
            hazard.zone_id = zone_id if zone_id else None
            hazard.location_id = location_id
            hazard.sublocation_id = sublocation_id if sublocation_id else None

            incident_datetime_str = request.POST.get('incident_datetime')
            if incident_datetime_str:
                try:
                    hazard.incident_datetime = datetime.datetime.fromisoformat(incident_datetime_str)
                    if timezone.is_naive(hazard.incident_datetime):
                        hazard.incident_datetime = timezone.make_aware(hazard.incident_datetime)
                except Exception:
                    hazard.incident_datetime = timezone.now()
            else:
                hazard.incident_datetime = timezone.now()

            behalf_checkbox = request.POST.get(f'{prefix}behalf_checkbox')
            if behalf_checkbox:
                hazard.behalf_person_name = request.POST.get(f'{prefix}behalf_person_name', '')
                behalf_dept_id = request.POST.get(f'{prefix}behalf_person_dept')
                if behalf_dept_id:
                    hazard.behalf_person_dept_id = behalf_dept_id

            type_display = dict(Hazard.HAZARD_TYPE_CHOICES).get(hazard_type, hazard_type)
            category_display = dict(Hazard.HAZARD_CATEGORIES).get(hazard_category, hazard_category)
            hazard.hazard_title = f"{type_display} - {category_display}"

            hazard.status = 'REPORTED'
            hazard.approval_status = 'PENDING'

            severity_days = {'low': 30, 'medium': 15, 'high': 7, 'critical': 1}
            base_date = timezone.now().date()
            hazard.action_deadline = base_date + timezone.timedelta(
                days=severity_days.get(severity, 15)
            )

            try:
                hazard.save()
            except Exception as e:
                import traceback
                traceback.print_exc()
                messages.error(request, f'Error saving Hazard #{hazard_index + 1}: {str(e)}')
                continue

            photos_uploaded = 0
            photo_count = int(request.POST.get(f'{prefix}photo_count', 1))

            for i in range(photo_count):
                photo_key = f'{prefix}photo_{i}'
                photo = request.FILES.get(photo_key)
                if photo:
                    try:
                        compressed_photo = compress_image(photo)
                        HazardPhoto.objects.create(
                            hazard=hazard,
                            photo=compressed_photo,
                            photo_type='evidence',
                            uploaded_by=user
                        )
                        photos_uploaded += 1
                    except Exception as e:
                        print(f"Photo error: {e}")

            for video in request.FILES.getlist(f'{prefix}videos'):
                try:
                    compressed_video = compress_video(video)
                    HazardVideo.objects.create(
                        hazard=hazard,
                        video=compressed_video,
                        video_type='evidence',
                        uploaded_by=user
                    )
                except Exception as e:
                    print(f"Video error: {e}")

            photos_uploaded_total += photos_uploaded
            created_hazards.append(hazard)

            try:
                NotificationService.notify(
                    content_object=hazard,
                    notification_type='HAZARD_REPORTED',
                    module='HAZARD'
                )
            except Exception as e:
                print(f"Notification error: {e}")

        if not created_hazards:
            messages.error(request, 'No hazards were created. Please try again.')
            return redirect('hazards:hazard_create')

        if len(created_hazards) == 1:
            hazard = created_hazards[0]
            messages.success(
                request,
                mark_safe(
                    f'<strong>✅ Hazard Report Submitted!</strong><br>'
                    f'Report No: {hazard.report_number}<br>'
                    f'Severity: {hazard.get_severity_display()}<br>'
                    f'Photos: {photos_uploaded_total}'
                )
            )
        else:
            report_numbers = ', '.join([h.report_number for h in created_hazards])
            messages.success(
                request,
                mark_safe(
                    f'<strong>✅ {len(created_hazards)} Hazards Submitted!</strong><br>'
                    f'Reports: {report_numbers}<br>'
                    f'Photos: {photos_uploaded_total}'
                )
            )

        return redirect(self.success_url)


class HazardDetailView(LoginRequiredMixin, DetailView):
    model = Hazard
    template_name = 'hazards/hazard_detail.html'
    context_object_name = 'hazard'

    def get_queryset(self):
        return Hazard.objects.select_related(
            'plant', 'zone', 'location', 'sublocation',
            'reported_by', 'assigned_to', 'approved_by',
            'behalf_person', 'behalf_person_dept'
        ).prefetch_related(
            'photos', 'videos', 'action_items'
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        hazard = self.get_object()
        context['action_items'] = hazard.action_items.all()
        context['photos'] = hazard.photos.all()
        context['videos'] = hazard.videos.all()
        context['cancel_url'] = (self.request.GET.get('next') or self.request.META.get('HTTP_REFERER') or '/')
        return context


class HazardUpdateView(LoginRequiredMixin, UpdateView):
    model = Hazard
    form_class = HazardForm
    template_name = 'hazards/hazard_update.html'

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['user'] = self.request.user
        return kwargs

    def get_success_url(self):
        return reverse_lazy('hazards:hazard_detail', kwargs={'pk': self.object.pk})

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        context['cancel_url'] = (self.request.GET.get('next') or self.request.META.get('HTTP_REFERER') or '/')
        context['user_assigned_plants'] = user.assigned_plants.filter(is_active=True)
        hazard = self.object
        context['departments'] = Department.objects.filter(is_active=True).order_by('name')
        context['photos'] = hazard.photos.all()
        context['videos'] = hazard.videos.all()
        context['hazard_categories'] = Hazard.HAZARD_CATEGORIES
        return context

    def form_valid(self, form):
        hazard = form.save(commit=False)
        user = self.request.user

        hazard.reporter_name = user.get_full_name()
        hazard.reporter_email = user.email
        hazard.reporter_phone = getattr(user, 'phone', '')

        type_display = dict(Hazard.HAZARD_TYPE_CHOICES).get(hazard.hazard_type, hazard.hazard_type)
        category_display = dict(Hazard.HAZARD_CATEGORIES).get(hazard.hazard_category, hazard.hazard_category)
        hazard.hazard_title = f"{type_display} - {category_display}"

        severity_days = {'low': 30, 'medium': 15, 'high': 7, 'critical': 1}
        base_date = hazard.incident_datetime.date() if hazard.incident_datetime else timezone.now().date()
        hazard.action_deadline = base_date + timezone.timedelta(
            days=severity_days.get(hazard.severity, 15)
        )

        behalf_checkbox = self.request.POST.get('behalf_checkbox')
        if behalf_checkbox:
            hazard.behalf_person_name = self.request.POST.get('behalf_person_name', '')
            behalf_dept_id = self.request.POST.get('behalf_person_dept')
            if behalf_dept_id:
                hazard.behalf_person_dept_id = behalf_dept_id
        else:
            hazard.behalf_person_name = None
            hazard.behalf_person_dept = None

        hazard.save()

        for key in self.request.POST:
            if key.startswith('keep_photo_') and self.request.POST[key] == '0':
                photo_id = key.split('_')[-1]
                HazardPhoto.objects.filter(id=photo_id, hazard=hazard).delete()

        photo_index = 0
        while True:
            photo_key = f'photo_{photo_index}'
            if photo_key in self.request.FILES:
                try:
                    photo = self.request.FILES[photo_key]
                    compressed_photo = compress_image(photo)
                    HazardPhoto.objects.create(
                        hazard=hazard,
                        photo=compressed_photo,
                        photo_type='evidence',
                        uploaded_by=user
                    )
                except Exception as e:
                    print(f"❌ Error uploading photo {photo_key}: {e}")
                photo_index += 1
            else:
                break

        for video in self.request.FILES.getlist('videos'):
            try:
                compressed_video = compress_video(video)
                HazardVideo.objects.create(
                    hazard=hazard,
                    video=compressed_video,
                    video_type='evidence',
                    uploaded_by=user
                )
            except Exception as e:
                print(f"Error uploading video: {e}")

        messages.success(
            self.request,
            mark_safe(
                f'<strong>✅ Hazard Report Updated!</strong><br>'
                f'Report No: {hazard.report_number}<br>'
                f'Severity: {hazard.get_severity_display()}'
            )
        )

        return redirect(self.get_success_url())

    def form_invalid(self, form):
        for field, errors in form.errors.items():
            print(f"  {field}: {errors}")
        return super().form_invalid(form)


class HazardDeleteView(LoginRequiredMixin, View):

    def get(self, request, pk):
        hazard = get_object_or_404(Hazard, pk=pk)
        return render(
            request,
            'hazards/hazard_confirm_delete.html',
            {'hazard': hazard}
        )

    def post(self, request, pk):
        hazard = get_object_or_404(Hazard, pk=pk)
        hazard.delete()
        messages.success(request, "Hazard deleted successfully.")
        return redirect('hazards:hazard_list')


# ============================================================================
# ACTION ITEM CREATE / UPDATE
# ============================================================================

class HazardActionItemCreateView(LoginRequiredMixin, CreateView):
    model = HazardActionItem
    template_name = 'hazards/action_item_create.html'
    fields = []

    def dispatch(self, request, *args, **kwargs):
        self.hazard = get_object_or_404(Hazard, pk=self.kwargs['hazard_pk'])
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['hazard'] = self.hazard

        if hasattr(self.hazard, 'get_severity_deadline_days'):
            severity_days = self.hazard.get_severity_deadline_days()
        else:
            severity_map = {'low': 30, 'medium': 15, 'high': 7, 'critical': 1}
            severity_days = severity_map.get(self.hazard.severity, 15)

        auto_target_date = timezone.now().date() + timezone.timedelta(days=severity_days)
        context['auto_target_date'] = auto_target_date.strftime('%Y-%m-%d')
        context['severity_days'] = severity_days
        context['cancel_url'] = (self.request.GET.get('next') or self.request.META.get('HTTP_REFERER') or '/')

        user = self.request.user
        context['plant_users'] = []
        context['plant_name'] = 'the relevant location'

        if self.hazard.plant:
            plant_filter = Q(plant=self.hazard.plant) | Q(assigned_plants=self.hazard.plant)
            responsible_users_query = User.objects.filter(plant_filter)

            if self.hazard.zone:
                zone_filter = Q(zone=self.hazard.zone) | Q(assigned_zones=self.hazard.zone)
                responsible_users_query = responsible_users_query.filter(zone_filter)
                context['plant_name'] = f"{self.hazard.plant.name} - {self.hazard.zone.name}"
            else:
                context['plant_name'] = self.hazard.plant.name

            final_users = responsible_users_query.filter(
                is_active=True,
                is_active_employee=True
            ).exclude(
                id=user.id
            ).distinct().select_related(
                'department', 'role'
            ).order_by('first_name', 'last_name')

            context['plant_users'] = final_users

        return context

    def post(self, request, *args, **kwargs):
        assignment_type = request.POST.get('assignment_type')

        try:
            action_description = request.POST.get('action_description', '').strip()
            target_date_str = request.POST.get('target_date')
            attachment = request.FILES.get('attachment')

            if assignment_type == 'self' and not action_description:
                messages.error(request, 'The "Action Taken" description is required for self-assignment.')
                return redirect('hazards:action_item_create', hazard_pk=self.hazard.pk)

            if not target_date_str:
                messages.error(request, 'Target date is required.')
                return redirect('hazards:action_item_create', hazard_pk=self.hazard.pk)

            target_date = datetime.datetime.strptime(target_date_str, '%Y-%m-%d').date()

            if assignment_type == 'self':
                if not attachment:
                    messages.error(request, 'An attachment is required to self-assign and close an action.')
                    return redirect('hazards:action_item_create', hazard_pk=self.hazard.pk)

                action_item = HazardActionItem(
                    hazard=self.hazard,
                    action_description=action_description,
                    created_by=request.user,
                    is_self_assigned=True,
                    target_date=target_date,
                    responsible_emails=request.user.email,
                    status='PENDING',
                    completion_remarks='Self-assigned and completed by reporter.',
                    attachment=attachment
                )
                action_item.save()
                action_item.completed_by_users.add(request.user)
                action_item.save()

                self.hazard.status = 'CLOSED'
                self.hazard.save(update_fields=['status'])

            else:
                responsible_emails = request.POST.getlist('responsible_emails')
                if not responsible_emails:
                    messages.error(request, 'Please select at least one user to assign this action to.')
                    return redirect('hazards:action_item_create', hazard_pk=self.hazard.pk)

                responsible_emails_str = ",".join(responsible_emails)

                action_item = HazardActionItem.objects.create(
                    hazard=self.hazard,
                    action_description=action_description,
                    created_by=request.user,
                    is_self_assigned=False,
                    target_date=target_date,
                    responsible_emails=responsible_emails_str,
                    status='PENDING',
                    attachment=attachment
                )

                self.hazard.status = 'ACTION_ASSIGNED'
                self.hazard.save(update_fields=['status'])

                try:
                    responsible_users = User.objects.filter(
                        email__in=responsible_emails,
                        is_active=True
                    )
                    NotificationService.notify(
                        content_object=action_item,
                        notification_type='HAZARD_ACTION_ASSIGNED',
                        module='HAZARD_ACTION',
                        extra_recipients=list(responsible_users)
                    )
                except Exception as e:
                    print(f"⚠️ Notification error: {e}")

                messages.success(
                    request,
                    mark_safe(
                        f'✅ <strong>Action Item Created!</strong><br>'
                        f'Assigned to <strong>{len(responsible_emails)}</strong> user(s)<br>'
                        f'Status: <strong>PENDING</strong><br>'
                        f'Hazard status: <strong>ACTION_ASSIGNED</strong>'
                    )
                )

            return redirect('hazards:hazard_detail', pk=self.hazard.pk)

        except Exception as e:
            import traceback
            traceback.print_exc()
            messages.error(request, f'Error creating action item: {str(e)}')
            return redirect('hazards:action_item_create', hazard_pk=self.hazard.pk)

    def get_success_url(self):
        return reverse_lazy('hazards:hazard_detail', kwargs={'pk': self.hazard.pk})


class HazardActionItemUpdateView(LoginRequiredMixin, UpdateView):
    model = HazardActionItem
    template_name = "hazards/action_item_update.html"
    fields = []

    def dispatch(self, request, *args, **kwargs):
        self.object = self.get_object()
        self.hazard = self.object.hazard
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["hazard"] = self.hazard
        user = self.request.user

        context['plant_users'] = []
        context['plant_name'] = 'the relevant location'

        if self.hazard.plant:
            plant_filter = Q(plant=self.hazard.plant) | Q(assigned_plants=self.hazard.plant)
            responsible_users_query = User.objects.filter(plant_filter)

            if self.hazard.zone:
                zone_filter = Q(zone=self.hazard.zone) | Q(assigned_zones=self.hazard.zone)
                responsible_users_query = responsible_users_query.filter(zone_filter)
                context['plant_name'] = f"{self.hazard.plant.name} - {self.hazard.zone.name}"
            else:
                context['plant_name'] = self.hazard.plant.name

            final_users = responsible_users_query.filter(
                is_active=True,
                is_active_employee=True
            ).exclude(
                id=user.id
            ).distinct().select_related(
                'department', 'role'
            ).order_by('first_name', 'last_name')

            context['plant_users'] = final_users

        selected_emails = self.object.get_emails_list()
        selected_users = User.objects.filter(
            email__in=selected_emails
        ).select_related('department', 'role')

        context['selected_users'] = selected_users
        context['selected_emails'] = selected_emails

        context["severity_days"] = (
            (self.hazard.action_deadline - self.hazard.incident_datetime.date()).days
            if self.hazard.action_deadline
            else 0
        )

        context["auto_target_date"] = (
            self.object.target_date.strftime("%Y-%m-%d")
            if self.object.target_date
            else ""
        )

        context["cancel_url"] = (
            self.request.GET.get("next")
            or self.request.META.get("HTTP_REFERER")
            or "/"
        )
        context["is_self_assignment"] = self.object.is_self_assigned

        return context

    def get_success_url(self):
        return reverse_lazy(
            "hazards:hazard_detail",
            kwargs={"pk": self.object.hazard.pk},
        )

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()

        try:
            assignment_type = request.POST.get("assignment_type")
            action_description = request.POST.get("action_description", "").strip()

            if assignment_type == 'self' and not action_description:
                messages.error(request, 'The "Action Taken" description is required for self-assignment.')
                return redirect('hazards:action_item_update', pk=self.object.pk)

            self.object.action_description = action_description

            target_date = request.POST.get("target_date")
            if target_date:
                self.object.target_date = datetime.datetime.strptime(
                    target_date, "%Y-%m-%d"
                ).date()

            if "attachment" in request.FILES:
                self.object.attachment = request.FILES["attachment"]

            if assignment_type == "self":
                if "attachment" not in request.FILES and not self.object.attachment:
                    messages.error(
                        request,
                        "An attachment is required for self-assignment and completion.",
                    )
                    return redirect(
                        "hazards:action_item_update",
                        pk=self.object.pk,
                    )

                self.object.responsible_emails = request.user.email
                self.object.is_self_assigned = True
                self.object.save()

                self.object.completed_by_users.clear()
                self.object.completed_by_users.add(request.user)

            elif assignment_type == "forward":
                selected_emails = request.POST.getlist("responsible_emails")

                if not selected_emails:
                    messages.error(request, "Please select at least one user.")
                    return redirect(
                        "hazards:action_item_update",
                        pk=self.object.pk,
                    )

                self.object.responsible_emails = ",".join(selected_emails)
                self.object.is_self_assigned = False
                self.object.save()

                self.object.completed_by_users.clear()

            self.object.save()

            if hasattr(self.object.hazard, "update_status_from_action_items"):
                self.object.hazard.update_status_from_action_items()

            messages.success(
                request,
                mark_safe(
                    f"✅ <strong>Action item updated successfully!</strong><br>"
                    f"Status: <strong>{self.object.get_status_display()}</strong>"
                ),
            )

            return redirect(self.get_success_url())

        except Exception as e:
            print("Update Error:", e)
            messages.error(
                request,
                f"Error updating action item: {str(e)}",
            )
            return redirect(
                "hazards:action_item_update",
                pk=self.object.pk,
            )


# ============================================================================
# ADVANCED DASHBOARD (multi-value filters)
# ============================================================================

class HazardDashboardViews(LoginRequiredMixin, TemplateView):
    """Advanced Hazard Management Dashboard with multi-value filters."""
    template_name = 'hazards/hazards_dashboard.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        today = datetime.date.today()

        # Multi-value filters
        def ids(name):
            return [v for v in self.request.GET.getlist(name) if v not in ('', None)]

        selected_plant_ids = [int(x) for x in ids('plants') if x.isdigit()]
        selected_zone_ids = [int(x) for x in ids('zones') if x.isdigit()]
        selected_location_ids = [int(x) for x in ids('locations') if x.isdigit()]
        selected_sublocation_ids = [int(x) for x in ids('sublocations') if x.isdigit()]
        selected_month_ids = ids('months')
        selected_severity_ids = ids('severities')
        selected_category_ids = ids('categories')
        selected_type_ids = ids('hazard_types')
        selected_department_ids = [int(x) for x in ids('departments') if x.isdigit()]

        # Legacy single-value params
        legacy_pairs = (
            ('plant', selected_plant_ids),
            ('zone', selected_zone_ids),
            ('location', selected_location_ids),
            ('sublocation', selected_sublocation_ids),
            ('department', selected_department_ids),
        )
        for lk, target in legacy_pairs:
            lv = self.request.GET.get(lk, '')
            if lv and str(lv).isdigit() and int(lv) not in target:
                target.append(int(lv))

        for lk, target in (
            ('month', selected_month_ids),
            ('severity', selected_severity_ids),
            ('category', selected_category_ids),
            ('hazard_type', selected_type_ids),
        ):
            lv = self.request.GET.get(lk, '')
            if lv and lv not in target:
                target.append(lv)

        # Multi-check statuses + legacy single status
        selected_status_ids, selected_status = _resolve_selected_statuses(self.request.GET)

        selected_overdue = self.request.GET.get('overdue', '')
        selected_closed = self.request.GET.get('closed', '')

        # Base querysets
        user_plants = accessible_plants(user)
        base_hazards = visible_hazards(user)
        context['can_view_plant_data'] = can_view_plant_data(user)

        # ---- Apply multi-value filters ----
        filtered_hazards = base_hazards

        if selected_plant_ids:
            filtered_hazards = filtered_hazards.filter(plant_id__in=selected_plant_ids)
        if selected_zone_ids:
            filtered_hazards = filtered_hazards.filter(zone_id__in=selected_zone_ids)
        if selected_location_ids:
            filtered_hazards = filtered_hazards.filter(location_id__in=selected_location_ids)
        if selected_sublocation_ids:
            filtered_hazards = filtered_hazards.filter(sublocation_id__in=selected_sublocation_ids)
        if selected_severity_ids:
            filtered_hazards = filtered_hazards.filter(severity__in=selected_severity_ids)
        if selected_type_ids:
            filtered_hazards = filtered_hazards.filter(hazard_type__in=selected_type_ids)
        if selected_category_ids:
            filtered_hazards = filtered_hazards.filter(hazard_category__in=selected_category_ids)
        if selected_department_ids:
            dept_q = Q()
            for did in selected_department_ids:
                dept_q |= (
                    Q(assigned_to__department_id=did) |
                    Q(assigned_to__department__isnull=True, reported_by__department_id=did)
                )
            filtered_hazards = filtered_hazards.filter(dept_q)

        month_q = _month_q_from_ids(selected_month_ids)
        if month_q is not None:
            filtered_hazards = filtered_hazards.filter(month_q)

        # Multi-status filter
        filtered_hazards = filter_hazards_by_statuses(filtered_hazards, selected_status_ids)

        if selected_overdue == 'true':
            filtered_hazards = filter_hazards_by_statuses(filtered_hazards, ['OVERDUE'])

        if selected_closed == 'true':
            filtered_hazards = filter_hazards_by_statuses(filtered_hazards, ['CLOSED'])

        context['current_month_value'] = (
            selected_month_ids[0] if selected_month_ids else today.strftime('%Y-%m')
        )
        # FY window for total count
        if today.month >= 4:
            fy_start = datetime.date(today.year, 4, 1)
            fy_end = datetime.date(today.year + 1, 3, 31)
        else:
            fy_start = datetime.date(today.year - 1, 4, 1)
            fy_end = datetime.date(today.year, 3, 31)

        month_start = today.replace(day=1)
        if today.month == 12:
            month_end = datetime.date(today.year, 12, 31)
        else:
            month_end = datetime.date(today.year, today.month + 1, 1) - datetime.timedelta(days=1)

        # Total = all-time visible hazards (not FY-only)
        context['total_hazards'] = base_hazards.count()

        # FY count kept separately, in case your template wants it
        context['fy_hazards_count'] = base_hazards.filter(
            incident_datetime__date__gte=fy_start,
            incident_datetime__date__lte=fy_end
        ).count()

        # Closed / overdue use the filtered set (respects user's filters)
        context['closed_hazards_count'] = filter_hazards_by_statuses(
            filtered_hazards, ['CLOSED']
        ).count()
        context['overdue_hazards_count'] = filter_hazards_by_statuses(
            filtered_hazards, ['OVERDUE']
        ).count()

        # This Month = genuinely this calendar month, on the filtered set
        context['this_month_hazards'] = filtered_hazards.filter(
            incident_datetime__date__gte=month_start,
            incident_datetime__date__lte=month_end
        ).count()

        # Optional: also expose "all filtered" clearly so nothing is ambiguous
        context['filtered_hazards_count'] = filtered_hazards.count()

        # ---- Dropdown options ----
        context['plants'] = user_plants

        zone_qs = Zone.objects.filter(is_active=True)
        if not user.is_superuser and not (getattr(user, 'role', None) and user.role.name == 'ADMIN'):
            zone_qs = zone_qs.filter(plant__in=user_plants)
        if selected_plant_ids:
            zone_qs = zone_qs.filter(plant_id__in=selected_plant_ids)
        context['all_zones'] = zone_qs.order_by('name').values('id', 'name', 'plant_id')

        location_qs = Location.objects.filter(is_active=True)
        if not user.is_superuser and not (getattr(user, 'role', None) and user.role.name == 'ADMIN'):
            location_qs = location_qs.filter(zone__plant__in=user_plants)
        if selected_zone_ids:
            location_qs = location_qs.filter(zone_id__in=selected_zone_ids)
        elif selected_plant_ids:
            location_qs = location_qs.filter(zone__plant_id__in=selected_plant_ids)
        context['all_locations'] = location_qs.order_by('name').values('id', 'name', 'zone_id')

        sublocation_qs = SubLocation.objects.filter(is_active=True)
        if not user.is_superuser and not (getattr(user, 'role', None) and user.role.name == 'ADMIN'):
            sublocation_qs = sublocation_qs.filter(location__zone__plant__in=user_plants)
        if selected_location_ids:
            sublocation_qs = sublocation_qs.filter(location_id__in=selected_location_ids)
        elif selected_zone_ids:
            sublocation_qs = sublocation_qs.filter(location__zone_id__in=selected_zone_ids)
        elif selected_plant_ids:
            sublocation_qs = sublocation_qs.filter(location__zone__plant_id__in=selected_plant_ids)
        context['all_sublocations'] = sublocation_qs.order_by('name').values('id', 'name', 'location_id')

        # Month options
        month_options = []
        for i in range(12):
            cm, cy = today.month - i, today.year
            if cm <= 0:
                cm += 12
                cy -= 1
            d = datetime.date(cy, cm, 1)
            month_options.append({'value': d.strftime('%Y-%m'), 'label': d.strftime('%B %Y')})
        context['month_options'] = month_options

        context['all_departments'] = Department.objects.filter(is_active=True).order_by('name')
        context['hazard_types'] = Hazard.HAZARD_TYPE_CHOICES
        context['all_categories'] = Hazard.HAZARD_CATEGORIES
        context['status_choices'] = HAZARD_STATUS_FILTER_CHOICES
        context['severity_choices'] = Hazard.SEVERITY_CHOICES

        # Selected state
        context['selected_plant_ids'] = selected_plant_ids
        context['selected_zone_ids'] = selected_zone_ids
        context['selected_location_ids'] = selected_location_ids
        context['selected_sublocation_ids'] = selected_sublocation_ids
        context['selected_month_ids'] = selected_month_ids
        context['selected_severity_ids'] = selected_severity_ids
        context['selected_category_ids'] = selected_category_ids
        context['selected_type_ids'] = selected_type_ids
        context['selected_department_ids'] = selected_department_ids
        context['selected_status_ids'] = selected_status_ids
        context['selected_status'] = selected_status
        context['selected_overdue'] = selected_overdue
        context['selected_closed'] = selected_closed

        context['has_active_filters'] = bool(
            selected_plant_ids or selected_zone_ids or selected_location_ids
            or selected_sublocation_ids or selected_month_ids or selected_severity_ids
            or selected_category_ids or selected_type_ids or selected_department_ids
            or selected_status_ids or selected_overdue or selected_closed
        )

        # ---- Paginated list ----
        from django.core.paginator import Paginator

        hazards_qs = filtered_hazards.select_related(
            'plant', 'location', 'reported_by',
            'reported_by__department', 'assigned_to', 'assigned_to__department',
        ).prefetch_related(
            'action_items', 'action_items__completed_by_users',
        ).order_by('-incident_datetime')

        paginator = Paginator(hazards_qs, 10)
        page_number = self.request.GET.get('page')
        page_obj = paginator.get_page(page_number)

        context['page_obj'] = page_obj
        context['is_paginated'] = page_obj.has_other_pages()
        context['recent_hazards'] = page_obj.object_list

        from urllib.parse import urlencode
        querydict = self.request.GET.copy()
        querydict.pop('page', None)
        context['querystring'] = urlencode(querydict)
        context['current_filters'] = querydict.urlencode()

        # ---- Pie chart data (top categories) ----
        top_categories_query = filtered_hazards.values('hazard_category').annotate(
            count=Count('hazard_category')
        ).order_by('-count')[:3]
        category_display_map = dict(Hazard.HAZARD_CATEGORIES)

        top_category_labels, top_category_data, top_category_values = [], [], []
        for item in top_categories_query:
            top_category_labels.append(category_display_map.get(item['hazard_category'], 'Unknown'))
            top_category_data.append(item['count'])
            top_category_values.append(item['hazard_category'])

        context['top_category_labels'] = json.dumps(top_category_labels)
        context['top_category_data'] = json.dumps(top_category_data)
        context['top_category_values'] = json.dumps(top_category_values)
        context['top_hazard_categories'] = top_categories_query

        hazard_category_distribution = (
            filtered_hazards.values('hazard_category')
            .annotate(count=Count('id'))
            .order_by('-count', 'hazard_category')
        )
        category_counts = {
            item['hazard_category']: item['count']
            for item in hazard_category_distribution
        }
        all_category_labels = [label for _, label in Hazard.HAZARD_CATEGORIES]
        all_category_values = [value for value, _ in Hazard.HAZARD_CATEGORIES]
        all_category_counts = [
            category_counts.get(cv, 0) for cv in all_category_values
        ]
        context['all_category_labels'] = json.dumps(all_category_labels)
        context['all_category_values'] = json.dumps(all_category_values)
        context['all_category_counts'] = json.dumps(all_category_counts)

        category_status_counts = {
            status_key: {cv: 0 for cv in all_category_values}
            for status_key, _ in HAZARD_STATUS_FILTER_CHOICES
        }
        for hazard in filtered_hazards.prefetch_related('action_items'):
            status_key = hazard.effective_status
            if status_key not in category_status_counts:
                status_key = 'REPORTED'
            category_status_counts[status_key][hazard.hazard_category] += 1

        context['all_category_status_keys'] = json.dumps(
            [key for key, _ in HAZARD_STATUS_FILTER_CHOICES])
        context['all_category_status_labels'] = json.dumps(
            [label for _, label in HAZARD_STATUS_FILTER_CHOICES])
        context['all_category_status_data'] = json.dumps({
            status_key: [
                category_status_counts[status_key].get(cv, 0) for cv in all_category_values
            ]
            for status_key, _ in HAZARD_STATUS_FILTER_CHOICES
        })

        # ---- Monthly trend ----
        six_months_ago = today - datetime.timedelta(days=180)
        monthly_hazards = filtered_hazards.filter(
            incident_datetime__gte=six_months_ago
        ).annotate(month=TruncMonth('incident_datetime')).values('month').annotate(
            count=Count('id')
        ).order_by('month')
        context['monthly_labels'] = json.dumps(
            [item['month'].strftime('%b %Y') for item in monthly_hazards])
        context['monthly_data'] = json.dumps(
            [item['count'] for item in monthly_hazards])

        # ---- Severity ----
        severity_distribution = filtered_hazards.values('severity').annotate(count=Count('id'))
        severity_dict = {item['severity']: item['count'] for item in severity_distribution}
        severity_labels = [choice[1] for choice in Hazard.SEVERITY_CHOICES]
        severity_values = [choice[0] for choice in Hazard.SEVERITY_CHOICES]
        context['severity_labels'] = json.dumps(severity_labels)
        context['severity_data'] = json.dumps(
            [severity_dict.get(val, 0) for val in severity_values])

        # ---- Status distribution ----
        status_counts = {}
        for hazard in filtered_hazards.prefetch_related('action_items'):
            status_counts[hazard.effective_status] = status_counts.get(hazard.effective_status, 0) + 1

        status_choices_dict = dict(HAZARD_STATUS_FILTER_CHOICES)
        status_labels, status_keys, status_data = [], [], []
        for status_key, count in sorted(status_counts.items(), key=lambda item: item[1], reverse=True):
            status_labels.append(status_choices_dict.get(status_key, status_key.replace('_', ' ').title()))
            status_keys.append(status_key)
            status_data.append(count)
        context['status_labels'] = json.dumps(status_labels)
        context['status_keys'] = json.dumps(status_keys)
        context['status_data'] = json.dumps(status_data)

        dashboard_status_labels = [
            'Reported', 'Un-Assigned', 'Action Assigned', 'Closed', 'Overdue', 'Closed Late'
        ]
        dashboard_status_keys = [
            'TOTAL', 'REPORTED', 'ACTION_ASSIGNED', 'CLOSED', 'OVERDUE', 'CLOSED_LATE'
        ]
        dashboard_status_counts = {
            'TOTAL': 0 if selected_status_ids else filtered_hazards.count(),
            'REPORTED': 0, 'ACTION_ASSIGNED': 0, 'CLOSED': 0,
            'OVERDUE': 0, 'CLOSED_LATE': 0,
        }
        for hazard in filtered_hazards.prefetch_related('action_items'):
            hs = hazard.effective_status
            if hs not in ('REPORTED', 'ACTION_ASSIGNED', 'CLOSED', 'OVERDUE', 'CLOSED_LATE'):
                hs = 'REPORTED'
            dashboard_status_counts[hs] += 1

        dashboard_status_data = [
            dashboard_status_counts.get(key, 0) for key in dashboard_status_keys
        ]
        context['all_status_labels'] = json.dumps(dashboard_status_labels)
        context['all_status_keys'] = json.dumps(dashboard_status_keys)
        context['all_status_data'] = json.dumps(dashboard_status_data)

        # ---- Department breakdown ----
        department_map = {}
        for hazard in hazards_qs:
            assigned_users = hazard.get_assigned_users()
            if assigned_users:
                seen_dept_keys = set()
                for assigned_user in assigned_users:
                    assigned_department = getattr(assigned_user, 'department', None)
                    department_key = assigned_department.id if assigned_department else 'unassigned'
                    if department_key in seen_dept_keys:
                        continue
                    seen_dept_keys.add(department_key)

                    if department_key not in department_map:
                        department_map[department_key] = {
                            'assigned_department_id': assigned_department.id if assigned_department else '',
                            'name': assigned_department.name if assigned_department else 'Unassigned',
                            'total': 0, 'closed_count': 0, 'overdue_count': 0,
                            'critical_count': 0,
                            'status_counts': {key: 0 for key in dashboard_status_keys},
                        }
                    row = department_map[department_key]
                    row['total'] += 1
                    hs = hazard.effective_status
                    if hs not in row['status_counts']:
                        hs = 'REPORTED'
                    row['status_counts'][hs] += 1
                    if hs == 'CLOSED':
                        row['closed_count'] += 1
                    elif hs == 'OVERDUE':
                        row['overdue_count'] += 1
                    if hazard.severity == 'critical':
                        row['critical_count'] += 1
            else:
                department_key = 'unassigned'
                if department_key not in department_map:
                    department_map[department_key] = {
                        'assigned_department_id': '',
                        'name': 'Unassigned',
                        'total': 0, 'closed_count': 0, 'overdue_count': 0,
                        'critical_count': 0,
                        'status_counts': {key: 0 for key in dashboard_status_keys},
                    }
                row = department_map[department_key]
                row['total'] += 1
                hs = hazard.effective_status
                if hs not in row['status_counts']:
                    hs = 'REPORTED'
                row['status_counts'][hs] += 1
                if hs == 'CLOSED':
                    row['closed_count'] += 1
                elif hs == 'OVERDUE':
                    row['overdue_count'] += 1
                if hazard.severity == 'critical':
                    row['critical_count'] += 1

        department_distribution = sorted(
            department_map.values(),
            key=lambda item: (-item['total'], item['name'])
        )

        department_reported_data, department_action_assigned_data, department_closed_late_data = [], [], []
        for item in department_distribution:
            item['reported_count'] = item['status_counts'].get('REPORTED', 0)
            item['action_assigned_count'] = item['status_counts'].get('ACTION_ASSIGNED', 0)
            item['closed_count'] = item['status_counts'].get('CLOSED', 0)
            item['overdue_count'] = item['status_counts'].get('OVERDUE', 0)
            item['closed_late_count'] = item['status_counts'].get('CLOSED_LATE', 0)
            item['open_count'] = (
                item['total'] - item['closed_count'] - item['closed_late_count']
            )
            department_reported_data.append(item['reported_count'])
            department_action_assigned_data.append(item['action_assigned_count'])
            department_closed_late_data.append(item['closed_late_count'])

        department_ids = [item['assigned_department_id'] for item in department_distribution]
        department_labels = [item['name'] for item in department_distribution]
        department_total_data = [item['total'] for item in department_distribution]
        department_open_data = [item['open_count'] for item in department_distribution]
        department_closed_data = [item['closed_count'] for item in department_distribution]
        department_overdue_data = [item['overdue_count'] for item in department_distribution]
        top_department = department_distribution[0] if department_distribution else None

        context['department_ids'] = json.dumps(department_ids)
        context['department_labels'] = json.dumps(department_labels)
        context['department_reported_data'] = json.dumps(department_reported_data)
        context['department_action_assigned_data'] = json.dumps(department_action_assigned_data)
        context['department_closed_late_data'] = json.dumps(department_closed_late_data)
        context['department_total_data'] = json.dumps(department_total_data)
        context['department_open_data'] = json.dumps(department_open_data)
        context['department_closed_data'] = json.dumps(department_closed_data)
        context['department_overdue_data'] = json.dumps(department_overdue_data)
        context['department_chart_data'] = bool(department_distribution)
        context['department_breakdown'] = department_distribution[:6]
        context['department_summary'] = {
            'departments_covered': len(department_distribution),
            'top_department_name': top_department['name'] if top_department else 'N/A',
            'top_department_total': top_department['total'] if top_department else 0,
            'top_department_open': top_department['open_count'] if top_department else 0,
        }

        # ---- Plant summary ----
        plant_summary_map = {}
        hazard_status_qs = filtered_hazards.select_related('plant').prefetch_related('action_items')

        for hazard in hazard_status_qs:
            plant_obj = hazard.plant
            plant_key = plant_obj.id if plant_obj else 'unassigned'
            plant_name = plant_obj.name if plant_obj else 'Unassigned'

            if plant_key not in plant_summary_map:
                plant_summary_map[plant_key] = {
                    'plant_id': plant_obj.id if plant_obj else '',
                    'plant_name': plant_name,
                    'reported_count': 0, 'action_assigned_count': 0,
                    'closed_count': 0, 'overdue_count': 0, 'closed_late_count': 0,
                    'total': 0,
                }
            row = plant_summary_map[plant_key]
            row['total'] += 1

            es = hazard.effective_status
            if es not in {'REPORTED', 'ACTION_ASSIGNED', 'CLOSED', 'OVERDUE', 'CLOSED_LATE'}:
                es = 'REPORTED'
            if es == 'REPORTED':
                row['reported_count'] += 1
            elif es == 'ACTION_ASSIGNED':
                row['action_assigned_count'] += 1
            elif es == 'CLOSED':
                row['closed_count'] += 1
            elif es == 'OVERDUE':
                row['overdue_count'] += 1
            else:
                row['closed_late_count'] += 1

        plant_summary = sorted(
            plant_summary_map.values(),
            key=lambda item: (-item['total'], item['plant_name'])
        )
        top_plant = plant_summary[0] if plant_summary else None

        plant_status_rows = []
        for item in plant_summary:
            total_count = item['total'] or 0
            closed_total = (item['closed_count'] or 0) + (item['closed_late_count'] or 0)
            closed_percent = round((closed_total / total_count) * 100) if total_count else 0
            plant_status_rows.append({
                'plant_id': item['plant_id'],
                'plant_name': item['plant_name'],
                'reported_count': item['reported_count'],
                'action_assigned_count': item['action_assigned_count'],
                'closed_count': item['closed_count'],
                'overdue_count': item['overdue_count'],
                'closed_late_count': item['closed_late_count'],
                'total': total_count,
                'closed_percent': closed_percent,
            })

        context['plant_chart_labels'] = json.dumps([item['plant_name'] for item in plant_summary])
        context['plant_chart_ids'] = json.dumps([item['plant_id'] for item in plant_summary])
        context['plant_reported_data'] = json.dumps([item['reported_count'] for item in plant_summary])
        context['plant_action_assigned_data'] = json.dumps([item['action_assigned_count'] for item in plant_summary])
        context['plant_closed_data'] = json.dumps([item['closed_count'] for item in plant_summary])
        context['plant_overdue_data'] = json.dumps([item['overdue_count'] for item in plant_summary])
        context['plant_total_data'] = json.dumps([item['total'] for item in plant_summary])
        context['plant_closed_late_data'] = json.dumps([item['closed_late_count'] for item in plant_summary])
        context['plant_chart_data'] = bool(plant_summary)
        context['plant_status_rows'] = plant_status_rows
        context['plant_summary'] = {
            'plants_covered': len(plant_summary),
            'top_plant_name': top_plant['plant_name'] if top_plant else 'N/A',
            'top_plant_total': top_plant['total'] if top_plant else 0,
            'top_plant_overdue': top_plant['overdue_count'] if top_plant else 0,
        }

        # ---- Hazard type chart ----
        hazard_type_distribution = (
            filtered_hazards.values('hazard_type').annotate(count=Count('id'))
        )
        hazard_type_dict = {item['hazard_type']: item['count'] for item in hazard_type_distribution}
        hazard_type_labels, hazard_type_counts, hazard_type_values = [], [], []
        for value, label in Hazard.HAZARD_TYPE_CHOICES:
            hazard_type_labels.append(label)
            hazard_type_counts.append(hazard_type_dict.get(value, 0))
            hazard_type_values.append(value)
        context['hazard_type_labels'] = json.dumps(hazard_type_labels)
        context['hazard_type_counts'] = json.dumps(hazard_type_counts)
        context['hazard_type_values'] = json.dumps(hazard_type_values)

        # ---- Overdue by department ----
        overdue_department_map = {}
        for hazard in filtered_hazards.prefetch_related('action_items',
            'action_items__completed_by_users'):
            if hazard.effective_status != 'OVERDUE':
                continue
            for assigned_user in hazard.get_assigned_users() or []:
                dept = getattr(assigned_user, 'department', None)
                if dept:
                    overdue_department_map[dept.name] = overdue_department_map.get(dept.name, 0) + 1

        context['overdue_department_labels'] = json.dumps(list(overdue_department_map.keys()))
        context['overdue_department_counts'] = json.dumps(list(overdue_department_map.values()))

        return context


# ============================================================================
# AJAX VIEWS
# ============================================================================

class GetZonesForPlantAjaxView(LoginRequiredMixin, TemplateView):
    def get(self, request, *args, **kwargs):
        plant_id = request.GET.get('plant_id')
        if not plant_id:
            return JsonResponse([], safe=False)
        zones = Zone.objects.filter(plant_id=plant_id, is_active=True).values('id', 'name')
        return JsonResponse(list(zones), safe=False)


class GetLocationsForZoneAjaxView(LoginRequiredMixin, TemplateView):
    def get(self, request, *args, **kwargs):
        zone_id = request.GET.get('zone_id')
        if not zone_id:
            return JsonResponse([], safe=False)
        locations = Location.objects.filter(zone_id=zone_id, is_active=True).values('id', 'name')
        return JsonResponse(list(locations), safe=False)


class GetSubLocationsForLocationAjaxView(LoginRequiredMixin, TemplateView):
    def get(self, request, *args, **kwargs):
        location_id = request.GET.get('location_id')
        if not location_id:
            return JsonResponse([], safe=False)
        sublocations = SubLocation.objects.filter(
            location_id=location_id, is_active=True
        ).values('id', 'name')
        return JsonResponse(list(sublocations), safe=False)


from django.views.decorators.http import require_GET


@require_GET
def get_zones_by_plant(request, plant_id):
    try:
        user = request.user
        if not user.is_authenticated:
            return JsonResponse({'error': 'Authentication required'}, status=401)

        if not user.assigned_plants.filter(id=plant_id, is_active=True).exists():
            return JsonResponse({'error': 'Access denied'}, status=403)

        zones = Zone.objects.filter(
            plant_id=plant_id, is_active=True
        ).values('id', 'name', 'code').order_by('sequence')
        return JsonResponse(list(zones), safe=False)
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=500)


@require_GET
def get_locations_by_zone(request, zone_id):
    try:
        user = request.user
        if not user.is_authenticated:
            return JsonResponse({'error': 'Authentication required'}, status=401)

        if not user.assigned_plants.filter(zones__id=zone_id, is_active=True).exists():
            return JsonResponse({'error': 'Access denied'}, status=403)

        locations = Location.objects.filter(
            zone_id=zone_id, is_active=True
        ).values('id', 'name', 'code').order_by('name')
        return JsonResponse(list(locations), safe=False)
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=500)


@require_GET
def get_sublocations_by_location(request, location_id):
    try:
        user = request.user
        if not user.is_authenticated:
            return JsonResponse({'error': 'Authentication required'}, status=401)

        if not user.assigned_plants.filter(zones__locations__id=location_id, is_active=True).exists():
            return JsonResponse({'error': 'Access denied'}, status=403)

        sublocations = SubLocation.objects.filter(
            location_id=location_id, is_active=True
        ).values('id', 'name', 'code').order_by('name')
        return JsonResponse(list(sublocations), safe=False)
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=500)


# ============================================================================
# EXCEL EXPORT (multi-value filters)
# ============================================================================

class ExportHazardsView(LoginRequiredMixin, View):

    def get(self, request, *args, **kwargs):
        user = request.user

        if user.is_superuser or user.is_staff or getattr(user, 'is_admin_user', False):
            queryset = Hazard.objects.all()
        else:
            assigned_plants = user.assigned_plants.filter(is_active=True)
            if assigned_plants.exists():
                queryset = Hazard.objects.filter(plant__in=assigned_plants)
            elif getattr(user, 'plant', None):
                queryset = Hazard.objects.filter(plant=user.plant)
            else:
                queryset = Hazard.objects.filter(reported_by=user)

        # Multi-value filters
        plant_ids_filter = _get_request_int_ids(request, 'plants')
        zone_ids_filter = _get_request_int_ids(request, 'zones')
        location_ids_filter = _get_request_int_ids(request, 'locations')
        sublocation_ids_filter = _get_request_int_ids(request, 'sublocations')
        department_ids_filter = _get_request_int_ids(request, 'departments')
        month_ids_filter = _get_request_ids(request, 'months')
        severity_ids_filter = _get_request_ids(request, 'severities')
        category_ids_filter = _get_request_ids(request, 'categories')
        type_ids_filter = _get_request_ids(request, 'hazard_types')

        # Legacy single-value
        for lk, target in (
            ('plant', plant_ids_filter), ('zone', zone_ids_filter),
            ('location', location_ids_filter), ('sublocation', sublocation_ids_filter),
            ('department', department_ids_filter),
        ):
            lv = request.GET.get(lk)
            if lv and str(lv).isdigit() and int(lv) not in target:
                target.append(int(lv))
        for lk, target in (
            ('month', month_ids_filter), ('severity', severity_ids_filter),
            ('category', category_ids_filter), ('hazard_type', type_ids_filter),
        ):
            lv = request.GET.get(lk)
            if lv and lv not in target:
                target.append(lv)

        if plant_ids_filter and (user.is_superuser or (hasattr(user, 'role') and user.role.name == 'ADMIN')):
            queryset = queryset.filter(plant_id__in=plant_ids_filter)
        elif plant_ids_filter:
            allowed = [p.id for p in user.get_all_plants()]
            filtered_plant_ids = [p for p in plant_ids_filter if p in allowed]
            if filtered_plant_ids:
                queryset = queryset.filter(plant_id__in=filtered_plant_ids)

        if zone_ids_filter:
            queryset = queryset.filter(zone_id__in=zone_ids_filter)
        if location_ids_filter:
            queryset = queryset.filter(location_id__in=location_ids_filter)
        if sublocation_ids_filter:
            queryset = queryset.filter(sublocation_id__in=sublocation_ids_filter)
        if severity_ids_filter:
            queryset = queryset.filter(severity__in=severity_ids_filter)
        if category_ids_filter:
            queryset = queryset.filter(hazard_category__in=category_ids_filter)
        if type_ids_filter:
            queryset = queryset.filter(hazard_type__in=type_ids_filter)
        if department_ids_filter:
            dept_q = Q()
            for did in department_ids_filter:
                dept_q |= (
                    Q(assigned_to__department_id=did) |
                    Q(assigned_to__department__isnull=True, reported_by__department_id=did)
                )
            queryset = queryset.filter(dept_q)

        month_q = _month_q_from_ids(month_ids_filter)
        if month_q is not None:
            queryset = queryset.filter(month_q)

        # Multi-status + legacy single status
        status_list, _ = _resolve_selected_statuses(request.GET)
        selected_overdue = request.GET.get('overdue')
        selected_closed = request.GET.get('closed')

        queryset = filter_hazards_by_statuses(queryset, status_list)
        if selected_overdue == 'true':
            queryset = filter_hazards_by_statuses(queryset, ['OVERDUE'])
        if selected_closed == 'true':
            queryset = filter_hazards_by_statuses(queryset, ['CLOSED'])

        queryset = queryset.select_related(
            'plant', 'zone', 'location', 'sublocation',
            'reported_by', 'reported_by__department',
            'assigned_to', 'assigned_to__department',
        )

        # ---- Excel generation ----
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.title = 'Hazards Report'

        header_font = Font(name='Calibri', size=12, bold=True, color='FFFFFF')
        header_fill = PatternFill(start_color='4F81BD', end_color='4F81BD', fill_type='solid')
        header_align = Alignment(horizontal='center', vertical='center')
        wrap_alignment = Alignment(horizontal='left', vertical='center', wrap_text=True)

        headers = [
            'Report Number', 'Title', 'Type', 'Category', 'Severity', 'Status',
            'Incident Datetime', 'Reported By', 'Reported By Department',
            'Assigned To', 'Assigned To Department', 'Reported Date',
            'Plant', 'Zone', 'Location', 'Sub-Location', 'Description', 'Action Deadline',
        ]
        sheet.append(headers)

        for cell in sheet[1]:
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = header_align

        for hazard in queryset:
            reporter = hazard.reported_by
            reporter_name = reporter.get_full_name().strip() if reporter else ''
            if reporter and not reporter_name:
                reporter_name = reporter.username or reporter.email or 'N/A'

            reporter_department = (
                reporter.department.name if reporter and reporter.department else 'N/A'
            )

            assigned_departments = set()
            for action_item in hazard.action_items.all():
                for u in action_item.get_responsible_users():
                    if u.department:
                        assigned_departments.add(u.department.name)
            assigned_department_display = (
                ", ".join(sorted(assigned_departments)) if assigned_departments else "Not Assigned"
            )

            assigned_users = []
            for action_item in hazard.action_items.all():
                for u in action_item.get_responsible_users():
                    name = u.get_full_name().strip() or u.username
                    if name not in assigned_users:
                        assigned_users.append(name)
            assigned_to_display = ", ".join(assigned_users) if assigned_users else "Not Assigned"

            row_data = [
                hazard.report_number or '',
                hazard.hazard_title or '',
                hazard.get_hazard_type_display() if hazard.hazard_type else '',
                hazard.get_hazard_category_display() if hazard.hazard_category else '',
                hazard.get_severity_display() if hazard.severity else '',
                hazard.effective_status_display if hazard.status else '',
                hazard.incident_datetime.strftime('%Y-%m-%d %H:%M') if hazard.incident_datetime else '',
                reporter_name or 'N/A',
                reporter_department,
                assigned_to_display,
                assigned_department_display,
                hazard.created_at.strftime('%Y-%m-%d') if hazard.created_at else '',
                hazard.plant.name if hazard.plant else 'N/A',
                hazard.zone.name if hazard.zone else 'N/A',
                hazard.location.name if hazard.location else 'N/A',
                hazard.sublocation.name if hazard.sublocation else 'N/A',
                hazard.hazard_description or '',
                hazard.action_deadline.strftime('%Y-%m-%d') if hazard.action_deadline else '',
            ]
            sheet.append(row_data)

        desc_col_letter = get_column_letter(headers.index('Description') + 1)
        title_col_letter = get_column_letter(headers.index('Title') + 1)

        for col_idx, column_cells in enumerate(sheet.columns, 1):
            column_letter = get_column_letter(col_idx)
            if column_letter in [desc_col_letter, title_col_letter]:
                sheet.column_dimensions[column_letter].width = 50
                for cell in column_cells:
                    cell.alignment = wrap_alignment
            else:
                max_length = 0
                for cell in column_cells:
                    try:
                        if len(str(cell.value)) > max_length:
                            max_length = len(str(cell.value))
                    except Exception:
                        pass
                sheet.column_dimensions[column_letter].width = max_length + 2

        response = HttpResponse(
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        filename = f"Hazards_Report_{timezone.now().strftime('%Y-%m-%d')}.xlsx"
        response['Content-Disposition'] = f'attachment; filename="{filename}"'

        workbook.save(response)
        return response


# ============================================================================
# PDF / APPROVAL
# ============================================================================

class HazardPDFView(LoginRequiredMixin, View):

    def get(self, request, *args, **kwargs):
        hazard_pk = self.kwargs.get('pk')
        hazard = get_object_or_404(
            Hazard.objects.select_related(
                'plant', 'zone', 'location', 'sublocation',
                'reported_by', 'behalf_person_dept'
            ),
            pk=hazard_pk
        )
        if not (
            request.user.is_superuser or request.user == hazard.reported_by or
            request.user.has_permission('EXPORT_HAZARD_PDF')
        ):
            messages.error(request, "You don't have permission to view this report")
            return redirect('hazards:hazard_list')

        return generate_hazard_pdf(hazard)


class HazardApprovalView(LoginRequiredMixin, DetailView):
    model = Hazard
    template_name = 'hazards/hazard_approval.html'
    context_object_name = 'hazard'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['action_items'] = self.object.action_items.all()
        return context

    def post(self, request, *args, **kwargs):
        hazard = self.get_object()

        if 'approve_action' in request.POST:
            hazard.approval_status = 'APPROVED'
            hazard.approved_by = request.user
            hazard.approved_date = timezone.now()
            hazard.approved_remarks = ""

            if hazard.action_items.exists():
                hazard.status = 'ACTION_ASSIGNED'
            else:
                hazard.status = 'APPROVED'

            hazard.save()
            hazard.update_status_from_action_items()

            messages.success(request, f"Hazard {hazard.report_number} has been approved and is now active.")

        elif 'reject_action' in request.POST:
            rejection_remarks = request.POST.get('rejection_remarks', '').strip()
            if not rejection_remarks:
                messages.error(request, "Rejection remarks are required to reject the report.")
                return redirect('hazards:hazard_approve', pk=hazard.pk)

            hazard.status = 'REJECTED'
            hazard.approval_status = 'REJECTED'
            hazard.approved_remarks = rejection_remarks
            hazard.approved_by = None
            hazard.approved_date = None
            hazard.save()
            messages.warning(request, f"Hazard {hazard.report_number} has been rejected.")

        return redirect('hazards:hazard_detail', pk=hazard.pk)


# ============================================================================
# MY ACTION ITEMS
# ============================================================================

class MyActionItemsView(LoginRequiredMixin, ListView):
    model = HazardActionItem
    template_name = 'hazards/my_action_items.html'
    context_object_name = 'action_items'
    paginate_by = 20

    def get_available_plants(self):
        user_email = self.request.user.email
        if not user_email:
            return Plant.objects.none()
        assigned_plant_ids = HazardActionItem.objects.filter(
            responsible_emails__icontains=user_email,
            hazard__plant__isnull=False
        ).values_list('hazard__plant_id', flat=True).distinct()
        return Plant.objects.filter(
            is_active=True, pk__in=assigned_plant_ids
        ).distinct().order_by('name')

    def get_selected_plant_ids(self, available_plants=None):
        if available_plants is None:
            available_plants = self.get_available_plants()
        allowed_ids = set(available_plants.values_list('pk', flat=True))
        selected_ids = []
        for raw_id in self.request.GET.getlist('plants'):
            try:
                plant_id = int(raw_id)
            except (TypeError, ValueError):
                continue
            if plant_id in allowed_ids and plant_id not in selected_ids:
                selected_ids.append(plant_id)
        return selected_ids

    def get_queryset(self):
        user = self.request.user

        queryset = HazardActionItem.objects.filter(
            responsible_emails__icontains=user.email
        ).select_related(
            'hazard', 'hazard__plant', 'hazard__location', 'created_by'
        ).prefetch_related(
            'completed_by_users'
        ).order_by('-created_at')

        selected_plant_ids = self.get_selected_plant_ids()
        if selected_plant_ids:
            queryset = queryset.filter(hazard__plant_id__in=selected_plant_ids)

        status_filter = self.request.GET.get('status', '')
        severity_filter = self.request.GET.get('severity', '')
        if status_filter:
            queryset = queryset.filter(status=status_filter)
        if severity_filter:
            queryset = queryset.filter(hazard__severity=severity_filter)

        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        context['filter_plants'] = self.get_available_plants()
        context['selected_plant_ids'] = self.get_selected_plant_ids(
            context['filter_plants']
        )

        all_my_items = self.get_queryset()
        my_completed_items = all_my_items.filter(
            completed_by_users__isnull=False
        ).distinct()
        my_pending_items = all_my_items.filter(completed_by_users__isnull=True)

        context['total_assigned'] = all_my_items.count()
        context['completed_count'] = my_completed_items.count()
        context['pending_count'] = my_pending_items.count()
        context['in_progress_count'] = my_pending_items.filter(status='IN_PROGRESS').count()
        context['overdue_count'] = my_pending_items.filter(
            target_date__lt=timezone.now().date()
        ).count()

        for item in context['action_items']:
            item.user_has_completed = item.completed_by_users.exists()

        context['selected_status'] = self.request.GET.get('status', '')
        context['selected_severity'] = self.request.GET.get('severity', '')
        context['status_choices'] = HazardActionItem.STATUS_CHOICES
        context['severity_choices'] = Hazard.SEVERITY_CHOICES

        query_params = self.request.GET.copy()
        query_params.pop('page', None)
        context['query_params'] = query_params

        return context


# ============================================================================
# ACTION ITEM COMPLETE
# ============================================================================

class ActionItemCompleteView(LoginRequiredMixin, UpdateView):
    model = HazardActionItem
    template_name = 'hazards/action_item_complete.html'
    fields = []

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect(f"{reverse('accounts:login')}?next={request.path}")
        self.object = self.get_object()

        user_email = request.user.email
        if user_email not in self.object.responsible_emails:
            messages.error(request, 'You are not assigned to this action item.')
            return redirect('hazards:my_action_items')

        if self.object.status == 'COMPLETED':
            messages.info(request, 'This action item is already completed.')
            return redirect('hazards:my_action_items')
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['action_item'] = self.object
        context['hazard'] = self.object.hazard
        return context

    def post(self, request, *args, **kwargs):
        action_item = self.get_object()

        try:
            completion_remarks = request.POST.get('completion_remarks', '').strip()

            if not completion_remarks:
                messages.error(request, 'Completion remarks are required.')
                return redirect('hazards:action_item_complete', pk=action_item.pk)

            action_item.completed_by_users.add(request.user)
            action_item.completion_remarks = completion_remarks
            if 'completion_attachment' in request.FILES:
                action_item.attachment = request.FILES['completion_attachment']
            action_item.save()

            action_item.hazard.update_status_from_action_items()

            try:
                assigned_by = action_item.created_by

                if assigned_by and assigned_by.email:
                    NotificationService.notify(
                        content_object=action_item,
                        notification_type='HAZARD_ACTION_COMPLETED',
                        module='HAZARD_ACTION',
                        extra_recipients=[assigned_by],
                    )

            except Exception:
                logger.exception(
                    "Action completion notification failed for Action Item %s",
                    action_item.pk
                )

            messages.success(
                request,
                mark_safe(
                    f'✅ <strong>Action item marked as completed!</strong><br>'
                    f'Hazard: {action_item.hazard.report_number}'
                )
            )

            return redirect('hazards:my_action_items')

        except Exception as e:
            print(f"Error completing action item: {e}")
            messages.error(request, f'Error: {str(e)}')
            return redirect('hazards:action_item_complete', pk=action_item.pk)
