from django.db import transaction
from rest_framework import serializers

from apps.employees.serializers import EmployeeLiteSerializer

from .models import (
    Checklist,
    ChecklistTask,
    ChecklistTemplate,
    ExitInterview,
    Resignation,
    Settlement,
    TemplateTask,
)


class TemplateTaskSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(required=False, read_only=True)

    class Meta:
        model = TemplateTask
        fields = ("id", "order", "title", "description", "assignee_role", "due_offset_days")

    def validate_due_offset_days(self, v):
        if abs(v) > 365:
            raise serializers.ValidationError("Keep the offset within a year.")
        return v


class ChecklistTemplateSerializer(serializers.ModelSerializer):
    tasks = TemplateTaskSerializer(many=True, required=False)
    task_count = serializers.SerializerMethodField()

    class Meta:
        model = ChecklistTemplate
        fields = ("id", "kind", "name", "description", "is_default", "is_active", "tasks", "task_count", "created_at")
        read_only_fields = ("id", "created_at")

    def get_task_count(self, obj):
        return len(obj.tasks.all())

    def validate(self, attrs):
        kind = attrs.get("kind", getattr(self.instance, "kind", None))
        name = attrs.get("name", getattr(self.instance, "name", None))
        qs = ChecklistTemplate.objects.filter(kind=kind, name__iexact=name)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError({"name": ["A template with this name already exists."]})
        if self.instance and "kind" in attrs and attrs["kind"] != self.instance.kind:
            raise serializers.ValidationError({"kind": ["The kind of a template cannot change."]})
        return attrs

    def _write_tasks(self, tpl, tasks):
        tpl.tasks.all().delete()
        TemplateTask.objects.bulk_create(
            [
                TemplateTask(
                    tenant=tpl.tenant,
                    template=tpl,
                    created_by=tpl.created_by,
                    **{**t, "order": t.get("order") or i},
                )
                for i, t in enumerate(tasks, start=1)
            ]
        )

    def _unset_other_defaults(self, tpl):
        if tpl.is_default:
            ChecklistTemplate.objects.filter(kind=tpl.kind, is_default=True).exclude(pk=tpl.pk).update(
                is_default=False
            )

    @transaction.atomic
    def create(self, validated):
        tasks = validated.pop("tasks", [])
        tpl = ChecklistTemplate.objects.create(**validated)
        self._write_tasks(tpl, tasks)
        self._unset_other_defaults(tpl)
        return tpl

    @transaction.atomic
    def update(self, instance, validated):
        tasks = validated.pop("tasks", None)
        tpl = super().update(instance, validated)
        if tasks is not None:
            self._write_tasks(tpl, tasks)
        self._unset_other_defaults(tpl)
        return tpl


class ChecklistTaskSerializer(serializers.ModelSerializer):
    assignee_name = serializers.CharField(source="assignee.full_name", read_only=True, default=None)
    done_by_name = serializers.CharField(source="done_by.full_name", read_only=True, default=None)
    can_act = serializers.SerializerMethodField()
    checklist_name = serializers.CharField(source="checklist.name", read_only=True)
    checklist_kind = serializers.CharField(source="checklist.kind", read_only=True)
    employee_detail = EmployeeLiteSerializer(source="checklist.employee", read_only=True)

    class Meta:
        model = ChecklistTask
        fields = (
            "id",
            "checklist",
            "checklist_name",
            "checklist_kind",
            "employee_detail",
            "order",
            "title",
            "description",
            "assignee_role",
            "assignee",
            "assignee_name",
            "due_date",
            "is_done",
            "done_by_name",
            "done_at",
            "note",
            "can_act",
        )
        read_only_fields = fields

    def get_can_act(self, obj):
        from .services import can_act

        request = self.context.get("request")
        if not request or obj.checklist.status != Checklist.Status.IN_PROGRESS:
            return False
        return can_act(request.user, request.membership.role, obj)


class ChecklistTaskLiteSerializer(ChecklistTaskSerializer):
    class Meta(ChecklistTaskSerializer.Meta):
        fields = tuple(f for f in ChecklistTaskSerializer.Meta.fields if f != "employee_detail")
        read_only_fields = fields


class ChecklistSerializer(serializers.ModelSerializer):
    employee_detail = EmployeeLiteSerializer(source="employee", read_only=True)
    template_name = serializers.CharField(source="template.name", read_only=True, default=None)
    started_by_name = serializers.CharField(source="created_by.full_name", read_only=True, default=None)
    total = serializers.SerializerMethodField()
    done = serializers.SerializerMethodField()
    overdue = serializers.SerializerMethodField()

    class Meta:
        model = Checklist
        fields = (
            "id",
            "employee",
            "employee_detail",
            "template",
            "template_name",
            "resignation",
            "kind",
            "name",
            "anchor_date",
            "status",
            "completed_at",
            "started_by_name",
            "total",
            "done",
            "overdue",
            "created_at",
        )
        read_only_fields = fields

    def get_total(self, obj):
        return len(obj.tasks.all())

    def get_done(self, obj):
        return sum(1 for t in obj.tasks.all() if t.is_done)

    def get_overdue(self, obj):
        from django.utils import timezone

        today = timezone.localdate()
        return sum(1 for t in obj.tasks.all() if not t.is_done and t.due_date and t.due_date < today)


class ChecklistDetailSerializer(ChecklistSerializer):
    tasks = serializers.SerializerMethodField()

    class Meta(ChecklistSerializer.Meta):
        fields = (*ChecklistSerializer.Meta.fields, "tasks")
        read_only_fields = fields

    def get_tasks(self, obj):
        return ChecklistTaskLiteSerializer(obj.tasks.all(), many=True, context=self.context).data


class StartChecklistSerializer(serializers.Serializer):
    employee = serializers.UUIDField()
    template = serializers.UUIDField()
    anchor_date = serializers.DateField(required=False, allow_null=True)


class TaskDoneSerializer(serializers.Serializer):
    note = serializers.CharField(required=False, allow_blank=True, default="", max_length=255)


class ResignationSerializer(serializers.ModelSerializer):
    employee_detail = EmployeeLiteSerializer(source="employee", read_only=True)
    manager_name = serializers.CharField(source="employee.manager.full_name", read_only=True, default=None)
    approved_by_name = serializers.CharField(source="approved_by.full_name", read_only=True, default=None)
    accepted_by_name = serializers.CharField(source="accepted_by.full_name", read_only=True, default=None)
    exit_interview_submitted = serializers.SerializerMethodField()
    offboarding = serializers.SerializerMethodField()
    settlement = serializers.SerializerMethodField()
    can_decide = serializers.SerializerMethodField()

    class Meta:
        model = Resignation
        fields = (
            "id",
            "employee",
            "employee_detail",
            "manager_name",
            "reason",
            "requested_last_day",
            "status",
            "approved_by_name",
            "approved_at",
            "approval_note",
            "accepted_by_name",
            "accepted_at",
            "last_working_day",
            "hr_note",
            "completed_at",
            "exit_interview_submitted",
            "offboarding",
            "settlement",
            "can_decide",
            "created_at",
        )
        read_only_fields = tuple(f for f in fields if f not in ("reason", "requested_last_day"))

    def get_exit_interview_submitted(self, obj):
        return ExitInterview.objects.filter(resignation=obj).exists()

    def get_offboarding(self, obj):
        # The checklist of THIS resignation; else one started for the employee after it was
        # submitted (never an older exit's checklist).
        live = Checklist.objects.filter(employee=obj.employee, kind="offboarding").exclude(
            status=Checklist.Status.CANCELLED
        )
        c = (
            live.filter(resignation=obj).order_by("-created_at").first()
            or live.filter(resignation__isnull=True, created_at__gte=obj.created_at)
            .order_by("-created_at")
            .first()
        )
        if not c:
            return None
        tasks = list(c.tasks.all())
        return {
            "id": str(c.id),
            "status": c.status,
            "total": len(tasks),
            "done": sum(1 for t in tasks if t.is_done),
        }

    def _is_staff(self):
        from apps.core.permissions import Role

        request = self.context.get("request")
        return bool(request and request.membership and request.membership.role in Role.STAFF)

    def get_settlement(self, obj):
        if not self._is_staff():
            return None
        s = Settlement.objects.filter(resignation=obj).first()
        return {"id": str(s.id), "status": s.status, "final_amount": str(s.final_amount)} if s else None

    def get_can_decide(self, obj):
        from apps.core.permissions import Role
        from apps.employees.views import current_employee

        request = self.context.get("request")
        if not request:
            return False
        me = current_employee(request)
        if me and me.pk == obj.employee_id:
            return False
        role = request.membership.role
        if role in Role.STAFF:
            return obj.status in (Resignation.Status.PENDING, Resignation.Status.APPROVED)
        if role == Role.MANAGER and me and obj.status == Resignation.Status.PENDING:
            return obj.employee.is_managed_by(me)
        return False

    def validate_reason(self, v):
        if not v.strip():
            raise serializers.ValidationError("Please give a reason.")
        return v.strip()


class DecisionSerializer(serializers.Serializer):
    note = serializers.CharField(required=False, allow_blank=True, default="", max_length=255)


class AcceptSerializer(serializers.Serializer):
    last_working_day = serializers.DateField(required=False, allow_null=True)
    note = serializers.CharField(required=False, allow_blank=True, default="", max_length=255)


class CompleteExitSerializer(serializers.Serializer):
    force = serializers.BooleanField(required=False, default=False)
    exit_reason = serializers.CharField(required=False, allow_blank=True, default="")


class ExitInterviewSerializer(serializers.ModelSerializer):
    employee_detail = EmployeeLiteSerializer(source="employee", read_only=True)

    class Meta:
        model = ExitInterview
        fields = (
            "id",
            "resignation",
            "employee",
            "employee_detail",
            "primary_reason",
            "rating_manager",
            "rating_role",
            "rating_culture",
            "rating_pay",
            "would_recommend",
            "comments",
            "created_at",
            "updated_at",
        )
        read_only_fields = ("id", "resignation", "employee", "employee_detail", "created_at", "updated_at")


class SettlementSerializer(serializers.ModelSerializer):
    employee_detail = EmployeeLiteSerializer(source="employee", read_only=True)
    last_working_day = serializers.DateField(source="resignation.last_working_day", read_only=True)
    approved_by_name = serializers.CharField(source="approved_by.full_name", read_only=True, default=None)

    class Meta:
        model = Settlement
        fields = (
            "id",
            "resignation",
            "employee",
            "employee_detail",
            "last_working_day",
            "per_day_salary",
            "pending_salary_days",
            "leave_encashment_days",
            "notice_recovery_days",
            "other_earnings",
            "other_deductions",
            "final_amount",
            "status",
            "approved_by_name",
            "approved_at",
            "paid_at",
            "notes",
            "created_at",
        )
        read_only_fields = (
            "id",
            "employee",
            "employee_detail",
            "last_working_day",
            "final_amount",
            "status",
            "approved_by_name",
            "approved_at",
            "paid_at",
            "created_at",
        )
        extra_kwargs = {
            "per_day_salary": {"required": False},
            "pending_salary_days": {"required": False},
            "leave_encashment_days": {"required": False},
            "notice_recovery_days": {"required": False},
        }

    def validate(self, attrs):
        for f in (
            "per_day_salary",
            "pending_salary_days",
            "leave_encashment_days",
            "notice_recovery_days",
            "other_earnings",
            "other_deductions",
        ):
            if attrs.get(f) is not None and attrs[f] < 0:
                raise serializers.ValidationError({f: ["Cannot be negative."]})
        if self.instance and "resignation" in attrs and attrs["resignation"] != self.instance.resignation:
            raise serializers.ValidationError({"resignation": ["Cannot be changed."]})
        return attrs


