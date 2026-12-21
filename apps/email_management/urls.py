from django.urls import path
from . import views

app_name = 'email_management'

urlpatterns = [
    path('', views.email_configuration_create, name='email_configuration_create'),
    path('configurations/',views.email_configuration_list,name='email_configuration_list'),
    path('configurations/<int:pk>/',views.email_configuration_detail,name='email_configuration_detail'),
    path('configuration/<int:pk>/edit/',views.email_configuration_edit,name='email_configuration_edit'),
    path('configuration/<int:pk>/toggle/',views.toggle_email_configuration,name='toggle_email_configuration'),

    path('api/plants/', views.email_plants_api, name='email_plants_api'),
    path('api/departments/', views.email_departments_api, name='email_departments_api'),
    path('api/roles/', views.email_roles_api, name='email_roles_api'),
    path('api/users/', views.email_users_api, name='email_users_api'),

    path('api/criteria/hazard/', views.email_hazard_criteria_api, name='email_hazard_criteria_api'),
    path('api/criteria/injury/', views.email_injury_criteria_api, name='email_injury_criteria_api'),
    path('api/criteria/inspection/', views.email_inspection_criteria_api, name='email_inspection_criteria_api'),


    path("configurations/<int:pk>/test-email/",views.test_summary_email,name="test_summary_email"),
]