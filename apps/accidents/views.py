from multiprocessing import context
from urllib.parse import urlencode
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.views.generic import FormView, ListView, CreateView, UpdateView, DetailView, TemplateView, DeleteView
from django.urls import reverse, reverse_lazy
from django.shortcuts import get_object_or_404, redirect
from django.db.models import Q, Count, Sum
from django.http import JsonResponse
from apps.organizations.models import *
from .models import *
from .forms import *
from .utils import generate_incident_pdf
from django.http import HttpResponse
from django.db.models.functions import TruncMonth
from django.contrib import messages
from django.utils import timezone
from apps.accidents.models import IncidentType
from apps.notifications import *
import datetime
import json
import openpyxl
from django.shortcuts import render
from openpyxl.styles import Font, Alignment, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.formatting.rule import CellIsRule
from django.conf import settings
from django.conf.urls.static import static
from apps.common.image_utils import compress_image, compress_video
from .forms import IncidentAttachmentForm
from .models import IncidentActionItem
from django.db.models import Exists, OuterRef
from django.views import View


# ============================================================================
# HELPERS
# ============================================================================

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
            mq |= Q(incident_date__year=y, incident_date__month=m)
            has_any = True
        except (ValueError, TypeError):
            continue
    return mq if has_any else None

def _get_request_values(request, plural, singular=None):
    """De-duplicated values from ?plural=a&plural=b (+ legacy ?singular=a)."""
    values = [v for v in request.GET.getlist(plural) if v]
    if singular:
        legacy = request.GET.get(singular, '')
        if legacy and legacy not in values:
            values.append(legacy)
    return list(dict.fromkeys(values))
# ============================================================================
# INCIDENT TYPE
# ============================================================================

class IncidentTypeListView(LoginRequiredMixin, ListView):
    model = IncidentType
    template_name = 'accidents/incident_type_list.html'
    context_object_name = 'incident_types'
    paginate_by = 20

    def get_queryset(self):
        queryset = IncidentType.objects.annotate(
            incident_count=Count('incidents')
        ).order_by('name')
        search_query = self.request.GET.get('search', '')
        if search_query:
            queryset = queryset.filter(
                Q(name__icontains=search_query) |
                Q(code__icontains=search_query) |
                Q(description__icontains=search_query)
            )
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        total_injuries = self.object_list.aggregate(total=Sum('incident_count'))['total'] or 0
        context['total_injuries'] = total_injuries
        context['search_query'] = self.request.GET.get('search', '')
        return context


class IncidentTypeCreateView(LoginRequiredMixin, CreateView):
    model = IncidentType
    form_class = IncidentTypeForm
    template_name = 'accidents/incident_type_form.html'
    success_url = reverse_lazy('accidents:incident_type_list')

    def form_valid(self, form):
        incident_type = form.save(commit=False)
        incident_type.created_by = self.request.user
        incident_type.save()
        messages.success(
            self.request,
            f'Incident Type "{incident_type.name}" created successfully!'
        )
        return super().form_valid(form)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['action'] = 'Create'
        return context


class IncidentTypeUpdateView(LoginRequiredMixin, UpdateView):
    model = IncidentType
    form_class = IncidentTypeForm
    template_name = 'accidents/incident_type_form.html'
    success_url = reverse_lazy('accidents:incident_type_list')

    def form_valid(self, form):
        messages.success(
            self.request,
            f'Incident Type "{self.object.name}" updated successfully!'
        )
        return super().form_valid(form)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['action'] = 'Update'
        context['incident_type'] = self.object
        return context


class IncidentTypeDeleteView(LoginRequiredMixin, DeleteView):
    model = IncidentType
    template_name = 'accidents/incident_type_confirm_delete.html'
    success_url = reverse_lazy('accidents:incident_type_list')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['incident_count'] = self.object.incidents.count()
        context['incident_type'] = self.object
        return context

    def delete(self, request, *args, **kwargs):
        self.object = self.get_object()
        incident_count = self.object.incidents.count()

        if incident_count > 0:
            messages.error(
                request,
                f'Cannot delete "{self.object.name}". It is being used by {incident_count} incident(s).'
            )
            return redirect('accidents:incident_type_list')

        incident_type_name = self.object.name
        success_url = self.get_success_url()
        self.object.delete()

        messages.success(
            request,
            f'Incident Type "{incident_type_name}" deleted successfully!'
        )
        return redirect(success_url)


# ============================================================================
# DASHBOARDS
# ============================================================================

class IncidentDashboardView(LoginRequiredMixin, TemplateView):
    template_name = 'accidents/dashboard.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        today = timezone.now().date()
        user = self.request.user

        def ids(name):
            return [v for v in self.request.GET.getlist(name) if v not in ('', None)]

        selected_plant_ids = [int(x) for x in ids('plants') if x.isdigit()]
        selected_zone_ids = [int(x) for x in ids('zones') if x.isdigit()]
        selected_location_ids = [int(x) for x in ids('locations') if x.isdigit()]
        selected_sublocation_ids = [int(x) for x in ids('sublocations') if x.isdigit()]
        selected_month_ids = ids('months')

        can_view_plant_data = bool(
            user.is_superuser
            or getattr(user, 'is_admin_user', False)
            or user.has_permission('ACCESS_PLANT_INJURY_DATA')
        )
        context['can_view_plant_data'] = can_view_plant_data

        if can_view_plant_data:
            if user.is_superuser or user.is_staff or getattr(user, 'is_admin_user', False):
                accessible_plants = Plant.objects.filter(is_active=True).order_by('name')
            else:
                assigned = user.assigned_plants.filter(is_active=True)
                if assigned.exists():
                    accessible_plants = assigned.order_by('name')
                elif getattr(user, 'plant', None):
                    accessible_plants = Plant.objects.filter(id=user.plant.id, is_active=True)
                else:
                    accessible_plants = Plant.objects.none()
            incidents = Incident.objects.filter(plant__in=accessible_plants)
        else:
            accessible_plants = Plant.objects.none()
            incidents = Incident.objects.filter(reported_by=user)

        if can_view_plant_data:
            if selected_plant_ids:
                incidents = incidents.filter(plant_id__in=selected_plant_ids)
            if selected_zone_ids:
                incidents = incidents.filter(zone_id__in=selected_zone_ids)
            if selected_location_ids:
                incidents = incidents.filter(location_id__in=selected_location_ids)
            if selected_sublocation_ids:
                incidents = incidents.filter(sublocation_id__in=selected_sublocation_ids)

        month_q = _month_q_from_ids(selected_month_ids)
        if month_q is not None:
            incidents = incidents.filter(month_q)

        context['plants'] = accessible_plants

        if can_view_plant_data:
            context['all_zones'] = (
                Zone.objects.filter(plant__in=accessible_plants, is_active=True)
                .order_by('name').values('id', 'name', 'plant_id')
            )
            context['all_locations'] = (
                Location.objects.filter(zone__plant__in=accessible_plants, is_active=True)
                .order_by('name').values('id', 'name', 'zone_id')
            )
            context['all_sublocations'] = (
                SubLocation.objects.filter(location__zone__plant__in=accessible_plants, is_active=True)
                .order_by('name').values('id', 'name', 'location_id')
            )
        else:
            context['all_zones'] = Zone.objects.none().values('id', 'name', 'plant_id')
            context['all_locations'] = Location.objects.none().values('id', 'name', 'zone_id')
            context['all_sublocations'] = SubLocation.objects.none().values('id', 'name', 'location_id')

        month_options = []
        for i in range(12):
            cm, cy = today.month - i, today.year
            if cm <= 0:
                cm += 12
                cy -= 1
            d = datetime.date(cy, cm, 1)
            month_options.append({'value': d.strftime('%Y-%m'), 'label': d.strftime('%B %Y')})
        context['month_options'] = month_options

        context['selected_plant_ids'] = selected_plant_ids if can_view_plant_data else []
        context['selected_zone_ids'] = selected_zone_ids if can_view_plant_data else []
        context['selected_location_ids'] = selected_location_ids if can_view_plant_data else []
        context['selected_sublocation_ids'] = selected_sublocation_ids if can_view_plant_data else []
        context['selected_month_ids'] = selected_month_ids
        context['current_month_value'] = today.strftime('%Y-%m')

        context['has_active_filters'] = bool(
            (selected_plant_ids if can_view_plant_data else [])
            or (selected_zone_ids if can_view_plant_data else [])
            or (selected_location_ids if can_view_plant_data else [])
            or (selected_sublocation_ids if can_view_plant_data else [])
            or selected_month_ids
        )

        context['total_incidents'] = incidents.count()
        context['closed_incidents'] = incidents.filter(status='CLOSED').count()
        context['open_incidents_count'] = incidents.exclude(status='CLOSED').count()
        context['rejected_incidents_count'] = incidents.filter(status__iexact='REJECTED').count()

        if selected_month_ids:
            context['this_month_incidents'] = incidents.count()
            context['current_month_name'] = 'Selected'
            context['current_year'] = today.year
        else:
            context['this_month_incidents'] = incidents.filter(
                incident_date__month=today.month, incident_date__year=today.year
            ).count()
            context['current_month_name'] = today.strftime('%B')
            context['current_year'] = today.year

        context['investigation_pending'] = incidents.filter(
            investigation_required=True, investigation_completed_date__isnull=True
        ).count()

        type_distribution = incidents.values(
            'incident_type__name', 'incident_type__code'
        ).annotate(count=Count('id')).order_by('-count')
        context['type_chart_labels'] = json.dumps(
            [i['incident_type__name'] for i in type_distribution if i['incident_type__name']])
        context['type_chart_data'] = json.dumps(
            [i['count'] for i in type_distribution if i['incident_type__name']])

        context['recent_incidents'] = incidents.select_related(
            'plant', 'location', 'reported_by'
        ).order_by('-reported_date')[:10]
        context['overdue_investigations'] = incidents.filter(
            investigation_required=True, investigation_completed_date__isnull=True,
            investigation_deadline__lt=today
        )

        six_months_ago = today - datetime.timedelta(days=180)
        monthly_incidents = (
            incidents.filter(incident_date__gte=six_months_ago)
            .annotate(month=TruncMonth('incident_date'))
            .values('month').annotate(count=Count('id')).order_by('month')
        )
        context['monthly_labels'] = json.dumps(
            [i['month'].strftime('%b %Y') for i in monthly_incidents])
        context['monthly_data'] = json.dumps(
            [i['count'] for i in monthly_incidents])

        incident_types = IncidentType.objects.order_by('id')
        type_counts = incidents.values('incident_type__id').annotate(count=Count('id'))
        count_map = {i['incident_type__id']: i['count'] for i in type_counts}
        context['severity_labels'] = json.dumps([it.code for it in incident_types])
        context['severity_data'] = json.dumps([count_map.get(it.id, 0) for it in incident_types])

        status_dist = incidents.values('status').annotate(count=Count('id')).order_by('-count')
        status_dict = dict(Incident.STATUS_CHOICES)
        context['status_labels'] = json.dumps(
            [status_dict.get(i['status'], i['status']) for i in status_dist])
        context['status_data'] = json.dumps([
            {'count': i['count'],
             'url': reverse('accidents:incident_list') + '?' + urlencode({'status': i['status']})}
            for i in status_dist
        ])

        last_month_start = (today.replace(day=1) - datetime.timedelta(days=1)).replace(day=1)
        last_month_count = incidents.filter(
            incident_date__year=last_month_start.year,
            incident_date__month=last_month_start.month
        ).count()
        current_month_count = context.get('this_month_incidents', 0)
        change = round(
            ((current_month_count - last_month_count) / last_month_count) * 100, 1
        ) if last_month_count else 0
        context['total_incidents_change'] = change
        context['total_incidents_change_abs'] = abs(change)

        return context


class IncidentAccidentDashboardView(LoginRequiredMixin, TemplateView):
    """Incident Management Dashboard with Analytics and Filters (multi-value)"""
    template_name = 'accidents/accidents_dashboard.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        today = timezone.now().date()
        user = self.request.user

        def ids(name):
            return [v for v in self.request.GET.getlist(name) if v not in ('', None)]

        selected_plant_ids = [int(x) for x in ids('plants') if x.isdigit()]
        selected_zone_ids = [int(x) for x in ids('zones') if x.isdigit()]
        selected_location_ids = [int(x) for x in ids('locations') if x.isdigit()]
        selected_sublocation_ids = [int(x) for x in ids('sublocations') if x.isdigit()]
        selected_month_ids = ids('months')

        # Legacy single-value params
        legacy_plant = self.request.GET.get('plant', '')
        legacy_zone = self.request.GET.get('zone', '')
        legacy_location = self.request.GET.get('location', '')
        legacy_sublocation = self.request.GET.get('sublocation', '')
        legacy_month = self.request.GET.get('month', '')

        if legacy_plant.isdigit() and int(legacy_plant) not in selected_plant_ids:
            selected_plant_ids.append(int(legacy_plant))
        if legacy_zone.isdigit() and int(legacy_zone) not in selected_zone_ids:
            selected_zone_ids.append(int(legacy_zone))
        if legacy_location.isdigit() and int(legacy_location) not in selected_location_ids:
            selected_location_ids.append(int(legacy_location))
        if legacy_sublocation.isdigit() and int(legacy_sublocation) not in selected_sublocation_ids:
            selected_sublocation_ids.append(int(legacy_sublocation))
        if legacy_month and legacy_month not in selected_month_ids:
            selected_month_ids.append(legacy_month)

        can_view_plant_data = bool(
            user.is_superuser
            or getattr(user, 'is_admin_user', False)
            or user.has_permission('ACCESS_PLANT_INJURY_DATA')
        )
        context['can_view_plant_data'] = can_view_plant_data

        if can_view_plant_data:
            if user.is_superuser or user.is_staff or getattr(user, 'is_admin_user', False):
                accessible_plants = Plant.objects.filter(is_active=True).order_by('name')
            else:
                assigned = user.assigned_plants.filter(is_active=True)
                if assigned.exists():
                    accessible_plants = assigned.order_by('name')
                elif getattr(user, 'plant', None):
                    accessible_plants = Plant.objects.filter(id=user.plant.id, is_active=True)
                else:
                    accessible_plants = Plant.objects.none()
            incidents = Incident.objects.filter(plant__in=accessible_plants)
        else:
            accessible_plants = Plant.objects.none()
            incidents = Incident.objects.filter(reported_by=user)

        if can_view_plant_data:
            if selected_plant_ids:
                incidents = incidents.filter(plant_id__in=selected_plant_ids)
            if selected_zone_ids:
                incidents = incidents.filter(zone_id__in=selected_zone_ids)
            if selected_location_ids:
                incidents = incidents.filter(location_id__in=selected_location_ids)
            if selected_sublocation_ids:
                incidents = incidents.filter(sublocation_id__in=selected_sublocation_ids)

        month_q = _month_q_from_ids(selected_month_ids)
        if month_q is not None:
            incidents = incidents.filter(month_q)

        context['plants'] = accessible_plants

        if can_view_plant_data:
            context['all_zones'] = (
                Zone.objects.filter(plant__in=accessible_plants, is_active=True)
                .order_by('name').values('id', 'name', 'plant_id')
            )
            context['all_locations'] = (
                Location.objects.filter(zone__plant__in=accessible_plants, is_active=True)
                .order_by('name').values('id', 'name', 'zone_id')
            )
            context['all_sublocations'] = (
                SubLocation.objects.filter(location__zone__plant__in=accessible_plants, is_active=True)
                .order_by('name').values('id', 'name', 'location_id')
            )
        else:
            context['all_zones'] = Zone.objects.none().values('id', 'name', 'plant_id')
            context['all_locations'] = Location.objects.none().values('id', 'name', 'zone_id')
            context['all_sublocations'] = SubLocation.objects.none().values('id', 'name', 'location_id')

        month_options = []
        for i in range(12):
            cm, cy = today.month - i, today.year
            if cm <= 0:
                cm += 12
                cy -= 1
            d = datetime.date(cy, cm, 1)
            month_options.append({'value': d.strftime('%Y-%m'), 'label': d.strftime('%B %Y')})
        context['month_options'] = month_options

        context['selected_plant_ids'] = selected_plant_ids if can_view_plant_data else []
        context['selected_zone_ids'] = selected_zone_ids if can_view_plant_data else []
        context['selected_location_ids'] = selected_location_ids if can_view_plant_data else []
        context['selected_sublocation_ids'] = selected_sublocation_ids if can_view_plant_data else []
        context['selected_month_ids'] = selected_month_ids
        context['current_month_value'] = today.strftime('%Y-%m')

        context['has_active_filters'] = bool(
            (selected_plant_ids if can_view_plant_data else [])
            or (selected_zone_ids if can_view_plant_data else [])
            or (selected_location_ids if can_view_plant_data else [])
            or (selected_sublocation_ids if can_view_plant_data else [])
            or selected_month_ids
        )

        context['total_incidents'] = incidents.count()
        context['closed_incidents'] = incidents.filter(status='CLOSED').count()
        context['open_incidents_count'] = incidents.exclude(status='CLOSED').count()
        context['rejected_incidents_count'] = incidents.filter(status__iexact='REJECTED').count()

        if selected_month_ids:
            context['this_month_incidents'] = incidents.count()
            context['current_month_name'] = 'Selected'
            context['current_year'] = today.year
        else:
            context['this_month_incidents'] = incidents.filter(
                incident_date__month=today.month, incident_date__year=today.year
            ).count()
            context['current_month_name'] = today.strftime('%B')
            context['current_year'] = today.year

        context['investigation_pending'] = incidents.filter(
            investigation_required=True, investigation_completed_date__isnull=True
        ).count()

        type_distribution = incidents.values(
            'incident_type__name', 'incident_type__code'
        ).annotate(count=Count('id')).order_by('-count')
        context['type_chart_labels'] = json.dumps(
            [i['incident_type__name'] for i in type_distribution if i['incident_type__name']])
        context['type_chart_data'] = json.dumps(
            [i['count'] for i in type_distribution if i['incident_type__name']])

        context['recent_incidents'] = incidents.select_related(
            'plant', 'location', 'reported_by'
        ).order_by('-reported_date')[:10]
        context['overdue_investigations'] = incidents.filter(
            investigation_required=True, investigation_completed_date__isnull=True,
            investigation_deadline__lt=today
        )

        six_months_ago = today - datetime.timedelta(days=180)
        monthly_incidents = (
            incidents.filter(incident_date__gte=six_months_ago)
            .annotate(month=TruncMonth('incident_date'))
            .values('month').annotate(count=Count('id')).order_by('month')
        )
        context['monthly_labels'] = json.dumps(
            [i['month'].strftime('%b %Y') for i in monthly_incidents])
        context['monthly_data'] = json.dumps(
            [i['count'] for i in monthly_incidents])

        incident_types = IncidentType.objects.order_by('id')
        type_counts = incidents.values('incident_type__id').annotate(count=Count('id'))
        count_map = {i['incident_type__id']: i['count'] for i in type_counts}
        context['severity_labels'] = json.dumps([it.code for it in incident_types])
        context['severity_data'] = json.dumps([count_map.get(it.id, 0) for it in incident_types])

        status_dist = incidents.values('status').annotate(count=Count('id')).order_by('-count')
        status_dict = dict(Incident.STATUS_CHOICES)
        context['status_labels'] = json.dumps(
            [status_dict.get(i['status'], i['status']) for i in status_dist])
        context['status_data'] = json.dumps([
            {'count': i['count'],
             'url': reverse('accidents:incident_list') + '?' + urlencode({'status': i['status']})}
            for i in status_dist
        ])

        last_month_start = (today.replace(day=1) - datetime.timedelta(days=1)).replace(day=1)
        last_month_count = incidents.filter(
            incident_date__year=last_month_start.year,
            incident_date__month=last_month_start.month
        ).count()
        current_month_count = context.get('this_month_incidents', 0)
        change = round(
            ((current_month_count - last_month_count) / last_month_count) * 100, 1
        ) if last_month_count else 0
        context['total_incidents_change'] = change
        context['total_incidents_change_abs'] = abs(change)

        return context


# ============================================================================
# INCIDENT LIST
# ============================================================================

class IncidentListView(LoginRequiredMixin, ListView):
    model = Incident
    template_name = 'accidents/incident_list.html'
    context_object_name = 'incidents'
    paginate_by = 20

    def get_queryset(self):
        user = self.request.user

        can_view_plant_data = bool(
            user.is_superuser
            or getattr(user, 'is_admin_user', False)
            or user.has_permission('ACCESS_PLANT_INJURY_DATA')
        )

        qs = Incident.objects.select_related(
            'plant', 'location', 'reported_by', 'incident_type'
        ).order_by('-incident_date', '-incident_time')

        # Summary links carry reporter filters separately from the list page's
        # own controls, matching the summary's count semantics exactly.
        summary_depts = [v for v in self.request.GET.getlist('summary_dept') if v.isdigit()]
        summary_roles = self.request.GET.getlist('summary_role')
        summary_users = [v for v in self.request.GET.getlist('summary_user') if v.isdigit()]
        summary_reporters = [v for v in self.request.GET.getlist('summary_reporter') if v.isdigit()]
        if summary_depts:
            qs = qs.filter(reported_by__department_id__in=summary_depts)
        if summary_roles:
            qs = qs.filter(reported_by__role__name__in=summary_roles)
        if summary_users:
            qs = qs.filter(reported_by_id__in=summary_users)
        if summary_reporters:
            qs = qs.filter(reported_by_id__in=summary_reporters)

        # ---- Access control ----
        if user.is_superuser or getattr(user, 'is_admin_user', False) or (
            getattr(user, 'role', None) and user.role.name == 'ADMIN'
        ):
            pass  # all incidents
        elif can_view_plant_data:
            plant_ids = [p.id for p in user.get_all_plants()]
            qs = qs.filter(plant_id__in=plant_ids) if plant_ids else qs.none()
        else:
            # No plant-injury permission → only what this user reported
            qs = qs.filter(reported_by=user)

        # ---- Search ----
        search = self.request.GET.get('search')
        if search:
            qs = qs.filter(
                Q(report_number__icontains=search) |
                Q(affected_person_name__icontains=search)
            )

        # ---- Multi-value filters (type / status) ----
        incident_type_ids = [
            int(v) for v in _get_request_values(self.request, 'incident_types', 'incident_type')
            if v.isdigit()
        ]
        if incident_type_ids:
            qs = qs.filter(incident_type_id__in=incident_type_ids)

        statuses = _get_request_values(self.request, 'statuses', 'status')
        if statuses:
            qs = qs.filter(status__in=statuses)

        # ---- Multi-value filters (ONLY when the user can view plant data) ----
        if can_view_plant_data:
            plant_ids_filter = [
                int(p) for p in self.request.GET.getlist('plants') if p.isdigit()
            ]
            legacy_plant = self.request.GET.get('plant')
            if legacy_plant and legacy_plant.isdigit() and int(legacy_plant) not in plant_ids_filter:
                plant_ids_filter.append(int(legacy_plant))
            if plant_ids_filter:
                qs = qs.filter(plant_id__in=plant_ids_filter)

            zone_ids_filter = [
                int(z) for z in self.request.GET.getlist('zones') if z.isdigit()
            ]
            legacy_zone = self.request.GET.get('zone')
            if legacy_zone and legacy_zone.isdigit() and int(legacy_zone) not in zone_ids_filter:
                zone_ids_filter.append(int(legacy_zone))
            if zone_ids_filter:
                qs = qs.filter(zone_id__in=zone_ids_filter)

            location_ids_filter = [
                int(l) for l in self.request.GET.getlist('locations') if l.isdigit()
            ]
            legacy_location = self.request.GET.get('location')
            if legacy_location and legacy_location.isdigit() and int(legacy_location) not in location_ids_filter:
                location_ids_filter.append(int(legacy_location))
            if location_ids_filter:
                qs = qs.filter(location_id__in=location_ids_filter)

            sublocation_ids_filter = [
                int(s) for s in self.request.GET.getlist('sublocations') if s.isdigit()
            ]
            legacy_sublocation = self.request.GET.get('sublocation')
            if legacy_sublocation and legacy_sublocation.isdigit() and int(legacy_sublocation) not in sublocation_ids_filter:
                sublocation_ids_filter.append(int(legacy_sublocation))
            if sublocation_ids_filter:
                qs = qs.filter(sublocation_id__in=sublocation_ids_filter)

            month_ids_filter = [
                m for m in self.request.GET.getlist('months') if m not in ('', None)
            ]
            legacy_month = self.request.GET.get('month')
            if legacy_month and legacy_month not in month_ids_filter:
                month_ids_filter.append(legacy_month)
            month_q = _month_q_from_ids(month_ids_filter)
            if month_q is not None:
                qs = qs.filter(month_q)

        # ---- Date range (applies to everyone) ----
        date_from = self.request.GET.get('date_from')
        if date_from:
            qs = qs.filter(incident_date__gte=date_from)
        date_to = self.request.GET.get('date_to')
        if date_to:
            qs = qs.filter(incident_date__lte=date_to)

        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        request = self.request

        can_view_plant_data = bool(
            user.is_superuser
            or getattr(user, 'is_admin_user', False)
            or user.has_permission('ACCESS_PLANT_INJURY_DATA')
        )
        context['can_view_plant_data'] = can_view_plant_data

        def selected_ints(plural, singular):
            return [
                str(int(v)) for v in _get_request_values(request, plural, singular)
                if v.isdigit()
            ]

        # Plant / Zone / Location / Sub-Location options
        filter_plants = Plant.objects.none()
        zone_options, location_options, sublocation_options = [], [], []

        if can_view_plant_data:
            is_admin = user.is_superuser or (
                getattr(user, 'role', None) and user.role.name == 'ADMIN'
            )
            filter_plants = Plant.objects.filter(is_active=True)
            if not is_admin:
                user_plants = user.get_all_plants()
                filter_plants = (
                    filter_plants.filter(pk__in=[p.pk for p in user_plants])
                    if user_plants else Plant.objects.none()
                )
            filter_plants = filter_plants.order_by('name')

            zone_options = list(
                Zone.objects.filter(is_active=True, plant__in=filter_plants)
                .order_by('name').values_list('id', 'name'))
            location_options = list(
                Location.objects.filter(is_active=True, zone__plant__in=filter_plants)
                .order_by('name').values_list('id', 'name'))
            sublocation_options = list(
                SubLocation.objects.filter(is_active=True, location__zone__plant__in=filter_plants)
                .order_by('name').values_list('id', 'name'))

        context['filter_plants'] = filter_plants
        context['plant_options'] = [(p.pk, p.name) for p in filter_plants]
        context['zone_options'] = zone_options
        context['location_options'] = location_options
        context['sublocation_options'] = sublocation_options
        context['can_delete_incident'] = bool(
            user.is_superuser or user.has_permission('DELETE_INJURY')
        )
        context['selected_plant_values'] = selected_ints('plants', 'plant') if can_view_plant_data else []
        context['selected_zone_values'] = selected_ints('zones', 'zone') if can_view_plant_data else []
        context['selected_location_values'] = selected_ints('locations', 'location') if can_view_plant_data else []
        context['selected_sublocation_values'] = selected_ints('sublocations', 'sublocation') if can_view_plant_data else []

        # Incident type / status
        context['incident_type_options'] = [
            (it.id, f"{it.code} - {it.name}")
            for it in IncidentType.objects.filter(is_active=True).order_by('name')
        ]
        context['status_choices'] = Incident.STATUS_CHOICES
        context['selected_incident_type_values'] = selected_ints('incident_types', 'incident_type')
        context['selected_status_values'] = _get_request_values(request, 'statuses', 'status')

        context['search_query'] = request.GET.get('search', '')

        query_params = request.GET.copy()
        query_params.pop('page', None)
        context['query_params'] = query_params
        return context


# ============================================================================
# INCIDENT CREATE / DETAIL / DELETE / UPDATE
# ============================================================================

class IncidentCreateView(LoginRequiredMixin, CreateView):
    model = Incident
    form_class = IncidentReportForm
    template_name = 'accidents/incident_create.html'
    success_url = reverse_lazy('accidents:incident_list')

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['user'] = self.request.user
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        context['user_assigned_plants'] = user.assigned_plants.filter(is_active=True)
        context['active_incident_types'] = IncidentType.objects.filter(is_active=True)
        context['departments'] = Department.objects.filter(is_active=True).order_by('name')
        context['cancel_url'] = (self.request.GET.get('next') or self.request.META.get('HTTP_REFERER') or '/')
        return context

    def form_valid(self, form):
        incident = form.save(commit=False)
        incident.reported_by = self.request.user
        user = self.request.user

        if user.assigned_plants.count() == 1 and not form.cleaned_data.get('plant'):
            incident.plant = user.assigned_plants.first()
        if user.assigned_zones.count() == 1 and not form.cleaned_data.get('zone'):
            incident.zone = user.assigned_zones.first()
        if user.assigned_locations.count() == 1 and not form.cleaned_data.get('location'):
            incident.location = user.assigned_locations.first()
        if user.assigned_sublocations.count() == 1 and not form.cleaned_data.get('sublocation'):
            incident.sublocation = user.assigned_sublocations.first()

        incident.affected_body_parts = json.loads(self.request.POST.get('affected_body_parts_json', '[]'))
        incident.unsafe_acts = json.loads(self.request.POST.get('unsafe_acts_json', '[]'))
        incident.unsafe_conditions = json.loads(self.request.POST.get('unsafe_conditions_json', '[]'))
        incident.unsafe_acts_other = self.request.POST.get('unsafe_acts_other', '').strip()
        incident.unsafe_conditions_other = self.request.POST.get('unsafe_conditions_other', '').strip()

        incident.save()
        self.object = incident
        form.save_m2m()

        for photo in self.request.FILES.getlist('photos'):
            compressed_photo = compress_image(photo)
            IncidentPhoto.objects.create(
                incident=incident,
                photo=compressed_photo,
                photo_type='INCIDENT_SCENE',
                uploaded_by=self.request.user
            )

        for video in self.request.FILES.getlist('videos'):
            compressed_video = compress_video(video)
            IncidentVideo.objects.create(
                incident=incident,
                video=compressed_video,
                video_type='INCIDENT_SCENE',
                uploaded_by=self.request.user
            )

        try:
            from apps.notifications.services import NotificationService
            NotificationService.notify(
                content_object=self.object,
                notification_type='INCIDENT_REPORTED',
                module='INCIDENT'
            )
        except Exception as e:
            import traceback
            traceback.print_exc()

        messages.success(
            self.request,
            f'Incident {self.object.report_number} reported successfully! Investigation required within 7 days.'
        )
        return redirect(self.get_success_url())

    def form_invalid(self, form):
        messages.error(self.request, 'Please correct the errors below.')
        return super().form_invalid(form)


class IncidentDetailView(LoginRequiredMixin, DetailView):
    model = Incident
    template_name = 'accidents/incident_detail.html'
    context_object_name = 'incident'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['photos'] = self.object.photos.all()
        context['videos'] = self.object.videos.all()
        context['action_items'] = self.object.action_items.all()
        context['cancel_url'] = (self.request.GET.get('next') or self.request.META.get('HTTP_REFERER') or '/')

        try:
            context['investigation_report'] = self.object.investigation_report
        except Exception:
            context['investigation_report'] = None

        return context


class IncidentDeleteView(LoginRequiredMixin, View):
    def dispatch(self, request, *args, **kwargs):
        if not (
            request.user.is_superuser
            or request.user.has_permission('DELETE_INJURY')
        ):
            messages.error(request, "You don't have permission to delete incidents.")
            return redirect('accidents:incident_list')
        return super().dispatch(request, *args, **kwargs)

    def post(self, request, pk):
        incident = get_object_or_404(Incident, pk=pk)
        report_number = incident.report_number
        incident.delete()
        messages.success(request, f"Incident {report_number} deleted successfully.")
        return redirect('accidents:incident_list')


# ============================================================================
# AJAX VIEWS
# ============================================================================

def get_zones_by_plant(request, plant_id):
    if not request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return JsonResponse({'error': 'Invalid request'}, status=400)
    user = request.user
    if not user.is_authenticated:
        return JsonResponse({'error': 'Authentication required'}, status=401)
    if not user.assigned_plants.filter(id=plant_id, is_active=True).exists():
        return JsonResponse({'error': 'Access denied'}, status=403)
    try:
        zones = Zone.objects.filter(plant_id=plant_id, is_active=True).values('id', 'name', 'code')
        return JsonResponse({'zones': list(zones)})
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=500)


def get_locations_by_zone(request, zone_id):
    if not request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return JsonResponse({'error': 'Invalid request'}, status=400)
    user = request.user
    if not user.is_authenticated:
        return JsonResponse({'error': 'Authentication required'}, status=401)
    if not user.assigned_plants.filter(zones__id=zone_id, is_active=True).exists():
        return JsonResponse({'error': 'Access denied'}, status=403)
    try:
        locations = Location.objects.filter(zone_id=zone_id, is_active=True).values('id', 'name', 'code')
        return JsonResponse({'locations': list(locations)})
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=500)


def get_sublocations_by_location(request, location_id):
    if not request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return JsonResponse({'error': 'Invalid request'}, status=400)
    user = request.user
    if not user.is_authenticated:
        return JsonResponse({'error': 'Authentication required'}, status=401)
    if not user.assigned_plants.filter(zones__locations__id=location_id, is_active=True).exists():
        return JsonResponse({'error': 'Access denied'}, status=403)
    try:
        sublocations = SubLocation.objects.filter(location_id=location_id, is_active=True).values('id', 'name', 'code')
        return JsonResponse({'sublocations': list(sublocations)})
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=500)


class GetZonesForPlantAjaxView(LoginRequiredMixin, TemplateView):
    def get(self, request, *args, **kwargs):
        plant_id = request.GET.get('plant_id')
        zones = Zone.objects.filter(plant_id=plant_id, is_active=True).values('id', 'name', 'code')
        return JsonResponse(list(zones), safe=False)


class GetLocationsForZoneAjaxView(LoginRequiredMixin, TemplateView):
    def get(self, request, *args, **kwargs):
        zone_id = request.GET.get('zone_id')
        locations = Location.objects.filter(zone_id=zone_id, is_active=True).values('id', 'name', 'code')
        return JsonResponse(list(locations), safe=False)


class GetSublocationsForLocationAjaxView(LoginRequiredMixin, TemplateView):
    def get(self, request, *args, **kwargs):
        location_id = request.GET.get('location_id')
        sublocations = SubLocation.objects.filter(
            location_id=location_id, is_active=True
        ).values('id', 'name', 'code')
        return JsonResponse(list(sublocations), safe=False)


# ============================================================================
# INCIDENT UPDATE
# ============================================================================

class IncidentUpdateView(LoginRequiredMixin, UpdateView):
    model = Incident
    form_class = IncidentUpdateForm
    template_name = 'accidents/incident_update.html'

    def get_success_url(self):
        return reverse_lazy('accidents:incident_detail', kwargs={'pk': self.object.pk})

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['user'] = self.request.user
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        context['user_assigned_plants'] = user.assigned_plants.filter(is_active=True)
        context['departments'] = Department.objects.filter(is_active=True).order_by('name')
        context['active_incident_types'] = IncidentType.objects.filter(is_active=True)
        context['affected_body_parts_json'] = json.dumps(self.object.affected_body_parts or [])
        context['cancel_url'] = (self.request.GET.get('next') or self.request.META.get('HTTP_REFERER') or '/')
        return context

    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        incident = self.object
        form.initial['affected_body_parts_json'] = json.dumps(incident.affected_body_parts or [])
        form.initial['unsafe_acts_json'] = json.dumps(incident.unsafe_acts or [])
        form.initial['unsafe_conditions_json'] = json.dumps(incident.unsafe_conditions or [])
        form.initial['unsafe_acts_other'] = incident.unsafe_acts_other or ''
        form.initial['unsafe_conditions_other'] = incident.unsafe_conditions_other or ''
        if incident.affected_person:
            form.initial['affected_person_id'] = incident.affected_person.id
        return form

    def form_valid(self, form):
        incident_type = form.cleaned_data.get('incident_type')
        if incident_type:
            form.instance.incident_type = incident_type

        affected_person_id = self.request.POST.get('affected_person_id', '').strip()
        if affected_person_id:
            try:
                affected_employee = User.objects.select_related('department').get(
                    id=affected_person_id, is_active=True
                )
                form.instance.affected_person = affected_employee
                form.instance.affected_person_name = affected_employee.get_full_name()
                form.instance.affected_person_employee_id = affected_employee.employee_id or ''
                form.instance.affected_person_department = affected_employee.department
            except (User.DoesNotExist, ValueError):
                pass

        try:
            parts = json.loads(self.request.POST.get('affected_body_parts_json', '[]'))
            form.instance.affected_body_parts = [
                p.strip() for p in parts if p and p.strip() not in ['[', ']']
            ]
        except Exception:
            form.instance.affected_body_parts = []

        try:
            form.instance.unsafe_acts = json.loads(self.request.POST.get('unsafe_acts_json', '[]'))
        except Exception:
            form.instance.unsafe_acts = []

        form.instance.unsafe_acts_other = self.request.POST.get('unsafe_acts_other', '').strip()

        try:
            form.instance.unsafe_conditions = json.loads(self.request.POST.get('unsafe_conditions_json', '[]'))
        except Exception:
            form.instance.unsafe_conditions = []

        form.instance.unsafe_conditions_other = self.request.POST.get('unsafe_conditions_other', '').strip()

        for photo in self.request.FILES.getlist('photos'):
            compressed_photo = compress_image(photo)
            IncidentPhoto.objects.create(
                incident=self.object,
                photo=compressed_photo,
                photo_type='INCIDENT_SCENE',
                uploaded_by=self.request.user
            )

        for video in self.request.FILES.getlist('videos'):
            compressed_video = compress_video(video)
            IncidentVideo.objects.create(
                incident=self.object,
                video=compressed_video,
                video_type='INCIDENT_SCENE',
                uploaded_by=self.request.user
            )

        messages.success(self.request, f'Incident {self.object.report_number} updated successfully!')
        return super().form_valid(form)

    def form_invalid(self, form):
        messages.error(self.request, 'Please correct the errors below.')
        print("Form errors:", form.errors)
        return super().form_invalid(form)


# ============================================================================
# INVESTIGATION / ACTION ITEMS
# ============================================================================

User = get_user_model()
from django.forms import inlineformset_factory
from django.contrib.auth import get_user_model


class InvestigationReportCreateView(LoginRequiredMixin, CreateView):
    model = IncidentInvestigationReport
    form_class = IncidentInvestigationReportForm
    template_name = 'accidents/investigation_report_create.html'

    def dispatch(self, request, *args, **kwargs):
        self.incident = get_object_or_404(Incident, pk=self.kwargs['incident_pk'])
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['incident'] = self.incident
        ActionItemFormSet = inlineformset_factory(
            Incident,
            IncidentActionItem,
            form=IncidentActionItemForm,
            extra=1,
            can_delete=True
        )
        if self.request.POST:
            context['action_item_formset'] = ActionItemFormSet(
                self.request.POST, self.request.FILES,
                instance=self.incident,
                prefix='actionitems',
                form_kwargs={'incident': self.incident}
            )
        else:
            context['action_item_formset'] = ActionItemFormSet(
                instance=self.incident,
                prefix='actionitems',
                form_kwargs={'incident': self.incident}
            )
        return context

    def form_valid(self, form):
        context = self.get_context_data()
        action_item_formset = context['action_item_formset']

        if not action_item_formset.is_valid():
            messages.error(self.request, "There was an error with the action items. Please check the details.")
            return self.form_invalid(form)

        investigation = form.save(commit=False)
        investigation.incident = self.incident
        investigation.investigator = self.request.user
        investigation.completed_by = self.request.user
        investigation.personal_factors = json.loads(self.request.POST.get('personal_factors_json', '[]'))
        investigation.job_factors = json.loads(self.request.POST.get('job_factors_json', '[]'))
        investigation.save()

        action_items = action_item_formset.save(commit=False)
        has_forwarded_items = False

        for item in action_items:
            item.incident = self.incident
            item.created_by = self.request.user
            if item.assignment_type == 'SELF':
                item.status = 'COMPLETED'
                if not item.completion_date:
                    item.completion_date = timezone.now().date()
            else:
                item.status = 'PENDING'
                has_forwarded_items = True
            item.save()

        action_item_formset.save_m2m()

        for item in action_items:
            if item.assignment_type == 'SELF':
                item.responsible_person.add(self.request.user)

        for form_to_delete in action_item_formset.deleted_objects:
            form_to_delete.delete()

        try:
            from apps.notifications.services import NotificationService
            all_action_items = self.incident.action_items.all()
            for item in all_action_items:
                if item.assignment_type != 'SELF' and item.status == 'PENDING':
                    NotificationService.notify(
                        content_object=item,
                        notification_type='INCIDENT_ACTION_ASSIGNED',
                        module='INCIDENT_ACTION'
                    )
        except Exception as e:
            print(f"Action item notification error: {e}")

        if has_forwarded_items:
            self.incident.status = 'ACTION_PLAN_PENDING'
        else:
            self.incident.status = 'PENDING_APPROVAL'

        self.incident.approval_status = 'PENDING'
        self.incident.investigation_completed_date = investigation.completed_date
        self.incident.save()

        try:
            from apps.notifications.services import NotificationService
            NotificationService.notify(
                content_object=investigation,
                notification_type='INCIDENT_INVESTIGATION_COMPLETED',
                module='INCIDENT_INVESTIGATION_REPORTED'
            )
        except Exception as e:
            print(f"❌ Notification error: {e}")

        messages.success(self.request, "Investigation report submitted successfully.")
        return redirect('accidents:incident_detail', pk=self.incident.pk)

    def form_invalid(self, form):
        messages.error(self.request, "Please correct the errors in the form below.")
        context = self.get_context_data()
        action_item_formset = context['action_item_formset']
        if not action_item_formset.is_valid():
            for formset_form in action_item_formset:
                for field, errors in formset_form.errors.items():
                    messages.error(self.request, f"Action Item Error in '{field}': {', '.join(errors)}")
        return super().form_invalid(form)


class ActionItemCreateView(LoginRequiredMixin, CreateView):
    model = IncidentActionItem
    form_class = IncidentActionItemForm
    template_name = 'accidents/action_item_create.html'

    def dispatch(self, request, *args, **kwargs):
        self.incident = get_object_or_404(Incident, pk=self.kwargs['incident_pk'])
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['incident'] = self.incident
        return context

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['incident'] = self.incident
        return kwargs

    def form_valid(self, form):
        form.instance.incident = self.incident
        response = super().form_valid(form)
        form.save_m2m()

        action_item = self.object
        try:
            from apps.notifications.services import NotificationService
            extra_recipients = []
            if hasattr(action_item, 'assigned_to') and action_item.assigned_to:
                extra_recipients.append(action_item.assigned_to)
            NotificationService.notify(
                content_object=action_item,
                notification_type='INCIDENT_ACTION_ASSIGNED',
                module='INCIDENT_ACTION',
                extra_recipients=extra_recipients if extra_recipients else None
            )
        except Exception as e:
            print(f"❌ Error sending action assignment notifications: {e}")

        messages.success(self.request, 'Action item created successfully!')
        return response

    def get_success_url(self):
        return reverse_lazy('accidents:incident_detail', kwargs={'pk': self.incident.pk})


# ============================================================================
# APPROVAL
# ============================================================================

class IncidentApprovalView(LoginRequiredMixin, DetailView):
    model = Incident
    template_name = 'accidents/incident_approval.html'
    context_object_name = 'incident'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['investigation_report'] = self.object.investigation_report
        return context

    def post(self, request, *args, **kwargs):
        incident = self.get_object()

        if 'approve_action' in request.POST:
            incident.status = 'PENDING_CLOSE'
            incident.approval_status = 'APPROVED'
            incident.approved_by = request.user
            incident.approved_date = timezone.now()
            incident.rejection_remarks = ""
            incident.save()
            messages.success(request, f"Incident {incident.report_number} has been approved and is now Pending Closure.")

        elif 'reject_action' in request.POST:
            rejection_remarks = request.POST.get('rejection_remarks', '').strip()
            if not rejection_remarks:
                messages.error(request, "Rejection remarks are required to reject the report.")
                return redirect('accidents:incident_approve', pk=incident.pk)

            incident.status = 'REJECTED'
            incident.approval_status = 'REJECTED'
            incident.rejection_remarks = rejection_remarks
            incident.approved_by = None
            incident.approved_date = None
            incident.save()

            messages.warning(request, f"Incident {incident.report_number} investigation has been REJECTED.")

        return redirect('accidents:incident_detail', pk=incident.pk)


# ============================================================================
# PDF
# ============================================================================

class IncidentPDFDownloadView(LoginRequiredMixin, View):
    def get(self, request, pk):
        incident = get_object_or_404(Incident, pk=pk)

        if not (
            request.user.is_superuser or
            request.user == incident.reported_by or
            request.user.has_permission('EXPORT_INJURY_PDF')
        ):
            messages.error(request, "You don't have permission to view this report")
            return redirect('accidents:incident_list')

        return generate_incident_pdf(incident)


# ============================================================================
# CLOSURE
# ============================================================================

class IncidentClosureCheckView(LoginRequiredMixin, UserPassesTestMixin, View):
    template_name = 'accidents/incident_closure_check.html'

    def test_func(self):
        return (
            self.request.user.is_superuser or
            self.request.user.has_permission("CLOSE_INJURY")
        )

    def get_context_data(self, **kwargs):
        context = {}
        incident = get_object_or_404(Incident, pk=self.kwargs['pk'])
        can_close, message = incident.can_be_closed

        try:
            investigation = incident.investigation_report
        except IncidentInvestigationReport.DoesNotExist:
            investigation = None

        action_items = incident.action_items.all()
        pending_actions = action_items.exclude(status='COMPLETED')
        completed_actions = action_items.filter(status='COMPLETED')

        context.update({
            'incident': incident,
            'can_close': can_close,
            'closure_message': message,
            'investigation': investigation,
            'action_items': action_items,
            'pending_actions': pending_actions,
            'completed_actions': completed_actions,
            'total_actions': action_items.count(),
            'completed_count': completed_actions.count(),
        })

        if 'attachment_form' not in kwargs:
            context['attachment_form'] = IncidentAttachmentForm(instance=incident)

        return context

    def get(self, request, *args, **kwargs):
        context = self.get_context_data()
        return render(request, self.template_name, context)

    def post(self, request, *args, **kwargs):
        incident = get_object_or_404(Incident, pk=self.kwargs['pk'])
        form = IncidentAttachmentForm(request.POST, request.FILES, instance=incident)

        if form.is_valid():
            form.save()
            messages.success(request, 'Closure attachment has been successfully uploaded.')
            return redirect('accidents:incident_closure_check', pk=incident.pk)
        else:
            messages.error(request, 'There was an error uploading the file. Please try again.')
            context = self.get_context_data(attachment_form=form)
            return render(request, self.template_name, context)


class IncidentClosureView(LoginRequiredMixin, UserPassesTestMixin, UpdateView):
    model = Incident
    form_class = IncidentClosureForm
    template_name = 'accidents/incident_closure.html'

    def test_func(self):
        return (
            self.request.user.is_superuser or
            getattr(self.request.user, 'can_close_incidents', False) or
            self.request.user.has_permission("CLOSE_INJURY")
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        incident = self.object
        can_close, message = incident.can_be_closed
        context.update({
            'incident': incident,
            'can_close': can_close,
            'closure_message': message,
        })
        return context

    def form_valid(self, form):
        incident = form.save(commit=False)
        can_close, message = incident.can_be_closed
        if not can_close:
            messages.error(self.request, f"Cannot close incident: {message}")
            return redirect('accidents:incident_detail', pk=incident.pk)

        incident.status = 'CLOSED'
        incident.closure_date = timezone.now()
        incident.closed_by = self.request.user
        incident.save()

        try:
            from apps.notifications.services import NotificationService
            NotificationService.notify(
                content_object=incident,
                notification_type='INCIDENT_CLOSED',
                module='INCIDENT_CLOSED'
            )
        except Exception as e:
            print(f"❌ Error sending closure notifications: {e}")

        messages.success(
            self.request,
            f'Incident {incident.report_number} has been successfully closed.'
        )

        return redirect('accidents:incident_detail', pk=incident.pk)

    def get_success_url(self):
        return reverse_lazy('accidents:incident_detail', kwargs={'pk': self.object.pk})


class IncidentReopenView(LoginRequiredMixin, UserPassesTestMixin, View):
    def test_func(self):
        return (
            self.request.user.is_superuser or
            self.request.user.has_permission("CLOSE_INJURY")
        )

    def post(self, request, pk):
        incident = get_object_or_404(Incident, pk=pk)

        if incident.status != 'CLOSED':
            messages.error(request, "Only closed incidents can be reopened")
            return redirect('accidents:incident_detail', pk=pk)

        incident.status = 'UNDER_INVESTIGATION'
        incident.closure_date = None
        incident.closed_by = None
        incident.save()

        messages.warning(
            request,
            f'Incident {incident.report_number} has been reopened for further investigation.'
        )

        return redirect('accidents:incident_detail', pk=pk)


class InvestigationDetailView(LoginRequiredMixin, DetailView):
    model = IncidentInvestigationReport
    template_name = 'accidents/investigation_detail.html'
    context_object_name = 'investigation'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['incident'] = self.object.incident
        context['cancel_url'] = (self.request.GET.get('next') or self.request.META.get('HTTP_REFERER') or '/')
        return context


# ============================================================================
# NOTIFICATIONS
# ============================================================================

class NotificationListView(LoginRequiredMixin, ListView):
    model = IncidentNotification
    template_name = 'accidents/notifications.html'
    context_object_name = 'notifications'
    paginate_by = 20

    def get_queryset(self):
        return IncidentNotification.objects.filter(
            recipient=self.request.user
        ).select_related('incident', 'incident__plant', 'incident__location')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['unread_count'] = self.get_queryset().filter(is_read=False).count()
        return context


class MarkNotificationReadView(LoginRequiredMixin, View):
    def post(self, request, pk):
        notification = get_object_or_404(
            IncidentNotification, pk=pk, recipient=request.user
        )
        notification.mark_as_read()
        return JsonResponse({'status': 'success'})


class MarkAllNotificationsReadView(LoginRequiredMixin, View):
    def post(self, request):
        IncidentNotification.objects.filter(
            recipient=request.user, is_read=False
        ).update(is_read=True, read_at=timezone.now())
        return JsonResponse({'status': 'success'})


# ============================================================================
# FILTER MIXIN
# ============================================================================

class IncidentFilterMixin:
    """
    A mixin to provide a filtered queryset of incidents based on URL parameters.

    Access rules:
      - Superuser / ADMIN / is_admin_user  -> all incidents
      - ACCESS_PLANT_INJURY_DATA           -> incidents in the user's accessible plants
      - everyone else                      -> only incidents they reported themselves
    """

    def get_filtered_queryset(self):
        user = self.request.user

        selected_plant_ids = _get_request_int_ids(self.request, 'plants')
        selected_zone_ids = _get_request_int_ids(self.request, 'zones')
        selected_location_ids = _get_request_int_ids(self.request, 'locations')
        selected_sublocation_ids = _get_request_int_ids(self.request, 'sublocations')
        selected_month_ids = _get_request_ids(self.request, 'months')

        for legacy_name, target in (
            ('plant', selected_plant_ids),
            ('zone', selected_zone_ids),
            ('location', selected_location_ids),
            ('sublocation', selected_sublocation_ids),
        ):
            lv = self.request.GET.get(legacy_name)
            if lv and str(lv).isdigit() and int(lv) not in target:
                target.append(int(lv))
        legacy_month = self.request.GET.get('month')
        if legacy_month and legacy_month not in selected_month_ids:
            selected_month_ids.append(legacy_month)

        selected_type = self.request.GET.get('type', '')
        selected_status = self.request.GET.get('status', '')

        can_view_plant_data = bool(
            user.is_superuser
            or getattr(user, 'is_admin_user', False)
            or user.has_permission('ACCESS_PLANT_INJURY_DATA')
        )

        base_qs = Incident.objects.select_related(
            'plant', 'zone', 'location', 'sublocation', 'reported_by', 'closed_by'
        )

        if (
            user.is_superuser
            or getattr(user, 'is_admin_user', False)
            or (getattr(user, 'role', None) and user.role.name == 'ADMIN')
        ):
            base_incidents = base_qs.all()
        elif can_view_plant_data:
            plant_ids = [p.id for p in user.get_all_plants()]
            base_incidents = base_qs.filter(plant_id__in=plant_ids) if plant_ids else base_qs.none()
        else:
            # No plant-injury permission → only own reported incidents
            base_incidents = base_qs.filter(reported_by=user)

        incidents = base_incidents

        if can_view_plant_data or user.is_superuser or getattr(user, 'is_admin_user', False):
            if selected_plant_ids:
                incidents = incidents.filter(plant_id__in=selected_plant_ids)
            if selected_zone_ids:
                incidents = incidents.filter(zone_id__in=selected_zone_ids)
            if selected_location_ids:
                incidents = incidents.filter(location_id__in=selected_location_ids)
            if selected_sublocation_ids:
                incidents = incidents.filter(sublocation_id__in=selected_sublocation_ids)

        if selected_type and selected_type.isdigit():
            incidents = incidents.filter(incident_type_id=selected_type)

        if selected_status == 'open':
            incidents = incidents.exclude(status='CLOSED')
        elif selected_status:
            incidents = incidents.filter(status=selected_status)

        month_q = _month_q_from_ids(selected_month_ids)
        if month_q is not None:
            incidents = incidents.filter(month_q)

        return incidents.order_by('-incident_date', '-incident_time')


# ============================================================================
# EXCEL EXPORT
# ============================================================================

class ExportIncidentsExcelView(LoginRequiredMixin, View):
    def get(self, request, *args, **kwargs):
        user = request.user

        if user.is_superuser or user.is_staff or getattr(user, 'is_admin_user', False):
            queryset = Incident.objects.all()
        elif user.has_permission('ACCESS_PLANT_INJURY_DATA'):
            plant_ids = [p.id for p in user.get_all_plants()]
            queryset = Incident.objects.filter(plant_id__in=plant_ids) if plant_ids else Incident.objects.none()
        else:
            # No plant-injury permission → only own reported incidents
            queryset = Incident.objects.filter(reported_by=user)

        plant_ids_filter = _get_request_int_ids(request, 'plants')
        zone_ids_filter = _get_request_int_ids(request, 'zones')
        location_ids_filter = _get_request_int_ids(request, 'locations')
        sublocation_ids_filter = _get_request_int_ids(request, 'sublocations')
        month_ids_filter = _get_request_ids(request, 'months')

        for legacy_name, target in (
            ('plant', plant_ids_filter),
            ('zone', zone_ids_filter),
            ('location', location_ids_filter),
            ('sublocation', sublocation_ids_filter),
        ):
            lv = request.GET.get(legacy_name)
            if lv and str(lv).isdigit() and int(lv) not in target:
                target.append(int(lv))
        legacy_month = request.GET.get('month')
        if legacy_month and legacy_month not in month_ids_filter:
            month_ids_filter.append(legacy_month)

        # Apply plant-scoped filters only when the user has plant-injury permission
        can_filter_plant_scope = (
            user.is_superuser
            or user.is_staff
            or getattr(user, 'is_admin_user', False)
            or user.has_permission('ACCESS_PLANT_INJURY_DATA')
        )
        if can_filter_plant_scope:
            if plant_ids_filter:
                queryset = queryset.filter(plant_id__in=plant_ids_filter)
            if zone_ids_filter:
                queryset = queryset.filter(zone_id__in=zone_ids_filter)
            if location_ids_filter:
                queryset = queryset.filter(location_id__in=location_ids_filter)
            if sublocation_ids_filter:
                queryset = queryset.filter(sublocation_id__in=sublocation_ids_filter)

        month_q = _month_q_from_ids(month_ids_filter)
        if month_q is not None:
            queryset = queryset.filter(month_q)

        queryset = queryset.select_related(
            'incident_type', 'plant', 'zone', 'location',
            'sublocation', 'reported_by', 'closed_by'
        ).order_by('-incident_date')

        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.title = 'Incident Report'

        header_font = Font(bold=True, color="FFFFFF")
        header_fill = PatternFill(start_color="4F81BD", end_color="4F81BD", fill_type="solid")
        header_alignment = Alignment(horizontal='center', vertical='center')

        row_fills = [
            PatternFill(start_color="DCE6F1", end_color="DCE6F1", fill_type="solid"),
            PatternFill(start_color="FFFFFF", end_color="FFFFFF", fill_type="solid")
        ]

        status_fills = {
            'Open': PatternFill(start_color="FFC7CE", end_color="FFC7CE", fill_type="solid"),
            'In Progress': PatternFill(start_color="FFEB9C", end_color="FFEB9C", fill_type="solid"),
            'Closed': PatternFill(start_color="C6EFCE", end_color="C6EFCE", fill_type="solid"),
        }

        headers = [
            'Report Number', 'Incident Type', 'Status', 'Incident Date', 'Incident Time',
            'Plant', 'Zone', 'Location', 'Sub-Location', 'Description', 'Affected Person',
            'Employment Category', 'Department', 'Gender', 'Body Parts Affected', 'Nature of Injury',
            'Unsafe Acts', 'Unsafe Conditions', 'Action Plan', 'Investigation Report Details',
            'Reported By', 'Reported Date', 'Investigation Deadline', 'Closure Date', 'Closed By'
        ]
        sheet.append(headers)

        for cell in sheet[1]:
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = header_alignment

        for row_index, incident in enumerate(queryset, start=2):
            try:
                investigation = incident.investigation_report
                investigation_details = (
                    f"- Sequence of Events: {investigation.sequence_of_events or 'N/A'}\n"
                    f"- Root Cause Analysis: {investigation.root_cause_analysis or 'N/A'}\n"
                    f"- Immediate Corrective Actions: {investigation.immediate_corrective_actions or 'N/A'}\n"
                    f"- Preventive Measures: {investigation.preventive_measures or 'N/A'}"
                )
            except Exception:
                investigation_details = 'N/A'

            try:
                action_items = incident.action_items.all()
                if action_items.exists():
                    action_plan_details = "\n\n".join([
                        f"- Action Taken: {action.action_description if action.action_description else 'N/A'}\n"
                        f"- Responsible Person Emails: {', '.join([u.email for u in action.responsible_person.all()]) if action.responsible_person.exists() else 'No person assigned'}\n"
                        f"- Target Date: {action.target_date.strftime('%d/%m/%Y') if action.target_date else 'N/A'}\n"
                        f"- Status: {action.get_status_display()}"
                        for action in action_items
                    ])
                else:
                    action_plan_details = 'N/A'
            except Exception:
                action_plan_details = 'N/A'

            row_data = [
                incident.report_number,
                incident.incident_type.name if incident.incident_type else 'N/A',
                incident.get_status_display(),
                incident.incident_date,
                incident.incident_time,
                incident.plant.name if incident.plant else 'N/A',
                incident.zone.name if incident.zone else 'N/A',
                incident.location.name if incident.location else 'N/A',
                incident.sublocation.name if incident.sublocation else 'N/A',
                incident.description,
                incident.affected_person_name,
                dict(Incident.EMPLOYMENT_CATEGORY_CHOICES).get(incident.affected_employment_category, 'N/A'),
                incident.affected_person_department.name if incident.affected_person_department else 'N/A',
                dict(Incident.GENDER_CHOICES).get(incident.affected_gender, 'N/A'),
                ", ".join(incident.affected_body_parts) if incident.affected_body_parts else 'N/A',
                incident.nature_of_injury,
                ", ".join(incident.unsafe_acts) if incident.unsafe_acts else 'N/A',
                ", ".join(incident.unsafe_conditions) if incident.unsafe_conditions else 'N/A',
                action_plan_details,
                investigation_details,
                incident.reported_by.get_full_name() if incident.reported_by else 'N/A',
                incident.reported_date.strftime("%Y-%m-%d %H:%M") if incident.reported_date else None,
                incident.investigation_deadline,
                incident.closure_date.strftime("%Y-%m-%d %H:%M") if incident.closure_date else None,
                incident.closed_by.get_full_name() if incident.closed_by else 'N/A'
            ]
            sheet.append(row_data)

            current_fill = row_fills[(row_index - 2) % 2]
            for cell in sheet[row_index]:
                cell.fill = current_fill
                cell.alignment = Alignment(horizontal='left', vertical='top', wrap_text=True)

        if sheet.max_row >= 2:
            status_column_letter = get_column_letter(headers.index('Status') + 1)
            for status, fill in status_fills.items():
                rule = CellIsRule(operator='equal', formula=[f'"{status}"'], fill=fill)
                sheet.conditional_formatting.add(
                    f'{status_column_letter}2:{status_column_letter}{sheet.max_row}', rule
                )

        column_widths = {}
        for row in sheet.iter_rows(min_row=1, max_row=1):
            for cell in row:
                if cell.value:
                    column_widths[cell.column_letter] = len(str(cell.value))

        for col_letter, width in column_widths.items():
            header_name = sheet[f'{col_letter}1'].value
            if header_name in [
                'Description', 'Nature of Injury', 'Body Parts Affected',
                'Unsafe Acts', 'Unsafe Conditions', 'Action Plan',
                'Investigation Report Details',
            ]:
                sheet.column_dimensions[col_letter].width = 50
            else:
                sheet.column_dimensions[col_letter].width = width + 5

        response = HttpResponse(
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        filename = f"Incident_Report_{timezone.now().strftime('%Y-%m-%d')}.xlsx"
        response['Content-Disposition'] = f'attachment; filename="{filename}"'

        workbook.save(response)
        return response


# ============================================================================
# ACTION ITEM COMPLETION / MY ACTION ITEMS
# ============================================================================

class IncidentActionItemCompleteView(LoginRequiredMixin, FormView):
    form_class = IncidentActionItemCompleteForm
    template_name = 'accidents/action_item_complete.html'

    def setup(self, request, *args, **kwargs):
        super().setup(request, *args, **kwargs)
        self.action_item = get_object_or_404(IncidentActionItem, pk=self.kwargs['pk'])

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect(f"{reverse('accounts:login')}?next={request.path}")

        self.action_item = get_object_or_404(IncidentActionItem, pk=self.kwargs['pk'])

        if not self.action_item.responsible_person.filter(id=request.user.id).exists():
            messages.error(request, 'You are not assigned to this action item.')
            return redirect('accidents:my_action_items')

        if ActionItemCompletion.objects.filter(
            action_item=self.action_item, completed_by=request.user
        ).exists():
            messages.info(request, 'You have already completed this action item.')
            return redirect('accidents:my_action_items')

        if self.action_item.status == 'COMPLETED':
            messages.info(request, 'This action item is already completed.')
            return redirect('accidents:my_action_items')

        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['action_item'] = self.action_item
        context['incident'] = self.action_item.incident
        if hasattr(self.action_item.incident, 'investigation_report'):
            context['investigation'] = self.action_item.incident.investigation_report
        else:
            context['investigation'] = None
        return context

    def form_valid(self, form):
        completion = form.save(commit=False)
        completion.action_item = self.action_item
        completion.completed_by = self.request.user
        completion.save()

        assigned_users_count = self.action_item.responsible_person.count()
        completing_users_count = self.action_item.completions.count()

        if assigned_users_count > 0 and assigned_users_count == completing_users_count:
            self.action_item.status = 'COMPLETED'
            self.action_item.save()
            messages.success(
                self.request,
                f"Action item for incident '{self.action_item.incident.report_number}' is now fully completed by all responsible persons."
            )

            incident = self.action_item.incident
            if not incident.action_items.exclude(status='COMPLETED').exists():
                incident.status = 'PENDING_APPROVAL'
                incident.save()
                messages.info(
                    self.request,
                    f"All action items for incident {incident.report_number} are complete. The incident is now pending final approval."
                )
        else:
            remaining_count = assigned_users_count - completing_users_count
            messages.info(
                self.request,
                f"Your completion for the action item has been recorded. Still waiting for {remaining_count} other person(s) to complete."
            )

        return redirect(self.get_success_url())

    def get_success_url(self):
        return reverse_lazy('accidents:my_action_items')


class MyActionItemsView(LoginRequiredMixin, ListView):
    model = IncidentActionItem
    template_name = 'accidents/my_action_items.html'
    context_object_name = 'action_items'
    paginate_by = 15

    def get_queryset(self):
        user = self.request.user

        user_completed_subquery = ActionItemCompletion.objects.filter(
            action_item=OuterRef('pk'),
            completed_by=user
        )

        queryset = IncidentActionItem.objects.filter(
            responsible_person=user
        ).annotate(
            is_done_by_me=Exists(user_completed_subquery)
        ).select_related(
            'incident',
            'incident__plant',
            'created_by'
        ).order_by('target_date')

        status_filter = self.request.GET.get('status', '')
        if status_filter:
            queryset = queryset.filter(status=status_filter)

        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user

        all_my_items = IncidentActionItem.objects.filter(responsible_person=user)

        context['total_assigned'] = all_my_items.count()
        context['pending_count'] = all_my_items.filter(status__in=['PENDING', 'IN_PROGRESS']).count()

        overdue_items = [item for item in all_my_items if item.is_overdue]
        context['overdue_count'] = len(overdue_items)

        context['status_choices'] = IncidentActionItem.STATUS_CHOICES
        context['selected_status'] = self.request.GET.get('status', '')

        return context
