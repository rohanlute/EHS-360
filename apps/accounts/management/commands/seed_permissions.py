from django.core.management.base import BaseCommand
from apps.accounts.models import Permissions

class Command(BaseCommand):
    help = 'Seeds Permission Master with hierarchical structure'

    def handle(self, *args, **kwargs):
        self.stdout.write(self.style.WARNING('Starting permission seed...'))
        
        permissions_data = [
            # (code, name, description, module, permission_type, display_order)

            # Dashboards
            ('ACCESS_DASHBOARD', 'Access Dashboard', 'Can access dashboards',
            'DASHBOARD', 'MODULE_ACCESS', 0),

            ('INJURY_DASHBOARD', 'Access Injury Dashboard',
            'Can access Injury dashboard',
            'DASHBOARD', 'VIEW', 1),

            ('HAZARD_DASHBOARD', 'Access Hazard Dashboard',
            'Can access Hazard dashboard',
            'DASHBOARD', 'VIEW', 2),

            ('INSPECTION_DASHBOARD', 'Access Inspection Dashboard',
            'Can access Inspection dashboard',
            'DASHBOARD', 'VIEW', 3),
            # === USER MANAGEMENT ===
            ('CAN_CREATE_USERS', 'Can Create Users', 'Can create users for their assigned plants only',
            None, 'MANAGE', 0),
            ('CAN_EDIT_USERS', 'Can Edit Users', 'Can edit users for their assigned plants only',
            None, 'MANAGE', 0),
            ('CAN_DELETE_USERS', 'Can Delete Users', 'Can delete users for their assigned plants only',
            None, 'MANAGE', 0),
            # === Organization Setup ===
            ('CAN_ACCESS_ORGANIZATION', 'Access Organization Setup', 'Can Access Organization Setup',None,'MANAGE',0),
            # === INJURY MODULE ===
            ('ACCESS_INJURY_MODULE', 'Access Injury Module', 'Can access injury module', 
             'INJURY', 'MODULE_ACCESS', 0),
            ('CREATE_INJURY', 'Create Injury', 'Can create injuries', 
             'INJURY', 'CREATE', 1),
            ('EDIT_INJURY', 'Edit Injury', 'Can edit injuries', 
             'INJURY', 'EDIT', 2),
            ('VIEW_INJURY', 'View Injury', 'Can view injuries', 
             'INJURY', 'VIEW', 3),
            # ('DELETE_INJURY', 'Delete Injury', 'Can delete injuries', 
            #  'INJURY', 'DELETE', 4),
            ('INVESTIGATE_INJURY', 'Investigate Injury', 'Can investigate injuries', 
             'INJURY', 'MANAGE', 4),
            ('ADD_INJURY_ACTION', 'Add Injury Action', 'Can add action items', 
             'INJURY', 'MANAGE', 5),
            ('APPROVE_INJURY', 'Approve Injury', 'Can approve injuries', 
             'INJURY', 'APPROVE', 6),
            ('CLOSE_INJURY', 'Close Injury', 'Can close injuries', 
             'INJURY', 'CLOSE', 7),
            ('EXPORT_INJURY_PDF','Export Injury PDF','Can export injuries pdf',
            'INJURY','EXPORT',8),
            ('ACCESS_PLANT_INJURY_DATA', 'Access Plant Injury Data',
            'Can view all Injury Reported items within their assigned plants',
            'INJURY', 'VIEW', 9),
            ('DELETE_INJURY','Delete Injury','Can delete injuries',
            'INJURY','DELETE',10),
            
            # === HAZARD MODULE ===
            ('ACCESS_HAZARD_MODULE', 'Access Hazard Module', 'Can access hazard module', 
             'HAZARD', 'MODULE_ACCESS', 0),
            ('CREATE_HAZARD', 'Create Hazard', 'Can create hazards', 
             'HAZARD', 'CREATE', 1),
            ('EDIT_HAZARD', 'Edit Hazard', 'Can edit hazards', 
             'HAZARD', 'EDIT', 2),
            ('VIEW_HAZARD', 'View Hazard', 'Can view hazards', 
             'HAZARD', 'VIEW', 3),
            # ('DELETE_HAZARD', 'Delete Hazard', 'Can delete hazards', 
            #  'HAZARD', 'DELETE', 4),
            ('ADD_HAZARD_ACTION', 'Add Hazard Action', 'Can add action items', 
             'HAZARD', 'MANAGE', 4),
            ('EDIT_HAZARD_ACTION', 'Edit Hazard Action', 'Can edit action items', 
             'HAZARD', 'MANAGE', 5),
            ('EXPORT_HAZARD_PDF','Export Hazard PDF','Can export hazards pdf',
            'HAZARD','EXPORT',6),
            ('ACCESS_PLANT_HAZARD_DATA', 'Access Plant Hazard Data',
            'Can view all Hazard Reported items within their assigned plants',
            'HAZARD', 'VIEW', 7),
            # ('DELETE_HAZARD_ACTION', 'Delete Hazard Action', 'Can delete action items', 
            #  'HAZARD', 'MANAGE', 6),
            # ('APPROVE_HAZARD', 'Approve Hazard', 'Can approve hazards', 
            #  'HAZARD', 'APPROVE', 7),
            # ('CLOSE_HAZARD', 'Close Hazard', 'Can close hazards', 
            #  'HAZARD', 'CLOSE', 8),
            
            # === INSPECTION MODULE ===
            ('ACCESS_INSPECTION_MODULE', 'Access Inspection Module', 'Can access inspection module', 
             'INSPECTION', 'MODULE_ACCESS', 0),
            ('CREATE_INSPECTION', 'Create Inspection', 'Can create inspections', 
             'INSPECTION', 'CREATE', 1),
            ('CONDUCT_INSPECTION', 'Conduct/My Inspection', 'Can conduct inspections', 
             'INSPECTION', 'MANAGE', 2),
            ('VIEW_INSPECTION', 'View Inspection', 'Can view inspections', 
             'INSPECTION', 'VIEW', 3),
            ('EXPORT_INSPECTION_PDF', 'Export Inspection PDF', 'Can export inspection pdfs',
             'INSPECTION', 'EXPORT', 4),
            # ('APPROVE_INSPECTION', 'Approve Inspection', 'Can approve inspections', 
            #  'INSPECTION', 'APPROVE', 4),
            ('VIEW_NO_ANSWER_ITEMS', 'View No Answer Items', 'Can view no answer assigned items',
            'INSPECTION', 'VIEW', 5),
            ('MANAGE_INSPECTION_CONFIGURATION', 'Manage Inspection Configuration', 'Can manage inspection configuration',
            'INSPECTION', 'MANAGE', 6),
            ('ACCESS_PLANT_DATA', 'Access Plant Inspection Data',
            'Can view all inspection schedules and records within their assigned plants',
            'INSPECTION', 'VIEW', 7),
            # === REPORTS MODULE ===
            # ('ACCESS_REPORTS_MODULE', 'Access Reports Module', 'Can access reports module', 
            #  'REPORTS', 'MODULE_ACCESS', 0),
            # ('GENERATE_REPORTS', 'Generate Reports', 'Can generate reports', 
            #  'REPORTS', 'MANAGE', 1),
            # ('VIEW_REPORTS', 'View Reports', 'Can view reports', 
            #  'REPORTS', 'VIEW', 2),
            # ('EXPORT_REPORTS', 'Export Reports', 'Can export reports', 
            #  'REPORTS', 'EXPORT', 3),
            
            # === ENV DATA MODULE ===
            ('ACCESS_ENV_DATA_MODULE', 'Access Env Data Module', 'Can access environmental data module', 
             'ENV_DATA', 'MODULE_ACCESS', 0),
            ('CREATE_ENV_DATA', 'Enter Env Data', 'Can enter environmental data', 
             'ENV_DATA', 'CREATE', 1),
            # ('EDIT_ENV_DATA', 'Edit Env Data', 'Can edit environmental data', 
            #  'ENV_DATA', 'EDIT', 2),
            ('VIEW_ENV_DATA', 'View Env Data', 'Can view environmental data', 
             'ENV_DATA', 'VIEW', 2),
            # ('DELETE_ENV_DATA', 'Delete Env Data', 'Can delete environmental data', 
            #  'ENV_DATA', 'DELETE', 4),
            # ('MANAGE_ENV_QUESTIONS', 'Manage Env Questions', 'Can manage questions', 
            #  'ENV_DATA', 'MANAGE', 4),
            # ('MANAGE_ENV_UNITS', 'Manage Units', 'Can manage units', 
            #  'ENV_DATA', 'MANAGE', 5),
            ('EXPORT_ENV_DATA', 'Export Env Data', 'Can export data', 
             'ENV_DATA', 'EXPORT', 3),
            
            # ==========================================================
            # INDUCTION MANAGEMENT
            # ==========================================================

            # Induction Dashboard and Scorecard
            ('ACCESS_INDUCTION', 'Access Induction',
            'Can access induction dashboard and scorecard',
            'INDUCTION', 'MODULE_ACCESS', 1),

            # Question Management
            ('ACCESS_INDUCTION_QUE', 'Access Induction Questions',
            'Can access and manage induction questions',
            'INDUCTION', 'MODULE_ACCESS', 2),

            # Video Management
            ('ACCESS_INDUCTION_VIDEO', 'Access Induction Videos',
            'Can access and manage induction videos',
            'INDUCTION', 'MODULE_ACCESS', 3),

            # Assign Questions - View
            ('VIEW_ASSIGN_QUE', 'View Assigned Questions',
            'Can view assigned induction questions',
            'INDUCTION', 'VIEW', 4),

            # Assign Questions - Add
            ('ADD/EDIT_ASSIGN_QUE', 'Add/Edit Assigned Questions',
            'Can assign and edit question assignments',
            'INDUCTION', 'CREATE', 5),
            
            #SUMMARY MODULE
            ('VIEW_SUMMARY', 'View Summary',
            'Can view summary information',
            'SUMMARY', 'VIEW', 1),

            # EMAIL CONFIGURATION MASTER
            ('ACCESS_EMAIL_CONFIGURATION',
            'Email Configuration Master',
            'Can create, view, edit and manage email configurations',
            'MANAGE',
            'MANAGE',
            10),
            
        ]

        created = 0
        updated = 0
        
        for code, name, desc, module, perm_type, order in permissions_data:
            perm, is_created = Permissions.objects.update_or_create(
                code=code,
                defaults={
                    'name': name,
                    'description': desc,
                    'module': module,
                    'permission_type': perm_type,
                    'display_order': order
                }
            )
            if is_created:
                created += 1
                self.stdout.write(self.style.SUCCESS(f'✓ Created: {code}'))
            else:
                updated += 1
                self.stdout.write(self.style.WARNING(f'⟳ Updated: {code}'))
        
        self.stdout.write(self.style.SUCCESS(f'\n✓ Created: {created}'))
        self.stdout.write(self.style.WARNING(f'⟳ Updated: {updated}'))
        self.stdout.write(self.style.SUCCESS(f'━ Total: {created + updated}\n'))
