import base64
import io
import json
import logging
import mimetypes
import os
import tempfile
import zipfile
from datetime import timedelta
from urllib.parse import urlencode
import qrcode
import platform
import shutil
from django.conf import settings
from django.contrib import messages
from django.core.mail import send_mail
from django.contrib.auth.decorators import login_required
from django.contrib.auth import get_user_model
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.staticfiles import finders
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Avg, Count, Max, ProtectedError, Q, Sum
from django.db.models.functions import ExtractHour, TruncDate
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import get_template
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.decorators import method_decorator
from django.utils.text import slugify
from django.views import View
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_GET
from django.views.generic import (
    CreateView,
    DetailView,
    FormView,
    ListView,
    TemplateView,
    UpdateView,
)
from html2image import Html2Image
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from django.template.loader import render_to_string
from django.utils.html import strip_tags
from django.core.mail import EmailMultiAlternatives
from apps.organizations.models import Plant
from django.core.paginator import Paginator
from .forms import (
    PARTICIPANT_FIELDS,
    InductionStartForm,
    InductionVideoForm,
    QRDownloadForm,
    QuestionForm,
    QuestionFormSet,
    QuestionnaireForm,
    InductionEmailConfigForm,
)
from .languages import portal_languages
from .models import (
    InductionAttempt,
    InductionAttemptAnswer,
    InductionQuestion,
    InductionQuestionOption,
    InductionVideo,
    Language,
    PlantQRCode,
    Questionnaire,
    QuestionnaireQuestion,
    UserCategory,
    InductionEmailConfig,
)



_log = logging.getLogger(__name__)

def send_induction_pass_email(attempt_id):
    """
    Send an HTML email only to individually selected employees
    when an induction attempt is successfully submitted and passed.
    """

    try:
        attempt = (
            InductionAttempt.objects
            .select_related(
                "plant",
                "questionnaire",
                "user_category"
            )
            .get(pk=attempt_id)
        )

        # Send only after successful submission and PASS
        if attempt.status != "SUBMITTED" or attempt.result != "PASS":
            return 0

        # Get enabled email configuration for this plant
        config = InductionEmailConfig.objects.filter(
            plant=attempt.plant,
            is_enabled=True
        ).first()

        if not config:
            _log.info(
                "Induction email disabled or not configured for plant %s",
                attempt.plant_id
            )
            return 0

        # Only individually selected employees receive emails
        individual_recipients = (
            config.employees
            .filter(
                is_active=True,
                is_active_employee=True
            )
            .exclude(email__isnull=True)
            .exclude(email="")
        )

        # Remove duplicate email addresses
        recipient_emails = sorted({
            email.strip().lower()
            for email in individual_recipients.values_list(
                "email", flat=True
            )
            if email and email.strip()
        })

        if not recipient_emails:
            _log.warning(
                "No individually selected email recipients found "
                "for plant %s",
                attempt.plant_id
            )
            return 0

        # Prepare email subject
        participant_name = attempt.participant_name or "Participant"

        subject = (
            f"I-Care | Induction Successfully Completed | "
            f"{participant_name} | {attempt.plant.name}"
        )

        # Prepare email context
        context = {
            "subject": subject,
            "attempt": attempt,
        }

        # Render HTML email template
        html_message = render_to_string(
            "induction/induction_pass_email.html",
            context
        )

        # Plain-text fallback
        plain_message = strip_tags(html_message)

        # Create HTML email
        email = EmailMultiAlternatives(
            subject=subject,
            body=plain_message,
            from_email=settings.DEFAULT_FROM_EMAIL,
            to=recipient_emails,
        )

        email.attach_alternative(html_message, "text/html")

        # Send email
        sent_count = email.send(fail_silently=False)

        _log.info(
            "Induction PASS email sent for attempt %s. "
            "Recipients: %s. Emails sent: %s",
            attempt_id,
            recipient_emails,
            sent_count
        )

        return sent_count

    except Exception:
        _log.exception(
            "Failed to send induction PASS email for attempt %s",
            attempt_id
        )
        return 0



# =====================================================================
# HELPERS
# =====================================================================
def _duplicate_question_assignments(plant_ids, question_ids, exclude_questionnaire_id=None):
    """
    Return a list of question_ids that are already assigned to an active
    questionnaire on any of the given plants.
    """
    qs = QuestionnaireQuestion.objects.filter(
        questionnaire__is_active=True,
        questionnaire__plant_links__plant_id__in=plant_ids,
        question_id__in=question_ids,
    )
    if exclude_questionnaire_id:
        qs = qs.exclude(questionnaire_id=exclude_questionnaire_id)
    return list(qs.values_list("question_id", flat=True).distinct())

def get_induction_accessible_plants(user):
    """
    Return plants accessible to the logged-in user.
    ADMIN and superusers:All plants.
    Other users:Primary plant + assigned plants"""
    if not user.is_authenticated:
        return Plant.objects.none()
    if user.is_superuser or user.is_admin_user:
        return Plant.objects.all()
    plant_ids = user.get_all_plants()
    return Plant.objects.filter(id__in=[plant.id for plant in plant_ids]).distinct()


def validate_user_plants(user, plant_ids):
    """
    Validate that all submitted plant IDs are accessible to the user.
    """
    allowed_ids = set(
        get_induction_accessible_plants(user).values_list("id", flat=True)
    )
    submitted_ids = {int(pid) for pid in plant_ids if str(pid).isdigit()}
    if not submitted_ids.issubset(allowed_ids):
        raise PermissionDenied("You do not have access to one or more selected plants.")
    return submitted_ids


def _departments(plant=None):
    """
    Return ALL active department names (global list).
    The plant argument is kept for signature compatibility but is not used
    to filter — every department is offered to contractor check-ins.
    """
    try:
        from apps.organizations.models import Department
    except ImportError:
        return []
    qs = Department.objects.all()
    field_names = {f.name for f in Department._meta.get_fields()}
    if "is_active" in field_names:
        qs = qs.filter(is_active=True)
    return list(qs.order_by("name").values_list("name", flat=True).distinct())

def _is_ajax(request):
    return request.headers.get("x-requested-with") == "XMLHttpRequest"


def _payload(request):
    if request.content_type == "application/json":
        try:
            return json.loads(request.body or "{}")
        except ValueError:
            return {}
    return request.POST


def _plant_questionnaire(plant):
    return (
        Questionnaire.objects.filter(plant_links__plant=plant, is_active=True)
        .prefetch_related("items")
        .first()
    )

# =====================================================================
# MIXINS
# =====================================================================
class InductionLoginMixin(LoginRequiredMixin):
    """
    Authentication and custom role-based permission checking.
    """
    permission_code = None
    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        if self.permission_code:
            if not request.user.has_permission(self.permission_code):
                raise PermissionDenied(
                    "You do not have permission to access this page."
                )
        return super().dispatch(request, *args, **kwargs)

class AjaxFormMixin:
    """
    AJAX form response: JSON success/error response.
    Normal form: flash message and redirect.
    """
    success_message = ""
    def save_form(self, form):
        return form.save(user=self.request.user)
    def get_errors(self, form):
        return form.errors.get_json_data()
    def form_valid(self, form):
        self.object = self.save_form(form)
        if _is_ajax(self.request):
            return JsonResponse({"ok": True, "message": self.success_message})
        messages.success(self.request, self.success_message)
        return redirect(self.get_success_url())
    def form_invalid(self, form):
        if _is_ajax(self.request):
            return JsonResponse(
                {"ok": False, "errors": self.get_errors(form)}, status=400
            )
        return super().form_invalid(form)
class SafeDeleteView(InductionLoginMixin, View):
    """
    POST-only deletion.
    Subclasses can override get_queryset() to enforce record-level access.
    """
    model = None
    success_url = None
    success_message = "Deleted."
    protected_message = "This record is in use and cannot be deleted."
    http_method_names = ["post"]
    def get_queryset(self):
        return self.model.objects.all()
    def delete_object(self, obj):
        obj.delete()
    def on_protected(self, obj):
        messages.error(self.request, self.protected_message)
    def post(self, request, pk):
        obj = get_object_or_404(self.get_queryset(), pk=pk)
        try:
            self.delete_object(obj)
            messages.success(request, self.success_message)
        except ProtectedError:
            self.on_protected(obj)
        return redirect(self.success_url)
# =====================================================================
# 1. DASHBOARD
# =====================================================================
def _pct_change(cur, prev):
    if not prev:
        return None
    return round((cur - prev) / prev * 100)


def _vs(v, unit):
    if v is None:
        return "there is no earlier data to compare with"
    if v == 0:
        return "unchanged from the previous period"
    return f"{'up' if v > 0 else 'down'} {abs(v)}{unit} from the previous period"

class DashboardView(InductionLoginMixin, TemplateView):
    permission_code = "ACCESS_INDUCTION"
    template_name = "induction/dashboard.html"
    RANGES = [
        ("today", "Today"),
        ("7d", "7 days"),
        ("30d", "30 days"),
        ("all", "All time"),
    ]
    SCORE_BANDS = [
        "0-19%",
        "20-39%",
        "40-59%",
        "60-79%",
        "80-100%",
    ]
    def _window(self, key):
        now = timezone.now()
        if key == "today":
            start = timezone.localtime(now).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            return start, start - timedelta(days=1), start
        if key in ("7d", "30d"):
            days = 7 if key == "7d" else 30
            start = now - timedelta(days=days)
            return start, start - timedelta(days=days), start
        return None, None, None
    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        key = self.request.GET.get("range", "30d")
        if key not in dict(self.RANGES):
            key = "30d"
        # -------------------------------------------------------------
        # ACCESSIBLE PLANTS
        # -------------------------------------------------------------
        all_plants = list(
            get_induction_accessible_plants(self.request.user).order_by("name")
        )
        allowed_ids = {plant.id for plant in all_plants}
        requested_ids = {
            int(i) for i in self.request.GET.getlist("plant") if i.isdigit()
        }
        sel_ids = requested_ids & allowed_ids
        sel_names = [plant.name for plant in all_plants if plant.id in sel_ids]
        scope = (
            ", ".join(sel_names)
            if 0 < len(sel_names) <= 3
            else f"{len(sel_names)} plants" if sel_names else ""
        )
        rng_label = dict(self.RANGES)[key]
        label = f"{rng_label}, {scope}" if scope else rng_label
        start, prev_start, prev_end = self._window(key)
        # -------------------------------------------------------------
        # SUBMITTED ATTEMPTS - ALWAYS PLANT RESTRICTED
        # -------------------------------------------------------------
        submitted = InductionAttempt.objects.filter(
            status="SUBMITTED", plant_id__in=allowed_ids
        )
        if sel_ids:
            submitted = submitted.filter(plant_id__in=sel_ids)
        cur = submitted.filter(submitted_at__gte=start) if start else submitted
        prev = (
            submitted.filter(
                submitted_at__gte=prev_start, submitted_at__lt=prev_end
            )
            if prev_start
            else submitted.none()
        )
        # -------------------------------------------------------------
        # KPI
        # -------------------------------------------------------------
        def summary(qs):
            a = qs.aggregate(
                n=Count("id"),
                ok=Count("id", filter=Q(result="PASS")),
                avg=Avg("score_percentage"),
            )
            n = a["n"] or 0
            ok = a["ok"] or 0
            return {
                "n": n,
                "ok": ok,
                "failed": n - ok,
                "rate": round(ok / n * 100) if n else 0,
                "avg": round(a["avg"] or 0),
            }
        c = summary(cur)
        p = summary(prev)
        fields = {f.name for f in InductionAttempt._meta.get_fields()}
        started = next(
            (name for name in ("started_at", "created_at") if name in fields), None
        )
        open_qs = InductionAttempt.objects.filter(
            status="IN_PROGRESS", plant_id__in=allowed_ids
        )
        if sel_ids:
            open_qs = open_qs.filter(plant_id__in=sel_ids)
        if started:
            open_qs = open_qs.filter(
                **{f"{started}__gte": timezone.now() - timedelta(hours=24)}
            )
        in_progress = open_qs.count()
        # -------------------------------------------------------------
        # PLANT READINESS BOARD
        # -------------------------------------------------------------
        plants = [plant for plant in all_plants if not sel_ids or plant.id in sel_ids]
        qmap = {}
        questionnaires = (
            Questionnaire.objects.filter(
                is_active=True, plant_links__plant_id__in=allowed_ids
            )
            .prefetch_related("plant_links")
            .annotate(question_count=Count("items", distinct=True))
        )

        for questionnaire in questionnaires:
            for link in questionnaire.plant_links.all():
                if link.plant_id in allowed_ids:
                    qmap[link.plant_id] = questionnaire
        qrmap = {
            row.plant_id: row
            for row in PlantQRCode.objects.filter(
                is_active=True, plant_id__in=allowed_ids
            )
        }
        stats = {
            row["plant_id"]: row
            for row in cur.values("plant_id").annotate(
                n=Count("id"),
                ok=Count("id", filter=Q(result="PASS")),
                avg=Avg("score_percentage"),
                last=Max("submitted_at"),
            )
        }
        plant_rows = []
        no_questionnaire = []
        no_qr = []
        for plant in plants:
            q = qmap.get(plant.id)
            qr = qrmap.get(plant.id)
            s = stats.get(plant.id)
            n = s["n"] if s else 0
            missing = []
            if not q:
                missing.append("Questionnaire")
                no_questionnaire.append(plant.name)
            if not qr:
                missing.append("QR code")
                no_qr.append(plant.name)
            plant_rows.append(
                {
                    "name": plant.name,
                    "questions": q.question_count if q else 0,
                    "has_qr": bool(qr),
                    "downloaded": bool(qr and qr.last_downloaded_at),
                    "count": n,
                    "ok": s["ok"] if s else 0,
                    "rate": round(s["ok"] / n * 100) if n else 0,
                    "avg": round(s["avg"] or 0) if n else 0,
                    "last": s["last"] if s else None,
                    "missing": missing,
                    "state": ("setup" if missing else ("live" if n else "ready")),
                }
            )
        order = {"setup": 0, "ready": 1, "live": 2}
        plant_rows.sort(
            key=lambda row: (order[row["state"]], -row["count"], row["name"])
        )
        live_plants = sum(1 for row in plant_rows if row["state"] == "live")
        state_counts = {
            state: sum(1 for row in plant_rows if row["state"] == state)
            for state in order
        }
        # -------------------------------------------------------------
        # CATEGORIES AND LANGUAGES
        # -------------------------------------------------------------
        categories = []
        for row in (
            cur.values("user_category__name")
            .annotate(n=Count("id"), ok=Count("id", filter=Q(result="PASS")))
            .order_by("-n")
        ):
            categories.append(
                {
                    "name": row["user_category__name"] or "Unknown",
                    "n": row["n"],
                    "share": (round(row["n"] / c["n"] * 100) if c["n"] else 0),
                    "rate": (round(row["ok"] / row["n"] * 100) if row["n"] else 0),
                }
            )
        languages = [
            {"name": row["language__name"] or "Unknown", "n": row["n"]}
            for row in (
                cur.values("language__name")
                .annotate(n=Count("id"))
                .order_by("-n")[:8]
            )
        ]
        # -------------------------------------------------------------
        # 14-DAY ACTIVITY
        # -------------------------------------------------------------
        today = timezone.localdate()
        first = today - timedelta(days=13)
        per_day = {
            row["day"]: row["n"]
            for row in (
                submitted.filter(submitted_at__date__gte=first)
                .annotate(day=TruncDate("submitted_at"))
                .values("day")
                .annotate(n=Count("id"))
            )
        }
        peak = max(per_day.values(), default=0)
        heat = []
        for i in range(14):
            day = first + timedelta(days=i)
            n = per_day.get(day, 0)
            heat.append(
                {
                    "label": day.strftime("%d %b"),
                    "dow": day.strftime("%a")[0],
                    "n": n,
                    "level": (
                        0 if not n else 1 + min(3, int(n / peak * 3.999)) if peak else 0
                    ),
                }
            )
        # -------------------------------------------------------------
        # LATEST PEOPLE
        # -------------------------------------------------------------
        latest_people = []
        seen = set()
        recent = submitted.select_related(
            "plant", "user_category", "language"
        ).order_by("-submitted_at")[:300]
        for attempt in recent:
            person_key = _person_key(attempt)
            if person_key in seen:
                continue
            seen.add(person_key)
            latest_people.append(attempt)
            if len(latest_people) == 3:
                break
        # -------------------------------------------------------------
        # CONTENT HEALTH
        # -------------------------------------------------------------
        active_langs = list(portal_languages())
        with_video = set(
            InductionVideo.objects.values_list("language_id", flat=True)
        )
        missing_video = [
            language.name for language in active_langs if language.id not in with_video
        ]
        # -------------------------------------------------------------
        # CHART DATA
        # -------------------------------------------------------------
        tdays = {"today": 14, "7d": 7}.get(key, 30)
        t_first = today - timedelta(days=tdays - 1)
        t_map = {
            row["day"]: row
            for row in (
                submitted.filter(submitted_at__date__gte=t_first)
                .annotate(day=TruncDate("submitted_at"))
                .values("day")
                .annotate(n=Count("id"), ok=Count("id", filter=Q(result="PASS")))
            )
        }
        trend = []
        for i in range(tdays):
            day = t_first + timedelta(days=i)
            row = t_map.get(day)
            n, ok = (row["n"], row["ok"]) if row else (0, 0)
            trend.append(
                {"label": day.strftime("%d %b"), "ok": ok, "fail": n - ok}
            )
        top_plants = sorted(
            [row for row in plant_rows if row["count"]],
            key=lambda row: -row["count"],
        )[:10]
        scores = [0] * 5
        for score in cur.values_list("score_percentage", flat=True):
            scores[min(4, int((score or 0) // 20))] += 1
        hours = [0] * 24
        for row in (
            cur.annotate(h=ExtractHour("submitted_at"))
            .values("h")
            .annotate(n=Count("id"))
        ):
            if row["h"] is not None:
                hours[row["h"]] = row["n"]
        charts = {
            "trend": {
                "labels": [item["label"] for item in trend],
                "ok": [item["ok"] for item in trend],
                "fail": [item["fail"] for item in trend],
            },
            "result": [c["ok"], c["failed"]],
            "rate": c["rate"],
            "plants": {
                "labels": [row["name"] for row in top_plants],
                "ok": [row["ok"] for row in top_plants],
                "fail": [row["count"] - row["ok"] for row in top_plants],
            },
            "categories": {
                "labels": [item["name"] for item in categories],
                "data": [item["n"] for item in categories],
            },
            "languages": {
                "labels": [item["name"] for item in languages],
                "data": [item["n"] for item in languages],
            },
            "scores": {"labels": self.SCORE_BANDS, "data": scores},
            "hours": {
                "labels": [f"{hour:02d}:00" for hour in range(24)],
                "data": hours,
            },
        }
        # -------------------------------------------------------------
        # DESCRIPTIONS
        # -------------------------------------------------------------
        t_total = sum(item["ok"] + item["fail"] for item in trend)
        pk_day = max(trend, key=lambda item: item["ok"] + item["fail"])
        top_cat = categories[0] if categories else None
        top_lang = languages[0] if languages else None
        top_pl = top_plants[0] if top_plants else None
        band_i = max(range(5), key=lambda i: scores[i]) if any(scores) else None
        hr_i = max(range(24), key=lambda i: hours[i]) if any(hours) else None
        desc = {
            "k_completed": (
                f"Inductions fully submitted in the selected range "
                f"({label}). Currently {c['n']}, "
                f"{_vs(_pct_change(c['n'], p['n']), '%')}."
            ),
            "k_rate": (
                f"Share of submitted inductions that passed ({label}). "
                f"{c['ok']} of {c['n']} passed ({c['rate']}%), "
                f"{_vs((c['rate'] - p['rate']) if p['n'] else None, ' points')}."
            ),
            "k_avg": (
                f"Average assessment score across all submitted inductions "
                f"({label}): {c['avg']}%, "
                f"{_vs((c['avg'] - p['avg']) if p['n'] else None, ' points')}."
            ),
            "k_failed": (
                f"Attempts that did not reach the passing percentage "
                f"({label}): {c['failed']}. "
                f"These people must retake the assessment."
            ),
            "k_progress": (
                f"Inductions started in the last 24 hours that have not "
                f"been submitted yet: {in_progress}."
            ),
            "k_plants": (
                f"Plants that received at least one induction in {label}: "
                f"{live_plants} of {len(plants)}."
            ),
            "trend": (
                f"Daily submitted inductions for the last {tdays} days, "
                f"split into passed and failed. "
                + (
                    f"{t_total} inductions in total; busiest day was "
                    f"{pk_day['label']} with "
                    f"{pk_day['ok'] + pk_day['fail']}."
                    if t_total
                    else "No inductions were submitted in this period."
                )
            ),
            "result": (
                f"Passed versus failed attempts ({label}): "
                f"{c['ok']} passed and {c['failed']} failed, "
                f"a pass rate of {c['rate']}%."
            ),
            "plants": (
                (
                    f"Inductions per plant ({label}), passed vs failed, "
                    f"top {len(top_plants)} plants. "
                    f"{top_pl['name']} leads with {top_pl['count']} inductions."
                )
                if top_pl
                else f"No plant has inductions in {label}."
            ),
            "scores": (
                (
                    f"How participants scored ({label}), grouped in 20% bands. "
                    f"Most common band: {self.SCORE_BANDS[band_i]} "
                    f"({scores[band_i]} people)."
                )
                if band_i is not None
                else f"No scores in {label}."
            ),
            "hours": (
                (
                    f"Time of day when inductions are submitted ({label}). "
                    f"Peak hour: {hr_i:02d}:00 with {hours[hr_i]} submissions."
                )
                if hr_i is not None
                else f"No submissions in {label}."
            ),
            "categories": (
                (
                    f"Who completes the induction ({label}). "
                    f"Largest group: {top_cat['name']} "
                    f"({top_cat['n']} people, {top_cat['share']}% of total)."
                )
                if top_cat
                else f"No inductions in {label}."
            ),
            "languages": (
                (
                    f"Languages chosen by participants ({label}). "
                    f"Most used: {top_lang['name']} ({top_lang['n']})."
                )
                if top_lang
                else f"No inductions in {label}."
            ),
            "board": (
                f"Setup and performance of every plant. "
                f"{state_counts['live']} live, "
                f"{state_counts['ready']} ready (set up, no inductions in range) "
                f"and {state_counts['setup']} needing setup "
                f"(missing questionnaire or QR code)."
            ),
            "heat": (
                f"Inductions per day over the last 14 days. "
                f"Darker squares mean more inductions; "
                f"{sum(item['n'] for item in heat)} in total."
            ),
            "attention": (
                f"Open items: {len(no_questionnaire)} plant(s) without a "
                f"questionnaire, {len(no_qr)} without a QR code, "
                f"{len(missing_video)} language(s) without a video "
                f"and {c['failed']} failed attempt(s) in {label}."
            ),
        }
        ctx.update(
            {
                "range": key,
                "ranges": self.RANGES,
                "range_label": label,
                "all_plants": all_plants,
                "sel_ids": sorted(sel_ids),
                "plant_qs": "".join(f"&plant={i}" for i in sorted(sel_ids)),
                "now": timezone.localtime(),
                "kpi": {
                    "completed": c["n"],
                    "completed_delta": _pct_change(c["n"], p["n"]),
                    "rate": c["rate"],
                    "rate_delta": (c["rate"] - p["rate"] if p["n"] else None),
                    "avg": c["avg"],
                    "avg_delta": (c["avg"] - p["avg"] if p["n"] else None),
                    "failed": c["failed"],
                    "in_progress": in_progress,
                    "plants_total": len(plants),
                    "plants_live": live_plants,
                },
                "plant_rows": plant_rows,
                "state_counts": state_counts,
                "categories": categories,
                "languages": languages,
                "heat": heat,
                "charts": charts,
                "desc": desc,
                "activity": latest_people,
                "attention": {
                    "no_questionnaire": no_questionnaire[:6],
                    "no_questionnaire_n": len(no_questionnaire),
                    "no_qr": no_qr[:6],
                    "no_qr_n": len(no_qr),
                    "missing_video": missing_video[:6],
                    "missing_video_n": len(missing_video),
                    "failed": c["failed"],
                },
                "content": {
                    "questions": InductionQuestion.objects.count(),
                    "questions_active": InductionQuestion.objects.filter(
                        is_active=True
                    ).count(),
                    "videos": InductionVideo.objects.count(),
                    "languages_total": len(active_langs),
                    "languages_covered": len(active_langs) - len(missing_video),
                    "questionnaires": Questionnaire.objects.filter(
                        plant_links__plant_id__in=allowed_ids
                    )
                    .distinct()
                    .count(),
                    "questionnaires_active": Questionnaire.objects.filter(
                        is_active=True, plant_links__plant_id__in=allowed_ids
                    )
                    .distinct()
                    .count(),
                },
            }
        )
        ctx["attention_total"] = (
            ctx["attention"]["no_questionnaire_n"]
            + ctx["attention"]["no_qr_n"]
            + ctx["attention"]["missing_video_n"]
        )
        return ctx
# =====================================================================
# 2. INDUCTION QUESTIONS
# =====================================================================
class QuestionListView(InductionLoginMixin, ListView):
    permission_code = "ACCESS_INDUCTION_QUE"
    model = InductionQuestion
    template_name = "induction/question_list.html"
    paginate_by = 10
    def _read_filters(self):
        g = self.request.GET
        self.q = g.get("q", "").strip()
        self.status = g.get("status", "")
        if self.status not in ("active", "inactive", "used"):
            self.status = ""
        allowed_ids = set(
            get_induction_accessible_plants(self.request.user).values_list(
                "id", flat=True
            )
        )
        requested_ids = {int(i) for i in g.getlist("plant") if i.isdigit()}
        self.plant_ids = list(requested_ids & allowed_ids)
    def _used_ids(self):
        return QuestionnaireQuestion.objects.values("question_id")
    def _base(self):
        qs = InductionQuestion.objects.all()
        if self.q:
            qs = qs.filter(question_text__icontains=self.q)
        if self.plant_ids:
            in_plants = QuestionnaireQuestion.objects.filter(
                questionnaire__plant_links__plant_id__in=self.plant_ids
            ).values("question_id")
            qs = qs.filter(id__in=in_plants)
        return qs
    def get_queryset(self):
        self._read_filters()
        self.base = self._base()
        qs = self.base
        if self.status == "active":
            qs = qs.filter(is_active=True)
        elif self.status == "inactive":
            qs = qs.filter(is_active=False)
        elif self.status == "used":
            qs = qs.filter(id__in=self._used_ids())
        return qs.prefetch_related("options")
    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        page = ctx["page_obj"]
        usage_qs = QuestionnaireQuestion.objects.all()
        if self.plant_ids:
            usage_qs = usage_qs.filter(
                questionnaire__plant_links__plant_id__in=self.plant_ids
            )
        used = dict(
            usage_qs.order_by().values_list("question_id").annotate(c=Count("id"))
        )
        for obj in page:
            obj.used_in = used.get(obj.id, 0)
            obj.correct = next(
                (option for option in obj.options.all() if option.is_correct), None
            )
        agg = self.base.aggregate(
            total=Count("id"),
            active=Count("id", filter=Q(is_active=True)),
        )
        total = agg["total"] or 0
        active = agg["active"] or 0
        used_count = self.base.filter(id__in=self._used_ids()).count()
        params = [("q", self.q)] if self.q else []
        params += [("plant", plant_id) for plant_id in self.plant_ids]
        plants = list(
            get_induction_accessible_plants(self.request.user).order_by("name")
        )
        ctx.update(
            {
                "page": page,
                "q": self.q,
                "status": self.status,
                "total_count": total,
                "active_count": active,
                "inactive_count": total - active,
                "used_count": used_count,
                "plants": plants,
                "selected_plants": self.plant_ids,
                "scope_names": [
                    plant.name for plant in plants if plant.id in self.plant_ids
                ],
                "base_qs": urlencode(params),
                "form": QuestionForm(),
                "bulk_formset": QuestionFormSet(),
            }
        )
        return ctx

class QuestionCreateView(InductionLoginMixin, AjaxFormMixin, CreateView):
    permission_code = "ACCESS_INDUCTION_QUE"
    model = InductionQuestion
    form_class = QuestionForm
    template_name = "induction/question_form.html"
    context_object_name = "question"
    success_url = reverse_lazy("induction:question_list")
    success_message = "Question added."

class QuestionBulkCreateView(InductionLoginMixin, AjaxFormMixin, FormView):
    permission_code = "ACCESS_INDUCTION_QUE"
    form_class = QuestionFormSet
    template_name = "induction/question_bulk_form.html"
    success_url = reverse_lazy("induction:question_list")
    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["formset"] = ctx["form"]
        return ctx
    def save_form(self, formset):
        count = 0
        saved = []
        with transaction.atomic():
            for form in formset:
                if form.has_changed():
                    saved.append(form.save(user=self.request.user))
                    count += 1
        self.success_message = f"{count} question(s) added."
        return saved
    def get_errors(self, formset):
        return {
            "forms": [form.errors.get_json_data() for form in formset.forms],
            "non_form": formset.non_form_errors(),
        }

class QuestionUpdateView(InductionLoginMixin, AjaxFormMixin, UpdateView):
    permission_code = "ACCESS_INDUCTION_QUE"
    model = InductionQuestion
    form_class = QuestionForm
    template_name = "induction/question_form.html"
    context_object_name = "question"
    success_url = reverse_lazy("induction:question_list")
    success_message = "Question updated."

class QuestionDetailView(InductionLoginMixin, DetailView):
    permission_code = "ACCESS_INDUCTION_QUE"
    queryset = InductionQuestion.objects.prefetch_related("options")
    template_name = "induction/question_detail.html"
    context_object_name = "question"

class QuestionDeleteView(SafeDeleteView):
    permission_code = "ACCESS_INDUCTION_QUE"
    model = InductionQuestion
    success_url = reverse_lazy("induction:question_list")
    success_message = "Question deleted."
    protected_message = (
        "This question is used in a questionnaire. "
        "Remove it from the questionnaire or make it inactive."
    )

# =====================================================================
# 3. INDUCTION VIDEOS
# =====================================================================
class VideoListView(InductionLoginMixin, ListView):
    permission_code = "ACCESS_INDUCTION_VIDEO"
    model = InductionVideo
    template_name = "induction/video_list.html"
    paginate_by = 10
    def get_queryset(self):
        qs = InductionVideo.objects.select_related("language")
        self.q = self.request.GET.get("q", "").strip()
        if self.q:
            qs = qs.filter(
                Q(language__name__icontains=self.q)
                | Q(language__code__icontains=self.q)
                | Q(file_name__icontains=self.q)
            )
        return qs
    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        all_videos = InductionVideo.objects.all()
        total_count = all_videos.count()
        language_count = all_videos.values("language_id").distinct().count()
        total_bytes = all_videos.aggregate(s=Sum("file_size"))["s"] or 0
        total_size_mb = round(total_bytes / 1048576, 1)
        active_lang_ids = list(portal_languages().values_list("id", flat=True))
        with_video_ids = set(all_videos.values_list("language_id", flat=True))
        missing_count = sum(
            1 for language_id in active_lang_ids if language_id not in with_video_ids
        )
        ctx.update(
            {
                "page": ctx["page_obj"],
                "q": self.q,
                "form": InductionVideoForm(),
                "languages": portal_languages(),
                "used_language_ids": list(with_video_ids),
                "total_count": total_count,
                "language_count": language_count,
                "total_size": total_size_mb,
                "missing_count": missing_count,
            }
        )
        return ctx
    
class VideoCreateView(InductionLoginMixin, AjaxFormMixin, CreateView):
    permission_code = "ACCESS_INDUCTION_VIDEO"
    model = InductionVideo
    form_class = InductionVideoForm
    template_name = "induction/video_form.html"
    context_object_name = "video"
    success_url = reverse_lazy("induction:video_list")
    success_message = "Video uploaded."


class VideoUpdateView(InductionLoginMixin, AjaxFormMixin, UpdateView):
    permission_code = "ACCESS_INDUCTION_VIDEO"
    model = InductionVideo
    form_class = InductionVideoForm
    template_name = "induction/video_form.html"
    context_object_name = "video"
    success_url = reverse_lazy("induction:video_list")
    success_message = "Video updated."


class VideoDeleteView(SafeDeleteView):

    permission_code = "ACCESS_INDUCTION_VIDEO"
    model = InductionVideo
    success_url = reverse_lazy("induction:video_list")
    success_message = "Video deleted."

    def delete_object(self, video):
        if video.file:
            video.file.delete(save=False)

        video.delete()


# =====================================================================
# 4. ASSIGN QUESTIONS
# =====================================================================
class AssignListView(InductionLoginMixin, ListView):
    permission_code = "VIEW_ASSIGN_QUE"
    model = Questionnaire
    template_name = "induction/assign_list.html"
    paginate_by = 10
    def get_queryset(self):
        qs = (
            Questionnaire.objects.filter(
                plant_links__plant__in=get_induction_accessible_plants(
                    self.request.user
                )
            )
            .prefetch_related("plant_links__plant", "items")
            .annotate(question_count=Count("items", distinct=True))
        )
        self.q = self.request.GET.get("q", "").strip()
        self.status = self.request.GET.get("status", "")
        if self.q:
            qs = qs.filter(plant_links__plant__name__icontains=self.q).distinct()
        if self.status == "active":
            qs = qs.filter(is_active=True)
        elif self.status == "inactive":
            qs = qs.filter(is_active=False)
        return qs
    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        all_q = Questionnaire.objects.filter(
            plant_links__plant__in=get_induction_accessible_plants(self.request.user)
        ).distinct()
        total_q = all_q.count()
        active_q = all_q.filter(is_active=True).count()
        total_questions = (
            QuestionnaireQuestion.objects.filter(questionnaire__in=all_q)
            .values("question_id")
            .distinct()
            .count()
        )
        covered_plants = (
            all_q.filter(plant_links__isnull=False)
            .values("plant_links__plant_id")
            .distinct()
            .count()
        )
        qr_form = QRDownloadForm()
        if "plant" in qr_form.fields:
            qr_form.fields["plant"].queryset = get_induction_accessible_plants(
                self.request.user
            )
        ctx.update(
            {
                "page": ctx["page_obj"],
                "q": self.q,
                "status": self.status,
                "qr_form": qr_form,
                "total_q": total_q,
                "active_count": active_q,
                "total_questions": total_questions,
                "covered_plants": covered_plants,
            }
        )
        return ctx
class AssignFormMixin:
    """
    Questionnaire assignment form.
    Plant selection is restricted to accessible plants.
    """
    template_name = "induction/assign_form.html"
    partial_template_name = "induction/assign_form.html"
    def get_template_names(self):
        return [
            self.partial_template_name
            if _is_ajax(self.request)
            else self.template_name
        ]
    def get_form(self, form_class=None):
        form = super().get_form(form_class)

        if "plants" in form.fields:
            form.fields["plants"].queryset = get_induction_accessible_plants(
                self.request.user
            )
        return form
    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        form = ctx["form"]
        if "questions" not in form.fields:
            ctx["question_rows"] = []
            ctx["existing_order"] = []
            ctx["existing_marks"] = {}
            ctx["questionnaire"] = getattr(self, "object", None)
            return ctx
        val = form["questions"].value()
        selected = {str(value) for value in val} if val else set()
        queryset = form.fields["questions"].queryset.prefetch_related("options")
        ctx["question_rows"] = [
            {
                "id": question.id,
                "code": question.code,
                "text": question.question_text,
                "options": len(question.options.all()),
                "selected": str(question.id) in selected,
            }
            for question in queryset
        ]
        questionnaire = getattr(self, "object", None)
        ctx["questionnaire"] = questionnaire
        items = []
        if questionnaire is not None and questionnaire.pk:
            items = list(questionnaire.items.order_by("sequence_no"))
        ctx["existing_order"] = [item.question_id for item in items]
        ctx["existing_marks"] = {
            str(item.question_id): float(item.marks) for item in items
        }
        return ctx

class AssignCreateView(InductionLoginMixin, AssignFormMixin, AjaxFormMixin, CreateView):
    permission_code = "ADD/EDIT_ASSIGN_QUE"
    model = Questionnaire
    form_class = QuestionnaireForm
    template_name = "induction/assign_form.html"
    context_object_name = "questionnaire"
    success_url = reverse_lazy("induction:assign_list")
    success_message = "Questionnaire assigned."

    def form_valid(self, form):
        plants = form.cleaned_data.get("plants") or []
        questions = form.cleaned_data.get("questions") or []

        plant_ids = [p.id for p in plants]
        question_ids = [q.id for q in questions]

        dupes = _duplicate_question_assignments(plant_ids, question_ids)
        if dupes:
            dup_names = list(
                InductionQuestion.objects.filter(id__in=dupes)
                .values_list("question_text", flat=True)
            )
            msg = (
                "These question(s) are already assigned to an active questionnaire "
                f"for the selected plant(s): {', '.join(dup_names[:5])}"
                + (" …" if len(dup_names) > 5 else "")
            )
            form.add_error("questions", msg)
            if _is_ajax(self.request):
                return JsonResponse(
                    {"ok": False, "errors": form.errors.get_json_data()},
                    status=400,
                )
            messages.error(self.request, msg)
            return self.form_invalid(form)

        return super().form_valid(form)

class AssignUpdateView(InductionLoginMixin, AssignFormMixin, AjaxFormMixin, UpdateView):
    permission_code = "ADD/EDIT_ASSIGN_QUE"
    model = Questionnaire
    form_class = QuestionnaireForm
    template_name = "induction/assign_form.html"
    context_object_name = "questionnaire"
    success_url = reverse_lazy("induction:assign_list")
    success_message = "Questionnaire updated."

    def get_queryset(self):
        return Questionnaire.objects.filter(
            plant_links__plant__in=get_induction_accessible_plants(self.request.user)
        ).distinct()

    def form_valid(self, form):
        plants = form.cleaned_data.get("plants") or []
        questions = form.cleaned_data.get("questions") or []

        plant_ids = [p.id for p in plants]
        question_ids = [q.id for q in questions]

        dupes = _duplicate_question_assignments(
            plant_ids,
            question_ids,
            exclude_questionnaire_id=self.object.pk,
        )
        if dupes:
            dup_names = list(
                InductionQuestion.objects.filter(id__in=dupes)
                .values_list("question_text", flat=True)
            )
            msg = (
                "These question(s) are already assigned to another active "
                f"questionnaire for the selected plant(s): {', '.join(dup_names[:5])}"
                + (" …" if len(dup_names) > 5 else "")
            )
            form.add_error("questions", msg)
            if _is_ajax(self.request):
                return JsonResponse(
                    {"ok": False, "errors": form.errors.get_json_data()},
                    status=400,
                )
            messages.error(self.request, msg)
            return self.form_invalid(form)

        return super().form_valid(form)

class AssignDetailView(InductionLoginMixin, DetailView):
    permission_code = "VIEW_ASSIGN_QUE"
    template_name = "induction/assign_detail.html"
    context_object_name = "questionnaire"
    def get_queryset(self):
        return (
            Questionnaire.objects.filter(
                plant_links__plant__in=get_induction_accessible_plants(
                    self.request.user
                )
            )
            .prefetch_related("plant_links__plant")
            .distinct()
        )
    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        items = list(
            self.object.items.select_related("question").prefetch_related(
                "question__options"
            )
        )
        ctx.update(
            {
                "items": items,
                "plants": [link.plant for link in self.object.plant_links.all()],
                "total_marks": sum(item.marks for item in items),
            }
        )
        return ctx

class AssignDeleteView(SafeDeleteView):
    permission_code = "ADD/EDIT_ASSIGN_QUE"
    model = Questionnaire
    success_url = reverse_lazy("induction:assign_list")
    success_message = "Questionnaire deleted."
    def get_queryset(self):
        return Questionnaire.objects.filter(
            plant_links__plant__in=get_induction_accessible_plants(self.request.user)
        ).distinct()
    def on_protected(self, questionnaire):
        questionnaire.deactivate()
        messages.warning(
            self.request,
            "It has submitted attempts, so it was made inactive "
            "and its plants were released.",
        )



def induction_email_config(request, plant_id):

    # Check login
    if not request.user.is_authenticated:
        return redirect("login")

    # Check permission
    if not request.user.has_permission("ADD/EDIT_ASSIGN_QUE"):
        raise PermissionDenied(
            "You do not have permission to manage email configuration."
        )

    # Get accessible plant
    plant = get_object_or_404(
        get_induction_accessible_plants(request.user),
        pk=plant_id
    )

    # One configuration per plant
    config, created = InductionEmailConfig.objects.get_or_create(
        plant=plant,
        defaults={
            "created_by": request.user
        }
    )

    if request.method == "POST":

        form = InductionEmailConfigForm(
            request.POST,
            instance=config,
            plant=plant
        )

        if form.is_valid():

            saved_config = form.save(commit=False)

            if created:
                saved_config.created_by = request.user

            saved_config.save()
            form.save_m2m()

            return JsonResponse({
                "ok": True,
                "message": "Email configuration saved successfully."
            })

        return JsonResponse({
            "ok": False,
            "errors": form.errors.get_json_data()
        }, status=400)

    form = InductionEmailConfigForm(
        instance=config,
        plant=plant
    )

    return render(
        request,
        "induction/email_config_form.html",
        {
            "form": form,
            "plant": plant,
            "config": config,
        }
    )




@login_required
def induction_email_config_users(request, plant_id):

    if not request.user.has_permission("ADD/EDIT_ASSIGN_QUE"):
        raise PermissionDenied(
            "You do not have permission to view email recipients."
        )

    plant = get_object_or_404(
        get_induction_accessible_plants(request.user),
        pk=plant_id
    )

    department_ids = request.GET.getlist("departments")
    role_ids = request.GET.getlist("roles")

    # Both filters are required
    if not department_ids or not role_ids:
        return JsonResponse({"users": []})

    User = get_user_model()

    users = User.objects.filter(
        is_active=True,
        is_active_employee=True,
    ).filter(
        Q(plant=plant) |
        Q(assigned_plants=plant)
    ).filter(
        department_id__in=department_ids,
        role_id__in=role_ids,
    ).distinct().order_by(
        "first_name",
        "last_name"
    )

    user_data = []

    for user in users:
        if not user.email or not user.email.strip():
            continue

        user_data.append({
            "id": user.pk,
            "name": user.get_full_name() or user.username,
            "department": (
                str(user.department)
                if user.department else "N/A"
            ),
            "role": (
                str(user.role)
                if user.role else "N/A"
            ),
            "email": user.email,
        })

    return JsonResponse({
        "users": user_data
    })

# =====================================================================
# QR CODE AND POSTER
# =====================================================================

POSTER_SIZE = (1200, 1280)
def _active_qr(plant, user, ensure=True):
    """
    Return the active QR for a plant.
    Creation is opt-in via ensure=True. GET views that should not mutate
    state pass ensure=False and receive None instead of creating rows.
    """
    qr = PlantQRCode.objects.filter(plant=plant, is_active=True).first()
    if qr or not ensure:
        return qr
    return PlantQRCode.objects.create(plant=plant, generated_by=user)


POSTER_ASSETS = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "poster_assets",
)



def _get_chrome_path():
    """
    Detect Chrome/Chromium executable on Windows and Linux.
    """

    if platform.system() == "Windows":
        candidates = [
            shutil.which("chrome"),
            shutil.which("chromium"),
            os.path.join(
                os.environ.get("PROGRAMFILES", ""),
                "Google", "Chrome", "Application", "chrome.exe"
            ),
            os.path.join(
                os.environ.get("PROGRAMFILES(X86)", ""),
                "Google", "Chrome", "Application", "chrome.exe"
            ),
            os.path.join(
                os.environ.get("LOCALAPPDATA", ""),
                "Google", "Chrome", "Application", "chrome.exe"
            ),
        ]

    else:
        candidates = [
            "/snap/bin/chromium",
            "/usr/bin/chromium",
            "/usr/bin/chromium-browser",
            "/usr/bin/google-chrome",
        ]

    for path in candidates:
        if path and os.path.isfile(path):
            return path

    raise FileNotFoundError(
        "Chrome/Chromium executable not found. "
        "Please install Chrome or Chromium."
    )


def _asset_data_uri(filename, size=None, fit="cover"):
    path = os.path.join(POSTER_ASSETS, filename)
    if not os.path.exists(path):
        path = finders.find("images/" + filename)
    if not path or not os.path.exists(path):
        raise FileNotFoundError(
            f"Poster image missing: {filename} (put it in {POSTER_ASSETS})"
        )
    if size:
        from PIL import Image, ImageOps
        resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS")
        img = Image.open(path)
        if fit == "cover":
            img = ImageOps.fit(img.convert("RGB"), size, resample)
            fmt, mime = "JPEG", "image/jpeg"
        else:
            img = img.convert("RGBA")
            img.thumbnail(size, resample)
            fmt, mime = "PNG", "image/png"
        buf = io.BytesIO()
        img.save(buf, fmt, **({"quality": 95} if fmt == "JPEG" else {}))
        return f"data:{mime};base64," + base64.b64encode(buf.getvalue()).decode()
    mime = mimetypes.guess_type(path)[0] or "image/png"
    with open(path, "rb") as file:
        return f"data:{mime};base64," + base64.b64encode(file.read()).decode()


def _build_poster_png(request, plant):
    qr_record = _active_qr(plant, request.user)
    portal_url = request.build_absolute_uri(
        reverse("induction:portal", args=[qr_record.token])
    )
    qr = qrcode.QRCode(
        error_correction=qrcode.constants.ERROR_CORRECT_Q,
        box_size=20,
        border=2,
    )
    qr.add_data(portal_url)
    qr.make(fit=True)
    buf = io.BytesIO()
    qr.make_image(fill_color="#112d4e", back_color="white").save(buf, format="PNG")
    qr_data_uri = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    html = get_template("induction/qr_poster.html").render(
        {
            "plant": plant,
            "qr_data_uri": qr_data_uri,
            "building_image_url": _asset_data_uri(
                "everest-building.jpeg", size=(1000, 760), fit="cover"
            ),
        }
    )
    
    # Platform-specific temporary directory
    temp_root = None

    if platform.system() == "Linux":
        temp_root = "/home/ubuntu/chrome-test"
        os.makedirs(temp_root, exist_ok=True)

    with tempfile.TemporaryDirectory(dir=temp_root) as tmp:

        chrome_path = _get_chrome_path()

        _log.info("Using browser executable: %s", chrome_path)

        # hti = Html2Image(
        #     browser="chrome",
        #     browser_executable=chrome_path,
        #     output_path=tmp,
        #     custom_flags=[
        #         "--hide-scrollbars",
        #         "--no-sandbox",
        #         "--disable-gpu",
        #         "--disable-dev-shm-usage",
        #     ],
        #     disable_logging=False,
        # )

        hti = Html2Image(
            browser_executable="/usr/bin/google-chrome",
            output_path=tmp,
            size=(1200, 1600),
            custom_flags=[
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
            ],
        )

        generated_files = hti.screenshot(
            html_str=html,
            size=POSTER_SIZE,
            save_as="poster.png",
        )

        output_file = os.path.join(tmp, "poster.png")

        if not os.path.isfile(output_file):
            _log.error(
                "Poster PNG not found. Plant=%s, Directory=%s, Generated=%s",
                plant.id,
                os.listdir(tmp),
                generated_files,
            )
            raise FileNotFoundError(
                f"Poster PNG generation failed for plant {plant.id}"
            )

        with open(output_file, "rb") as file:
            png = file.read()

    qr_record.last_downloaded_at = timezone.now()
    qr_record.save(update_fields=["last_downloaded_at"])
    return png


class QRInfoView(InductionLoginMixin, View):
    permission_code = "ADD/EDIT_ASSIGN_QUE"
    http_method_names = ["get"]
    def get(self, request):
        form = QRDownloadForm(request.GET)
        if "plant" in form.fields:
            form.fields["plant"].queryset = get_induction_accessible_plants(
                request.user
            )
        if not form.is_valid():
            return JsonResponse(
                {"ok": False, "errors": form.errors.get_json_data()}, status=400
            )
        plant = form.cleaned_data["plant"]
        ensure = request.GET.get("ensure") == "1"
        qr = _active_qr(plant, request.user, ensure=ensure)
        questionnaire = _plant_questionnaire(plant)
        return JsonResponse(
            {
                "ok": True,
                "plant": plant.name,
                "assigned": bool(questionnaire),
                "questions": (questionnaire.items.count() if questionnaire else 0),
                "portal_url": (
                    request.build_absolute_uri(
                        reverse("induction:portal", args=[qr.token])
                    )
                    if qr
                    else None
                ),
                "image_url": (
                    reverse("induction:qr_image", args=[plant.pk]) if qr else None
                ),
            }
        )
class QRImageView(InductionLoginMixin, View):
    permission_code = "ADD/EDIT_ASSIGN_QUE"
    http_method_names = ["get"]
    def get(self, request, plant_id):
        plant = get_object_or_404(
            get_induction_accessible_plants(request.user), pk=plant_id
        )
        qr = _active_qr(plant, request.user)
        url = request.build_absolute_uri(reverse("induction:portal", args=[qr.token]))
        buf = io.BytesIO()
        qrcode.make(url, box_size=10, border=2).save(buf, "PNG")
        response = HttpResponse(buf.getvalue(), content_type="image/png")
        if request.GET.get("download"):
            qr.last_downloaded_at = timezone.now()
            qr.save(update_fields=["last_downloaded_at"])
            filename = f"QR-{slugify(plant.name)}.png"
            response["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response


class QRPosterDownloadView(InductionLoginMixin, View):
    permission_code = "ADD/EDIT_ASSIGN_QUE"
    http_method_names = ["get"]
    def get(self, request, plant_id):
        plant = get_object_or_404(
            get_induction_accessible_plants(request.user), pk=plant_id
        )
        try:
            png = _build_poster_png(request, plant)
        except Exception:
            _log.exception("QR poster generation failed for plant=%s", plant.pk)
            return HttpResponse(
                "Poster generation failed. Please try again or contact support.",
                status=500,
            )
        response = HttpResponse(png, content_type="image/png")
        response["Content-Disposition"] = (
            f'attachment; filename="Induction-Poster-{slugify(plant.name)}.png"'
        )
        return response


class QRPosterZipView(InductionLoginMixin, View):
    permission_code = "ADD/EDIT_ASSIGN_QUE"
    http_method_names = ["get"]
    MAX_PLANTS_PER_ZIP = 50
    def get(self, request):
        accessible_plants = get_induction_accessible_plants(request.user).order_by(
            "name"
        )
        raw_ids = [value for value in request.GET.get("plants", "").split(",") if value]
        if raw_ids:
            selected_ids = validate_user_plants(request.user, raw_ids)
            plants = accessible_plants.filter(pk__in=selected_ids)
        else:
            plants = accessible_plants
        plants = list(plants[: self.MAX_PLANTS_PER_ZIP])
        zbuf = io.BytesIO()
        try:
            with zipfile.ZipFile(zbuf, "w", zipfile.ZIP_DEFLATED) as zf:
                for plant in plants:
                    zf.writestr(
                        f"Induction-Poster-{slugify(plant.name)}.png",
                        _build_poster_png(request, plant),
                    )
        except Exception:
            _log.exception("QR poster ZIP generation failed")
            return HttpResponse(
                "Poster generation failed. Please try again or contact support.",
                status=500,
            )
        response = HttpResponse(zbuf.getvalue(), content_type="application/zip")
        suffix = "Selected" if raw_ids else "All"
        response["Content-Disposition"] = (
            f'attachment; filename="Induction-Posters-{suffix}-Plants.zip"'
        )
        return response

# =====================================================================
# 5. SCORECARD
# =====================================================================
def _person_key(attempt):
    ident = (
        attempt.participant_mobile
        or attempt.employee_id
        or attempt.contractor_id
        or (attempt.participant_name or "").strip().lower()
    )
    company = (
        (attempt.visitor_company or attempt.contractor_company or "").strip().lower()
    )
    return (
        attempt.plant_id,
        attempt.user_category_id,
        ident,
        company,
    )


def _same_person_q(attempt):
    if attempt.participant_mobile:
        return Q(participant_mobile=attempt.participant_mobile)

    if attempt.employee_id:
        return Q(employee_id=attempt.employee_id)

    if attempt.contractor_id:
        return Q(contractor_id=attempt.contractor_id)

    if (attempt.participant_name or "").strip():
        return Q(participant_name__iexact=attempt.participant_name)

    # No usable identity - match nothing instead of every blank-name row.
    return Q(pk__in=[])


class ScorecardRowsMixin:
    """
    One row per participant - latest submitted attempt.
    All results are restricted to accessible plants.
    """
    def get_queryset(self):
        g = self.request.GET
        qs = (
            InductionAttempt.objects.filter(
                status="SUBMITTED",
                plant__in=get_induction_accessible_plants(self.request.user),
            )
            .select_related("plant", "user_category", "language")
            .order_by("-submitted_at")
        )
        plant_ids = [i for i in g.getlist("plant") if i.isdigit()]
        category_ids = [i for i in g.getlist("category") if i.isdigit()]
        if category_ids:
            qs = qs.filter(user_category_id__in=category_ids)
        if plant_ids:
            qs = qs.filter(plant_id__in=plant_ids)
        single = parse_date(g.get("date") or "")
        d_from = parse_date(g.get("date_from") or "")
        d_to = parse_date(g.get("date_to") or "")
        if single and not (d_from or d_to):
            qs = qs.filter(submitted_at__date=single)
        elif d_from or d_to:
            if d_from:
                qs = qs.filter(submitted_at__date__gte=d_from)
            if d_to:
                qs = qs.filter(submitted_at__date__lte=d_to)
        q = g.get("q", "").strip()
        if q:
            qs = qs.filter(
                Q(participant_name__icontains=q)
                | Q(participant_mobile__icontains=q)
                | Q(employee_id__icontains=q)
                | Q(contractor_id__icontains=q)
                | Q(visitor_company__icontains=q)
                | Q(contractor_company__icontains=q)
            )
        return qs
    def get_rows(self):
        people = {}
        for attempt in self.get_queryset():
            key = _person_key(attempt)
            if key in people:
                people[key]["attempt_count"] += 1
                continue
            people[key] = {
                "id": attempt.pk,
                "name": attempt.participant_name or "—",
                "mobile": attempt.participant_mobile or "",
                "employee_id": attempt.employee_id or "",
                "contractor_id": attempt.contractor_id or "",
                "company": (
                    attempt.visitor_company or attempt.contractor_company or ""
                ),
                "category": (
                    attempt.user_category.name if attempt.user_category_id else ""
                ),
                "language": (attempt.language.name if attempt.language_id else ""),
                "plant": (attempt.plant.name if attempt.plant_id else ""),
                "score": attempt.score_percentage,
                "result": attempt.result,
                "attempt_no": attempt.attempt_no,
                "attempt_count": 1,
                "submitted_at": attempt.submitted_at,
            }
        rows = list(people.values())
        result = self.request.GET.get("result")
        if result in ("PASS", "FAIL"):
            rows = [row for row in rows if row["result"] == result]
        return rows


class ScorecardListView(InductionLoginMixin, ScorecardRowsMixin, TemplateView):
    permission_code = "ACCESS_INDUCTION"
    template_name = "induction/scorecard_list.html"
    PER_PAGE = 20                      # 20 rows per page

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        rows = self.get_rows()

        # Stats should reflect ALL filtered rows, not just the current page
        total = len(rows)
        passed = sum(1 for row in rows if row["result"] == "PASS")

        # -------- paginate: 20 per page --------
        paginator = Paginator(rows, self.PER_PAGE)
        page_number = self.request.GET.get("page") or 1
        page_obj = paginator.get_page(page_number)     # handles invalid/out-of-range safely

        g = self.request.GET
        selected_plant_ids = [int(i) for i in g.getlist("plant") if i.isdigit()]
        selected_category_ids = [int(i) for i in g.getlist("category") if i.isdigit()]
        accessible_plants = get_induction_accessible_plants(self.request.user)

        ctx.update(
            {
                # rows shown on this page (1..20, then 21..40, ...)
                "rows": page_obj.object_list,
                "page_obj": page_obj,

                "categories": UserCategory.objects.filter(is_active=True),
                "plants": accessible_plants,
                "selected_plants": selected_plant_ids,
                "selected_categories": selected_category_ids,
                "selected_plant_objs": accessible_plants.filter(id__in=selected_plant_ids),
                "selected_category_objs": UserCategory.objects.filter(id__in=selected_category_ids),
                "filters": g,
                "stats": {
                    "total": total,
                    "passed": passed,
                    "failed": total - passed,
                    "rate": (round(passed / total * 100) if total else 0),
                },
            }
        )
        return ctx


class ScorecardDetailView(InductionLoginMixin, TemplateView):
    permission_code = "ACCESS_INDUCTION"
    template_name = "induction/scorecard_detail.html"
    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        accessible_plants = get_induction_accessible_plants(self.request.user)
        latest = get_object_or_404(
            InductionAttempt.objects.filter(
                plant__in=accessible_plants, status="SUBMITTED"
            ).select_related("plant", "user_category", "language"),
            pk=self.kwargs["pk"],
        )
        newest_first = self.request.GET.get("order", "desc") != "asc"
        attempts_qs = (
            InductionAttempt.objects.filter(
                status="SUBMITTED",
                plant_id=latest.plant_id,
                user_category_id=latest.user_category_id,
            )
            .filter(_same_person_q(latest))
            .select_related("language")
        )
        attempts = list(
            attempts_qs.order_by(
                *(("-submitted_at", "-id") if newest_first else ("submitted_at", "id"))
            )
        )
        latest_attempt = (
            max(attempts, key=lambda attempt: (attempt.submitted_at, attempt.pk))
            if attempts
            else latest
        )
        answers = (
            InductionAttemptAnswer.objects.filter(attempt__in=attempts)
            .select_related("question", "selected_option")
            .prefetch_related("question__options")
            .order_by("attempt_id", "sequence_no")
        )
        by_attempt = {}
        for answer in answers:
            correct = next(
                (
                    option
                    for option in answer.question.options.all()
                    if option.is_correct
                ),
                None,
            )
            is_ok = bool(
                answer.selected_option_id and answer.selected_option.is_correct
            )
            by_attempt.setdefault(answer.attempt_id, []).append(
                {
                    "no": answer.sequence_no,
                    "question": answer.question.question_text,
                    "selected": (
                        answer.selected_option.option_text
                        if answer.selected_option_id
                        else ""
                    ),
                    "correct": (correct.option_text if correct else ""),
                    "is_ok": is_ok,
                    "marks": answer.max_marks if is_ok else 0,
                    "max": answer.max_marks,
                }
            )
        ctx.update(
            {
                "person": latest,
                "latest_attempt": latest_attempt,
                "order": "desc" if newest_first else "asc",
                "attempts": [
                    {
                        "attempt": attempt,
                        "answers": by_attempt.get(attempt.id, []),
                        "right": sum(
                            1
                            for item in by_attempt.get(attempt.id, [])
                            if item["is_ok"]
                        ),
                    }
                    for attempt in attempts
                ],
            }
        )
        return ctx


class ScorecardExportView(InductionLoginMixin, ScorecardRowsMixin, View):
    permission_code = "ACCESS_INDUCTION"
    http_method_names = ["get"]
    def get(self, request):
        wb = Workbook()
        ws = wb.active
        ws.title = "Participants"
        headers = [
            "Participant",
            "Mobile",
            "Employee ID",
            "Contractor ID",
            "Company",
            "Category",
            "Language",
            "Plant",
            "Score %",
            "Result",
            "Attempt",
            "Submitted",
        ]
        ws.append(headers)
        for col in range(1, len(headers) + 1):
            cell = ws.cell(row=1, column=col)
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="0F7F6F")
            cell.alignment = Alignment(horizontal="center")
        for row in self.get_rows():
            last = row["submitted_at"]
            ws.append(
                [
                    row["name"],
                    row["mobile"],
                    row["employee_id"],
                    row["contractor_id"],
                    row["company"],
                    row["category"],
                    row["language"],
                    row["plant"],
                    (f"{row['score']}%" if row["score"] is not None else ""),
                    ("Passed" if row["result"] == "PASS" else "Failed"),
                    row["attempt_no"],
                    (
                        timezone.localtime(last).strftime("%d %b %Y %H:%M")
                        if last
                        else ""
                    ),
                ]
            )
        widths = [22, 15, 15, 15, 22, 16, 16, 22, 10, 10, 10, 20]
        for index, width in enumerate(widths, start=1):
            ws.column_dimensions[get_column_letter(index)].width = width
        response = HttpResponse(
            content_type=(
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            )
        )
        response["Content-Disposition"] = 'attachment; filename="scorecard.xlsx"'
        wb.save(response)
        return response


# =====================================================================
# 6. PUBLIC QR PORTAL
# =====================================================================

PORTAL_LANG_CODES = [
    "en", "as", "bn", "gu", "hi", "kn", "ks", "kok", "mai", "ml",
    "mni", "mr", "ne", "or", "pa", "sa", "sat", "sd", "ta", "te", "ur",
]

_LANG_ALIASES = {
    "en": ["en", "eng"],
    "as": ["as", "asm"],
    "bn": ["bn", "ben"],
    "gu": ["gu", "guj"],
    "hi": ["hi", "hin"],
    "kn": ["kn", "kan"],
    "ks": ["ks", "kas"],
    "kok": ["kok", "gom"],
    "gom": ["gom", "kok"],
    "mai": ["mai"],
    "ml": ["ml", "mal"],
    "mni": ["mni", "mni-mtei", "mni_mtei"],
    "mni-mtei": ["mni-mtei", "mni"],
    "mr": ["mr", "mar"],
    "ne": ["ne", "nep"],
    "or": ["or", "ori", "ory", "od", "odi"],
    "pa": ["pa", "pan"],
    "sa": ["sa", "san"],
    "sat": ["sat"],
    "sd": ["sd", "snd"],
    "ta": ["ta", "tam"],
    "te": ["te", "tel"],
    "ur": ["ur", "urd"],
}

_LANG_NAMES = {
    "en": ["english"],
    "as": ["assamese", "অসমীয়া"],
    "bn": ["bengali", "bangla", "বাংলা"],
    "gu": ["gujarati", "ગુજરાતી"],
    "hi": ["hindi", "हिन्दी", "हिंदी"],
    "kn": ["kannada", "ಕನ್ನಡ"],
    "ks": ["kashmiri"],
    "kok": ["konkani", "कोंकणी"],
    "mai": ["maithili", "मैथिली"],
    "ml": ["malayalam", "മലയാളം"],
    "mni": ["manipuri", "meitei", "মণিপুরী"],
    "mr": ["marathi", "मराठी"],
    "ne": ["nepali", "नेपाली"],
    "or": ["odia", "oriya", "ଓଡ଼ିଆ"],
    "pa": ["punjabi", "ਪੰਜਾਬੀ"],
    "sa": ["sanskrit", "संस्कृत"],
    "sat": ["santali", "santhali", "ᱥᱟᱱᱛᱟᱲᱤ"],
    "sd": ["sindhi", "سنڌي"],
    "ta": ["tamil", "தமிழ்"],
    "te": ["telugu", "తెలుగు"],
    "ur": ["urdu", "اردو"],
}


def _resolve_language(code, active_only=True):
    code = (code or "").strip().lower()
    if not code:
        return None
    qs = Language.objects.all()
    if active_only:
        qs = qs.filter(is_active=True)
    for candidate in _LANG_ALIASES.get(code, [code]):
        obj = (
            qs.filter(code__iexact=candidate).first()
            or qs.filter(code__istartswith=candidate + "-").first()
            or qs.filter(code__istartswith=candidate + "_").first()
        )
        if obj:
            return obj
    for name in _LANG_NAMES.get(code, []):
        obj = qs.filter(name__icontains=name).first()
        if obj:
            return obj
    return None


def _get_language(code):
    active = Language.objects.filter(is_active=True)

    return (
        _resolve_language(code)
        or active.filter(code__istartswith="en").first()
        or active.first()
        or Language.objects.filter(code__istartswith="en").first()
        or Language.objects.first()
    )


def _portal_language_choices():
    with_video = set(
        InductionVideo.objects.values_list("language_id", flat=True)
    )
    out = []
    for code in PORTAL_LANG_CODES:
        language = _resolve_language(code)
        if language and language.id in with_video:
            out.append({"id": language.id, "code": code, "name": language.name})
    return out


def _pick_video(language):
    if not language:
        return (
            InductionVideo.objects.select_related("language")
            .order_by("language_id")
            .first()
        )
    video = (
        InductionVideo.objects.select_related("language")
        .filter(language=language)
        .first()
    )
    if video:
        return video
    return (
        InductionVideo.objects.select_related("language")
        .filter(language__code__iexact="en")
        .first()
        or InductionVideo.objects.select_related("language")
        .order_by("language_id")
        .first()
    )

def _translate(obj, language, field):
    default = getattr(obj, field, "") or ""
    if language is None:
        return default
    for translation in obj.translations.all():
        if translation.language_id == language.id:
            return getattr(translation, field, default) or default
    return default

def _categories(language):
    qs = (
        UserCategory.objects.filter(is_active=True)
        .prefetch_related("translations")
        .order_by("id")
    )
    out = []
    for category in qs:
        slug = (category.slug or "").lower().strip()
        if not slug:
            _log.warning("UserCategory pk=%s has empty slug; skipped", category.pk)
            continue
        fields = PARTICIPANT_FIELDS.get(slug)
        if fields is None:
            _log.warning(
                "No PARTICIPANT_FIELDS entry for slug=%r (UserCategory pk=%s). "
                "Known keys: %s",
                slug,
                category.pk,
                list(PARTICIPANT_FIELDS),
            )
            fields = []
        name = _translate(category, language, "name") if language else category.name
        out.append(
            {
                "id": category.id,
                "slug": slug,
                "name": name or category.name,
                "fields": [
                    {"name": fname, "label": flabel, "required": freq}
                    for fname, flabel, freq in fields
                ],
            }
        )

    if not out:
        _log.error(
            "Portal served ZERO categories. UserCategory total=%s, active=%s. "
            "Run: python manage.py seed_categories",
            UserCategory.objects.count(),
            UserCategory.objects.filter(is_active=True).count(),
        )
    else:
        _log.debug(
            "Portal categories served (language=%s): %s",
            getattr(language, "code", None),
            [
                (category["slug"], category["name"], len(category["fields"]))
                for category in out
            ],
        )

    return out
class PortalTokenMixin:
    """
    Public QR token resolver. No login is required for the QR portal.
    """
    def get_qr(self):
        return get_object_or_404(
            PlantQRCode.objects.select_related("plant"),
            token=self.kwargs["token"],
            is_active=True,
        )
@method_decorator(ensure_csrf_cookie, name="dispatch")
class PortalView(PortalTokenMixin, TemplateView):
    template_name = "induction/portal.html"
    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        qr = self.get_qr()
        language = _get_language(self.request.GET.get("lang"))
        if language is None:
            ctx.update(
                {
                    "plant": qr.plant,
                    "token": self.kwargs["token"],
                    "language": None,
                    "categories": _categories(None),
                    "languages": [],
                    "ready": (_plant_questionnaire(qr.plant) is not None),
                    "google_translate_enabled": False,
                    "setup_error": (
                        "No Language rows exist in the database. "
                        'Add at least one language (e.g. code "en", '
                        'name "English", is_active=True) in Admin → '
                        "Induction → Languages, then reload this page. "
                        "Categories are shown with their default names meanwhile."
                    ),
                }
            )
            _log.error(
                "PortalView: Language table is empty for token=%s",
                self.kwargs["token"],
            )
            return ctx
        ctx.update(
            {
                "plant": qr.plant,
                "token": self.kwargs["token"],
                "language": language,
                "categories": _categories(language),
                "languages": _portal_language_choices(),
                "ready": (_plant_questionnaire(qr.plant) is not None),
                "google_translate_enabled": True,
            }
        )
        return ctx


class PortalContentView(PortalTokenMixin, View):
    http_method_names = ["get"]
    def get(self, request, token):
        plant = self.get_qr().plant
        questionnaire = _plant_questionnaire(plant)
        language = _get_language(request.GET.get("lang"))
        if language is None:
            return JsonResponse(
                {
                    "ok": False,
                    "error": "no_language",
                    "detail": (
                        "No Language rows exist in the database. "
                        "Categories and questions are shown using the default names."
                    ),
                    "plant": plant.name,
                    "language": None,
                    "categories": _categories(None),
                    "languages": [],
                    "departments": _departments(plant),
                    "video": None,
                    "questions": [],
                    "passing_percentage": (
                        str(questionnaire.passing_percentage) if questionnaire else None
                    ),
                },
                status=200,
            )
        video = _pick_video(language)
        questions = []
        if questionnaire:
            items = questionnaire.items.select_related("question").prefetch_related(
                "question__options"
            )
            for item in items:
                question = item.question
                options = [
                    {"id": option.id, "text": option.option_text}
                    for option in question.options.all()
                ]
                questions.append(
                    {
                        "id": question.id,
                        "text": question.question_text,
                        "marks": str(item.marks),
                        "options": options,
                    }
                )

        return JsonResponse(
            {
                "ok": True,
                "plant": plant.name,
                "language": language.code,
                "categories": _categories(language),
                "languages": _portal_language_choices(),
                "departments": _departments(plant),
                "video": (
                    {
                        "title": video.title,
                        "url": video.file.url,
                        "duration": video.duration_seconds,
                        "language": video.language.code,
                    }
                    if video
                    else None
                ),
                "questions": questions,
                "passing_percentage": (
                    str(questionnaire.passing_percentage) if questionnaire else None
                ),
            }
        )
        
class PortalStartView(PortalTokenMixin, View):
    http_method_names = ["post"]
    def post(self, request, token):
        qr = self.get_qr()
        questionnaire = _plant_questionnaire(qr.plant)
        if not questionnaire:
            return JsonResponse(
                {"ok": False, "error": "No questionnaire is assigned to this plant."},
                status=400,
            )
        data = _payload(request)
        form = InductionStartForm(data)
        if not form.is_valid():
            return JsonResponse(
                {"ok": False, "errors": form.errors.get_json_data()}, status=400
            )
        cleaned = form.cleaned_data
        language = _resolve_language(data.get("language_code")) or cleaned.get(
            "language"
        )
        if language is None:
            return JsonResponse(
                {"ok": False, "error": "A valid language is required."}, status=400
            )
        video = _pick_video(language)
        attempt = InductionAttempt.objects.create(
            plant=qr.plant,
            qr_code=qr,
            questionnaire=questionnaire,
            user_category=cleaned["user_category"],
            language=language,
            video=video,
            **form.participant_data(),
        )
        return JsonResponse(
            {
                "ok": True,
                "attempt_uuid": str(attempt.attempt_uuid),
                "attempt_no": attempt.attempt_no,
                "language": language.code,
            }
        )
class PortalSubmitView(PortalTokenMixin, View):
    http_method_names = ["post"]
    def post(self, request, token):
        qr = self.get_qr()
        data = _payload(request)
        attempt_uuid = data.get("attempt_uuid")
        if not attempt_uuid:
            return JsonResponse(
                {
                    "ok": False,
                    "error": (
                        "Attempt ID is missing. Please restart the assessment."
                    ),
                },
                status=400,
            )
        attempt = (
            InductionAttempt.objects.filter(
                attempt_uuid=attempt_uuid, qr_code=qr
            )
            .select_related("questionnaire")
            .first()
        )
        if not attempt:
            return JsonResponse(
                {
                    "ok": False,
                    "error": (
                        "Assessment session not found. Please restart the induction."
                    ),
                },
                status=404,
            )
        if attempt.status != "IN_PROGRESS":
            return JsonResponse(
                {
                    "ok": False,
                    "error": "This assessment has already been submitted.",
                    "already_submitted": True,
                },
                status=400,
            )
        with transaction.atomic():
            answers = data.get("answers") or {}
            InductionAttemptAnswer.objects.filter(attempt=attempt).delete()
            for item in attempt.questionnaire.items.select_related("question"):
                option = None
                selected = answers.get(str(item.question_id))
                if selected:
                    option = InductionQuestionOption.objects.filter(
                        pk=selected, question_id=item.question_id
                    ).first()
                InductionAttemptAnswer.objects.create(
                    attempt=attempt,
                    question=item.question,
                    sequence_no=item.sequence_no,
                    selected_option=option,
                    max_marks=item.marks,
                )
            used = _resolve_language(data.get("language_code"))
            if used and attempt.language_id != used.id:
                attempt.language = used
                attempt.save(update_fields=["language"])
            attempt.video_completed = bool(data.get("video_completed"))
            attempt.finalize()

            # Send notification only when the participant passes
            if attempt.result == "PASS":
                transaction.on_commit(
                    lambda attempt_id=attempt.pk:
                        send_induction_pass_email(attempt_id)
                )
        return JsonResponse(
            {
                "ok": True,
                "obtained_marks": str(attempt.obtained_marks),
                "total_marks": str(attempt.total_marks),
                "percentage": str(attempt.score_percentage),
                "passing_percentage": str(attempt.passing_percentage),
                "result": attempt.result,
                "attempt_no": attempt.attempt_no,
            }
        )

# =====================================================================
# EMPLOYEE LOOKUP
# =====================================================================
@require_GET
def portal_employee_lookup(request, token):
    """
    Employee lookup through the QR token.

    Only return employees linked to the QR plant through their
    primary plant or assigned plants.
    """
    qr = get_object_or_404(
        PlantQRCode.objects.select_related("plant"), token=token, is_active=True
    )
    emp_id = (request.GET.get("employee_id") or "").strip()
    if not emp_id:
        return JsonResponse(
            {"ok": False, "error": "employee_id is required"}, status=400
        )
    User = get_user_model()
    names = {field.name for field in User._meta.get_fields()}
    try:
        base = User.objects.filter(employee_id__iexact=emp_id)
        if "is_active_employee" in names:
            base = base.filter(is_active_employee=True)
        elif "is_active" in names:
            base = base.filter(is_active=True)
        if "department" in names and User._meta.get_field("department").is_relation:
            base = base.select_related("department")
        scope = Q()
        has_scope = False
        if "plant" in names:
            scope |= Q(plant=qr.plant)
            has_scope = True
        if "assigned_plants" in names:
            scope |= Q(assigned_plants=qr.plant)
            has_scope = True
        # No global fallback. A user must belong to this QR plant.
        user = base.filter(scope).distinct().first() if has_scope else None
    except Exception:
        _log.exception("portal_employee_lookup failed")
        return JsonResponse({"ok": True, "found": False})
    if not user:
        return JsonResponse({"ok": True, "found": False})
    department = getattr(user, "department", None)
    phone = next(
        (
            str(getattr(user, field))
            for field in ("phone", "mobile", "phone_number", "mobile_number")
            if getattr(user, field, None)
        ),
        "",
    )
    return JsonResponse(
        {
            "ok": True,
            "found": True,
            "data": {
                "participant_name": (
                    user.get_full_name() or getattr(user, "username", "")
                ),
                "participant_email": user.email or "",
                "participant_mobile": phone,
                "department": (getattr(department, "name", department) or ""),
                "employee_id": user.employee_id,
            },
        }
    )
# =====================================================================
# DEBUG PORTAL VIDEOS
# =====================================================================

@require_GET
def debug_portal_videos(request, token):
    if not settings.DEBUG:
        raise Http404()
    qr = get_object_or_404(PlantQRCode, token=token, is_active=True)
    return JsonResponse(
        {
            "plant": qr.plant.name,
            "requested_lang": request.GET.get("lang"),
            "languages_in_db": list(
                Language.objects.values("id", "code", "name", "is_active")
            ),
            "videos_in_db": [
                {
                    "id": video.id,
                    "language_id": video.language_id,
                    "language_code": video.language.code,
                    "file": video.file.name,
                }
                for video in (InductionVideo.objects.select_related("language"))
            ],
            "portal_languages": list(
                portal_languages().values("id", "code", "name")
            ),
            "portal_dropdown": _portal_language_choices(),
        }
    )