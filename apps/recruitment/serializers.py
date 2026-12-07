from django.utils import timezone
from rest_framework import serializers

from apps.accounts.models import Membership, User
from apps.core.files import FileNameField, PrivateFileField
from apps.core.permissions import Role
from apps.employees.models import Employee
from apps.organization.models import Department, Designation, Location

from .models import Application, Candidate, Interview, InterviewFeedback, JobOpening, Offer, StageEvent
from .services import validate_resume


def user_brief(u):
    if u is None:
        return None
    return {"id": str(u.pk), "full_name": u.full_name, "email": u.email}


# --------------------------------------------------------------------------- jobs
class JobOpeningSerializer(serializers.ModelSerializer):
    # pass managers (not querysets): they are re-evaluated per request, inside the tenant context
    department = serializers.PrimaryKeyRelatedField(
        queryset=Department.objects, allow_null=True, required=False
    )
    designation = serializers.PrimaryKeyRelatedField(
        queryset=Designation.objects, allow_null=True, required=False
    )
    location = serializers.PrimaryKeyRelatedField(queryset=Location.objects, allow_null=True, required=False)
    hiring_manager = serializers.PrimaryKeyRelatedField(
        queryset=Employee.objects, allow_null=True, required=False
    )
    department_name = serializers.CharField(source="department.name", read_only=True, default=None)
    designation_title = serializers.CharField(source="designation.title", read_only=True, default=None)
    location_name = serializers.CharField(source="location.name", read_only=True, default=None)
    hiring_manager_name = serializers.CharField(
        source="hiring_manager.full_name", read_only=True, default=None
    )
    applications_count = serializers.IntegerField(read_only=True, default=0)
    active_count = serializers.IntegerField(read_only=True, default=0)
    hired_count = serializers.IntegerField(read_only=True, default=0)

    class Meta:
        model = JobOpening
        fields = (
            "id",
            "title",
            "code",
            "department",
            "department_name",
            "designation",
            "designation_title",
            "location",
            "location_name",
            "employment_type",
            "openings",
            "description",
            "requirements",
            "experience_min",
            "experience_max",
            "salary_range",
            "show_salary",
            "status",
            "hiring_manager",
            "hiring_manager_name",
            "is_public",
            "posted_on",
            "closed_on",
            "applications_count",
            "active_count",
            "hired_count",
            "created_at",
            "updated_at",
        )
        read_only_fields = ("id", "posted_on", "closed_on", "created_at", "updated_at")

    def validate_hiring_manager(self, emp):
        if emp is not None and emp.status == Employee.Status.EXITED:
            raise serializers.ValidationError("This employee has exited.")
        return emp

    def validate(self, attrs):
        lo = attrs.get("experience_min", getattr(self.instance, "experience_min", None))
        hi = attrs.get("experience_max", getattr(self.instance, "experience_max", None))
        if lo is not None and hi is not None and hi < lo:
            raise serializers.ValidationError(
                {"experience_max": ["Must be at least the minimum experience."]}
            )
        return attrs


# --------------------------------------------------------------------------- candidates
class CandidateSerializer(serializers.ModelSerializer):
    referred_by = serializers.PrimaryKeyRelatedField(
        queryset=Employee.objects, allow_null=True, required=False
    )
    referred_by_name = serializers.CharField(source="referred_by.full_name", read_only=True, default=None)
    resume = PrivateFileField(
        download_view="recruitment-candidate-resume",
        required=False,
        allow_null=True,
        validators=[validate_resume],
    )
    resume_name = FileNameField(source="resume")
    tags = serializers.ListField(child=serializers.CharField(max_length=40), required=False)
    applications_count = serializers.IntegerField(read_only=True, default=0)
    # write-only: also put the new candidate into a job's pipeline
    job = serializers.PrimaryKeyRelatedField(
        queryset=JobOpening.objects, required=False, allow_null=True, write_only=True
    )

    class Meta:
        model = Candidate
        fields = (
            "id",
            "full_name",
            "email",
            "phone",
            "current_company",
            "current_title",
            "total_experience",
            "resume",
            "resume_name",
            "linkedin_url",
            "source",
            "referred_by",
            "referred_by_name",
            "tags",
            "notes",
            "applications_count",
            "job",
            "created_at",
            "updated_at",
        )
        read_only_fields = ("id", "created_at", "updated_at")

    def to_internal_value(self, data):
        # multipart forms send tags as "a,b" or repeated keys
        if hasattr(data, "getlist") and "tags" in data:
            data = data.copy()
            raw = data.getlist("tags")
            if len(raw) == 1 and "," in raw[0]:
                data.setlist("tags", [t.strip() for t in raw[0].split(",") if t.strip()])
            elif raw == [""]:
                data.setlist("tags", [])
        return super().to_internal_value(data)

    def validate_email(self, value):
        value = value.strip().lower()
        qs = Candidate.objects.filter(email=value)
        if self.instance is not None:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError("A candidate with this email already exists.")
        return value

    def validate_tags(self, value):
        seen = []
        for t in value:
            t = t.strip()
            if t and t not in seen:
                seen.append(t)
        return seen[:20]

    def validate_total_experience(self, value):
        if value is not None and value < 0:
            raise serializers.ValidationError("Cannot be negative.")
        return value


class CandidateLiteSerializer(serializers.ModelSerializer):
    class Meta:
        model = Candidate
        fields = ("id", "full_name", "email", "phone", "current_company", "current_title", "total_experience")


# --------------------------------------------------------------------------- interviews
class InterviewFeedbackSerializer(serializers.ModelSerializer):
    interviewer_detail = serializers.SerializerMethodField()

    class Meta:
        model = InterviewFeedback
        fields = (
            "id",
            "interview",
            "interviewer",
            "interviewer_detail",
            "rating",
            "recommendation",
            "strengths",
            "concerns",
            "created_at",
            "updated_at",
        )
        read_only_fields = ("id", "interview", "interviewer", "created_at", "updated_at")

    def get_interviewer_detail(self, obj):
        return user_brief(obj.interviewer)


class InterviewSerializer(serializers.ModelSerializer):
    application = serializers.PrimaryKeyRelatedField(queryset=Application.objects)
    interviewers = serializers.PrimaryKeyRelatedField(queryset=User.objects.all(), many=True)
    interviewers_detail = serializers.SerializerMethodField()
    candidate_name = serializers.CharField(source="application.candidate.full_name", read_only=True)
    candidate_id = serializers.UUIDField(source="application.candidate_id", read_only=True)
    job_id = serializers.UUIDField(source="application.job_id", read_only=True)
    job_title = serializers.CharField(source="application.job.title", read_only=True)
    feedback = InterviewFeedbackSerializer(many=True, read_only=True)
    my_feedback_pending = serializers.SerializerMethodField()
    is_interviewer = serializers.SerializerMethodField()

    class Meta:
        model = Interview
        fields = (
            "id",
            "application",
            "candidate_id",
            "candidate_name",
            "job_id",
            "job_title",
            "round_name",
            "scheduled_at",
            "duration_minutes",
            "mode",
            "location",
            "meeting_link",
            "interviewers",
            "interviewers_detail",
            "status",
            "notes",
            "feedback",
            "my_feedback_pending",
            "is_interviewer",
            "created_at",
        )
        read_only_fields = ("id", "created_at")

    def _user(self):
        req = self.context.get("request")
        return getattr(req, "user", None)

    def get_interviewers_detail(self, obj):
        return [user_brief(u) for u in obj.interviewers.all()]

    def get_is_interviewer(self, obj):
        u = self._user()
        return bool(u) and any(x.pk == u.pk for x in obj.interviewers.all())

    def get_my_feedback_pending(self, obj):
        u = self._user()
        if not u or obj.status in (Interview.Status.CANCELLED, Interview.Status.NO_SHOW):
            return False
        if not any(x.pk == u.pk for x in obj.interviewers.all()):
            return False
        if any(f.interviewer_id == u.pk for f in obj.feedback.all()):
            return False
        return obj.status == Interview.Status.COMPLETED or obj.scheduled_at <= timezone.now()

    def validate_interviewers(self, users):
        if not users:
            raise serializers.ValidationError("Pick at least one interviewer.")
        req = self.context["request"]
        ids = {u.pk for u in users}
        allowed = set(
            Membership.objects.filter(
                tenant=req.tenant, user_id__in=ids, is_active=True, role__in=Role.APPROVERS
            ).values_list("user_id", flat=True)
        )
        if ids - allowed:
            raise serializers.ValidationError(
                "Interviewers must be admins, HR or managers of your organisation."
            )
        return users

    def validate_application(self, app):
        if self.instance is None and app.stage in Application.CLOSED_STAGES:
            raise serializers.ValidationError("This application is closed.")
        return app

    def validate(self, attrs):
        if (
            self.instance is not None
            and "application" in attrs
            and attrs["application"] != self.instance.application
        ):
            raise serializers.ValidationError(
                {"application": ["Cannot move an interview to another application."]}
            )
        mode = attrs.get("mode", getattr(self.instance, "mode", Interview.Mode.VIDEO))
        link = attrs.get("meeting_link", getattr(self.instance, "meeting_link", ""))
        if mode == Interview.Mode.VIDEO and not link:
            raise serializers.ValidationError(
                {"meeting_link": ["Add the meeting link for a video interview."]}
            )
        return attrs


# --------------------------------------------------------------------------- offers
class OfferSerializer(serializers.ModelSerializer):
    application = serializers.PrimaryKeyRelatedField(queryset=Application.objects)
    candidate_name = serializers.CharField(source="application.candidate.full_name", read_only=True)
    job_title = serializers.CharField(source="application.job.title", read_only=True)

    class Meta:
        model = Offer
        fields = (
            "id",
            "application",
            "candidate_name",
            "job_title",
            "offered_ctc",
            "joining_date",
            "expiry_date",
            "status",
            "offer_letter",
            "notes",
            "sent_at",
            "responded_at",
            "created_at",
            "updated_at",
        )
        read_only_fields = ("id", "sent_at", "responded_at", "created_at", "updated_at")

    def validate_offered_ctc(self, v):
        if v <= 0:
            raise serializers.ValidationError("Must be greater than zero.")
        return v

    def validate(self, attrs):
        app = attrs.get("application", getattr(self.instance, "application", None))
        if (
            self.instance is not None
            and "application" in attrs
            and attrs["application"] != self.instance.application
        ):
            raise serializers.ValidationError(
                {"application": ["Cannot move an offer to another application."]}
            )
        if self.instance is None:
            if app.stage in Application.CLOSED_STAGES:
                raise serializers.ValidationError({"application": ["This application is closed."]})
            if Offer.objects.filter(application=app).exists():
                raise serializers.ValidationError({"application": ["This application already has an offer."]})
        elif app.stage == Application.Stage.HIRED:
            raise serializers.ValidationError(
                {"detail": ["The candidate has been hired; the offer is locked."]}
            )
        joining = attrs.get("joining_date", getattr(self.instance, "joining_date", None))
        expiry = attrs.get("expiry_date", getattr(self.instance, "expiry_date", None))
        if joining and expiry and expiry > joining:
            raise serializers.ValidationError(
                {"expiry_date": ["The offer should expire before the joining date."]}
            )
        return attrs


# --------------------------------------------------------------------------- applications
class StageEventSerializer(serializers.ModelSerializer):
    by_name = serializers.SerializerMethodField()

    class Meta:
        model = StageEvent
        fields = ("id", "from_stage", "to_stage", "by", "by_name", "note", "created_at")

    def get_by_name(self, obj):
        return obj.by.full_name if obj.by_id else None


class ApplicationListSerializer(serializers.ModelSerializer):
    candidate_name = serializers.CharField(source="candidate.full_name", read_only=True)
    candidate_email = serializers.CharField(source="candidate.email", read_only=True)
    candidate_title = serializers.CharField(source="candidate.current_title", read_only=True)
    candidate_company = serializers.CharField(source="candidate.current_company", read_only=True)
    total_experience = serializers.DecimalField(
        source="candidate.total_experience", max_digits=4, decimal_places=1, read_only=True
    )
    source = serializers.CharField(source="candidate.source", read_only=True)
    job_title = serializers.CharField(source="job.title", read_only=True)
    offer_status = serializers.SerializerMethodField()

    class Meta:
        model = Application
        fields = (
            "id",
            "candidate",
            "candidate_name",
            "candidate_email",
            "candidate_title",
            "candidate_company",
            "total_experience",
            "source",
            "job",
            "job_title",
            "stage",
            "rating",
            "applied_at",
            "stage_changed_at",
            "offer_status",
            "hired_employee",
        )
        read_only_fields = fields

    def get_offer_status(self, obj):
        offer = getattr(obj, "offer", None)  # reverse one-to-one; None when missing
        return offer.status if offer else None


class ApplicationCreateSerializer(serializers.ModelSerializer):
    candidate = serializers.PrimaryKeyRelatedField(queryset=Candidate.objects)
    job = serializers.PrimaryKeyRelatedField(queryset=JobOpening.objects)

    class Meta:
        model = Application
        fields = ("id", "candidate", "job", "cover_letter")
        read_only_fields = ("id",)

    def validate(self, attrs):
        if Application.objects.filter(candidate=attrs["candidate"], job=attrs["job"]).exists():
            raise serializers.ValidationError({"job": ["This candidate is already in this job's pipeline."]})
        if attrs["job"].status == JobOpening.Status.CLOSED:
            raise serializers.ValidationError({"job": ["This job is closed."]})
        return attrs


class ApplicationDetailSerializer(ApplicationListSerializer):
    candidate_detail = CandidateSerializer(source="candidate", read_only=True)
    job_detail = serializers.SerializerMethodField()
    history = StageEventSerializer(many=True, read_only=True)
    interviews = InterviewSerializer(many=True, read_only=True)
    offer = serializers.SerializerMethodField()
    hired_employee_code = serializers.CharField(
        source="hired_employee.employee_code", read_only=True, default=None
    )
    can_manage = serializers.SerializerMethodField()
    is_staff = serializers.SerializerMethodField()

    class Meta(ApplicationListSerializer.Meta):
        fields = (
            *ApplicationListSerializer.Meta.fields,
            "candidate_detail",
            "job_detail",
            "rejection_reason",
            "cover_letter",
            "history",
            "interviews",
            "offer",
            "hired_employee_code",
            "can_manage",
            "is_staff",
        )
        read_only_fields = fields

    def get_job_detail(self, obj):
        j = obj.job
        return {
            "id": str(j.pk),
            "title": j.title,
            "code": j.code,
            "status": j.status,
            "department_name": j.department.name if j.department_id else None,
            "designation_title": j.designation.title if j.designation_id else None,
            "location_name": j.location.name if j.location_id else None,
            "employment_type": j.employment_type,
            "hiring_manager": str(j.hiring_manager_id) if j.hiring_manager_id else None,
            "hiring_manager_name": j.hiring_manager.full_name if j.hiring_manager_id else None,
        }

    def get_offer(self, obj):
        offer = getattr(obj, "offer", None)
        return OfferSerializer(offer, context=self.context).data if offer else None

    def get_can_manage(self, obj):
        return bool(self.context.get("can_manage"))

    def get_is_staff(self, obj):
        req = self.context.get("request")
        return bool(req and req.membership and req.membership.role in Role.STAFF)


class MoveStageSerializer(serializers.Serializer):
    stage = serializers.ChoiceField(choices=[s for s in Application.Stage.choices if s[0] != "hired"])
    note = serializers.CharField(required=False, allow_blank=True, default="", max_length=2000)
    rejection_reason = serializers.CharField(required=False, allow_blank=True, default="", max_length=2000)


class HireSerializer(serializers.Serializer):
    send_invite = serializers.BooleanField(required=False, default=False)
    override = serializers.BooleanField(required=False, default=False)
    date_joined = serializers.DateField(required=False, allow_null=True)


# --------------------------------------------------------------------------- public careers
class PublicJobSerializer(serializers.ModelSerializer):
    department = serializers.CharField(source="department.name", read_only=True, default=None)
    location = serializers.CharField(source="location.name", read_only=True, default=None)
    employment_type_display = serializers.CharField(source="get_employment_type_display", read_only=True)
    salary_range = serializers.SerializerMethodField()

    class Meta:
        model = JobOpening
        fields = (
            "id",
            "title",
            "department",
            "location",
            "employment_type",
            "employment_type_display",
            "openings",
            "experience_min",
            "experience_max",
            "salary_range",
            "posted_on",
        )
        read_only_fields = fields

    def get_salary_range(self, obj):
        return obj.salary_range if obj.show_salary and obj.salary_range else None


class PublicJobDetailSerializer(PublicJobSerializer):
    class Meta(PublicJobSerializer.Meta):
        fields = (*PublicJobSerializer.Meta.fields, "description", "requirements")
        read_only_fields = fields


class PublicApplySerializer(serializers.Serializer):
    name = serializers.CharField(max_length=160)
    email = serializers.EmailField()
    phone = serializers.CharField(max_length=32, required=False, allow_blank=True, default="")
    resume = serializers.FileField(validators=[validate_resume])
    cover_letter = serializers.CharField(required=False, allow_blank=True, default="", max_length=5000)
    linkedin_url = serializers.URLField(required=False, allow_blank=True, default="")
    # honeypot: hidden in the form; bots fill every field
    website = serializers.CharField(required=False, allow_blank=True, default="")

    def validate_name(self, v):
        v = " ".join(v.split())
        if len(v) < 2:
            raise serializers.ValidationError("Enter your full name.")
        return v

    def validate_email(self, v):
        return v.strip().lower()
