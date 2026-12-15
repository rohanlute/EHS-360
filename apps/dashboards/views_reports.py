# apps/dashboards/views_reports.py
from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import JsonResponse
from django.utils.dateparse import parse_date
from django.views import View

from .report_data import build_report_data


class ReportDataView(LoginRequiredMixin, View):
    """GET ?plants=1&plants=2&date_from=2026-04-01&date_to=2026-12-31  ->  JSON for the report cards."""

    def get(self, request):
        plant_ids = [int(v) for v in request.GET.getlist('plants') if v.isdigit()]
        data = build_report_data(
            request.user,
            plant_ids=plant_ids,
            date_from=parse_date(request.GET.get('date_from') or ''),
            date_to=parse_date(request.GET.get('date_to') or ''),
        )
        return JsonResponse(data)

# apps/dashboards/urls.py  ->  add:
#   from .views_reports import ReportDataView
#   path('api/report-data/', ReportDataView.as_view(), name='report_data'),
#
# dashboard template (before the report scripts):
#   <script>window.EHSR_URL = "{% url 'dashboards:report_data' %}";</script>
