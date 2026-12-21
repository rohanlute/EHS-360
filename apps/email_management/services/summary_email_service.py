
from collections import defaultdict

from django.db.models import Q, Count, Case, When, Value, F, CharField
from django.utils import timezone

from apps.hazards.models import Hazard
from apps.hazards.views import can_view_plant_data
from apps.accidents.models import Incident, IncidentType
from apps.inspections.models import InspectionSchedule, InspectionTemplate
from apps.organizations.models import Plant


class SummaryEmailService:
    """
    Builds a recipient-specific EHS Summary Report.

    Plant data is restricted by:
      1. Recipient's current active assigned plants.
      2. Configuration-selected plants, when selected.
      3. Recipient's module-specific plant permission.

    My Data is always restricted to the recipient.
    """

    HAZARD_STATUSES = [
        "REPORTED",
        "ACTION_ASSIGNED",
        "CLOSED",
        "OVERDUE",
        "CLOSED_LATE",
    ]

    INSPECTION_STATUSES = [
        ("SCHEDULED", "Scheduled"),
        ("IN_PROGRESS", "In Progress"),
        ("OVERDUE", "Overdue"),
        ("CLOSED", "Closed"),
        ("CLOSED_LATE", "Closed Late"),
        ("CANCELLED", "Cancelled"),
    ]

    def __init__(self, user, configuration):
        self.user = user
        self.configuration = configuration
        self.criteria = configuration.criteria or {}

        self.plants = self._get_authorized_plants()
        self.plant_ids = [p.id for p in self.plants]

    # ---------------------------------------------------------
    # PLANT ACCESS
    # ---------------------------------------------------------

    def _get_user_plant_ids(self):
        user = self.user

        ids = set()

        if hasattr(user, "get_all_plants"):
            ids.update(
                p.id for p in user.get_all_plants()
            )

        if getattr(user, "plant_id", None):
            ids.add(user.plant_id)

        return ids

    def _get_authorized_plants(self):
        """
        Configuration plants can narrow access but cannot grant access.
        """

        assigned_ids = self._get_user_plant_ids()

        qs = Plant.objects.filter(
            id__in=assigned_ids,
            is_active=True
        )

        selected_ids = set(
            self.configuration.plants.values_list(
                "id", flat=True
            )
        )

        if selected_ids:
            qs = qs.filter(id__in=selected_ids)

        return list(qs.order_by("name"))

    @staticmethod
    def _has_permission(user, permission):
        try:
            return bool(user.has_permission(permission))
        except Exception:
            return False

    def _can_view_hazard_plants(self):
        try:
            return bool(can_view_plant_data(self.user))
        except Exception:
            return False

    def _can_view_injury_plants(self):
        return self._has_permission(
            self.user,
            "ACCESS_PLANT_INJURY_DATA"
        )

    def _can_view_inspection_plants(self):
        return self._has_permission(
            self.user,
            "ACCESS_PLANT_DATA"
        )

    # ---------------------------------------------------------
    # CRITERIA HELPERS
    # ---------------------------------------------------------

    @staticmethod
    def _values(criteria, key):
        values = criteria.get(key, [])

        if not isinstance(values, list):
            return []

        return [
            str(value)
            for value in values
            if str(value).strip()
        ]

    @staticmethod
    def _integer_values(criteria, key):
        result = []

        for value in criteria:
            try:
                result.append(int(value))
            except (TypeError, ValueError):
                continue

        return result

    def _apply_reporter_filters(self, qs):
        """
        Department and role filters follow SummaryView:
        they refer to the reporting user.
        """

        dept_ids = self._integer_values(
            self.criteria.get("department", []),
            "department"
        )

        role_names = self._values(
            self.criteria,
            "role"
        )

        user_ids = self._integer_values(
            self.criteria.get("user", []),
            "user"
        )

        if dept_ids:
            qs = qs.filter(
                reported_by__department_id__in=dept_ids
            )

        if role_names:
            qs = qs.filter(
                reported_by__role__name__in=role_names
            )

        if user_ids:
            qs = qs.filter(
                reported_by_id__in=user_ids
            )

        return qs

    # ---------------------------------------------------------
    # HAZARD
    # ---------------------------------------------------------

    def _hazard_queryset(self, plant_ids=None, my_data=False):
        qs = Hazard.objects.all()

        if my_data:
            qs = qs.filter(
                reported_by=self.user
            )
        else:
            qs = qs.filter(
                plant_id__in=plant_ids or []
            )

        criteria = self.criteria.get("hazard", {})

        types = self._values(criteria, "type")
        risks = self._values(criteria, "risk")

        if types:
            qs = qs.filter(
                hazard_type__in=types
            )

        if risks:
            qs = qs.filter(
                severity__in=risks
            )

        qs = self._apply_reporter_filters(qs)

        return qs.prefetch_related("action_items")

    def _hazard_aggregate(self, qs):
        cells = defaultdict(
            lambda: defaultdict(int)
        )

        for hazard in qs:
            status = hazard.effective_status

            if status not in self.HAZARD_STATUSES:
                status = "REPORTED"

            cells[
                (hazard.hazard_type, hazard.severity)
            ][status] += 1

        return cells

    def _hazard_table(self, cells):
        blocks = []
        grand = {
            status: 0
            for status in self.HAZARD_STATUSES
        }

        for index, (hazard_type, label) in enumerate(
            Hazard.HAZARD_TYPE_CHOICES,
            start=1
        ):
            sub_counts = {
                status: 0
                for status in self.HAZARD_STATUSES
            }

            rows = []

            for severity, severity_label in Hazard.SEVERITY_CHOICES:
                counts = {
                    status: cells.get(
                        (hazard_type, severity), {}
                    ).get(status, 0)
                    for status in self.HAZARD_STATUSES
                }

                for status in self.HAZARD_STATUSES:
                    sub_counts[status] += counts[status]

                rows.append({
                    "label": severity_label,
                    "counts": counts,
                    "total": sum(counts.values()),
                    "hazard_type": hazard_type,
                    "severity": severity,
                })

            for status in self.HAZARD_STATUSES:
                grand[status] += sub_counts[status]

            blocks.append({
                "index": index,
                "label": label,
                "hazard_type": hazard_type,
                "sub_rows": rows,
                "sub_counts": sub_counts,
                "sub_total": sum(sub_counts.values()),
            })

        return {
            "blocks": blocks,
            "statuses": self.HAZARD_STATUSES,
            "grand_counts": grand,
            "grand_total": sum(grand.values()),
        }

    def _hazard_module(self):
        can_plant = self._can_view_hazard_plants()

        module = {
            "can_plant": can_plant,
            "plants": [],
            "total": None,
            "my": None,
        }

        if can_plant and self.plant_ids:
            qs = self._hazard_queryset(
                plant_ids=self.plant_ids
            )

            all_cells = self._hazard_aggregate(qs)

            total_cells = defaultdict(
                lambda: defaultdict(int)
            )

            for hazard_type_severity, counts in all_cells.items():
                for status, count in counts.items():
                    total_cells[hazard_type_severity][status] += count

            module["total"] = self._hazard_table(
                total_cells
            )

            for plant in self.plants:
                plant_qs = self._hazard_queryset(
                    plant_ids=[plant.id]
                )

                module["plants"].append({
                    "id": plant.id,
                    "name": plant.name,
                    "data": self._hazard_table(
                        self._hazard_aggregate(plant_qs)
                    ),
                })

        my_qs = self._hazard_queryset(
            my_data=True
        )

        module["my"] = self._hazard_table(
            self._hazard_aggregate(my_qs)
        )

        return module

    # ---------------------------------------------------------
    # INJURY
    # ---------------------------------------------------------

    def _injury_queryset(self, plant_ids=None, my_data=False):
        qs = Incident.objects.all()

        if my_data:
            qs = qs.filter(
                reported_by=self.user
            )
        else:
            qs = qs.filter(
                plant_id__in=plant_ids or []
            )

        criteria = self.criteria.get("injury", {})

        type_ids = self._integer_values(
            self._values(criteria, "type"),
            "type"
        )

        statuses = self._values(
            criteria,
            "status"
        )

        if type_ids:
            qs = qs.filter(
                incident_type_id__in=type_ids
            )

        if statuses:
            qs = qs.filter(
                status__in=statuses
            )

        return self._apply_reporter_filters(qs)

    def _injury_aggregate(self, qs):
        result = defaultdict(
            lambda: defaultdict(int)
        )

        for row in (
            qs.order_by()
            .values("incident_type_id", "status")
            .annotate(total=Count("id"))
        ):
            result[
                row["incident_type_id"]
            ][row["status"]] += row["total"]

        return result

    def _injury_table(self, cells, types):
        statuses = list(Incident.STATUS_CHOICES)
        status_values = [value for value, label in statuses]

        rows = []
        grand = {
            status: 0
            for status in status_values
        }

        for index, incident_type in enumerate(types, start=1):
            counts = {
                status: cells.get(
                    incident_type.id, {}
                ).get(status, 0)
                for status in status_values
            }

            for status in status_values:
                grand[status] += counts[status]

            rows.append({
                "index": index,
                "label": incident_type.name,
                "type_id": incident_type.id,
                "counts": counts,
                "total": sum(counts.values()),
                "linkable": True,
            })

        if None in cells:
            counts = {
                status: cells[None].get(status, 0)
                for status in status_values
            }

            for status in status_values:
                grand[status] += counts[status]

            rows.append({
                "index": len(rows) + 1,
                "label": "Unspecified",
                "type_id": "",
                "counts": counts,
                "total": sum(counts.values()),
                "linkable": False,
            })

        return {
            "rows": rows,
            "statuses": statuses,
            "grand_counts": grand,
            "grand_total": sum(grand.values()),
        }

    def _injury_module(self):
        can_plant = self._can_view_injury_plants()

        total_cells = defaultdict(
            lambda: defaultdict(int)
        )

        if can_plant and self.plant_ids:
            total_cells = self._injury_aggregate(
                self._injury_queryset(
                    plant_ids=self.plant_ids
                )
            )

        my_cells = self._injury_aggregate(
            self._injury_queryset(my_data=True)
        )

        used_ids = {
            type_id
            for type_id in list(total_cells) + list(my_cells)
            if type_id is not None
        }

        types = list(
            IncidentType.objects.filter(
                Q(is_active=True) | Q(id__in=used_ids)
            ).order_by("name")
        )

        module = {
            "can_plant": can_plant,
            "plants": [],
            "total": None,
            "my": self._injury_table(my_cells, types),
        }

        if can_plant:
            module["total"] = self._injury_table(
                total_cells,
                types
            )

            for plant in self.plants:
                plant_cells = self._injury_aggregate(
                    self._injury_queryset(
                        plant_ids=[plant.id]
                    )
                )

                module["plants"].append({
                    "id": plant.id,
                    "name": plant.name,
                    "data": self._injury_table(
                        plant_cells,
                        types
                    ),
                })

        return module

    # ---------------------------------------------------------
    # INSPECTION
    # ---------------------------------------------------------

    def _inspection_queryset(self, plant_ids=None, my_data=False):
        qs = InspectionSchedule.objects.all()

        if my_data:
            qs = qs.filter(
                Q(assigned_to=self.user)
                | Q(assigned_users=self.user)
            )
        else:
            qs = qs.filter(
                plants__id__in=plant_ids or []
            )

        criteria = self.criteria.get("inspection", {})

        category_ids = self._integer_values(
            self._values(criteria, "category"),
            "category"
        )

        template_ids = self._integer_values(
            self._values(criteria, "template_type"),
            "template_type"
        )

        statuses = self._values(
            criteria,
            "status"
        )

        if category_ids:
            qs = qs.filter(
                template__template_questions__question__category_id__in=category_ids
            )

        if template_ids:
            qs = qs.filter(
                template_id__in=template_ids
            )

        today = timezone.localdate()

        qs = qs.annotate(
            eff_status=Case(
                When(
                    status__in=["SCHEDULED", "IN_PROGRESS"],
                    due_date__lt=today,
                    then=Value("OVERDUE")
                ),
                default=F("status"),
                output_field=CharField()
            )
        )

        if statuses:
            qs = qs.filter(
                eff_status__in=statuses
            )

        return qs.distinct()

    def _inspection_aggregate(self, qs):
        annotations = {
            f"s_{value}": Count(
                "id",
                distinct=True,
                filter=Q(eff_status=value)
            )
            for value, label in self.INSPECTION_STATUSES
        }

        annotations["total"] = Count(
            "id",
            distinct=True
        )

        return {
            row["template_id"]: row
            for row in (
                qs.order_by()
                .values("template_id")
                .annotate(**annotations)
            )
        }

    def _inspection_table(self, aggregates, templates):
        statuses = [
            value
            for value, label in self.INSPECTION_STATUSES
        ]

        grand = {
            status: 0
            for status in statuses
        }

        blocks = []
        grand_total = 0

        for index, template in enumerate(templates, start=1):
            result = aggregates.get(template["id"], {})

            counts = {
                status: result.get(f"s_{status}", 0)
                for status in statuses
            }

            total = result.get("total", 0)

            for status in statuses:
                grand[status] += counts[status]

            grand_total += total

            blocks.append({
                "index": index,
                "label": template["template_name"],
                "template_id": template["id"],
                "counts": counts,
                "total": total,
            })

        return {
            "blocks": blocks,
            "statuses": self.INSPECTION_STATUSES,
            "grand_counts": grand,
            "grand_total": grand_total,
        }

    def _inspection_module(self):
        can_plant = self._can_view_inspection_plants()

        total_rows = {}

        if can_plant and self.plant_ids:
            total_rows = self._inspection_aggregate(
                self._inspection_queryset(
                    plant_ids=self.plant_ids
                )
            )

        my_rows = self._inspection_aggregate(
            self._inspection_queryset(my_data=True)
        )

        used_ids = set(total_rows) | set(my_rows)

        templates = list(
            InspectionTemplate.objects.filter(
                Q(is_active=True) | Q(id__in=used_ids)
            ).order_by("template_name").values(
                "id", "template_name"
            )
        )

        module = {
            "can_plant": can_plant,
            "plants": [],
            "total": None,
            "my": self._inspection_table(
                my_rows,
                templates
            ),
        }

        if can_plant:
            module["total"] = self._inspection_table(
                total_rows,
                templates
            )

            for plant in self.plants:
                plant_rows = self._inspection_aggregate(
                    self._inspection_queryset(
                        plant_ids=[plant.id]
                    )
                )

                module["plants"].append({
                    "id": plant.id,
                    "name": plant.name,
                    "data": self._inspection_table(
                        plant_rows,
                        templates
                    ),
                })

        return module

    # ---------------------------------------------------------
    # FINAL REPORT
    # ---------------------------------------------------------

    def build_report(self):
        return {
            "recipient": self.user,
            "configuration": self.configuration,
            "generated_at": timezone.localtime(),
            "plants": self.plants,
            "modules": {
                "H": self._hazard_module(),
                "I": self._injury_module(),
                "S": self._inspection_module(),
            },
        }
