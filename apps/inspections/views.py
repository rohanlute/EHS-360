# apps/inspections/views.py

import json
import logging
from collections import defaultdict
from datetime import timedelta, datetime
import math
from apps.hazards.models import Hazard
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib import messages
from django.db.models import Q, Count, Avg, Value, F, CharField
from django.db.models.functions import Coalesce
from django.http import JsonResponse, request
from django.core.paginator import EmptyPage, Paginator
from django.template import context
from django.urls import reverse
from django.utils import timezone
from django.db import transaction
from django.views import View
from django.views.generic import TemplateView

from .models import *
from .forms import *
from .utils import generate_inspection_pdf
from apps.notifications.services import NotificationService
from apps.organizations.models import Plant, Zone, Location, SubLocation, Department

logger = logging.getLogger(__name__)

# Roles that can be assigned an inspection
ASSIGNABLE_ROLE_NAMES = ['ADMIN', 'HOD', 'PLANT HEAD', 'SAFETY MANAGER']


# ====================================
# SHARED HELPERS
# ====================================

def _user_plant_ids(user):
    """Return only explicitly assigned plant IDs."""
    return set(user.assigned_plants.values_list('id', flat=True))


def _has_all_plant_access(user):
    return bool(
        user.is_superuser or getattr(user, 'is_admin_user', False)
    )


def _plants_for_user(user, plants_qs):
    if _has_all_plant_access(user):
        return plants_qs

    return plants_qs.filter(id__in=_user_plant_ids(user))


def _parse_plant_ids(raw):
    """'1,2,x,3' -> [1, 2, 3]"""
    return [int(x) for x in (raw or '').split(',') if x.strip().isdigit()]


def _post_ids(post, key):
    """Clean list of unique integer ids from a POST getlist."""
    ids = []
    for raw in post.getlist(key):
        try:
            value = int(raw)
        except (TypeError, ValueError):
            continue
        if value not in ids:
            ids.append(value)
    return ids


def _users_for_plants(role_names, plant_ids):
    """
    Users with one of `role_names` who belong to AT LEAST ONE of `plant_ids`
    (primary plant OR any assigned plant). Admin-role users are always included
    because they have access to every plant.
    Returns the dict shape the schedule form JavaScript expects.
    """
    plant_ids = list(plant_ids)
    if not plant_ids:
        return []

    plant_filter = Q(plant_id__in=plant_ids) | Q(assigned_plants__id__in=plant_ids)
    if 'ADMIN' in role_names:
        plant_filter |= Q(role__name='ADMIN')

    users = (
        User.objects
        .filter(role__name__in=role_names, is_active=True, is_active_employee=True)
        .filter(plant_filter)
        .select_related('plant', 'role', 'department')
        .prefetch_related('assigned_plants')
        .distinct()
        .order_by('first_name', 'last_name')
    )

    selected = set(plant_ids)
    plant_names = dict(Plant.objects.filter(id__in=plant_ids).values_list('id', 'name'))

    data = []
    for u in users:
        matches = sorted(_user_plant_ids(u) & selected)
        if not matches:
            if not _has_all_plant_access(u):
                continue
            matches = [plant_ids[0]]
        group_plant_id = matches[0]  # group under the first selected plant he belongs to
        data.append({
            'id': u.id,
            'full_name': u.get_full_name(),
            'role': u.role.name if u.role else '',
            'department': u.department.name if u.department else '',
            'plant_id': group_plant_id,
            'plant_name': plant_names.get(group_plant_id, ''),
        })
    return data


def _schedule_form_context(form, selected, action='Create', title='Schedule New Inspection', **extra):
    user = extra.pop('user', None)
    context = {
        'form': form,
        'action': action,
        'title': title,
        'selected_plants': selected['plants'],
        'selected_zones': selected['zones'],
        'selected_locations': selected['locations'],
        'selected_sublocations': selected['sublocations'],
        'selected_users': selected['users'],
    }
    if user is not None:
        available_plants = _plants_for_user(
            user,
            Plant.objects.filter(is_active=True).order_by('name')
        )

        context['available_plants'] = available_plants
        context['available_plants_data'] = list(
            available_plants.values('id', 'name', 'code')
        )
    context.update(extra)
    return context


# ====================================
# DASHBOARD
# ====================================


def _build_scope_queryset(schedule_queryset, user_queryset, primary_id=None, child_model=None, child_filter=None):
    if schedule_queryset.exists():
        return schedule_queryset
    if user_queryset.exists():
        return user_queryset
    if primary_id:
        return child_model.objects.filter(pk=primary_id)
    if child_model and child_filter:
        return child_model.objects.filter(**child_filter)
    return child_model.objects.none() if child_model else schedule_queryset.none()


def _get_inspection_scope(schedule, user=None):
    plants = schedule.plants.filter(is_active=True).order_by('name').distinct()

    if user is not None:
        user_plant_ids = [
            plant.id
            for plant in user.get_all_plants()
            if getattr(plant, 'is_active', True)
        ]

        if user_plant_ids:
            plants = plants.filter(id__in=user_plant_ids)

    # =========================
    # DYNAMIC ASSIGNMENT
    # =========================

    if schedule.is_dynamic_area_assignment:

        zones = Zone.objects.filter(plant__in=plants, is_active=True).order_by('name').distinct()

        locations = Location.objects.filter(zone__in=zones, is_active=True).order_by('name').distinct()

        sublocations = SubLocation.objects.filter(location__in=locations, is_active=True).order_by('name').distinct()

    # =========================
    # FIXED ASSIGNMENT
    # =========================

    else:

        zones = schedule.zones.filter(is_active=True).order_by('name').distinct()

        locations = schedule.locations.filter(is_active=True).order_by('name').distinct()

        sublocations = schedule.sublocations.filter(is_active=True).order_by('name').distinct()

    return {
        'plants': plants,
        'zones': zones,
        'locations': locations,
        'sublocations': sublocations,
    }


def _clone_schedule_as_scheduled(source_schedule, assignment_notes=None):
    """
    Create a fresh schedule record by copying the source schedule's data while
    resetting lifecycle fields so the new record stays scheduled.
    """
    plants = list(source_schedule.plants.all())
    zones = list(source_schedule.zones.all())
    locations = list(source_schedule.locations.all())
    sublocations = list(source_schedule.sublocations.all())
    assigned_users = list(source_schedule.assigned_users.all())

    new_schedule = InspectionSchedule.objects.get(pk=source_schedule.pk)
    new_schedule.pk = None
    new_schedule.id = None
    new_schedule.schedule_code = None
    new_schedule.status = 'SCHEDULED'
    new_schedule.started_at = None
    new_schedule.closed_at = None
    new_schedule.reminder_sent = False
    new_schedule.reminder_sent_at = None

    today = timezone.now().date()
    due_offset = max((source_schedule.due_date - source_schedule.scheduled_date).days, 0)
    new_schedule.scheduled_date = today
    new_schedule.due_date = today + timedelta(days=due_offset)

    if source_schedule.scheduled_end_date:
        end_offset = max(
            (source_schedule.scheduled_end_date - source_schedule.scheduled_date).days,
            due_offset,
        )
        new_schedule.scheduled_end_date = today + timedelta(days=end_offset)

    if assignment_notes is not None:
        new_schedule.assignment_notes = assignment_notes

    # Save first so M2M fields can be restored on the new schedule instance.
    new_schedule.save()

    if new_schedule.status != 'SCHEDULED':
        InspectionSchedule.objects.filter(pk=new_schedule.pk).update(status='SCHEDULED')
        new_schedule.status = 'SCHEDULED'

    new_schedule.plants.set(plants)
    new_schedule.zones.set(zones)
    new_schedule.locations.set(locations)
    new_schedule.sublocations.set(sublocations)
    new_schedule.assigned_users.set(assigned_users)
    return new_schedule


# ====================================
# CATEGORY VIEWS
# ====================================

@login_required
def category_list(request):
    """List all inspection categories"""

    categories = InspectionCategory.objects.annotate(
        questions_count=Count('questions', filter=Q(questions__is_active=True))
    ).order_by('category_name')  # removed 'display_order',

    # Filter
    search = request.GET.get('search')
    if search:
        categories = categories.filter(
            Q(category_name__icontains=search) |
            Q(category_code__icontains=search) |
            Q(description__icontains=search)
        )

    # Pagination
    paginator = Paginator(categories, 20)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    context = {
        'page_obj': page_obj,
        'search': search
    }
    return render(request, 'inspections/category_list.html', context)


@login_required
def category_create(request):
    """Create new inspection category"""

    if request.method == 'POST':
        form = InspectionCategoryForm(request.POST)
        if form.is_valid():
            category = form.save(commit=False)
            category.created_by = request.user
            category.save()
            messages.success(request, f'Category "{category.category_name}" created successfully!')
            return redirect('inspections:category_list')
    else:
        form = InspectionCategoryForm()

    context = {
        'form': form,
        'action': 'Create',
        'title': 'Create New Category'
    }
    return render(request, 'inspections/category_form.html', context)


@login_required
def category_edit(request, pk):
    """Edit existing category"""

    category = get_object_or_404(InspectionCategory, pk=pk)

    if request.method == 'POST':
        form = InspectionCategoryForm(request.POST, instance=category)
        if form.is_valid():
            form.save()
            messages.success(request, f'Category "{category.category_name}" updated successfully!')
            return redirect('inspections:category_list')
    else:
        form = InspectionCategoryForm(instance=category)

    context = {
        'form': form,
        'action': 'Edit',
        'title': f'Edit Category: {category.category_name}',
        'category': category
    }
    return render(request, 'inspections/category_form.html', context)


@login_required
def category_delete(request, pk):
    """Permanently delete category"""
    category = get_object_or_404(InspectionCategory, pk=pk)

    if request.method == 'POST':
        category.delete()
        messages.success(request, f'Category "{category.category_name}" deleted successfully!')
        return redirect('inspections:category_list')

    context = {
        'category': category,
        'questions_count': category.questions.filter(is_active=True).count()
    }
    return render(request, 'inspections/category_confirm_delete.html', context)


# ====================================
# QUESTION VIEWS
# ====================================

@login_required
def question_list(request):
    """List all inspection questions with filters"""

    questions = InspectionQuestion.objects.select_related('category').filter(is_active=True)

    # Apply filters
    filter_form = QuestionFilterForm(request.GET)

    if filter_form.is_valid():
        category = filter_form.cleaned_data.get('category')
        question_type = filter_form.cleaned_data.get('question_type')
        is_critical = filter_form.cleaned_data.get('is_critical')
        search = filter_form.cleaned_data.get('search')

        if category:
            questions = questions.filter(category=category)

        if question_type:
            questions = questions.filter(question_type=question_type)

        if is_critical is not None:
            questions = questions.filter(is_critical=is_critical)

        if search:
            questions = questions.filter(
                Q(question_text__icontains=search) |
                Q(question_code__icontains=search) |
                Q(reference_standard__icontains=search)
            )

    questions = questions.order_by('category')  # removed , 'display_order'

    # Pagination
    paginator = Paginator(questions, 25)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    context = {
        'page_obj': page_obj,
        'filter_form': filter_form,
        'total_questions': questions.count()
    }
    return render(request, 'inspections/question_list.html', context)


@login_required
def question_create(request):
    """Create new inspection question"""

    if request.method == 'POST':
        form = InspectionQuestionForm(request.POST)
        if form.is_valid():
            question = form.save(commit=False)
            question.created_by = request.user
            question.save()
            messages.success(request, f'Question "{question.question_code}" created successfully!')

            # Redirect based on action
            if request.POST.get('action_type') == 'save_and_add':
                return redirect('inspections:question_create')
            return redirect('inspections:question_list')
    else:
        form = InspectionQuestionForm()

        # Pre-select category if provided
        category_id = request.GET.get('category')
        if category_id:
            form.initial['category'] = category_id

    context = {
        'form': form,
        'action': 'Create',
        'title': 'Create New Question'
    }
    return render(request, 'inspections/question_form.html', context)


@login_required
def question_edit(request, pk):
    """Edit existing question"""

    question = get_object_or_404(InspectionQuestion, pk=pk)

    if request.method == 'POST':
        form = InspectionQuestionForm(request.POST, instance=question)
        if form.is_valid():
            question = form.save(commit=False)
            question.updated_by = request.user
            question.save()
            messages.success(request, f'Question "{question.question_code}" updated successfully!')
            return redirect('inspections:question_list')
    else:
        form = InspectionQuestionForm(instance=question)

    context = {
        'form': form,
        'action': 'Edit',
        'title': f'Edit Question: {question.question_code}',
        'question': question
    }
    return render(request, 'inspections/question_form.html', context)


@login_required
def question_detail(request, pk):
    """View question details"""

    question = get_object_or_404(
        InspectionQuestion.objects.select_related('category', 'created_by'),
        pk=pk
    )

    # Get templates using this question
    templates = InspectionTemplate.objects.filter(
        template_questions__question=question,
        is_active=True
    ).distinct()

    context = {
        'question': question,
        'templates': templates
    }
    return render(request, 'inspections/question_detail.html', context)


@login_required
def question_delete(request, pk):
    """Soft delete question"""

    question = get_object_or_404(InspectionQuestion, pk=pk)

    if request.method == 'POST':
        question.is_active = False
        question.save()
        messages.success(request, f'Question "{question.question_code}" deleted successfully!')
        return redirect('inspections:question_list')

    context = {
        'question': question,
        'templates_count': InspectionTemplate.objects.filter(
            template_questions__question=question
        ).distinct().count()
    }
    return render(request, 'inspections/question_confirm_delete.html', context)


# ====================================
# TEMPLATE VIEWS
# ====================================

@login_required
def template_list(request):
    """List all inspection templates"""

    templates = InspectionTemplate.objects.annotate(
        questions_count=Count(
            'template_questions',
            filter=Q(template_questions__question__is_active=True),
        )
    ).prefetch_related('applicable_plants', 'applicable_departments')

    # ============================================================
    # FILTERS
    # ============================================================
    inspection_type = request.GET.get('inspection_type')
    search = request.GET.get('search')

    # --- Multi-plant (preferred) + legacy single-plant fallback ---
    raw_plant_ids = [p for p in request.GET.getlist('plants') if p.isdigit()]
    legacy_plant = request.GET.get('plant', '')
    if legacy_plant.isdigit() and legacy_plant not in raw_plant_ids:
        raw_plant_ids.append(legacy_plant)

    if inspection_type:
        templates = templates.filter(inspection_type=inspection_type)

    if raw_plant_ids:
        # Templates applicable to ANY of the selected plants,
        # plus templates with no plant restriction (global templates)
        templates = templates.filter(
            Q(applicable_plants__id__in=raw_plant_ids)
            | Q(applicable_plants__isnull=True)
        )

    if search:
        templates = templates.filter(
            Q(template_name__icontains=search)
            | Q(template_code__icontains=search)
            | Q(description__icontains=search)
        )

    templates = templates.distinct().order_by('-created_at')

    # ============================================================
    # PAGINATION
    # ============================================================
    paginator = Paginator(templates, 15)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    # ============================================================
    # FILTER DROPDOWN OPTIONS
    # ============================================================
    plants = Plant.objects.filter(is_active=True).order_by('name')

    # Preserve filters across pagination
    querydict = request.GET.copy()
    querydict.pop('page', None)
    querydict.pop('plant', None)   # drop legacy single-plant param

    context = {
        'page_obj': page_obj,
        'inspection_types': InspectionTemplate.INSPECTION_TYPE_CHOICES,
        'plants': plants,
        'selected_type': inspection_type,
        'selected_plant_ids': [int(p) for p in raw_plant_ids],
        'selected_plant': raw_plant_ids[0] if raw_plant_ids else '',
        'search': search,
        'querystring': querydict.urlencode(),
    }
    return render(request, 'inspections/template_list.html', context)


@login_required
def template_create(request):
    """Create new inspection template"""

    if request.method == 'POST':
        form = InspectionTemplateForm(request.POST)
        if form.is_valid():
            template = form.save(commit=False)
            template.created_by = request.user
            template.save()
            form.save_m2m()  # Save many-to-many relationships
            messages.success(request, f'Template "{template.template_name}" created successfully!')
            return redirect('inspections:template_detail', pk=template.pk)
    else:
        form = InspectionTemplateForm()

    context = {
        'form': form,
        'action': 'Create',
        'title': 'Create New Inspection Template'
    }
    return render(request, 'inspections/template_form.html', context)


@login_required
def template_edit(request, pk):
    """Edit existing template"""

    template = get_object_or_404(InspectionTemplate, pk=pk)

    if request.method == 'POST':
        form = InspectionTemplateForm(request.POST, instance=template)
        if form.is_valid():
            form.save()
            messages.success(request, f'Template "{template.template_name}" updated successfully!')
            return redirect('inspections:template_detail', pk=template.pk)
    else:
        form = InspectionTemplateForm(instance=template)

    context = {
        'form': form,
        'action': 'Edit',
        'title': f'Edit Template: {template.template_name}',
        'template': template
    }
    return render(request, 'inspections/template_form.html', context)


@login_required
def template_detail(request, pk):
    """View template details with all questions"""

    template = get_object_or_404(InspectionTemplate, pk=pk)

    # Get all template questions with related data
    template_questions = TemplateQuestion.objects.filter(
        template=template
    ).select_related(
        'question',
        'question__category'
    )  # removed .order_by('display_order')

    # Group questions by category
    questions_by_category = defaultdict(list)
    for tq in template_questions:
        questions_by_category[tq.question.category].append(tq)

    questions_by_category = dict(questions_by_category.items())

    # Extract category IDs from template questions
    category_ids = template_questions.values_list(
        'question__category_id',
        flat=True
    ).distinct()

    # Get categories by IDs
    categories = InspectionCategory.objects.filter(
        id__in=category_ids
    )  # removed .order_by('display_order')

    # Count total questions
    total_questions = template_questions.count()

    context = {
        'template': template,
        'questions_by_category': questions_by_category,
        'categories': categories,
        'total_questions': total_questions,
        'auto_configs': TemplateAutoScheduleConfig.objects.filter(template=template).prefetch_related('plants', 'assigned_users'),
    }
    return render(request, 'inspections/template_detail.html', context)


@login_required
def template_delete(request, pk):
    """ Permanently delete template"""

    template = get_object_or_404(InspectionTemplate, pk=pk)

    if request.method == 'POST':
        template.delete()
        messages.success(request, f'Template "{template.template_name}" deleted successfully!')
        return redirect('inspections:template_list')

    context = {
        'template': template,
        'questions_count': template.get_total_questions(),
        'schedules_count': template.schedules.count()
    }
    return render(request, 'inspections/template_confirm_delete.html', context)


@login_required
def template_add_question(request, pk):
    """Add single question to template"""

    template = get_object_or_404(InspectionTemplate, pk=pk)

    if request.method == 'POST':
        form = TemplateQuestionForm(request.POST)
        if form.is_valid():
            template_question = form.save(commit=False)
            template_question.template = template

            # Check if question already exists
            if TemplateQuestion.objects.filter(
                template=template,
                question=template_question.question
            ).exists():
                messages.error(request, 'This question is already in the template!')
            else:
                template_question.save()
                messages.success(request, 'Question added to template successfully!')

            return redirect('inspections:template_detail', pk=template.pk)
    else:
        form = TemplateQuestionForm()

        # Exclude questions already in template
        existing_question_ids = template.template_questions.values_list('question_id', flat=True)
        form.fields['question'].queryset = InspectionQuestion.objects.filter(
            is_active=True
        ).exclude(id__in=existing_question_ids)

    context = {
        'form': form,
        'template': template,
        'title': f'Add Question to {template.template_name}'
    }
    return render(request, 'inspections/template_add_question.html', context)


@login_required
def template_bulk_add_questions(request, pk):
    """Bulk add questions to template"""

    template = get_object_or_404(InspectionTemplate, pk=pk)

    if request.method == 'POST':
        # Get selected question IDs from form
        question_ids = request.POST.getlist('questions')
        section_name = request.POST.get('section_name', '').strip()
        is_mandatory = request.POST.get('is_mandatory') == 'on'

        if not question_ids:
            messages.error(request, 'Please select at least one question!')
            return redirect('inspections:template_bulk_add_questions', pk=pk)

        # Add selected questions
        added_count = 0
        for question_id in question_ids:
            try:
                question = InspectionQuestion.objects.get(pk=question_id, is_active=True)

                # Check if question already exists in template
                if TemplateQuestion.objects.filter(
                    template=template,
                    question=question
                ).exists():
                    continue

                TemplateQuestion.objects.create(
                    template=template,
                    question=question,
                    section_name=section_name if section_name else None,
                    is_mandatory=is_mandatory
                )
                added_count += 1

            except InspectionQuestion.DoesNotExist:
                continue

        if added_count > 0:
            messages.success(
                request,
                f'{added_count} question(s) added to template successfully!'
            )
        else:
            messages.warning(request, 'No new questions were added. They may already be in the template.')

        return redirect('inspections:template_detail', pk=template.pk)

    # GET request - show selection form

    # Get questions NOT already in this template
    existing_question_ids = TemplateQuestion.objects.filter(
        template=template
    ).values_list('question_id', flat=True)

    # Get all active categories
    categories = InspectionCategory.objects.filter(
        is_active=True
    )

    # Filter by category if selected
    selected_category = request.GET.get('category')

    available_questions = InspectionQuestion.objects.filter(
        is_active=True
    ).exclude(
        id__in=existing_question_ids
    ).select_related('category')

    if selected_category:
        available_questions = available_questions.filter(category_id=selected_category)

    context = {
        'template': template,
        'categories': categories,
        'available_questions': available_questions,
        'selected_category': selected_category,
        'title': f'Bulk Add Questions to {template.template_name}'
    }
    return render(request, 'inspections/template_bulk_add_questions.html', context)


@login_required
def template_remove_question(request, template_pk, question_pk):
    """Remove question from template"""

    template = get_object_or_404(InspectionTemplate, pk=template_pk)
    template_question = get_object_or_404(
        TemplateQuestion,
        template=template,
        question_id=question_pk
    )

    if request.method == 'POST':
        question_code = template_question.question.question_code
        template_question.delete()
        messages.success(request, f'Question {question_code} removed from template!')
        return redirect('inspections:template_detail', pk=template.pk)

    context = {
        'template': template,
        'template_question': template_question
    }
    return render(request, 'inspections/question_confirm_delete.html', context)


@login_required
def template_reorder_questions(request, pk):
    """AJAX endpoint to reorder questions in template"""

    if request.method == 'POST':
        template = get_object_or_404(InspectionTemplate, pk=pk)
        data = json.loads(request.body)

        for item in data:
            template_question = TemplateQuestion.objects.get(
                template=template,
                id=item['id']
            )
            # template_question.display_order = item['order']
            template_question.save()

        return JsonResponse({'status': 'success', 'message': 'Questions reordered successfully'})

    return JsonResponse({'status': 'error', 'message': 'Invalid request'}, status=400)


@login_required
def template_clone(request, pk):
    """Clone/duplicate a template"""

    original_template = get_object_or_404(InspectionTemplate, pk=pk)

    if request.method == 'POST':
        # Create new template
        new_template = InspectionTemplate.objects.create(
            template_name=f"{original_template.template_name} (Copy)",
            template_code=f"{original_template.template_code}-COPY",
            inspection_type=original_template.inspection_type,
            description=original_template.description,
            min_compliance_score=original_template.min_compliance_score,
            created_by=request.user
        )

        # Copy applicable plants and departments
        new_template.applicable_plants.set(original_template.applicable_plants.all())
        new_template.applicable_departments.set(original_template.applicable_departments.all())

        # Copy all questions
        for tq in original_template.template_questions.all():
            TemplateQuestion.objects.create(
                template=new_template,
                question=tq.question,
                is_mandatory=tq.is_mandatory,
                section_name=tq.section_name
            )

        messages.success(request, f'Template cloned successfully as "{new_template.template_name}"!')
        return redirect('inspections:template_detail', pk=new_template.pk)

    context = {
        'template': original_template
    }
    return render(request, 'inspections/template_clone.html', context)


# ====================================
# SCHEDULE VIEWS
# ====================================

@login_required
def schedule_list(request):
    """List all inspection schedules"""

    user = request.user
    is_admin = user.is_superuser or user.is_admin_user

    # Controls whether the Plant filter dropdown and per-plant summary data are shown.
    # The `plants=` URL param is honoured for everyone, but it is clamped to the
    # user's own plants below, so cross-plant access is not possible.
    can_view_plant_data = bool(
        is_admin or user.has_permission('ACCESS_PLANT_DATA')
    )

    # ============================================================
    # AUTO-UPDATE OVERDUE STATUSES BEFORE QUERYING
    # ============================================================
    today = timezone.now().date()
    InspectionSchedule.objects.filter(
        status__in=['SCHEDULED', 'IN_PROGRESS'],
        due_date__lt=today
    ).update(status='OVERDUE')

    Role = User._meta.get_field('role').related_model
    admin_role_ids = list(
        Role.objects.filter(name__iexact='ADMIN').values_list('id', flat=True)
    )

    def get_ids(name):
        return [int(v) for v in request.GET.getlist(name) if v.isdigit()]

    schedules = InspectionSchedule.objects.select_related(
        'template', 'assigned_to', 'assigned_by', 'department'
    ).prefetch_related('plants', 'assigned_users')

    # ------------------------------------------------------------
    # ACCESS CONTROL
    # ------------------------------------------------------------
    user_plant_ids = []

    if not is_admin:
        user_plant_ids = [p.id for p in user.get_all_plants()]
        if not user_plant_ids and getattr(user, 'plant_id', None):
            user_plant_ids = [user.plant_id]

        if not user_plant_ids:
            schedules = schedules.none()
        else:
            schedules = schedules.filter(plants__id__in=user_plant_ids)

            if user.has_permission('ACCESS_PLANT_DATA'):
                pass  # all schedules within accessible plants
            elif user.has_permission('CONDUCT_INSPECTION'):
                # "Mine" = assigned_to OR in assigned_users (same rule as the summary page)
                schedules = schedules.filter(
                    Q(assigned_to=user) | Q(assigned_users=user)
                )
            elif not user.can_access_inspection_module:
                schedules = schedules.none()
            else:
                schedules = schedules.filter(
                    Q(assigned_to=user) | Q(assigned_users=user)
                )

    # ------------------------------------------------------------
    # FILTER PARAMETERS
    # ------------------------------------------------------------
    # Multi-value status (+ legacy single ?status=)
    valid_statuses = {value for value, _ in InspectionSchedule.STATUS_CHOICES}
    selected_statuses = [s for s in request.GET.getlist('statuses') if s]
    legacy_status = request.GET.get('status', '')
    if legacy_status and legacy_status not in selected_statuses:
        selected_statuses.append(legacy_status)
    selected_statuses = [s for s in selected_statuses if s in valid_statuses]
    search = request.GET.get('search')
    from_date = request.GET.get('from_date')
    to_date = request.GET.get('to_date')

    selected_template_ids = get_ids('templates')
    selected_role_ids = get_ids('roles')
    selected_user_ids = get_ids('users')
    summary_dept_ids = get_ids('summary_dept')
    summary_user_ids = get_ids('summary_user')
    summary_roles = request.GET.getlist('summary_role')

    if not is_admin:
        selected_role_ids = [r for r in selected_role_ids if r not in admin_role_ids]

    # Plant filter: honoured for everyone (summary links send it), but a non-admin
    # can only filter on plants they belong to.
    selected_plant_ids = get_ids('plants')
    if not is_admin:
        selected_plant_ids = [p for p in selected_plant_ids if p in user_plant_ids]

    # ------------------------------------------------------------
    # APPLY FILTERS
    # ------------------------------------------------------------
    if selected_statuses:
        schedules = schedules.filter(status__in=selected_statuses)

    if selected_plant_ids:
        schedules = schedules.filter(plants__id__in=selected_plant_ids)

    if selected_template_ids:
        schedules = schedules.filter(template_id__in=selected_template_ids)

    if selected_role_ids:
        schedules = schedules.filter(
            Q(assigned_to__role_id__in=selected_role_ids) |
            Q(assigned_users__role_id__in=selected_role_ids)
        )

    if selected_user_ids:
        schedules = schedules.filter(
            Q(assigned_to_id__in=selected_user_ids) |
            Q(assigned_users__id__in=selected_user_ids)
        )

    # Summary filters describe the assigned inspector(s), matching the summary
    # aggregation even when the user opens a "My Data" link.
    if summary_dept_ids:
        schedules = schedules.filter(
            Q(assigned_to__department_id__in=summary_dept_ids) |
            Q(assigned_users__department_id__in=summary_dept_ids)
        )
    if summary_roles:
        schedules = schedules.filter(
            Q(assigned_to__role__name__in=summary_roles) |
            Q(assigned_users__role__name__in=summary_roles)
        )
    if summary_user_ids:
        schedules = schedules.filter(
            Q(assigned_to_id__in=summary_user_ids) |
            Q(assigned_users__id__in=summary_user_ids)
        )

    if search:
        schedules = schedules.filter(
            Q(schedule_code__icontains=search) |
            Q(template__template_name__icontains=search) |
            Q(assigned_users__first_name__icontains=search) |
            Q(assigned_users__last_name__icontains=search)
        )

    if from_date:
        schedules = schedules.filter(scheduled_date__gte=from_date)

    if to_date:
        schedules = schedules.filter(scheduled_date__lte=to_date)

    schedules = schedules.distinct().order_by('-created_at')

    # ------------------------------------------------------------
    # INSPECTION SUMMARY (grouped by template)
    # Per-plant breakdown only when the user has plant-data permission.
    # ------------------------------------------------------------
    inspection_summary_map = {}

    for schedule in schedules:
        template_name = schedule.template.template_name

        if template_name not in inspection_summary_map:
            inspection_summary_map[template_name] = {
                'template': template_name,
                'plants': {},
                'scheduled_date': schedule.scheduled_date,
                'end_date': schedule.scheduled_end_date,
            }

        data = inspection_summary_map[template_name]

        user_names = set()
        if schedule.assigned_to_id:
            user_names.add(
                schedule.assigned_to.get_full_name() or schedule.assigned_to.username
            )

        for u in schedule.assigned_users.all():
            user_names.add(u.get_full_name() or u.username)

        for plant in schedule.plants.all():
            if plant.id not in data['plants']:
                data['plants'][plant.id] = {
                    'plant_name': plant.name,
                    'users': set(),
                }
            data['plants'][plant.id]['users'].update(user_names)

        if schedule.scheduled_date and (
            not data['scheduled_date'] or schedule.scheduled_date < data['scheduled_date']
        ):
            data['scheduled_date'] = schedule.scheduled_date

        if schedule.scheduled_end_date:
            current_end = data['end_date']
            if not current_end or schedule.scheduled_end_date > current_end:
                data['end_date'] = schedule.scheduled_end_date

    inspection_summary = []
    for idx, data in enumerate(inspection_summary_map.values()):
        all_users = set()
        for p in data['plants'].values():
            all_users.update(p['users'])

        plant_groups = []
        if can_view_plant_data:
            for pdata in sorted(data['plants'].values(), key=lambda x: x['plant_name']):
                users_sorted = sorted(pdata['users'])
                count = len(users_sorted)
                plant_groups.append({
                    'plant_name': pdata['plant_name'],
                    'users': users_sorted,
                    'user_count': count,
                    'user_rows': max(6, math.ceil(count / 3)),
                })

        inspection_summary.append({
            'modal_id': f'summaryModal{idx}',
            'template': data['template'],
            'user_count': len(all_users),
            'plant_groups': plant_groups,
            'plant_names': (
                ', '.join(pg['plant_name'] for pg in plant_groups)
                if can_view_plant_data else ''
            ),
            'scheduled_date': data['scheduled_date'],
            'end_date': data['end_date'],
        })

    # ------------------------------------------------------------
    # PAGINATION
    # ------------------------------------------------------------
    summary_paginator = Paginator(inspection_summary, 5)
    summary_page_obj = summary_paginator.get_page(request.GET.get('summary_page'))

    schedule_paginator = Paginator(schedules, 20)
    page_obj = schedule_paginator.get_page(request.GET.get('schedule_page'))

    # Preserve all filters across pagination, including `plants`
    querydict = request.GET.copy()
    querydict.pop('summary_page', None)
    querydict.pop('schedule_page', None)
    querydict.pop('plant', None)   # drop legacy single-plant param

    # ------------------------------------------------------------
    # FILTER DROPDOWN OPTIONS
    # ------------------------------------------------------------
    all_active_plants = Plant.objects.filter(is_active=True).order_by('name')

    if is_admin:
        allowed_plants = all_active_plants
    else:
        allowed_plants = all_active_plants.filter(id__in=user_plant_ids)

    allowed_plants_count = allowed_plants.count()

    # The current user is NOT excluded: the summary's "My data" links send
    # users=<me>, and the dropdown must be able to tick that user.
    filter_users_qs = (
        User.objects
        .filter(is_active=True, is_active_employee=True, role__isnull=False)
        .select_related('role')
        .prefetch_related('assigned_plants')
    )

    if is_admin:
        roles = Role.objects.all().order_by('name')
    else:
        filter_users_qs = (
            filter_users_qs
            .filter(
                Q(plant_id__in=user_plant_ids) |
                Q(assigned_plants__id__in=user_plant_ids)
            )
            .exclude(role_id__in=admin_role_ids)
            .exclude(is_superuser=True)
            .distinct()
        )
        roles = Role.objects.exclude(id__in=admin_role_ids).order_by('name')

    filter_users = []
    for u in filter_users_qs.order_by('first_name', 'last_name'):
        # primary plant + every assigned plant (.all() reuses the prefetch)
        plant_ids = {p.id for p in u.assigned_plants.all()}
        if u.plant_id:
            plant_ids.add(u.plant_id)
        filter_users.append({
            'id': u.id,
            'name': u.get_full_name() or u.username,
            'role_id': u.role_id,
            'plant_ids': sorted(plant_ids),
        })

    templates = InspectionTemplate.objects.filter(is_active=True).order_by('template_name')

    context = {
        'summary_page_obj': summary_page_obj,
        'page_obj': page_obj,
        'status_choices': InspectionSchedule.STATUS_CHOICES,
        'is_admin': is_admin,
        'can_view_plant_data': can_view_plant_data,
        'plants': allowed_plants,
        'allowed_plants_count': allowed_plants_count,
        'roles': roles,
        'filter_users': filter_users,
        'templates': templates,
        'selected_status_values': selected_statuses,
        'selected_plant_ids': selected_plant_ids,
        'selected_role_ids': selected_role_ids,
        'selected_user_ids': selected_user_ids,
        'selected_template_ids': selected_template_ids,
        'from_date': from_date,
        'to_date': to_date,
        'search': search,
        'querystring': querydict.urlencode(),
        'inspection_summary': inspection_summary,
    }

    return render(request, 'inspections/schedule_list.html', context)


@login_required
def schedule_create(request):
    """
    Create inspection schedule(s).

    Plants / zones / locations / sub-locations / users come from checkboxes in
    the template (not form fields).

    On submit:
    - Creates ONE InspectionSchedule per selected user.
    - Each schedule gets only the selected plants that user belongs to
      (primary plant OR any assigned plant), plus the matching zones,
      locations and sub-locations.
    - If enable_auto_schedule is ticked, saves a TemplateAutoScheduleConfig.
    """
    user = request.user
    template_name = 'inspections/schedule_form.html'
    empty_selection = {
        'plants': [], 'zones': [], 'locations': [], 'sublocations': [], 'users': [],
    }

    # ---------------------------- GET ----------------------------
    if request.method != 'POST':
        form = InspectionScheduleForm(user=user)
        return render(
            request, template_name,
            _schedule_form_context(form, empty_selection, user=user)
        )

    # ---------------------------- POST ---------------------------
    form = InspectionScheduleForm(request.POST, user=user)
    selected = {
        'plants': _post_ids(request.POST, 'selected_plants'),
        'zones': _post_ids(request.POST, 'selected_zones'),
        'locations': _post_ids(request.POST, 'selected_locations'),
        'sublocations': _post_ids(request.POST, 'selected_sublocations'),
        'users': _post_ids(request.POST, 'selected_users'),
    }

    form.is_valid()  # run field validation so every error is shown together

    # --- plant selection checks ---
    if not selected['plants']:
        form.add_error(None, 'Please select at least one plant.')
    elif not _has_all_plant_access(user):
        allowed_ids = _user_plant_ids(user) | {p.id for p in user.get_all_plants()}
        selected['plants'] = [pid for pid in selected['plants'] if pid in allowed_ids]
        if not selected['plants']:
            form.add_error(None, 'You can only schedule inspections for plants you have access to.')

    # --- user selection check ---
    if not selected['users']:
        form.add_error(None, 'Please select at least one HOD or Safety Manager.')

    # --- resolve users and the plants each of them belongs to ---
    plants_qs = Plant.objects.none()
    valid_assignments = []   # list of (user, plants_queryset)
    skipped_names = []

    if not form.errors:
        plants_qs = Plant.objects.filter(id__in=selected['plants'], is_active=True)

        candidates = (
            User.objects
            .filter(
                id__in=selected['users'],
                role__name__in=ASSIGNABLE_ROLE_NAMES,
                is_active=True,
                is_active_employee=True,
            )
            .select_related('plant')
            .prefetch_related('assigned_plants')
        )

        for assignee in candidates:
            user_plants = _plants_for_user(assignee, plants_qs)
            if user_plants.exists():
                valid_assignments.append((assignee, user_plants))
            else:
                skipped_names.append(assignee.get_full_name() or assignee.username)

        if not valid_assignments:
            form.add_error(
                None,
                'None of the selected users belong to the selected plants.'
            )

    # --- save ---
    if not form.errors:
        try:
            with transaction.atomic():
                enable_auto = form.cleaned_data.get('enable_auto_schedule')
                due_offset = form.cleaned_data.get('due_date_offset_days') or 7
                today = timezone.now().date()

                scheduled_date = form.cleaned_data.get('scheduled_date') or today
                due_date = form.cleaned_data.get('due_date') or (scheduled_date + timedelta(days=due_offset))

                created_schedules = []
                used_plant_ids = set()

                for assignee, user_plants in valid_assignments:
                    schedule = InspectionSchedule(
                        template=form.cleaned_data['template'],
                        assigned_to=assignee,
                        assigned_by=user,
                        department=form.cleaned_data.get('department'),
                        scheduled_date=scheduled_date,
                        due_date=due_date,
                        scheduled_end_date=form.cleaned_data.get('scheduled_end_date'),
                        assignment_notes=form.cleaned_data.get('assignment_notes', ''),
                        status='SCHEDULED',
                    )
                    schedule.save()

                    schedule.plants.set(user_plants)
                    schedule.zones.set(
                        Zone.objects.filter(
                            id__in=selected['zones'], plant__in=user_plants, is_active=True
                        )
                    )
                    schedule.locations.set(
                        Location.objects.filter(
                            id__in=selected['locations'], zone__plant__in=user_plants, is_active=True
                        )
                    )
                    schedule.sublocations.set(
                        SubLocation.objects.filter(
                            id__in=selected['sublocations'],
                            location__zone__plant__in=user_plants,
                            is_active=True,
                        )
                    )
                    schedule.assigned_users.set([assignee])

                    created_schedules.append(schedule)
                    used_plant_ids.update(user_plants.values_list('id', flat=True))

                # Auto-schedule config
                if enable_auto:
                    config_plants = Plant.objects.filter(id__in=used_plant_ids)
                    assignees = [a for a, _ in valid_assignments]

                    config, created = TemplateAutoScheduleConfig.objects.get_or_create(
                        template=form.cleaned_data['template'],
                        defaults={
                            'due_date_offset_days': due_offset,
                            'is_active': True,
                            'is_paused': False,
                            'created_by': user,
                        },
                    )
                    if not created:
                        config.due_date_offset_days = due_offset
                        config.is_active = True
                        config.is_paused = False
                        config.save()

                    config.plants.set(config_plants)
                    config.zones.set(
                        Zone.objects.filter(
                            id__in=selected['zones'], plant__in=config_plants, is_active=True
                        )
                    )
                    config.locations.set(
                        Location.objects.filter(
                            id__in=selected['locations'], zone__plant__in=config_plants, is_active=True
                        )
                    )
                    config.sublocations.set(
                        SubLocation.objects.filter(
                            id__in=selected['sublocations'],
                            location__zone__plant__in=config_plants,
                            is_active=True,
                        )
                    )
                    config.assigned_users.set(assignees)

                    for schedule in created_schedules:
                        schedule.auto_schedule_config = config
                        schedule.save(update_fields=['auto_schedule_config'])

            # Notify after the transaction has committed
            for schedule in created_schedules:
                try:
                    NotificationService.notify(
                        content_object=schedule,
                        notification_type='INSPECTION_SCHEDULE',
                        module='INSPECTION',
                    )
                except Exception:
                    logger.exception('Inspection schedule notification failed')

            messages.success(
                request,
                f'{len(created_schedules)} inspection schedule(s) created successfully!'
                + (' Auto schedule enabled.' if enable_auto else '')
            )
            if skipped_names:
                messages.warning(
                    request,
                    'Skipped (not in any selected plant): ' + ', '.join(skipped_names)
                )
            return redirect('inspections:schedule_list')

        except Exception as exc:
            logger.exception('Error creating inspection schedule')
            messages.error(request, f'Error creating schedule: {exc}')

    # Validation failed or save failed: re-render with everything the user picked
    return render(
    request, template_name,
    _schedule_form_context(form, selected, user=user)
)


@login_required
def schedule_edit(request, pk):
    """Edit inspection schedule"""

    schedule = get_object_or_404(InspectionSchedule, pk=pk)

    # Check permissions
    if not request.user.is_superuser and not request.user.is_admin_user:
        if schedule.status in ['CLOSED', 'LATE_CLOSE', 'CANCELLED']:
            messages.error(request, 'Cannot edit CLOSED or cancelled inspections!')
            return redirect('inspections:schedule_detail', pk=pk)

    if request.method == 'POST':
        form = InspectionScheduleForm(request.POST, instance=schedule, user=request.user)

        if form.is_valid():

            schedule = form.save(commit=False)
            schedule.save()

            selected_plant_ids = _post_ids(request.POST, 'selected_plants')
            selected_zone_ids = _post_ids(request.POST, 'selected_zones')
            selected_location_ids = _post_ids(request.POST, 'selected_locations')
            selected_sublocation_ids = _post_ids(request.POST, 'selected_sublocations')
            selected_user_ids = _post_ids(request.POST, 'selected_users')

            # Update M2M fields
            schedule.plants.set(Plant.objects.filter(id__in=selected_plant_ids))
            schedule.zones.set(Zone.objects.filter(id__in=selected_zone_ids))
            schedule.locations.set(Location.objects.filter(id__in=selected_location_ids))
            schedule.sublocations.set(SubLocation.objects.filter(id__in=selected_sublocation_ids))

            new_users = list(User.objects.filter(id__in=selected_user_ids))
            schedule.assigned_users.set(new_users)

            # Keep assigned_to in sync (inspection_start checks assigned_to)
            if new_users and schedule.assigned_to_id not in [u.id for u in new_users]:
                schedule.assigned_to = new_users[0]
                schedule.save(update_fields=['assigned_to'])

            # AUTO SCHEDULE LOGIC
            enable_auto = form.cleaned_data.get('enable_auto_schedule')
            due_offset = form.cleaned_data.get('due_date_offset_days') or 7

            if enable_auto:

                config, created = TemplateAutoScheduleConfig.objects.get_or_create(
                    template=schedule.template,
                    defaults={
                        'due_date_offset_days': due_offset,
                        'is_active': True,
                        'is_paused': False,
                        'created_by': request.user
                    }
                )

                config.due_date_offset_days = due_offset
                config.is_active = True
                config.is_paused = False
                config.save()

                config.plants.set(schedule.plants.all())
                config.zones.set(schedule.zones.all())
                config.locations.set(schedule.locations.all())
                config.sublocations.set(schedule.sublocations.all())
                config.assigned_users.set(schedule.assigned_users.all())

                schedule.auto_schedule_config = config
                schedule.save()
            else:
                schedule.auto_schedule_config = None
                schedule.save()

            messages.success(request, 'Inspection schedule updated successfully!')
            return redirect('inspections:schedule_detail', pk=pk)

        # Invalid form: keep what the user ticked
        selected = {
            'plants': _post_ids(request.POST, 'selected_plants'),
            'zones': _post_ids(request.POST, 'selected_zones'),
            'locations': _post_ids(request.POST, 'selected_locations'),
            'sublocations': _post_ids(request.POST, 'selected_sublocations'),
            'users': _post_ids(request.POST, 'selected_users'),
        }
    else:
        initial_data = {
            'enable_auto_schedule': bool(schedule.auto_schedule_config),
            'due_date_offset_days': (
                schedule.auto_schedule_config.due_date_offset_days
                if schedule.auto_schedule_config else 7
            )
        }

        form = InspectionScheduleForm(instance=schedule, user=request.user, initial=initial_data)

        assigned_user_ids = list(schedule.assigned_users.values_list('id', flat=True))
        if not assigned_user_ids and schedule.assigned_to_id:
            assigned_user_ids = [schedule.assigned_to_id]

        selected = {
            'plants': list(schedule.plants.values_list('id', flat=True)),
            'zones': list(schedule.zones.values_list('id', flat=True)),
            'locations': list(schedule.locations.values_list('id', flat=True)),
            'sublocations': list(schedule.sublocations.values_list('id', flat=True)),
            'users': assigned_user_ids,
        }

    context = _schedule_form_context(
        form,
        selected,
        action='Edit',
        title=f'Edit Schedule: {schedule.schedule_code}',
        schedule=schedule,
        user=request.user,
    )
    return render(request, 'inspections/schedule_form.html', context)


@login_required
def schedule_detail(request, pk):
    """View inspection schedule details with plant-level access control."""
    user = request.user
    is_admin = user.is_superuser or user.is_admin_user

    # Fetch schedule
    schedule = get_object_or_404(
        InspectionSchedule.objects.select_related(
            'template',
            'assigned_to',
            'assigned_by',
            'department',
        ).prefetch_related(
            'plants',
            'zones',
            'locations',
            'sublocations',
            'assigned_users',
        ),
        pk=pk,
    )

    # ------------------------------------------------------------
    # ACCESS CONTROL
    # ------------------------------------------------------------
    if not is_admin:
        # Get user's accessible plants
        user_plant_ids = [
            plant.id for plant in user.get_all_plants()
        ]
        if not user_plant_ids and getattr(user, 'plant_id', None):
            user_plant_ids = [user.plant_id]

        # User must have access to at least one plant of this schedule
        has_plant_access = (
            bool(user_plant_ids)
            and schedule.plants.filter(id__in=user_plant_ids).exists()
        )
        if not has_plant_access:
            messages.error(
                request,
                'You do not have access to this inspection schedule!'
            )
            return redirect('inspections:schedule_list')

        # ACCESS_PLANT_DATA allows viewing all schedules
        # within the user's accessible plants.
        if user.has_permission('ACCESS_PLANT_DATA'):
            pass
        # Without ACCESS_PLANT_DATA, only assigned schedules can be viewed.
        elif user.has_permission('CONDUCT_INSPECTION'):
            if schedule.assigned_to_id != user.id:
                messages.error(
                    request,
                    'You do not have permission to view this inspection!'
                )
                return redirect('inspections:schedule_list')
        # No relevant inspection access
        elif not user.can_access_inspection_module:
            messages.error(
                request,
                'You do not have permission to access inspections!'
            )
            return redirect('inspections:schedule_list')
        # Prevent users without plant-data permission from
        # viewing schedules assigned to other users.
        else:
            messages.error(
                request,
                'You do not have permission to view this inspection!'
            )
            return redirect('inspections:schedule_list')

    # ------------------------------------------------------------
    # AUTO-UPDATE OVERDUE STATUS AFTER ACCESS CHECK
    # ------------------------------------------------------------
    if (
        schedule.status in ['SCHEDULED', 'IN_PROGRESS']
        and schedule.due_date
        and schedule.due_date < timezone.now().date()
    ):
        schedule.status = 'OVERDUE'
        schedule.save(update_fields=['status'])

    # ------------------------------------------------------------
    # SUBMITTED INSPECTION Q&A (for the detail page)
    # ------------------------------------------------------------
    submission = (
        InspectionSubmission.objects
        .filter(schedule=schedule)
        .select_related('submitted_by')
        .prefetch_related(
            'responses__question',
            'responses__question__category',
        )
        .order_by('-id')
        .first()
    )

    responses = []
    responses_by_category = {}
    if submission:
        responses = list(
            submission.responses.select_related(
                'question', 'question__category'
            ).order_by(
                'question__category__category_name',
                'question__question_code',
            )
        )
        for r in responses:
            responses_by_category.setdefault(r.question.category, []).append(r)

    # ------------------------------------------------------------
    # CONTEXT
    # ------------------------------------------------------------
    context = {
        'schedule': schedule,
        'can_edit': (
            schedule.status not in [
                'CLOSED',
                'LATE_CLOSE',
                'CANCELLED',
            ]
        ),
        'can_start': (
            schedule.status == 'SCHEDULED'
            and schedule.assigned_to_id == user.id
        ),
        'can_cancel': (
            schedule.status not in [
                'CLOSED',
                'LATE_CLOSE',
                'CANCELLED',
            ]
        ),
        'can_restart': (
            schedule.status == 'OVERDUE'
            and (
                user.id == schedule.assigned_to_id
                or is_admin
            )
        ),
        'submission': submission,
        'responses': responses,
        'responses_by_category': responses_by_category,
        'yes_count': sum(1 for r in responses if r.answer == 'Yes'),
        'no_count': sum(1 for r in responses if r.answer == 'No'),
        'na_count': sum(1 for r in responses if r.answer == 'N/A'),
    }
    return render(
        request,
        'inspections/schedule_detail.html',
        context,
    )

@login_required
def schedule_restart(request, pk):
    """
    Restart an OVERDUE inspection:
      - Clears drafts / previous submissions
      - Resets status to SCHEDULED + extends due_date
      - Redirects to inspection_start so the form opens immediately
    """
    schedule = get_object_or_404(
        InspectionSchedule.objects.select_related('template', 'assigned_to'),
        pk=pk,
    )
    user = request.user

    # ── Permission ──
    if not (
        user.is_superuser
        or getattr(user, 'is_admin_user', False)
        or schedule.assigned_to_id == user.id
    ):
        messages.error(request, 'You are not authorized to restart this inspection!')
        return redirect('inspections:schedule_detail', pk=pk)

    # ── Only OVERDUE can be restarted ──
    if schedule.status != 'OVERDUE':
        messages.warning(
            request,
            f'Only OVERDUE inspections can be restarted '
            f'(current status: {schedule.get_status_display()}).'
        )
        return redirect('inspections:schedule_detail', pk=pk)

    # ── POST only ──
    if request.method != 'POST':
        messages.error(request, 'Invalid request. Use the Restart button.')
        return redirect('inspections:schedule_detail', pk=pk)

    try:
        with transaction.atomic():
            # Clear stale data
            InspectionDraft.objects.filter(schedule=schedule).delete()
            InspectionSubmission.objects.filter(schedule=schedule).delete()

            # Extend due date
            default_offset = 7
            if schedule.auto_schedule_config_id:
                try:
                    default_offset = schedule.auto_schedule_config.due_date_offset_days or 7
                except Exception:
                    pass

            today = timezone.now().date()
            schedule.status = 'SCHEDULED'
            schedule.scheduled_date = today
            schedule.due_date = today + timedelta(days=default_offset)
            schedule.started_at = None
            schedule.closed_at = None
            schedule.reminder_sent = False
            schedule.reminder_sent_at = None
            schedule.save(update_fields=[
                'status', 'scheduled_date', 'due_date',
                'started_at', 'closed_at',
                'reminder_sent', 'reminder_sent_at',
            ])

        messages.success(
            request,
            f'Inspection {schedule.schedule_code} restarted. '
            f'New due date: {schedule.due_date.strftime("%d %b %Y")}.'
        )

        # ✅ KEY CHANGE — open the inspection form immediately
        return redirect('inspections:inspection_start', schedule_id=schedule.pk)

    except Exception as exc:
        logger.exception('schedule_restart failed')
        messages.error(request, f'Failed to restart inspection: {exc}')
        return redirect('inspections:schedule_detail', pk=pk)
class InspectionPDFDownloadView(LoginRequiredMixin, View):
    """Generate PDF report for an inspection schedule."""

    def get(self, request, pk):
        schedule = get_object_or_404(
            InspectionSchedule.objects.select_related(
                'template',
                'assigned_to',
                'assigned_by',
                'department'
            ).prefetch_related(
                'plants', 'zones', 'locations', 'sublocations', 'assigned_users'
            ),
            pk=pk
        )

        if not (
            request.user.is_superuser or
            request.user.is_admin_user or
            request.user.has_permission('EXPORT_INSPECTION_PDF') or
            request.user.has_permission('VIEW_INSPECTION')
        ):
            messages.error(request, "You don't have permission to download this report")
            return redirect('inspections:schedule_list')

        return generate_inspection_pdf(schedule)


# ====================================
# USER LOOKUP AJAX (multi-plant aware)
# ====================================

@login_required
def get_users_by_plants(request):
    """
    AJAX: Get HODs and Safety Managers for the selected plants.
    A user is returned if he belongs to AT LEAST ONE selected plant
    (primary plant or any assigned plant).
    """
    plant_ids = _parse_plant_ids(request.GET.get('plant_ids', ''))
    if not plant_ids:
        return JsonResponse({'users': []})

    return JsonResponse({'users': _users_for_plants(['HOD', 'SAFETY MANAGER'], plant_ids)})


@login_required
def get_users_by_role(request):
    """AJAX: Get users for the selected role, filtered by plant ids."""
    role_name = request.GET.get('role', '').strip()
    if not role_name:
        return JsonResponse({'users': []})

    role_map = {
        'Admin': 'ADMIN',
        'Hod': 'HOD',
        'Safety Manager': 'SAFETY MANAGER',
        'Plant Head': 'PLANT HEAD',
    }
    normalized_role = role_map.get(role_name, role_name.upper())

    plant_ids = _parse_plant_ids(request.GET.get('plant_ids', ''))
    if not plant_ids:
        return JsonResponse({'users': []})

    return JsonResponse({'users': _users_for_plants([normalized_role], plant_ids)})


@login_required
def get_users_by_roles(request):
    """AJAX: Get users for multiple selected roles, filtered by plant ids."""
    roles_param = request.GET.get('roles', '').strip()
    if not roles_param:
        return JsonResponse({'users': []})

    # Parse comma-separated roles
    role_names = [r.strip() for r in roles_param.split(',') if r.strip()]
    if not role_names:
        return JsonResponse({'users': []})

    role_map = {
        'Admin': 'ADMIN',
        'Hod': 'HOD',
        'Safety Manager': 'SAFETY MANAGER',
        'Plant Head': 'PLANT HEAD',
        'ADMIN': 'ADMIN',
        'HOD': 'HOD',
        'SAFETY MANAGER': 'SAFETY MANAGER',
        'PLANT HEAD': 'PLANT HEAD',
    }

    normalized_roles = []
    for role_name in role_names:
        normalized = role_map.get(role_name, role_name.upper())
        if normalized not in normalized_roles:
            normalized_roles.append(normalized)

    plant_ids = _parse_plant_ids(request.GET.get('plant_ids', ''))
    if not plant_ids:
        return JsonResponse({'users': []})

    return JsonResponse({'users': _users_for_plants(normalized_roles, plant_ids)})


@login_required
def autoschedule_toggle(request, config_id):
    """
    Stop / Pause / Resume auto-schedule config.
    Called from template detail page buttons.
    """
    config = get_object_or_404(TemplateAutoScheduleConfig, pk=config_id)

    action = request.POST.get('action')

    if action == 'stop':
        config.is_active = False
        config.is_paused = False
        config.save()
        messages.success(request, 'Auto-schedule stopped. Existing schedules are kept.')

    elif action == 'pause':
        config.is_paused = True
        config.save()
        messages.success(request, 'Auto-schedule paused.')

    elif action == 'resume':
        config.is_active = True
        config.is_paused = False
        config.save()
        messages.success(request, 'Auto-schedule resumed.')

    return redirect('inspections:template_detail', pk=config.template.pk)


@login_required
def schedule_cancel(request, pk):
    """Cancel inspection schedule"""

    schedule = get_object_or_404(InspectionSchedule, pk=pk)

    if schedule.status in ['CLOSED', 'LATE_CLOSE', 'CANCELLED']:
        messages.error(request, 'Cannot cancel CLOSED or already cancelled inspections!')
        return redirect('inspections:schedule_detail', pk=pk)

    if request.method == 'POST':
        schedule.status = 'CANCELLED'
        schedule.save()

        messages.success(request, f'Inspection {schedule.schedule_code} cancelled successfully!')
        return redirect('inspections:schedule_list')

    context = {
        'schedule': schedule
    }
    return render(request, 'inspections/schedule_cancel.html', context)


@login_required
def schedule_send_reminder(request, pk):
    """Send reminder for scheduled inspection"""

    schedule = get_object_or_404(InspectionSchedule, pk=pk)

    if schedule.status not in ['SCHEDULED', 'IN_PROGRESS', 'OVERDUE']:
        messages.error(request, 'Can only send reminders for scheduled or in-progress inspections!')
        return redirect('inspections:schedule_detail', pk=pk)

    schedule.reminder_sent = True
    schedule.reminder_sent_at = timezone.now()
    schedule.save()

    NotificationService.notify(
        content_object=schedule,
        notification_type='NOTIFY_INSPECTION',
        module='INSPECTION'
    )

    messages.success(request, f'Reminder sent to {schedule.assigned_to.get_full_name()}!')
    return redirect('inspections:schedule_detail', pk=pk)


@login_required
def schedule_delete(request, pk):
    """Delete an inspection schedule."""
    schedule = get_object_or_404(InspectionSchedule, pk=pk)

    if not (
        request.user.is_superuser or
        request.user.is_admin_user or
        request.user.has_permission('DELETE_INSPECTION')
    ):
        messages.error(request, 'You are not authorized to delete this inspection.')
        return redirect('inspections:schedule_list')

    if request.method == 'POST':
        schedule_code = schedule.schedule_code
        schedule.delete()
        messages.success(request, f'Inspection "{schedule_code}" deleted successfully.')
        return redirect('inspections:schedule_list')

    return redirect('inspections:schedule_list')


@login_required
def my_inspections(request):
    """View for HOD to see their assigned inspections"""

    if not request.user.has_permission('VIEW_INSPECTION'):
        messages.error(request, 'This page is only for HODs!')
        return redirect('inspections:inspection_dashboard')

    schedules = InspectionSchedule.objects.filter(
        assigned_to=request.user
    ).select_related('template', 'department').order_by('-created_at')

    # Filters
    status = request.GET.get('status')
    if status:
        schedules = schedules.filter(status=status)

    schedules = schedules.order_by('-created_at')

    # Pagination
    paginator = Paginator(schedules, 15)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    # Stats
    stats = {
        'scheduled': InspectionSchedule.objects.filter(
            assigned_to=request.user,
            status='SCHEDULED'
        ).count(),
        'in_progress': InspectionSchedule.objects.filter(
            assigned_to=request.user,
            status='IN_PROGRESS'
        ).count(),
        'CLOSED': InspectionSchedule.objects.filter(
            assigned_to=request.user,
            status__in=['CLOSED', 'CLOSED_LATE']
        ).count(),
        'overdue': InspectionSchedule.objects.filter(
            assigned_to=request.user,
            status='OVERDUE'
        ).count(),
    }

    context = {
        'page_obj': page_obj,
        'stats': stats,
        'selected_status': status,
        'status_choices': InspectionSchedule.STATUS_CHOICES
    }
    return render(request, 'inspections/my_inspections.html', context)


######################## inspection start ###################################
@login_required
def inspection_start(request, schedule_id):
    """HOD starts filling the inspection"""

    schedule = get_object_or_404(InspectionSchedule, pk=schedule_id)

    # Check permission - only assigned HOD can start
    if schedule.assigned_to != request.user:
        messages.error(request, 'You are not authorized to access this inspection!')
        return redirect('inspections:my_inspections')

    # Check if already CLOSED
    if schedule.status in ['CLOSED', 'LATE_CLOSE']:
        messages.warning(request, 'This inspection is already CLOSED!')
        return redirect('inspections:schedule_detail', pk=schedule.pk)

    # Update status to IN_PROGRESS
    if schedule.status == 'SCHEDULED':
        schedule.status = 'IN_PROGRESS'
        schedule.started_at = timezone.now()
        schedule.save()

    context = _build_inspection_form_context(schedule, request.user)
    return render(request, 'inspections/inspection_form.html', context)


def generate_finding_code(submission):
    """Generate unique finding code"""
    date_str = datetime.now().strftime('%Y%m')

    last_finding = InspectionFinding.objects.filter(
        finding_code__startswith=f"FIND-{date_str}"
    ).order_by('-finding_code').first()

    if last_finding:
        try:
            last_num = int(last_finding.finding_code.split('-')[-1])
            new_num = last_num + 1
        except (ValueError, IndexError):
            new_num = 1
    else:
        new_num = 1

    return f"FIND-{date_str}-{new_num:04d}"


def _get_inspection_completion_status(schedule):
    """Return the final status for a submitted inspection."""
    return 'CLOSED_LATE' if '[RESTARTED_FROM:' in (schedule.assignment_notes or '') else 'CLOSED'


def _get_selected_scope_ids(source_data, inspection_scope):
    def _clean_ids(values, available_qs):
        allowed_ids = set(available_qs.values_list('id', flat=True))
        resolved = []
        for raw_id in values or []:
            try:
                parsed_id = int(raw_id)
            except (TypeError, ValueError):
                continue
            if parsed_id in allowed_ids and parsed_id not in resolved:
                resolved.append(parsed_id)
        return resolved

    selected_plant_ids = _clean_ids(source_data.get('selected_plants', []), inspection_scope['plants'])
    selected_zone_ids = _clean_ids(
        source_data.get('selected_zones', []),
        inspection_scope['zones'].filter(plant_id__in=selected_plant_ids).distinct()
    )
    selected_location_ids = _clean_ids(
        source_data.get('selected_locations', []),
        inspection_scope['locations'].filter(zone_id__in=selected_zone_ids).distinct()
    )
    selected_sublocation_ids = _clean_ids(
        source_data.get('selected_sublocations', []),
        inspection_scope['sublocations'].filter(location_id__in=selected_location_ids).distinct()
    )

    return {
        'selected_plant_ids': selected_plant_ids,
        'selected_zone_ids': selected_zone_ids,
        'selected_location_ids': selected_location_ids,
        'selected_sublocation_ids': selected_sublocation_ids,
    }


def _build_inspection_form_context(
    schedule,
    user,
    *,
    source_data=None,
    field_errors=None,
    scope_errors=None,
    non_field_errors=None
):
    template_questions = TemplateQuestion.objects.filter(
        template=schedule.template
    ).select_related(
        'question',
        'question__category'
    )  # removed .order_by('display_order')

    inspection_scope = _get_inspection_scope(schedule, user)
    available_plants = inspection_scope['plants']
    available_zones = inspection_scope['zones']
    available_locations = inspection_scope['locations']
    available_sublocations = inspection_scope['sublocations']

    draft = getattr(schedule, 'draft', None)
    draft_data = draft.data if draft else {}
    active_source = source_data if source_data is not None else draft_data
    draft_photo_map = {}

    if draft:
        draft_photo_map = {
            photo.question_id: photo
            for photo in draft.photos.select_related('question').all()
        }

    selected_scope = _get_selected_scope_ids(active_source or {}, inspection_scope)
    if not active_source:
        if schedule.is_dynamic_area_assignment:
            selected_scope = {
                'selected_plant_ids': list(
                    available_plants.values_list('id', flat=True)
                ),
                'selected_zone_ids': [],
                'selected_location_ids': [],
                'selected_sublocation_ids': [],
            }
        else:
            selected_scope = {
                'selected_plant_ids': list(
                    available_plants.values_list('id', flat=True)
                ),
                'selected_zone_ids': list(
                    available_zones.values_list('id', flat=True)
                ),
                'selected_location_ids': list(
                    available_locations.values_list('id', flat=True)
                ),
                'selected_sublocation_ids': list(
                    available_sublocations.values_list('id', flat=True)
                ),
            }

    answers_by_question = (active_source or {}).get('answers', {})
    remarks_by_question = (active_source or {}).get('remarks', {})

    questions_by_category = defaultdict(list)
    for tq in template_questions:
        question_key = str(tq.question.id)
        tq.prefill_answer = answers_by_question.get(question_key, '')
        tq.prefill_remarks = remarks_by_question.get(question_key, '')
        tq.answer_error = (field_errors or {}).get(f'question_{tq.question.id}', '')
        tq.remarks_error = (field_errors or {}).get(f'remarks_{tq.question.id}', '')
        tq.photo_error = (field_errors or {}).get(f'photo_{tq.question.id}', '')
        tq.draft_photo = draft_photo_map.get(tq.question.id)
        questions_by_category[tq.question.category].append(tq)

    header_plants = available_plants
    header_zones = available_zones
    header_locations = available_locations
    header_sublocations = available_sublocations

    return {
        'schedule': schedule,
        'questions_by_category': dict(questions_by_category.items()),
        'total_questions': template_questions.count(),
        'available_plants': available_plants,
        'available_zones': available_zones,
        'available_locations': available_locations,
        'available_sublocations': available_sublocations,
        'header_plants': header_plants,
        'header_zones': header_zones,
        'header_locations': header_locations,
        'header_sublocations': header_sublocations,
        'selected_plant_ids': selected_scope['selected_plant_ids'],
        'selected_zone_ids': selected_scope['selected_zone_ids'],
        'selected_location_ids': selected_scope['selected_location_ids'],
        'selected_sublocation_ids': selected_scope['selected_sublocation_ids'],
        'allowed_plant_ids': list(available_plants.values_list('id', flat=True)),
        'allowed_zone_ids': list(available_zones.values_list('id', flat=True)),
        'allowed_location_ids': list(available_locations.values_list('id', flat=True)),
        'allowed_sublocation_ids': list(available_sublocations.values_list('id', flat=True)),
        'scope_errors': scope_errors or {},
        'non_field_errors': non_field_errors or [],
        'draft_exists': bool(draft),
    }


@login_required
def inspection_submit(request, schedule_id):
    """HOD submits the CLOSED inspection"""

    schedule = get_object_or_404(
        InspectionSchedule.objects.select_related('template', 'assigned_to', 'assigned_by').prefetch_related(
            'plants', 'zones', 'locations', 'sublocations'
        ),
        pk=schedule_id
    )

    # Check permission
    if schedule.assigned_to != request.user:
        messages.error(request, 'Unauthorized access!')
        return redirect('inspections:my_inspections')

    if request.method != 'POST':
        return redirect('inspections:inspection_start', schedule_id=schedule_id)
    try:
        inspection_scope = _get_inspection_scope(schedule, request.user)
        available_plants = inspection_scope['plants']
        available_zones = inspection_scope['zones']
        available_locations = inspection_scope['locations']
        available_sublocations = inspection_scope['sublocations']

        source_data = {
            'selected_plants': request.POST.getlist('selected_plants'),
            'selected_zones': request.POST.getlist('selected_zones'),
            'selected_locations': request.POST.getlist('selected_locations'),
            'selected_sublocations': request.POST.getlist('selected_sublocations'),
            'answers': {},
            'remarks': {},
        }

        template_questions = TemplateQuestion.objects.filter(
            template=schedule.template
        ).select_related('question')

        for tq in template_questions:
            question_id = str(tq.question.id)
            source_data['answers'][question_id] = request.POST.get(f'question_{question_id}', '')
            source_data['remarks'][question_id] = request.POST.get(f'remarks_{question_id}', '').strip()

        selected_scope = _get_selected_scope_ids(source_data, inspection_scope)
        selected_plant_ids = selected_scope['selected_plant_ids']
        selected_zone_ids = selected_scope['selected_zone_ids']
        selected_location_ids = selected_scope['selected_location_ids']
        selected_sublocation_ids = selected_scope['selected_sublocation_ids']

        if not schedule.is_dynamic_area_assignment:
            selected_plant_ids = selected_plant_ids or list(available_plants.values_list('id', flat=True))
            selected_zone_ids = selected_zone_ids or list(available_zones.values_list('id', flat=True))
            selected_location_ids = selected_location_ids or list(available_locations.values_list('id', flat=True))
            selected_sublocation_ids = selected_sublocation_ids or list(available_sublocations.values_list('id', flat=True))

        action = request.POST.get('form_action', 'submit')

        if action == 'draft':
            draft, _ = InspectionDraft.objects.update_or_create(
                schedule=schedule,
                defaults={
                    'saved_by': request.user,
                    'data': {
                        'selected_plants': selected_plant_ids,
                        'selected_zones': selected_zone_ids,
                        'selected_locations': selected_location_ids,
                        'selected_sublocations': selected_sublocation_ids,
                        'answers': source_data['answers'],
                        'remarks': source_data['remarks'],
                    }
                }
            )

            for tq in template_questions:
                photo = request.FILES.get(f'photo_{tq.question.id}')
                if photo:
                    InspectionDraftPhoto.objects.update_or_create(
                        draft=draft,
                        question=tq.question,
                        defaults={'photo': photo}
                    )

            messages.success(request, f'Draft saved for inspection {schedule.schedule_code}.')
            return redirect('inspections:inspection_start', schedule_id=schedule_id)

        field_errors = {}
        scope_errors = {}
        non_field_errors = []

        if available_plants.exists() and not selected_plant_ids:
            scope_errors['selected_plants'] = 'Please select at least one plant.'
        if available_zones.filter(plant_id__in=selected_plant_ids).exists() and not selected_zone_ids:
            scope_errors['selected_zones'] = 'Please select at least one zone.'
        if available_locations.filter(zone_id__in=selected_zone_ids).exists() and not selected_location_ids:
            scope_errors['selected_locations'] = 'Please select at least one location.'
        if available_sublocations.filter(location_id__in=selected_location_ids).exists() and not selected_sublocation_ids:
            scope_errors['selected_sublocations'] = 'Please select at least one sub-location.'

        draft = getattr(schedule, 'draft', None)
        draft_photo_map = {}
        if draft:
            draft_photo_map = {
                photo.question_id: photo
                for photo in draft.photos.select_related('question').all()
            }

        for tq in template_questions:
            question = tq.question
            question_id = question.id
            answer = source_data['answers'].get(str(question_id), '').strip()
            remarks = source_data['remarks'].get(str(question_id), '').strip()
            photo = request.FILES.get(f'photo_{question_id}')
            draft_photo = draft_photo_map.get(question_id)

            if tq.is_mandatory and not answer:
                field_errors[f'question_{question_id}'] = 'This answer is required.'
            if question.is_remarks_mandatory and not remarks:
                field_errors[f'remarks_{question_id}'] = 'Remarks are required.'
            if question.is_photo_required and not photo and not draft_photo:
                field_errors[f'photo_{question_id}'] = 'Photo evidence is required.'

        if scope_errors or field_errors:
            non_field_errors.append('Please correct the highlighted fields and submit again.')
            context = _build_inspection_form_context(
                schedule,
                request.user,
                source_data=source_data,
                field_errors=field_errors,
                scope_errors=scope_errors,
                non_field_errors=non_field_errors
            )
            return render(request, 'inspections/inspection_form.html', context)

        with transaction.atomic():
            submission = InspectionSubmission.objects.create(
                schedule=schedule,
                submitted_by=request.user,
                remarks=request.POST.get('overall_remarks', '').strip()
            )
            no_answers = []
            for tq in template_questions:
                question = tq.question
                question_id = str(question.id)
                answer = source_data['answers'].get(question_id, '').strip()
                remarks = source_data['remarks'].get(question_id, '').strip()
                uploaded_photo = request.FILES.get(f'photo_{question.id}')
                draft_photo = draft_photo_map.get(question.id)
                photo = uploaded_photo or (draft_photo.photo if draft_photo else None)

                if not answer:
                    continue

                response = InspectionResponse.objects.create(
                    submission=submission,
                    question=question,
                    answer=answer,
                    remarks=remarks,
                    photo=photo
                )
                if answer == 'No':
                    no_answers.append({'question': question, 'response': response})
                    if question.auto_generate_finding:
                        InspectionFinding.objects.create(
                            submission=submission,
                            question=question,
                            finding_code=generate_finding_code(submission),
                            description=f"Non-compliance found: {question.question_text}",
                            priority='HIGH' if question.is_critical else 'MEDIUM',
                            status='OPEN'
                        )
            submission.compliance_score = submission.calculate_compliance_score()
            submission.save()
            schedule.plants.set(Plant.objects.filter(id__in=selected_plant_ids, is_active=True))
            schedule.zones.set(Zone.objects.filter(id__in=selected_zone_ids, is_active=True))
            schedule.locations.set(Location.objects.filter(id__in=selected_location_ids, is_active=True))
            schedule.sublocations.set(SubLocation.objects.filter(id__in=selected_sublocation_ids, is_active=True))

            schedule.status = _get_inspection_completion_status(schedule)
            schedule.closed_at = timezone.now()
            schedule.save(update_fields=['status', 'closed_at'])

            InspectionDraft.objects.filter(schedule=schedule).delete()

            NotificationService.notify(
                content_object=submission,
                notification_type='INSPECTION_SUBMITTED',
                module='INSPECTION'
            )
            messages.success(
                request,
                f'Inspection {schedule.schedule_code} submitted successfully! Compliance Score: {submission.compliance_score}%'
            )
            return redirect('inspections:inspection_review', submission_id=submission.id)
    except Exception as e:
        messages.error(request, f'Inspection submission failed: {str(e)}')
        return redirect('inspections:inspection_start', schedule_id=schedule_id)


@login_required
def inspection_review(request, submission_id):
    """Review CLOSED inspection showing ALL answers and details."""

    submission = get_object_or_404(
        InspectionSubmission.objects
        .select_related('schedule', 'schedule__template', 'submitted_by')
        .prefetch_related('schedule__plants'),
        pk=submission_id
    )

    # Check permission
    if not (request.user.is_superuser or
            request.user == submission.submitted_by or
            request.user.can_access_inspection_module):
        messages.error(request, 'Unauthorized access!')
        return redirect('inspections:inspection_dashboard')

    # Get ALL responses for this submission, not just "No" answers.
    all_responses = submission.responses.select_related(
        'question',
        'question__category',
        'assigned_to',
        'assigned_by',
        'converted_to_hazard'
    ).order_by('question__category__category_name')  # Order for consistent display

    # Group all responses by category for structured display in the template.
    responses_by_category = defaultdict(list)

    for response in all_responses:
        responses_by_category[response.question.category].append(response)

    # Get all findings for this submission
    findings = InspectionFinding.objects.filter(
        submission=submission
    ).select_related('question', 'assigned_to')

    template_questions_count = TemplateQuestion.objects.filter(
        template=submission.schedule.template
    ).count()

    # Get all responses for statistics
    total_questions = all_responses.count()
    yes_count = all_responses.filter(answer='Yes').count()
    no_count = all_responses.filter(answer='No').count()
    na_count = all_responses.filter(answer='N/A').count()

    finding_response_map = {
        response.question_id: response
        for response in all_responses
    }

    for finding in findings:
        finding.review_response = finding_response_map.get(finding.question_id)

    context = {
        'submission': submission,
        'schedule': submission.schedule,
        'plants': submission.schedule.plants.all().order_by('name'),
        'zones': submission.schedule.zones.select_related('plant').all().order_by('plant__name', 'name'),
        'locations': submission.schedule.locations.select_related('zone', 'zone__plant').all().order_by('zone__plant__name', 'zone__name', 'name'),
        'sublocations': submission.schedule.sublocations.select_related('location', 'location__zone', 'location__zone__plant').all().order_by('location__zone__plant__name', 'location__zone__name', 'location__name', 'name'),
        'responses_by_category': dict(responses_by_category),
        'findings': findings,
        'total_questions': total_questions,
        'template_questions_count': template_questions_count,
        'unanswered_count': max(template_questions_count - total_questions, 0),
        'yes_count': yes_count,
        'no_count': no_count,
        'na_count': na_count,
        'compliance_score': submission.compliance_score,
    }

    return render(request, 'inspections/inspection_review.html', context)


# ====================================
# AJAX/API ENDPOINTS
# ====================================

@login_required
def get_zones_by_plant(request):
    """AJAX: Get zones for selected plant"""

    plant_id = request.GET.get('plant_id')

    if not plant_id:
        return JsonResponse({'zones': []})

    zones = Zone.objects.filter(plant_id=plant_id, is_active=True).values('id', 'name')

    return JsonResponse({'zones': list(zones)})


@login_required
def get_locations_by_zone(request):
    """AJAX: Get locations for selected zone"""

    zone_id = request.GET.get('zone_id')

    if not zone_id:
        return JsonResponse({'locations': []})

    locations = Location.objects.filter(zone_id=zone_id, is_active=True).values('id', 'name')

    return JsonResponse({'locations': list(locations)})


@login_required
def get_sublocations_by_location(request):
    """AJAX: Get sublocations for selected location"""

    location_id = request.GET.get('location_id')

    if not location_id:
        return JsonResponse({'sublocations': []})

    sublocations = SubLocation.objects.filter(
        location_id=location_id,
        is_active=True
    ).values('id', 'name')

    return JsonResponse({'sublocations': list(sublocations)})


@login_required
def get_questions_by_category(request):
    """AJAX: Get questions for selected category"""

    category_id = request.GET.get('category_id')
    template_id = request.GET.get('template_id')

    if not category_id:
        return JsonResponse({'questions': []})

    questions = InspectionQuestion.objects.filter(
        category_id=category_id,
        is_active=True
    )

    # Exclude questions already in template
    if template_id:
        existing_question_ids = TemplateQuestion.objects.filter(
            template_id=template_id
        ).values_list('question_id', flat=True)
        questions = questions.exclude(id__in=existing_question_ids)

    questions_data = questions.values('id', 'question_code', 'question_text')

    return JsonResponse({'questions': list(questions_data)})


@login_required
def get_template_inspection_type(request):

    template_id = request.GET.get('template_id')

    if not template_id:
        return JsonResponse({'success': False})

    try:
        template = InspectionTemplate.objects.get(id=template_id)

        return JsonResponse({
            'success': True,
            'inspection_type': template.inspection_type
        })

    except InspectionTemplate.DoesNotExist:
        return JsonResponse({'success': False})


@login_required
def no_answers_list(request):
    """
    Separate page showing all questions answered 'No'
    across all inspections with filters.

    Filters (all multi-select): Plant, Inspection Template, Category, Priority
    Other filters: From Date, To Date, Search
    """

    # Handle POST request for assignment
    if request.method == 'POST' and request.POST.get('action') == 'assign_responses':
        return handle_response_assignment(request)

    # Base queryset - all "No" responses
    no_responses = InspectionResponse.objects.filter(
        answer='No'
    ).select_related(
        'submission',
        'submission__schedule',
        'submission__schedule__assigned_to',
        'submission__submitted_by',
        'question',
        'question__category',
        'assigned_to',
        'assigned_by',
        'converted_to_hazard'
    ).prefetch_related('submission__schedule__plants')

    # ---------------------------------------------------------------
    # USER-BASED FILTERING
    # ---------------------------------------------------------------
    user_plants = request.user.get_all_plants()
    if user_plants:
        no_responses = no_responses.filter(
            Q(submission__schedule__plants__in=user_plants) |
            Q(submission__schedule__plants__isnull=True)
        ).distinct()
    else:
        no_responses = no_responses.none()

    is_admin = request.user.is_superuser or getattr(request.user, 'can_access_inspection_module', False)

    if not is_admin:
        no_responses = no_responses.filter(assigned_to=request.user)

    # ---------------------------------------------------------------
    # FILTERS (from GET params) — ALL MULTI-SELECT
    # ---------------------------------------------------------------
    raw_plant_ids = [p for p in request.GET.getlist('plants') if p.isdigit()]
    legacy_plant = request.GET.get('plant', '')
    if legacy_plant.isdigit() and legacy_plant not in raw_plant_ids:
        raw_plant_ids.append(legacy_plant)

    category_ids = [c for c in request.GET.getlist('category') if c.isdigit()]
    template_ids = [t for t in request.GET.getlist('templates') if t.isdigit()]
    priorities = [p for p in request.GET.getlist('priority') if p in ('critical', 'non_critical')]

    date_from = request.GET.get('date_from')
    date_to = request.GET.get('date_to')
    search = request.GET.get('search')

    # Plant (multi)
    if raw_plant_ids:
        no_responses = no_responses.filter(
            submission__schedule__plants__id__in=raw_plant_ids
        ).distinct()

    # Inspection template (multi)
    if template_ids:
        no_responses = no_responses.filter(
            submission__schedule__template_id__in=template_ids
        )

    # Category (multi)
    if category_ids:
        no_responses = no_responses.filter(
            question__category_id__in=category_ids
        )

    # Dates (__date so the whole selected day is included)
    if date_from:
        no_responses = no_responses.filter(answered_at__date__gte=date_from)

    if date_to:
        no_responses = no_responses.filter(answered_at__date__lte=date_to)

    # Priority: only one of the two selected narrows the list; both (or none) = all
    if set(priorities) == {'critical'}:
        no_responses = no_responses.filter(question__is_critical=True)
    elif set(priorities) == {'non_critical'}:
        no_responses = no_responses.filter(question__is_critical=False)

    if search:
        no_responses = no_responses.filter(
            Q(submission__schedule__schedule_code__icontains=search) |
            Q(submission__submitted_by__first_name__icontains=search) |
            Q(submission__submitted_by__last_name__icontains=search) |
            Q(question__question_text__icontains=search) |
            Q(question__question_code__icontains=search) |
            Q(remarks__icontains=search) |
            Q(converted_to_hazard__report_number__icontains=search)
        )

    no_responses = no_responses.order_by('-answered_at')

    # ---------------------------------------------------------------
    # STATISTICS
    # ---------------------------------------------------------------
    total_no_answers = no_responses.count()
    critical_no_answers = no_responses.filter(question__is_critical=True).count()
    converted_hazards_count = no_responses.filter(converted_to_hazard__isnull=False).count()

    # Group by category for summary
    category_summary = no_responses.values(
        'question__category__category_name',
        'question__category__id'
    ).annotate(
        count=Count('id')
    ).order_by('-count')

    # ---------------------------------------------------------------
    # PAGINATION
    # ---------------------------------------------------------------
    paginator = Paginator(no_responses, 25)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    # ---------------------------------------------------------------
    # AVAILABLE USERS (for assignment dropdown — admin only)
    # ---------------------------------------------------------------
    available_users = User.objects.none()
    if is_admin:
        response_plants_qs = no_responses.filter(
            submission__schedule__plants__isnull=False
        ).values_list(
            'submission__schedule__plants__id',
            flat=True
        ).distinct()

        if raw_plant_ids:
            response_plants_qs = [int(pid) for pid in raw_plant_ids]

        available_users = User.objects.filter(
            is_active=True,
            is_superuser=False,
        ).filter(
            Q(plant__id__in=response_plants_qs) |
            Q(assigned_plants__id__in=response_plants_qs)
        ).select_related('department', 'role', 'plant'
        ).distinct().order_by('first_name', 'last_name')

    # ---------------------------------------------------------------
    # FILTER DROPDOWN OPTIONS
    # ---------------------------------------------------------------
    if request.user.is_superuser:
        plants = Plant.objects.filter(is_active=True).order_by('name')
    else:
        plants = Plant.objects.filter(
            id__in=[p.id for p in user_plants],
            is_active=True
        ).order_by('name')

    categories = InspectionCategory.objects.filter(is_active=True).order_by('category_name')
    templates_qs = InspectionTemplate.objects.filter(is_active=True).order_by('template_name')

    # Preserve filters for pagination
    querydict = request.GET.copy()
    querydict.pop('page', None)
    querydict.pop('plant', None)   # drop legacy single-plant param

    selected_plant_ids = [int(p) for p in raw_plant_ids]
    selected_category_ids = [int(c) for c in category_ids]
    selected_template_ids = [int(t) for t in template_ids]

    def build_filter(label, field, icon, all_label, plural, queryset, label_attr, selected):
        return {
            'label': label,
            'field': field,
            'icon': icon,
            'all_label': all_label,
            'plural': plural,
            'has_selection': bool(selected),
            'options': [
                {
                    'value': str(obj.pk),
                    'label': getattr(obj, label_attr),
                    'checked': obj.pk in selected,
                }
                for obj in queryset
            ],
        }

    multi_filters = [
        build_filter('Plant', 'plants', 'fa-industry', 'All Plants', 'Plants',
                     plants, 'name', selected_plant_ids),
        build_filter('Inspection Template', 'templates', 'fa-clipboard-list',
                     'All Templates', 'Templates',
                     templates_qs, 'template_name', selected_template_ids),
        build_filter('Category', 'category', 'fa-layer-group',
                     'All Categories', 'Categories',
                     categories, 'category_name', selected_category_ids),
        {
            'label': 'Priority',
            'field': 'priority',
            'icon': 'fa-star',
            'all_label': 'All Items',
            'plural': 'Priorities',
            'has_selection': bool(priorities),
            'options': [
                {'value': 'critical', 'label': 'Critical Only', 'checked': 'critical' in priorities},
                {'value': 'non_critical', 'label': 'Non-Critical', 'checked': 'non_critical' in priorities},
            ],
        },
    ]
    hazard_categories = Hazard.HAZARD_CATEGORIES
    hazard_types = Hazard.HAZARD_TYPE_CHOICES
    context = {
        'page_obj': page_obj,
        'total_no_answers': total_no_answers,
        'critical_no_answers': critical_no_answers,
        'converted_hazards_count': converted_hazards_count,
        'category_summary': category_summary,
        'plants': plants,
        'hazard_categories': hazard_categories,
        'hazard_types': hazard_types,
        'categories': categories,

        # Multi-select filters (rendered by a loop in the template)
        'multi_filters': multi_filters,
        'selected_plant_ids': selected_plant_ids,

        # Other filters
        'date_from': date_from,
        'date_to': date_to,
        'search': search,

        'available_users': available_users,
        'is_admin': is_admin,
        'current_user': request.user,
        'querystring': querydict.urlencode(),
    }

    return render(request, 'inspections/no_answers_list.html', context)


def handle_response_assignment(request):
    """Helper function to handle the assignment logic"""

    # Check permission
    if not (request.user.is_superuser or request.user.can_access_inspection_module):
        messages.error(request, 'Only safety managers can assign non-compliances!')
        return redirect('inspections:no_answers_list')

    try:
        # Get form data
        selected_responses = request.POST.get('selected_responses', '')
        assigned_to_id = request.POST.get('assigned_to')
        assignment_remarks = request.POST.get('assignment_remarks', '').strip()

        # Validate
        if not selected_responses:
            messages.error(request, 'Please select at least one non-compliant item!')
            return redirect('inspections:no_answers_list')

        if not assigned_to_id:
            messages.error(request, 'Please select a person to assign these items to!')
            return redirect('inspections:no_answers_list')

        # Parse selected IDs
        response_ids = [int(id.strip()) for id in selected_responses.split(',') if id.strip()]

        if not response_ids:
            messages.error(request, 'No valid items selected!')
            return redirect('inspections:no_answers_list')

        # Get assigned user - verify they are from allowed plants
        assigned_to = get_object_or_404(User, pk=assigned_to_id, is_active=True)

        # For non-admin users, verify the assigned user belongs to their plant
        if not request.user.is_superuser and not request.user.can_access_inspection_module:
            user_plants = request.user.get_all_plants()
            if assigned_to.plant and assigned_to.plant not in user_plants:
                messages.error(request, 'You can only assign to users from your plants!')
                return redirect('inspections:no_answers_list')

        # Get responses
        responses = InspectionResponse.objects.filter(
            id__in=response_ids,
            answer='No'
        )

        # Filter only unassigned, unconverted responses
        valid_responses = responses.filter(
            assigned_to__isnull=True,
            converted_to_hazard__isnull=True
        )
        response_list = list(valid_responses)

        if not response_list:
            messages.error(request, 'All selected items are already assigned or converted!')
            return redirect('inspections:no_answers_list')

        assigned_count = len(response_list)

        # Bulk assign using transaction
        hazard_type = request.POST.get("hazard_type")
        hazard_category = request.POST.get("hazard_category")
        severity = request.POST.get("severity")
        immediate_action = request.POST.get("immediate_action", "")
        specific_location = request.POST.get("specific_location", "")

        with transaction.atomic():

            for response in response_list:
                response.assigned_to = assigned_to
                response.assigned_by = request.user
                response.assigned_at = timezone.now()
                response.assignment_remarks = assignment_remarks
                response.save()

                hazard = create_hazard_from_response(
                    response=response,
                    user=request.user,
                    hazard_type=hazard_type,
                    hazard_category=hazard_category,
                    severity=severity,
                    immediate_action=immediate_action,
                    specific_location=specific_location,
                )

                response.converted_to_hazard = hazard
                response.save(update_fields=["converted_to_hazard"])

        # Send notification
        try:
            first_response = response_list[0]
            NotificationService.notify(
                content_object=first_response,
                notification_type='INSPECTION_NONCOMPLIANCE_ASSIGNED',
                module='INSPECTION_NONCOMPLIANCE',
                extra_recipients=[assigned_to]
            )
        except Exception:
            logger.exception('Non-compliance assignment notification failed')

        from django.utils.safestring import mark_safe
        messages.success(
            request,
            mark_safe(
                f'<strong>✅ Assignment Successful!</strong><br>'
                f'<strong>{assigned_count}</strong> non-compliant item(s) assigned to '
                f'<strong>{assigned_to.get_full_name()}</strong>'
            )
        )

    except Exception as e:
        messages.error(request, f'Error assigning items: {str(e)}')

    return redirect('inspections:no_answers_list')


@login_required
def no_answers_by_question(request):
    """
    Show aggregated view: which questions get 'No' most frequently
    """

    # Get all "No" responses grouped by question
    question_stats = InspectionResponse.objects.filter(
        answer='No'
    ).values(
        'question__id',
        'question__question_code',
        'question__question_text',
        'question__category__category_name',
        'question__is_critical'
    ).annotate(
        no_count=Count('id')
    ).order_by('-no_count')

    # Apply filters if needed
    category_id = request.GET.get('category')
    if category_id:
        question_stats = question_stats.filter(
            question__category_id=category_id
        )

    # Pagination
    paginator = Paginator(question_stats, 20)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    categories = InspectionCategory.objects.filter(is_active=True)

    context = {
        'page_obj': page_obj,
        'categories': categories,
        'selected_category': category_id,
    }

    return render(request, 'inspections/no_answers_by_question.html', context)


def create_hazard_from_response(
    response,
    user,
    hazard_type,
    hazard_category,
    severity,
    immediate_action,
    specific_location,
):
    from apps.hazards.models import Hazard, HazardPhoto

    schedule = response.submission.schedule

    hazard = Hazard()

    # Reporter
    hazard.reported_by = user
    hazard.reporter_name = user.get_full_name()
    hazard.reporter_email = user.email
    hazard.reporter_phone = getattr(user, "phone", "") or ""

    hazard.hazard_type = hazard_type or "UC"
    hazard.hazard_category = hazard_category or "other"
    hazard.severity = severity or (
        "high" if response.question.is_critical else "medium"
    )

    hazard.plant = schedule.plants.first()
    hazard.zone = schedule.zones.first()
    hazard.location = schedule.locations.first()
    hazard.sublocation = schedule.sublocations.first()

    if specific_location:
        response.specific_location = specific_location
        response.save(update_fields=["specific_location"])

    category_name = response.question.category.category_name

    hazard.hazard_title = (
        f"Inspection Non-Compliance: "
        f"{category_name} - {response.question.question_code}"
    )

    description_parts = [
        f"Source: Inspection {schedule.schedule_code}",
        f"Inspection Date: {schedule.scheduled_date.strftime('%d %B %Y')}",
        f"Inspector: {response.submission.submitted_by.get_full_name()}",
        f"Question Code: {response.question.question_code}",
        f"Question: {response.question.question_text}",
        f"Category: {category_name}",
    ]

    if response.specific_location:
        description_parts.append(
            f"Specific Location: {response.specific_location}"
        )

    if response.question.reference_standard:
        description_parts.append(
            f"Reference Standard: {response.question.reference_standard}"
        )

    if response.remarks:
        description_parts.append(
            f"Inspector Remarks: {response.remarks}"
        )

    if response.assignment_remarks:
        description_parts.append(
            f"Assignment Notes: {response.assignment_remarks}"
        )

    hazard.hazard_description = "\n\n".join(description_parts)

    hazard.immediate_action = immediate_action

    hazard.incident_datetime = (
        response.answered_at
        or schedule.closed_at
        or timezone.now()
    )

    hazard.status = "REPORTED"
    hazard.approval_status = "PENDING"

    severity_days = {
        "low": 30,
        "medium": 15,
        "high": 7,
        "critical": 1,
    }

    hazard.action_deadline = (
        timezone.now().date()
        + timedelta(
            days=severity_days.get(hazard.severity, 15)
        )
    )

    hazard.save()

    if response.photo:
        HazardPhoto.objects.create(
            hazard=hazard,
            photo=response.photo,
            photo_type="evidence",
            description=(
                f"Photo from inspection "
                f"{schedule.schedule_code} - "
                f"{response.question.question_code}"
            ),
            uploaded_by=user,
        )

    NotificationService.notify(
        content_object=hazard,
        notification_type="HAZARD_REPORTED",
        module="HAZARD",
    )

    return hazard


@login_required
def convert_no_answer_to_hazard(request, response_id):
    """
    Convert an inspection 'No' answer into a hazard report via AJAX modal.
    Only the assigned person can convert.
    """
    response = InspectionResponse.objects.select_related(
        'submission',
        'submission__schedule',
        'question',
        'question__category',
        'assigned_to',
        'assigned_by'
    ).prefetch_related(
        'submission__schedule__plants',
        'submission__schedule__zones',
        'submission__schedule__locations',
        'submission__schedule__sublocations'
    ).get(pk=response_id, answer='No')

    # Only assigned person can convert
    if request.user != response.assigned_to:
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'error': 'Only the assigned person can convert this item!'}, status=403)
        messages.error(request, 'Only the assigned person can convert this item!')
        return redirect('inspections:no_answers_list')

    # Already converted
    if response.converted_to_hazard:
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({
                'success': False,
                'already_converted': True,
                'hazard_number': response.converted_to_hazard.report_number,
                'hazard_id': response.converted_to_hazard.id
            })
        return redirect('hazards:hazard_detail', pk=response.converted_to_hazard.id)

    # Not assigned yet
    if not response.assigned_to:
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'error': 'This item must be assigned before converting!'}, status=400)
        messages.error(request, 'This item must be assigned before converting!')
        return redirect('inspections:no_answers_list')

    if request.method == "POST":
        try:

            hazard = create_hazard_from_response(
                response=response,
                user=request.user,
                hazard_type=request.POST.get("hazard_type"),
                hazard_category=request.POST.get("hazard_category"),
                severity=request.POST.get("severity"),
                immediate_action=request.POST.get("immediate_action", ""),
                specific_location=request.POST.get("specific_location", "").strip(),
            )

            response.converted_to_hazard = hazard
            response.save(update_fields=["converted_to_hazard"])

            try:
                hazard_url = reverse(
                    "hazards:hazard_detail",
                    kwargs={"pk": hazard.pk},
                )
            except Exception:
                hazard_url = f"/hazards/{hazard.id}/"

            return JsonResponse({
                "success": True,
                "hazard_number": hazard.report_number,
                "hazard_id": hazard.id,
                "hazard_url": hazard_url,
                "message": f"Hazard {hazard.report_number} created successfully!"
            })

        except Exception as e:
            logger.exception('convert_no_answer_to_hazard failed')
            # Always return JSON for AJAX calls
            return JsonResponse({
                'success': False,
                'error': f'Server error: {str(e)}'
            }, status=500)

    # GET - not used anymore, redirect back
    return redirect('inspections:no_answers_list')
STATUS_GROUPS = {
    'assigned': ['SCHEDULED', 'IN_PROGRESS'],
    'closed': ['CLOSED', 'CLOSED_LATE'],
    'overdue': ['OVERDUE'],
}


def _status_aggregates():
    aggs = {
        key: Count('id', filter=Q(status__in=statuses), distinct=True)
        for key, statuses in STATUS_GROUPS.items()
    }
    aggs['total'] = Count('id', distinct=True)
    return aggs


def _chart_block(rows, noun, limit=None):
    """
    rows: list of dicts {name, assigned, closed, overdue, total}
    Returns labels + 3 data series + a 3-line live insight text.
    """
    rows = list(rows)
    if limit:
        rows = rows[:limit]

    lines = []
    for r in rows[:2]:
        lines.append(
            f"{r['name']} {noun} has {r['overdue']} overdue, "
            f"{r['closed']} closed, {r['assigned']} assigned."
        )
    if rows:
        lines.append(
            f"Total across {len(rows)} {noun}(s): "
            f"{sum(r['overdue'] for r in rows)} overdue, "
            f"{sum(r['closed'] for r in rows)} closed, "
            f"{sum(r['assigned'] for r in rows)} assigned."
        )
    else:
        lines.append('No data available for the selected filters.')

    return {
        'labels': [r['name'] for r in rows],
        'assigned': [r['assigned'] for r in rows],
        'closed': [r['closed'] for r in rows],
        'overdue': [r['overdue'] for r in rows],
        'insight': lines,
    }


def _last_n_months(today, n=12):
    """[(value 'YYYY-MM', label 'Month YYYY'), ...] newest first, no duplicates."""
    year, month = today.year, today.month
    options = []
    for _ in range(n):
        options.append({
            'value': f'{year}-{month:02d}',
            'label': datetime(year, month, 1).strftime('%B %Y'),
        })
        month -= 1
        if month == 0:
            month = 12
            year -= 1
    return options

STATUS_GROUPS = {
    'assigned': ['SCHEDULED', 'IN_PROGRESS'],
    'closed': ['CLOSED', 'CLOSED_LATE'],
    'overdue': ['OVERDUE'],
}


def _status_aggregates():
    aggs = {
        key: Count('id', filter=Q(status__in=statuses), distinct=True)
        for key, statuses in STATUS_GROUPS.items()
    }
    aggs['total'] = Count('id', distinct=True)
    return aggs


def _plant_chart_rows(schedules_qs, limit=30):
    """Plant analytics: schedule status counts per plant."""
    rows = (
        schedules_qs.order_by()   # clear Meta.ordering so GROUP BY stays clean
        .values('plants__id', name=Coalesce(
            'plants__name', Value('Unassigned', output_field=CharField())
        ))
        .annotate(**_status_aggregates())
        .order_by('-total', 'name')[:limit]
    )
    return [
        {
            'id': r['plants__id'], 'name': r['name'],
            'assigned': r['assigned'], 'closed': r['closed'],
            'overdue': r['overdue'], 'total': r['total'],
        }
        for r in rows
    ]


def _category_chart_rows(responses_qs, limit=30):
    """Category analytics: Yes / No / N/A answers per category."""
    rows = (
        responses_qs.order_by()
        .values('question__category_id', name=Coalesce(
            'question__category__category_name',
            Value('Uncategorised', output_field=CharField()),
        ))
        .annotate(
            yes=Count('id', filter=Q(answer='Yes')),
            no=Count('id', filter=Q(answer='No')),
            na=Count('id', filter=Q(answer='N/A')),
            total=Count('id'),
        )
        .order_by('-no', '-total', 'name')[:limit]
    )
    return [
        {
            'id': r['question__category_id'], 'name': r['name'],
            'yes': r['yes'], 'no': r['no'], 'na': r['na'], 'total': r['total'],
            'pct': round(r['yes'] * 100 / r['total'], 1) if r['total'] else 0,
        }
        for r in rows
    ]


def _template_chart_rows(submissions_qs, limit=30):
    """Template analytics: average compliance score vs required score."""
    rows = (
        submissions_qs.order_by()
        .values(
            'schedule__template_id',
            name=F('schedule__template__template_name'),
            target=F('schedule__template__min_compliance_score'),
        )
        .annotate(avg=Avg('compliance_score'), count=Count('id'))
        .order_by('-count', 'name')[:limit]
    )
    return [
        {
            'id': r['schedule__template_id'], 'name': r['name'],
            'score': round(float(r['avg'] or 0), 1),
            'target': round(float(r['target'] or 0), 1),
            'count': r['count'],
        }
        for r in rows
    ]


def _last_n_months(today, n=12):
    """[(value 'YYYY-MM', label 'Month YYYY'), ...] newest first, no duplicates."""
    year, month = today.year, today.month
    options = []
    for _ in range(n):
        options.append({
            'value': f'{year}-{month:02d}',
            'label': datetime(year, month, 1).strftime('%B %Y'),
        })
        month -= 1
        if month == 0:
            month = 12
            year -= 1
    return options

class InspectionDashboardView(LoginRequiredMixin, TemplateView):
    """
    Inspection dashboard with permission-gated plant filter.

    Access rules:
      - Admin / superuser / is_admin_user  -> all plants, plant filter visible
      - ACCESS_PLANT_INSPECTION_DATA       -> assigned plants' data, plant filter visible
      - Anyone else                        -> own assigned schedules only, plant filter HIDDEN

    Multi-value filters (when plant filter is visible):
      plants, zones, locations, sublocations, departments, templates, months.
    """
    template_name = 'inspections/pre_inspection_dashboard.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        request = self.request
        user = request.user
        today = timezone.now().date()

        # ============================================================
        # 1. PERMISSION GATE
        # ============================================================
        is_admin_user = (
            user.is_superuser
            or user.is_staff
            or getattr(user, 'is_admin_user', False)
        )
        can_view_plant_data = bool(
            is_admin_user
            or user.has_permission('ACCESS_PLANT_DATA')              
        )
        context['can_view_plant_data'] = can_view_plant_data

        # ============================================================
        # 2. HELPERS — parse multi-value query params
        # ============================================================
        def ids(name):
            return [v for v in request.GET.getlist(name) if v not in ('', None)]

        def int_ids(name):
            out = []
            for v in request.GET.getlist(name):
                if v and str(v).isdigit():
                    iv = int(v)
                    if iv not in out:
                        out.append(iv)
            return out

        # If user cannot see plant data, ignore plant/zone/location/sublocation
        # filters entirely from the URL — prevents URL tampering.
        if can_view_plant_data:
            raw_plant_ids = int_ids('plants')
            legacy_plant = request.GET.get('plant', '')
            if legacy_plant.isdigit() and int(legacy_plant) not in raw_plant_ids:
                raw_plant_ids.append(int(legacy_plant))

            selected_zone_ids = int_ids('zones')
            legacy_zone = request.GET.get('zone', '')
            if legacy_zone.isdigit() and int(legacy_zone) not in selected_zone_ids:
                selected_zone_ids.append(int(legacy_zone))

            selected_location_ids = int_ids('locations')
            legacy_location = request.GET.get('location', '')
            if legacy_location.isdigit() and int(legacy_location) not in selected_location_ids:
                selected_location_ids.append(int(legacy_location))

            selected_sublocation_ids = int_ids('sublocations')
            legacy_sublocation = request.GET.get('sublocation', '')
            if legacy_sublocation.isdigit() and int(legacy_sublocation) not in selected_sublocation_ids:
                selected_sublocation_ids.append(int(legacy_sublocation))
        else:
            raw_plant_ids = []
            selected_zone_ids = []
            selected_location_ids = []
            selected_sublocation_ids = []

        selected_department_ids = int_ids('departments')
        legacy_department = request.GET.get('department', '')
        if legacy_department.isdigit() and int(legacy_department) not in selected_department_ids:
            selected_department_ids.append(int(legacy_department))

        selected_template_ids = int_ids('templates')
        legacy_template = request.GET.get('template', '')
        if legacy_template.isdigit() and int(legacy_template) not in selected_template_ids:
            selected_template_ids.append(int(legacy_template))

        selected_month_ids = ids('months')
        legacy_month = request.GET.get('month', '')
        if legacy_month and legacy_month not in selected_month_ids:
            selected_month_ids.append(legacy_month)

        # Backwards-compatible aliases
        selected_zones = [str(z) for z in selected_zone_ids]
        selected_locations = [str(l) for l in selected_location_ids]
        selected_sublocations = [str(s) for s in selected_sublocation_ids]
        selected_departments = [str(d) for d in selected_department_ids]
        selected_templates = [str(t) for t in selected_template_ids]
        selected_months = list(selected_month_ids)

        # ============================================================
        # 3. ACCESSIBLE PLANTS
        # ============================================================
        if can_view_plant_data:
            if is_admin_user:
                accessible_plants = Plant.objects.filter(is_active=True)
            else:
                accessible_plants = user.assigned_plants.filter(is_active=True)
                if not accessible_plants.exists() and getattr(user, 'plant', None):
                    accessible_plants = Plant.objects.filter(
                        id=user.plant.id, is_active=True
                    )
                if not accessible_plants.exists():
                    accessible_plants = Plant.objects.none()
            allowed_plant_ids = set(accessible_plants.values_list('id', flat=True))
            selected_plant_ids = [
                int(p) for p in raw_plant_ids if int(p) in allowed_plant_ids
            ]
        else:
            # No permission: no accessible plants for the filter
            accessible_plants = Plant.objects.none()
            allowed_plant_ids = set()
            selected_plant_ids = []

        # ============================================================
        # 4. BASE SCHEDULE QUERYSET
        # ============================================================
        schedules_qs = (
            InspectionSchedule.objects
            .select_related('template', 'assigned_to', 'department')
            .prefetch_related('plants', 'zones', 'locations', 'sublocations')
        )

        if not can_view_plant_data:
            # No permission -> own schedules only
            schedules_qs = schedules_qs.filter(assigned_to=user)
        elif not is_admin_user:
            # Permission holder -> schedules within accessible plants
            if allowed_plant_ids:
                schedules_qs = schedules_qs.filter(
                    plants__id__in=allowed_plant_ids
                ).distinct()
            else:
                schedules_qs = schedules_qs.filter(assigned_to=user)

        # ============================================================
        # 5. APPLY MULTI-FILTERS
        # ============================================================
        if can_view_plant_data:
            if selected_plant_ids:
                schedules_qs = schedules_qs.filter(plants__id__in=selected_plant_ids)
            if selected_zone_ids:
                schedules_qs = schedules_qs.filter(zones__id__in=selected_zone_ids)
            if selected_location_ids:
                schedules_qs = schedules_qs.filter(locations__id__in=selected_location_ids)
            if selected_sublocation_ids:
                schedules_qs = schedules_qs.filter(sublocations__id__in=selected_sublocation_ids)

        if selected_department_ids:
            schedules_qs = schedules_qs.filter(department_id__in=selected_department_ids)

        if selected_template_ids:
            schedules_qs = schedules_qs.filter(template_id__in=selected_template_ids)

        if selected_month_ids:
            month_q = Q()
            has_any = False
            for mv in selected_month_ids:
                try:
                    y, m = map(int, mv.split('-'))
                    month_q |= Q(scheduled_date__year=y, scheduled_date__month=m)
                    has_any = True
                except (ValueError, TypeError):
                    continue
            if has_any:
                schedules_qs = schedules_qs.filter(month_q)

        schedules_qs = schedules_qs.distinct()

        # ============================================================
        # 6. KPI COUNTS
        # ============================================================
        completed_schedules = schedules_qs.filter(status__in=['CLOSED', 'CLOSED_LATE'])
        total_inspections = completed_schedules.count()

        open_schedules = schedules_qs.filter(
            status__in=['SCHEDULED', 'IN_PROGRESS']
        ).count()

        if selected_month_ids:
            this_month_inspections = completed_schedules.count()
        else:
            this_month_inspections = completed_schedules.filter(
                scheduled_date__year=today.year,
                scheduled_date__month=today.month,
            ).count()

        if len(selected_month_ids) == 1:
            try:
                y, m = map(int, selected_month_ids[0].split('-'))
                this_month_label = datetime(y, m, 1).strftime('%B %Y')
            except (ValueError, TypeError):
                this_month_label = today.strftime('%B %Y')
        elif len(selected_month_ids) > 1:
            this_month_label = f'{len(selected_month_ids)} Months'
        else:
            this_month_label = today.strftime('%B %Y')

        submissions_qs = InspectionSubmission.objects.filter(
            schedule__in=completed_schedules
        )
        avg_score = submissions_qs.aggregate(avg=Avg('compliance_score'))['avg']
        average_compliance_score = round(float(avg_score or 0), 1)

        # ============================================================
        # 7. OVERDUE LIST
        # ============================================================
        overdue_inspections = schedules_qs.filter(status='OVERDUE').order_by('due_date')[:10]

        # ============================================================
        # 8. COMPLETED SUBMISSIONS (paginated table)
        # ============================================================
        submissions_table_qs = (
            submissions_qs
            .select_related(
                'schedule',
                'schedule__template',
                'submitted_by',
            )
            .prefetch_related('schedule__plants')
            .order_by('-submitted_at')
        )

        paginator = Paginator(submissions_table_qs, 20)
        page_number = request.GET.get('page')
        page_obj = paginator.get_page(page_number)

        # ============================================================
        # 9. DROPDOWN OPTIONS
        # ============================================================
        # Plants — only if user has permission
        plants = accessible_plants.order_by('name') if can_view_plant_data else Plant.objects.none()

        if can_view_plant_data:
            zones_qs = Zone.objects.filter(is_active=True, plant__in=accessible_plants)
            if selected_plant_ids:
                zones_qs = zones_qs.filter(plant_id__in=selected_plant_ids)
            zones = zones_qs.order_by('name').values('id', 'name', 'plant_id')

            locations_qs = Location.objects.filter(
                is_active=True, zone__plant__in=accessible_plants
            )
            if selected_zone_ids:
                locations_qs = locations_qs.filter(zone_id__in=selected_zone_ids)
            elif selected_plant_ids:
                locations_qs = locations_qs.filter(zone__plant_id__in=selected_plant_ids)
            locations = locations_qs.order_by('name').values('id', 'name', 'zone_id')

            sublocations_qs = SubLocation.objects.filter(
                is_active=True, location__zone__plant__in=accessible_plants
            )
            if selected_location_ids:
                sublocations_qs = sublocations_qs.filter(location_id__in=selected_location_ids)
            elif selected_zone_ids:
                sublocations_qs = sublocations_qs.filter(location__zone_id__in=selected_zone_ids)
            elif selected_plant_ids:
                sublocations_qs = sublocations_qs.filter(
                    location__zone__plant_id__in=selected_plant_ids
                )
            sublocations = sublocations_qs.order_by('name').values('id', 'name', 'location_id')
        else:
            zones = Zone.objects.none().values('id', 'name', 'plant_id')
            locations = Location.objects.none().values('id', 'name', 'zone_id')
            sublocations = SubLocation.objects.none().values('id', 'name', 'location_id')

        all_departments = Department.objects.filter(is_active=True).order_by('name')
        all_templates = InspectionTemplate.objects.filter(is_active=True).order_by('template_name')
        month_options = _last_n_months(today, n=12)

        # ============================================================
        # 10. ACTIVE FILTER LABELS
        # ============================================================
        plant_name_map = dict(plants.values_list('id', 'name')) if can_view_plant_data else {}
        zone_name_map = {
            r['id']: r['name'] for r in Zone.objects.filter(
                id__in=selected_zone_ids
            ).values('id', 'name')
        } if selected_zone_ids else {}
        location_name_map = {
            r['id']: r['name'] for r in Location.objects.filter(
                id__in=selected_location_ids
            ).values('id', 'name')
        } if selected_location_ids else {}
        sublocation_name_map = {
            r['id']: r['name'] for r in SubLocation.objects.filter(
                id__in=selected_sublocation_ids
            ).values('id', 'name')
        } if selected_sublocation_ids else {}
        department_name_map = dict(
            Department.objects.filter(id__in=selected_department_ids)
            .values_list('id', 'name')
        ) if selected_department_ids else {}
        template_name_map = dict(
            InspectionTemplate.objects.filter(id__in=selected_template_ids)
            .values_list('id', 'template_name')
        ) if selected_template_ids else {}
        month_label_map = {m['value']: m['label'] for m in month_options}

        context['selected_plant_names'] = [
            plant_name_map.get(pid) for pid in selected_plant_ids if plant_name_map.get(pid)
        ]
        context['selected_zone_names'] = [
            zone_name_map.get(zid) for zid in selected_zone_ids if zone_name_map.get(zid)
        ]
        context['selected_location_names'] = [
            location_name_map.get(lid) for lid in selected_location_ids if location_name_map.get(lid)
        ]
        context['selected_sublocation_names'] = [
            sublocation_name_map.get(sid) for sid in selected_sublocation_ids if sublocation_name_map.get(sid)
        ]
        context['selected_department_names'] = [
            department_name_map.get(did) for did in selected_department_ids if department_name_map.get(did)
        ]
        context['selected_template_names'] = [
            template_name_map.get(tid) for tid in selected_template_ids if template_name_map.get(tid)
        ]
        context['selected_month_labels'] = [
            month_label_map.get(m) for m in selected_month_ids if month_label_map.get(m)
        ]

        def _label(names):
            if not names:
                return ''
            return names[0] if len(names) == 1 else f'{len(names)} Selected'

        context['selected_plant_name'] = _label(context['selected_plant_names'])
        context['selected_zone_name'] = _label(context['selected_zone_names'])
        context['selected_location_name'] = _label(context['selected_location_names'])
        context['selected_sublocation_name'] = _label(context['selected_sublocation_names'])
        context['selected_department_name'] = _label(context['selected_department_names'])
        context['selected_template_name'] = _label(context['selected_template_names'])
        context['selected_template_display'] = context['selected_template_name'] or 'All Templates'
        context['selected_month_label'] = _label(context['selected_month_labels'])

        context['has_active_filters'] = bool(
            (can_view_plant_data and (selected_plant_ids or selected_zone_ids
                                       or selected_location_ids or selected_sublocation_ids))
            or selected_department_ids
            or selected_template_ids
            or selected_month_ids
        )

        # ============================================================
        # 11. CHART DATA
        # ============================================================
        plant_chart_rows = _plant_chart_rows(schedules_qs, limit=30) if can_view_plant_data else []
        category_chart_rows = _category_chart_rows(
            InspectionResponse.objects.filter(submission__in=submissions_qs),
            limit=30,
        )
        template_chart_rows = _template_chart_rows(submissions_qs, limit=30)

        chart_data = {
            'plant': plant_chart_rows,
            'category': category_chart_rows,
            'template': template_chart_rows,
        }
        context['chart_data'] = chart_data
        context['plant_chart_data'] = bool(plant_chart_rows)
        context['category_chart_data'] = bool(category_chart_rows)
        context['template_chart_data'] = bool(template_chart_rows)

        # ============================================================
        # 12. PAGINATION QUERYSTRING
        # ============================================================
        query_params = request.GET.copy()
        query_params.pop('page', None)
        context['querystring'] = query_params.urlencode()

        # ============================================================
        # 13. FINAL CONTEXT
        # ============================================================
        context.update({
            # KPI
            'total_inspections': total_inspections,
            'open_schedules': open_schedules,
            'this_month_inspections': this_month_inspections,
            'this_month_label': this_month_label,
            'average_compliance_score': average_compliance_score,

            # Table
            'page_obj': page_obj,
            'overdue_inspections': overdue_inspections,

            # Dropdown options
            'plants': plants,
            'zones': zones,
            'locations': locations,
            'sublocations': sublocations,
            'all_departments': all_departments,
            'all_templates': all_templates,
            'month_options': month_options,

            # Selected values — plural (multi-checkbox)
            'selected_plant_ids': selected_plant_ids,
            'selected_zone_ids': selected_zone_ids,
            'selected_location_ids': selected_location_ids,
            'selected_sublocation_ids': selected_sublocation_ids,
            'selected_department_ids': selected_department_ids,
            'selected_template_ids': selected_template_ids,
            'selected_month_ids': selected_month_ids,

            # Legacy singular aliases
            'selected_zones': selected_zones,
            'selected_locations': selected_locations,
            'selected_sublocations': selected_sublocations,
            'selected_departments': selected_departments,
            'selected_templates': selected_templates,
            'selected_months': selected_months,
        })

        return context
    
@login_required   
def schedule_clone(request, pk):
    """
    Directly clones an inspection schedule upon request.

    It creates a new schedule with the same details but generates a new, unique
    schedule_code before saving. It then redirects to the new schedule.
    """
    # Fetch the original schedule to copy from.
    original_schedule = get_object_or_404(
        InspectionSchedule.objects.prefetch_related(
            'plants', 'zones', 'locations', 'sublocations', 'assigned_users'
        ),
        pk=pk
    )

    original_code = original_schedule.schedule_code
    new_schedule = _clone_schedule_as_scheduled(original_schedule)

    # Trigger a notification for the newly created schedule.
    NotificationService.notify(
        content_object=new_schedule,
        notification_type='INSPECTION_SCHEDULE',
        module='INSPECTION'
    )

    # Create a success message for the user.
    messages.success(
        request,
        f'Schedule "{original_code}" was successfully cloned! New Schedule Code: {new_schedule.schedule_code}'
    )

    return redirect('inspections:schedule_detail', pk=new_schedule.pk)


@login_required
def schedule_restart(request, pk):
    schedule = get_object_or_404(
        InspectionSchedule.objects.select_related('template', 'assigned_to'),
        pk=pk,
    )
    user = request.user

    if not (
        user.is_superuser
        or getattr(user, 'is_admin_user', False)
        or schedule.assigned_to_id == user.id
    ):
        messages.error(request, 'You are not authorized to restart this inspection!')
        return redirect('inspections:schedule_detail', pk=pk)

    if schedule.status != 'OVERDUE':
        messages.warning(
            request,
            f'Only OVERDUE inspections can be restarted '
            f'(current status: {schedule.get_status_display()}).'
        )
        return redirect('inspections:schedule_detail', pk=pk)

    if request.method != 'POST':
        messages.error(request, 'Invalid request. Use the Restart button.')
        return redirect('inspections:schedule_detail', pk=pk)

    try:
        with transaction.atomic():
            InspectionDraft.objects.filter(schedule=schedule).delete()
            InspectionSubmission.objects.filter(schedule=schedule).delete()

            default_offset = 7
            if schedule.auto_schedule_config_id:
                try:
                    default_offset = schedule.auto_schedule_config.due_date_offset_days or 7
                except Exception:
                    pass

            today = timezone.now().date()
            schedule.status = 'SCHEDULED'
            schedule.scheduled_date = today
            schedule.due_date = today + timedelta(days=default_offset)
            schedule.started_at = None
            schedule.closed_at = None
            schedule.reminder_sent = False
            schedule.reminder_sent_at = None
            schedule.save(update_fields=[
                'status', 'scheduled_date', 'due_date',
                'started_at', 'closed_at',
                'reminder_sent', 'reminder_sent_at',
            ])

        messages.success(
            request,
            f'Inspection {schedule.schedule_code} restarted. '
            f'New due date: {schedule.due_date.strftime("%d %b %Y")}.'
        )

        # Assignee → inspection form; admin → detail page
        if user.id == schedule.assigned_to_id:
            return redirect('inspections:inspection_start', schedule_id=schedule.pk)
        return redirect('inspections:schedule_detail', pk=pk)

    except Exception as exc:
        logger.exception('schedule_restart failed')
        messages.error(request, f'Failed to restart inspection: {exc}')
        return redirect('inspections:schedule_detail', pk=pk)
