from collections import defaultdict
from urllib.parse import urlencode

from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.db.models import Case, CharField, Count, F, Q, Value, When
from django.utils import timezone
from django.views.generic import TemplateView

from apps.accidents.models import Incident, IncidentType
from apps.accounts.models import Role, User
from apps.hazards.models import Hazard
from apps.hazards.views import can_view_plant_data
from apps.inspections.models import InspectionSchedule, InspectionTemplate
from apps.organizations.models import Plant


class SummaryView(LoginRequiredMixin, TemplateView):
    template_name = "summary/summary.html"
    permission_code = "VIEW_SUMMARY"

    HAZARD_STATUSES = ["REPORTED", "ACTION_ASSIGNED", "CLOSED", "OVERDUE", "CLOSED_LATE"]
    INSPECTION_PLANT_PERM = "ACCESS_PLANT_DATA"      # same permission schedule_list checks
    INSPECTION_STATUSES = [
        ("SCHEDULED", "Scheduled"), ("IN_PROGRESS", "In Progress"), ("OVERDUE", "Overdue"),
        ("CLOSED", "Closed"), ("CLOSED_LATE", "Closed Late"), ("CANCELLED", "Cancelled"),
    ]

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        if not request.user.has_permission(self.permission_code):
            raise PermissionDenied("You do not have permission to access this page.")
        return super().dispatch(request, *args, **kwargs)

    # ==============================================================
    # Dropdown sources (restricted to the logged-in user's plants)
    # ==============================================================
    def _my_plants(self, user):
        ids = {p.id for p in user.get_all_plants()}
        if not ids and getattr(user, "plant_id", None):
            ids = {user.plant_id}
        return Plant.objects.filter(id__in=ids, is_active=True).order_by("name")

    @staticmethod
    def _roles_qs():
        return Role.objects.exclude(name__iexact="ADMIN").order_by("name")

    def _users_qs(self, user):
        plant_ids = list(self._my_plants(user).values_list("id", flat=True))
        if not plant_ids:
            return User.objects.none()
        return (
            User.objects
            .filter(is_active=True, is_active_employee=True, is_superuser=False)
            .exclude(role__name__iexact="ADMIN")
            .filter(Q(plant_id__in=plant_ids) | Q(assigned_plants__id__in=plant_ids))
            .distinct().order_by("first_name", "last_name")
        )

    def _filter_options(self, user):
        my_ids = set(self._my_plants(user).values_list("id", flat=True))
        users = (self._users_qs(user).select_related("role", "department")
                 .prefetch_related("assigned_plants"))
        user_opts, dept_map, role_map = [], {}, {}
        for u in users:
            pids = ({u.plant_id} | {p.id for p in u.assigned_plants.all()}) & my_ids
            role = u.role.name if u.role else ""
            user_opts.append({
                "value": u.id, "label": u.get_full_name() or u.username,
                "plants": ",".join(str(i) for i in sorted(pids)),
                "role": role, "dept": u.department_id or "",
            })
            if u.department and u.department.is_active:
                d = dept_map.setdefault(u.department_id, {"label": u.department.name, "plants": set()})
                d["plants"] |= pids
            if role:
                role_map.setdefault(role, set()).update(pids)

        def csv(s):
            return ",".join(str(i) for i in sorted(s))
        return {
            "user": user_opts,
            "dept": [{"value": k, "label": v["label"], "plants": csv(v["plants"])}
                     for k, v in sorted(dept_map.items(), key=lambda kv: kv[1]["label"])],
            "role": [{"value": k, "label": k, "plants": csv(v)} for k, v in sorted(role_map.items())],
        }

    # ==============================================================
    # Filters
    # ==============================================================
    def _filters(self):
        g = self.request.GET
        user = self.request.user
        allowed_plants = set(self._my_plants(user).values_list("id", flat=True))
        allowed_roles = set(self._roles_qs().values_list("name", flat=True))
        allowed_users = set(self._users_qs(user).values_list("id", flat=True))
        return {
            "plant": list(dict.fromkeys(
                int(i) for i in g.getlist("plant") if i.isdigit() and int(i) in allowed_plants)),
            "dept": list(dict.fromkeys(int(i) for i in g.getlist("dept") if i.isdigit())),
            "role": list(dict.fromkeys(i for i in g.getlist("role") if i in allowed_roles)),
            "user": list(dict.fromkeys(
                int(i) for i in g.getlist("user") if i.isdigit() and int(i) in allowed_users)),
        }

    def _apply_filters(self, qs, filters):
        """Hazard and Incident: department / role / user = the reporter."""
        if filters["plant"]:
            qs = qs.filter(plant_id__in=filters["plant"])
        if filters["dept"]:
            qs = qs.filter(reported_by__department_id__in=filters["dept"])
        if filters["role"]:
            qs = qs.filter(reported_by__role__name__in=filters["role"])
        if filters["user"]:
            qs = qs.filter(reported_by_id__in=filters["user"])
        return qs

    # ==============================================================
    # HAZARD
    # ==============================================================
    def _hazard_link_qs(self, filters, scope, plant_ids):
        user = self.request.user
        pairs = []
        if scope == "plant":
            pairs += [("plants", i) for i in plant_ids]
            if len(filters["user"]) == 1:
                pairs.append(("assigned_by", filters["user"][0]))
        else:
            pairs.append(("assigned_by", user.id))
            pairs += [("plants", i) for i in filters["plant"]]
        pairs += [("summary_dept", i) for i in filters["dept"]]
        pairs += [("summary_role", i) for i in filters["role"]]
        pairs += [("summary_user", i) for i in filters["user"]]
        return urlencode(pairs)

    def _hazard_cells(self, qs):
        """One pass -> counts per plant and overall: cells[(type, severity)][status]."""
        by_plant = defaultdict(lambda: defaultdict(lambda: defaultdict(int)))
        total = defaultdict(lambda: defaultdict(int))
        for h in qs.prefetch_related("action_items"):
            st = h.effective_status
            if st not in self.HAZARD_STATUSES:
                st = "REPORTED"
            key = (h.hazard_type, h.severity)
            by_plant[h.plant_id][key][st] += 1
            total[key][st] += 1
        return by_plant, total

    def _hazard_table(self, cells, linkqs):
        STATUSES = self.HAZARD_STATUSES
        blocks, grand = [], {s: 0 for s in STATUSES}
        for idx, (ht, ht_label) in enumerate(Hazard.HAZARD_TYPE_CHOICES, start=1):
            sub, rows = {s: 0 for s in STATUSES}, []
            for sev, sev_label in Hazard.SEVERITY_CHOICES:
                c = {s: cells.get((ht, sev), {}).get(s, 0) for s in STATUSES}
                for s in STATUSES:
                    sub[s] += c[s]
                rows.append({"label": sev_label, "counts": c, "total": sum(c.values()),
                             "hazard_type": ht, "severity": sev})
            for s in STATUSES:
                grand[s] += sub[s]
            blocks.append({"index": idx, "label": ht_label, "sub_rows": rows,
                           "sub_counts": sub, "sub_total": sum(sub.values()), "hazard_type": ht})
        return {"blocks": blocks, "statuses": STATUSES, "grand_counts": grand,
                "grand_total": sum(grand.values()), "qs": linkqs}

    def _hazard_module(self, filters, plants):
        user = self.request.user
        can = can_view_plant_data(user)
        pids = [p.id for p in plants]
        mod = {"can_plant": can, "plants": [], "total": None, "my": None}

        if can:
            qs = self._apply_filters(Hazard.objects.filter(plant_id__in=pids), filters)
            by_plant, total = self._hazard_cells(qs)
            for p in plants:
                mod["plants"].append({
                    "id": p.id, "name": p.name,
                    "data": self._hazard_table(by_plant.get(p.id, {}),
                                               self._hazard_link_qs(filters, "plant", [p.id])),
                })
            mod["total"] = self._hazard_table(total, self._hazard_link_qs(filters, "plant", pids))

        qs = self._apply_filters(Hazard.objects.filter(reported_by=user), filters)
        _, mine = self._hazard_cells(qs)
        mod["my"] = self._hazard_table(mine, self._hazard_link_qs(filters, "my", []))
        return mod

    # ==============================================================
    # INJURY
    # ==============================================================
    @staticmethod
    def _is_admin(user):
        role = getattr(user, "role", None)
        return bool(user.is_superuser or getattr(user, "is_admin_user", False)
                    or (role and role.name == "ADMIN"))

    def _can_plant_injury(self, user):
        return self._is_admin(user) or user.has_permission("ACCESS_PLANT_INJURY_DATA")

    @staticmethod
    def _injury_link_qs(plant_ids, filters, reporter_id=None):
        pairs = [("plants", i) for i in plant_ids]
        if reporter_id:
            pairs.append(("summary_reporter", reporter_id))
        pairs += [("summary_dept", i) for i in filters["dept"]]
        pairs += [("summary_role", i) for i in filters["role"]]
        pairs += [("summary_user", i) for i in filters["user"]]
        return urlencode(pairs)
    def _injury_cells(self, qs):
        by_plant = defaultdict(lambda: defaultdict(lambda: defaultdict(int)))
        total = defaultdict(lambda: defaultdict(int))
        for r in qs.order_by().values("plant_id", "incident_type_id", "status").annotate(n=Count("id")):
            by_plant[r["plant_id"]][r["incident_type_id"]][r["status"]] += r["n"]
            total[r["incident_type_id"]][r["status"]] += r["n"]
        return by_plant, total

    def _injury_table(self, cells, types, linkqs):
        statuses = list(Incident.STATUS_CHOICES)
        sv = [v for v, _ in statuses]
        rows, grand = [], {s: 0 for s in sv}
        for idx, t in enumerate(types, start=1):
            c = {s: cells.get(t.id, {}).get(s, 0) for s in sv}
            for s in sv:
                grand[s] += c[s]
            rows.append({"index": idx, "label": t.name, "type_id": t.id, "counts": c,
                         "total": sum(c.values()), "linkable": True})
        if cells.get(None):                      # incidents without a type
            c = {s: cells[None].get(s, 0) for s in sv}
            for s in sv:
                grand[s] += c[s]
            rows.append({"index": len(rows) + 1, "label": "Unspecified", "type_id": "",
                         "counts": c, "total": sum(c.values()), "linkable": False})
        return {"rows": rows, "statuses": statuses, "grand_counts": grand,
                "grand_total": sum(grand.values()), "qs": linkqs}

    def _injury_module(self, filters, plants):
        user = self.request.user
        can = self._can_plant_injury(user)
        pids = [p.id for p in plants]
        mod = {"can_plant": can, "plants": [], "total": None, "my": None}

        by_plant, total = {}, {}
        if can:
            qs = self._apply_filters(Incident.objects.filter(plant_id__in=pids), filters)
            by_plant, total = self._injury_cells(qs)
        qs = self._apply_filters(Incident.objects.filter(reported_by=user), filters)
        _, mine = self._injury_cells(qs)

        used = {k for k in list(total) + list(mine) if k}
        types = list(IncidentType.objects.filter(Q(is_active=True) | Q(id__in=used)).order_by("name"))

        if can:
            for p in plants:
                mod["plants"].append({
                    "id": p.id, "name": p.name,
                    "data": self._injury_table(by_plant.get(p.id, {}), types,
                                                self._injury_link_qs([p.id], filters)),
                })
            mod["total"] = self._injury_table(total, types, self._injury_link_qs(pids, filters))
        mod["my"] = self._injury_table(
            mine, types, self._injury_link_qs(filters["plant"], filters, user.id))
        return mod

    # ==============================================================
    # INSPECTION
    # ==============================================================
    @staticmethod
    def _insp_admin(user):
        return bool(user.is_superuser or getattr(user, "is_admin_user", False))

    def _can_plant_inspection(self, user):
        return self._insp_admin(user) or user.has_permission(self.INSPECTION_PLANT_PERM)

    def _visible_schedules(self, user):
        qs = InspectionSchedule.objects.all()
        if self._insp_admin(user):
            return qs
        plant_ids = [p.id for p in user.get_all_plants()]
        if not plant_ids and getattr(user, "plant_id", None):
            plant_ids = [user.plant_id]
        if not plant_ids:
            return qs.none()
        return qs.filter(plants__id__in=plant_ids)

    def _apply_inspection_filters(self, qs, f):
        """Department / Role / User refer to the assigned inspector."""
        if f["plant"]:
            qs = qs.filter(plants__id__in=f["plant"])
        if f["dept"]:
            qs = qs.filter(Q(assigned_to__department_id__in=f["dept"]) |
                           Q(assigned_users__department_id__in=f["dept"]))
        if f["role"]:
            qs = qs.filter(Q(assigned_to__role__name__in=f["role"]) |
                           Q(assigned_users__role__name__in=f["role"]))
        if f["user"]:
            qs = qs.filter(Q(assigned_to_id__in=f["user"]) | Q(assigned_users__id__in=f["user"]))
        return qs

    def _inspection_link_qs(self, filters, scope, plant_ids):
        user = self.request.user
        pairs = [("plants", i) for i in plant_ids]          # schedule_list now honours plants for everyone

        if filters["role"]:
            role_ids = Role.objects.filter(name__in=filters["role"]).values_list("id", flat=True)
            pairs += [("roles", i) for i in role_ids]

        if scope == "my":
            pairs.append(("users", user.id))
        else:
            pairs += [("users", i) for i in filters["user"]]
        pairs += [("summary_dept", i) for i in filters["dept"]]
        pairs += [("summary_role", i) for i in filters["role"]]
        pairs += [("summary_user", i) for i in filters["user"]]
        return urlencode(pairs)

    def _insp_prepare(self, qs, filters):
        qs = self._apply_inspection_filters(qs, filters)
        today = timezone.localdate()     # same rule schedule_list applies before querying
        return qs.annotate(eff_status=Case(
            When(status__in=["SCHEDULED", "IN_PROGRESS"], due_date__lt=today, then=Value("OVERDUE")),
            default=F("status"), output_field=CharField()))

    def _insp_agg(self, qs):
        aggs = {f"s_{v}": Count("id", distinct=True, filter=Q(eff_status=v))
                for v, _ in self.INSPECTION_STATUSES}
        aggs["total"] = Count("id", distinct=True)
        return {r["template_id"]: r for r in qs.order_by().values("template_id").annotate(**aggs)}

    def _insp_table(self, rows, templates, linkqs):
        statuses = [v for v, _ in self.INSPECTION_STATUSES]
        grand, grand_total, blocks = {s: 0 for s in statuses}, 0, []
        for idx, t in enumerate(templates, start=1):
            r = rows.get(t["id"], {})
            c = {s: r.get(f"s_{s}", 0) for s in statuses}
            total = r.get("total", 0)
            for s in statuses:
                grand[s] += c[s]
            grand_total += total
            blocks.append({"index": idx, "label": t["template_name"], "template_id": t["id"],
                           "counts": c, "total": total})
        return {"blocks": blocks, "statuses": self.INSPECTION_STATUSES, "grand_counts": grand,
                "grand_total": grand_total, "qs": linkqs}

    def _inspection_module(self, filters, plants):
        user = self.request.user
        can = self._can_plant_inspection(user)
        pids = [p.id for p in plants]
        base = self._visible_schedules(user)
        mod = {"can_plant": can, "plants": [], "total": None, "my": None}

        total_rows, plant_rows = {}, {}
        if can:
            pq = self._insp_prepare(base.filter(plants__id__in=pids), filters)
            total_rows = self._insp_agg(pq)
            for p in plants:                                    # a few small queries
                plant_rows[p.id] = self._insp_agg(pq.filter(plants__id=p.id))

        mq = self._insp_prepare(base.filter(Q(assigned_to=user) | Q(assigned_users=user)), filters)
        my_rows = self._insp_agg(mq)

        ids = set(total_rows) | set(my_rows)
        templates = list(InspectionTemplate.objects
                         .filter(Q(is_active=True) | Q(id__in=ids))
                         .order_by("template_name").values("id", "template_name"))

        if can:
            for p in plants:
                mod["plants"].append({
                    "id": p.id, "name": p.name,
                    "data": self._insp_table(plant_rows[p.id], templates,
                                             self._inspection_link_qs(filters, "plant", [p.id])),
                })
            mod["total"] = self._insp_table(total_rows, templates,
                                            self._inspection_link_qs(filters, "plant", pids))
        mod["my"] = self._insp_table(my_rows, templates,
                                     self._inspection_link_qs(filters, "my", filters["plant"]))
        return mod

    # ==============================================================
    # Context
    # ==============================================================
    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        user = self.request.user

        # Filter card is shown if the user has at least one plant-level permission
        show_filters = bool(
            can_view_plant_data(user)
            or self._can_plant_injury(user)
            or self._can_plant_inspection(user)
        )

        # Without the card, ignore any filters typed into the URL
        if show_filters:
            filters = self._filters()
        else:
            filters = {"plant": [], "dept": [], "role": [], "user": []}

        # Plants shown as separate accordions: assigned plants, narrowed by the Plant filter
        my_plants = list(self._my_plants(user))
        plants = my_plants
        if filters["plant"]:
            plants = [p for p in my_plants if p.id in filters["plant"]]

        ctx["modules"] = {
            "H": self._hazard_module(filters, plants),
            "I": self._injury_module(filters, plants),
            "S": self._inspection_module(filters, plants),
        }

        ctx["show_filters"] = show_filters
        ctx["selected_filters"] = filters

        # Build the dropdown data only when it is needed
        if show_filters:
            opts = self._filter_options(user)
            ctx["plant_options"] = [{"value": p.id, "label": p.name} for p in my_plants]
            ctx["dept_options"] = opts["dept"]
            ctx["role_options"] = opts["role"]
            ctx["user_options"] = opts["user"]

        return ctx
