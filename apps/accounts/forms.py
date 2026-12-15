from django import forms
from django.contrib.auth.forms import UserCreationForm, UserChangeForm as BaseUserChangeForm
from .models import User,Role
from apps.organizations.models import Plant, Zone, Location, SubLocation, Department

class UserCreationFormCustom(UserCreationForm):
    """Custom User Creation Form with all fields"""
    
    role = forms.ModelChoiceField(        
        queryset=Role.objects.all(),
        empty_label="Select Role",
        widget=forms.Select(attrs={'class': 'form-control'})
    )
    class Meta:
        model = User
        fields = [
            'first_name', 'last_name', 'email', 'phone',
            'username', 'employee_id', 'password1', 'password2',
            'date_of_birth', 'gender', 'employment_type', 
            'job_title', 'date_joined_company',
            'role', 'department',
        ]
        widgets = {
            'date_of_birth': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
            'date_joined_company': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
        }
    
    def __init__(self, *args, **kwargs):
        self.request = kwargs.pop('request', None)
        super().__init__(*args, **kwargs)

        self.fields['department'].queryset = Department.objects.filter(is_active=True)
        
        # Add Bootstrap classes to all fields
        for field_name, field in self.fields.items():
            if field.widget.__class__.__name__ != 'CheckboxInput':
                field.widget.attrs['class'] = 'form-control'
        
        # Make email required
        self.fields['email'].required = True
        self.fields['first_name'].required = True
        self.fields['last_name'].required = True

        self.fields['date_of_birth'].required = False
        self.fields['date_joined_company'].required = False
        if self.request:
            creator=self.request.user
            is_admin=creator.is_superuser or creator.is_admin_user or creator.has_permission('CAN_CREATE_USERS')

            if not is_admin:
                self.fields['role'].querset=Role.objects.none()
                self.fields['role'].required=False
                self.fields['role'].widget.attrs['disabled']='disabled'
                self.fields['role'].help_text="Role Assignment is restricted to admins only"

                #restrict department to creator's own department 
                if creator.department:
                    self.fields['department'].queryset = Department.objects.filter(id=creator.department.id)
                else:
                    self.fields['department'].queryset=Department.objects.none()

    def clean_email(self):
        email = self.cleaned_data.get('email')
        if User.objects.filter(email=email).exists():
            raise forms.ValidationError("This email is already registered!!")
        return email


class UserUpdateForm(BaseUserChangeForm):
    """Custom User Update Form"""

    password = None

    class Meta:
        model = User
        fields = [
            'first_name', 'last_name', 'email', 'phone',
            'username', 'employee_id',
            'date_of_birth', 'gender', 'employment_type',
            'job_title', 'date_joined_company',
            'role', 'department',
            # 'is_active' intentionally omitted —
            # toggled only via UserToggleActiveView (can_edit_users)
        ]
        widgets = {
            'date_of_birth': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
            'date_joined_company': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
        }

    def __init__(self, *args, **kwargs):
        self.request = kwargs.pop('request', None)
        super().__init__(*args, **kwargs)

        self.fields['department'].queryset = Department.objects.filter(is_active=True)

        # Add Bootstrap classes to all fields (except checkboxes)
        for field_name, field in self.fields.items():
            if field.widget.__class__.__name__ != 'CheckboxInput':
                field.widget.attrs['class'] = 'form-control'

        self.fields['email'].required = True
        self.fields['first_name'].required = True
        self.fields['last_name'].required = True
        self.fields['date_of_birth'].required = False
        self.fields['date_joined_company'].required = False

        # Decide whether this user may edit admin-only fields
        can_edit_admin_fields = False
        if self.request and self.request.user:
            req_user = self.request.user
            can_edit_admin_fields = (
                req_user.is_superuser
                or getattr(req_user, 'is_admin_user', False)
                or getattr(req_user, 'can_create_users', False)
                or getattr(req_user, 'can_edit_users', False)
            )

        if not can_edit_admin_fields:
            # Disable Role and Department for users without admin/edit permission
            self.fields['role'].disabled = True
            self.fields['department'].disabled = True

            self.fields['role'].help_text = (
                "You do not have permission to change the role."
            )
            self.fields['department'].help_text = (
                "You do not have permission to change the department."
            )

    def clean_email(self):
        email = self.cleaned_data.get("email")
        qs = User.objects.filter(email=email).exclude(pk=self.instance.pk)
        if qs.exists():
            raise forms.ValidationError('This email is already registered!!')
        return email