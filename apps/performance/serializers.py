from django.db.models import Sum
from rest_framework import serializers

from apps.employees.models import Employee
from apps.employees.serializers import EmployeeLiteSerializer
from apps.organization.models import Department

from .models import Feedback, Goal, GoalCheckIn, Review, ReviewCycle


class GoalCheckInSerializer(serializers.ModelSerializer):
    author_name = serializers.CharField(source="author.full_name", read_only=True, default=None)

    class Meta:
        model = GoalCheckIn
        fields = ("id", "progress", "status", "note", "author", "author_name", "created_at")
        read_only_fields = ("id", "author", "author_name", "created_at")

    def validate_progress(self, v):
        if v > 100:
            raise serializers.ValidationError("Progress is a percentage between 0 and 100.")
        return v


class GoalSerializer(serializers.ModelSerializer):
    # managers (not querysets) so the tenant filter is applied per request
    employee = serializers.PrimaryKeyRelatedField(queryset=Employee.objects, required=False)
    cycle = serializers.PrimaryKeyRelatedField(queryset=ReviewCycle.objects, required=False, allow_null=True)
    employee_detail = EmployeeLiteSerializer(source="employee", read_only=True)
    cycle_name = serializers.CharField(source="cycle.name", read_only=True, default=None)
    check_ins = GoalCheckInSerializer(many=True, read_only=True)

    class Meta:
        model = Goal
        fields = (
            "id",
            "employee",
            "employee_detail",
            "cycle",
            "cycle_name",
            "title",
            "description",
            "key_result",
            "weight",
            "progress",
            "status",
            "due_date",
            "check_ins",
            "created_at",
            "updated_at",
        )
        read_only_fields = ("id", "created_at", "updated_at")

    def validate_title(self, v):
        v = v.strip()
        if not v:
            raise serializers.ValidationError("Title is required.")
        return v

    def validate_weight(self, v):
        if v > 100:
            raise serializers.ValidationError("Weight is a percentage between 0 and 100.")
        return v

    def validate_progress(self, v):
        if v > 100:
            raise serializers.ValidationError("Progress is a percentage between 0 and 100.")
        return v

    def validate_cycle(self, cycle):
        if cycle is not None and cycle.status == ReviewCycle.Status.CLOSED:
            if not (self.instance and self.instance.cycle_id == cycle.pk):
                raise serializers.ValidationError("This review cycle is closed.")
        return cycle

    def validate(self, attrs):
        inst = self.instance
        employee = attrs.get("employee") or (inst.employee if inst else self.context.get("default_employee"))
        cycle = attrs["cycle"] if "cycle" in attrs else (inst.cycle if inst else None)
        weight = attrs.get("weight", inst.weight if inst else 0)
        if employee is not None and cycle is not None and weight:
            others = Goal.objects.filter(employee=employee, cycle=cycle)
            if inst:
                others = others.exclude(pk=inst.pk)
            used = others.aggregate(s=Sum("weight"))["s"] or 0
            if used + weight > 100:
                raise serializers.ValidationError(
                    {"weight": [f"Goal weights in this cycle would total {used + weight}% (max 100%)."]}
                )
        if attrs.get("progress") == 100 and "status" not in attrs:
            attrs["status"] = Goal.Status.COMPLETED
        return attrs


class ReviewCycleSerializer(serializers.ModelSerializer):
    departments = serializers.PrimaryKeyRelatedField(queryset=Department.objects, many=True, required=False)
    department_names = serializers.SerializerMethodField()
    review_count = serializers.IntegerField(read_only=True, default=None)
    completed_count = serializers.IntegerField(read_only=True, default=None)

    class Meta:
        model = ReviewCycle
        fields = (
            "id",
            "name",
            "description",
            "period_start",
            "period_end",
            "self_review_due",
            "manager_review_due",
            "status",
            "questions",
            "rating_scale",
            "departments",
            "department_names",
            "launched_at",
            "closed_at",
            "review_count",
            "completed_count",
            "created_at",
        )
        read_only_fields = ("id", "status", "launched_at", "closed_at", "created_at")

    def get_department_names(self, obj):
        return [d.name for d in obj.departments.all()]

    def validate_name(self, v):
        v = v.strip()
        if not v:
            raise serializers.ValidationError("Name is required.")
        return v

    def validate_questions(self, v):
        if not isinstance(v, list) or not all(isinstance(q, str) for q in v):
            raise serializers.ValidationError("Questions must be a list of text prompts.")
        cleaned = [q.strip() for q in v if q.strip()]
        if len(cleaned) > 20:
            raise serializers.ValidationError("At most 20 questions.")
        if any(len(q) > 500 for q in cleaned):
            raise serializers.ValidationError("Each question must be at most 500 characters.")
        return cleaned

    def validate_rating_scale(self, v):
        if not 3 <= v <= 10:
            raise serializers.ValidationError("Rating scale must be between 3 and 10.")
        return v

    def validate(self, attrs):
        inst = self.instance
        get = lambda k: attrs.get(k, getattr(inst, k, None) if inst else None)  # noqa: E731
        start, end = get("period_start"), get("period_end")
        if start and end and end < start:
            raise serializers.ValidationError({"period_end": ["Period end must be on or after the start."]})
        self_due, mgr_due = get("self_review_due"), get("manager_review_due")
        if self_due and mgr_due and mgr_due < self_due:
            raise serializers.ValidationError(
                {"manager_review_due": ["Manager review is due after the self-review."]}
            )
        if inst and inst.status != ReviewCycle.Status.DRAFT:
            current = {
                "questions": inst.questions,
                "rating_scale": inst.rating_scale,
                "departments": {d.pk for d in inst.departments.all()},
            }
            for locked, value in current.items():
                if locked not in attrs:
                    continue
                new = {d.pk for d in attrs[locked]} if locked == "departments" else attrs[locked]
                if new != value:
                    raise serializers.ValidationError(
                        {locked: ["Cannot change after the cycle is launched."]}
                    )
        return attrs

    def create(self, validated):
        depts = validated.pop("departments", [])
        obj = ReviewCycle.objects.create(**validated)
        obj.departments.set(depts)
        return obj

    def update(self, instance, validated):
        depts = validated.pop("departments", None)
        instance = super().update(instance, validated)
        if depts is not None:
            instance.departments.set(depts)
        return instance


class GoalLiteSerializer(serializers.ModelSerializer):
    class Meta:
        model = Goal
        fields = ("id", "title", "key_result", "weight", "progress", "status", "due_date")


MANAGER_FIELDS = (
    "manager_answers",
    "manager_rating",
    "manager_comments",
    "final_rating",
    "hr_comments",
    "calibrated_at",
)


class ReviewSerializer(serializers.ModelSerializer):
    employee_detail = EmployeeLiteSerializer(source="employee", read_only=True)
    reviewer_detail = EmployeeLiteSerializer(source="reviewer", read_only=True, default=None)
    cycle_detail = serializers.SerializerMethodField()
    results_visible = serializers.SerializerMethodField()
    goals = serializers.SerializerMethodField()
    permissions = serializers.SerializerMethodField()

    class Meta:
        model = Review
        fields = (
            "id",
            "cycle",
            "cycle_detail",
            "employee",
            "employee_detail",
            "reviewer",
            "reviewer_detail",
            "status",
            "self_answers",
            "self_rating",
            "self_submitted_at",
            "manager_answers",
            "manager_rating",
            "manager_comments",
            "manager_submitted_at",
            "final_rating",
            "hr_comments",
            "calibrated_at",
            "shared_with_employee",
            "shared_at",
            "results_visible",
            "goals",
            "permissions",
            "created_at",
            "updated_at",
        )
        read_only_fields = fields

    def get_cycle_detail(self, obj):
        c = obj.cycle
        return {
            "id": str(c.pk),
            "name": c.name,
            "status": c.status,
            "period_start": c.period_start,
            "period_end": c.period_end,
            "self_review_due": c.self_review_due,
            "manager_review_due": c.manager_review_due,
            "questions": c.questions,
            "rating_scale": c.rating_scale,
        }

    def get_results_visible(self, obj):
        return obj.results_visible_to_employee

    def get_goals(self, obj):
        if not self.context.get("with_goals"):
            return None
        goals = Goal.objects.filter(employee_id=obj.employee_id, cycle_id=obj.cycle_id)
        return GoalLiteSerializer(goals, many=True).data

    def get_permissions(self, obj):
        from .views import review_permissions

        return review_permissions(self.context["request"], obj)

    def to_representation(self, obj):
        data = super().to_representation(obj)
        me = self.context.get("me")
        is_subject = me is not None and obj.employee_id == me.pk
        if is_subject and not obj.results_visible_to_employee:
            for f in MANAGER_FIELDS:
                data[f] = (
                    []
                    if f == "manager_answers"
                    else ("" if f in ("manager_comments", "hr_comments") else None)
                )
        if not is_subject and obj.status == Review.Status.PENDING_SELF:
            # an unsubmitted self-review is a private draft
            data["self_answers"] = []
            data["self_rating"] = None
        if (
            not is_subject
            and obj.status == Review.Status.PENDING_MANAGER
            and not (me is not None and obj.reviewer_id == me.pk)
            and not self.context.get("is_staff")
        ):
            # someone other than the reviewer (e.g. a skip-level manager) sees no manager draft
            data["manager_answers"] = []
            data["manager_rating"] = None
            data["manager_comments"] = ""
        return data


class ReviewInputSerializer(serializers.Serializer):
    answers = serializers.ListField(
        child=serializers.CharField(allow_blank=True, max_length=5000), required=False
    )
    rating = serializers.IntegerField(required=False, allow_null=True)
    comments = serializers.CharField(required=False, allow_blank=True, max_length=5000)
    submit = serializers.BooleanField(default=False)

    def validate(self, attrs):
        cycle = self.context["cycle"]
        answers = attrs.get("answers")
        if answers is not None and len(answers) != len(cycle.questions):
            raise serializers.ValidationError({"answers": [f"Expected {len(cycle.questions)} answer(s)."]})
        rating = attrs.get("rating")
        if rating is not None and not 1 <= rating <= cycle.rating_scale:
            raise serializers.ValidationError(
                {"rating": [f"Rating must be between 1 and {cycle.rating_scale}."]}
            )
        if attrs["submit"]:
            if rating is None:
                raise serializers.ValidationError({"rating": ["A rating is required to submit."]})
            if answers is not None and any(not a.strip() for a in answers):
                raise serializers.ValidationError({"answers": ["Answer every question before submitting."]})
        return attrs


class CalibrateSerializer(serializers.Serializer):
    final_rating = serializers.IntegerField()
    hr_comments = serializers.CharField(required=False, allow_blank=True, max_length=5000, default="")

    def validate_final_rating(self, v):
        scale = self.context["cycle"].rating_scale
        if not 1 <= v <= scale:
            raise serializers.ValidationError(f"Rating must be between 1 and {scale}.")
        return v


class FeedbackSerializer(serializers.ModelSerializer):
    recipient = serializers.PrimaryKeyRelatedField(queryset=Employee.objects)
    giver_detail = EmployeeLiteSerializer(source="giver", read_only=True)
    recipient_detail = EmployeeLiteSerializer(source="recipient", read_only=True)

    class Meta:
        model = Feedback
        fields = (
            "id",
            "giver",
            "giver_detail",
            "recipient",
            "recipient_detail",
            "kind",
            "visibility",
            "message",
            "created_at",
        )
        read_only_fields = ("id", "giver", "created_at")

    def validate_message(self, v):
        v = v.strip()
        if not v:
            raise serializers.ValidationError("Write some feedback.")
        if len(v) > 5000:
            raise serializers.ValidationError("Keep feedback under 5000 characters.")
        return v

    def validate_recipient(self, emp):
        if emp.status == Employee.Status.EXITED:
            raise serializers.ValidationError("This person has left the organisation.")
        return emp
