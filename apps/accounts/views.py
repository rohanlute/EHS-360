from django.contrib.auth.views import LoginView, LogoutView, PasswordResetConfirmView
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.template import context
from django.views import View
from django.views.generic import TemplateView, ListView, CreateView, UpdateView, DeleteView
from django.urls import reverse_lazy
from django.contrib import messages
from django.shortcuts import redirect, get_object_or_404, render
from django.http import JsonResponse
from django.db.models import Q
from django.contrib.auth import get_user_model, update_session_auth_hash
from django.contrib.contenttypes.models import ContentType
from .models import User,Role,Permissions
from .forms import UserCreationFormCustom, UserUpdateForm
from django.contrib.auth.tokens import default_token_generator
from django.utils.http import urlsafe_base64_encode
from django.utils.encoding import force_bytes
from django.urls import reverse
from apps.organizations.models import *
from django.utils import timezone
from apps.accidents.utils import get_incidents_for_user
from django.contrib.auth.forms import PasswordResetForm
from django.contrib.auth.tokens import default_token_generator
from django.utils.http import urlsafe_base64_encode
from django.utils.encoding import force_bytes
from django.core.mail import send_mail, EmailMultiAlternatives
from django.conf import settings
from django.template.loader import render_to_string
from django.urls import reverse
from django.contrib.admin.models import CHANGE, LogEntry

class CustomLoginView(LoginView):
    """Custom Login View for EHS-360"""
    template_name = 'accounts/login.html'
    redirect_authenticated_user = True

    def post(self, request, *args, **kwargs):
        username_or_email = request.POST.get('username')
        password = request.POST.get('password')

        if not username_or_email or not password:
            messages.error(request, 'Both fields are required.')
            return self.get(request, *args, **kwargs)

        if '@' in username_or_email:
            try:
                user_obj = User.objects.get(email__iexact=username_or_email)
                request.POST = request.POST.copy()
                request.POST['username'] = user_obj.username
            except User.DoesNotExist:
                messages.error(request, 'Invalid username/email or password.')
                return self.get(request, *args, **kwargs)

        return super().post(request, *args, **kwargs)

    def get_success_url(self):
        user = self.request.user
        
        # If superuser (created via createsuperuser), redirect to Django admin
        if user.is_superuser:
            return '/admin/'
        
        # Otherwise redirect to dashboard
        return reverse_lazy('dashboards:home')
    
    def form_valid(self, form):
        from django.contrib.sessions.backends.db import SessionStore
        from django.contrib.sessions.models import Session
        from django.utils import timezone
        
        user = form.get_user()
        
        # ============================================
        # SINGLE SESSION: Delete all previous sessions
        # for this user before creating a new one
        # ============================================
        active_sessions = Session.objects.filter(expire_date__gte=timezone.now())
        for session in active_sessions:
            session_data = session.get_decoded()
            # _auth_user_id stores the logged-in user's PK
            if str(session_data.get('_auth_user_id')) == str(user.pk):
                session.delete()
        
        # Check if superuser
        if user.is_superuser:
            messages.success(
                self.request, 
                f'Welcome, {user.get_full_name() or user.username}! Redirecting to Admin Panel...'
            )
        else:
            messages.success(
                self.request, 
                f'Welcome back, {user.get_full_name() or user.username}!'
            )
        
        return super().form_valid(form)
    
    def form_invalid(self, form):
        messages.error(
            self.request, 
            'Invalid username or password. Please try again.'
        )
        return super().form_invalid(form)

class ForgetPasswordView(View):
    template_name = 'accounts/forget_pass.html'

    def get(self, request):
        return render(request, self.template_name)

    def post(self, request):
        email = request.POST.get('email')

        if not email:
            messages.error(request, "Please enter your registered email address.")
            return redirect('forget_password')
        
        if not User.objects.filter(email=email).exists():
            messages.error(request, "This email is not register")
            return redirect('accounts:forget-password')

        form = PasswordResetForm({'email': email})
        if form.is_valid():
            form.save(
                request=request,
                use_https=request.is_secure(),
                from_email=None,
                email_template_name='accounts/password_reset_email.html',
                subject_template_name='accounts/password_reset_subject.txt',
            )

        messages.success(
            request,
            "If an account exists with this email, a password reset link has been sent."
        )
        return redirect('accounts:login')


class CustomLogoutView(LogoutView):
    next_page = reverse_lazy('accounts:login')
    http_method_names = ['get', 'post', 'options']

    def get(self, request, *args, **kwargs):
        return self.post(request, *args, **kwargs)


class AdminRequiredMixin(UserPassesTestMixin):
    """Mixin to require admin access"""
    
    def test_func(self):
        user = self.request.user
        return user.is_authenticated and (
            user.is_superuser or
            (user.role and user.role.name == 'ADMIN')
        )
    
    def handle_no_permission(self):
        messages.error(self.request, 'You do not have permission to access this page.')
        return redirect('dashboards:home')

class CanCreateUsersMixin(UserPassesTestMixin):
    def test_func(self):
        user=self.request.user
        return user.is_authenticated and(
            user.is_superuser or
            (user.role and user.role.name=='ADMIN') or
            user.can_create_users
        )
    def handle_no_permission(self):
        messages.error(self.request,'you do not have permission to create users.')
        return redirect('dashboards:home')

class ProfileView(LoginRequiredMixin, TemplateView):
    """User Profile View"""
    template_name = 'accounts/profile.html'
    login_url = 'accounts:login'
    
    def dispatch(self, request, *args, **kwargs):
        # Block superuser from accessing profile
        if request.user.is_superuser:
            messages.warning(request, 'Superadmin cannot access this page.')
            return redirect('/admin/')
        return super().dispatch(request, *args, **kwargs)
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['user'] = self.request.user
        return context


class UserListView(LoginRequiredMixin, CanCreateUsersMixin, ListView):
    """List all users - Only accessible by Admin"""
    model = User
    template_name = 'accounts/user_list.html'
    context_object_name = 'users'
    paginate_by = 20

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _base_queryset(self):
        """Queryset already scoped to what this user is allowed to see."""
        queryset = (
            User.objects
            .filter(is_superuser=False)
            .select_related('role')
            .order_by('-date_joined')
        )

        user = self.request.user
        viewer_is_admin = bool(user.is_superuser or getattr(user, 'is_admin_user', False))

        # Admin names should never appear for a non-admin viewer.
        if not viewer_is_admin:
            queryset = queryset.exclude(role__name__iexact='ADMIN')

        # Non-admins only see users tied to their own plants.
        if not viewer_is_admin:
            plant_ids = list(user.assigned_plants.values_list('id', flat=True))
            if getattr(user, 'plant_id', None):
                plant_ids.append(user.plant_id)

            # Scope by either plant link, so a user with a primary plant is
            # also visible even if they aren't in assigned_plants.
            queryset = queryset.filter(
                Q(plant_id__in=plant_ids) |
                Q(assigned_plants__id__in=plant_ids)
            ).distinct()

        return queryset

    def _selected_role_ids(self):
        """Collect ?roles=... values (multi) + legacy ?role=... (single)."""
        role_ids = []
        for raw in self.request.GET.getlist('roles'):
            if raw and str(raw).isdigit():
                iv = int(raw)
                if iv not in role_ids:
                    role_ids.append(iv)
        # legacy single param
        legacy = self.request.GET.get('role', '')
        if legacy and str(legacy).isdigit() and int(legacy) not in role_ids:
            role_ids.append(int(legacy))
        return role_ids

    def _selected_statuses(self):
        """Collect ?statuses=active&statuses=inactive + legacy ?status=..."""
        statuses = []
        for raw in self.request.GET.getlist('statuses'):
            if raw in ('active', 'inactive') and raw not in statuses:
                statuses.append(raw)
        legacy = self.request.GET.get('status', '')
        if legacy in ('active', 'inactive') and legacy not in statuses:
            statuses.append(legacy)
        return statuses

    # ------------------------------------------------------------------
    def get_queryset(self):
        queryset = self._base_queryset()

        # ---- Search ----
        search = self.request.GET.get('search', '').strip()
        if search:
            queryset = queryset.filter(
                Q(username__icontains=search) |
                Q(email__icontains=search) |
                Q(first_name__icontains=search) |
                Q(last_name__icontains=search) |
                Q(employee_id__icontains=search)
            )

        # ---- Multi-check roles ----
        role_ids = self._selected_role_ids()
        if role_ids:
            queryset = queryset.filter(role_id__in=role_ids)

        # ---- Multi-check statuses ----
        statuses = self._selected_statuses()
        if statuses and len(statuses) < 2:
            # Single status selected → filter
            if statuses == ['active']:
                queryset = queryset.filter(is_active=True)
            elif statuses == ['inactive']:
                queryset = queryset.filter(is_active=False)
        # If both (or none) are selected, no status filter is applied

        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        base = self._base_queryset()

        context['total_users'] = base.count()
        context['active_users'] = base.filter(is_active=True).count()
        context['inactive_users'] = base.filter(is_active=False).count()
        context['roles'] = Role.objects.all().order_by('name')

        context['search_query'] = self.request.GET.get('search', '')
        context['selected_role_ids'] = self._selected_role_ids()
        context['selected_statuses'] = self._selected_statuses()

        # Build a clean query string for pagination links
        query_params = self.request.GET.copy()
        query_params.pop('page', None)
        context['query_params'] = query_params.urlencode()

        return context


class UserCreateView(LoginRequiredMixin, CanCreateUsersMixin, CreateView):
    """Create new user — accessible by Admin OR users with can_create_users permission"""
    model = User
    form_class = UserCreationFormCustom
    template_name = 'accounts/user_create.html'
    success_url = reverse_lazy('accounts:user_list')

    def get_form_kwargs(self):
        """Pass request to form so it can restrict fields based on creator"""
        kwargs = super().get_form_kwargs()
        kwargs['request'] = self.request
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        creator = self.request.user
        is_admin = creator.is_superuser or creator.is_admin_user

        # Admin sees all plants, non-admin sees only their assigned plants
        if is_admin:
            context['all_plants'] = Plant.objects.filter(is_active=True).order_by('name')
        else:
            context['all_plants'] = creator.assigned_plants.filter(is_active=True).order_by('name')

        return context

    def form_valid(self, form):
        creator = self.request.user
        is_admin = creator.is_superuser or creator.is_admin_user

        user = form.save(commit=False)
        user.save()

        # ============================================
        # PLANT ASSIGNMENT
        # Admin → any plant | Non-admin → only their plants
        # ============================================
        assigned_plants = self.request.POST.getlist('assigned_plants')

        if not is_admin:
            # Security check: filter only plants the creator has access to
            creator_plant_ids = list(creator.assigned_plants.values_list('id', flat=True))
            if creator.plant:
                creator_plant_ids.append(creator.plant.id)
            
            # Only allow plants that belong to creator
            assigned_plants = [
                p for p in assigned_plants if int(p) in creator_plant_ids
            ]

        if assigned_plants:
            user.assigned_plants.set(assigned_plants)
            user.plant = Plant.objects.filter(id__in=assigned_plants).first()

        # ============================================
        # ZONE ASSIGNMENT
        # ============================================
        assigned_zones = self.request.POST.getlist('assigned_zones')

        if not is_admin:
            creator_zone_ids = list(creator.assigned_zones.values_list('id', flat=True))
            if creator.zone:
                creator_zone_ids.append(creator.zone.id)
            assigned_zones = [
                z for z in assigned_zones if int(z) in creator_zone_ids
            ]

        if assigned_zones:
            user.assigned_zones.set(assigned_zones)
            user.zone = Zone.objects.filter(id__in=assigned_zones).first()

        # ============================================
        # LOCATION ASSIGNMENT
        # ============================================
        assigned_locations = self.request.POST.getlist('assigned_locations')

        if not is_admin:
            creator_location_ids = list(creator.assigned_locations.values_list('id', flat=True))
            if creator.location:
                creator_location_ids.append(creator.location.id)
            assigned_locations = [
                l for l in assigned_locations if int(l) in creator_location_ids
            ]

        if assigned_locations:
            user.assigned_locations.set(assigned_locations)
            user.location = Location.objects.filter(id__in=assigned_locations).first()

        # ============================================
        # SUBLOCATION ASSIGNMENT
        # ============================================
        assigned_sublocations = self.request.POST.getlist('assigned_sublocations')

        if not is_admin:
            creator_sublocation_ids = list(creator.assigned_sublocations.values_list('id', flat=True))
            if creator.sublocation:
                creator_sublocation_ids.append(creator.sublocation.id)
            assigned_sublocations = [
                s for s in assigned_sublocations if int(s) in creator_sublocation_ids
            ]

        if assigned_sublocations:
            user.assigned_sublocations.set(assigned_sublocations)
            user.sublocation = SubLocation.objects.filter(id__in=assigned_sublocations).first()

        user.save()

        # Auto-sync permissions if role assigned
        if user.role:
            updated = user.sync_permissions_to_flags()
            messages.info(self.request, f'Synced {updated} permissions from {user.role.name} role')

        plant_count = user.assigned_plants.count()
        zone_count = user.assigned_zones.count()
        loc_count = user.assigned_locations.count()
        subloc_count = user.assigned_sublocations.count()

        messages.success(
            self.request,
            f'User "{user.get_full_name()}" created successfully! '
            f'Assigned: {plant_count} plant(s), {zone_count} zone(s), '
            f'{loc_count} location(s), {subloc_count} sub-location(s).'
        )

        return redirect(self.success_url)

    def form_invalid(self, form):
        messages.error(self.request, 'Please correct the errors below.')
        return super().form_invalid(form)


class UserUpdateView(LoginRequiredMixin, UpdateView):
    """Update user - Accessible by Admin OR users with can_edit_users permission"""
    model = User
    form_class = UserUpdateForm
    template_name = 'accounts/user_update.html'

    def dispatch(self, request, *args, **kwargs):
        if not (
            request.user.is_superuser
            or getattr(request.user, 'is_admin_user', False)
            or getattr(request.user, 'can_edit_users', False)
        ):
            messages.error(request, 'You do not have permission to edit users.')
            return redirect('dashboards:home')
        return super().dispatch(request, *args, **kwargs)

    def get_success_url(self):
        return reverse_lazy('accounts:user_detail', kwargs={'pk': self.object.pk})

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs.update({'request': self.request})
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.object

        context['all_plants'] = Plant.objects.filter(
            is_active=True
        ).order_by('name')

        context['user_assigned_plants'] = list(user.assigned_plants.values_list('id', flat=True))
        context['user_assigned_zones'] = list(user.assigned_zones.values_list('id', flat=True))
        context['user_assigned_locations'] = list(user.assigned_locations.values_list('id', flat=True))
        context['user_assigned_sublocations'] = list(user.assigned_sublocations.values_list('id', flat=True))

        if not self.request.user.is_superuser:
            context['user_assigned_plants_details'] = user.assigned_plants.all().order_by('name')
            context['user_assigned_zones_details'] = user.assigned_zones.all().order_by('name')
            context['user_assigned_locations_details'] = user.assigned_locations.all().order_by('name')
            context['user_assigned_sublocations_details'] = user.assigned_sublocations.all().order_by('name')

        context['can_edit_location_assignment'] = True
        context['cancel_url'] = (
            self.request.GET.get('next')
            or self.request.META.get('HTTP_REFERER')
            or '/'
        )
        req_user = self.request.user
        context['can_reset_password'] = (
            req_user.is_superuser or getattr(req_user, 'is_admin_user', False)
        )
        return context

    def form_valid(self, form):
        old_user = User.objects.get(pk=self.object.pk)
        old_role = old_user.role
        old_is_active = old_user.is_active

        user = form.save(commit=False)

        # ✅ Preserve is_active if the form does not include that field.
        #    This is what stops the "active → inactive" flip on every save.
        if 'is_active' not in form.fields:
            user.is_active = old_is_active

        user.save()

        # Save plant/zone/location assignments
        assigned_plants = self.request.POST.getlist('assigned_plants')

        # if not self.request.user.is_superuser:
        #     allowed_plant_ids = set(
        #         self.request.user.assigned_plants.values_list('id', flat=True)
        #     )
        #     assigned_plants = [
        #         str(pid) for pid in assigned_plants
        #         if int(pid) in allowed_plant_ids
        #     ]

        user.assigned_plants.set(assigned_plants)
        user.plant = Plant.objects.filter(id__in=assigned_plants).first()

        assigned_zones = self.request.POST.getlist('assigned_zones')
        user.assigned_zones.set(assigned_zones)
        user.zone = Zone.objects.filter(id__in=assigned_zones).first()

        assigned_locations = self.request.POST.getlist('assigned_locations')
        user.assigned_locations.set(assigned_locations)
        user.location = Location.objects.filter(id__in=assigned_locations).first()

        assigned_sublocations = self.request.POST.getlist('assigned_sublocations')
        user.assigned_sublocations.set(assigned_sublocations)
        user.sublocation = SubLocation.objects.filter(id__in=assigned_sublocations).first()

        user.save()

        # Only refresh session hash if the logged-in user edited THEMSELVES
        if user.pk == self.request.user.pk:
            update_session_auth_hash(self.request, self.request.user)

        # Sync permissions if the role changed
        if old_role != user.role:
            if user.role:
                updated = user.sync_permissions_to_flags()
                messages.info(
                    self.request,
                    f'Role changed! Synced {updated} permissions from {user.role.name}'
                )
            else:
                user.sync_permissions_to_flags()
                messages.info(self.request, 'Role removed. All permissions reset.')

        messages.success(self.request, f'User {user.username} updated successfully!')
        return redirect(self.get_success_url())

    def form_invalid(self, form):
        messages.error(self.request, 'Please correct the errors below.')
        return super().form_invalid(form)

    def get_queryset(self):
        user = self.request.user
        if user.is_superuser or getattr(user, 'is_admin_user', False) or getattr(user, 'can_edit_users', False):
            return User.objects.filter(is_superuser=False)
        return User.objects.filter(pk=user.pk)


class UserDeleteView(LoginRequiredMixin, AdminRequiredMixin, DeleteView):
    """Delete user - Only accessible by Admin"""
    model = User
    template_name = 'accounts/user_confirm_delete.html'
    success_url = reverse_lazy('accounts:user_list')
    
    def get_queryset(self):
        # Prevent deleting superuser accounts
        return User.objects.filter(is_superuser=False)
    
    def delete(self, request, *args, **kwargs):
        user = self.get_object()
        messages.success(request, f'User {user.username} deleted successfully!')
        return super().delete(request, *args, **kwargs)

class UserDetailView(LoginRequiredMixin, TemplateView):
    """View user details"""
    template_name = 'accounts/user_detail.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user_id = self.kwargs.get('pk')
        request_user = self.request.user

        # Only admins / users who can create users may view other users
        if not (request_user.is_superuser
                or request_user.is_admin_user
                or request_user.can_create_users):
            user_obj = get_object_or_404(User, pk=request_user.pk)
        else:
            user_obj = get_object_or_404(
                User.objects.filter(is_superuser=False), pk=user_id
            )

        context['user_detail'] = user_obj
        context['cancel_url'] = (
            self.request.GET.get('next')
            or self.request.META.get('HTTP_REFERER')
            or '/'
        )

        # ── Latest PASSWORD change only (not any other admin edit) ──
        last_password_log = (
            LogEntry.objects
            .filter(
                content_type=ContentType.objects.get_for_model(User),
                object_id=str(user_obj.pk),
                change_message='Password changed',
            )
            .select_related('user')
            .order_by('-action_time')
            .first()
        )

        context['password_changed_by'] = last_password_log.user if last_password_log else None
        context['password_changed_at'] = last_password_log.action_time if last_password_log else None

        return context

class UserToggleActiveView(LoginRequiredMixin, UserPassesTestMixin, TemplateView):
    """Toggle user active status — Admin OR users with can_edit_users"""

    def test_func(self):
        user = self.request.user
        return user.is_authenticated and (
            user.is_superuser or
            getattr(user, 'is_admin_user', False) or
            getattr(user, 'can_edit_users', False)
        )

    def handle_no_permission(self):
        messages.error(self.request, 'You do not have permission to activate/deactivate users.')
        return redirect('dashboards:home')

    def post(self, request, pk):
        user = get_object_or_404(
            User.objects.filter(is_superuser=False),
            pk=pk
        )

        user.is_active = not user.is_active
        user.save()

        status = 'activated' if user.is_active else 'deactivated'
        messages.success(request, f'User {user.username} has been {status}.')
        return redirect('accounts:user_list')
    

######## permission module i am creating   ###########################
# class UserPermissionsOnlyView(LoginRequiredMixin, AdminRequiredMixin, ListView):
#     """
#     Separate page ONLY for managing permissions
#     Shows users with checkboxes for module access and approval permissions
#     """
#     model = User
#     template_name = 'accounts/permissions_only.html'
#     context_object_name = 'users'
#     paginate_by = 15
    
#     def get_queryset(self):
#         queryset = User.objects.filter(is_active=True).exclude(
#             is_superuser=True
#         ).select_related('plant', 'department').order_by('first_name', 'last_name')
        
#         # Search filter
#         search = self.request.GET.get('search')
#         if search:
#             queryset = queryset.filter(
#                 Q(first_name__icontains=search) |
#                 Q(last_name__icontains=search) |
#                 Q(username__icontains=search) |
#                 Q(email__icontains=search) |
#                 Q(employee_id__icontains=search)
#             )
        
#         # Role filter
#         role = self.request.GET.get('role')
#         if role:
#             queryset = queryset.filter(role__name=role)
        
#         # Plant filter
#         plant_id = self.request.GET.get('plant')
#         if plant_id:
#             queryset = queryset.filter(plant_id=plant_id)
        
#         return queryset
    
#     def get_context_data(self, **kwargs):
#         context = super().get_context_data(**kwargs)
#         from apps.organizations.models import Plant
        
#         context['roles'] = Role.objects.all()
#         context['plants'] = Plant.objects.filter(is_active=True)
#         context['search_query'] = self.request.GET.get('search', '')
        
#         # Statistics
#         context['total_users'] = User.objects.filter(is_active=True).exclude(is_superuser=True).count()
#         context['users_with_incident_access'] = User.objects.filter(can_access_incident_module=True).count()
#         context['users_with_hazard_access'] = User.objects.filter(can_access_hazard_module=True).count()
#         context['hazard_approvers'] = User.objects.filter(can_approve_hazards=True).count()
#         context['incident_approvers'] = User.objects.filter(can_approve_incidents=True).count()
        
#         return context


# def update_user_permission(request, user_id):
#     """
#     AJAX endpoint to update a single permission for a user
#     """
#     if not (request.user.is_superuser or request.user.role.name == 'ADMIN' and request.user.role.name == 'ADMIN'):
#         return JsonResponse({'success': False, 'error': 'Permission denied'}, status=403)
    
#     if request.method == 'POST':
#         user = get_object_or_404(User, pk=user_id)
#         permission_field = request.POST.get('permission_field')
#         value = request.POST.get('value') == 'true'
        
#         # List of valid permission fields
#         valid_fields = [
#             'can_access_incident_module',
#             'can_access_hazard_module',
#             'can_access_inspection_module',
#             'can_access_audit_module',
#             'can_access_training_module',
#             'can_access_permit_module',
#             'can_access_observation_module',
#             'can_access_reports_module',
#             'can_approve_incidents',
#             'can_approve_hazards',
#             'can_approve_inspections',
#             'can_approve_permits',
#             'can_close_incidents',
#             'can_close_hazards',
#         ]
        
#         if permission_field in valid_fields:
#             setattr(user, permission_field, value)
#             user.save()
            
#             messages.success(
#                 request, 
#                 f"{'Granted' if value else 'Revoked'} {permission_field.replace('_', ' ').title()} for {user.get_full_name()}"
#             )
            
#             return JsonResponse({
#                 'success': True,
#                 'message': f"Permission updated for {user.get_full_name()}"
#             })
#         else:
#             return JsonResponse({'success': False, 'error': 'Invalid permission field'}, status=400)
    
#     return JsonResponse({'success': False, 'error': 'Invalid request'}, status=400)


# def bulk_update_permissions(request):
#     """
#     Bulk update permissions for multiple users
#     """
#     if not (request.user.is_superuser or request.user.role.name == 'ADMIN'):
#         messages.error(request, "You don't have permission to perform this action.")
#         return redirect('accounts:permissions_only')
    
#     if request.method == 'POST':
#         user_ids = request.POST.getlist('user_ids')
#         permission_field = request.POST.get('permission_field')
#         action = request.POST.get('action')  # 'grant' or 'revoke'
        
#         if not user_ids:
#             messages.error(request, "No users selected")
#             return redirect('accounts:permissions_only')
        
#         users = User.objects.filter(id__in=user_ids)
        
#         # List of valid permission fields
#         valid_fields = [
#             'can_access_incident_module',
#             'can_access_hazard_module',
#             'can_access_inspection_module',
#             'can_access_audit_module',
#             'can_access_training_module',
#             'can_access_permit_module',
#             'can_access_observation_module',
#             'can_access_reports_module',
#             'can_approve_incidents',
#             'can_approve_hazards',
#             'can_approve_inspections',
#             'can_approve_permits',
#             'can_close_incidents',
#             'can_close_hazards',
#         ]
        
#         if permission_field in valid_fields:
#             value = action == 'grant'
#             users.update(**{permission_field: value})
            
#             perm_name = permission_field.replace('_', ' ').replace('can ', '').title()
#             messages.success(
#                 request, 
#                 f"{action.title()}ed {perm_name} permission for {len(user_ids)} user(s)"
#             )
#         else:
#             messages.error(request, "Invalid permission field")
        
#         return redirect('accounts:permissions_only')
    
#     return redirect('accounts:permissions_only')  



class GetSubLocationsAjaxView(LoginRequiredMixin, View):
    """AJAX view to get sublocations for selected location"""
    
    def get(self, request):
        location_id = request.GET.get('location_id')
        sublocations = SubLocation.objects.filter(
            location_id=location_id, 
            is_active=True
        ).values('id', 'name', 'code')
        return JsonResponse(list(sublocations), safe=False)

# =======================
# Role and permission
#========================
class RolePermission(LoginRequiredMixin, TemplateView):
    template_name = 'roles/role_list.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['roles'] = Role.objects.all()
        return context
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        search = self.request.GET.get('search', '')
        roles = Role.objects.all()
        if search:
            roles = roles.filter(
                Q(name__icontains=search) |
                Q(description__icontains=search)
            )
        context['roles'] = roles
        context['search_query'] = search
        return context
    
class RoleCreateView(LoginRequiredMixin, TemplateView):
    """Assigning user roles"""
    template_name = 'roles/roles_permission.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['permission'] = Permissions.objects.all()
        return context

    def post(self, request):
        role_name = request.POST.get("role_name", "").strip()
        description = request.POST.get("description", "").strip()

        permission_ids = [
            pid for pid in request.POST.getlist("permissions") if pid
        ]

        if not role_name:
            messages.error(request, "Role name is required")
            return redirect('accounts:createrole')

        if Role.objects.filter(name=role_name).exists():
            messages.error(request, "Role name already exists")
            return redirect('accounts:createrole')

        role = Role.objects.create(
            name=role_name,
            description=description
        )

        if permission_ids:
            permissions = Permissions.objects.filter(id__in=permission_ids)
            role.permissions.set(permissions)

        messages.success(request, "Role created successfully")
        return redirect('accounts:role-list')
    
class RoleUpdateView(LoginRequiredMixin, TemplateView):
    """Update an existing role"""
    template_name = 'roles/roleupdate.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        role_id = self.kwargs.get('role_id')
        role = get_object_or_404(Role, id=role_id)

        context['role'] = role
        context['permission'] = Permissions.objects.all()
        context['role_permissions'] = role.permissions.values_list('id', flat=True)
        return context

    def post(self, request, *args, **kwargs):
        role_id = self.kwargs.get('role_id')
        role = get_object_or_404(Role, id=role_id)

        role_name = request.POST.get("role_name", "").strip()
        description = request.POST.get("description", "").strip()
        permission_ids = [
            pid for pid in request.POST.getlist("permissions") if pid
        ]

        if not role_name:
            messages.error(request, "Role name is required")
            return redirect('accounts:updaterole', role_id=role.id)

        if Role.objects.filter(name=role_name).exclude(id=role.id).exists():
            messages.error(request, "Role name already exists")
            return redirect('accounts:updaterole', role_id=role.id)

        role.name = role_name
        role.description = description
        role.save()
        
        if permission_ids:
            permissions = Permissions.objects.filter(id__in=permission_ids)
            role.permissions.set(permissions)
        else:
            role.permissions.clear()

        # ✅ NEW: Sync permissions to all users with this role
        affected_users = role.role_user.all()
        synced_count = 0
        for user in affected_users:
            user.sync_permissions_to_flags()
            synced_count += 1
        
        if synced_count > 0:
            messages.info(request, f"Synced permissions to {synced_count} user(s) with this role")

        messages.success(request, "Role updated successfully")
        return redirect('accounts:role-list')
    

###########################Role-permissin#############################

class RolePermissionsHierarchicalView(LoginRequiredMixin, AdminRequiredMixin, TemplateView):
    """Hierarchical permission management with module grouping"""
    template_name = 'roles/role_permissions_hierarchical.html'
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        role_id = self.kwargs.get('role_id')
        role = get_object_or_404(Role, id=role_id)
        
        context['role'] = role
        context['role_permission_ids'] = list(role.permissions.values_list('id', flat=True))
        
        # Group permissions by module
        modules = {}
        module_choices = dict(Permissions._meta.get_field('module').choices)
        
        for module_code, module_name in module_choices.items():
            # Get all permissions for this module
            module_perms = Permissions.objects.filter(
                module=module_code
            ).order_by('display_order')
            
            if module_perms.exists():
                # Separate module access from other permissions
                access_perm = module_perms.filter(permission_type='MODULE_ACCESS').first()
                other_perms = module_perms.exclude(permission_type='MODULE_ACCESS')
                
                # Check if role has access
                has_access = access_perm and (access_perm.id in context['role_permission_ids'])
                
                modules[module_code] = {
                    'name': module_name,
                    'access_permission': access_perm,
                    'has_access': has_access,
                    'permissions': other_perms
                }
        
        context['modules'] = modules
        
        return context


def toggle_module_access(request, role_id):
    """Toggle module access - grants/revokes parent permission"""
    if not (request.user.is_superuser or (request.user.role and request.user.role.name == 'ADMIN')):
        return JsonResponse({'success': False, 'error': 'Permission denied'}, status=403)
    
    if request.method == 'POST':
        role = get_object_or_404(Role, id=role_id)
        module_code = request.POST.get('module_code')
        action = request.POST.get('action')  # 'grant' or 'revoke'
        
        try:
            # Get module access permission
            access_perm = Permissions.objects.get(
                module=module_code,
                permission_type='MODULE_ACCESS'
            )
            
            if action == 'grant':
                # Grant module access
                role.permissions.add(access_perm)
                message = f"Granted access to {access_perm.name}"
                
            elif action == 'revoke':
                # Revoke module access AND all child permissions
                role.permissions.remove(access_perm)
                
                # Remove ALL permissions in this module
                module_perms = Permissions.objects.filter(module=module_code)
                role.permissions.remove(*module_perms)
                
                message = f"Revoked access to {access_perm.name} and all related permissions"
            else:
                return JsonResponse({'success': False, 'error': 'Invalid action'}, status=400)
            
            # ✅ NEW: Sync permissions to all users with this role
            affected_users = role.role_user.all()
            synced_count = 0
            for user in affected_users:
                user.sync_permissions_to_flags()
                synced_count += 1
            
            # Count users affected
            user_count = role.role_user.count()
            
            return JsonResponse({
                'success': True,
                'message': f"{message}. Synced permissions for {synced_count} user(s).",
                'module_code': module_code,
                'has_access': action == 'grant',
                'affected_users': user_count,
                'synced_users': synced_count
            })
            
        except Permissions.DoesNotExist:
            return JsonResponse({
                'success': False, 
                'error': 'Module access permission not found'
            }, status=404)
        except Exception as e:
            return JsonResponse({'success': False, 'error': str(e)}, status=500)
    
    return JsonResponse({'success': False, 'error': 'Invalid request'}, status=400)

def toggle_permission_in_module(request, role_id):
    """Toggle individual permission - only works if module access granted"""
    if not (request.user.is_superuser or (request.user.role and request.user.role.name == 'ADMIN')):
        return JsonResponse({'success': False, 'error': 'Permission denied'}, status=403)
    
    if request.method == 'POST':
        role = get_object_or_404(Role, id=role_id)
        permission_id = request.POST.get('permission_id')
        action = request.POST.get('action')  # 'add' or 'remove'
        
        try:
            permission = Permissions.objects.get(id=permission_id)
            
            # Check if role has module access
            has_module_access = role.permissions.filter(
                module=permission.module,
                permission_type='MODULE_ACCESS'
            ).exists()
            
            if not has_module_access and action == 'add':
                return JsonResponse({
                    'success': False,
                    'error': f'Must grant "{permission.module}" module access first'
                }, status=400)
            
            if action == 'add':
                role.permissions.add(permission)
                message = f"Added '{permission.name}'"
            elif action == 'remove':
                role.permissions.remove(permission)
                message = f"Removed '{permission.name}'"
            else:
                return JsonResponse({'success': False, 'error': 'Invalid action'}, status=400)
            
            # ✅ NEW: Sync permissions to all users with this role
            affected_users = role.role_user.all()
            synced_count = 0
            for user in affected_users:
                user.sync_permissions_to_flags()
                synced_count += 1
            
            return JsonResponse({
                'success': True,
                'message': f"{message}. Synced to {synced_count} user(s).",
                'permission_count': role.permissions.count(),
                'synced_users': synced_count
            })
            
        except Permissions.DoesNotExist:
            return JsonResponse({'success': False, 'error': 'Permission not found'}, status=404)
        except Exception as e:
            return JsonResponse({'success': False, 'error': str(e)}, status=500)
    
    return JsonResponse({'success': False, 'error': 'Invalid request'}, status=400)




###Download the excel for the user list 
import pandas as pd
from io import BytesIO
from django.http import HttpResponse
from openpyxl.styles import PatternFill, Font, Alignment, Border, Side
from openpyxl.utils import get_column_letter

class UserExportExcelView(LoginRequiredMixin, CanCreateUsersMixin, View):
    """Export all users to Excel"""

    def get(self, request):
        users = User.objects.filter(is_superuser=False).select_related(
            'role', 'plant', 'department'
        ).prefetch_related('assigned_plants').order_by('first_name', 'last_name')

        data = []
        for i, user in enumerate(users, start=1):
            assigned_plants = ", ".join(
                user.assigned_plants.values_list('name', flat=True)
            )
            data.append({
                '#': i,
                'Employee ID': user.employee_id or 'N/A',
                'Full Name': user.get_full_name(),
                'Username': user.username,
                'Email': user.email,
                'Role': user.role.name if user.role else 'No Role',
                'Status': 'Active' if user.is_active else 'Inactive',
                'Primary Plant': user.plant.name if user.plant else 'N/A',
                'Assigned Plants': assigned_plants or 'N/A',
                'Department': user.department.name if user.department else 'N/A',
                'Employment Type': user.get_employment_type_display(),
                'Job Title': user.job_title or 'N/A',
                'Date Joined Company': user.date_joined_company.strftime('%d-%m-%Y') if user.date_joined_company else 'N/A',
                'System Date Joined': user.date_joined.strftime('%d-%m-%Y') if user.date_joined else 'N/A',
            })

        df = pd.DataFrame(data)

        output = BytesIO()
        with pd.ExcelWriter(output, engine='openpyxl') as writer:
            df.to_excel(writer, index=False, sheet_name='Users')
            workbook = writer.book
            worksheet = writer.sheets['Users']

            # ── Header styling ──────────────────────────────
            header_fill = PatternFill(start_color='1E5FA8', end_color='1E5FA8', fill_type='solid')
            header_font = Font(bold=True, color='FFFFFF', size=11)
            header_align = Alignment(horizontal='center', vertical='center', wrap_text=True)
            thin_border = Border(
                left=Side(style='thin', color='CCCCCC'),
                right=Side(style='thin', color='CCCCCC'),
                top=Side(style='thin', color='CCCCCC'),
                bottom=Side(style='thin', color='CCCCCC'),
            )

            for col_num, col_name in enumerate(df.columns, start=1):
                cell = worksheet.cell(row=1, column=col_num)
                cell.fill = header_fill
                cell.font = header_font
                cell.alignment = header_align
                cell.border = thin_border

            # ── Row styling (alternating) ───────────────────
            even_fill = PatternFill(start_color='EAF2FB', end_color='EAF2FB', fill_type='solid')
            odd_fill  = PatternFill(start_color='FFFFFF', end_color='FFFFFF', fill_type='solid')
            row_font  = Font(size=10)
            row_align = Alignment(horizontal='left', vertical='center', wrap_text=False)

            for row_num in range(2, len(data) + 2):
                fill = even_fill if row_num % 2 == 0 else odd_fill
                for col_num in range(1, len(df.columns) + 1):
                    cell = worksheet.cell(row=row_num, column=col_num)
                    cell.fill = fill
                    cell.font = row_font
                    cell.alignment = row_align
                    cell.border = thin_border

            # ── Column widths ───────────────────────────────
            col_widths = {
                '#': 5, 'Employee ID': 14, 'Full Name': 22, 'Username': 16,
                'Email': 28, 'Role': 14, 'Status': 10, 'Primary Plant': 18,
                'Assigned Plants': 30, 'Department': 18, 'Employment Type': 16,
                'Job Title': 20, 'Date Joined Company': 20, 'System Date Joined': 20,
            }
            for col_num, col_name in enumerate(df.columns, start=1):
                width = col_widths.get(col_name, 15)
                worksheet.column_dimensions[get_column_letter(col_num)].width = width

            # ── Row height ──────────────────────────────────
            worksheet.row_dimensions[1].height = 35
            for row_num in range(2, len(data) + 2):
                worksheet.row_dimensions[row_num].height = 20

            # ── Freeze header ───────────────────────────────
            worksheet.freeze_panes = 'A2'

        output.seek(0)
        from datetime import date
        filename = f"users_export_{date.today().strftime('%Y-%m-%d')}.xlsx"

        response = HttpResponse(
            output.getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        return response
class AdminOpenResetPasswordView(LoginRequiredMixin, UserPassesTestMixin, View):
    """
    Admin clicks 'Reset Password' on user detail page.
    → Redirects to the forgot-password page with the target user's email pre-filled.
    """

    def test_func(self):
        user = self.request.user
        return user.is_authenticated and (
            user.is_superuser or getattr(user, 'is_admin_user', False)
        )

    def handle_no_permission(self):
        messages.error(self.request, 'You do not have permission to access this page.')
        return redirect('dashboards:home')

    def get(self, request, pk):
        target_user = get_object_or_404(
            User.objects.filter(is_superuser=False), pk=pk
        )

        if not target_user.email:
            messages.error(
                request,
                f'User "{target_user.get_full_name()}" has no email address on record.'
            )
            return redirect('accounts:user_detail', pk=pk)

        if not target_user.is_active:
            messages.error(
                request,
                f'User "{target_user.get_full_name()}" is inactive. '
                f'Activate the account before resetting the password.'
            )
            return redirect('accounts:user_detail', pk=pk)

        # Redirect to forgot-password page with prefilled email + admin flag
        url = (
            f"{reverse('accounts:forget-password')}"
            f"?email={target_user.email}"
            f"&admin_reset=1"
            f"&user_id={target_user.pk}"
        )
        return redirect(url)


class ForgetPasswordView(View):
    """
    Handles the forgot-password page in two modes:

    NORMAL USER FLOW
      - User enters email → reset link emailed to user.

    ADMIN-INITIATED FLOW
      - Admin arrives from the "Reset Password" button on user detail page.
      - Email is pre-filled and read-only.
      - THE SAME reset-link email is sent to BOTH the target user AND the admin.
      - Either party can click the link and set a new password.
    """

    template_name = 'accounts/forget_pass.html'

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _build_admin_context(self, request):
        is_admin_reset = request.GET.get('admin_reset') == '1'
        target_user_id = request.GET.get('user_id', '')

        target_user = None
        if is_admin_reset and target_user_id:
            target_user = User.objects.filter(pk=target_user_id).first()

        admin_mode = bool(is_admin_reset and target_user)

        return {
            'is_admin_reset': admin_mode,
            'prefill_email': target_user.email if admin_mode else '',
            'target_user': target_user if admin_mode else None,
        }

    def _send_reset_email(self, request, user_obj, recipients, admin_name=None):
        """
        Send the SAME reset-link email to every address in `recipients`.
        Works on any Django version — no reliance on PasswordResetForm.save(to_email=...).
        """
        if not recipients:
            return False, 'No recipients provided.'

        # Guard rails — mirror PasswordResetForm behaviour but with real errors
        if not user_obj.has_usable_password():
            return False, (
                f'User "{user_obj.get_full_name() or user_obj.username}" '
                f'has an unusable password. Set a temporary password first.'
            )

        if not user_obj.is_active:
            return False, (
                f'User "{user_obj.get_full_name() or user_obj.username}" is inactive.'
            )

        # Build uid, token, and reset link (same logic PasswordResetForm uses)
        uid = urlsafe_base64_encode(force_bytes(user_obj.pk))
        token = default_token_generator.make_token(user_obj)

        reset_path = reverse(
            'accounts:password_reset_confirm',
            kwargs={'uidb64': uid, 'token': token},
        )
        protocol = 'https' if request.is_secure() else 'http'
        domain = request.get_host()
        reset_link = f'{protocol}://{domain}{reset_path}'

        # Render subject + HTML
        subject = render_to_string(
            'accounts/password_reset_subject.txt',
            {'user': user_obj},
        ).strip()

        context = {
            'user': user_obj,
            'protocol': protocol,
            'domain': domain,
            'uid': uid,
            'token': token,
            'reset_link': reset_link,
            'admin_triggered': bool(admin_name),
            'admin_name': admin_name or '',
        }

        try:
            html_body = render_to_string('accounts/password_reset_email.html', context)
        except Exception as e:
            return False, f'Failed to render reset email template: {e}'

        text_body = (
            f'Hi {user_obj.get_full_name() or user_obj.username},\n\n'
            f'You requested a password reset for your I-Care account.\n\n'
            f'Click the link below to set a new password:\n\n'
            f'{reset_link}\n\n'
            f'If you did not request this, please ignore this email.\n'
            f'Your password will remain unchanged.\n\n'
            f'— I-Care Support Team'
        )

        # Send to every recipient in one SMTP transaction
        try:
            msg = EmailMultiAlternatives(
                subject=subject,
                body=text_body,
                from_email=None,          # uses DEFAULT_FROM_EMAIL
                to=recipients,            # ← user + admin in the same message
            )
            msg.attach_alternative(html_body, 'text/html')
            msg.send(fail_silently=False)
            return True, None
        except Exception as e:
            return False, f'{type(e).__name__}: {e}'

    # ------------------------------------------------------------------
    # HTTP handlers
    # ------------------------------------------------------------------
    def get(self, request):
        ctx = self._build_admin_context(request)
        return render(request, self.template_name, ctx)

    def post(self, request):
        email = (request.POST.get('email') or '').strip()
        is_admin_reset = request.POST.get('admin_reset') == '1'
        target_user_id = request.POST.get('user_id', '')

        if not email:
            messages.error(request, "Please enter a registered email address.")
            return redirect('accounts:forget-password')

        user_obj = User.objects.filter(email__iexact=email).first()
        if not user_obj:
            messages.error(request, "No account found with this email address.")
            return redirect('accounts:forget-password')

        if user_obj.is_superuser:
            messages.error(
                request,
                "Password reset for superuser accounts is not allowed from this page."
            )
            return redirect('accounts:forget-password')

        admin_name = None
        recipients = [user_obj.email]

        if is_admin_reset:
            # Verify the email actually belongs to the selected user
            if not target_user_id or str(user_obj.pk) != str(target_user_id):
                messages.error(request, "Invalid request. Email mismatch.")
                return redirect('accounts:forget-password')

            if not user_obj.is_active:
                messages.error(
                    request,
                    f'User "{user_obj.get_full_name()}" is inactive. Activate first.'
                )
                return redirect('accounts:user_detail', pk=user_obj.pk)

            # Permission check
            if not request.user.is_authenticated or not (
                request.user.is_superuser or getattr(request.user, 'is_admin_user', False)
            ):
                messages.error(request, "You do not have permission for this action.")
                return redirect('dashboards:home')

            admin_name = request.user.get_full_name() or request.user.username

            # ✅ Send the SAME reset email to admin as well
            if request.user.email and request.user.email.lower() != user_obj.email.lower():
                recipients.append(request.user.email)

        # -----------------------------------------------------------
        # Send identical reset email to all recipients (user + admin)
        # -----------------------------------------------------------
        sent, err = self._send_reset_email(
            request, user_obj, recipients, admin_name=admin_name
        )

        if not sent:
            messages.error(request, f'Failed to send reset email: {err}')
            if is_admin_reset:
                return redirect('accounts:user_detail', pk=user_obj.pk)
            return redirect('accounts:forget-password')

        # -----------------------------------------------------------
        # Feedback
        # -----------------------------------------------------------
        if is_admin_reset:
            messages.success(
                request,
                f'Password reset link sent to '
                f'{user_obj.get_full_name() or user_obj.username} ({user_obj.email}) '
                f'and to your email ({request.user.email}). '
                f'Either of you can click it to set a new password.'
            )
            return redirect('accounts:user_detail', pk=user_obj.pk)

        messages.success(
            request,
            'If an account exists with this email, a password reset link has been sent.'
        )
        return redirect('accounts:login')
class CustomPasswordResetConfirmView(PasswordResetConfirmView):
    template_name = 'accounts/password_reset_confirm.html'
    success_url = reverse_lazy('accounts:password_reset_complete')

    def form_valid(self, form):
        user = form.user
        # Person logged in on this browser (e.g. admin); otherwise the user themselves
        actor = self.request.user if self.request.user.is_authenticated else user

        response = super().form_valid(form)

        LogEntry.objects.create(
            user=actor,
            content_type=ContentType.objects.get_for_model(user),
            object_id=str(user.pk),
            object_repr=str(user)[:200],
            action_flag=CHANGE,
            change_message='Password changed',
        )

        try:
            self._send_password_changed_email(user)
        except Exception as e:
            import logging
            logging.getLogger('accounts').warning(
                'Password-changed email failed for %s: %s', user.username, e
            )
        return response

    def _send_password_changed_email(self, user):
        """Send a confirmation email that the password was changed."""
        subject = 'I-Care | Your Password Has Been Changed'

        text_body = (
            f'Hi {user.get_full_name() or user.username},\n\n'
            f'This is to confirm that the password for your I-Care account '
            f'({user.username}) was successfully changed on '
            f'{timezone.now().strftime("%B %d, %Y at %H:%M")}.\n\n'
            f'If you made this change, no further action is needed.\n\n'
            f'If you did NOT change your password, contact your administrator '
            f'immediately — your account may be compromised.\n\n'
            f'— I-Care Support Team'
        )

        html_body = render_to_string(
            'accounts/password_changed_email.html',
            {
                'user': user,
                'changed_at': timezone.now(),
            },
        )

        msg = EmailMultiAlternatives(
            subject=subject,
            body=text_body,
            from_email=None,
            to=[user.email],
        )
        msg.attach_alternative(html_body, 'text/html')
        msg.send(fail_silently=False)